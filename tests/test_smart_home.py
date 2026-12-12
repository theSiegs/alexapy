import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI
from alexapy.const import (
    GQL_DEVICE_GROUPS,
    GQL_FORGET_ENDPOINT,
    GQL_SET_ENDPOINT_ENABLEMENT,
    GQL_SET_ENDPOINT_FRIENDLY_NAME,
    GQL_SMARTHOME_QUERY,
)


class FakeResponse:
    def __init__(self, *, json_body):
        self._json_body = json_body
        self.status = 200
        self.url = "https://alexa.amazon.com/api/phoenix/group"

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, email="user@example.com"):
    return SimpleNamespace(email=email)


def group(group_id, name, appliance_ids=None):
    return {
        "groupId": group_id,
        "name": name,
        "type": "SPACE",
        "applianceIds": list(appliance_ids or []),
        "defaults": [],
        "childIds": [],
        "implicitTargetingByType": {"audio": "OFF"},
    }


def groups_response(*groups):
    return FakeResponse(json_body={"applianceGroups": list(groups)})


def mock_requests(monkeypatch, *responses):
    req = AsyncMock(side_effect=list(responses))
    monkeypatch.setattr(AlexaAPI, "_static_request", req)
    return req


@pytest.fixture(autouse=True)
def fresh_group_locks(monkeypatch):
    """Give every test its own group locks; a lock belongs to one event loop."""
    monkeypatch.setattr(AlexaAPI, "_appliance_group_locks", {})


class FakeGroups:
    """Amazon's group API for one account, answering after a pause.

    The pause lets other tasks run, so requests of overlapping calls
    interleave unless the calls hold the group lock.
    """

    def __init__(self, *groups):
        self.groups = [dict(g) for g in groups]
        self.requests = []
        self._next_id = 100

    async def request(self, method, login, uri, data=None):
        self.requests.append((login.email, method, uri))
        await asyncio.sleep(0)
        if method == "get":
            return groups_response(*[dict(g) for g in self.groups])
        if method == "post":
            self._next_id += 1
            self.groups.append(group(f"G{self._next_id}", data["name"]))
        elif method == "put":
            group_id = uri.rsplit("/", 1)[1]
            self.groups = [data if g["groupId"] == group_id else g for g in self.groups]
        elif method == "delete":
            group_id = uri.rsplit("/", 1)[1]
            self.groups = [g for g in self.groups if g["groupId"] != group_id]
        return FakeResponse(json_body={})


def device_groups_response(groups, *, complete=True, next_token=None, errors=None):
    body = {
        "data": {
            "listDeviceGroups": {
                "deviceGroups": groups,
                "completeResult": complete,
                "paginationInfo": {
                    "totalCount": len(groups) if isinstance(groups, list) else 0,
                    "nextToken": next_token,
                },
            }
        }
    }
    if errors is not None:
        body["errors"] = errors
    return FakeResponse(json_body=body)


@pytest.mark.asyncio
async def test_get_device_groups_gql_returns_native_groups(monkeypatch):
    login = make_login()
    groups = [
        {
            "id": "amzn1.alexa.endpointGroup.ABC",
            "memberDevices": {
                "items": [
                    {
                        "id": "E1",
                        "dmsIdentifier": {"dsn": "SERIAL", "deviceType": "DEVICE"},
                    }
                ]
            },
            "speakerConfiguration": {
                "playMusicTargetingType": "NONE",
                "selectedSpeakers": [],
            },
        }
    ]
    req = mock_requests(monkeypatch, device_groups_response(groups))
    assert await AlexaAPI.get_device_groups_gql(login) == groups
    req.assert_awaited_once_with(
        "post", login, "/nexus/v1/graphql", data={"query": GQL_DEVICE_GROUPS}
    )


@pytest.mark.asyncio
async def test_get_device_groups_gql_accepts_empty_complete_list(monkeypatch):
    mock_requests(monkeypatch, device_groups_response([]))
    assert await AlexaAPI.get_device_groups_gql(make_login()) == []


