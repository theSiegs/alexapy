"""Child-profile endpoint availability and request compatibility."""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from yarl import URL

from alexapy.alexaapi import AlexaAPI
from alexapy.alexalogin import AlexaLogin
from alexapy.const import PARENT_DASHBOARD_DNS_RETRY_SECONDS

ENDPOINTS = [
    ("amazon.ca", "parents.amazon.ca"),
    ("amazon.de", "eltern.amazon.de"),
    ("amazon.co.jp", "parents.amazon.co.jp"),
    ("amazon.co.uk", "parents.amazon.co.uk"),
    ("amazon.com", "parents.amazon.com"),
    ("amazon.fr", "parents.amazon.fr"),
    ("amazon.it", "parents.amazon.it"),
    ("amazon.es", "parents.amazon.es"),
    ("amazon.com.mx", "parents.amazon.com.mx"),
    ("amazon.nl", "parents.amazon.nl"),
    ("amazon.future", "parents.amazon.future"),
]


@pytest.fixture(autouse=True)
async def dns(monkeypatch):
    resolver = AsyncMock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    return resolver


def make_login(**kwargs):
    login = AlexaLogin.__new__(AlexaLogin)
    login._url = kwargs.pop("url")
    login._parent_dashboard_host = None
    login._parent_dashboard_checked = False
    login._parent_dashboard_retry_at = float("inf")
    login._parent_dashboard_lock = asyncio.Lock()
    for key, value in kwargs.items():
        setattr(login, key, value)
    return login


@pytest.mark.parametrize(("domain", "host"), ENDPOINTS)
@pytest.mark.parametrize("uppercase", [False, True])
async def test_supported_endpoint(monkeypatch, domain, host, uppercase):
    login = make_login(
        url=domain.upper() if uppercase else domain, email="user@example.com"
    )
    child = {"role": "CHILD", "firstName": "Kid", "age": 6, "directedId": "kid"}
    response = SimpleNamespace(
        status=200,
        url="https://parents.amazon.com/ajax/get-household-with-age",
        json=AsyncMock(return_value={"members": [{"role": "ADULT"}, child]}),
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)

    assert await AlexaAPI.supports_child_profiles(login) is True
    assert await AlexaAPI.get_child_profiles(login) == [child]
    request.assert_awaited_once_with(
        "get", login, "/ajax/get-household-with-age", sub_domain=host.split(".")[0]
    )
    # _static_request builds the URL from the subdomain and AlexaLogin's domain.
    url = URL(
        f"https://{request.call_args.kwargs['sub_domain']}.{login.url}"
        "/ajax/get-household-with-age"
    )
    assert url.host == host
    assert url.path == "/ajax/get-household-with-age"


@pytest.mark.parametrize(
    "domain",
    [
        "amazon.nl",
        "AMAZON.NL",
        "amazon.com.au",
        "amazon.invalid",
        "",
        "https://amazon.com",
        "www.amazon.com",
        "amazon.com.evil.example",
    ],
)
@pytest.mark.parametrize(
    "failure", [socket.gaierror(socket.EAI_NONAME, "NXDOMAIN"), TimeoutError()]
)
async def test_unsupported_marketplace_never_requests(
    monkeypatch, domain, dns, failure
):
    dns.side_effect = failure
    cookies = Mock(side_effect=AssertionError("Unexpected cookie access"))
    login = make_login(
        url=domain, email="user@example.com", _get_cookies_from_session=cookies
    )
    request = AsyncMock(side_effect=AssertionError("Unexpected HTTP request"))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)

    assert await AlexaAPI.supports_child_profiles(login) is False
    assert await AlexaAPI.get_child_profiles(login) == []
    assert await AlexaAPI.get_device_child(login, "SERIAL", "TYPE") is None
    assert await AlexaAPI.enable_child_mode(login, "SERIAL", "TYPE", "kid") is None
    request.assert_not_called()
    cookies.assert_not_called()
    dns.assert_awaited_once()


@pytest.mark.parametrize("body", [{}, {"members": []}, {"members": "invalid"}])
async def test_empty_or_invalid_members_preserves_empty_list(monkeypatch, body):
    login = make_login(url="amazon.com", email="user@example.com")
    response = SimpleNamespace(
        status=200,
        url="https://parents.amazon.com/ajax/get-household-with-age",
        json=AsyncMock(return_value=body),
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=response))

    assert await AlexaAPI.get_child_profiles(login) == []


