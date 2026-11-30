"""Native GraphQL device-group CRUD and one-attempt transport tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientConnectionError
from yarl import URL

from alexapy.alexaapi import AlexaAPI
from alexapy.const import (
    GQL_CREATE_DEVICE_GROUP,
    GQL_DELETE_DEVICE_GROUP,
    GQL_RENAME_DEVICE_GROUP,
    GQL_REPLACE_DEVICE_GROUP_MEMBERS,
)
from alexapy.errors import (
    AlexapyConnectionError,
    AlexapyLoginError,
    AlexapyTooManyRequestsError,
)
from alexapy.request import RequestProfile

GROUP = "amzn1.alexa.endpointGroup.12345678-1234-1234-1234-123456789abc"
ECHO = "amzn1.alexa.endpoint.12345678-1234-1234-1234-123456789abc"


def make_login():
    login = SimpleNamespace(
        email="example@example.com",
        url="amazon.com",
        session=SimpleNamespace(closed=False),
        close_requested=False,
        status={"login_successful": True},
        stats=None,
    )
    login._refresh_session_if_expired = AsyncMock()
    return login


class GraphQLResponse:
    def __init__(self, field, result, *, errors=None, status=200):
        self.status = status
        self.reason = str(status)
        self.body = {"data": {field: result}}
        if errors is not None:
            self.body["errors"] = errors

    async def json(self, content_type=None):
        return self.body


def mock_transport(monkeypatch, field, result, *, errors=None, status=200):
    req = AsyncMock(
        return_value=GraphQLResponse(field, result, errors=errors, status=status)
    )
    monkeypatch.setattr("alexapy.alexaapi.send_request", req)
    return req


def expected_payload(login, query, variables):
    return (
        login.session,
        "post",
        URL("https://alexa.amazon.com/nexus/v1/graphql"),
        login,
        RequestProfile.WEB_API,
    ), {"data": {"query": query, "variables": variables}, "allow_redirects": False}


@pytest.mark.asyncio
async def test_create_group_returns_native_result(monkeypatch):
    login = make_login()
    group = {"id": GROUP, "friendlyName": {"value": {"text": "Office"}}}
    req = mock_transport(monkeypatch, "createDeviceGroup", {"deviceGroup": group})
    assert (
        await AlexaAPI.create_device_group_gql(login, "Office", [ECHO, ECHO]) == group
    )
    args, kwargs = expected_payload(
        login,
        GQL_CREATE_DEVICE_GROUP,
        {"friendlyName": "Office", "memberDeviceIds": [ECHO]},
    )
    req.assert_awaited_once_with(*args, **kwargs)
    login._refresh_session_if_expired.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_group_with_explicit_home_ids(monkeypatch):
    login = make_login()
    group = {"id": GROUP}
    req = mock_transport(monkeypatch, "createDeviceGroup", {"deviceGroup": group})
    assert (
        await AlexaAPI.create_device_group_gql(
            login, "Office", home_ids=["HOME_1", "HOME_1"]
        )
        == group
    )
    args, kwargs = expected_payload(
        login,
        GQL_CREATE_DEVICE_GROUP,
        {"friendlyName": "Office", "homeIds": ["HOME_1"]},
    )
    req.assert_awaited_once_with(*args, **kwargs)


@pytest.mark.asyncio
async def test_create_name_only_omits_member_list(monkeypatch):
    login = make_login()
    req = mock_transport(
        monkeypatch, "createDeviceGroup", {"deviceGroup": {"id": GROUP}}
    )
    assert await AlexaAPI.create_device_group_gql(login, "Office") == {"id": GROUP}
    args, kwargs = expected_payload(
        login, GQL_CREATE_DEVICE_GROUP, {"friendlyName": "Office"}
    )
    req.assert_awaited_once_with(*args, **kwargs)


@pytest.mark.asyncio
async def test_explicit_empty_member_list_is_preserved(monkeypatch):
    login = make_login()
    req = mock_transport(
        monkeypatch, "createDeviceGroup", {"deviceGroup": {"id": GROUP}}
    )
    assert await AlexaAPI.create_device_group_gql(login, "Office", []) == {"id": GROUP}
    args, kwargs = expected_payload(
        login,
        GQL_CREATE_DEVICE_GROUP,
        {"friendlyName": "Office", "memberDeviceIds": []},
    )
    req.assert_awaited_once_with(*args, **kwargs)


@pytest.mark.asyncio
async def test_rename_group(monkeypatch):
    login = make_login()
    req = mock_transport(
        monkeypatch,
        "updateDeviceGroup",
        {
            "deviceGroup": {
                "id": GROUP,
                "friendlyName": {"value": {"text": "Living Room"}},
            }
        },
    )
    assert await AlexaAPI.rename_device_group_gql(login, GROUP, "Living Room")
    args, kwargs = expected_payload(
        login,
        GQL_RENAME_DEVICE_GROUP,
        {"deviceGroupId": GROUP, "friendlyName": "Living Room"},
    )
    req.assert_awaited_once_with(*args, **kwargs)


@pytest.mark.asyncio
async def test_rename_rejects_malformed_name_response(monkeypatch):
    login = make_login()
    mock_transport(
        monkeypatch,
        "updateDeviceGroup",
        {"deviceGroup": {"id": GROUP, "friendlyName": None}},
    )
    assert await AlexaAPI.rename_device_group_gql(login, GROUP, "Office") is False


@pytest.mark.asyncio
async def test_replace_group_members(monkeypatch):
    login = make_login()
    req = mock_transport(
        monkeypatch,
        "updateDeviceGroup",
        {"deviceGroup": {"id": GROUP}},
    )
    assert await AlexaAPI.set_device_group_members_gql(login, GROUP, [ECHO, ECHO])
    args, kwargs = expected_payload(
        login,
        GQL_REPLACE_DEVICE_GROUP_MEMBERS,
        {"deviceGroupId": GROUP, "memberDeviceIds": [ECHO]},
    )
    req.assert_awaited_once_with(*args, **kwargs)


@pytest.mark.asyncio
async def test_replace_members_does_not_require_member_details(monkeypatch):
    login = make_login()
    mock_transport(
        monkeypatch,
        "updateDeviceGroup",
        {"deviceGroup": {"id": GROUP}},
    )
    assert await AlexaAPI.set_device_group_members_gql(login, GROUP, [ECHO])


@pytest.mark.asyncio
async def test_replace_members_rejects_mismatched_group_id(monkeypatch):
    login = make_login()
    mock_transport(
        monkeypatch,
        "updateDeviceGroup",
        {"deviceGroup": {"id": "amzn1.alexa.endpointGroup.OTHER"}},
    )
    assert not await AlexaAPI.set_device_group_members_gql(login, GROUP, [ECHO])


@pytest.mark.asyncio
async def test_delete_group(monkeypatch):
    login = make_login()
    req = mock_transport(monkeypatch, "deleteDeviceGroup", {"deviceGroupId": GROUP})
    assert await AlexaAPI.delete_device_group_gql(login, GROUP)
    args, kwargs = expected_payload(
        login, GQL_DELETE_DEVICE_GROUP, {"deviceGroupId": GROUP}
    )
    req.assert_awaited_once_with(*args, **kwargs)


@pytest.mark.parametrize(
    ("method", "args", "expected"),
    [
        ("create_device_group_gql", ("",), None),
        ("create_device_group_gql", ("Office", ["OLD_PHOENIX_ID"]), None),
        ("rename_device_group_gql", ("OLD_PHOENIX_ID", "Office"), False),
        ("rename_device_group_gql", (GROUP, " "), False),
        ("set_device_group_members_gql", (GROUP, ["OLD_PHOENIX_ID"]), False),
        ("delete_device_group_gql", ("OLD_PHOENIX_ID",), False),
    ],
)
@pytest.mark.asyncio
async def test_invalid_inputs_never_send_mutations(monkeypatch, method, args, expected):
    req = AsyncMock()
    monkeypatch.setattr("alexapy.alexaapi.send_request", req)
    assert await getattr(AlexaAPI, method)(make_login(), *args) is expected
    req.assert_not_awaited()


@pytest.mark.parametrize("status", [301, 403, 500])
@pytest.mark.asyncio
async def test_mutation_http_failures_are_not_retried(monkeypatch, status):
    req = mock_transport(monkeypatch, "createDeviceGroup", {}, status=status)
    assert await AlexaAPI.create_device_group_gql(make_login(), "Office") is None
    assert req.await_count == 1


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, AlexapyLoginError), (429, AlexapyTooManyRequestsError)],
)
@pytest.mark.asyncio
async def test_mutation_auth_and_throttling_raise_without_retry(
    monkeypatch, status, error
):
    login = make_login()
    req = mock_transport(monkeypatch, "createDeviceGroup", {}, status=status)
    with pytest.raises(error):
        await AlexaAPI.create_device_group_gql(login, "Office")
    assert req.await_count == 1
    if status == 401:
        assert login.status["login_successful"] is False


@pytest.mark.asyncio
async def test_mutation_graphql_errors_are_not_retried(monkeypatch):
    req = mock_transport(
        monkeypatch, "createDeviceGroup", {}, errors=[{"message": "Access denied"}]
    )
    assert await AlexaAPI.create_device_group_gql(make_login(), "Office") is None
    assert req.await_count == 1


@pytest.mark.asyncio
async def test_blocked_login_does_not_issue_mutation(monkeypatch):
    login = make_login()
    login.status["login_successful"] = False
    req = AsyncMock()
    monkeypatch.setattr("alexapy.alexaapi.send_request", req)
    assert await AlexaAPI.create_device_group_gql(login, "Office") is None
    req.assert_not_awaited()


@pytest.mark.asyncio
async def test_network_failure_does_not_replay_group_creation(monkeypatch):
    req = AsyncMock(side_effect=ClientConnectionError("connection lost"))
    monkeypatch.setattr("alexapy.alexaapi.send_request", req)
    with pytest.raises(AlexapyConnectionError):
        await AlexaAPI.create_device_group_gql(make_login(), "Office")
    assert req.await_count == 1


@pytest.mark.parametrize(
    "make_members",
    [
        lambda: (item for item in [ECHO]),
        lambda: map(str, [ECHO]),
        lambda: "",
        lambda: ECHO,
        lambda: (ECHO,),
        lambda: [ECHO, None],
    ],
    ids=["generator", "map", "empty-string", "string", "tuple", "none-item"],
)
@pytest.mark.asyncio
async def test_member_input_that_is_not_a_list_of_ids_sends_nothing(
    monkeypatch, make_members
):
    request = mock_transport(monkeypatch, "updateDeviceGroup", None)

    assert (
        await AlexaAPI.set_device_group_members_gql(make_login(), GROUP, make_members())
        is False
    )
    assert (
        await AlexaAPI.create_device_group_gql(make_login(), "Office", make_members())
        is None
    )
    request.assert_not_awaited()