@pytest.mark.parametrize(
    "body",
    [
        device_groups_response([], complete=False),
        device_groups_response([], next_token="next-page"),
        FakeResponse(
            json_body={
                "data": {
                    "listDeviceGroups": {
                        "deviceGroups": [],
                        "completeResult": True,
                        "paginationInfo": {"totalCount": 1, "nextToken": None},
                    }
                }
            }
        ),
        device_groups_response([], errors=[{"message": "Unauthorized"}]),
        device_groups_response(None),
        device_groups_response([{"name": "Missing ID"}]),
        FakeResponse(json_body={"data": {}}),
    ],
)
@pytest.mark.asyncio
async def test_get_device_groups_gql_rejects_incomplete_or_invalid(monkeypatch, body):
    mock_requests(monkeypatch, body)
    assert await AlexaAPI.get_device_groups_gql(make_login()) is None


@pytest.mark.asyncio
async def test_get_device_groups_gql_unavailable(monkeypatch):
    mock_requests(monkeypatch, None)
    assert await AlexaAPI.get_device_groups_gql(make_login()) is None


@pytest.mark.asyncio
async def test_get_appliance_groups_returns_documents(monkeypatch):
    login = make_login()
    kitchen = group("G1", "Kitchen", ["A1"])
    req = mock_requests(monkeypatch, groups_response(kitchen))

    assert await AlexaAPI.get_appliance_groups(login) == [kitchen]
    req.assert_awaited_once_with("get", login, "/api/phoenix/group")


@pytest.mark.asyncio
async def test_get_appliance_groups_without_group_list(monkeypatch):
    mock_requests(monkeypatch, FakeResponse(json_body={"other": []}))

    assert await AlexaAPI.get_appliance_groups(make_login()) is None


@pytest.mark.asyncio
async def test_create_appliance_group_returns_the_new_group(monkeypatch):
    login = make_login()
    old_same_name = group("G1", "Office")
    new = group("G2", "Office", ["A1", "A2"])
    req = mock_requests(
        monkeypatch,
        groups_response(old_same_name),
        FakeResponse(json_body={}),
        groups_response(old_same_name, new),
    )

    created = await AlexaAPI.create_appliance_group(login, "Office", ["A1", "A2", "A1"])

    assert created == new
    assert req.await_count == 3
    assert req.await_args_list[1].args == ("post", login, "/api/phoenix/group")
    assert req.await_args_list[1].kwargs == {
        "data": {
            "name": "Office",
            "type": "SPACE",
            "applianceIds": ["A1", "A2"],
            "defaults": [],
            "childIds": [],
        }
    }


@pytest.mark.asyncio
async def test_create_appliance_group_without_members(monkeypatch):
    new = group("G2", "Office")
    req = mock_requests(
        monkeypatch,
        groups_response(),
        FakeResponse(json_body={}),
        groups_response(new),
    )

    assert await AlexaAPI.create_appliance_group(make_login(), "Office") == new
    assert req.await_args_list[1].kwargs["data"]["applianceIds"] == []


@pytest.mark.asyncio
async def test_create_appliance_group_empty_name_sends_nothing(monkeypatch):
    req = mock_requests(monkeypatch)

    assert await AlexaAPI.create_appliance_group(make_login(), "") is None
    req.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_appliance_group_unreadable_groups_sends_nothing(monkeypatch):
    req = mock_requests(monkeypatch, None)

    assert await AlexaAPI.create_appliance_group(make_login(), "Office") is None
    assert req.await_count == 1


@pytest.mark.asyncio
async def test_create_appliance_group_rejected(monkeypatch):
    req = mock_requests(monkeypatch, groups_response(), None)

    assert await AlexaAPI.create_appliance_group(make_login(), "Office") is None
    assert req.await_count == 2


@pytest.mark.asyncio
async def test_create_appliance_group_not_found_afterwards(monkeypatch):
    mock_requests(
        monkeypatch,
        groups_response(),
        FakeResponse(json_body={}),
        groups_response(group("G9", "Other")),
    )

    assert await AlexaAPI.create_appliance_group(make_login(), "Office") is None


