"""Account-wide media sessions from /api/np/list-media-sessions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectionError

from alexapy.alexaapi import AlexaAPI
from alexapy.errors import AlexapyConnectionError, AlexapyTooManyRequestsError

URI = "/api/np/list-media-sessions"


class Response:
    def __init__(self, body=None, status=200):
        self._body = body
        self.status = status
        self.reason = "mocked"
        self.url = "https://alexa.amazon.com" + URI

    async def json(self, content_type=None):
        return self._body


def login():
    return SimpleNamespace(email="test@example.com")


def session(serial, state="PLAYING", title="Chapter 3"):
    """Return a session shaped like the Alexa app's media session list."""
    return {
        "endpointList": [{"id": {"deviceSerialNumber": serial, "deviceType": "ECHO"}}],
        "nowPlayingData": {
            "playerState": state,
            "infoText": {
                "title": title,
                "subText1": "By A. Writer",
                "subText2": "A Long Book",
            },
            "mainArt": {"fullUrl": "https://example.com/cover.jpg"},
            "provider": {"providerName": "Audible"},
            "progress": {"mediaProgress": 61000, "mediaLength": 3600000},
        },
    }


def set_response(monkeypatch, *responses):
    mocked = AsyncMock(side_effect=responses)
    monkeypatch.setattr(AlexaAPI, "_static_request", mocked)
    return mocked


@pytest.mark.asyncio
async def test_media_sessions_are_listed_for_the_account(monkeypatch):
    sessions = [session("S1"), session("S2", state="PAUSED", title="Song")]
    mocked = set_response(monkeypatch, Response({"mediaSessionList": sessions}))

    assert await AlexaAPI.get_media_sessions(login(), "S1", "ECHO") == sessions
    mocked.assert_awaited_once_with(
        "get",
        login(),
        URI,
        query={"deviceSerialNumber": "S1", "deviceType": "ECHO"},
    )


@pytest.mark.asyncio
async def test_no_sessions_is_an_empty_list(monkeypatch):
    set_response(monkeypatch, Response({"mediaSessionList": []}))

    assert await AlexaAPI.get_media_sessions(login(), "S1", "ECHO") == []


@pytest.mark.asyncio
async def test_entries_that_are_not_sessions_are_skipped(monkeypatch):
    set_response(
        monkeypatch,
        Response({"mediaSessionList": [None, "x", session("S1")]}),
    )

    assert await AlexaAPI.get_media_sessions(login(), "S1", "ECHO") == [session("S1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"mediaSessionList": None},
        {"mediaSessionList": {"S1": {}}},
        ["not", "a", "dict"],
    ],
)
async def test_malformed_responses_return_none(monkeypatch, body):
    set_response(monkeypatch, Response(body))

    assert await AlexaAPI.get_media_sessions(login(), "S1", "ECHO") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 500, 503])
async def test_error_statuses_return_none(monkeypatch, status):
    set_response(
        monkeypatch, Response({"mediaSessionList": [session("S1")]}, status=status)
    )

    assert await AlexaAPI.get_media_sessions(login(), "S1", "ECHO") is None


@pytest.mark.asyncio
async def test_missing_response_returns_none(monkeypatch):
    set_response(monkeypatch, None)

    assert await AlexaAPI.get_media_sessions(login(), "S1", "ECHO") is None


@pytest.mark.asyncio
async def test_throttling_is_left_to_the_caller(monkeypatch):
    set_response(monkeypatch, AlexapyTooManyRequestsError("Too Many Requests"))

    with pytest.raises(AlexapyTooManyRequestsError):
        await AlexaAPI.get_media_sessions(login(), "S1", "ECHO")


@pytest.mark.asyncio
async def test_connection_errors_are_reported(monkeypatch):
    set_response(monkeypatch, ClientConnectionError("reset"))

    with pytest.raises(AlexapyConnectionError):
        await AlexaAPI.get_media_sessions(login(), "S1", "ECHO")
