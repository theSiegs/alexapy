"""Public RVH page API regression tests, extending the !492 fixtures."""

import asyncio
import inspect
from copy import copy

import pytest
from aiohttp import ClientConnectionError
from test_rvh_pagination import page, record, rvh  # noqa: F401

from alexapy.alexaapi import AlexaAPI, HistoryContinuation, HistoryPage
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyLoginError,
    AlexapyTooManyRequestsError,
)


@pytest.fixture
def paged(rvh):  # noqa: F811
    """Bind the existing RVH fixture to a real session identity."""
    login, request = rvh
    login.session = object()
    return login, request


async def test_resume_freezes_query_and_normalizes(paged):
    login, request = paged
    request.side_effect = [page([record()], "opaque"), page([record("older")])]
    first = await AlexaAPI.get_customer_history_page(login, 100, 200, 7)
    assert isinstance(first, HistoryPage)
    assert isinstance(first.continuation, HistoryContinuation)
    assert first.status == "success"
    assert first.records[0]["description"]["summary"] == "What is the date?"
    second = await AlexaAPI.get_customer_history_page(
        login, continuation=first.continuation
    )
    assert second.status == "exhausted"
    assert second.continuation is None
    assert second.records[0]["description"]["summary"] == "older"
    a, b = request.await_args_list
    assert a.kwargs["query"] == b.kwargs["query"]
    assert b.kwargs["data"] == {"previousRequestToken": "opaque"}
    assert "opaque" not in repr(first.continuation)


@pytest.mark.parametrize(
    "raw_key",
    ["customer#123#DOT#KITCHEN", "customer#123#DOT#KITCHEN#extra##tail"],
)
async def test_record_key_preserved_with_legacy_consumer_compatibility(paged, raw_key):
    login, request = paged
    raw = record()
    raw["recordKey"] = raw_key
    request.return_value = page([raw])

    result = await AlexaAPI.get_customer_history_page(login)
    assert result.status == "exhausted"
    normalized = result.records[0]
    assert normalized["recordKey"] == raw_key
    assert normalized["deviceType"] == "DOT"
    assert normalized["deviceSerialNumber"] == "KITCHEN"
    assert await AlexaAPI.get_customer_history_records(login) == [normalized]
    assert await AlexaAPI.get_last_device_serial(login) == {
        "serialNumber": "KITCHEN",
        "timestamp": 123,
        "summary": "What is the date?",
        "response": "October 9",
        "personsInfo": [],
    }


async def test_absent_record_key_is_not_introduced(paged):
    login, request = paged
    raw = record()
    del raw["recordKey"]
    request.return_value = page([raw])

    result = await AlexaAPI.get_customer_history_page(login)
    assert result.status == "exhausted"
    normalized = result.records[0]
    assert "recordKey" not in normalized
    assert normalized["deviceType"] is None
    assert normalized["deviceSerialNumber"] is None
    assert await AlexaAPI.get_customer_history_records(login) == [normalized]
    assert await AlexaAPI.get_last_device_serial(login) is None


@pytest.mark.parametrize("present", [False, True])
async def test_optional_customer_identity_is_preserved(paged, present):
    login, request = paged
    raw = record()
    if present:
        raw["customerId"] = "rvh-profile"
    request.return_value = page([raw])

    normalized = (await AlexaAPI.get_customer_history_page(login)).records[0]
    assert ("customerId" in normalized) is present
    if present:
        assert normalized["customerId"] == "rvh-profile"
    assert await AlexaAPI.get_customer_history_records(login) == [normalized]


async def test_empty_page_can_continue(paged):
    login, request = paged
    request.side_effect = [page([], "next"), page([])]
    first = await AlexaAPI.get_customer_history_page(login)
    assert first.status == "success" and first.records == []
    assert (
        await AlexaAPI.get_customer_history_page(login, continuation=first.continuation)
    ).status == "exhausted"


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"domain": " SmartHome ", "intent": "TurnOn", "skillName": "My Skill"},
        {"domain": "SmartHome"},
        {"intent": "TurnOn"},
        {"skillName": "My Skill"},
        {"domain": None, "intent": "", "skillName": False},
    ],
)
async def test_page_preserves_optional_diagnostic_metadata(paged, metadata):
    login, request = paged
    raw = record()
    raw.update(metadata)
    request.return_value = page([raw])

    result = await AlexaAPI.get_customer_history_page(login)

    assert result.status == "exhausted"
    assert len(result.records) == 1
    normalized = result.records[0]
    for field in ("domain", "intent", "skillName"):
        if field in metadata:
            assert normalized[field] == metadata[field]
            assert type(normalized[field]) is type(metadata[field])
        else:
            assert field not in normalized
    assert normalized["description"] == {"summary": "What is the date?"}
    assert normalized["alexaResponse"] == "October 9"


