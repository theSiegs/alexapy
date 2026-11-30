"""Tests for API documentation generation (no Alexa credentials required)."""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs"))
from api_generator import (
    METHOD_GROUPS,
    classify_methods,
    exported_names,
    generate_api,
    public_methods,
)


class TestDocGeneration(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.package = self.directory / "alexapy"
        self.docs = self.directory / "docs"
        shutil.copytree(
            Path(__file__).resolve().parents[1] / "alexapy",
            self.package,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.docs.mkdir()

    def test_every_current_method_is_documented_once(self):
        methods = public_methods((self.package / "alexaapi.py").read_text())
        classified = classify_methods(methods, METHOD_GROUPS)
        grouped = [name for _, names in classified.values() for name in names]
        self.assertCountEqual(methods, grouped)
        self.assertEqual(len(grouped), len(set(grouped)))
        generate_api(self.package, self.docs)
        self.assertIn(
            ".. automethod:: alexapy.AlexaAPI.set_notification_volume",
            (self.docs / "api/alexaapi/notifications.rst").read_text(),
        )
        self.assertIn(
            ".. automethod:: alexapy.AlexaAPI.set_equalizer",
            (self.docs / "api/alexaapi/device-settings.rst").read_text(),
        )
        self.assertFalse((self.docs / "api/alexaapi/other-methods.rst").exists())

    def test_new_public_method_is_automatically_in_other_methods(self):
        path = self.package / "alexaapi.py"
        source = path.read_text()
        anchor = "class AlexaAPI"
        self.assertIn(anchor, source)
        start = source.index("\n", source.index(anchor)) + 1
        source = (
            source[:start]
            + "    async def sample_future_method(self):\n        pass\n\n"
            + source[start:]
        )
        path.write_text(source)
        generate_api(self.package, self.docs)
        generated = (self.docs / "api/alexaapi/other-methods.rst").read_text()
        self.assertIn(
            ".. automethod:: alexapy.AlexaAPI.sample_future_method", generated
        )
        self.assertIn(
            "   other-methods\n", (self.docs / "api/alexaapi/index.rst").read_text()
        )
        generate_api(self.package, self.docs)
        self.assertEqual(
            generated, (self.docs / "api/alexaapi/other-methods.rst").read_text()
        )
        # Removing the new method also removes the obsolete generated page.
        path.write_text(
            (Path(__file__).resolve().parents[1] / "alexapy/alexaapi.py").read_text()
        )
        generate_api(self.package, self.docs)
        self.assertFalse((self.docs / "api/alexaapi/other-methods.rst").exists())

    def test_new_public_export_is_documented(self):
        (self.package / "new_feature.py").write_text(
            "class NewlyExportedFeature:\n    pass\n"
        )
        initializer = self.package / "__init__.py"
        initializer.write_text(
            initializer.read_text().replace(
                "__all__ = [",
                "from .new_feature import NewlyExportedFeature\n\n"
                "__all__ = [\n    'NewlyExportedFeature',",
            )
        )
        self.assertIn("NewlyExportedFeature", exported_names(initializer.read_text()))
        generate_api(self.package, self.docs)
        self.assertIn(
            ".. autoclass:: alexapy.NewlyExportedFeature",
            (self.docs / "api/other-interfaces.rst").read_text(),
        )
        self.assertIn(
            "   other-interfaces\n", (self.docs / "api/index.rst").read_text()
        )

    def test_handwritten_pages_are_not_deleted_or_overwritten(self):
        generate_api(self.package, self.docs)
        manual = self.docs / "api/custom.rst"
        manual.write_text("A handwritten page\n==================\n")
        generate_api(self.package, self.docs)
        self.assertEqual(manual.read_text(), "A handwritten page\n==================\n")

        generated = self.docs / "api/alexaapi/devices.rst"
        generated.write_text("Handwritten replacement\n=======================\n")
        with self.assertRaisesRegex(ValueError, "Refusing to overwrite manual"):
            generate_api(self.package, self.docs)

    def test_duplicate_and_stale_category_assignments_fail(self):
        with self.assertRaisesRegex(ValueError, "multiple categories"):
            classify_methods(["foo"], {"a": ("A", ("foo",)), "b": ("B", ("foo",))})
        with self.assertRaisesRegex(ValueError, "removed/renamed"):
            classify_methods(["foo"], {"a": ("A", ("bar",))})


if __name__ == "__main__":
    unittest.main()
