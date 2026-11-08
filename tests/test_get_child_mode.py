from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from alexapy.alexaapi import AlexaAPI


class FakeResponse:
    def __init__(self, *, json_body):
        self._json_body = json_body

    async def json(self, content_type=None):
        return self._json_body


def make_login(*, email="user@example.com", url="amazon.de"):
    return SimpleNamespace(
        email=email,
        url=url,
        resolve_parent_dashboard_host=AsyncMock(
            return_value=f"{'eltern' if url == 'amazon.de' else 'parents'}.{url}"
        ),
    )


@pytest.mark.asyncio
async def test_get_child_mode_true(monkeypatch):
    login = make_login()
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body={"isChildDirectedDevice": True})),
    )
    monkeypatch.setattr(
        "alexapy.alexaapi.get_json_value", AsyncMock(return_value=(True, True))
    )

    assert await AlexaAPI.get_child_mode(login, "SERIAL", "TYPE") is True


@pytest.mark.asyncio
async def test_get_child_mode_false(monkeypatch):
    login = make_login()
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(
            return_value=FakeResponse(json_body={"isChildDirectedDevice": False})
        ),
    )
    monkeypatch.setattr(
        "alexapy.alexaapi.get_json_value", AsyncMock(return_value=(False, True))
    )

    assert await AlexaAPI.get_child_mode(login, "SERIAL", "TYPE") is False


@pytest.mark.asyncio
async def test_get_child_mode_builds_correct_request(monkeypatch):
    login = make_login()
    req = AsyncMock(
        return_value=FakeResponse(json_body={"isChildDirectedDevice": True})
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", req)
    monkeypatch.setattr(
        "alexapy.alexaapi.get_json_value", AsyncMock(return_value=(True, True))
    )

    await AlexaAPI.get_child_mode(login, "SERIAL123", "TYPE456")

    args, kwargs = req.call_args
    assert args[0] == "get"
    assert args[2] == "/api/device/op-mode"
    assert kwargs["query"] == {
        "deviceType": "TYPE456",
        "deviceSerialNumber": "SERIAL123",
    }


@pytest.mark.asyncio
async def test_disable_child_mode_posts_unassign(monkeypatch):
    login = make_login()
    req = AsyncMock(return_value=None)
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    await AlexaAPI.disable_child_mode(login, "SERIAL123", "TYPE456")

    args, _kwargs = req.call_args
    assert args[0] == "post"
    assert args[2] == "/api/unassign-device-from-child/SERIAL123/TYPE456"


@pytest.mark.asyncio
async def test_get_child_profiles_filters_children(monkeypatch):
    login = make_login()
    members = [
        {"role": "ADULT", "firstName": "A", "directedId": "id-a"},
        {"role": "CHILD", "firstName": "Kid", "directedId": "id-k", "age": 6},
    ]
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body={"members": members})),
    )
    monkeypatch.setattr(
        "alexapy.alexaapi.get_json_value", AsyncMock(return_value=(members, True))
    )

    got = await AlexaAPI.get_child_profiles(login)

    assert got == [
        {"role": "CHILD", "firstName": "Kid", "directedId": "id-k", "age": 6}
    ]


@pytest.mark.asyncio
async def test_get_device_child_returns_id(monkeypatch):
    login = make_login()
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body={"childDirectedId": "id-k"})),
    )
    monkeypatch.setattr(
        "alexapy.alexaapi.get_json_value", AsyncMock(return_value=("id-k", True))
    )

    assert await AlexaAPI.get_device_child(login, "S", "T") == "id-k"


@pytest.mark.asyncio
async def test_get_device_child_none_when_unassigned(monkeypatch):
    login = make_login()
    monkeypatch.setattr(
        AlexaAPI,
        "_static_request",
        AsyncMock(return_value=FakeResponse(json_body={"childDirectedId": None})),
    )
    monkeypatch.setattr(
        "alexapy.alexaapi.get_json_value", AsyncMock(return_value=(None, True))
    )

    assert await AlexaAPI.get_device_child(login, "S", "T") is None


@pytest.mark.asyncio
async def test_enable_child_mode_bootstraps_and_assigns(monkeypatch):
    captured_hosts = []

    def _cookies(site=""):
        captured_hosts.append(site)
        return {"ft-panda-csrf-token": SimpleNamespace(value="TOKEN")}

    login = SimpleNamespace(
        email="user@example.com",
        url="amazon.de",
        _get_cookies_from_session=_cookies,
        resolve_parent_dashboard_host=AsyncMock(return_value="eltern.amazon.de"),
    )
    req = AsyncMock(return_value=None)
    monkeypatch.setattr(AlexaAPI, "_static_request", req)

    await AlexaAPI.enable_child_mode(login, "SERIAL123", "TYPE456", "child-1")

    assert req.call_count == 2
    # 1) CSRF-bootstrap GET on the parent-dashboard subdomain
    a0, k0 = req.call_args_list[0]
    assert a0[0] == "get"
    assert a0[2] == "/oobe/brownie/start/TYPE456/SERIAL123"
    assert k0["sub_domain"] == "eltern"
    # 2) assign POST with body + x-amzn-csrf from the seeded cookie
    a1, k1 = req.call_args_list[1]
    assert a1[0] == "post"
    assert a1[2] == "/ajax/assign-device-to-child"
    assert k1["data"] == {
        "deviceId": "SERIAL123",
        "deviceTypeId": "TYPE456",
        "childDirectedId": "child-1",
    }
    assert k1["additional_headers"]["x-amzn-csrf"] == "TOKEN"
    assert k1["sub_domain"] == "eltern"
    # CSRF cookie must be read for the parent-dashboard host
    assert "eltern.amazon.de" in captured_hosts


@pytest.mark.asyncio
async def test_parent_dashboard_subdomain_region():
    assert (
        await AlexaAPI._parent_dashboard_subdomain(make_login(url="amazon.de"))
        == "eltern"
    )
    assert (
        await AlexaAPI._parent_dashboard_subdomain(make_login(url="amazon.com"))
        == "parents"
    )
