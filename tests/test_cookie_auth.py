"""Cookie authentication and recovery through AlexaLogin's public entry points."""

import asyncio
import json
import pickle
import time
from collections import defaultdict
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from yarl import URL

from alexapy.alexaapi import AlexaAPI
from alexapy.alexahttp2 import HTTP2EchoClient
from alexapy.alexalogin import AlexaLogin, _serialize_morsel
from alexapy.errors import AlexapyConnectionError

MARKET = "amazon.ca"
ALEXA = URL(f"https://alexa.{MARKET}")
RETAIL = URL(f"https://www.{MARKET}")
EMAIL = "user@example.com"
CUSTOMER = {"email": EMAIL, "id": "customer", "marketPlaceDomainName": MARKET}
COOKIES = {"session-id": "saved-session", "csrf": "saved-csrf"}


class Response:
    """A response usable by both awaited and context-managed aiohttp calls."""

    def __init__(self, status, payload, url, method):
        self.status = status
        self.payload = payload
        self.url = url
        self.request_info = SimpleNamespace(url=url, method=method)
        self.history = ()
        self.reason = ""
        self.content_type = "application/json"

    async def json(self):
        return self.payload

    async def text(self):
        return json.dumps(self.payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.release()

    def release(self):
        """Release the response as aiohttp 3.8 does on context exit."""


@pytest.fixture
async def account(tmp_path):
    (tmp_path / ".storage").mkdir()
    login = AlexaLogin(
        MARKET, EMAIL, "password", lambda path: str(tmp_path / path), debug=True
    )
    try:
        yield login
    finally:
        await login.close()
        AlexaAPI._sequence_queue.pop(login.email, None)
        AlexaAPI._sequence_lock.pop(login.email, None)


@pytest.fixture
def amazon(monkeypatch):
    """Route real client sessions to a fake service without network access."""
    calls = []

    def install(handler):
        async def request(session, method, url, **kwargs):
            url = URL(url)
            calls.append((method, url, kwargs))
            result = handler(session, method, url, kwargs)
            if len(result) == 3:
                response_cookies = SimpleCookie()
                response_cookies.load(result[2])
                session.cookie_jar.update_cookies(response_cookies, url)
            return Response(*result[:2], url, method)

        monkeypatch.setattr(aiohttp.ClientSession, "_request", request)
        return calls

    return install


def assert_saved_cookies_on_request(session, url, kwargs):
    assert kwargs["allow_redirects"] is False
    assert not kwargs.get("cookies")
    assert session.cookie_jar.filter_cookies(url)["session-id"].value == "saved-session"


@pytest.mark.parametrize("direct", [True, False])
async def test_valid_saved_cookies_precede_registration_and_stale_oauth(
    account, amazon, direct, caplog
):
    account.refresh_token = "stale-refresh"
    account.access_token = "old-access"
    account.expires_in = 1
    caplog.set_level("DEBUG", logger="alexapy.alexalogin")

    def handle(session, method, url, kwargs):
        assert session is not account.session
        assert method == "GET"
        assert url.path == "/api/users/me"
        assert_saved_cookies_on_request(session, url, kwargs)
        return 200, CUSTOMER

    calls = amazon(handle)
    if direct:
        assert await account.test_loggedin(cookies=COOKIES)
    else:
        await account.login(cookies=COOKIES)
    assert len(calls) == 1
    assert account.status == {"login_successful": True}
    assert account.access_token == "old-access"
    assert account.refresh_token == "stale-refresh"
    assert "stale-refresh" not in caplog.text
    assert "saved-session" not in caplog.text


async def test_flat_cookie_login_hydrates_jar_and_sends_tts(account, amazon):
    original_session = account.session

    def handle(session, method, url, kwargs):
        assert url.host == ALEXA.host
        if method == "GET":
            assert_saved_cookies_on_request(session, url, kwargs)
            if url.path == "/spa/index.html":
                return 200, {}, "csrf=discovered; Path=/; Secure"
            assert url.path == "/api/users/me"
        else:
            assert session is original_session
            assert url.path == "/api/behaviors/preview"
            assert kwargs["headers"]["csrf"] == "discovered"
            assert session.cookie_jar.filter_cookies(url)["csrf"].value == "discovered"
            assert session.cookie_jar.filter_cookies(url)["session-id"].value
        return 200, CUSTOMER

    calls = amazon(handle)
    await account.login(cookies={"session-id": "saved-session"})
    assert account.status.get("login_successful")
    assert account.session.cookie_jar.filter_cookies(RETAIL)["session-id"].value
    assert account._headers["csrf"] == "discovered"
    device = SimpleNamespace(
        _device_type="device-type",
        device_serial_number="device-serial",
        _locale="en-CA",
    )
    await AlexaAPI(device, account).send_tts(
        "alexa.cannedtts.speak.test", queue_delay=0
    )
    assert [url.path for _, url, _ in calls] == [
        "/api/users/me",
        "/spa/index.html",
        "/api/users/me",
        "/api/behaviors/preview",
    ]


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (302, CUSTOMER),
        (403, CUSTOMER),
        (429, CUSTOMER),
        (503, {}),
        (200, {}),
        (200, {**CUSTOMER, "email": "other@example.com"}),
    ],
)
async def test_bad_probe_cannot_change_live_or_persisted_state(
    account, amazon, status, payload
):
    if status == 503 or not payload:
        account.email = "+1 604 555 0123"
    account.session.cookie_jar.update_cookies({"prior": "keep"}, ALEXA)
    saved = Path(account._cookiefile[0])
    saved.write_bytes(b"old file")

    def handle(session, method, url, kwargs):
        assert_saved_cookies_on_request(session, url, kwargs)
        return status, payload, "prior=changed; Path=/; Secure"

    calls = amazon(handle)
    assert not await account.test_loggedin(cookies=COOKIES)
    assert all(call[2]["allow_redirects"] is False for call in calls)
    assert account.session.cookie_jar.filter_cookies(ALEXA)["prior"].value == "keep"
    assert not account.status.get("login_successful")
    assert saved.read_bytes() == b"old file"


