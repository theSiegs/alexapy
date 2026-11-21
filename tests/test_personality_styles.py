"""Tests of the personality endpoints and read-back verification."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy import AlexaAPI


class Response:
    status = 200
    url = "https://alexa.amazon.com/api/personality/v1/getstyle/DEVICE"

    def __init__(self, body):
        self.body = body

    async def json(self, content_type=None):
        return self.body


@pytest.fixture
def login():
    return SimpleNamespace(email="styles@example.com")


@pytest.fixture
def styles():
    return {
        "curatedStyle": "classic",
        "allCuratedStyles": [
            {"id": "classic"},
            {"id": "friendly"},
            {"id": "restricted", "restrictedAccess": 1},
        ],
    }


@pytest.mark.asyncio
async def test_get(monkeypatch, login, styles):
    request = AsyncMock(return_value=Response(styles))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_personality_styles(login, "DEVICE", "en-US") == styles
    request.assert_awaited_once_with(
        "get",
        login,
        "/api/personality/v1/getstyle/DEVICE",
        additional_headers={"Accept-Language": "en-US"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"curatedStyle": "classic", "allCuratedStyles": {}},
        {"curatedStyle": None, "allCuratedStyles": []},
    ],
)
async def test_invalid(monkeypatch, login, body):
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response(body))
    )
    assert await AlexaAPI.get_personality_styles(login, "DEVICE", "en-US") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("style_id", ["missing", "restricted"])
async def test_no_unsupported_write(monkeypatch, login, styles, style_id):
    monkeypatch.setattr(
        AlexaAPI, "get_personality_styles", AsyncMock(return_value=styles)
    )
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_personality_style(login, "DEVICE", style_id, "en-US")
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_op(monkeypatch, login, styles):
    monkeypatch.setattr(
        AlexaAPI, "get_personality_styles", AsyncMock(return_value=styles)
    )
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.set_personality_style(login, "DEVICE", "classic", "en-US")
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_write_and_confirm(monkeypatch, login, styles, confirmed):
    get = AsyncMock(
        side_effect=[
            styles,
            {**styles, "curatedStyle": "friendly" if confirmed else "classic"},
        ]
    )
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    request = AsyncMock(return_value=Response({}))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert (
        await AlexaAPI.set_personality_style(login, "DEVICE", "friendly", "en-US")
        is confirmed
    )
    request.assert_awaited_once_with(
        "post",
        login,
        "/api/personality/v1/setstyle",
        data={"deviceAccountId": "DEVICE", "curatedStyle": "friendly"},
        additional_headers={"Accept-Language": "en-US"},
    )
    assert get.await_count == 2


@pytest.mark.asyncio
async def test_rejected(monkeypatch, login, styles):
    get = AsyncMock(return_value=styles)
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))
    assert not await AlexaAPI.set_personality_style(
        login, "DEVICE", "friendly", "en-US"
    )
    get.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("style_id", ["", "  ", None, 1])
async def test_invalid_style_never_reads_or_writes(monkeypatch, login, style_id):
    """Reject invalid style IDs without making requests."""
    get = AsyncMock()
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_personality_style(login, "DEVICE", style_id, "en-US")
    get.assert_not_awaited()
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_style_preserves_api_case(monkeypatch, login, styles):
    """Trim whitespace without altering the server-provided style ID."""
    mixed = {**styles, "allCuratedStyles": [{"id": "classic"}, {"id": "MixedCase"}]}
    get = AsyncMock(side_effect=[mixed, {**mixed, "curatedStyle": "MixedCase"}])
    request = AsyncMock(return_value=Response({}))
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.set_personality_style(login, "DEVICE", " MixedCase ", "en-US")
    request.assert_awaited_once_with(
        "post",
        login,
        "/api/personality/v1/setstyle",
        data={"deviceAccountId": "DEVICE", "curatedStyle": "MixedCase"},
        additional_headers={"Accept-Language": "en-US"},
    )


@pytest.mark.asyncio
async def test_wrong_case_never_writes(monkeypatch, login, styles):
    """Do not normalize an opaque identifier to another style."""
    monkeypatch.setattr(
        AlexaAPI, "get_personality_styles", AsyncMock(return_value=styles)
    )
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_personality_style(
        login, "DEVICE", "FRIENDLY", "en-US"
    )
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_current_never_writes(monkeypatch, login):
    monkeypatch.setattr(
        AlexaAPI, "get_personality_styles", AsyncMock(return_value=None)
    )
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_personality_style(
        login, "DEVICE", "friendly", "en-US"
    )
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_success_status_never_confirms(monkeypatch, login, styles):
    response = Response({})
    response.status = 403
    get = AsyncMock(return_value=styles)
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=response))
    assert not await AlexaAPI.set_personality_style(
        login, "DEVICE", "friendly", "en-US"
    )
    get.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_confirmation(monkeypatch, login, styles):
    get = AsyncMock(side_effect=[styles, None])
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response({}))
    )
    assert not await AlexaAPI.set_personality_style(
        login, "DEVICE", "friendly", "en-US"
    )


@pytest.mark.asyncio
async def test_malformed_style_option(monkeypatch, login, styles):
    get = AsyncMock(
        return_value={**styles, "allCuratedStyles": [None, {"id": "classic"}]}
    )
    monkeypatch.setattr(AlexaAPI, "get_personality_styles", get)
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_personality_style(
        login, "DEVICE", "friendly", "en-US"
    )
    request.assert_not_awaited()
