"""Verify endpoint metadata survives the public API return paths."""

from copy import deepcopy
from unittest.mock import AsyncMock, Mock, patch

import pytest

from alexapy import AlexaAPI


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    [
        {
            "type": "PLAIN",
            "value": {"text": "Echo Studio (2025 release)", "locale": None},
        },
        {"type": "SEALED", "value": {"text": "opaque-value", "locale": None}},
        None,
    ],
)
async def test_endpoint_metadata_and_legacy_compatibility(model):
    """Return full metadata while keeping the legacy projection unchanged."""
    legacy = {
        "applianceId": "test-appliance",
        "modelName": "",
        "additionalApplianceDetails": {"additionalApplianceDetails": {}},
    }
    endpoints = [
        {
            "model": model,
            "dmsIdentifier": {"deviceType": "A2O2CEO9STBQID", "dsn": "test-serial"},
            "legacyAppliance": legacy,
        },
        {"model": None, "dmsIdentifier": None, "legacyAppliance": None},
    ]
    original = deepcopy(endpoints)
    response = Mock()
    response.status = 200
    response.json = AsyncMock(
        return_value={"data": {"endpoints": {"items": endpoints}}}
    )
    login = Mock()
    login.email = "test@example.com"

    with patch.object(
        AlexaAPI, "_static_request", new=AsyncMock(return_value=response)
    ) as request:
        assert await AlexaAPI.get_devices_gql(login) == endpoints
        query = " ".join(request.await_args.kwargs["data"]["query"].split())
        assert "model { type value { text locale } }" in query
        assert "dmsIdentifier { deviceType dsn }" in query
        assert "additionalApplianceDetails" in query
        assert await AlexaAPI.get_network_details(login) == [legacy]

    assert endpoints == original


@pytest.mark.asyncio
async def test_endpoint_friendly_name():
    """Return the name the Alexa app shows next to the legacy name."""
    endpoints = [
        {
            "id": "amzn1.alexa.endpoint.test-lock",
            "friendlyName": "Front door",
            "legacyAppliance": {
                "applianceId": "test-lock",
                "friendlyName": "Door lock",
            },
        }
    ]
    response = Mock()
    response.status = 200
    response.json = AsyncMock(
        return_value={"data": {"endpoints": {"items": endpoints}}}
    )
    login = Mock()
    login.email = "test@example.com"

    with patch.object(
        AlexaAPI, "_static_request", new=AsyncMock(return_value=response)
    ) as request:
        result = await AlexaAPI.get_devices_gql(login)
        query = " ".join(request.await_args.kwargs["data"]["query"].split())

    assert "items { id friendlyName model {" in query
    assert result[0]["friendlyName"] == "Front door"
    assert result[0]["legacyAppliance"]["friendlyName"] == "Door lock"


@pytest.mark.asyncio
async def test_populated_additional_details():
    """Preserve device-specific additional JSON without assuming its structure."""
    legacy = {
        "applianceId": "test-aqm",
        "additionalApplianceDetails": {
            "additionalApplianceDetails": {
                "deviceType": "AEZME1X38KDRA",
                "deviceSerialNumber": "test-aqm-serial",
                "swVersion": "200000026",
            }
        },
    }
    login = Mock()
    login.email = "test@example.com"
    with patch.object(
        AlexaAPI,
        "get_devices_gql",
        new=AsyncMock(return_value=[{"legacyAppliance": legacy}]),
    ):
        assert await AlexaAPI.get_network_details(login) == [legacy]


def _gql_response(body, status=200):
    response = Mock()
    response.status = status
    response.json = AsyncMock(return_value=body)
    return response


@pytest.fixture
def reset_legacy_accounts():
    """Keep the per-account legacy-query memo from leaking between tests."""
    AlexaAPI._gql_legacy_accounts.clear()
    yield
    AlexaAPI._gql_legacy_accounts.clear()


@pytest.mark.asyncio
async def test_falls_back_to_legacy_query_and_remembers(reset_legacy_accounts):
    """A rejected expanded query retries once with the legacy query, then sticks."""
    rejected = _gql_response({"errors": [{"message": "ValidationError"}]})
    items = [{"legacyAppliance": {"applianceId": "a"}}]
    ok = _gql_response({"data": {"endpoints": {"items": items}}})
    login = Mock()
    login.email = "fallback@example.com"
    request = AsyncMock(side_effect=[rejected, ok, ok])
    with patch.object(AlexaAPI, "_static_request", new=request):
        assert await AlexaAPI.get_devices_gql(login) == items
        assert await AlexaAPI.get_devices_gql(login) == items
    queries = [c.kwargs["data"]["query"] for c in request.await_args_list]
    assert "dmsIdentifier" in queries[0]
    assert "dmsIdentifier" not in queries[1]
    assert "additionalApplianceDetails" not in queries[1]
    assert "dmsIdentifier" not in queries[2]
    assert request.await_count == 3


@pytest.mark.asyncio
async def test_no_fallback_when_throttled(reset_legacy_accounts):
    """A throttled response is not retried with the legacy query."""
    throttled = _gql_response(
        {
            "errors": [{"extensions": {"errorCode": "TOO_MANY_REQUESTS"}}],
            "data": {"endpoints": None},
        }
    )
    login = Mock()
    login.email = "throttled@example.com"
    request = AsyncMock(return_value=throttled)
    with patch.object(AlexaAPI, "_static_request", new=request):
        assert await AlexaAPI.get_devices_gql(login) is None
    request.assert_awaited_once()
    assert login.email not in AlexaAPI._gql_legacy_accounts


@pytest.mark.asyncio
async def test_legacy_failure_returns_none_without_memo(reset_legacy_accounts):
    """If the legacy query also fails, return None and keep trying expanded."""
    login = Mock()
    login.email = "down@example.com"
    request = AsyncMock(return_value=None)
    with patch.object(AlexaAPI, "_static_request", new=request):
        assert await AlexaAPI.get_devices_gql(login) is None
    assert request.await_count == 2
    assert login.email not in AlexaAPI._gql_legacy_accounts
