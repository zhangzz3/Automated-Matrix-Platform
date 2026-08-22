import unittest

from fastapi_app.api.v1.account_warmup.router import _warmup_layout_profile


class AccountWarmupLayoutProfileTests(unittest.TestCase):
    def test_selects_the_four_supported_viewport_profiles(self):
        expected = {
            1366: ("compact", 0.82, 0.50),
            1536: ("standard", 0.86, 0.54),
            1920: ("large", 0.89, 0.57),
            2560: ("wide", 0.91, 0.59),
        }
        for width, (name, action_min, comment_min) in expected.items():
            with self.subTest(width=width):
                profile = _warmup_layout_profile(width, 768)
                self.assertEqual(profile["name"], name)
                self.assertEqual(profile["action_rail_min_ratio"], action_min)
                self.assertEqual(profile["comment_region_min_ratio"], comment_min)

    def test_boundaries_do_not_overlap(self):
        self.assertEqual(_warmup_layout_profile(1400)["name"], "compact")
        self.assertEqual(_warmup_layout_profile(1401)["name"], "standard")
        self.assertEqual(_warmup_layout_profile(1800)["name"], "standard")
        self.assertEqual(_warmup_layout_profile(1801)["name"], "large")
        self.assertEqual(_warmup_layout_profile(2300)["name"], "large")
        self.assertEqual(_warmup_layout_profile(2301)["name"], "wide")

    def test_invalid_dimensions_use_a_safe_desktop_fallback(self):
        profile = _warmup_layout_profile("invalid", None)
        self.assertEqual(profile["name"], "compact")
        self.assertEqual(profile["width"], 1280.0)
        self.assertEqual(profile["height"], 720.0)


if __name__ == "__main__":
    unittest.main()
