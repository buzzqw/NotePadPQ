"""Extra LaTeX build profiles (tectonic, arara) and toolchain detection."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from core.build_manager import BuildManager
from core.latex_toolchain import TOOL_NAMES


class ExtraLatexProfilesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.manager = BuildManager()

    def test_profiles_are_available(self):
        profiles = self.manager.get_profiles()
        self.assertIn("LaTeX (tectonic)", profiles)
        self.assertIn("LaTeX (arara)", profiles)

    def test_magic_program_maps_to_canonical_profile(self):
        self.assertEqual(
            self.manager.profile_for_program("tectonic"),
            "LaTeX (tectonic)",
        )
        self.assertEqual(
            self.manager.profile_for_program("arara"),
            "LaTeX (arara)",
        )

    def test_profile_commands(self):
        profiles = self.manager.get_profiles()
        tectonic = profiles["LaTeX (tectonic)"]
        self.assertIn("tectonic", tectonic["build"])
        self.assertIn("--synctex", tectonic["build"])
        arara = profiles["LaTeX (arara)"]
        self.assertIn("arara", arara["build"])

    def test_default_profile_is_still_pdflatex(self):
        # I nuovi profili non devono cambiare la scelta automatica per .tex.
        from pathlib import Path
        self.assertEqual(
            self.manager.get_profile_for_file(Path("main.tex")),
            "LaTeX (pdflatex)",
        )

    def test_toolchain_includes_new_tools(self):
        for name in ("tectonic", "arara", "tex-fmt"):
            self.assertIn(name, TOOL_NAMES)


if __name__ == "__main__":
    unittest.main()
