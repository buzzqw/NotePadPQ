"""BibTeX metadata lookup for hover, cached by .bib mtime."""

import os
import tempfile
import unittest
from pathlib import Path

from core.latex_bib_metadata import bibtex_metadata_for, collect_bib_files


class BibtexMetadataTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.main = self.root / "main.tex"
        self.main.write_text(
            "\\documentclass{article}\n"
            "\\begin{document}\\bibliography{refs}\\end{document}\n",
            encoding="utf-8",
        )
        self.bib = self.root / "refs.bib"
        self.bib.write_text(
            "@article{knuth1984,\n"
            "  author = {Donald E. Knuth},\n"
            "  title  = {Literate Programming},\n"
            "  year   = {1984},\n"
            "}\n"
            "@book{lamport1994,\n"
            "  author = {Leslie Lamport and Someone Else},\n"
            "  title  = {LaTeX: A Document Preparation System},\n"
            "  year   = {1994},\n"
            "}\n",
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_finds_referenced_bib(self):
        self.assertEqual(collect_bib_files(self.main), [self.bib.resolve()])

    def test_metadata_fields(self):
        metadata = bibtex_metadata_for(self.main)
        self.assertEqual(metadata["knuth1984"]["author"], "Knuth")
        self.assertEqual(metadata["knuth1984"]["year"], "1984")
        self.assertEqual(
            metadata["knuth1984"]["title"], "Literate Programming")
        self.assertEqual(metadata["lamport1994"]["author"], "Lamport")

    def test_multifile_reference(self):
        chapters = self.root / "chapters"
        chapters.mkdir()
        shared = self.root / "shared"
        shared.mkdir()
        (shared / "extra.bib").write_text(
            "@misc{extra, author={A. Author}, title={Extra}, year={2020}}\n",
            encoding="utf-8",
        )
        (chapters / "cap.tex").write_text(
            "\\addbibresource{../shared/extra.bib}\n", encoding="utf-8")
        self.main.write_text(
            "\\documentclass{article}\n"
            "\\begin{document}\\input{chapters/cap}\\end{document}\n",
            encoding="utf-8",
        )
        metadata = bibtex_metadata_for(self.main)
        self.assertIn("extra", metadata)
        self.assertEqual(metadata["extra"]["year"], "2020")

    def test_cache_sees_changed_bib(self):
        self.assertEqual(
            bibtex_metadata_for(self.main)["knuth1984"]["title"],
            "Literate Programming",
        )
        self.bib.write_text(
            "@article{knuth1984, author={D. Knuth}, title={New Title}, year={1984}}\n",
            encoding="utf-8",
        )
        stat = self.bib.stat()
        os.utime(self.bib, (stat.st_atime + 10, stat.st_mtime + 10))
        self.assertEqual(
            bibtex_metadata_for(self.main)["knuth1984"]["title"],
            "New Title",
        )

    def test_no_bibliography(self):
        (self.root / "plain.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\\end{document}\n",
            encoding="utf-8",
        )
        self.assertEqual(bibtex_metadata_for(self.root / "plain.tex"), {})


if __name__ == "__main__":
    unittest.main()
