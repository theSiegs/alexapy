from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI


class FakeResponse:
    def __init__(self, *, json_body):
        self._json_body = json_body
        self.status = 200
        self.url = "https://alexa.amazon.com/api/device-notification-state"

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, email="user@example.com"):
    return SimpleNamespace(email=email)


STATES = [
    {
        "deviceSerialNumber": "SERIAL1",
        "deviceType": "TYPE1",
        "softwareVersion": "123456",
        "volumeLevel": 40,
    }
]


@pytest.mark.asyncio
async def test_get_notification_states_returns_list(monkeypatch):
    req = AsyncMock(
        return_value=FakeResponse(json_body={"deviceNotificationStates": STATES})
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.get_notification_states(make_login()) == STATES
    assert req.call_args.args[0] == "get"
    assert req.call_args.args[2] == "/api/device-notification-state"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "json_body",
    [{}, {"deviceNotificationStates": None}, {"deviceNotificationStates": {}}],
)
async def test_get_notification_states_invalid_response(monkeypatch, json_body):
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body=json_body)),
    )

    assert await AlexaAPI.get_notification_states(make_login()) is None


@pytest.mark.asyncio
async def test_get_notification_states_no_response(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert await AlexaAPI.get_notification_states(make_login()) is None


@pytest.mark.asyncio
async def test_set_notification_volume_sends_request(monkeypatch):
    login = make_login()
    req = AsyncMock(return_value=FakeResponse(json_body={}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.set_notification_volume(
        login, "SERIAL1", "TYPE1", "123456", 55
    )
    req.assert_awaited_once_with(
        "put",
        login,
        "/api/device-notification-state/TYPE1/123456/SERIAL1",
        data={
            "deviceSerialNumber": "SERIAL1",
            "deviceType": "TYPE1",
            "softwareVersion": "123456",
            "volumeLevel": 55,
        },
    )


@pytest.mark.asyncio
async def test_set_notification_volume_failed(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert not await AlexaAPI.set_notification_volume(
        make_login(), "SERIAL1", "TYPE1", "123456", 55
    )
