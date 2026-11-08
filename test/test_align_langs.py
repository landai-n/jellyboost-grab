"""Every language grab can ask align for is one align knows (the Carrie case: align had no Indonesian, so every
Indonesian subtitle donor failed with "no text subtitle in indonesian" after its download)."""
import ast
import os
import sys
import unittest

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, "..", "service"))

from jellyboost_grab import dubbing, tiers  # noqa: E402


def align_aliases() -> dict[str, set[str]]:
    """align's media._ALIASES, read from its source (align's image has numpy; grab's tests don't need it)."""
    with open(os.path.join(HERE, "..", "align", "arr_align", "media.py")) as f:
        src = f.read()
    for node in ast.parse(src).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_ALIASES" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("no _ALIASES in align's media.py")


def lang3(aliases, code):
    c = code.strip().lower()
    return next((k for k, v in aliases.items() if c in v), c)


class AlignLanguages(unittest.TestCase):
    def test_every_ladder_language_reaches_the_codes_files_carry(self):
        aliases = align_aliases()
        for name, codes in tiers.LANG_CODES.items():
            with self.subTest(name):
                asked = lang3(aliases, dubbing.lang3(name))
                self.assertIn(asked, aliases, f"align does not know {dubbing.lang3(name)!r}")
                for code in codes:
                    self.assertEqual(lang3(aliases, code), asked, f"{code} in a file is not {name} for align")

    def test_indonesian(self):
        aliases = align_aliases()
        self.assertEqual(lang3(aliases, "indonesian"), "ind")
        for code in ("ind", "id", "in"):
            self.assertEqual(lang3(aliases, code), "ind")


if __name__ == "__main__":
    unittest.main()
