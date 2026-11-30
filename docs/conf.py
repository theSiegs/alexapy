"""Sphinx configuration for AlexaPy."""

import sys
import tomllib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from api_generator import generate_api

root = Path(__file__).resolve().parents[1]
metadata = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["poetry"]
generate_api(root / "alexapy", Path(__file__).resolve().parent)
project = metadata["name"]
release = metadata["version"]
extensions = ["sphinx.ext.autodoc", "sphinx.ext.napoleon"]
autodoc_member_order = "bysource"
exclude_patterns = ["_build", "_templates"]
html_theme = "sphinx_rtd_theme"
html_theme_options = {
    "collapse_navigation": False,
    "navigation_depth": 4,
    "titles_only": True,
}
