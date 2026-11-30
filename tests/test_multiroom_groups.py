"""Protocol regression tests for Alexa's official WHAFES/Lemur music groups."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy import alexaapi as module
from alexapy.alexaapi import AlexaAPI
from alexapy.const import GQL_MULTIROOM_SPACES, MULTIROOM_MUSIC_GROUP_TYPE
from alexapy.errors import AlexapyLoginError, AlexapyTooManyRequestsError
from alexapy.request import RequestProfile


class Response:
    def __init__(self, body=None, status=200):
        self._body = body
        self.status = status
        self.reason = "mocked"
        self.url = "https://na-api-alexa.amazon.com/api/wholeHomeAudio/v1/groups"

    async def json(self, content_type=None):
        return self._body


def login():
    return SimpleNamespace(email="test@example.com")


def group(group_id, name="Kitchen + Study", cluster_type=MULTIROOM_MUSIC_GROUP_TYPE):
    return {
        "id": group_id,
        "name": name,
        "clusterType": cluster_type,
        "members": [{"name": "Kitchen", "dsn": "K1", "deviceType": "ECHO"}],
    }


MEMBERS = [
    {"serialNumber": "K1", "deviceType": "ECHO", "accountName": "Kitchen"},
    {"dsn": "S1", "deviceType": "ECHO", "name": "Study"},
]


def set_requests(monkeypatch, *responses):
    mocked = AsyncMock(side_effect=responses)
    monkeypatch.setattr(AlexaAPI, "_multiroom_group_request", mocked)
    return mocked


def set_create_requests(monkeypatch, *responses):
    """Mock a Fuji-selected real device group before WHA creation."""
    monkeypatch.setattr(
        AlexaAPI,
        "get_multiroom_spaces",
        AsyncMock(
            return_value=[
                {"id": "amzn1.alexa.endpointGroup.SPACE1", "spaceId": "SPACE1"}
            ]
        ),
    )
    return set_requests(monkeypatch, *responses)


@pytest.mark.asyncio
async def test_grouping_device_discovery_uses_official_wha_options(monkeypatch):
    # The live official WHA service returns "deviceList", not "devices".
    document = {
        "deviceList": [
            {
                "name": "Kitchen",
                "dsn": "K1",
                "deviceType": "ECHO",
                "deviceCategory": "speaker",
                "deviceTypeGroup": "AlexaDevice",
                "members": [],
                "essid": "Network",
                "eeroBuiltInActive": False,
            }
        ]
    }
    mocked = set_requests(monkeypatch, Response(document))
    assert await AlexaAPI.get_multiroom_grouping_devices(login()) == document
    assert mocked.call_args.args[0] == "get"
    assert mocked.call_args.args[2] == "/api/wholeHomeAudio/v1/devices"
    assert mocked.call_args.kwargs == {
        "query": {"showTuple": "true", "clusterType": "cluster"}
    }


@pytest.mark.asyncio
async def test_grouping_device_discovery_preserves_optional_premises_id(monkeypatch):
    """Hermes 293273 -> 293274 -> 41040 forwards the selected premise ID."""
    document = {"deviceList": []}
    mocked = set_requests(monkeypatch, Response(document))
    assert (
        await AlexaAPI.get_multiroom_grouping_devices(
            login(), premise_id="amzn1.alexa.home.HOME1"
        )
        == document
    )
    mocked.assert_awaited_once_with(
        "get",
        login(),
        "/api/wholeHomeAudio/v1/devices",
        query={
            "showTuple": "true",
            "clusterType": "cluster",
            "premiseId": "amzn1.alexa.home.HOME1",
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("premise_id", ["", 123])
async def test_grouping_device_discovery_rejects_invalid_premises_id(
    monkeypatch, premise_id
):
    mocked = set_requests(monkeypatch)
    assert (
        await AlexaAPI.get_multiroom_grouping_devices(login(), premise_id=premise_id)
        is None
    )
    mocked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [None, "unexpected", 42])
async def test_grouping_device_discovery_rejects_unexpected_response(monkeypatch, body):
    set_requests(monkeypatch, Response(body))
    assert await AlexaAPI.get_multiroom_grouping_devices(login()) is None


@pytest.mark.asyncio
async def test_list_multiroom_spaces_uses_official_device_group_query(monkeypatch):
    """Hermes 293397/291555 uses DeviceGroup.entityId, not Home.id."""
    group_id = "amzn1.alexa.endpointGroup.12345678-1234-5678-9abc-123456789012"
    item = {
        "id": group_id,
        "friendlyName": {"value": {"text": "Study"}},
    }
    static_request = AsyncMock(
        return_value=Response(
            {
                "data": {
                    "listDeviceGroups": {
                        "deviceGroups": [item],
                        "completeResult": True,
                        "paginationInfo": {"nextToken": None},
                    }
                }
            }
        )
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", static_request)
    wha_request = set_requests(monkeypatch)
    account = login()
    assert await AlexaAPI.get_multiroom_spaces(account) == [
        {
            **item,
            "name": "Study",
            "spaceId": "12345678-1234-5678-9abc-123456789012",
        }
    ]
    static_request.assert_awaited_once_with(
        "post", account, "/nexus/v1/graphql", data={"query": GQL_MULTIROOM_SPACES}
    )
    wha_request.assert_not_awaited()
    assert "listDeviceGroups(listDeviceGroupsInput: {})" in GQL_MULTIROOM_SPACES
    assert "friendlyName { value { text } }" in GQL_MULTIROOM_SPACES
    assert "homes(" not in GQL_MULTIROOM_SPACES
    assert "memberDevices" not in GQL_MULTIROOM_SPACES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"errors": [{"message": "invalid"}]},
        {"data": {"listDeviceGroups": {"deviceGroups": [{"name": "missing id"}]}}},
        {
            "data": {
                "listDeviceGroups": {
                    "deviceGroups": [{"id": "amzn1.alexa.home.HOME1"}],
                    "completeResult": True,
                    "paginationInfo": {},
                }
            }
        },
        {
            "data": {
                "listDeviceGroups": {
                    "deviceGroups": [{"id": "amzn1.alexa.endpointGroup."}],
                    "completeResult": True,
                    "paginationInfo": {},
                }
            }
        },
        {
            "data": {
                "listDeviceGroups": {
                    "deviceGroups": [{"id": "amzn1.alexa.endpointGroup." + "a" * 51}],
                    "completeResult": True,
                    "paginationInfo": {},
                }
            }
        },
        {"data": {"listDeviceGroups": {"deviceGroups": "malformed"}}},
        {
            "data": {
                "listDeviceGroups": {
                    "deviceGroups": [],
                    "completeResult": False,
                    "paginationInfo": {},
                }
            }
        },
        {
            "data": {
                "listDeviceGroups": {
                    "deviceGroups": [],
                    "completeResult": True,
                    "paginationInfo": {"nextToken": "more"},
                }
            }
        },
        {"data": {"homes": {"items": [{"id": "amzn1.alexa.home.HOME1"}]}}},
    ],
)
async def test_list_multiroom_spaces_rejects_invalid_response(monkeypatch, data):
    monkeypatch.setattr(
        AlexaAPI, "_static_request", AsyncMock(return_value=Response(data))
    )
    assert await AlexaAPI.get_multiroom_spaces(login()) is None


@pytest.mark.asyncio
async def test_get_multiroom_groups_requests_official_v1_group_list(monkeypatch):
    expected = group("MRM1")
    mocked = set_requests(monkeypatch, Response({"groups": [expected]}))
    assert await AlexaAPI.get_multiroom_music_groups(login()) == [expected]
    assert mocked.call_args.args[0] == "get"
    assert mocked.call_args.args[2] == "/api/wholeHomeAudio/v1/groups"
    assert mocked.call_args.kwargs == {}


@pytest.mark.asyncio
async def test_get_multiroom_groups_excludes_stereo_pairs_and_other_groups(monkeypatch):
    music = group("MRM1")
    stereo = group("PAIR1", cluster_type="AP1F6KUH00XPV")
    set_requests(monkeypatch, Response({"groups": [stereo, music]}))
    assert await AlexaAPI.get_multiroom_music_groups(login()) == [music]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"unexpected": []}, {"groups": {}}, {"groups": [3]}])
async def test_get_multiroom_groups_rejects_unexpected_json(monkeypatch, body):
    set_requests(monkeypatch, Response(body))
    assert await AlexaAPI.get_multiroom_music_groups(login()) is None


@pytest.mark.asyncio
async def test_create_group_uses_official_v2_payload_and_rediscovers(monkeypatch):
    created = group("MRM2")
    mocked = set_create_requests(
        monkeypatch,
        Response({"groups": [group("MRM1", "Existing")]}),
        Response({"id": "MRM2"}, status=201),
        Response({"groups": [group("MRM1", "Existing"), created]}),
    )
    result = await AlexaAPI.create_multiroom_music_group(
        login(), "Kitchen + Study", MEMBERS, space_id="SPACE1"
    )
    assert result == created
    assert mocked.await_count == 3
    assert mocked.await_args_list[1].args[::2] == (
        "post",
        "/api/wholeHomeAudio/v2/groups",
    )
    assert mocked.await_args_list[1].kwargs["data"] == {
        "groupType": MULTIROOM_MUSIC_GROUP_TYPE,
        "groupId": None,
        "name": "Kitchen + Study",
        "spaceId": "SPACE1",
        "device3PDASelected": False,
        "members": [
            {"dsn": "K1", "deviceType": "ECHO", "speakerChannel": "ALL"},
            {"dsn": "S1", "deviceType": "ECHO", "speakerChannel": "ALL"},
        ],
    }


@pytest.mark.asyncio
async def test_create_group_accepts_minimal_native_member_fields(monkeypatch):
    """Fuji CreateGroupV2 only requires dsn and deviceType from each speaker."""
    created = group("MRM2", "Test")
    mocked = set_create_requests(
        monkeypatch,
        Response({"groups": []}),
        Response({}, status=200),
        Response({"groups": [created]}),
    )
    result = await AlexaAPI.create_multiroom_music_group(
        login(),
        "Test",
        [{"dsn": "A", "deviceType": "ECHO"}, {"dsn": "B", "deviceType": "ECHO"}],
        space_id="SPACE1",
    )
    assert result == created
    assert mocked.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "members"),
    [
        ("", MEMBERS),
        ("  ", MEMBERS),
        ("Test", MEMBERS[:1]),
        ("Test", MEMBERS * 6),
        ("Test", MEMBERS * 2),
        ("Test", [{"dsn": "K1", "deviceType": "ECHO"}] * 2),
    ],
)
async def test_create_group_refuses_invalid_inputs_without_network(
    monkeypatch, name, members
):
    mocked = set_requests(monkeypatch)
    assert (
        await AlexaAPI.create_multiroom_music_group(
            login(), name, members, space_id="SPACE1"
        )
        is None
    )
    mocked.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "space_id",
    [
        "",
        "   ",
        None,
        9,
        "amzn1.alexa.home.12345678-1234-5678-9abc-123456789012",
        "HOME.ID",
        "amzn1.alexa.endpointGroup.12345678-1234-5678-9abc-123456789012",
        "A" * 51,
    ],
)
async def test_create_group_refuses_invalid_space_id_without_network(
    monkeypatch, space_id
):
    mocked = set_requests(monkeypatch)
    assert (
        await AlexaAPI.create_multiroom_music_group(
            login(), "Test", MEMBERS, space_id=space_id
        )
        is None
    )
    mocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_group_rejects_existing_name_without_mutation(monkeypatch):
    mocked = set_create_requests(
        monkeypatch, Response({"groups": [group("OLD", "Kitchen + Study")]})
    )
    assert (
        await AlexaAPI.create_multiroom_music_group(
            login(), "Kitchen + Study", MEMBERS, space_id="SPACE1"
        )
        is None
    )
    assert mocked.await_count == 1


@pytest.mark.asyncio
async def test_create_group_aborts_if_preflight_list_fails(monkeypatch):
    mocked = set_create_requests(monkeypatch, None)
    assert (
        await AlexaAPI.create_multiroom_music_group(
            login(), "Kitchen + Study", MEMBERS, space_id="SPACE1"
        )
        is None
    )
    assert mocked.await_count == 1


@pytest.mark.asyncio
async def test_create_group_does_not_repeat_ambiguous_mutation(monkeypatch):
    mocked = set_create_requests(
        monkeypatch,
        Response({"groups": []}),
        Response({"accepted": True}, status=200),
        Response({"groups": []}),
    )
    assert (
        await AlexaAPI.create_multiroom_music_group(
            login(), "Kitchen + Study", MEMBERS, space_id="SPACE1"
        )
        is None
    )
    assert mocked.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("spaces", [None, [], [{"spaceId": "OTHER"}]])
async def test_create_group_refuses_unverified_space_without_mutation(
    monkeypatch, spaces
):
    """A bare home-ID suffix must never pass as a selected DeviceGroup ID."""
    mocked = set_requests(
        monkeypatch,
        Response({"groups": []}),
        Response({"id": "WRONG_CREATE"}, status=200),
        Response({"groups": [group("WRONG_CREATE")]}),
    )
    spaces_request = AsyncMock(return_value=spaces)
    monkeypatch.setattr(AlexaAPI, "get_multiroom_spaces", spaces_request)
    account = login()
    assert (
        await AlexaAPI.create_multiroom_music_group(
            account, "Kitchen + Study", MEMBERS, space_id="SPACE1"
        )
        is None
    )
    spaces_request.assert_awaited_once_with(account)
    mocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_group_refuses_ambiguous_same_name_result(monkeypatch):
    """Never select one of two concurrent groups by arbitrary list position."""
    mocked = set_create_requests(
        monkeypatch,
        Response({"groups": []}),
        Response({"accepted": True}, status=200),
        Response({"groups": [group("NEW1"), group("NEW2")]}),
    )
    assert (
        await AlexaAPI.create_multiroom_music_group(
            login(), "Kitchen + Study", MEMBERS, space_id="SPACE1"
        )
        is None
    )
    assert mocked.await_count == 3


@pytest.mark.asyncio
async def test_delete_group_sends_official_lemur_body_and_verifies(monkeypatch):
    existing = group("group/one")
    mocked = set_requests(
        monkeypatch,
        Response({"groups": [existing]}),
        Response(None, status=204),
        Response({"groups": []}),
    )
    assert await AlexaAPI.delete_multiroom_music_group(login(), "group/one")
    assert mocked.await_count == 3
    assert mocked.await_args_list[1].args[0] == "delete"
    assert mocked.await_args_list[1].args[2] == "/api/lemur/tail/group%2Fone"
    assert mocked.await_args_list[1].kwargs == {
        "data": {
            **existing,
            "requestContext": {
                "platform": "APP",
                "category": None,
                "ingressMetadata": {},
            },
        }
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "existing",
    [
        [],
        [group("G1", cluster_type="AP1F6KUH00XPV")],
        [{"id": "G1", "name": "Bad", "clusterType": MULTIROOM_MUSIC_GROUP_TYPE}],
    ],
)
async def test_delete_group_refuses_unknown_or_incorrect_cluster(monkeypatch, existing):
    mocked = set_requests(monkeypatch, Response({"groups": existing}))
    assert not await AlexaAPI.delete_multiroom_music_group(login(), "G1")
    assert mocked.await_count == 1


@pytest.mark.asyncio
async def test_delete_group_requires_confirmed_removal(monkeypatch):
    existing = group("G1")
    mocked = set_requests(
        monkeypatch,
        Response({"groups": [existing]}),
        Response(None, status=204),
        Response({"groups": [existing]}),
    )
    assert not await AlexaAPI.delete_multiroom_music_group(login(), "G1")
    assert mocked.await_count == 3


@pytest.mark.asyncio
async def test_transport_uses_verified_regional_host_and_rejects_redirects(monkeypatch):
    login_obj = SimpleNamespace(
        url="amazon.de",
        email="user@example.com",
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        session=SimpleNamespace(closed=False),
        _refresh_session_if_expired=AsyncMock(),
        test_loggedin=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://eu-api-alexa.amazon.com"),
    )

    mocked = AsyncMock(return_value=Response({"groups": []}))
    monkeypatch.setattr(module, "send_request", mocked)
    assert (
        await AlexaAPI._multiroom_group_request(
            "get", login_obj, "/api/wholeHomeAudio/v1/groups", query={"type": "MRM"}
        )
        is not None
    )
    assert mocked.call_args.args[2].host == "eu-api-alexa.amazon.com"
    assert mocked.call_args.args[4] is RequestProfile.AUXILIARY_API
    assert mocked.call_args.kwargs["allow_redirects"] is False
    assert mocked.call_args.args[2].query["type"] == "MRM"

    mocked.return_value = Response(status=302)
    assert (
        await AlexaAPI._multiroom_group_request(
            "post", login_obj, "/api/wholeHomeAudio/v2/groups", data={"x": 1}
        )
        is None
    )
    assert mocked.await_count == 2

    # The delete helper percent-encodes group IDs. The URL builder must not
    # escape those percent signs a second time on the actual wire.
    mocked.return_value = Response({}, status=200)
    await AlexaAPI._multiroom_group_request(
        "delete", login_obj, "/api/lemur/tail/group%2Fone", data={"id": "group/one"}
    )
    assert mocked.call_args.args[2].raw_path == "/api/lemur/tail/group%2Fone"


@pytest.mark.asyncio
async def test_transport_refuses_untrusted_endpoint_before_request(monkeypatch):
    user = SimpleNamespace(url="amazon.com")
    monkeypatch.setattr(
        AlexaAPI, "_get_alexa_api_base", AsyncMock(return_value="https://example.com")
    )
    mocked = AsyncMock()
    monkeypatch.setattr(module, "send_request", mocked)
    with pytest.raises(ValueError, match="Unexpected Alexa"):
        await AlexaAPI._multiroom_group_request(
            "delete", user, "/api/lemur/tail/X", data={"id": "X"}
        )
    mocked.assert_not_awaited()


@pytest.mark.asyncio
async def test_transport_reauthenticates_one_time_on_401(monkeypatch):
    user = SimpleNamespace(
        url="amazon.com",
        email="user@example.com",
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        session=SimpleNamespace(closed=False),
        _refresh_session_if_expired=AsyncMock(),
        test_loggedin=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://na-api-alexa.amazon.com"),
    )
    request = AsyncMock(side_effect=[Response(status=401), Response({}, status=200)])
    monkeypatch.setattr(module, "send_request", request)
    assert (
        await AlexaAPI._multiroom_group_request(
            "get", user, "/api/wholeHomeAudio/v1/groups"
        )
        is not None
    )
    user.test_loggedin.assert_awaited_once()
    assert request.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["post", "delete", "put"])
async def test_transport_does_not_retry_mutations_on_401(monkeypatch, method):
    """An authorization failure must not cause an automatic second mutation."""
    user = SimpleNamespace(
        url="amazon.com",
        email="user@example.com",
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        session=SimpleNamespace(closed=False),
        _refresh_session_if_expired=AsyncMock(),
        test_loggedin=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://na-api-alexa.amazon.com"),
    )
    request = AsyncMock(side_effect=[Response(status=401), Response({}, status=200)])
    monkeypatch.setattr(module, "send_request", request)
    assert (
        await AlexaAPI._multiroom_group_request(
            method, user, "/api/wholeHomeAudio/v2/groups", data={"id": "draft"}
        )
        is None
    )
    request.assert_awaited_once()
    user.test_loggedin.assert_awaited_once()
    assert user.status == {"login_successful": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "post", "delete"])
async def test_transport_fails_an_unverified_login_on_401(monkeypatch, method):
    """When the login check fails too, the 401 is a login failure as before."""
    user = SimpleNamespace(
        url="amazon.com",
        email="user@example.com",
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        session=SimpleNamespace(closed=False),
        _refresh_session_if_expired=AsyncMock(),
        test_loggedin=AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://na-api-alexa.amazon.com"),
    )
    request = AsyncMock(return_value=Response(status=401))
    monkeypatch.setattr(module, "send_request", request)
    with pytest.raises(AlexapyLoginError):
        await AlexaAPI._multiroom_group_request(
            method, user, "/api/wholeHomeAudio/v2/groups"
        )
    request.assert_awaited_once()
    assert user.status["login_successful"] is False


@pytest.mark.asyncio
async def test_transport_keeps_a_verified_login_when_a_read_stays_401(monkeypatch):
    """A host that keeps answering 401 returns no data and leaves the login alone."""
    user = SimpleNamespace(
        url="amazon.de",
        email="user@example.com",
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        session=SimpleNamespace(closed=False),
        _refresh_session_if_expired=AsyncMock(),
        test_loggedin=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://eu-api-alexa.amazon.com"),
    )
    request = AsyncMock(return_value=Response(status=401))
    monkeypatch.setattr(module, "send_request", request)
    assert (
        await AlexaAPI._multiroom_group_request(
            "get", user, "/api/wholeHomeAudio/v1/groups"
        )
        is None
    )
    assert request.await_count == 2
    assert user.status == {"login_successful": True}


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_transport_preserves_throttle_error(monkeypatch):
    user = SimpleNamespace(
        url="amazon.com",
        email="user@example.com",
        close_requested=False,
        status={"login_successful": True},
        stats=None,
        session=SimpleNamespace(closed=False),
        _refresh_session_if_expired=AsyncMock(),
    )
    monkeypatch.setattr(
        AlexaAPI,
        "_get_alexa_api_base",
        AsyncMock(return_value="https://na-api-alexa.amazon.com"),
    )
    request = AsyncMock(return_value=Response(status=429))
    monkeypatch.setattr(module, "send_request", request)
    with pytest.raises(AlexapyTooManyRequestsError):
        await AlexaAPI._multiroom_group_request(
            "post", user, "/api/wholeHomeAudio/v2/groups", data={}
        )
    assert request.await_count == 1
