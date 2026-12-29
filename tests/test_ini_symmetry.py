"""INI symmetry guard: the shipped config.example.ini must keep the miner
subsections identical across miners (same keys in Old and New), and the
27/12 regression (resume_stability_s = 1800 on bitaxe-New) must never come
back. Fails the build if the two sections diverge."""

import configparser
import os
import unittest


class TestIniSymmetry(unittest.TestCase):
    """9.1: the shipped example INI must keep miner subsections symmetric."""

    def test_example_ini_miner_sections_symmetric(self):
        path = os.path.join(os.path.dirname(__file__), "..", "config.example.ini")
        parser = configparser.ConfigParser(interpolation=None,
                                           inline_comment_prefixes=("#", ";"))
        parser.optionxform = str
        with open(path, encoding="utf-8") as fh:
            parser.read_file(fh)
        miners = sorted({s.split(".")[1] for s in parser.sections()
                         if s.startswith("miner.")})
        self.assertGreaterEqual(len(miners), 2)
        for sub in ("limits", "tuning", "regulation", "thermal",
                    "efficiency", "performance", "autonomy",
                    "watchdog", "corewatch", "safe"):
            keysets = []
            for name in miners:
                sec = f"miner.{name}.{sub}"
                keysets.append(frozenset(parser.options(sec)) if parser.has_section(sec) else frozenset())
            self.assertEqual(len(set(keysets)), 1,
                             f"asymmetric [{sub}] across {miners}: {keysets}")
        # the 27/12 bug must never come back
        for name in miners:
            self.assertEqual(parser.getint(f"miner.{name}.regulation",
                                           "resume_stability_s"), 90)


if __name__ == "__main__":
    unittest.main()
