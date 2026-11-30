"""Normalize Alexa endpoint features for Phoenix capability-state consumers."""

from typing import Any

# Property fragments shared with aioamazondevices' QUERY_DEVICE_FEATURES.
ENDPOINT_FEATURES_QUERY = """
query getEndpointFeatures($endpointIds: [String]!) {
  listEndpoints(listEndpointsInput: {
    latencyTolerance: LOW, endpointIds: $endpointIds, includeHouseholdDevices: true
  }) {
    endpoints {
      endpointId: id
      features {
        name
        instance
        properties {
          __typename
          ... on TemperatureSensor {
            value { value scale }
            timeOfSample
            timeOfLastChange
          }
          ... on RangeValue { rangeValue { value } timeOfSample timeOfLastChange }
          ... on DetectionState { detectionStateValue timeOfSample timeOfLastChange }
          ... on Power { powerStateValue timeOfSample timeOfLastChange }
          ... on Brightness { brightnessStateValue timeOfSample timeOfLastChange }
          ... on ToggleState { toggleStateValue timeOfSample timeOfLastChange }
          ... on ColorTemperature {
            colorTemperatureInKelvinStateValue
            timeOfSample
            timeOfLastChange
          }
          ... on Color {
            colorStateValue { hue saturation brightness }
            timeOfSample
            timeOfLastChange
          }
        }
      }
    }
  }
}
"""

SET_ENDPOINT_FEATURES_MUTATION = """
mutation setEndpointFeatures($setEndpointFeaturesInput: SetEndpointFeaturesInput!) {
  setEndpointFeatures(setEndpointFeaturesInput: $setEndpointFeaturesInput) {
    featureControlResponses {
      endpointId featureName instance featureOperationName code
    }
    errors { code message }
  }
}
"""

# GraphQL property type -> (Alexa interface, property name, GraphQL value field).
_PROPERTIES = {
    "TemperatureSensor": ("TemperatureSensor", "temperature", "value"),
    "RangeValue": ("RangeController", "rangeValue", "rangeValue"),
    "Power": ("PowerController", "powerState", "powerStateValue"),
    "Brightness": ("BrightnessController", "brightness", "brightnessStateValue"),
    "ToggleState": ("ToggleController", "toggleState", "toggleStateValue"),
    "Color": ("ColorController", "color", "colorStateValue"),
    "ColorTemperature": (
        "ColorTemperatureController",
        "colorTemperatureInKelvin",
        "colorTemperatureInKelvinStateValue",
    ),
}
_DETECTION_INTERFACES = {
    "contactSensor": "ContactSensor",
    "motionSensor": "MotionSensor",
}


def endpoint_entity_ids(
    endpoints: list[dict[str, Any]], requested: set[str]
) -> dict[str, set[str]]:
    """Index only requested legacy entity IDs through explicit discovery pairs."""
    by_endpoint: dict[str, set[str]] = {}
    for row in endpoints:
        if not isinstance(row, dict):
            continue
        endpoint_id = row.get("id")
        legacy = row.get("legacyAppliance")
        if (
            not isinstance(endpoint_id, str)
            or not endpoint_id
            or not isinstance(legacy, dict)
        ):
            continue
        entity_id = legacy.get("entityId")
        if isinstance(entity_id, str) and entity_id in requested:
            by_endpoint.setdefault(endpoint_id, set()).add(entity_id)
    return by_endpoint


def feature_states(features: Any) -> list[dict[str, Any]]:
    """Translate recognized properties with values and their original metadata."""
    states: list[dict[str, Any]] = []
    if not isinstance(features, list):
        return states
    for feature in features:
        if not isinstance(feature, dict):
            continue
        properties = feature.get("properties")
        if not isinstance(properties, list):
            continue
        for prop in properties:
            if isinstance(prop, dict) and (state := _property_state(feature, prop)):
                states.append(state)
    return states


def _property_state(
    feature: dict[str, Any], prop: dict[str, Any]
) -> dict[str, Any] | None:
    kind = prop.get("__typename")
    if not isinstance(kind, str):
        return None
    if kind == "DetectionState":
        feature_name = feature.get("name")
        if (
            not isinstance(feature_name, str)
            or feature_name not in _DETECTION_INTERFACES
        ):
            return None
        interface = _DETECTION_INTERFACES[feature_name]
        name, value_key = "detectionState", "detectionStateValue"
    elif kind in _PROPERTIES:
        interface, name, value_key = _PROPERTIES[kind]
    else:
        return None

    value = prop.get(value_key)
    if kind in {"TemperatureSensor", "RangeValue"}:
        if not isinstance(value, dict) or value.get("value") is None:
            return None
        if kind == "RangeValue":
            value = value["value"]
    if kind == "ToggleState" and isinstance(value, bool):
        value = "ON" if value else "OFF"
    if value is None:
        return None

    state = {"namespace": f"Alexa.{interface}", "name": name, "value": value}
    if feature.get("instance") is not None:
        state["instance"] = feature["instance"]
    for key in ("timeOfSample", "timeOfLastChange"):
        if prop.get(key) is not None:
            state[key] = prop[key]
    return state


def mutation_acknowledged(
    body: dict[str, Any], requests: list[dict[str, Any]]
) -> bool:
    """Require exactly one matching success for each singleton operation."""
    if body.get("errors") not in (None, []):
        return False
    data = body.get("data")
    result = data.get("setEndpointFeatures") if isinstance(data, dict) else None
    if not isinstance(result, dict) or result.get("errors") not in (None, []):
        return False
    responses = result.get("featureControlResponses")
    if not isinstance(responses, list) or len(responses) != len(requests):
        return False
    keys = ("endpointId", "featureName", "featureOperationName")
    return all(
        sum(
            isinstance(reply, dict)
            and reply.get("code") == "SUCCESS"
            and reply.get("instance") in (None, "")
            and all(reply.get(key) == request[key] for key in keys)
            for reply in responses
        ) == 1
        for request in requests
    )
