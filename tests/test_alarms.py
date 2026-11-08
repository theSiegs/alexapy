from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI
from alexapy.errors import AlexapyLoginError, AlexapyTooManyRequestsError


class FakeResponse:
    def __init__(self, *, status=200, json_body=None):
        self._json_body = json_body
        self.status = status
        self.reason = "OK" if status < 400 else "Error"
        self.url = "https://alexa.amazon.co.uk/api/endpoints"

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, status=200):
    response = FakeResponse(status=status, json_body={})
    session = SimpleNamespace(
        post=AsyncMock(return_value=response),
        put=AsyncMock(return_value=response),
    )
    return SimpleNamespace(
        email="user@example.com",
        session=session,
        access_token="Atna|token",
        _ssl=None,
        stats=None,
        status={"login_successful": True},
    )


@pytest.fixture
def endpoints(monkeypatch):
    req = AsyncMock(
        return_value=FakeResponse(
            json_body={"alexaApiUrl": "https://api.eu.amazonalexa.com"}
        )
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", req)
    return req


@pytest.mark.asyncio
async def test_create_alarm_sends_request(endpoints):
    login = make_login()

    assert await AlexaAPI.create_alarm(login, "SERIAL1", "TYPE1", "2026-10-22T07:30:00")
    endpoints.assert_awaited_once_with("get", login, "/api/endpoints")
    call = login.session.post.call_args
    assert str(call.args[0]) == "https://api.eu.amazonalexa.com/v1/alerts/alarms"
    assert call.kwargs["json"] == {
        "trigger": {"scheduledTime": "2026-10-22T07:30:00"},
        "extensions": [],
        "endpointId": "SERIAL1@TYPE1",
    }
    assert call.kwargs["headers"]["authorization"] == "Atna|token"


@pytest.mark.asyncio
async def test_create_alarm_with_recurrence_and_sound(endpoints):
    login = make_login()
    recurrence = {"freq": "WEEKLY", "byDay": ["MO", "FR"], "interval": 1}

    assert await AlexaAPI.create_alarm(
        login,
        "SERIAL1",
        "TYPE1",
        "2026-10-23T07:30:00",
        recurrence=recurrence,
        sound_id="system_alerts_melodic_01",
    )
    assert login.session.post.call_args.kwargs["json"] == {
        "trigger": {
            "scheduledTime": "2026-10-23T07:30:00",
            "recurrence": recurrence,
        },
        "extensions": [],
        "endpointId": "SERIAL1@TYPE1",
        "assets": [{"type": "TONE", "assetId": "system_alerts_melodic_01"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, FakeResponse(json_body={})])
async def test_create_alarm_no_api_url(monkeypatch, response):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=response))
    login = make_login()

    assert not await AlexaAPI.create_alarm(
        login, "SERIAL1", "TYPE1", "2026-10-22T07:30:00"
    )
    login.session.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_alarm_rejected(endpoints):
    login = make_login(status=400)

    assert not await AlexaAPI.create_alarm(
        login, "SERIAL1", "TYPE1", "2026-10-22T07:30:00"
    )


@pytest.mark.asyncio
async def test_create_alarm_unauthorized(endpoints):
    login = make_login(status=401)

    with pytest.raises(AlexapyLoginError):
        await AlexaAPI.create_alarm(login, "SERIAL1", "TYPE1", "2026-10-22T07:30:00")


@pytest.mark.asyncio
async def test_enable_alarm_sends_request(endpoints):
    login = make_login()

    assert await AlexaAPI.enable_alarm(
        login, "IDX1", "2026-10-22T07:30:00", "system_alerts_melodic_01"
    )
    call = login.session.put.call_args
    assert (
        str(call.args[0])
        == "https://api.eu.amazonalexa.com/v1/alerts/alarms/IDX1/activate"
    )
    assert call.kwargs["json"] == {
        "trigger": {"scheduledTime": "2026-10-22T07:30:00"},
        "extensions": [],
        "assets": [{"type": "TONE", "assetId": "system_alerts_melodic_01"}],
    }


@pytest.mark.asyncio
async def test_disable_alarm_sends_request(endpoints):
    login = make_login()

    assert await AlexaAPI.disable_alarm(login, "IDX1")
    call = login.session.put.call_args
    assert (
        str(call.args[0])
        == "https://api.eu.amazonalexa.com/v1/alerts/alarms/IDX1/cancel"
    )
    assert call.kwargs["json"] is None


@pytest.mark.asyncio
async def test_disable_alarm_rejected(endpoints):
    assert not await AlexaAPI.disable_alarm(make_login(status=404), "IDX1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "accepted"), [(204, True), (404, False)])
async def test_skip_next_alarm_sends_request(endpoints, status, accepted):
    login = make_login(status=status)
    assert await AlexaAPI.skip_next_alarm(login, "IDX1") is accepted
    endpoints.assert_awaited_once_with("get", login, "/api/endpoints")
    login.session.put.assert_awaited_once()
    request = login.session.put.call_args
    assert str(request.args[0]) == (
        "https://api.eu.amazonalexa.com/v1/alerts/alarms/IDX1/nextOccurrence/cancel"
    )
    assert request.kwargs["headers"]["authorization"] == login.access_token
    assert request.kwargs["json"] is None


@pytest.mark.asyncio
async def test_skip_next_alarm_rate_limited(endpoints):
    login = make_login(status=429)
    with pytest.raises(AlexapyTooManyRequestsError):
        await AlexaAPI.skip_next_alarm(login, "IDX1")
    login.session.put.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_notification_sends_request(monkeypatch):
    login = make_login()
    notification = {"id": "ID1", "notificationIndex": "IDX1", "type": "Alarm"}
    req = AsyncMock(return_value=FakeResponse(json_body={}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.delete_notification(login, notification)
    req.assert_awaited_once_with(
        "delete", login, "/api/notifications/ID1", data=notification
    )


@pytest.mark.asyncio
async def test_delete_notification_failed(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert not await AlexaAPI.delete_notification(make_login(), {"id": "ID1"})