@pytest.mark.parametrize(("domain", "host"), ENDPOINTS)
@pytest.mark.parametrize("uppercase", [False, True])
async def test_device_assignment_uses_verified_dashboard(
    monkeypatch, domain, host, uppercase
):
    cookies = Mock(return_value={"ft-panda-csrf-token": SimpleNamespace(value="TOKEN")})
    login = make_login(
        url=domain.upper() if uppercase else domain,
        email="user@example.com",
        _get_cookies_from_session=cookies,
    )
    response = SimpleNamespace(
        status=200,
        url=f"https://{host}",
        json=AsyncMock(return_value={"childDirectedId": "kid"}),
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    subdomain = host.split(".", 1)[0]

    assert await AlexaAPI.get_device_child(login, "SERIAL", "TYPE") == "kid"
    request.assert_awaited_once_with(
        "get",
        login,
        "/ajax/get-oobe-device-data",
        query={"deviceId": "SERIAL", "deviceTypeId": "TYPE"},
        sub_domain=subdomain,
    )
    request.reset_mock()

    assert await AlexaAPI.enable_child_mode(login, "SERIAL", "TYPE", "kid") is None
    assert request.await_count == 2
    assert request.await_args_list[0].args == (
        "get",
        login,
        "/oobe/brownie/start/TYPE/SERIAL",
    )
    assert request.await_args_list[0].kwargs == {"sub_domain": subdomain}
    assert request.await_args_list[1].args == (
        "post",
        login,
        "/ajax/assign-device-to-child",
    )
    assert request.await_args_list[1].kwargs == {
        "sub_domain": subdomain,
        "data": {
            "deviceId": "SERIAL",
            "deviceTypeId": "TYPE",
            "childDirectedId": "kid",
        },
        "additional_headers": {
            "Referer": f"https://{host}/oobe/brownie/start/TYPE/SERIAL",
            "Origin": f"https://{host}",
            "x-amzn-csrf": "TOKEN",
        },
    }
    cookies.assert_called_once_with(host)


@pytest.fixture
def clock(monkeypatch):
    """Control time.monotonic as seen by AlexaLogin."""
    now = [1000.0]
    monkeypatch.setattr("alexapy.alexalogin.time.monotonic", lambda: now[0])
    return now


async def test_definitive_dns_failure_cached_for_life(dns, clock):
    dns.side_effect = socket.gaierror(socket.EAI_NONAME, "NXDOMAIN")
    login = make_login(url="amazon.nl")
    assert await login.resolve_parent_dashboard_host() is None
    assert await login.resolve_parent_dashboard_host() is None
    dns.assert_awaited_once()
    # Never retried on this instance, however long it lives.
    clock[0] += 10 * PARENT_DASHBOARD_DNS_RETRY_SECONDS
    assert await login.resolve_parent_dashboard_host() is None
    dns.assert_awaited_once()
    # A new login instance retries.
    dns.side_effect = None
    assert (
        await make_login(url="amazon.nl").resolve_parent_dashboard_host()
        == "parents.amazon.nl"
    )
    assert dns.await_count == 2


@pytest.mark.parametrize(
    "failure",
    [
        socket.gaierror(socket.EAI_AGAIN, "temporary failure"),
        OSError("SERVFAIL"),
        TimeoutError(),
    ],
)
async def test_transient_dns_failure_retried_after_cooldown(failure, dns, clock):
    dns.side_effect = failure
    login = make_login(url="amazon.nl")
    assert await login.resolve_parent_dashboard_host() is None
    assert await login.resolve_parent_dashboard_host() is None
    dns.assert_awaited_once()
    # Still cached just before the cooldown ends...
    clock[0] += PARENT_DASHBOARD_DNS_RETRY_SECONDS - 1
    assert await login.resolve_parent_dashboard_host() is None
    dns.assert_awaited_once()
    # ...and looked up again once it has, recovering when DNS works.
    clock[0] += 1
    dns.side_effect = None
    assert await login.resolve_parent_dashboard_host() == "parents.amazon.nl"
    assert dns.await_count == 2
    # A resolved host is then cached for good.
    clock[0] += 10 * PARENT_DASHBOARD_DNS_RETRY_SECONDS
    assert await login.resolve_parent_dashboard_host() == "parents.amazon.nl"
    assert dns.await_count == 2


async def test_concurrent_discovery_and_cache(dns):
    started, release = asyncio.Event(), asyncio.Event()

    async def resolve(*args, **kwargs):
        started.set()
        await release.wait()
        return []

    dns.side_effect = resolve
    login = make_login(url="AMAZON.DE")
    tasks = [
        asyncio.create_task(AlexaAPI.supports_child_profiles(login)) for _ in range(10)
    ]
    await started.wait()
    release.set()
    assert all(await asyncio.gather(*tasks))
    assert await login.resolve_parent_dashboard_host() == "eltern.amazon.de"
    dns.assert_awaited_once_with("eltern.amazon.de", 443, type=socket.SOCK_STREAM)


async def test_timeout_is_bounded_and_cached(monkeypatch, dns):
    original_wait_for = asyncio.wait_for

    async def short_wait(awaitable, timeout):
        assert timeout == 5
        return await original_wait_for(awaitable, timeout=0.01)

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "wait_for", short_wait)
    dns.side_effect = hang
    login = make_login(url="amazon.nl")
    assert await login.resolve_parent_dashboard_host() is None
    assert await AlexaAPI.supports_child_profiles(login) is False
    dns.assert_awaited_once()


@pytest.mark.parametrize("status", [403, 404, 500])
async def test_http_failure_does_not_invalidate_dns(monkeypatch, dns, status):
    login = make_login(url="amazon.com", email="user@example.com")
    response = SimpleNamespace(
        status=status, url="https://parents.amazon.com", json=AsyncMock()
    )
    request = AsyncMock(return_value=response)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_child_profiles(login) == []
    assert await AlexaAPI.get_device_child(login, "SERIAL", "TYPE") is None
    assert await AlexaAPI.supports_child_profiles(login) is True
    assert request.await_count == 2
    dns.assert_awaited_once()


async def test_lifecycle_preserves_cache_and_construction_is_lazy(monkeypatch, dns):
    monkeypatch.setattr(AlexaLogin, "_create_session", Mock())
    login = AlexaLogin("amazon.nl", "user@example.com", "password", lambda path: path)
    monkeypatch.setattr(login, "save_cookiefile", AsyncMock())
    await login.finalize_login()
    dns.assert_not_called()
    assert await login.resolve_parent_dashboard_host() == "parents.amazon.nl"
    await login.reset()
    await login.close()
    assert await login.resolve_parent_dashboard_host() == "parents.amazon.nl"
    dns.assert_awaited_once()
