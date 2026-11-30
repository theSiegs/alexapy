"""Regression tests for Nexus light mutations."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alexapy import AlexaAPI
from alexapy.smart_home_state import feature_states


def endpoint(endpoint_id):
    """Create one account discovery pairing."""
    return {"id": endpoint_id, "legacyAppliance": {"entityId": "legacy"}}


def run_control(*, endpoints=None, alter=None, **kwargs):
    """Exercise real mutation construction and response validation."""
    async def request(method, login, uri, *, data):
        assert method == "post"
        assert uri == "/nexus/v1/graphql"
        assert login is account
        requests.extend(data["variables"]["setEndpointFeaturesInput"][
            "featureControlRequests"
        ])
        replies = [
            {k: v for k, v in item.items() if k != "payload"} | {"code": "SUCCESS"}
            for item in reversed(requests)
        ]
        body = {"data": {"setEndpointFeatures": {
            "featureControlResponses": replies, "errors": [],
        }}}
        if alter:
            alter(body)
        return SimpleNamespace(status=200, json=AsyncMock(return_value=body))

    account = SimpleNamespace(email="account", status={})
    requests = []
    with patch.object(AlexaAPI, "_static_request", side_effect=request):
        result = asyncio.run(
            AlexaAPI.set_light_state_gql(
                account, "legacy", endpoints=endpoints, **kwargs
            )
        )
    return result, requests


def test_power_off_and_zero_brightness():
    """False and zero generate explicit, confirmed operations."""
    accepted, requests = run_control(
        endpoints=[endpoint("endpoint-a")], power_on=False, brightness=0
    )
    assert accepted is True
    assert [r["featureOperationName"] for r in requests] == ["turnOff", "setBrightness"]
    assert requests[1]["payload"] == {"brightness": 0}


def test_color_and_kelvin_payloads():
    """Color uses normalized HSB and color temperature uses kelvin."""
    for options, expected in (
        (
            {"color": (50, 0.25, 0.5)},
            {"color": {"hue": 50, "saturation": 0.25, "brightness": 0.5}},
        ),
        ({"color_temperature": 2700}, {"colorTemperatureInKelvin": 2700}),
    ):
        accepted, requests = run_control(endpoints=[endpoint("endpoint-a")], **options)
        assert accepted is True
        assert requests[-1]["payload"] == expected


def test_mapping_is_explicit_per_call():
    """Resolve the same legacy ID separately for each account snapshot."""
    for endpoint_id in ("endpoint-a", "endpoint-b"):
        accepted, requests = run_control(endpoints=[endpoint(endpoint_id)])
        assert accepted is True
        assert requests[0]["endpointId"] == endpoint_id
    for rows in ([], [endpoint("endpoint-a"), endpoint("endpoint-b")]):
        assert run_control(endpoints=rows) == (False, [])


def test_incomplete_or_rejected_mutation():
    """Even HTTP 200 can represent a partial or rejected operation."""
    for change in ("top", "nested", "missing", "duplicate", "rejected", "wrong_id"):
        def alter(body):
            result = body["data"]["setEndpointFeatures"]
            replies = result["featureControlResponses"]
            if change == "top":
                body["errors"] = [{"message": "denied"}]
            elif change == "nested":
                result["errors"] = [{"code": "INVALID_VALUE"}]
            elif change == "missing":
                replies.pop()
            elif change == "duplicate":
                replies[0] = deepcopy(replies[1])
            elif change == "rejected":
                replies[0]["code"] = "UNSUPPORTED_OPERATION"
            else:
                replies[0]["endpointId"] = "different-endpoint"

        accepted, _ = run_control(
            endpoints=[endpoint("endpoint-a")], brightness=40, alter=alter
        )
        assert accepted is False, change


def test_light_state_false_zero_and_kelvin():
    """Normalize Boolean power and keep zero and kelvin samples."""
    states = feature_states([{"properties": [
        {"__typename": "Power", "powerStateValue": False},
        {"__typename": "Brightness", "brightnessStateValue": 0},
        {"__typename": "ColorTemperature", "colorTemperatureInKelvinStateValue": 2700},
    ]}])
    assert {state["name"]: state["value"] for state in states} == {
        "powerState": False,
        "brightness": 0,
        "colorTemperatureInKelvin": 2700,
    }
