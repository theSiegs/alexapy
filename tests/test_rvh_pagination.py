"""Regression tests for bounded RVH pagination and last_called selection."""

import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI


class FakeResponse:
    status = 200
    url = "https://www.amazon.ca/alexa-privacy/apd/rvh/customer-history-records-v2"
    text = ""

    def __init__(self, payload):
        self.payload = payload

    async def json(self, content_type=None):
        return self.payload


def record(text="Alexa, What is the date?", *, serial="KITCHEN", kind="VOICE"):
    return {
        "recordKey": f"customer#id#DOT#{serial}",
        "timestamp": 123,
        "utteranceType": kind,
        "voiceHistoryRecordItems": [
            {"recordItemType": "CUSTOMER_TRANSCRIPT", "transcriptText": text},
            {"recordItemType": "ALEXA_RESPONSE", "transcriptText": "October 9"},
        ],
    }


def page(records, token=None):
    return FakeResponse(
        {"customerHistoryRecords": records, "encodedRequestToken": token}
    )


@pytest.fixture
def rvh(monkeypatch):
    login = SimpleNamespace(
        url="amazon.ca",
        email="test@example.com",
        csrf_token="csrf",
        csrf_token_created_at=int(time.time()),
        get_csrf_token=AsyncMock(return_value="fresh-csrf"),
    )
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    monkeypatch.setattr(AlexaAPI, "find_wake_word", AsyncMock(return_value="Alexa"))
    return login, request


async def test_last_called_follows_token_and_stops_at_usable_activity(rvh):
    login, request = rvh
    request.side_effect = [
        page([record(""), record(kind="DEVICE_ARBITRATION")], "opaque+/=token"),
        page([record(serial=""), record(), record("older")], "unused"),
    ]
    assert await AlexaAPI.get_last_device_serial(login, items=30) == {
        "serialNumber": "KITCHEN",
        "timestamp": 123,
        "summary": "What is the date?",
        "response": "October 9",
        "personsInfo": [],
    }
    assert request.await_count == 2
    first, second = request.await_args_list
    assert first.kwargs["data"] == {"previousRequestToken": None}
    assert second.kwargs["data"] == {"previousRequestToken": "opaque+/=token"}
    assert first.kwargs["query"] == second.kwargs["query"]
    assert first.kwargs["query"]["maxRecordSize"] == 30
    assert first.kwargs["sub_domain"] == "www"


@pytest.mark.parametrize(
    "activity",
    [
        record(kind="DEVICE_ARBITRATION"),
        record(kind="ASR_TIMEOUT"),
        record(kind="WAKE_WORD_ONLY"),
        record(None),
        record(""),
        record(" \t "),
        record("Alexa, ...?!"),
        record("。！…"),
        record(serial=""),
        record(serial=" \t "),
    ],
)
async def test_last_called_skips_ineligible_activity(rvh, activity):
    login, request = rvh
    request.side_effect = [
        page([activity], "next"),
        page([activity, record()], "unused"),
    ]

    result = await AlexaAPI.get_last_device_serial(login)

    assert result["summary"] == "What is the date?"
    assert request.await_count == 2


@pytest.mark.parametrize(
    "summary",
    ["Éteins la lumière", "電気を消して。", "أطفئ الضوء"],
)
async def test_last_called_accepts_international_commands(rvh, summary):
    login, request = rvh
    request.return_value = page([record(summary)], "unused")

    result = await AlexaAPI.get_last_device_serial(login)

    assert result["summary"] == summary
    request.assert_awaited_once()


async def test_history_default_preserves_single_page_and_normalization(rvh):
    login, request = rvh
    request.return_value = page([record()], "next")
    result = await AlexaAPI.get_customer_history_records(login, 100, 200, 5)
    assert request.await_count == 1
    assert result[0]["description"] == {"summary": "What is the date?"}
    assert result[0]["alexaResponse"] == "October 9"
    assert result[0]["deviceType"] == "DOT"
    assert request.await_args.kwargs["query"] == {
        "startTime": 100,
        "endTime": 200,
        "recordType": "VOICE_HISTORY",
        "maxRecordSize": 5,
    }


@pytest.mark.parametrize("token", [None, "", 123, ["bad"]])
async def test_missing_or_invalid_token_ends_search(rvh, token):
    login, request = rvh
    request.return_value = page([], token)
    assert await AlexaAPI.get_last_device_serial(login) is None
    assert request.await_count == 1


async def test_empty_page_can_continue(rvh):
    login, request = rvh
    request.side_effect = [page([], "next"), page([record()])]
    assert (await AlexaAPI.get_last_device_serial(login))["serialNumber"] == "KITCHEN"
    assert request.await_count == 2


async def test_usable_first_page_does_not_fetch_next_page(rvh):
    login, request = rvh
    request.return_value = page([record()], "next")
    assert (await AlexaAPI.get_last_device_serial(login))["summary"] == (
        "What is the date?"
    )
    assert request.await_count == 1


