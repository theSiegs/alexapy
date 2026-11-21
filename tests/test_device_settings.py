"""Tests for device setting requests and status handling."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI
from alexapy.errors import AlexapyLoginError


class FakeResponse:
    """Minimal aiohttp response for the settings endpoints."""

    def __init__(self, *, status=200, json_body=None, text_body=""):
        self.status = status
        self.reason = "OK" if status < 400 else "Error"
        self._json_body = json_body
        self._text_body = text_body
        self.request_info = SimpleNamespace(
            method="GET",
            url="https://alexa.amazon.com/api/v1/devices/A/settings/displayPower",
        )
        self.content_type = "application/json"
        self.released = False

    async def json(self, content_type=None):
        return self._json_body

    async def text(self):
        return self._text_body

    def release(self):
        self.released = True


def make_login(*, responses=None):
    responses = list(responses or [FakeResponse()])
    session = SimpleNamespace(
        get=AsyncMock(side_effect=responses),
        post=AsyncMock(return_value=responses[0]),
        put=AsyncMock(return_value=responses[0]),
        closed=False,
    )
    return SimpleNamespace(
        email="user@example.com",
        url="amazon.com",
        session=session,
        access_token=None,
        expires_in=None,
        _ssl=None,
        _headers={},
        _oauth_lock=asyncio.Lock(),
        close_requested=False,
        stats=None,
        status={"login_successful": True},
        test_loggedin=AsyncMock(return_value=True),
    )


@pytest.mark.asyncio
async def test_static_request_with_status_keeps_http_errors():
    """with_status returns the response instead of collapsing it to None."""
    response = FakeResponse(status=503)
    login = make_login(responses=[response])

    status, returned = await AlexaAPI._static_request(
        "get", login, "/api/v1/devices/A/settings/brightness", with_status=True
    )

    assert status == 503
    assert returned is response


@pytest.mark.asyncio
async def test_get_device_setting_returns_status_and_decoded_value():
    """A successful read decodes the JSON-encoded setting value."""
    response = FakeResponse(json_body={"value": '"ON"'})
    login = make_login(responses=[response])

    status, value = await AlexaAPI.get_device_setting(login, "A", "displayPower")

    assert (status, value) == (200, "ON")
    login.session.get.assert_awaited_once()
    assert response.released


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(400, (400, None)), (503, (503, None))],
)
async def test_get_device_setting_keeps_temporary_status(status_code, expected):
    """A 400 and a temporary 5xx remain distinguishable."""
    response = FakeResponse(status=status_code)
    login = make_login(responses=[response])

    assert await AlexaAPI.get_device_setting(login, "A", "brightness") == expected
    assert response.released


@pytest.mark.asyncio
@pytest.mark.parametrize("encoded", ['{"nested": 1}', "[1, 2]"])
async def test_get_device_setting_rejects_object_values(encoded):
    """Object and array values are malformed for a scalar setting."""
    login = make_login(responses=[FakeResponse(json_body={"value": encoded})])

    assert await AlexaAPI.get_device_setting(login, "A", "brightness") == (200, None)


@pytest.mark.asyncio
async def test_get_device_setting_retries_unauthorized_once():
    """A 401 gets the same one-shot retry as _static_request."""
    login = make_login(
        responses=[
            FakeResponse(status=401),
            FakeResponse(json_body={"value": "42"}),
        ]
    )

    assert await AlexaAPI.get_device_setting(login, "A", "brightness") == (200, 42)
    assert login.session.get.await_count == 2


@pytest.mark.asyncio
async def test_set_device_setting_wraps_value():
    """Writes keep the JSON-encoded value used by the Alexa app."""
    response = FakeResponse()
    login = make_login(responses=[response])

    assert await AlexaAPI.set_device_setting(login, "A", "brightness", 42)
    login.session.put.assert_awaited_once()
    call = login.session.put.call_args
    assert (
        str(call.args[0])
        == "https://alexa.amazon.com/api/v1/devices/A/settings/brightness"
    )
    assert call.kwargs["json"] == {"value": "42"}


@pytest.mark.asyncio
async def test_persistent_unauthorized_is_a_login_failure():
    """A 401 that survives the retry raises and marks the login as failed."""
    login = make_login(responses=[FakeResponse(status=401), FakeResponse(status=401)])

    with pytest.raises(AlexapyLoginError):
        await AlexaAPI.get_device_setting(login, "A", "brightness")

    assert login.session.get.await_count == 2
    assert login.status["login_successful"] is False


@pytest.mark.asyncio
async def test_device_and_setting_are_quoted_in_the_path():
    """Identifiers are escaped so they cannot alter the request path."""
    login = make_login(responses=[FakeResponse(json_body={"value": "1"})])

    await AlexaAPI.get_device_setting(login, "A/../B", "bright ness")

    url = str(login.session.get.call_args.args[0])
    assert url.endswith("/api/v1/devices/A%2F..%2FB/settings/bright%20ness")
