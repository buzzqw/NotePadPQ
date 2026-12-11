"""Completezza i18n: chiavi usate nel codice presenti in en, niente vuoti.

Perché: 190 chiavi usate via tr() mancavano da en.json — in inglese si
vedeva la chiave grezza (db.*, json_xml.*) o il default italiano hardcoded.
Questo test impedisce la regressione. Le altre lingue possono restare
indietro (fallback en), ma nessun valore deve essere vuoto: una stringa
vuota bloccava il fallback e lasciava tooltip vuoti.
"""

import ast
import json
import string
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LANGS = ("en", "it", "de", "es", "fr", "pl")


def _load(lang):
    return json.loads((ROOT / "i18n" / f"{lang}.json").read_text(encoding="utf-8"))


def _flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            out.update(_flatten(v, key))
        else:
            out[key] = v
    return out


def _placeholders(text):
    if not isinstance(text, str):
        return set()
    try:
        return {f for _, f, _, _ in string.Formatter().parse(text) if f}
    except ValueError:
        return {"__BADFORMAT__"}


def _used_keys():
    keys = set()
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith((".venv/", "tests/", ".opencode/")):
            continue
        if "__pycache__" in rel:
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name not in ("tr", "translate"):
                continue
            if node.args and isinstance(node.args[0], ast.Constant) \
                    and isinstance(node.args[0].value, str):
                keys.add(node.args[0].value)
    return keys


class I18nCompletenessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = {lang: _flatten(_load(lang)) for lang in LANGS}

    def test_no_empty_values_anywhere(self):
        for lang, flat in self.data.items():
            empties = [k for k, v in flat.items()
                       if isinstance(v, str) and not v.strip() and k != "meta.version"]
            self.assertEqual(empties, [], f"{lang}: valori vuoti: {empties}")

    def test_all_code_keys_exist_in_english(self):
        missing = sorted(k for k in _used_keys() if k not in self.data["en"])
        self.assertEqual(missing, [], f"chiavi usate ma assenti da en.json: {missing}")

    def test_italian_covers_english(self):
        missing = sorted(set(self.data["en"]) - set(self.data["it"]))
        self.assertEqual(missing, [], f"chiavi en assenti in it: {missing}")

    def test_all_languages_cover_english(self):
        for lang in LANGS:
            if lang == "en":
                continue
            missing = sorted(set(self.data["en"]) - set(self.data[lang]))
            self.assertEqual(
                missing, [], f"chiavi en assenti in {lang}: {missing[:10]}...")

    def test_translation_placeholders_are_valid(self):
        # Una traduzione può omettere placeholder (testo già singolare),
        # ma non può inventarne di nuovi: format_map lascerebbe {x} a schermo.
        en = self.data["en"]
        for lang in LANGS:
            if lang == "en":
                continue
            bad = []
            for key, text in self.data[lang].items():
                if key in en and not _placeholders(text) <= _placeholders(en[key]):
                    bad.append(key)
            self.assertEqual(bad, [], f"{lang}: placeholder extra in {bad}")


if __name__ == "__main__":
    unittest.main()