@pytest.mark.parametrize(
    "response_items, expected",
    [
        ([], ""),
        (
            [{"recordItemType": "TTS_REPLACEMENT_TEXT", "transcriptText": "Today"}],
            "Today",
        ),
        (
            [
                {"recordItemType": "ALEXA_RESPONSE", "transcriptText": "Today"},
                {
                    "recordItemType": "TTS_REPLACEMENT_TEXT",
                    "transcriptText": "October 9",
                },
            ],
            "Today, October 9",
        ),
    ],
)
async def test_last_called_preserves_normalized_response(rvh, response_items, expected):
    login, request = rvh
    activity = record()
    activity["voiceHistoryRecordItems"] = (
        activity["voiceHistoryRecordItems"][:1] + response_items
    )
    request.return_value = page([activity])
    result = await AlexaAPI.get_last_device_serial(login)
    assert result["response"] == expected
    assert result["summary"] == "What is the date?"


@pytest.mark.parametrize("status", [204, 403, 500])
async def test_http_failure_ends_search(rvh, status):
    login, request = rvh
    response = page([record()], "next")
    response.status = status
    request.return_value = response
    assert await AlexaAPI.get_last_device_serial(login) is None
    assert request.await_count == 1


async def test_invalid_json_ends_search(rvh):
    login, request = rvh
    response = page([], "next")
    response.json = AsyncMock(side_effect=ValueError("invalid JSON"))
    request.return_value = response
    assert await AlexaAPI.get_last_device_serial(login) is None
    assert request.await_count == 1


@pytest.mark.parametrize("tokens", [["a", "a"], ["a", "b", "a"]])
async def test_duplicate_and_cyclic_tokens_stop(rvh, tokens):
    login, request = rvh
    request.side_effect = [page([], token) for token in tokens]
    assert await AlexaAPI.get_last_device_serial(login) is None
    assert request.await_count == len(tokens)


async def test_last_called_stops_after_ten_pages(rvh):
    login, request = rvh
    request.side_effect = [page([], str(i)) for i in range(10)]
    assert await AlexaAPI.get_last_device_serial(login) is None
    assert request.await_count == 10


@pytest.mark.parametrize("limit, expected", [(0, 1), (2, 2), (100, 10)])
async def test_explicit_page_limit_is_bounded(rvh, limit, expected):
    login, request = rvh
    request.side_effect = [page([record()], str(i)) for i in range(expected)]
    result = await AlexaAPI.get_customer_history_records(login, max_pages=limit)
    assert len(result) == expected
    assert request.await_count == expected


@pytest.mark.parametrize(
    "response",
    [None, FakeResponse({}), FakeResponse({"customerHistoryRecords": {}})],
)
async def test_invalid_response_returns_none(rvh, response):
    login, request = rvh
    request.return_value = response
    assert await AlexaAPI.get_customer_history_records(login, max_pages=10) is None
    assert request.await_count == 1


async def test_later_failed_page_does_not_return_partial_history(rvh):
    login, request = rvh
    request.side_effect = [page([record()], "next"), None]
    assert await AlexaAPI.get_customer_history_records(login, max_pages=10) is None


async def test_null_records_preserves_empty_result(rvh):
    login, request = rvh
    request.return_value = page(None)
    assert await AlexaAPI.get_customer_history_records(login) == []


async def test_csrf_refreshed_once_for_all_pages(rvh):
    login, request = rvh
    login.csrf_token = None
    request.side_effect = [page([], "next"), page([record()])]
    await AlexaAPI.get_last_device_serial(login)
    login.get_csrf_token.assert_awaited_once()
    for call in request.await_args_list:
        assert call.kwargs["additional_headers"]["anti-csrftoken-a2z"] == "fresh-csrf"


async def test_default_start_time_is_seven_days_ago(rvh, monkeypatch):
    login, request = rvh
    now = 1791853000
    monkeypatch.setattr("alexapy.alexaapi.time.time", lambda: now)
    request.return_value = page([])
    await AlexaAPI.get_customer_history_records(login)
    assert (
        request.await_args.kwargs["query"]["startTime"] == (now - 7 * 24 * 3600) * 1000
    )


@pytest.mark.parametrize(
    "pages, reason",
    [
        ([page([record()])], "usable activity found"),
        ([page([])], "no continuation token"),
        ([page([], 123)], "invalid continuation token type"),
        (
            [page([], "private-token"), page([], "private-token")],
            "repeated continuation token",
        ),
        ([page([], "private-token")], "page limit reached"),
        ([None], "invalid or missing response"),
        ([page(None)], "null or missing customerHistoryRecords"),
        ([page({})], "invalid customerHistoryRecords type"),
    ],
)
async def test_logs_page_counts_and_stop_reason(rvh, caplog, pages, reason):
    login, request = rvh
    request.side_effect = pages
    with caplog.at_level(logging.DEBUG, logger="alexapy.alexaapi"):
        await AlexaAPI.get_customer_history_records(
            login, max_pages=len(pages), stop_on_usable_activity=True
        )
    assert f"pages={len(pages)}" in caplog.text
    assert f"reason={reason}" in caplog.text
    assert "private-token" not in caplog.text
    assert "What is the date?" not in caplog.text
    if pages[0] is not None and isinstance(
        pages[0].payload["customerHistoryRecords"], list
    ):
        assert f"RVH page 1/{len(pages)}: records=" in caplog.text