@pytest.mark.parametrize("tokens", [["a", "a"], ["a", "b", "a"], [123], [["invalid"]]])
async def test_invalid_and_cyclic_tokens_are_errors(paged, tokens):
    login, request = paged
    request.side_effect = [page([], token) for token in tokens]
    cursor = None
    for _ in tokens:
        result = await AlexaAPI.get_customer_history_page(login, continuation=cursor)
        cursor = result.continuation
    assert result.status == "error"
    assert result.records == []
    assert cursor is None


@pytest.mark.parametrize(
    "change", ["login", "session", "domain", "account", "start", "end", "size"]
)
async def test_scope_and_query_mismatch_make_no_request(paged, change):
    login, request = paged
    request.return_value = page([], "next")
    first = await AlexaAPI.get_customer_history_page(login, 100, 200, 7)
    cursor = first.continuation
    kwargs = {}
    if change == "login":
        login = copy(login)
    elif change == "session":
        login.session = object()
    elif change == "domain":
        login.url = "amazon.com"
    elif change == "account":
        login.email = "another@example.com"
    else:
        kwargs[
            {"start": "start_time", "end": "end_time", "size": "max_record_size"}[
                change
            ]
        ] = 999
    result = await AlexaAPI.get_customer_history_page(
        login, continuation=cursor, **kwargs
    )
    assert result.status == "error"
    assert request.await_count == 1


async def test_failed_page_can_retry_same_continuation(paged):
    login, request = paged
    request.side_effect = [page([], "next"), None, page([record()])]
    first = await AlexaAPI.get_customer_history_page(login)
    failed = await AlexaAPI.get_customer_history_page(
        login, continuation=first.continuation
    )
    assert failed.status == "error" and failed.continuation is first.continuation
    recovered = await AlexaAPI.get_customer_history_page(
        login, continuation=failed.continuation
    )
    assert recovered.status == "exhausted"
    assert (
        request.await_args_list[1].kwargs["data"]
        == request.await_args_list[2].kwargs["data"]
    )


@pytest.mark.parametrize(
    "raw, token, status",
    [
        (None, None, "exhausted"),
        (None, "next", "error"),
        ({}, None, "error"),
        ([123], None, "error"),
    ],
)
async def test_invalid_records_not_mistaken_for_exhaustion(paged, raw, token, status):
    login, request = paged
    request.return_value = page(raw, token)
    assert (await AlexaAPI.get_customer_history_page(login)).status == status


async def test_defaults_and_unknown_types_are_not_filtered(paged, monkeypatch):
    login, request = paged
    monkeypatch.setattr("alexapy.alexaapi.time.time", lambda: 1_800_000_000)
    request.return_value = page([record(kind="UNKNOWN")])
    result = await AlexaAPI.get_customer_history_page(login)
    assert result.records[0]["utteranceType"] == "UNKNOWN"
    assert (
        request.await_args.kwargs["query"]["startTime"]
        == (1_800_000_000 - 7 * 86400) * 1000
    )


def test_legacy_signatures_unchanged():
    assert str(inspect.signature(AlexaAPI.get_customer_history_records)).startswith(
        "(login:"
    )
    assert list(
        inspect.signature(AlexaAPI.get_customer_history_records).parameters
    ) == [
        "login",
        "start_time",
        "end_time",
        "max_record_size",
        "max_pages",
        "stop_on_usable_activity",
    ]
    assert list(inspect.signature(AlexaAPI.get_last_device_serial).parameters) == [
        "login",
        "items",
    ]


async def test_legacy_early_stop_does_not_normalize_later_bad_record(paged):
    login, request = paged
    request.return_value = page([record(), {"voiceHistoryRecordItems": [None]}], "next")
    result = await AlexaAPI.get_customer_history_records(
        login, stop_on_usable_activity=True
    )
    assert len(result) == 1