@pytest.mark.parametrize(
    ("phone", "known_id", "valid"),
    [
        ("+1 (604) 555-0123", None, True),
        ("(604) 555-0123", None, True),
        ("+44 6045550123", None, False),
        ("16045550124", None, False),
        (None, "customer", True),
        (None, None, False),
    ],
)
async def test_phone_login_requires_matching_phone_or_known_customer(
    account, amazon, phone, known_id, valid
):
    account.email = "+16045550123"
    account.customer_id = known_id
    amazon(lambda *_: (200, {**CUSTOMER, "phoneNumber": phone}))
    assert await account.test_loggedin(cookies=COOKIES) is valid


@pytest.mark.parametrize(
    "failure", ["refresh", "wrong-account", "timeout", "missing-csrf"]
)
async def test_failed_oauth_preserves_original_credentials_and_jar(
    account, amazon, monkeypatch, failure
):
    account.refresh_token = "old-refresh"
    account.access_token = "old-access"
    account.expires_in = 1
    account.session.cookie_jar.update_cookies({"prior": "keep"}, ALEXA)
    saved = Path(account._cookiefile[0])
    saved.write_bytes(b"original")
    fallback = AsyncMock()
    monkeypatch.setattr(AlexaLogin, "_login_with_credentials", fallback)

    def handle(session, method, url, kwargs):  # noqa: PLR0911
        assert session is not account.session
        if url.path == "/auth/token":
            assert not session.cookie_jar.filter_cookies(ALEXA)
            assert kwargs["data"]["source_token"] == "old-refresh"
            if failure == "refresh":
                return 400, {}
            return 200, {"access_token": "candidate", "expires_in": 3600}
        if url.path == "/ap/exchangetoken/cookies":
            return 200, {
                "response": {
                    "tokens": {
                        "cookies": {
                            f".{MARKET}": [
                                {
                                    "Name": "session-id",
                                    "Value": "replacement",
                                    "Path": "/",
                                    "Secure": True,
                                    "Expires": "",
                                    "HttpOnly": True,
                                },
                            ]
                        }
                    }
                }
            }
        if url.path == "/api/users/me":
            jar = session.cookie_jar.filter_cookies(url)
            if jar["session-id"].value == "saved-session":
                return 401, {}
            if failure == "timeout":
                raise TimeoutError
            if failure == "missing-csrf":
                return 200, CUSTOMER
            return 200, {**CUSTOMER, "email": "other@example.com"}
        return 200, {}

    calls = amazon(handle)
    await account.login(cookies=COOKIES)
    assert calls[0][1].path == "/api/users/me"
    fallback.assert_awaited_once()
    assert saved.read_bytes() == b"original"
    assert account.access_token == "old-access"
    assert account.refresh_token == "old-refresh"
    assert account.expires_in == 1
    assert account.session.cookie_jar.filter_cookies(ALEXA)["prior"].value == "keep"
    assert not account.status.get("login_successful")