@pytest.mark.asyncio
async def test_create_appliance_group_ambiguous_name(monkeypatch):
    """Two new groups with the name: return none rather than guess."""
    mock_requests(
        monkeypatch,
        groups_response(group("G1", "Office")),
        FakeResponse(json_body={}),
        groups_response(
            group("G1", "Office"), group("G2", "Office"), group("G3", "Office")
        ),
    )

    assert await AlexaAPI.create_appliance_group(make_login(), "Office") is None


@pytest.mark.asyncio
async def test_overlapping_creations_each_return_their_own_group(monkeypatch):
    fake = FakeGroups()
    monkeypatch.setattr(AlexaAPI, "_static_request", fake.request)
    login = make_login()

    first, second = await asyncio.gather(
        AlexaAPI.create_appliance_group(login, "Office"),
        AlexaAPI.create_appliance_group(login, "Office"),
    )

    assert {first["groupId"], second["groupId"]} == {"G101", "G102"}
    # Each creation reads, posts and reads again before the next one starts.
    methods = [method for _email, method, _uri in fake.requests]
    assert methods == ["get", "post", "get", "get", "post", "get"]


@pytest.mark.asyncio
async def test_overlapping_changes_to_one_group_keep_both(monkeypatch):
    fake = FakeGroups(group("G1", "Office", ["A1"]))
    monkeypatch.setattr(AlexaAPI, "_static_request", fake.request)
    login = make_login()

    assert await asyncio.gather(
        AlexaAPI.rename_appliance_group(login, "G1", "Study"),
        AlexaAPI.set_appliance_group_members(login, "G1", ["A2"]),
    ) == [True, True]

    assert fake.groups[0]["name"] == "Study"
    assert fake.groups[0]["applianceIds"] == ["A2"]


@pytest.mark.asyncio
async def test_delete_waits_for_a_change_in_progress(monkeypatch):
    fake = FakeGroups(group("G1", "Office"))
    monkeypatch.setattr(AlexaAPI, "_static_request", fake.request)
    login = make_login()

    await asyncio.gather(
        AlexaAPI.rename_appliance_group(login, "G1", "Study"),
        AlexaAPI.delete_appliance_group(login, "G1"),
    )

    methods = [method for _email, method, _uri in fake.requests]
    assert methods == ["get", "put", "delete"]
    assert fake.groups == []


@pytest.mark.asyncio
async def test_group_lock_is_per_account(monkeypatch):
    fake = FakeGroups(group("G1", "Office"))
    held = asyncio.Event()
    release = asyncio.Event()

    async def request(method, login, uri, data=None):
        if login.email == "first@example.com":
            held.set()
            await release.wait()
        return await fake.request(method, login, uri, data)

    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    first = make_login(email="first@example.com")
    other = make_login(email="other@example.com")

    blocked = asyncio.ensure_future(AlexaAPI.rename_appliance_group(first, "G1", "A"))
    await held.wait()
    # Another account does not wait for the first one.
    assert await asyncio.wait_for(
        AlexaAPI.rename_appliance_group(other, "G1", "B"), timeout=1
    )
    assert not blocked.done()
    release.set()
    assert await blocked


@pytest.mark.asyncio
async def test_set_appliance_group_members_sends_whole_document(monkeypatch):
    login = make_login()
    kitchen = group("G1", "Kitchen", ["OLD"])
    members = ["A1", "A2", "A1"]
    req = mock_requests(
        monkeypatch, groups_response(kitchen), FakeResponse(json_body={})
    )

    assert await AlexaAPI.set_appliance_group_members(login, "G1", members)

    assert members == ["A1", "A2", "A1"]
    assert kitchen["applianceIds"] == ["OLD"]
    req.assert_awaited_with(
        "put",
        login,
        "/api/phoenix/group/G1",
        data={**kitchen, "applianceIds": ["A1", "A2"]},
    )


@pytest.mark.asyncio
async def test_set_appliance_group_members_keeps_structured_members(monkeypatch):
    """Members that are not applianceId strings are kept, not dropped."""
    login = make_login()
    echo = {"dsn": "G0123456789", "deviceType": "A3S5BH2HU6VAYF"}
    office = group("G1", "Office", ["LAMP", echo])
    req = mock_requests(
        monkeypatch, groups_response(office), FakeResponse(json_body={})
    )

    assert await AlexaAPI.set_appliance_group_members(login, "G1", ["PLUG"])

    req.assert_awaited_with(
        "put",
        login,
        "/api/phoenix/group/G1",
        data={**office, "applianceIds": ["PLUG", echo]},
    )


