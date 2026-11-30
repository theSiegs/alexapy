"""Exercise the bytecode-derived Syrup v2 list API without network I/O."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI
from alexapy.const import LIST_ITEMS_REQUEST_FAILED, LOGIN_WEBVIEW_USER_AGENT
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyLoginCloseRequested,
    AlexapyLoginError,
    AlexapyTooManyRequestsError,
)

BASE = "https://www.amazon.co.uk/alexashoppinglists/api/v2/lists"
LIST = {"listId": "list/1", "listName": "Groceries", "version": 3}
ITEM = {"itemId": "item?1", "itemName": "Milk", "version": 7, "itemStatus": "ACTIVE"}


class Response:
    """Synthetic service response."""

    def __init__(self, body=None, status=200):
        self.body = body
        self.status = status
        self.reason = "OK"
        self.url = BASE
        self.read = AsyncMock(return_value=b"")
        self.released = False

    def release(self):
        """Record response cleanup."""
        self.released = True

    def close(self):
        """Record closure after a failed response read."""
        self.released = True

    async def json(self, **kwargs):
        """Return synthetic JSON."""
        return self.body


@pytest.fixture
def login():
    """Return an authenticated mock account."""
    return SimpleNamespace(
        url="amazon.co.uk",
        _alexa_lists_retail_domain="amazon.co.uk",
        _oauth_lock=asyncio.Lock(),
        close_requested=False,
        _ssl=None,
        status={"login_successful": True},
        session=SimpleNamespace(
            closed=False,
            post=AsyncMock(return_value=Response({})),
            put=AsyncMock(return_value=Response({})),
            delete=AsyncMock(return_value=Response(status=204)),
        ),
        access_token="test-token",
        expires_in=None,
        stats=None,
    )


@pytest.mark.asyncio
async def test_discover(login):
    login.session.post.return_value = Response({"listInfoList": [LIST]})
    assert await AlexaAPI.get_lists(login) == [LIST]
    args, kwargs = login.session.post.call_args
    assert str(args[0]) == BASE + "/fetch"
    assert not kwargs["allow_redirects"]
    assert kwargs["timeout"].total == 30
    assert kwargs["headers"]["User-Agent"] == LOGIN_WEBVIEW_USER_AGENT
    assert "Authorization" not in kwargs["headers"]
    assert "csrf" not in kwargs["headers"]
    assert kwargs["headers"]["x-amz-access-token"] == "test-token"
    metadata = json.loads(kwargs["headers"]["x-amzn-as-metadata"])
    assert metadata["requestType"] == "ALEXA_APP"
    assert metadata["applicationName"] == "AlexaApp"
    assert metadata["localeInfo"]["marketplaceObfuscatedId"] == "A1F83G8C2ARO7P"
    assert kwargs["json"]["listOwnershipType"] == "OWNED_AND_SHARED_LISTS"
    assert kwargs["json"]["listAttributesToAggregate"] == [
        {"type": "listCategories"},
        {"type": "categoryOverride"},
        {
            "type": "shareableInfo",
            "marketplaceId": "A1F83G8C2ARO7P",
            "clientId": "AlexaApp",
        },
        {"type": "sharedListOwnerInfo"},
        {"type": "collaboratorInfo"},
        {"type": "totalActiveItemsCount"},
    ]
    assert await AlexaAPI.get_lists(login, include_shared=False) == [LIST]
    assert login.session.post.call_args.kwargs["json"]["listOwnershipType"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        Response({"listInfoList": [None]}),
        Response({"listInfoList": {}}),
        Response({}),
        Response(status=403),
        Response(status=302),
    ],
)
async def test_invalid_discovery(login, response):
    login.session.post.return_value = response
    assert await AlexaAPI.get_lists(login) is None


@pytest.mark.asyncio
async def test_list_crud(login):
    result = {"listInfo": LIST}
    login.session.post.return_value = Response(result)
    assert await AlexaAPI.create_list(login, "Groceries") == result
    assert str(login.session.post.call_args.args[0]) == BASE
    assert login.session.post.call_args.kwargs["json"]["listName"] == "Groceries"
    assert await AlexaAPI.get_list(login, "list/1") == result
    assert str(login.session.post.call_args.args[0]) == BASE + "/list%2F1/fetch"
    login.session.put.return_value = Response(result)
    assert (
        await AlexaAPI.update_list(login, "list/1", 3, name="Food", archived=True)
        == result
    )
    assert str(login.session.put.call_args.args[0]) == BASE + "/list%2F1?version=3"
    assert login.session.put.call_args.kwargs["json"] == {
        "listAttributesToUpdate": [
            {"type": "listName", "value": "Food"},
            {"type": "listStatus", "value": "ARCHIVED"},
        ]
    }
    await AlexaAPI.update_list(login, "list/1", 4, archived=False)
    assert login.session.put.call_args.kwargs["json"] == {
        "listAttributesToUpdate": [{"type": "listStatus", "value": "ACTIVE"}]
    }
    assert await AlexaAPI.delete_list(login, "list/1", "v+1")
    assert login.session.delete.call_args.args[0].query["version"] == "v+1"
    assert login.session.delete.call_args.kwargs["json"] is None


@pytest.mark.asyncio
async def test_pagination(login):
    login.session.post.side_effect = [
        Response({"itemInfoList": [ITEM], "nextToken": "opaque+/="}),
        Response({"itemInfoList": [{"itemId": "next"}]}),
    ]
    assert await AlexaAPI.get_list_items(login, "list/1") == [
        ITEM,
        {"itemId": "next"},
    ]
    first, second = login.session.post.call_args_list
    assert str(first.args[0]) == BASE + "/list%2F1/items/fetch?limit=100"
    assert "nextToken" not in first.kwargs["json"]
    assert second.kwargs["json"]["nextToken"] == "opaque+/="
    assert "note" in first.kwargs["json"]["itemAttributesToProject"]
    assert {"type": "categorization"} in first.kwargs["json"][
        "itemAttributesToAggregate"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pages", "max_pages", "expected"),
    [
        ([{"itemInfoList": [], "nextToken": ""}], 10, []),
        ([{"itemInfoList": [], "nextToken": 12}], 10, None),
        ([{"itemInfoList": []}], 10, []),
        ([{"itemInfoList": ["bad"]}], 10, None),
        ([{"itemInfoList": None}], 10, None),
        ([{"itemInfoList": [], "nextToken": "x"}] * 2, 10, None),
        ([{"itemInfoList": [ITEM], "nextToken": "x"}, None], 10, None),
        ([{"itemInfoList": [ITEM], "nextToken": "x"}], 1, None),
    ],
)
async def test_pagination_errors(login, monkeypatch, pages, max_pages, expected):
    monkeypatch.setattr(AlexaAPI, "get_list_items_page", AsyncMock(side_effect=pages))
    assert (
        await AlexaAPI.get_list_items(login, "list/1", max_pages=max_pages) == expected
    )


@pytest.mark.asyncio
async def test_item_crud(login):
    result = {"itemInfo": ITEM}
    login.session.post.return_value = Response(result)
    assert await AlexaAPI.get_list_item(login, "list/1", "item?1") == result
    assert (
        str(login.session.post.call_args.args[0])
        == BASE + "/list%2F1/items/item%3F1/fetch"
    )
    bulk = {"itemInfoList": [ITEM], "failures": [{"errorType": "example"}]}
    login.session.post.return_value = Response(bulk)
    assert await AlexaAPI.create_list_items(login, "list/1", ["Milk", "Bread"]) == bulk
    assert str(login.session.post.call_args.args[0]) == BASE + "/list%2F1/items"
    assert login.session.post.call_args.kwargs["json"] == {
        "items": [
            {
                "itemType": "KEYWORD",
                "itemName": name,
                "itemAttributesToCreate": [{"type": "speakerId"}],
                "itemAttributesToAggregate": [
                    {"type": "categorization"},
                    {"type": "speakerInfo", "marketplaceId": "A1F83G8C2ARO7P"},
                ],
            }
            for name in ("Milk", "Bread")
        ]
    }
    assert await AlexaAPI.add_list_item(login, "list/1", "Milk") == bulk
    assert len(login.session.post.call_args.kwargs["json"]["items"]) == 1
    login.session.put.return_value = Response(result)
    assert (
        await AlexaAPI.update_list_item(
            login,
            "list/1",
            "item?1",
            7,
            name="Oat milk",
            completed=True,
            note="unsweetened",
            quantity="2",
        )
        == result
    )
    args, kwargs = login.session.put.call_args
    assert str(args[0]) == BASE + "/list%2F1/items/item%3F1?version=7"
    assert kwargs["json"] == {
        "itemAttributesToUpdate": [
            {"type": "itemName", "value": "Oat milk"},
            {"type": "itemStatus", "value": "COMPLETE"},
            {"type": "note", "value": "unsweetened"},
            {"type": "quantity", "value": "2"},
        ],
        "itemAttributesToRemove": [],
    }
    await AlexaAPI.update_list_item(
        login, "list/1", "item?1", 8, completed=False, note="", quantity=""
    )
    assert login.session.put.call_args.kwargs["json"] == {
        "itemAttributesToUpdate": [{"type": "itemStatus", "value": "ACTIVE"}],
        "itemAttributesToRemove": ["note", "quantity"],
    }
    assert await AlexaAPI.delete_list_item(login, "list/1", "item?1", 9)
    assert (
        str(login.session.delete.call_args.args[0])
        == BASE + "/list%2F1/items/item%3F1?version=9"
    )


@pytest.mark.asyncio
async def test_conflict(login):
    login.session.put.return_value = Response(
        {"errorType": "VersionMismatchException"}, 409
    )
    assert (
        await AlexaAPI.update_list_item(login, "list/1", "item?1", 7, completed=True)
        is None
    )
    login.session.put.assert_awaited_once()
    login.session.post.assert_not_awaited()
    login.session.delete.return_value = Response(status=409)
    assert not await AlexaAPI.delete_list(login, "list/1", 3)
    assert not await AlexaAPI.delete_list_item(login, "list/1", "item?1", 7)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "args", "kwargs"),
    [
        ("get_list", ("",), {}),
        ("get_list", (None,), {}),
        ("get_list", ("..",), {}),
        ("create_list", (" ",), {}),
        ("create_list", (None,), {}),
        ("update_list", ("list/1", 3), {}),
        ("update_list", ("list/1", 3), {"archived": "yes"}),
        ("delete_list", ("list/1", True), {}),
        ("delete_list", ("list/1", ""), {}),
        ("delete_list", ("list/1", None), {}),
        ("get_list_items_page", ("list/1",), {"limit": 0}),
        ("get_list_items_page", ("list/1",), {"limit": True}),
        ("get_list_items_page", ("list/1",), {"limit": 101}),
        ("get_list_items_page", ("list/1",), {"limit": 500}),
        ("get_list_items", ("list/1",), {"limit": 0}),
        ("get_list_items", ("list/1",), {"limit": True}),
        ("get_list_items", ("list/1",), {"limit": 101}),
        ("get_list_items", ("list/1",), {"limit": 500}),
        ("get_list_items_page", ("list/1",), {"next_token": ""}),
        ("get_list_items_page", ("list/1",), {"next_token": 5}),
        ("get_list_items", ("list/1",), {"max_pages": 0}),
        ("get_list_items", ("list/1",), {"max_pages": False}),
        ("create_list_items", ("list/1", []), {}),
        ("create_list_items", ("list/1", "Milk"), {}),
        ("update_list_item", ("list/1", "item?1", 7), {}),
        ("update_list_item", ("list/1", "item?1", 7), {"completed": "yes"}),
        ("update_list_item", ("list/1", "item?1", 7), {"note": 3}),
    ],
)
async def test_invalid_input(login, method, args, kwargs):
    with pytest.raises(ValueError):
        await getattr(AlexaAPI, method)(login, *args, **kwargs)
    login.session.post.assert_not_awaited()
    login.session.put.assert_not_awaited()
    login.session.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh(login, monkeypatch):
    login.expires_in = time.time() - 1

    async def refresh(*args):
        login.access_token = "refreshed"
        login.expires_in = time.time() + 60
        return Response({"retailDomain": "amazon.co.uk"})

    request = AsyncMock(side_effect=refresh)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    await AlexaAPI.get_lists(login)
    request.assert_awaited_once_with("get", login, "/api/endpoints")
    assert (
        login.session.post.call_args.kwargs["headers"]["x-amz-access-token"]
        == "refreshed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attrs", "exception"),
    [
        ({"close_requested": True}, AlexapyLoginCloseRequested),
        ({"status": {"login_successful": False}}, AlexapyLoginError),
        ({"url": "example.org"}, ValueError),
        ({"session": None}, AlexapyLoginError),
        ({"access_token": None}, AlexapyLoginError),
    ],
)
async def test_invalid_login(login, attrs, exception):
    for key, value in attrs.items():
        setattr(login, key, value)
    with pytest.raises(exception):
        await AlexaAPI.get_lists(login)


@pytest.mark.asyncio
async def test_closed_session(login):
    login.session.closed = True
    with pytest.raises(AlexapyLoginError):
        await AlexaAPI.get_lists(login)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "exception"),
    [
        (401, AlexapyLoginError),
        (429, AlexapyTooManyRequestsError),
    ],
)
async def test_http_errors(login, status, exception):
    login.session.post.return_value = Response(status=status)
    with pytest.raises(exception):
        await AlexaAPI.get_lists(login)


@pytest.mark.parametrize(
    ("command", "payload"),
    [
        (
            "PUSH_LIST_CHANGE",
            {"listId": "list", "version": 3, "eventName": "listDeleted"},
        ),
        (
            "PUSH_LIST_ITEM_CHANGE",
            {
                "listId": "list",
                "listItemId": "item",
                "version": 4,
                "eventName": "itemDeleted",
            },
        ),
    ],
)
def test_parse_events(command, payload):
    expected = {"command": command, **payload}
    assert (
        AlexaAPI.parse_list_change({"command": command, "payload": payload}) == expected
    )
    assert (
        AlexaAPI.parse_list_change({"command": command, "payload": json.dumps(payload)})
        == expected
    )


@pytest.mark.parametrize(
    "message",
    [
        {"command": "OTHER"},
        {"command": "PUSH_LIST_CHANGE", "payload": "invalid json"},
        {"command": "PUSH_LIST_CHANGE", "payload": []},
        {
            "command": "PUSH_LIST_CHANGE",
            "payload": {"listId": "", "eventName": "changed"},
        },
        {
            "command": "PUSH_LIST_ITEM_CHANGE",
            "payload": {"listId": "list", "eventName": "changed"},
        },
    ],
)
def test_parse_invalid_events(message):
    assert AlexaAPI.parse_list_change(message) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["amazon.mx", "amazon.com.mx"])
async def test_mexico_marketplace(login, monkeypatch, domain):
    """Use the canonical retail host and established Mexican locale."""
    login.url = domain
    login._alexa_lists_retail_domain = None
    discovery = AsyncMock(
        return_value=Response(
            {
                "retailUrl": "https://www.amazon.com.mx",
                "retailDomain": domain,
            }
        )
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", discovery)
    login.session.post.return_value = Response({"listInfoList": [LIST]})
    assert await AlexaAPI.get_lists(login) == [LIST]
    args, kwargs = login.session.post.call_args
    assert str(args[0]).startswith("https://www.amazon.com.mx/")
    metadata = json.loads(kwargs["headers"]["x-amzn-as-metadata"])
    assert metadata["localeInfo"] == {
        "marketplaceId": "MX",
        "localeId": "es_MX",
        "marketplaceObfuscatedId": "A1AM78C64UM0Y8",
    }
    assert await AlexaAPI.get_lists(login) == [LIST]
    discovery.assert_awaited_once_with("get", login, "/api/endpoints")


@pytest.mark.asyncio
async def test_discovered_marketplace_differs(login, monkeypatch):
    """Use the discovered account marketplace throughout the request."""
    login._alexa_lists_retail_domain = None
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(
            return_value=Response(
                {
                    "retailUrl": "https://www.amazon.de/",
                    "retailDomain": "amazon.de",
                }
            )
        ),
    )
    login.session.post.return_value = Response({"itemInfoList": [ITEM]})
    assert await AlexaAPI.get_list_items(login, LIST["listId"]) == [ITEM]
    args, kwargs = login.session.post.call_args
    assert args[0].host == "www.amazon.de"
    assert (
        json.loads(kwargs["headers"]["x-amzn-as-metadata"])["localeInfo"]["localeId"]
        == "de_DE"
    )
    assert {"type": "speakerInfo", "marketplaceId": "A1PA6795UKMFR9"} in kwargs["json"][
        "itemAttributesToAggregate"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, {}, {"retailDomain": "amazon.co.uk"}])
async def test_discovery_fallback(login, monkeypatch, body):
    login._alexa_lists_retail_domain = None
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(
            return_value=Response(body) if body is not None else None,
        ),
    )
    login.session.post.return_value = Response({"listInfoList": [LIST]})
    assert await AlexaAPI.get_lists(login) == [LIST]
    assert str(login.session.post.call_args.args[0]) == BASE + "/fetch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"retailUrl": 23},
        {"retailUrl": "http://www.amazon.com"},
        {"retailUrl": "https://www.amazon.com.example.org"},
        {"retailUrl": "https://www.amazon.com@evil.example"},
        {"retailUrl": "https://www.amazon.com:8443"},
        {"retailUrl": "https://www.amazon.com/path"},
        {"retailUrl": "https://www.amazon.com/?redirect=evil"},
        {"retailUrl": "https://amazon.com"},
        {"retailUrl": "https://www.amazon.com/#fragment"},
        {"retailUrl": "https://www.amazon.com", "retailDomain": "amazon.ca"},
        {"retailUrl": "https://www.amazon.com", "retailDomain": 12},
        {"retailDomain": "evil.example"},
        {"retailDomain": 4},
    ],
)
async def test_reject_unsafe_discovery(login, monkeypatch, body):
    login._alexa_lists_retail_domain = None
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response(body))
    )
    with pytest.raises(ValueError):
        await AlexaAPI.get_lists(login)
    login.session.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"close_requested": True},
        {"status": {"login_successful": False}},
        {"access_token": None},
        {"session": None},
    ],
)
async def test_login_changes_during_discovery(login, monkeypatch, change):
    login._alexa_lists_retail_domain = None
    session = login.session

    async def discover(*args):
        for key, value in change.items():
            setattr(login, key, value)
        return Response({"retailDomain": "amazon.co.uk"})

    monkeypatch.setattr(AlexaAPI, "_static_request", discover)
    with pytest.raises((AlexapyLoginError, AlexapyLoginCloseRequested)):
        await AlexaAPI.get_lists(login)
    session.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_token_after_discovery(login, monkeypatch):
    login.expires_in = time.time() - 1
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(return_value=None))
    with pytest.raises(AlexapyLoginError):
        await AlexaAPI.get_lists(login)
    login.session.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 302, 409])
async def test_response_released(login, status):
    response = Response(status=status)
    login.session.delete.return_value = response
    assert await AlexaAPI.delete_list(login, LIST["listId"], 3) is (status == 204)
    response.read.assert_awaited_once()
    assert response.released


@pytest.mark.asyncio
@pytest.mark.parametrize("read_error", [False, True])
async def test_timeout_does_not_replay(login, read_error):
    response = Response()
    if read_error:
        response.read.side_effect = TimeoutError
        login.session.put.return_value = response
    else:
        login.session.put.side_effect = TimeoutError
    with pytest.raises(AlexapyConnectionError):
        await AlexaAPI.update_list_item(
            login, LIST["listId"], ITEM["itemId"], 7, completed=True
        )
    login.session.put.assert_awaited_once()
    assert response.released is read_error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{}, {"itemInfo": {}}, {"itemInfo": {"itemId": "wrong"}}, {"itemInfo": []}]
)
async def test_invalid_singular_item(login, body):
    login.session.post.return_value = Response(body)
    assert await AlexaAPI.get_list_item(login, LIST["listId"], ITEM["itemId"]) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [None, {}, {"itemInfoList": [{}]}, {"itemInfoList": [ITEM], "failures": {}}]
)
async def test_invalid_bulk_response(login, body):
    login.session.post.return_value = Response(body)
    assert await AlexaAPI.create_list_items(login, LIST["listId"], ["Milk"]) is None


@pytest.mark.asyncio
async def test_bulk_failures_only(login):
    result = {"failures": [{"errorType": "example"}]}
    login.session.post.return_value = Response(result)
    assert await AlexaAPI.create_list_items(login, LIST["listId"], ["Milk"]) == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "quantity", [True, {}, [], "not numeric", float("nan"), float("inf"), 10**400]
)
async def test_invalid_quantity(login, quantity):
    with pytest.raises(ValueError):
        await AlexaAPI.update_list_item(
            login, LIST["listId"], ITEM["itemId"], 7, quantity=quantity
        )
    login.session.put.assert_not_awaited()


@pytest.mark.asyncio
async def test_ownership_validation(login):
    with pytest.raises(ValueError):
        await AlexaAPI.get_lists(login, include_shared="yes")
    login.session.post.assert_not_awaited()


def test_raw_http2_list_events():
    """Match the HTTP/2 envelope observed in the live integration test."""
    command1 = {
        "command": "PUSH_LIST_CHANGE",
        "payload": json.dumps(
            {"listId": "list", "eventName": "listUpdated", "version": 2}
        ),
    }
    command2 = {
        "command": "PUSH_LIST_ITEM_CHANGE",
        "payload": {
            "listId": "list",
            "listItemId": "item",
            "eventName": "itemCreated",
            "version": 1,
        },
    }
    expected = [
        AlexaAPI.parse_list_change(command1),
        AlexaAPI.parse_list_change(command2),
    ]
    message = {
        "directive": {
            "payload": {
                "renderingUpdates": [
                    {"resourceMetadata": json.dumps(command1)},
                    None,
                    {"resourceMetadata": "broken json"},
                    {"resourceMetadata": {"command": "OTHER"}},
                    {"resourceMetadata": command2},
                    {},
                ]
            }
        }
    }
    assert AlexaAPI.parse_list_changes(message) == expected
    assert AlexaAPI.parse_list_changes(command1) == expected[:1]


@pytest.mark.parametrize(
    "message",
    [
        None,
        {},
        {"directive": None},
        {"directive": {"payload": None}},
        {"directive": {"payload": {"renderingUpdates": {}}}},
    ],
)
def test_invalid_http2_envelope(message):
    assert AlexaAPI.parse_list_changes(message) == []


@pytest.mark.asyncio
async def test_rejected_singular_read(login):
    login.session.post.return_value = Response(status=404)
    assert await AlexaAPI.get_list(login, LIST["listId"]) is None


@pytest.mark.asyncio
async def test_successful_json_response_remains_readable(login):
    response = Response({"listInfoList": [LIST]})
    login.session.post.return_value = response
    assert await AlexaAPI.get_lists(login) == [LIST]
    response.read.assert_awaited_once()
    assert not response.released


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 50, 100])
async def test_supported_page_sizes(login, limit):
    """Forward supported page sizes unchanged to the list endpoint."""
    login.session.post.return_value = Response({"itemInfoList": [ITEM]})
    assert await AlexaAPI.get_list_items_page(login, LIST["listId"], limit=limit) == {
        "itemInfoList": [ITEM]
    }
    assert login.session.post.call_args.args[0].query["limit"] == str(limit)


@pytest.mark.asyncio
async def test_no_default_page_budget(login, monkeypatch):
    """Continue beyond 1000 pages when the server provides more tokens."""
    pages = [
        {"itemInfoList": [{"itemId": str(i)}], "nextToken": str(i)} for i in range(1001)
    ] + [{"itemInfoList": [{"itemId": "last"}]}]
    fetch = AsyncMock(side_effect=pages)
    monkeypatch.setattr(AlexaAPI, "get_list_items_page", fetch)
    result = await AlexaAPI.get_list_items(login, LIST["listId"])
    assert result == [item for page in pages for item in page["itemInfoList"]]
    assert fetch.await_count == 1002


def _created(names):
    """Return the envelope of one successful bulk request."""
    return {
        "itemInfoList": [
            {"itemId": f"id-{name}", "itemName": name, "version": 1} for name in names
        ],
        "failures": [],
    }


def _sent(login):
    """Return the item names of every bulk request, in order."""
    return [
        [item["itemName"] for item in call.kwargs["json"]["items"]]
        for call in login.session.post.call_args_list
    ]


@pytest.mark.asyncio
async def test_bulk_creation_is_split_into_requests_of_ten(login):
    names = [f"item {index}" for index in range(25)]
    chunks = [names[0:10], names[10:20], names[20:25]]
    first = {**_created(chunks[0]), "requestId": "first"}
    second = _created(chunks[1])
    second["failures"] = [{"itemName": "item 12", "errorType": "example"}]
    login.session.post.side_effect = [
        Response(first),
        Response(second),
        Response(_created(chunks[2])),
    ]

    result = await AlexaAPI.create_list_items(login, LIST["listId"], names)

    assert _sent(login) == chunks
    assert [record["itemName"] for record in result["itemInfoList"]] == names
    assert result["failures"] == [{"itemName": "item 12", "errorType": "example"}]
    assert result["requestId"] == "first"


@pytest.mark.asyncio
async def test_ten_names_take_one_request(login):
    names = [f"item {index}" for index in range(10)]
    envelope = _created(names)
    login.session.post.return_value = Response(envelope)

    assert await AlexaAPI.create_list_items(login, LIST["listId"], names) == envelope
    assert _sent(login) == [names]


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", [Response({}), Response({"x": 1}, 500)])
async def test_a_rejected_later_request_reports_the_unsent_names(login, rejected):
    names = [f"item {index}" for index in range(25)]
    login.session.post.side_effect = [Response(_created(names[:10])), rejected]

    result = await AlexaAPI.create_list_items(login, LIST["listId"], names)

    # The third request is not sent after the second was rejected.
    assert _sent(login) == [names[:10], names[10:20]]
    assert [record["itemName"] for record in result["itemInfoList"]] == names[:10]
    assert result["failures"] == [
        {"itemName": name, "errorType": LIST_ITEMS_REQUEST_FAILED}
        for name in names[10:]
    ]


@pytest.mark.asyncio
async def test_a_rejected_first_request_returns_none(login):
    names = [f"item {index}" for index in range(25)]
    login.session.post.return_value = Response({})

    assert await AlexaAPI.create_list_items(login, LIST["listId"], names) is None
    assert _sent(login) == [names[:10]]


@pytest.mark.asyncio
async def test_an_error_in_a_later_request_is_raised(login):
    names = [f"item {index}" for index in range(15)]
    login.session.post.side_effect = [Response(_created(names[:10])), TimeoutError()]

    with pytest.raises(AlexapyConnectionError):
        await AlexaAPI.create_list_items(login, LIST["listId"], names)
    assert len(login.session.post.call_args_list) == 2


@pytest.mark.asyncio
async def test_every_name_is_validated_before_the_first_request(login):
    names = [f"item {index}" for index in range(15)] + [" "]

    with pytest.raises(ValueError):
        await AlexaAPI.create_list_items(login, LIST["listId"], names)
    login.session.post.assert_not_awaited()