@pytest.mark.parametrize("ping_status", [None, 401, 403])
async def test_verified_oauth_replacement_is_adopted(
    account, amazon, monkeypatch, ping_status
):
    account.refresh_token = "old-refresh"
    account.access_token = "old-access"
    original_session = account.session

    def handle(session, method, url, kwargs):
        assert session is not original_session
        if url.path == "/auth/token":
            assert kwargs["data"]["source_token"] == "old-refresh"
            return 200, {"access_token": "new-access", "expires_in": 3600}
        if url.path == "/ap/exchangetoken/cookies":
            return 200, {
                "response": {
                    "tokens": {
                        "cookies": {
                            f".{MARKET}": [
                                {
                                    "Name": name,
                                    "Value": value,
                                    "Path": "/",
                                    "Secure": True,
                                    "Expires": "",
                                    "HttpOnly": True,
                                }
                                for name, value in {
                                    "session-id": "replacement",
                                    "csrf": "new-csrf",
                                }.items()
                            ]
                        }
                    }
                }
            }
        if url.path == "/auth/register":
            return 401, {}
        if (
            session.cookie_jar.filter_cookies(url)["session-id"].value
            == "saved-session"
        ):
            return 401, {}
        assert (
            session.cookie_jar.filter_cookies(url)["session-id"].value == "replacement"
        )
        return 200, CUSTOMER

    calls = amazon(handle)
    if ping_status is None:
        assert await account.test_loggedin(cookies=COOKIES)
    else:
        callback = AsyncMock()
        client = HTTP2EchoClient(account, callback, callback, callback, callback)
        ping = AsyncMock(
            side_effect=[
                SimpleNamespace(status_code=ping_status, text="Unauthorized"),
                SimpleNamespace(status_code=200, text=""),
            ]
        )
        monkeypatch.setattr(client.client, "get", ping)
        try:
            await client.ping()
            await client.ping()
        finally:
            await client.client.aclose()
        assert [call.kwargs["headers"] for call in ping.await_args_list] == [
            {"authorization": "Bearer old-access"},
            {"authorization": "Bearer new-access"},
        ]
    paths = [url.path for _, url, _ in calls]
    assert paths[-3:] == ["/auth/token", "/ap/exchangetoken/cookies", "/api/users/me"]
    assert paths.count("/auth/token") == 1
    assert "/auth/register" not in paths
    assert account.session is original_session
    assert account.access_token == "new-access"
    assert account._headers["csrf"] == "new-csrf"
    assert account.session.cookie_jar.filter_cookies(ALEXA)["session-id"].value == (
        "replacement"
    )
    saved = json.loads(Path(account._cookiefile[0]).read_text())
    assert {cookie["name"]: cookie["value"] for cookie in saved["cookies"]} == {
        "session-id": "replacement",
        "csrf": "new-csrf",
    }


async def test_scoped_legacy_migration_waits_for_atomic_save(
    account, amazon, monkeypatch
):
    saved, legacy = map(Path, account._cookiefile[:2])
    jar = defaultdict(SimpleCookie)
    jar[(f"alexa.{MARKET}", "/")].load("session-id=saved-session; Secure; Path=/")
    jar[(f"alexa.{MARKET}", "/")].load("csrf=saved-csrf; Secure; Path=/")
    legacy.write_bytes(pickle.dumps(jar))
    saved.write_text("old unreadable file")
    cookies = await account.load_cookie()
    assert cookies == COOKIES
    assert legacy.exists() and saved.read_text() == "old unreadable file"
    await account.reset()
    assert legacy.exists() and saved.exists()

    def respond(session, method, url, kwargs):
        assert_saved_cookies_on_request(session, url, kwargs)
        assert not session.cookie_jar.filter_cookies(RETAIL)
        return 200, CUSTOMER

    amazon(respond)

    def fail_replace(*_):
        raise OSError("simulated disk failure")

    with monkeypatch.context() as patch:
        patch.setattr("alexapy.alexalogin.os.replace", fail_replace)
        assert await account.test_loggedin(cookies)
        assert legacy.exists() and saved.read_text() == "old unreadable file"
        assert not list(saved.parent.glob("*.tmp"))
    assert await account.test_loggedin(cookies)
    assert not legacy.exists()
    assert json.loads(saved.read_text())["cookies"]
    await account.delete_cookiefile()
    assert not saved.exists()


