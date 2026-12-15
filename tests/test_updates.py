import unittest

from nflbet import updates

REL = {"tag_name": "v2.4.0", "html_url": "https://example/releases/v2.4.0", "draft": False, "prerelease": False,
       "assets": [{"name": "NFLLinesLab-Windows.zip", "browser_download_url": "https://example/win.zip"},
                  {"name": "NFLLinesLab-macOS-Intel.zip", "browser_download_url": "https://example/intel.zip"}]}


class UpdateTests(unittest.TestCase):
    def test_newer_release_with_a_download_here(self):
        u = updates.evaluate(REL, "v2.3.0", ["NFLLinesLab-Windows.zip"])
        self.assertEqual((u["latest"], u["download"]), ("v2.4.0", "https://example/win.zip"))

    def test_apple_silicon_falls_back_to_the_intel_build(self):
        names = ["NFLLinesLab-macOS-AppleSilicon.zip", "NFLLinesLab-macOS-Intel.zip"]
        self.assertEqual(updates.evaluate(REL, "v2.3.0", names)["download"], "https://example/intel.zip")

    def test_no_banner_when_current_missing_download_or_dev(self):
        self.assertIsNone(updates.evaluate(REL, "v2.4.0", ["NFLLinesLab-Windows.zip"]))
        self.assertIsNone(updates.evaluate(REL, "v2.10.0", ["NFLLinesLab-Windows.zip"]))
        self.assertIsNone(updates.evaluate(REL, "v2.3.0", ["NFLLinesLab-macOS-AppleSilicon.zip"]))
        self.assertIsNone(updates.evaluate(REL, "dev", ["NFLLinesLab-Windows.zip"]))


if __name__ == "__main__":
    unittest.main()
