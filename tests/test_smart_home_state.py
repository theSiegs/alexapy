"""Regression tests for GraphQL smart-home state reads."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from alexapy import AlexaAPI
from alexapy.errors import AlexapyLoginCloseRequested, AlexapyLoginError
from alexapy.smart_home_state import feature_states


def endpoint(entity_id, endpoint_id):
    """Build a discovery row with three distinct identifiers."""
    return {
        "id": endpoint_id,
        "legacyAppliance": {"entityId": entity_id, "applianceId": f"app-{entity_id}"},
    }


def reply(*ids, errors=None):
    """Make a GraphQL response containing power state and optional errors."""
    rows = [
        {
            "endpointId": endpoint_id,
            "features": [
                {
                    "properties": [{"__typename": "Power", "powerStateValue": "OFF"}],
                }
            ],
        }
        for endpoint_id in ids
    ]
    return Mock(
        status=200,
        json=AsyncMock(
            return_value={
                "data": {"listEndpoints": {"endpoints": rows}},
                "errors": errors,
            }
        ),
    )


def test_normalizes_supported_properties():
    """Keep timestamps, temperature scale, zero values, and exact instances."""
    sample = "2026-11-27T14:39:58.015Z"
    features = [
        {
            "properties": [
                {
                    "__typename": "TemperatureSensor",
                    "value": {"value": 0, "scale": "CELSIUS"},
                    "timeOfSample": sample,
                    "timeOfLastChange": sample,
                },
                {"__typename": "Brightness", "brightnessStateValue": 0},
                {
                    "__typename": "Color",
                    "colorStateValue": {"hue": 0, "saturation": 0, "brightness": 0},
                },
                {"__typename": "TemperatureSensor", "value": {"value": None}},
                {"__typename": "Unknown", "value": 4},
                None,
            ]
        },
        {
            "instance": "indoorAirQuality",
            "properties": [{"__typename": "RangeValue", "rangeValue": {"value": 0}}],
        },
        {
            "instance": "ledIndicator",
            "properties": [{"__typename": "ToggleState", "toggleStateValue": False}],
        },
        {
            "name": "contactSensor",
            "properties": [
                {"__typename": "DetectionState", "detectionStateValue": "NOT_DETECTED"}
            ],
        },
        {
            "name": "motionSensor",
            "properties": [
                {"__typename": "DetectionState", "detectionStateValue": "DETECTED"}
            ],
        },
        None,
    ]
    assert feature_states(features) == [
        {
            "namespace": "Alexa.TemperatureSensor",
            "name": "temperature",
            "value": {"value": 0, "scale": "CELSIUS"},
            "timeOfSample": sample,
            "timeOfLastChange": sample,
        },
        {"namespace": "Alexa.BrightnessController", "name": "brightness", "value": 0},
        {
            "namespace": "Alexa.ColorController",
            "name": "color",
            "value": {"hue": 0, "saturation": 0, "brightness": 0},
        },
        {
            "namespace": "Alexa.RangeController",
            "name": "rangeValue",
            "value": 0,
            "instance": "indoorAirQuality",
        },
        {
            "namespace": "Alexa.ToggleController",
            "name": "toggleState",
            "value": "OFF",
            "instance": "ledIndicator",
        },
        {
            "namespace": "Alexa.ContactSensor",
            "name": "detectionState",
            "value": "NOT_DETECTED",
        },
        {
            "namespace": "Alexa.MotionSensor",
            "name": "detectionState",
            "value": "DETECTED",
        },
    ]


@pytest.mark.parametrize(
    ("property_type", "value_field", "value", "expected"),
    [
        ("ToggleState", "toggleStateValue", True, "ON"),
        ("ToggleState", "toggleStateValue", False, "OFF"),
        ("ToggleState", "toggleStateValue", "ON", "ON"),
        ("ToggleState", "toggleStateValue", "OFF", "OFF"),
        ("ToggleState", "toggleStateValue", "UNKNOWN", "UNKNOWN"),
        ("Brightness", "brightnessStateValue", False, False),
        ("Power", "powerStateValue", True, True),
    ],
)
def test_only_boolean_toggle_states_are_normalized(
    property_type, value_field, value, expected
):
    """Preserve strings and non-toggle Boolean values."""
    features = [{"properties": [{"__typename": property_type, value_field: value}]}]
    (state,) = feature_states(features)
    assert type(state["value"]) is type(expected)
    assert state["value"] == expected


async def test_batches_and_keeps_partial_results(monkeypatch):
    """Use explicit IDs and retain successful rows despite GraphQL errors."""
    request = AsyncMock(
        side_effect=[
            reply("n0", "n20", errors=[{"path": ["listEndpoints"]}]),
            reply("n20"),
        ]
    )
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    login = Mock()
    entities = [f"e{i}" for i in range(21)]
    snapshots = [endpoint(entity, f"n{i}") for i, entity in enumerate(entities)]
    states = await AlexaAPI.get_entity_state_gql(
        login,
        [*entities, "e0", "app-e0", "missing"],
        endpoints=[*snapshots, snapshots[0]],
    )
    assert states == {
        entity: [
            {"namespace": "Alexa.PowerController", "name": "powerState", "value": "OFF"}
        ]
        for entity in ["e0", "e20"]
    }
    for call, ids in zip(
        request.await_args_list, [[f"n{i}" for i in range(20)], ["n20"]], strict=True
    ):
        assert call.args == ("post", login, "/nexus/v1/graphql")
        assert call.kwargs["data"]["operationName"] == "getEndpointFeatures"
        assert call.kwargs["data"]["variables"] == {"endpointIds": ids}


async def test_discovery_snapshot_is_local_to_each_call(monkeypatch):
    """An identical legacy ID on a second login uses its own endpoint."""
    request = AsyncMock(side_effect=[reply("first"), reply("second")])
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    for endpoint_id in ("first", "second"):
        login = Mock()
        states = await AlexaAPI.get_entity_state_gql(
            login, ["e"], endpoints=[endpoint("e", endpoint_id)]
        )
        assert "e" in states
        assert request.await_args.args[1] is login
        assert request.await_args.kwargs["data"]["variables"] == {
            "endpointIds": [endpoint_id]
        }
    legacy_only = {"legacyAppliance": {"entityId": "e"}}
    assert (
        await AlexaAPI.get_entity_state_gql(Mock(), ["e"], endpoints=[legacy_only])
        == {}
    )
    assert request.await_count == 2


@pytest.mark.parametrize("failure", ["no-response", "timeout", "graphql-throttle"])
async def test_stops_after_batch_failure(monkeypatch, failure):
    """Retain earlier batches and stop scheduling work after a failed batch."""

    async def fetch(*args, **kwargs):
        ids = kwargs["data"]["variables"]["endpointIds"]
        if ids[0] == "n0":
            return reply("n0")
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "no-response":
            return None
        return reply("n20", errors=[{"extensions": {"errorCode": "TOO_MANY_REQUESTS"}}])

    request = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    monkeypatch.setattr("alexapy.alexaapi._ENDPOINT_STATE_TIMEOUT", 0.1)
    entities = [f"e{i}" for i in range(41)]
    states = await AlexaAPI.get_entity_state_gql(
        Mock(),
        entities,
        endpoints=[endpoint(entity, f"n{i}") for i, entity in enumerate(entities)],
    )
    assert set(states) == ({"e0", "e20"} if failure == "graphql-throttle" else {"e0"})
    assert request.await_count == 2


@pytest.mark.parametrize(
    "error", [AlexapyLoginError, AlexapyLoginCloseRequested, asyncio.CancelledError]
)
async def test_auth_and_cancellation_propagate(monkeypatch, error):
    """The existing transport retains control of login and cancellation."""
    monkeypatch.setattr(AlexaAPI, "_static_request", AsyncMock(side_effect=error))
    with pytest.raises(error):
        await AlexaAPI.get_entity_state_gql(
            Mock(), ["e"], endpoints=[endpoint("e", "n")]
        )


async def test_total_graphql_failure(monkeypatch):
    """Distinguish a failed query from a successful empty endpoint list."""
    response = reply()
    response.json.return_value = {
        "errors": [{"message": "Query rejected"}],
        "data": None,
    }
    request = AsyncMock(side_effect=[response, reply()])
    monkeypatch.setattr(AlexaAPI, "_static_request", request)
    snapshots = [endpoint("e", "n")]
    assert (
        await AlexaAPI.get_entity_state_gql(Mock(), ["e"], endpoints=snapshots) is None
    )
    assert await AlexaAPI.get_entity_state_gql(Mock(), ["e"], endpoints=snapshots) == {}


@pytest.mark.asyncio
async def test_errors_do_not_log_the_discovery_snapshot(caplog):
    """A logged failure must not write device names or details to the log."""
    row = endpoint("entity", "endpoint")
    row["friendlyName"] = "Private bedroom"
    row["legacyAppliance"]["additionalApplianceDetails"] = {"ip": "192.0.2.10"}
    login = Mock(
        email="user@example.com",
        close_requested=False,
        status={"login_successful": False},
        url="amazon.com",
    )
    login._refresh_session_if_expired = AsyncMock()

    with pytest.raises(AlexapyLoginError):
        await AlexaAPI.get_entity_state_gql(login, ["entity"], endpoints=[row])

    assert "get_entity_state_gql" in caplog.text
    assert "OBFUSCATED ENDPOINTS" in caplog.text
    assert "Private bedroom" not in caplog.text
    assert "192.0.2.10" not in caplog.text