async def test_legacy_text_import_preserves_customer_cookie_scope(account, amazon):
    netscape = (
        "# Netscape HTTP Cookie File\n"
        f"#HttpOnly_alexa.{MARKET}\tFALSE\t/\tTRUE\t\tsession-id\tsaved-session\n"
        f"alexa.{MARKET}\tFALSE\t/\tTRUE\t\tcsrf\tsaved-csrf\n"
    )
    cookies = await account.load_cookie(cookies_txt=netscape)
    assert cookies == COOKIES
    assert not any(Path(file).exists() for file in account._cookiefile)
    amazon(lambda *_: (200, CUSTOMER))
    assert await account.test_loggedin(cookies)
    assert not account.session.cookie_jar.filter_cookies(RETAIL)
    assert Path(account._cookiefile[0]).is_file()


async def test_regional_redirect_can_use_regional_bootstrap(account, amazon):
    def handle(session, method, url, kwargs):
        assert url.host == ALEXA.host
        assert_saved_cookies_on_request(session, url, kwargs)
        if url.path == "/api/users/me":
            return 302, {}
        return 200, {
            "authentication": {
                "authenticated": True,
                "customerId": "customer",
                "customerEmail": EMAIL,
            }
        }

    account.reported_account_domain = "amazon.com"
    calls = amazon(handle)
    assert await account.test_loggedin(COOKIES)
    assert account.reported_account_domain == "amazon.com"
    assert [url.path for _, url, _ in calls] == ["/api/users/me", "/api/bootstrap"]


@pytest.mark.parametrize(
    ("regional_id", "us_id", "valid"),
    [
        ("customer", "customer", True),
        ("other", "customer", False),
        (None, "customer", False),
    ],
)
async def test_us_fallback_uses_only_original_us_scope(
    account, amazon, regional_id, us_id, valid
):
    us_alexa = URL("https://alexa.amazon.com")
    for host, value in ((ALEXA, "regional"), (us_alexa, "us")):
        account.session.cookie_jar.update_cookies(
            {"session-id": value, "csrf": "scoped"}, host
        )

    def handle(session, method, url, kwargs):
        assert kwargs["allow_redirects"] is False
        cookie = session.cookie_jar.filter_cookies(url)["session-id"]
        if url.host == ALEXA.host:
            assert cookie.value == "regional"
            if url.path == "/api/users/me" and regional_id:
                return 200, {"id": regional_id}
            return 404, {}
        assert url.host == us_alexa.host
        assert cookie.value == "us"
        return 200, {**CUSTOMER, "id": us_id}

    amazon(handle)
    assert await account.test_loggedin(rebuild_session=False) is valid
    assert (
        account.session.cookie_jar.filter_cookies(ALEXA)["session-id"].value
        == "regional"
    )


async def test_runtime_failed_oauth_keeps_verified_cookies_and_backs_off(
    account, amazon
):
    account.refresh_token = "stale-refresh"
    account.access_token = "old-access"
    account.expires_in = 1

    def handle(session, method, url, kwargs):
        if method == "POST":
            assert session is not account.session
            return 400, {}, "session-id=rejected; Path=/; Domain=amazon.ca; Secure"
        return 200, CUSTOMER

    calls = amazon(handle)
    await account.login(cookies=COOKIES)
    saved = Path(account._cookiefile[0])
    original = saved.read_bytes()
    # Valid cookies are used immediately, then an expired token may be retried.
    await account._refresh_session_if_expired()
    assert len(calls) == 1
    account._oauth_retry_at = 0
    await account._refresh_session_if_expired()
    assert account._oauth_refresh_task is not None
    await account._oauth_refresh_task
    account._oauth_retry_at -= 61
    await account._refresh_session_if_expired()
    assert len(calls) == 2
    assert account.access_token == "old-access"
    assert account.refresh_token == "stale-refresh"
    assert saved.read_bytes() == original
    assert (
        account.session.cookie_jar.filter_cookies(ALEXA)["session-id"].value
        == "saved-session"
    )


async def test_partial_cookie_jar_is_not_saved_on_shutdown(account):
    saved = Path(account._cookiefile[0])
    saved.write_bytes(b"last verified cookies")
    account.status = {"login_successful": True}
    account.session.cookie_jar.update_cookies({"session-id": "unverified"}, ALEXA)
    await account.save_cookiefile()
    assert saved.read_bytes() == b"last verified cookies"


