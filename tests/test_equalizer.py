from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI


class FakeResponse:
    def __init__(self, *, json_body):
        self._json_body = json_body
        self.status = 200
        self.url = "https://alexa.amazon.com/api/equalizer/SERIAL1/TYPE1"

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, email="user@example.com"):
    return SimpleNamespace(email=email)


@pytest.mark.asyncio
async def test_get_equalizer_returns_bands(monkeypatch):
    bands = {"bass": -1, "mid": 4, "treble": 2}
    req = AsyncMock(return_value=FakeResponse(json_body=bands))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.get_equalizer(make_login(), "SERIAL1", "TYPE1") == bands
    assert req.call_args.args[0] == "get"
    assert req.call_args.args[2] == "/api/equalizer/SERIAL1/TYPE1"


@pytest.mark.asyncio
async def test_get_equalizer_invalid_response(monkeypatch):
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body=[])),
    )

    assert await AlexaAPI.get_equalizer(make_login(), "SERIAL1", "TYPE1") is None


@pytest.mark.asyncio
async def test_get_equalizer_no_response(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert await AlexaAPI.get_equalizer(make_login(), "SERIAL1", "TYPE1") is None


@pytest.mark.asyncio
async def test_set_equalizer_sends_all_bands(monkeypatch):
    login = make_login()
    req = AsyncMock(return_value=FakeResponse(json_body={}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.set_equalizer(login, "SERIAL1", "TYPE1", 3, 0, -2)
    req.assert_awaited_once_with(
        "post",
        login,
        "/api/equalizer/SERIAL1/TYPE1",
        data={"bass": 3, "mid": 0, "treble": -2},
    )


@pytest.mark.asyncio
async def test_set_equalizer_failed(monkeypatch):
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))

    assert not await AlexaAPI.set_equalizer(make_login(), "SERIAL1", "TYPE1", 3, 0, -2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bass", "mid", "treble"),
    [(7, 0, 0), (0, -7, 0), (0, 0, 100), (1.5, 0, 0), ("3", 0, 0), (True, 0, 0)],
)
async def test_set_equalizer_rejects_invalid_bands(monkeypatch, bass, mid, treble):
    req = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    with pytest.raises(ValueError):
        await AlexaAPI.set_equalizer(
            make_login(), "SERIAL1", "TYPE1", bass, mid, treble
        )
    req.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_equalizer_accepts_range_limits(monkeypatch):
    req = AsyncMock(return_value=FakeResponse(json_body={}))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    assert await AlexaAPI.set_equalizer(make_login(), "SERIAL1", "TYPE1", -6, 0, 6)
    assert req.await_args.kwargs["data"] == {"bass": -6, "mid": 0, "treble": 6}
