"""Tests for the prove-harness credential store."""

import stat

from prove import CredentialStore

from alexapy.secureauth import DeviceCredentials


def test_store_roundtrip_with_private_permissions(tmp_path):
    path = tmp_path / "creds.json"
    creds = DeviceCredentials(
        refresh_token="r", mac_dms={"adp_token": "t"}, serial="S", domain="amazon.com"
    )
    store = CredentialStore(path)
    store.save(creds)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.load() == creds


def test_store_load_missing_returns_none(tmp_path):
    assert CredentialStore(tmp_path / "absent.json").load() is None


def test_store_save_tightens_permissions_on_existing_file(tmp_path):
    """os.open's mode only applies on creation; save() must still land at 0600."""
    path = tmp_path / "creds.json"
    path.touch()
    path.chmod(0o644)
    creds = DeviceCredentials(refresh_token="r", serial="S", domain="amazon.com")
    CredentialStore(path).save(creds)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