async def test_credential_challenge_uses_same_private_session(
    account, amazon, monkeypatch
):
    prior_jar = account.session.cookie_jar
    prior_jar.update_cookies({"session-id": "prior"}, ALEXA)
    original_session = account.session

    def handle(session, method, url, kwargs):
        token = session.cookie_jar.filter_cookies(url)["session-id"].value
        if token == "fresh":
            return 200, CUSTOMER
        return 401, {}

    amazon(handle)

    async def form(candidate, data):
        assert candidate.session is not original_session
        jar = candidate.session.cookie_jar
        if not data:
            jar.update_cookies({"challenge": "state"}, ALEXA)
            candidate.status = {"securitycode_required": True}
        else:
            assert data == {"securitycode": "123456"}
            assert jar.filter_cookies(ALEXA)["challenge"].value == "state"
            jar.update_cookies({"session-id": "fresh", "csrf": "fresh-csrf"}, ALEXA)
            assert await candidate.test_loggedin(rebuild_session=False)

    monkeypatch.setattr(AlexaLogin, "_login_with_credentials", form)
    await account.login(cookies=COOKIES)
    assert account.status == {"securitycode_required": True}
    assert not prior_jar.filter_cookies(ALEXA).get("challenge")
    await account.login(data={"securitycode": "123456"})
    assert account.status == {"login_successful": True}
    assert account.session is original_session
    assert account._headers["csrf"] == "fresh-csrf"
    assert prior_jar.filter_cookies(ALEXA)["session-id"].value == "fresh"


async def test_capability_registration_logs_no_bearer_token(account, amazon, caplog):
    account.access_token = "private-capability-bearer"
    caplog.set_level("DEBUG", logger="alexapy.alexalogin")

    def handle(session, method, url, kwargs):
        assert method == "PUT"
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["authorization"] == "Bearer private-capability-bearer"
        return 403, {"message": account.access_token}

    amazon(handle)
    assert not await account.register_capabilities()
    assert "private-capability-bearer" not in caplog.text


@pytest.mark.parametrize(
    ("host_only_keys", "expected"),
    [
        ({("alexa.amazon.ca", "session-id")}, True),
        ({("alexa.amazon.ca", "", "session-id")}, True),
        ({("alexa.amazon.ca", "/other", "session-id")}, False),
        (set(), False),
    ],
)
def test_serialize_host_only_cookie_across_aiohttp_key_formats(
    host_only_keys, expected
):
    cookie = SimpleCookie()
    cookie.load("session-id=test; Domain=alexa.amazon.ca; Path=/")
    serialized = _serialize_morsel(
        "session-id",
        cookie["session-id"],
        host_only_cookies=host_only_keys,
    )
    assert serialized["host_only"] is expected


async def test_scoped_cookie_keeps_its_absolute_expiration(account, amazon):
    cookie = SimpleCookie()
    cookie.load("session-id=saved-session; Max-Age=3600; Secure; Path=/")
    cookie.load("csrf=saved-csrf; Secure; Path=/")
    before = time.time()
    account.session.cookie_jar.update_cookies(cookie, ALEXA)
    amazon(lambda *_: (200, CUSTOMER))

    saved = Path(account._cookiefile[0])
    assert await account.test_loggedin(rebuild_session=False)
    entries = json.loads(saved.read_text())["cookies"]
    first = next(entry for entry in entries if entry["name"] == "session-id")
    assert first["host_only"]
    assert before + 3598 < first["expiration"] < before + 3601
    cookies = await account.load_cookie()
    assert await account.test_loggedin(cookies)
    entries = json.loads(saved.read_text())["cookies"]
    second = next(entry for entry in entries if entry["name"] == "session-id")
    assert second["expiration"] == first["expiration"]


