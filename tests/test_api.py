"""Unit tests for Tapo DL110 API and alias matching."""

import os
import sys
import unittest
from unittest.mock import MagicMock

# Stub Home Assistant and third-party dependencies so tests can run in pure Python CI
for mod in [
    "voluptuous",
    "homeassistant",
    "homeassistant.config_entries",
    "homeassistant.const",
    "homeassistant.core",
    "homeassistant.exceptions",
    "homeassistant.helpers",
    "homeassistant.helpers.aiohttp_client",
    "homeassistant.helpers.service",
    "homeassistant.helpers.update_coordinator",
    "homeassistant.util",
    "Crypto",
    "Crypto.Cipher",
    "aiohttp",
]:
    sys.modules.setdefault(mod, MagicMock())

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from custom_components.tapo_dl100.api import _decode_alias, match_lock


class TestTapoDl100Api(unittest.TestCase):
    """Test suite for alias decoding and device matching."""

    def test_decode_alias_valid_base64(self):
        """Test decoding valid base64 aliases."""
        self.assertEqual(_decode_alias("RnJvbnQgRG9vciBEZWFkYm9sdA=="), "Front Door Deadbolt")
        self.assertEqual(_decode_alias("QmFjayBEb29yIERlYWRib2x0"), "Back Door Deadbolt")
        self.assertEqual(_decode_alias("R2FyYWdlIERlYWRib2x0"), "Garage Deadbolt")
        self.assertEqual(_decode_alias("RnJvbnQgRG9vciBMb2Nr"), "Front Door Lock")

    def test_decode_alias_plain_string(self):
        """Test fallback on plain string (not valid base64)."""
        self.assertEqual(_decode_alias("Front Door Lock"), "Front Door Lock")
        self.assertEqual(_decode_alias("Back Door"), "Back Door")

    def test_decode_alias_empty_or_none(self):
        """Test handling of None, empty strings, and whitespace."""
        self.assertEqual(_decode_alias(""), "")
        self.assertEqual(_decode_alias(None), "")
        self.assertEqual(_decode_alias("   "), "")

    def test_multi_lock_matching_logic(self):
        """The real match_lock() picks the right lock from several."""
        dl_locks = [
            {
                "deviceId": "dev_front_123",
                "deviceModel": "DL110",
                "alias": "RnJvbnQgRG9vciBMb2Nr",  # "Front Door Lock" in base64
            },
            {
                "deviceId": "dev_back_456",
                "deviceModel": "DL110",
                "alias": "QmFjayBEb29yIExvY2s=",   # "Back Door Lock" in base64
            },
        ]

        def ids(name, devices=dl_locks):
            match = match_lock(devices, name)
            return match["deviceId"] if match else None

        self.assertEqual(ids("Front Door Lock"), "dev_front_123")          # decoded alias
        self.assertEqual(ids("front door lock"), "dev_front_123")          # case-insensitive
        self.assertEqual(ids("  Back Door Lock  "), "dev_back_456")        # whitespace trimmed
        self.assertEqual(ids("dev_front_123"), "dev_front_123")            # by deviceId
        self.assertEqual(ids("RnJvbnQgRG9vciBMb2Nr"), "dev_front_123")     # raw base64
        self.assertIsNone(ids("Garage Lock"))                              # no match, several locks

    def test_single_lock_matches_whatever_the_name(self):
        only = [{"deviceId": "dev_only", "deviceModel": "DL110", "alias": "RnJvbnQgRG9vciBMb2Nr"}]
        self.assertEqual(match_lock(only, "Anything")["deviceId"], "dev_only")

    def test_no_locks_matches_nothing(self):
        self.assertIsNone(match_lock([], "Front Door Lock"))

    def test_a_named_match_beats_the_single_lock_fallback_only_when_it_exists(self):
        one = [{"deviceId": "d1", "alias": "Front"}]
        self.assertEqual(match_lock(one, "Front")["deviceId"], "d1")
        two = one + [{"deviceId": "d2", "alias": "Back"}]
        self.assertEqual(match_lock(two, "Back")["deviceId"], "d2")
        self.assertIsNone(match_lock(two, "Nope"))


if __name__ == "__main__":
    unittest.main()
