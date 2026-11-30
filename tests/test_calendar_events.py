"""Calendar read API tests grounded in the Alexa Android request and response shapes."""

import asyncio
import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI
from alexapy.alexahttp2 import HTTP2EchoClient
from alexapy.const import PITANGUI_API_USER_AGENT
from alexapy.errors import AlexapyConnectionError, AlexapyLoginError


class Response:
    """Minimal aiohttp response stand-in."""

    status = 200
    url = "https://na-api-alexa.amazon.com/api/calendar"

    def __init__(self, body):
        self.body = body

    async def json(self, **kwargs):
        return self.body


def login():
    """Only the account identity needed by the Calendar API."""
    return SimpleNamespace(customer_id="customer-1")


START = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
END = datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC)
PROFILE = {"data": {"account": {"customerId": "amzn1.account.legacy"}}}


async def test_events_use_signed_in_identity_and_fetch_complete_pages(monkeypatch):
    events = [{"id": str(n), "futureField": {"unchanged": [1, 2]}} for n in range(140)]
    request = AsyncMock(
        side_effect=[
            Response(PROFILE),
            Response(
                {
                    "events": events[:100],
                    "totalEventCount": 140,
                    "paginationToken": "next",
                }
            ),
            Response(
                {
                    "events": events[100:],
                    "totalEventCount": 140,
                    "paginationToken": None,
                }
            ),
        ]
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_events(login(), START, END) == events

    identity, page1, page2 = request.await_args_list
    assert identity.args[0] == "post"
    assert identity.args[2] == "/api/profile/graphql"
    assert identity.kwargs["data"]["operationName"] == (
        "ElementsRemindersAlarmsTimers_listProfiles"
    )
    for request_call in (page1, page2):
        assert request_call.args[2] == (
            "/api/calendar/events/getEvents/amzn1.account.legacy"
        )
        assert request_call.kwargs["use_discovered_api_base"] is True
        # This is a WEB_API cookie request, not a separate OAuth transport.
        assert "additional_headers" not in request_call.kwargs


async def test_events_use_millisecond_dates_and_app_query(monkeypatch):
    parameters = []

    async def fake_request(method, account, path, **kwargs):
        if path == "/api/profile/graphql":
            return Response(PROFILE)
        parameters.append(dict(kwargs["query"]))
        return Response({"events": [], "paginationToken": None})

    monkeypatch.setattr(AlexaAPI, "_static_request", fake_request)
    pacific = datetime.timezone(-datetime.timedelta(hours=8))
    start = datetime.datetime(2026, 11, 28, 9, 30, tzinfo=pacific)
    end = start + datetime.timedelta(days=1)
    assert await AlexaAPI.get_calendar_events(login(), start, end) == []
    assert parameters == [
        {
            "startDateTime": str(int(start.timestamp() * 1000)),
            "endDateTime": str(int(end.timestamp() * 1000)),
            "pageSize": "250",
            "pagingBackward": "false",
            "includeMetadata": "true",
        }
    ]


@pytest.mark.parametrize(
    "first, second",
    [
        (START.replace(tzinfo=None), END),
        (START, END.replace(tzinfo=None)),
        (START, START),
        (END, START),
        (1, 2),
    ],
)
async def test_events_reject_invalid_dates(monkeypatch, first, second):
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    with pytest.raises(ValueError, match="timezone-aware"):
        await AlexaAPI.get_calendar_events(login(), first, second)
    request.assert_not_awaited()


@pytest.mark.parametrize(
    "pages",
    [
        [Response({"events": None})],
        [Response({"events": []}), Response({"events": []})],  # no implicit extra page
        [Response({"events": [{"id": "x"}], "paginationToken": 4})],
        [Response({"events": ["unknown record"]})],
        [
            Response({"events": [{"id": "x"}], "paginationToken": "same"}),
            Response({"events": [{"id": "y"}], "paginationToken": "same"}),
        ],
    ],
)
async def test_event_pagination_rejects_invalid_or_incomplete_data(monkeypatch, pages):
    request = AsyncMock(side_effect=[Response(PROFILE), *pages])
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    result = await AlexaAPI.get_calendar_events(login(), START, END)
    if len(pages) == 2 and not pages[0].body.get("paginationToken"):
        assert result == []
    else:
        assert result is None


async def test_events_dont_return_partial_success(monkeypatch):
    request = AsyncMock(
        side_effect=[
            Response(PROFILE),
            Response({"events": [{"id": "first"}], "paginationToken": "next"}),
            None,
        ]
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_events(login(), START, END) is None


async def test_events_missing_identity_returns_unavailable(monkeypatch):
    request = AsyncMock(return_value=Response({"data": {"account": {}}}))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_events(login(), START, END) is None
    request.assert_awaited_once()


async def test_event_detail_uses_fields_from_list_record(monkeypatch):
    event = {
        "id": "a/b?",
        "calendarId": "calendar",
        "calendarAccountId": "account",
        "recurrence": {"unknown": True},
    }
    detail = {"id": "a/b?", "futureDetails": [1, 2, 3]}
    request = AsyncMock(return_value=Response({"event": detail}))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_event(login(), event) == detail
    request.assert_awaited_once_with(
        "get",
        login(),
        "/api/calendar/events/getEvent/a%2Fb%3F",
        query={
            "calendarId": "calendar",
            "generatedAccountId": "account",
            "includeMetadata": "true",
        },
        use_discovered_api_base=True,
    )


@pytest.mark.parametrize(
    "event",
    [
        None,
        {},
        {"id": "x", "calendarId": "y"},
        {"id": "x", "calendarId": "y", "calendarAccountId": 3},
    ],
)
async def test_event_detail_requires_event_record(monkeypatch, event):
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    with pytest.raises(ValueError):
        await AlexaAPI.get_calendar_event(login(), event)
    request.assert_not_awaited()


async def test_calendar_accounts_preserve_metadata(monkeypatch):
    body = {"accountList": [{"calendarProvider": "Potato", "expired": False}]}
    request = AsyncMock(return_value=Response(body))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_accounts(login()) == body
    assert request.await_args.args[2] == "/api/calendar/accounts"
    assert request.await_args.kwargs["query"]["customerId"] == "customer-1"


async def test_schedule_defaults_to_one_minute_poll(monkeypatch):
    request = AsyncMock(
        return_value=Response({"scheduleItemList": [], "paginationToken": None})
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert (await AlexaAPI.get_calendar_schedule(login()))["scheduleItemList"] == []
    query = request.await_args.kwargs["query"]
    start = datetime.datetime.fromisoformat(
        query["startDateTime"].replace("Z", "+00:00")
    )
    end = datetime.datetime.fromisoformat(query["endDateTime"].replace("Z", "+00:00"))
    assert end - start == datetime.timedelta(minutes=1)
    assert query["includeAccountMetadata"] == "true"


async def test_schedule_includes_reminders_and_follows_calendar_cursor(monkeypatch):
    reminders = [{"type": "REMINDER", "id": "same", "occurrence": i} for i in range(22)]
    events = [{"type": "CALENDAR", "id": "same", "occurrence": i} for i in range(5)]
    metadata = {"totalEventCount": 5, "calendarAccountsMetadata": [1]}
    request = AsyncMock(
        side_effect=[
            Response(
                {
                    "scheduleItemList": [*reminders, events[0]],
                    "paginationToken": "next",
                    "calendarScheduleResponseMetadata": metadata,
                }
            ),
            Response(
                {
                    "scheduleItemList": events[1:],
                    "paginationToken": None,
                    "calendarScheduleResponseMetadata": {"changedOnLaterPage": True},
                }
            ),
        ]
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    result = await AlexaAPI.get_calendar_schedule(login(), START, END)
    assert result["scheduleItemList"] == [*reminders, *events]
    assert result["calendarScheduleResponseMetadata"] == metadata
    assert result["paginationToken"] is None
    assert request.await_count == 2


@pytest.mark.parametrize(
    "page",
    [
        {"scheduleItemList": None},
        {"scheduleItemList": [{"id": "a"}], "paginationToken": ["bad"]},
    ],
)
async def test_schedule_rejects_unusable_responses(monkeypatch, page):
    request = AsyncMock(return_value=Response(page))
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_schedule(login(), START, END) is None


async def test_schedule_rejects_repeated_cursor(monkeypatch):
    request = AsyncMock(
        return_value=Response({"scheduleItemList": [], "paginationToken": "loop"})
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    assert await AlexaAPI.get_calendar_schedule(login(), START, END) is None
    assert request.await_count == 2


async def test_schedule_requires_both_aware_dates(monkeypatch):
    request = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    with pytest.raises(ValueError):
        await AlexaAPI.get_calendar_schedule(login(), START, None)
    request.assert_not_awaited()


@pytest.mark.parametrize(
    "commands,expected",
    [
        (["PUSH_CALENDAR_SCHEDULE_UPDATE"], True),
        (["PUSH_VOLUME_CHANGE", "PUSH_CALENDAR_SCHEDULE_UPDATE"], True),
        (["PUSH_NOTIFICATION_CHANGE"], False),
        ([], False),
    ],
)
def test_calendar_push_on_http2_directives(commands, expected):
    directive = {
        "directive": {
            "payload": {
                "renderingUpdates": [
                    {"resourceMetadata": json.dumps({"command": command})}
                    for command in commands
                ]
            }
        }
    }
    assert AlexaAPI.is_calendar_schedule_update(directive) is expected


@pytest.mark.parametrize(
    "message",
    [
        {"command": "PUSH_CALENDAR_SCHEDULE_UPDATE"},
        SimpleNamespace(json_payload={"command": "PUSH_CALENDAR_SCHEDULE_UPDATE"}),
        {"directive": {"payload": {"command": "PUSH_CALENDAR_SCHEDULE_UPDATE"}}},
        None,
    ],
)
def test_calendar_push_rejects_legacy_or_non_directive_payloads(message):
    assert not AlexaAPI.is_calendar_schedule_update(message)


@pytest.mark.asyncio
async def test_calendar_update_survives_chunked_http2_transport():
    """The real HTTP/2 decoder delivers an envelope consumed by the API helper."""
    account = SimpleNamespace(session=object(), url="amazon.com", access_token="test")
    callback = AsyncMock()
    client = HTTP2EchoClient(account, callback, AsyncMock(), AsyncMock(), AsyncMock())
    directive = {
        "directive": {
            "payload": {
                "renderingUpdates": [
                    {
                        "resourceMetadata": json.dumps(
                            {"command": "PUSH_CALENDAR_SCHEDULE_UPDATE"}
                        )
                    }
                ]
            }
        }
    }
    body = "--------test-boundary\r\nContent-Type: application/json\r\n\r\n"
    body += json.dumps(directive) + "\r\n"
    try:
        for offset in range(0, len(body), 13):
            await client.on_message(body[offset : offset + 13])
        await asyncio.sleep(0)
        callback.assert_awaited_once()
        assert AlexaAPI.is_calendar_schedule_update(callback.await_args.args[0])
    finally:
        await client.client.aclose()


def test_calendar_and_list_notifications_share_http2_metadata_decoder():
    list_command = {
        "command": "PUSH_LIST_CHANGE",
        "payload": {"listId": "list-1", "eventName": "listUpdated"},
    }
    message = {
        "directive": {
            "payload": {
                "renderingUpdates": [
                    {"resourceMetadata": "invalid JSON"},
                    {"resourceMetadata": json.dumps(list_command)},
                    {"resourceMetadata": ["not a command"]},
                    {"resourceMetadata": {"command": "PUSH_CALENDAR_SCHEDULE_UPDATE"}},
                ]
            }
        }
    }
    assert AlexaAPI.is_calendar_schedule_update(message)
    assert AlexaAPI.parse_list_changes(message) == [
        {"listId": "list-1", "eventName": "listUpdated", "command": "PUSH_LIST_CHANGE"}
    ]


def test_calendar_push_ignores_malformed_http2_updates():
    directive = {
        "directive": {
            "payload": {
                "renderingUpdates": [
                    None,
                    {"resourceMetadata": "{invalid"},
                    {
                        "resourceMetadata": json.dumps(
                            {"command": "PUSH_NOTIFICATION_CHANGE"}
                        )
                    },
                ]
            }
        }
    }
    assert not AlexaAPI.is_calendar_schedule_update(directive)


class RouteResponse:
    """Minimal transport response for discovered-host retry tests."""

    def __init__(self, status=200, body=""):
        self.status = status
        self.reason = "OK" if status == 200 else "Error"
        self.content_type = "application/json"
        self.request_info = SimpleNamespace(
            method="GET", url="https://example.invalid/"
        )
        self._body = body

    async def text(self):
        return self._body


def route_login(responses):
    """Create a web-authenticated login stub with a real request header profile."""
    return SimpleNamespace(
        url="amazon.com",
        email="example@example.invalid",
        _ssl=True,
        _headers={"Cookie": "session=fake", "csrf": "fake"},
        session=SimpleNamespace(closed=False, get=AsyncMock(side_effect=responses)),
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        _rate_retry_inflight=False,
        _refresh_session_if_expired=AsyncMock(),
        test_loggedin=AsyncMock(return_value=True),
    )


@pytest.mark.asyncio
async def test_discovered_web_host_is_used_on_401_retry(monkeypatch):
    """A 401 retry must not fall back to the old alexa.amazon.com host."""
    login_obj = route_login([RouteResponse(401), RouteResponse(200)])
    base = AsyncMock(return_value="https://na-api-alexa.amazon.com")
    monkeypatch.setattr(AlexaAPI, "_get_alexa_api_base", base)
    returned = await AlexaAPI._static_request(
        "get", login_obj, "/api/calendar/accounts", use_discovered_api_base=True
    )
    assert returned.status == 200
    assert login_obj.session.get.await_count == 2
    assert base.await_count == 1
    urls = [str(call.args[0]) for call in login_obj.session.get.await_args_list]
    assert urls == ["https://na-api-alexa.amazon.com/api/calendar/accounts"] * 2
    assert all(
        call.kwargs["headers"]["User-Agent"] == PITANGUI_API_USER_AGENT
        for call in login_obj.session.get.await_args_list
    )


@pytest.mark.asyncio
async def test_discovered_web_host_survives_rate_limit_retry(monkeypatch):
    """Retry throttling on the same regional host, without a network delay."""
    login_obj = route_login([RouteResponse(429, "Rate exceeded"), RouteResponse(200)])
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://na-api-alexa.amazon.com"),
    )
    sleep = AsyncMock()
    monkeypatch.setattr("alexapy.alexaapi.asyncio.sleep", sleep)
    returned = await AlexaAPI._static_request(
        "get", login_obj, "/api/calendar/accounts", use_discovered_api_base=True
    )
    assert returned.status == 200
    assert [str(call.args[0]) for call in login_obj.session.get.await_args_list] == [
        "https://na-api-alexa.amazon.com/api/calendar/accounts"
    ] * 2
    assert sleep.await_count == 1
    assert login_obj._rate_retry_inflight is False


@pytest.mark.asyncio
async def test_legacy_static_request_does_not_discover_host(monkeypatch):
    """Existing callers continue using their original website host by default."""
    login_obj = route_login([RouteResponse(200)])
    lookup = AsyncMock()
    monkeypatch.setattr(AlexaAPI, "_get_alexa_api_base", lookup)
    response = await AlexaAPI._static_request("get", login_obj, "/api/test")
    assert response.status == 200
    assert (
        str(login_obj.session.get.await_args.args[0])
        == "https://alexa.amazon.com/api/test"
    )
    lookup.assert_not_awaited()


async def test_detail_errors_do_not_log_the_event(monkeypatch, caplog):
    """A logged failure must not write the event's contents to the log."""
    event = {
        "id": "event-1",
        "calendarId": "private-calendar@example.com",
        "calendarAccountId": "account-1",
        "title": "Private appointment",
        "location": "Private street",
    }
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(side_effect=KeyError("boom"))
    )

    with pytest.raises(AlexapyConnectionError):
        await AlexaAPI.get_calendar_event(login(), event)

    assert "A connection error occurred" in caplog.text
    for private in ("Private appointment", "Private street", "private-calendar"):
        assert private not in caplog.text


@pytest.mark.parametrize("domain", ["amazon.de", "amazon.co.uk"])
async def test_rejecting_api_host_does_not_fail_a_verified_login(monkeypatch, domain):
    """A host that keeps answering 401 returns no data and leaves the login alone."""
    login_obj = route_login([RouteResponse(401), RouteResponse(401)])
    login_obj.url = domain
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://eu-api-alexa.amazon.com"),
    )

    assert (
        await AlexaAPI._static_request(
            "get", login_obj, "/api/calendar/accounts", use_discovered_api_base=True
        )
        is None
    )
    assert login_obj.session.get.await_count == 2
    assert login_obj.status == {"login_successful": True}


async def test_rejecting_api_host_still_fails_an_unverified_login(monkeypatch):
    """When the login check fails too, the 401 is a login failure as before."""
    login_obj = route_login([RouteResponse(401)])
    login_obj.test_loggedin.return_value = False
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://eu-api-alexa.amazon.com"),
    )

    with pytest.raises(AlexapyLoginError):
        await AlexaAPI._static_request(
            "get", login_obj, "/api/calendar/accounts", use_discovered_api_base=True
        )
    assert login_obj.status["login_successful"] is False
