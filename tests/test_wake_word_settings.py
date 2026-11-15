"""Wake word discovery and confirmed updates."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy import AlexaAPI


class Response:
    status = 200
    url = "https://alexa.amazon.com/api/wake-word"

    def __init__(self, body):
        self.body = body

    async def json(self, content_type=None):
        return self.body


@pytest.fixture
def login():
    return SimpleNamespace(email="wake-word-test@example.com")


@pytest.fixture
def model():
    return {
        "deviceSerialNumber": "SERIAL",
        "deviceType": "TYPE",
        "wakeWord": "ALEXA",
        "active": True,
        "midFieldState": None,
    }


@pytest.mark.asyncio
async def test_available_words(monkeypatch, login):
    request = AsyncMock(return_value=Response({"wakeWords": ["ALEXA", "ECHO"]}))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_available_wake_words(login, "SERIAL", "TYPE", "123") == [
        "ALEXA",
        "ECHO",
    ]
    request.assert_awaited_once_with(
        "get",
        login,
        "/api/wake-words-locale",
        query={
            "deviceSerialNumber": "SERIAL",
            "deviceType": "TYPE",
            "softwareVersion": "123",
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"wakeWords": "INVALID"}, {"wakeWords": [None]}])
async def test_invalid_options(monkeypatch, login, body):
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response(body))
    )
    assert (
        await AlexaAPI.get_available_wake_words(login, "SERIAL", "TYPE", "123") is None
    )


@pytest.mark.asyncio
async def test_uncached_read_never_falls_back(monkeypatch, login, model):
    monkeypatch.setattr(AlexaAPI, "wake_words", {login.email: [model]})
    request = AsyncMock(return_value=Response({}))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_wake_words(login, cached=False) is None
    request.assert_awaited_once_with(
        "get", login, "/api/wake-word", query={"cached": "false"}
    )


@pytest.mark.asyncio
async def test_change_preserves_model_and_waits_for_confirmation(
    monkeypatch, login, model
):
    get = AsyncMock(side_effect=[[model], [model], [{**model, "wakeWord": "ECHO"}]])
    request = AsyncMock(return_value=Response({}))
    sleep = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "get_wake_words", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    monkeypatch.setattr("alexapy.alexaapi.asyncio.sleep", sleep)
    assert await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    request.assert_awaited_once_with(
        "put", login, "/api/wake-word/SERIAL", data={**model, "wakeWord": "ECHO"}
    )
    assert get.await_count == 3
    assert all(call.kwargs == {"cached": False} for call in get.await_args_list)
    assert [call.args[0] for call in sleep.await_args_list] == [0.5, 5]
    assert model["wakeWord"] == "ALEXA"


@pytest.mark.asyncio
async def test_change_timeout(monkeypatch, login, model):
    monkeypatch.setattr(AlexaAPI, "get_wake_words", AsyncMock(return_value=[model]))
    request = AsyncMock(return_value=Response({}))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    sleep = AsyncMock()
    monkeypatch.setattr("alexapy.alexaapi.asyncio.sleep", sleep)
    assert not await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    assert [call.args[0] for call in sleep.await_args_list] == [0.5, 5, 15, 30, 30]
    request.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_device_never_writes(monkeypatch, login):
    monkeypatch.setattr(AlexaAPI, "get_wake_words", AsyncMock(return_value=[]))
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_device_never_writes(monkeypatch, login, model):
    monkeypatch.setattr(AlexaAPI, "get_wake_words", AsyncMock(return_value=[model]))
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.set_wake_word(login, "SERIAL", "ALEXA")
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_rejected_write_never_polls(monkeypatch, login, model):
    get = AsyncMock(return_value=[model])
    monkeypatch.setattr(AlexaAPI, "get_wake_words", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))
    assert not await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    get.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{"wakeWords": []}, {"wakeWords": [{"wakeWord": "ECHO"}]}]
)
async def test_uncached_valid_response(monkeypatch, login, model, body):
    monkeypatch.setattr(AlexaAPI, "wake_words", {login.email: [model]})
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response(body))
    )
    assert await AlexaAPI.get_wake_words(login, cached=False) == body["wakeWords"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "models",
    [
        None,
        [None, {"deviceSerialNumber": "OTHER"}],
        [{"deviceSerialNumber": "SERIAL", "wakeWord": None}],
    ],
)
async def test_invalid_current_model_never_writes(monkeypatch, login, models):
    monkeypatch.setattr(AlexaAPI, "get_wake_words", AsyncMock(return_value=models))
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_non_success_status_never_polls(monkeypatch, login, model):
    response = Response({})
    response.status = 403
    get = AsyncMock(return_value=[model])
    monkeypatch.setattr(AlexaAPI, "get_wake_words", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=response))
    assert not await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    get.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirmation_ignores_invalid_models(monkeypatch, login, model):
    wrong_serial = {**model, "deviceSerialNumber": "OTHER", "wakeWord": "ECHO"}
    updated = {**model, "wakeWord": "ECHO"}
    get = AsyncMock(side_effect=[[model], None, [None, wrong_serial], [updated]])
    monkeypatch.setattr(AlexaAPI, "get_wake_words", get)
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response({}))
    )
    monkeypatch.setattr("alexapy.alexaapi.asyncio.sleep", AsyncMock())
    assert await AlexaAPI.set_wake_word(login, "SERIAL", "ECHO")
    assert get.await_count == 4


@pytest.mark.asyncio
async def test_wake_word_is_normalized_to_api_case(monkeypatch, login, model):
    """A lower case word, as returned by find_wake_word(), is sent upper case."""
    get = AsyncMock(side_effect=[[model], [{**model, "wakeWord": "ECHO"}]])
    request = AsyncMock(return_value=Response({}))
    monkeypatch.setattr(AlexaAPI, "get_wake_words", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    monkeypatch.setattr("alexapy.alexaapi.asyncio.sleep", AsyncMock())
    assert await AlexaAPI.set_wake_word(login, "SERIAL", " echo ")
    request.assert_awaited_once_with(
        "put", login, "/api/wake-word/SERIAL", data={**model, "wakeWord": "ECHO"}
    )


@pytest.mark.asyncio
async def test_lower_case_current_word_is_unchanged(monkeypatch, login, model):
    """Requesting the current word in another case does not write."""
    monkeypatch.setattr(AlexaAPI, "get_wake_words", AsyncMock(return_value=[model]))
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.set_wake_word(login, "SERIAL", "alexa")
    request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("word", ["", "  ", None])
async def test_blank_wake_word_never_reads_or_writes(monkeypatch, login, word):
    """A blank wake word is rejected before any request."""
    get = AsyncMock()
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "get_wake_words", get)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert not await AlexaAPI.set_wake_word(login, "SERIAL", word)
    get.assert_not_awaited()
    request.assert_not_awaited()
