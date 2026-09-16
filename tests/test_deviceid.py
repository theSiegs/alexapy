"""Tests for AlexaLogin.deviceid derivation."""

import pytest

from alexapy.alexalogin import AlexaLogin


@pytest.mark.asyncio
async def test_deviceid_derived_from_uuid(tmp_path) -> None:
    """deviceid hex-encodes only the uuid; the literal suffix is appended as-is.

    Regression guard: appending the suffix as raw bytes before hex-encoding
    the whole thing would double-encode it, producing a device id Amazon
    doesn't recognize (see alexapy/secureauth.py's EnrollmentFlow.device_id
    on the fix-secureauth branch for the analogous, already-fixed derivation).
    """
    login = AlexaLogin(
        "amazon.com",
        "user@example.com",
        "password",
        lambda filename: str(tmp_path / filename),
        uuid="ABCDEF1234567890ABCDEF1234567890",
    )
    try:
        suffix = "23413249564c5635564d32573831"
        assert login.deviceid == login.uuid.encode().hex() + suffix
        assert len(login.deviceid) == 92
        assert bytes.fromhex(suffix) == b"#A2IVLV5VM2W81"
    finally:
        await login.close()
