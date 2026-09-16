"""Test collection config.

Puts the repo-root ``scripts/`` directory (dev-only tooling, not part of the
installable ``alexapy`` package) on ``sys.path`` so tests can import it
directly, e.g. ``from prove import CredentialStore``.
"""

import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