@pytest.mark.parametrize("challenge_started", [False, True])
async def test_password_exception_discards_candidate_and_retries_cookies(
    account, amazon, monkeypatch, challenge_started
):
    saved = Path(account._cookiefile[0])
    amazon(lambda *_: (200, CUSTOMER))
    assert await account.test_loggedin(COOKIES)
    original = saved.read_bytes()
    account.refresh_token = "old-refresh"
    candidates = []

    amazon(lambda *_: (401, {}))

    async def offline(candidate, data):
        candidates.append(candidate)
        candidate.session.cookie_jar.update_cookies({"challenge": "private"}, ALEXA)
        if challenge_started and not data:
            candidate.status = {"securitycode_required": True}
            return
        raise aiohttp.ClientConnectionError("offline")

    monkeypatch.setattr(AlexaLogin, "_login_with_credentials", offline)
    if challenge_started:
        await account.login(cookies=COOKIES)
        assert account.status == {"securitycode_required": True}
    with pytest.raises(AlexapyConnectionError):
        await account.login(
            cookies=COOKIES,
            data={"securitycode": "123456"} if challenge_started else {},
        )
    assert account._credential_login is None
    assert candidates[0].session.closed
    assert account.session.cookie_jar.filter_cookies(ALEXA)["session-id"].value == (
        "saved-session"
    )
    assert account.refresh_token == "old-refresh"
    assert account.status == {"login_successful": True}
    assert saved.read_bytes() == original

    amazon(lambda *_: (200, CUSTOMER))
    await account.login(cookies=COOKIES)
    assert account.status == {"login_successful": True}
    assert candidates == [candidates[0]] * (2 if challenge_started else 1)


async def test_failed_password_relogin_is_not_reported_as_success(
    account, amazon, monkeypatch
):
    amazon(lambda *_: (200, CUSTOMER))
    assert await account.test_loggedin(COOKIES)
    assert account.status == {"login_successful": True}
    account.refresh_token = "old-refresh"
    amazon(lambda *_: (401, {}))

    async def wrong_password(candidate, data):
        candidate.status = {"login_failed": True}

    monkeypatch.setattr(AlexaLogin, "_login_with_credentials", wrong_password)
    await account.login(cookies=COOKIES)

    assert account.status == {"login_failed": True}
    assert account._credential_login is None


async def test_public_login_translates_connection_errors(account, monkeypatch):
    monkeypatch.setattr(
        account,
        "_login_with_fallback",
        AsyncMock(side_effect=aiohttp.ClientConnectionError),
    )
    with pytest.raises(AlexapyConnectionError):
        await account.login()


async def test_rejected_load_does_not_replace_live_jar(account, amazon):
    amazon(lambda *_: (200, CUSTOMER))
    assert await account.test_loggedin(COOKIES)
    saved = Path(account._cookiefile[0])
    original = saved.read_bytes()
    imported = await account.load_cookie(
        "# Netscape HTTP Cookie File\n"
        f"alexa.{MARKET}\tFALSE\t/\tTRUE\t\tsession-id\tunverified\n"
        f"alexa.{MARKET}\tFALSE\t/\tTRUE\t\tcsrf\tunverified-csrf\n"
    )
    assert imported["session-id"] == "unverified"

    def reject(session, method, url, kwargs):
        assert (
            session.cookie_jar.filter_cookies(url)["session-id"].value == "unverified"
        )
        return 401, {}

    amazon(reject)
    assert not await account.test_loggedin(rebuild_session=False)
    assert account.session.cookie_jar.filter_cookies(ALEXA)["session-id"].value == (
        "saved-session"
    )
    assert account.status == {"login_successful": True}
    await account.save_cookiefile()
    assert saved.read_bytes() == original


async def test_runtime_refresh_does_not_block_other_api_requests(
    account, amazon, monkeypatch
):
    amazon(lambda *_: (200, CUSTOMER))
    assert await account.test_loggedin(COOKIES)
    account.refresh_token = "stale"
    account.expires_in = 1
    account._oauth_retry_at = 0
    started = asyncio.Event()
    resume = asyncio.Event()

    async def slow_refresh(*, refresh):
        assert refresh
        started.set()
        await resume.wait()
        return False

    refresh = AsyncMock(side_effect=slow_refresh)
    monkeypatch.setattr(account, "_try_login", refresh)

    async def api_request():
        response = await AlexaAPI._static_request(
            "get", account, "/api/devices-v2/device"
        )
        assert response.status == 200

    try:
        await asyncio.wait_for(api_request(), timeout=1)
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(api_request(), timeout=1)
    finally:
        resume.set()
        if task := account._oauth_refresh_task:
            await task
    refresh.assert_awaited_once()
    assert account._oauth_retry_at > time.monotonic() + 60


async def test_first_phone_login_matches_uk_trunk_prefix(account, amazon):
    account._url = "amazon.co.uk"
    account.email = "07700 900123"
    amazon(lambda *_: (200, {**CUSTOMER, "phoneNumber": "+44 7700 900123"}))
    assert await account.test_loggedin(COOKIES)
