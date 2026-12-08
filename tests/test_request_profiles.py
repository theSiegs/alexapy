"""Regression tests for request identity and transmitted-UA diagnostics."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web

from alexapy.alexaapi import AlexaAPI
from alexapy.alexalogin import AlexaLogin
from alexapy.const import (
    LOGIN_BROWSER_USER_AGENT,
    LOGIN_WEBVIEW_USER_AGENT,
    PITANGUI_API_USER_AGENT,
)
from alexapy.request import RequestProfile, build_headers, send_request


@pytest.mark.parametrize(
    ("oauth", "expected"),
    [(True, LOGIN_WEBVIEW_USER_AGENT), (False, LOGIN_BROWSER_USER_AGENT)],
)
async def test_login_session_identity_is_independent(oauth, expected):
    login = AlexaLogin("amazon.de", "user@example.com", "", str, oauth_login=oauth)
    login._create_session()
    try:
        assert login.session.headers["User-Agent"] == expected
        assert login._headers["User-Agent"] == expected
        assert login._headers["Accept"] == "*/*"
        assert login._headers["Accept-Language"] == "*"
        assert not any(name.lower() == "dnt" for name in login._headers)
        assert "DNT" not in login.session.headers
        assert login._headers["Upgrade-Insecure-Requests"] == "1"
    finally:
        await login.session.close()


@pytest.mark.parametrize("method", ["post", "put"])
@pytest.mark.parametrize(
    ("session_headers", "overrides", "expected"),
    [
        ({}, None, []),
        ({"DNT": "1"}, None, ["1"]),
        ({}, {"DNT": "1"}, ["1"]),
        ({"DNT": "1"}, {"dnt": "0"}, ["0"]),
    ],
)
async def test_phoenix_transmitted_dnt(
    aiohttp_server, method, session_headers, overrides, expected
):
    async def echo_dnt(request):
        return web.json_response(request.headers.getall("DNT", []))

    path = "/api/phoenix/state"
    app = web.Application()
    app.router.add_route(method.upper(), path, echo_dnt)
    server = await aiohttp_server(app)
    login = AlexaLogin("amazon.ca", "user@example.com", "", str)
    login._create_session()
    async with login.session as session:
        session.headers.update(session_headers)
        response = await send_request(
            session,
            method,
            server.make_url(path),
            login,
            RequestProfile.WEB_API,
            data={},
            overrides=overrides,
        )
        async with response:
            assert await response.json() == expected
        assert session.headers.get("DNT") == session_headers.get("DNT")


@pytest.mark.parametrize("value", [False, True, None])
async def test_legacy_keywords_are_accepted_and_ignored(value):
    login = AlexaLogin(
        "amazon.de",
        "user@example.com",
        "",
        str,
        experimental_api_user_agent=value,
        experimental_notifications=value,
    )
    for profile in (
        RequestProfile.WEB_API,
        RequestProfile.DISCOVERY,
        RequestProfile.NOTIFICATIONS_PITANGUI,
    ):
        assert build_headers(login, profile)["User-Agent"] == PITANGUI_API_USER_AGENT


def test_web_headers_and_alarms_stay_scoped():
    login = SimpleNamespace(
        _headers={
            "user-agent": LOGIN_BROWSER_USER_AGENT,
            "cookie": "session=private",
            "CSRF": "private",
            "Authorization": "private",
        },
        access_token="Atna|test",
    )
    assert (
        build_headers(login, RequestProfile.WEB_API)["User-Agent"]
        == PITANGUI_API_USER_AGENT
    )
    assert (
        build_headers(login, RequestProfile.AUXILIARY_API)["User-Agent"]
        == LOGIN_BROWSER_USER_AGENT
    )
    overridden = build_headers(
        login, RequestProfile.WEB_API, {"USER-AGENT": "explicit"}
    )
    assert overridden.getall("User-Agent") == ["explicit"]
    alarm = build_headers(login, RequestProfile.ALARMS)
    assert "csrf" not in alarm
    assert "Cookie" not in alarm
    assert alarm["Authorization"] == "Atna|test"
    assert alarm["User-Agent"] == PITANGUI_API_USER_AGENT
    assert login._headers["user-agent"] == LOGIN_BROWSER_USER_AGENT


@pytest.mark.parametrize("override", [None, "private-custom-agent"])
async def test_actual_user_agent_and_redaction(aiohttp_server, caplog, override):
    seen = []

    async def redirect(request):
        seen.append(request.headers["User-Agent"])
        raise web.HTTPFound("/finish?key=private-query")

    async def finish(request):
        seen.append(request.headers["User-Agent"])
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/start", redirect)
    app.router.add_get("/finish", finish)
    server = await aiohttp_server(app)
    login = SimpleNamespace(
        _headers={"Cookie": "session=private-cookie", "csrf": "private-csrf"},
        _ssl=None,
    )
    caplog.set_level(logging.DEBUG, logger="alexapy.request")
    async with ClientSession(
        headers={"User-Agent": LOGIN_BROWSER_USER_AGENT}
    ) as session:
        response = await send_request(
            session,
            "get",
            server.make_url("/start"),
            login,
            RequestProfile.WEB_API,
            overrides={"user-agent": override} if override else None,
        )
        await response.read()
    assert seen == [override or PITANGUI_API_USER_AGENT] * 2
    expected = "<unset or custom>" if override else PITANGUI_API_USER_AGENT
    assert caplog.text.count(f"User-Agent={expected}") == 2
    assert "status=302" in caplog.text
    assert "status=200" in caplog.text
    assert "private-" not in caplog.text


async def test_alarm_with_expired_credentials_and_no_token_skips_send(monkeypatch):
    login = SimpleNamespace(
        _alexa_alarms_api_url="https://alarms.example",
        expires_in=1,
        access_token=None,
        session=SimpleNamespace(put=AsyncMock()),
    )
    discovery = AsyncMock()
    discovery.return_value.status = 200
    discovery.return_value.json = AsyncMock(
        return_value={"alexaApiUrl": login._alexa_alarms_api_url}
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", discovery)
    assert await AlexaAPI._alarm_request("put", login, "/test/cancel") is None
    discovery.assert_awaited_once_with("get", login, "/api/endpoints")
    login.session.put.assert_not_awaited()


@pytest.mark.parametrize("csrf_header", [None, "Anti-CSRFToken-A2Z", "X-Amzn-CSRF"])
async def test_static_reauth_retry_keeps_profile_and_refreshes_csrf(csrf_header):
    request_info = SimpleNamespace(method="GET", url="https://alexa.amazon.de/api/test")
    unauthorized = SimpleNamespace(
        status=401,
        reason="Unauthorized",
        content_type="application/json",
        request_info=request_info,
    )
    success = SimpleNamespace(
        status=200,
        reason="OK",
        content_type="application/json",
        request_info=request_info,
    )
    login = SimpleNamespace(
        _oauth_lock=asyncio.Lock(),
        expires_in=None,
        close_requested=False,
        status={"login_successful": True},
        stats={"api_calls": 0},
        email="user@example.com",
        url="amazon.de",
        session=SimpleNamespace(
            closed=False, get=AsyncMock(side_effect=[unauthorized, success])
        ),
        _ssl=None,
        _headers={"User-Agent": LOGIN_WEBVIEW_USER_AGENT, "csrf": "before"},
    )

    async def test_loggedin():
        login._headers["csrf"] = "after"
        return True

    login.test_loggedin = test_loggedin
    login._refresh_session_if_expired = AsyncMock()
    login.get_csrf_token = AsyncMock(return_value="refreshed")
    login._get_cookies_from_session = lambda host: {
        "ft-panda-csrf-token": SimpleNamespace(value=f"refreshed:{host}")
    }
    overrides = {"X-Test": "override"}
    if csrf_header:
        overrides[csrf_header] = "stale"
    assert (
        await AlexaAPI._static_request(
            "get", login, "/api/test", additional_headers=overrides
        )
        is success
    )
    before, after = [
        call.kwargs["headers"] for call in login.session.get.await_args_list
    ]
    assert [before["csrf"], after["csrf"]] == ["before", "after"]
    if csrf_header:
        expected = (
            "refreshed:alexa.amazon.de" if csrf_header == "X-Amzn-CSRF" else "refreshed"
        )
        assert before[csrf_header] == overrides[csrf_header] == "stale"
        assert after[csrf_header] == expected
    assert before["X-Test"] == after["X-Test"] == "override"
    assert before["User-Agent"] == after["User-Agent"] == PITANGUI_API_USER_AGENT
    assert login._headers["User-Agent"] == LOGIN_WEBVIEW_USER_AGENT
    assert login.stats["api_calls"] == 1


def test_modern_identity_has_no_suffix():
    assert PITANGUI_API_USER_AGENT == (
        "AppleWebKit PitanguiBridge/2.2.785556.0-"
        "[HARDWARE=iPhone19_7][SOFTWARE=27.2.1][DEVICE=iPhone]"
    )
