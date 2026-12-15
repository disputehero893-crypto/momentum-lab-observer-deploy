"""Strategy preset lookup edge cases. PAPER ONLY, pure functions, no I/O."""
import unittest

from momentum import presets


class PresetLookupTests(unittest.TestCase):
    def test_unknown_preset_is_refused(self):
        for value in ("not_a_preset", "LIQUID_LARGE_CAP_IEX_V2", "live"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^Unknown strategy preset: "):
                presets.get_preset(value)
        with self.assertRaisesRegex(ValueError, "Unknown strategy preset"):
            presets.default_watchlist_for_preset("not_a_preset")

    def test_default_watchlists(self):
        self.assertEqual(presets.default_watchlist_for_preset(), presets.LIQUID_IEX_UNIVERSE)
        self.assertEqual(presets.default_watchlist_for_preset(None), presets.LIQUID_IEX_UNIVERSE)
        self.assertEqual(presets.default_watchlist_for_preset(""), presets.LIQUID_IEX_UNIVERSE)
        self.assertEqual(presets.default_watchlist_for_preset(presets.PRESET_LIQUID_IEX_V1),
                         presets.LIQUID_IEX_UNIVERSE)
        self.assertEqual(presets.default_watchlist_for_preset(presets.PRESET_SMALL_CAP_CATALYST), ())
        for preset_id, spec in presets.PRESETS.items():
            with self.subTest(preset=preset_id):
                self.assertEqual(presets.default_watchlist_for_preset(preset_id), spec.default_watchlist)
                self.assertIsInstance(spec.default_watchlist, tuple)


if __name__ == "__main__":
    unittest.main()
