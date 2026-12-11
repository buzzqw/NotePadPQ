"""Test del plugin SVN: parsing XML puro e rilevamento working copy."""

import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from plugins.svn_plugin import (
    SvnPlugin,
    detect_wc_root,
    parse_info_xml,
    parse_log_xml,
    parse_status_xml,
)

STATUS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<status>
  <target path=".">
    <entry path="main.tex"><wc-status item="modified" props="none"/></entry>
    <entry path="new.tex"><wc-status item="unversioned" props="none"/></entry>
    <entry path="added.tex"><wc-status item="added" props="none"/></entry>
    <entry path="gone.tex"><wc-status item="missing" props="none"/></entry>
  </target>
</status>
"""

LOG_XML = """<?xml version="1.0"?>
<log>
  <logentry revision="42"><author>anna</author><date>2026-01-02T10:00:00</date><msg>fix refs</msg></logentry>
  <logentry revision="41"><author>bob</author><date>2026-01-01T09:00:00</date><msg/></logentry>
</log>
"""

INFO_XML = """<?xml version="1.0"?>
<info>
  <entry revision="42" path="trunk">
    <url>https://svn.example.com/proj/trunk</url>
    <repository><root>https://svn.example.com/proj</root><uuid>abc</uuid></repository>
  </entry>
</info>
"""


class SvnParsingTest(unittest.TestCase):
    def test_status_maps_items_to_short_codes(self):
        self.assertEqual(parse_status_xml(STATUS_XML), [
            ("M", "main.tex"), ("?", "new.tex"),
            ("A", "added.tex"), ("!", "gone.tex"),
        ])

    def test_status_garbage_returns_empty(self):
        self.assertEqual(parse_status_xml("not xml"), [])
        self.assertEqual(parse_status_xml(""), [])

    def test_log_parsing(self):
        entries = parse_log_xml(LOG_XML)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["revision"], "42")
        self.assertEqual(entries[0]["author"], "anna")
        self.assertEqual(entries[0]["date"], "2026-01-02")
        self.assertEqual(entries[0]["msg"], "fix refs")
        self.assertEqual(entries[1]["msg"], "")

    def test_log_limit(self):
        self.assertEqual(len(parse_log_xml(LOG_XML, limit=1)), 1)

    def test_info_parsing(self):
        info = parse_info_xml(INFO_XML)
        self.assertEqual(info["revision"], "42")
        self.assertEqual(info["repository/root"],
                         "https://svn.example.com/proj")


class SvnDetectTest(unittest.TestCase):
    def test_detect_walks_up_to_dot_svn(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".svn").mkdir()
            deep = root / "a" / "b"
            deep.mkdir(parents=True)
            self.assertEqual(detect_wc_root(deep / "main.tex"), root)
            self.assertEqual(detect_wc_root(deep), root)

    def test_detect_none_outside_wc(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(detect_wc_root(Path(tmp) / "x.tex"))
            self.assertIsNone(detect_wc_root(None))


class SvnPluginClassTest(unittest.TestCase):
    def test_plugin_metadata(self):
        self.assertTrue(SvnPlugin.NAME)
        self.assertTrue(SvnPlugin.DESCRIPTION)


if __name__ == "__main__":
    unittest.main()
