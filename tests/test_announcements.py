"""Tests for announcement speech and display content."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from alexapy.alexaapi import AlexaAPI


@pytest.fixture
def api(monkeypatch):
    """Return an Alexa API with isolated sequence state."""
    for attr in ("_sequence_queue", "_sequence_lock"):
        monkeypatch.setattr(AlexaAPI, attr, {})
    login = SimpleNamespace(
        session=Mock(),
        url="amazon.com",
        email="announcement@example.com",
        customer_id="customer",
        _headers={},
        _get_cookies_from_session=Mock(return_value={"csrf": Mock(value="csrf")}),
    )
    device = SimpleNamespace(
        _device_family="ECHO",
        _device_type="TYPE",
        device_serial_number="SERIAL",
        _locale="en-US",
    )
    return AlexaAPI(device, login)


@pytest.mark.parametrize(
    ("method", "kwargs", "expected_body", "expected_speech"),
    [
        ("all", {}, "<speak>Hello</speak>", "<speak>Hello</speak>"),
        ("all", {"display_body": None}, "<speak>Hello</speak>", "<speak>Hello</speak>"),
        ("all", {"display_body": "Hello"}, "Hello", "<speak>Hello</speak>"),
        ("all", {"display_body": ""}, "", "<speak>Hello</speak>"),
        ("SHOW", {"display_body": "Hello"}, "Hello", ""),
        ("show", {}, "<speak>Hello</speak>", ""),
        ("SPEAK", {"display_body": "Hello"}, "", "<speak>Hello</speak>"),
        ("speak", {}, "", "<speak>Hello</speak>"),
    ],
)
async def test_announcement_content(
    api, monkeypatch, method, kwargs, expected_body, expected_speech
):
    """Keep speech and display independent while preserving existing defaults."""
    run_behavior = AsyncMock()
    monkeypatch.setattr(api, "run_behavior", run_behavior)

    await api.send_announcement(
        "<speak>Hello</speak>",
        method=method,
        title="Notice",
        queue_delay=0,
        **kwargs,
    )

    run_behavior.assert_awaited_once_with(
        {
            "@type": "com.amazon.alexa.behaviors.model.OpaquePayloadOperationNode",
            "type": "AlexaAnnouncement",
            "operationPayload": {
                "deviceType": "TYPE",
                "deviceSerialNumber": "SERIAL",
                "locale": "en-US",
                "customerId": "customer",
                "expireAfter": "PT5S",
                "content": [
                    {
                        "locale": "en-US",
                        "display": {
                            "title": "" if method.lower() == "speak" else "Notice",
                            "body": expected_body,
                        },
                        "speak": {"type": "text", "value": expected_speech},
                    }
                ],
                "target": {
                    "customerId": "customer",
                    "devices": [
                        {"deviceSerialNumber": "SERIAL", "deviceTypeId": "TYPE"}
                    ],
                },
                "skillId": "amzn1.ask.1p.routines.messaging",
            },
        },
        queue_delay=0,
    )


@pytest.mark.parametrize("customer_id", [None, "other-customer"])
async def test_announcement_all_devices(api, monkeypatch, customer_id):
    """An account-wide announcement omits individual target devices."""
    post_request = AsyncMock()
    monkeypatch.setattr(api, "_post_request", post_request)
    process_targets = Mock(side_effect=AssertionError("unexpected enumeration"))
    monkeypatch.setattr(api, "process_targets", process_targets)

    await api.send_announcement(
        "Hello", customer_id=customer_id, all_devices=True, queue_delay=0
    )

    post_request.assert_awaited_once()
    assert post_request.call_args.args == ("/api/behaviors/preview",)
    data = post_request.call_args.kwargs["data"]
    assert data["behaviorId"] == "PREVIEW"
    node = json.loads(data["sequenceJson"])["startNode"]
    assert node["type"] == "AlexaAnnouncement"
    payload = node["operationPayload"]
    assert payload["target"] == {"customerId": customer_id or "customer"}
    assert "deviceSerialNumber" not in payload
    assert "deviceType" not in payload
    process_targets.assert_not_called()


@pytest.mark.parametrize("targets", [[], ["SERIAL"]])
async def test_announcement_rejects_conflicting_targets(api, monkeypatch, targets):
    """Do not silently broaden an explicitly targeted announcement."""
    post_request = AsyncMock()
    monkeypatch.setattr(api, "_post_request", post_request)
    with pytest.raises(ValueError, match="all_devices"):
        await api.send_announcement("Hello", targets=targets, all_devices=True)
    post_request.assert_not_called()


@pytest.mark.parametrize(
    ("targets", "expected_serials"),
    [
        (None, ["SERIAL"]),
        ([], ["SERIAL"]),
        (["Kitchen"], ["SECOND"]),
        (["SERIAL", "SECOND"], ["SERIAL", "SECOND"]),
    ],
)
async def test_announcement_individual_target_compatibility(
    api, monkeypatch, targets, expected_serials
):
    """Default and explicitly selected targets keep the existing semantics."""
    monkeypatch.setitem(
        AlexaAPI.devices,
        api._login.email,
        [
            {"serialNumber": "SERIAL", "accountName": "Room", "deviceType": "TYPE"},
            {
                "serialNumber": "SECOND",
                "accountName": "Kitchen",
                "deviceType": "OTHER",
            },
        ],
    )
    send = AsyncMock()
    monkeypatch.setattr(api, "run_behavior", send)

    await api.send_announcement("Test", targets=targets, all_devices=False)

    payload = send.call_args.args[0]["operationPayload"]
    assert [dev["deviceSerialNumber"] for dev in payload["target"]["devices"]] == (
        expected_serials
    )


async def test_announcement_group_targets_remain_intact(api, monkeypatch):
    """The all-devices option must not change WHA group targeting."""
    monkeypatch.setitem(
        AlexaAPI.devices,
        api._login.email,
        [
            {"serialNumber": "SERIAL", "accountName": "Room", "deviceType": "TYPE"},
            {"serialNumber": "SECOND", "accountName": "Kitchen", "deviceType": "OTHER"},
            {"serialNumber": "THIRD", "accountName": "Other", "deviceType": "THIRD"},
        ],
    )
    api._device._device_family = "WHA"
    api._device._cluster_members = ["SERIAL", "SECOND"]
    send = AsyncMock()
    monkeypatch.setattr(api, "run_behavior", send)

    await api.send_announcement("Test")

    payload = send.call_args.args[0]["operationPayload"]
    assert [d["deviceSerialNumber"] for d in payload["target"]["devices"]] == [
        "SERIAL",
        "SECOND",
    ]