@pytest.mark.asyncio
async def test_set_appliance_group_members_empty_list_keeps_structured(monkeypatch):
    """[] removes every applianceId string and keeps structured members."""
    login = make_login()
    echo = {"dsn": "G0123456789", "deviceType": "A3S5BH2HU6VAYF"}
    office = group("G1", "Office", ["LAMP", echo, "PLUG"])
    office["dmsEndpoints"] = [{"dsn": "G0123456789", "deviceType": "A3S5BH2HU6VAYF"}]
    req = mock_requests(
        monkeypatch, groups_response(office), FakeResponse(json_body={})
    )

    assert await AlexaAPI.set_appliance_group_members(login, "G1", [])

    req.assert_awaited_with(
        "put",
        login,
        "/api/phoenix/group/G1",
        data={**office, "applianceIds": [echo]},
    )
    assert req.await_args.kwargs["data"]["dmsEndpoints"] == office["dmsEndpoints"]


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["absent", "null"])
async def test_set_appliance_group_members_without_appliance_ids(monkeypatch, missing):
    """A missing or null applianceIds counts as an empty list."""
    login = make_login()
    kitchen = group("G1", "Kitchen")
    if missing == "absent":
        del kitchen["applianceIds"]
    else:
        kitchen["applianceIds"] = None
    req = mock_requests(
        monkeypatch, groups_response(kitchen), FakeResponse(json_body={})
    )

    assert await AlexaAPI.set_appliance_group_members(login, "G1", ["PLUG"])

    req.assert_awaited_with(
        "put",
        login,
        "/api/phoenix/group/G1",
        data={**kitchen, "applianceIds": ["PLUG"]},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("appliance_ids", ["LAMP", "", {"LAMP": True}, {}, 7, True, 0])
async def test_set_appliance_group_members_unexpected_container(
    monkeypatch, appliance_ids
):
    """Anything but a list, null or missing applianceIds writes nothing."""
    kitchen = group("G1", "Kitchen")
    kitchen["applianceIds"] = appliance_ids
    req = mock_requests(monkeypatch, groups_response(kitchen))

    assert not await AlexaAPI.set_appliance_group_members(make_login(), "G1", ["PLUG"])
    assert req.await_count == 1


@pytest.mark.asyncio
async def test_set_appliance_group_members_quotes_group_id(monkeypatch):
    req = mock_requests(
        monkeypatch,
        groups_response(group("a/b c", "Kitchen")),
        FakeResponse(json_body={}),
    )

    assert await AlexaAPI.set_appliance_group_members(make_login(), "a/b c", [])
    assert req.await_args.args[2] == "/api/phoenix/group/a%2Fb%20c"


@pytest.mark.asyncio
async def test_set_appliance_group_members_unknown_group(monkeypatch):
    req = mock_requests(monkeypatch, groups_response(group("G1", "Kitchen")))

    assert not await AlexaAPI.set_appliance_group_members(make_login(), "G2", ["A1"])
    assert req.await_count == 1


@pytest.mark.asyncio
async def test_set_appliance_group_members_unreadable_groups(monkeypatch):
    req = mock_requests(monkeypatch, None)

    assert not await AlexaAPI.set_appliance_group_members(make_login(), "G1", ["A1"])
    assert req.await_count == 1


@pytest.mark.asyncio
async def test_set_appliance_group_members_empty_id(monkeypatch):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.set_appliance_group_members(make_login(), "", ["A1"])
    req.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_appliance_group_members_rejected(monkeypatch):
    mock_requests(monkeypatch, groups_response(group("G1", "Kitchen")), None)

    assert not await AlexaAPI.set_appliance_group_members(make_login(), "G1", ["A1"])


@pytest.mark.asyncio
async def test_rename_appliance_group_keeps_members(monkeypatch):
    login = make_login()
    kitchen = group("G1", "Kitchen", ["A1"])
    req = mock_requests(
        monkeypatch, groups_response(kitchen), FakeResponse(json_body={})
    )

    assert await AlexaAPI.rename_appliance_group(login, "G1", "Kitchen 2")
    req.assert_awaited_with(
        "put",
        login,
        "/api/phoenix/group/G1",
        data={**kitchen, "name": "Kitchen 2"},
    )


@pytest.mark.parametrize(("group_id", "name"), [("", "Kitchen"), ("G1", "")])
@pytest.mark.asyncio
async def test_rename_appliance_group_needs_id_and_name(monkeypatch, group_id, name):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.rename_appliance_group(make_login(), group_id, name)
    req.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_appliance_group(monkeypatch):
    login = make_login()
    req = mock_requests(monkeypatch, FakeResponse(json_body={}))

    assert await AlexaAPI.delete_appliance_group(login, "a/b")
    req.assert_awaited_once_with("delete", login, "/api/phoenix/group/a%2Fb")


@pytest.mark.asyncio
async def test_delete_appliance_group_rejected(monkeypatch):
    mock_requests(monkeypatch, None)

    assert not await AlexaAPI.delete_appliance_group(make_login(), "G1")


@pytest.mark.asyncio
async def test_delete_appliance_group_empty_id(monkeypatch):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.delete_appliance_group(make_login(), "")
    req.assert_not_awaited()


@pytest.mark.parametrize(("response", "expected"), [(object(), True), (None, False)])
@pytest.mark.asyncio
async def test_discover_appliances(monkeypatch, response, expected):
    login = make_login()
    req = mock_requests(monkeypatch, response)

    assert await AlexaAPI.discover_appliances(login) is expected
    req.assert_awaited_once_with("post", login, "/api/phoenix/discovery")


def gql_result(field, value):
    return FakeResponse(json_body={"data": {field: value}})


@pytest.mark.asyncio
async def test_graphql_request_uses_existing_static_transport(monkeypatch):
    """All GraphQL operations use the established Alexa website API transport."""
    account = make_login()
    req = mock_requests(monkeypatch, gql_result("homes", {"items": []}))
    result = await AlexaAPI._graphql_request(account, GQL_SMARTHOME_QUERY)
    assert result is not None
    req.assert_awaited_once_with(
        "post",
        account,
        "/nexus/v1/graphql",
        data={"query": GQL_SMARTHOME_QUERY},
    )


@pytest.mark.asyncio
async def test_graphql_request_retains_mutation_variables(monkeypatch):
    """Mutations preserve their existing GraphQL wire format."""
    account = make_login()
    req = mock_requests(
        monkeypatch, gql_result("setEndpointEnablement", {"success": True})
    )
    variables = {"input": {"id": "E1", "enabled": True}}
    result = await AlexaAPI._graphql_request(
        account, GQL_SET_ENDPOINT_ENABLEMENT, variables=variables
    )
    assert result is not None
    req.assert_awaited_once_with(
        "post",
        account,
        "/nexus/v1/graphql",
        data={
            "query": GQL_SET_ENDPOINT_ENABLEMENT,
            "variables": variables,
        },
    )


@pytest.mark.asyncio
async def test_set_endpoint_friendly_name(monkeypatch):
    login = make_login()
    req = mock_requests(
        monkeypatch,
        gql_result(
            "setEndpointFriendlyName",
            {"endpoint": {"id": "amzn1.alexa.endpoint.1", "friendlyName": "Lamp 2"}},
        ),
    )

    assert await AlexaAPI.set_endpoint_friendly_name(
        login, "amzn1.alexa.endpoint.1", "Lamp 2"
    )
    req.assert_awaited_once_with(
        "post",
        login,
        "/nexus/v1/graphql",
        data={
            "query": GQL_SET_ENDPOINT_FRIENDLY_NAME,
            "variables": {
                "input": {
                    "endpointId": "amzn1.alexa.endpoint.1",
                    "friendlyName": "Lamp 2",
                }
            },
        },
    )


@pytest.mark.asyncio
async def test_set_endpoint_friendly_name_graphql_error(monkeypatch):
    # Amazon answers a rejected name with HTTP 200 and an errors list.
    mock_requests(
        monkeypatch,
        FakeResponse(
            json_body={
                "data": {"setEndpointFriendlyName": None},
                "errors": [
                    {
                        "message": "Invalid Input. Invalid input from DACS",
                        "extensions": {"errorCode": "BAD_REQUEST"},
                    }
                ],
            }
        ),
    )

    assert not await AlexaAPI.set_endpoint_friendly_name(
        make_login(), "amzn1.alexa.endpoint.1", "lamp_2"
    )


@pytest.mark.parametrize(
    "response",
    [
        None,
        FakeResponse(json_body=["not", "a", "dict"]),
        FakeResponse(json_body={"data": None}),
        gql_result("setEndpointFriendlyName", None),
    ],
)
@pytest.mark.asyncio
async def test_set_endpoint_friendly_name_without_result(monkeypatch, response):
    mock_requests(monkeypatch, response)

    assert not await AlexaAPI.set_endpoint_friendly_name(
        make_login(), "amzn1.alexa.endpoint.1", "Lamp 2"
    )


@pytest.mark.parametrize(("endpoint_id", "name"), [("", "Lamp"), ("E1", "")])
@pytest.mark.asyncio
async def test_set_endpoint_friendly_name_needs_id_and_name(
    monkeypatch, endpoint_id, name
):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.set_endpoint_friendly_name(
        make_login(), endpoint_id, name
    )
    req.assert_not_awaited()


@pytest.mark.parametrize(
    ("enabled", "enablement"), [(True, "ENABLED"), (False, "DISABLED_BY_CUSTOMER")]
)
@pytest.mark.asyncio
async def test_set_endpoint_enabled(monkeypatch, enabled, enablement):
    login = make_login()
    req = mock_requests(
        monkeypatch,
        gql_result(
            "setEndpointEnablement",
            {"endpoint": {"id": "E1", "enablement": enablement}, "error": None},
        ),
    )

    assert await AlexaAPI.set_endpoint_enabled(login, "E1", enabled)
    req.assert_awaited_once_with(
        "post",
        login,
        "/nexus/v1/graphql",
        data={
            "query": GQL_SET_ENDPOINT_ENABLEMENT,
            "variables": {"input": {"endpointId": "E1", "enablement": enablement}},
        },
    )


@pytest.mark.parametrize(
    "response",
    [
        None,
        gql_result(
            "setEndpointEnablement",
            {"endpoint": None, "error": {"__typename": "ValidationError"}},
        ),
    ],
)
@pytest.mark.asyncio
async def test_set_endpoint_enabled_failed(monkeypatch, response):
    mock_requests(monkeypatch, response)

    assert not await AlexaAPI.set_endpoint_enabled(make_login(), "E1", False)


@pytest.mark.asyncio
async def test_set_endpoint_enabled_empty_id(monkeypatch):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.set_endpoint_enabled(make_login(), "", True)
    req.assert_not_awaited()


@pytest.mark.asyncio
async def test_forget_endpoint(monkeypatch):
    login = make_login()
    req = mock_requests(monkeypatch, gql_result("forgetEndpoint", {"endpointId": "E1"}))

    assert await AlexaAPI.forget_endpoint(login, "E1")
    req.assert_awaited_once_with(
        "post",
        login,
        "/nexus/v1/graphql",
        data={
            "query": GQL_FORGET_ENDPOINT,
            "variables": {"input": {"endpointId": "E1"}},
        },
    )


@pytest.mark.asyncio
async def test_forget_endpoint_rejected(monkeypatch):
    mock_requests(
        monkeypatch,
        FakeResponse(
            json_body={"data": {"forgetEndpoint": None}, "errors": [{"message": "no"}]}
        ),
    )

    assert not await AlexaAPI.forget_endpoint(make_login(), "E1")


@pytest.mark.asyncio
async def test_forget_endpoint_empty_id(monkeypatch):
    req = mock_requests(monkeypatch)

    assert not await AlexaAPI.forget_endpoint(make_login(), "")
    req.assert_not_awaited()
