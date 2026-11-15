from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI


class FakeResponse:
    def __init__(self, *, json_body):
        self._json_body = json_body
        self.status = 200
        self.url = "https://alexa.amazon.com/api/ascending-alarm"

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, email="user@example.com"):
    return SimpleNamespace(email=email)


ASCENDING_STATES = [
    {
        "ascendingAlarmEnabled": True,
        "deviceSerialNumber": "SERIAL1",
        "deviceType": "TYPE1",
    }
]

SOUNDS = [
    {
        "displayName": "Simple Alarm",
        "folder": None,
        "id": "system_alerts_melodic_01",
        "providerId": "ECHO",
        "sampleUrl": "https://example.com/simple_alarm.mp3",
    }
]


@pytest.mark.asyncio
async def test_get_ascending_alarm_states_returns_list(monkeypatch):
    req = AsyncMock(
        return_value=FakeResponse(
            json_body={"ascendingAlarmModelList": ASCENDING_STATES}
        )
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.get_ascending_alarm_states(make_login()) == ASCENDING_STATES
    assert req.call_args.args[0] == "get"
    assert req.call_args.args[2] == "/api/ascending-alarm"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "json_body",
    [{}, {"ascendingAlarmModelList": None}, {"ascendingAlarmModelList": {}}],
)
async def test_get_ascending_alarm_states_invalid_response(monkeypatch, json_body):
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body=json_body)),
    )

    assert await AlexaAPI.get_ascending_alarm_states(make_login()) is None


@pytest.mark.asyncio
async def test_set_ascending_alarm_sends_request(monkeypatch):
    login = make_login()
    req = AsyncMock(return_value=FakeResponse(json_body={}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.set_ascending_alarm(login, "SERIAL1", "TYPE1", False)
    req.assert_awaited_once_with(
        "put",
        login,
        "/api/ascending-alarm/SERIAL1",
        data={
            "deviceSerialNumber": "SERIAL1",
            "deviceType": "TYPE1",
            "ascendingAlarmEnabled": False,
        },
    )


@pytest.mark.asyncio
async def test_set_ascending_alarm_failed(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert not await AlexaAPI.set_ascending_alarm(
        make_login(), "SERIAL1", "TYPE1", True
    )


@pytest.mark.asyncio
async def test_get_notification_sounds_returns_list(monkeypatch):
    login = make_login()
    req = AsyncMock(return_value=FakeResponse(json_body={"notificationSounds": SOUNDS}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert (
        await AlexaAPI.get_notification_sounds(login, "SERIAL1", "TYPE1", "123456")
        == SOUNDS
    )
    req.assert_awaited_once_with(
        "get",
        login,
        "/api/notification/sounds",
        query={
            "deviceType": "TYPE1",
            "deviceSerialNumber": "SERIAL1",
            "softwareVersion": "123456",
            "alertType": "Alarm",
        },
    )


@pytest.mark.asyncio
async def test_get_default_notification_sound_returns_sound(monkeypatch):
    login = make_login()
    req = AsyncMock(
        return_value=FakeResponse(json_body={"defaultNotificationSound": SOUNDS[0]})
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert (
        await AlexaAPI.get_default_notification_sound(
            login, "SERIAL1", "TYPE1", "Timer"
        )
        == SOUNDS[0]
    )
    req.assert_awaited_once_with(
        "get",
        login,
        "/api/notification/default-sound",
        query={
            "deviceType": "TYPE1",
            "deviceSerialNumber": "SERIAL1",
            "notificationType": "Timer",
        },
    )


@pytest.mark.asyncio
async def test_get_default_notification_sound_no_response(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert (
        await AlexaAPI.get_default_notification_sound(make_login(), "SERIAL1", "TYPE1")
        is None
    )


@pytest.mark.asyncio
async def test_set_default_notification_sound_sends_request(monkeypatch):
    login = make_login()
    req = AsyncMock(return_value=FakeResponse(json_body={}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.set_default_notification_sound(
        login, "SERIAL1", "TYPE1", "system_alerts_melodic_01"
    )
    req.assert_awaited_once_with(
        "put",
        login,
        "/api/notification/default-sound",
        data={
            "deviceType": "TYPE1",
            "deviceSerialNumber": "SERIAL1",
            "notificationType": "Alarm",
            "soundId": "system_alerts_melodic_01",
        },
    )