async def test_more_than_ten_resumed_pages(paged):
    login, request = paged
    request.side_effect = [page([], f"token-{i}") for i in range(25)] + [
        page([record()])
    ]
    cursor = None
    for _ in range(26):
        result = await AlexaAPI.get_customer_history_page(login, continuation=cursor)
        cursor = result.continuation
    assert result.status == "exhausted"
    assert len(result.records) == 1
    assert request.await_count == 26


async def test_session_change_during_request_rejects_cursor(paged):
    login, request = paged

    async def reply(*args, **kwargs):
        login.session = object()
        return page([record()], "invalid-for-new-session")

    request.side_effect = reply
    result = await AlexaAPI.get_customer_history_page(login)
    assert result.status == "error"
    assert result.continuation is None


@pytest.mark.parametrize("stage", ["csrf", "request", "normalize"])
async def test_cancellation_propagates_and_cursor_can_be_reused(
    paged, monkeypatch, stage
):
    login, request = paged
    request.return_value = page([], "saved")
    cursor = (await AlexaAPI.get_customer_history_page(login)).continuation
    if stage == "csrf":
        login.csrf_token = None
        login.get_csrf_token.side_effect = asyncio.CancelledError
    elif stage == "request":
        request.side_effect = asyncio.CancelledError
    else:
        request.return_value = page([record()])
        monkeypatch.setattr(AlexaAPI, "find_wake_word", cancel_wake_word)
    with pytest.raises(asyncio.CancelledError):
        await AlexaAPI.get_customer_history_page(login, continuation=cursor)
    login.csrf_token = "csrf"
    request.side_effect = None
    request.return_value = page([])
    assert (
        await AlexaAPI.get_customer_history_page(login, continuation=cursor)
    ).status == "exhausted"


async def cancel_wake_word(*args):
    raise asyncio.CancelledError


@pytest.mark.parametrize("error", [AlexapyLoginError, AlexapyTooManyRequestsError])
async def test_authentication_and_throttle_exceptions_reach_caller(paged, error):
    login, request = paged
    request.side_effect = error("test")
    with pytest.raises(error):
        await AlexaAPI.get_customer_history_page(login)


@pytest.mark.parametrize(
    "bad_record",
    [
        {"recordKey": 12},
        {"voiceHistoryRecordItems": [None]},
        {
            "voiceHistoryRecordItems": [
                {"recordItemType": "CUSTOMER_TRANSCRIPT", "transcriptText": 42}
            ]
        },
    ],
)
async def test_malformed_nested_records_reject_whole_page(paged, bad_record):
    login, request = paged
    request.return_value = page([record(), bad_record], "next")
    result = await AlexaAPI.get_customer_history_page(login)
    assert result.status == "error" and result.records == []
    assert result.continuation is None


@pytest.mark.parametrize("change", ["session", "email", "url"])
async def test_scope_change_during_normalization_rejects_records(
    paged, monkeypatch, change
):
    login, request = paged
    request.return_value = page([record()], "next")

    async def wake_word(*args):
        setattr(login, change, object() if change == "session" else "changed")
        return "Alexa"

    monkeypatch.setattr(AlexaAPI, "find_wake_word", wake_word)
    result = await AlexaAPI.get_customer_history_page(login)
    assert result.status == "error"
    assert result.records == []
    assert result.continuation is None


@pytest.mark.parametrize("change", ["session", "email", "url"])
async def test_scope_change_during_header_refresh_sends_no_cursor(paged, change):
    login, request = paged
    request.return_value = page([], "saved")
    cursor = (await AlexaAPI.get_customer_history_page(login)).continuation
    login.csrf_token = None

    async def refresh():
        setattr(login, change, object() if change == "session" else "changed")
        return "fresh-csrf"

    login.get_csrf_token.side_effect = refresh
    result = await AlexaAPI.get_customer_history_page(login, continuation=cursor)
    assert result.status == "error" and result.continuation is None
    assert request.await_count == 1


async def test_connection_failures_use_the_alexapy_error(paged):
    login, request = paged
    request.side_effect = ClientConnectionError("down")
    with pytest.raises(AlexapyConnectionError):
        await AlexaAPI.get_customer_history_page(login)
