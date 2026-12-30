#!/usr/bin/env python3
"""Unit tests that do not open the TOOLbox dongle."""
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import eldotool2 as et


# Register image of the Sunco 4in reference driver (UID 646f:001336bc, start 33).
REF_PARAMS = {
    "dmx_start_address": (0x21, 0x30),
    "fail_mode": (0x60, 0x21),
    "interpolation": (0x0C, 0xFF),
    "dimming_curve": (0x00, 0x37),
    "ntc_throttling_temp": (0x46, 0x19),
    "power_scaling": (0xFF, 0x88),
    "current_cs1": (0x36, 0x41),
    "current_cs2": (0x36, 0x41),
    "current_cs3": (0x36, 0x41),
    "current_cs4": (0x36, 0x41),
    "scene1_out12": (0xFF, 0xFF),
    "scene1_out34": (0xFF, 0xFF),
    "scene2_out12": (0x80, 0x80),
    "scene2_out34": (0x80, 0x80),
    "group4_scaling": (0xFF, 0x00),
    "group4_mapping": (0x03, 0x0A),
    "network_resolution": (0x21, 0x30),
}


def _identity(footprint=4, start=33):
    d = bytearray(19)
    d[10:12] = int(footprint).to_bytes(2, "big")
    d[14:16] = int(start).to_bytes(2, "big")
    return {"DEVICE_INFO": bytes(d)}


def _ref_profile():
    return et.build_profile(
        REF_PARAMS,
        uid=bytes.fromhex("646f001336bc"),
        identity=_identity(),
        name="Sunco 4in",
        mirrors={0x0004: (0x30, 0x00), 0x003E: (0x00, 0xFF), 0x0052: (0x00, 0x03)},
    )


class ValidateStartAddress(unittest.TestCase):
    def test_ok(self):
        self.assertIsNone(et.validate_start_address(1, 4))
        self.assertIsNone(et.validate_start_address(37, 4))
        self.assertIsNone(et.validate_start_address(255, 4))

    def test_range(self):
        self.assertIsNotNone(et.validate_start_address(0, 4))
        self.assertIsNotNone(et.validate_start_address(513, 4))
        self.assertIsNotNone(et.validate_start_address(-1, None))

    def test_stored_byte_limit(self):
        err = et.validate_start_address(256, 4)
        self.assertIsNotNone(err)
        self.assertIn("255", err)

    def test_footprint_overflow(self):
        err = et.validate_start_address(255, 300)
        self.assertIsNotNone(err)
        self.assertIn("512", err)

    def test_invalid_footprint(self):
        self.assertIsNotNone(et.validate_start_address(37, 0))

    def test_non_int(self):
        self.assertIsNotNone(et.validate_start_address(37.0, 4))
        self.assertIsNotNone(et.validate_start_address(True, 4))


class DecodeHelpers(unittest.TestCase):
    def test_resolution_label(self):
        self.assertEqual(et.resolution_label(0x30), "8-bit")
        self.assertEqual(et.resolution_label(0x20), "16-bit")
        self.assertEqual(et.resolution_label(0x00), "0x00")

    def test_format_uid(self):
        self.assertEqual(et.format_uid(bytes.fromhex("646f001336bc")), "646f:001336bc")
        self.assertEqual(et.format_uid(b""), "")

    def test_device_info_fields(self):
        fp, start = et.device_info_fields(_identity())
        self.assertEqual((fp, start), (4, 33))
        self.assertEqual(et.device_info_fields({}), (None, None))


class ArgparseHelp(unittest.TestCase):
    def test_help_exits_zero(self):
        buf = StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stderr(buf):
            try:
                et.parse_args(["--help"])
            except SystemExit:
                raise
        self.assertEqual(cm.exception.code, 0)

    def test_batch_requires_start_count(self):
        buf = StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stderr(buf):
            et.parse_args(["--batch"])
        self.assertNotEqual(cm.exception.code, 0)

    def test_dry_run_needs_action(self):
        buf = StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stderr(buf):
            et.parse_args(["--dry-run"])
        self.assertNotEqual(cm.exception.code, 0)

    def test_batch_ok(self):
        args = et.parse_args(["--batch", "--start", "37", "--count", "6", "--dry-run"])
        self.assertTrue(args.batch)
        self.assertEqual(args.start, 37)
        self.assertEqual(args.count, 6)
        self.assertTrue(args.dry_run)

    def test_save_and_profile_args(self):
        saved = et.parse_args(["--save-profile", "Sunco 4in"])
        self.assertEqual(saved.save_profile, "Sunco 4in")
        args = et.parse_args([
            "--batch", "--start", "37", "--count", "6",
            "--profile", "Sunco 4in", "--dry-run",
        ])
        self.assertEqual(args.profile, "Sunco 4in")

    def test_profile_requires_batch(self):
        buf = StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stderr(buf):
            et.parse_args(["--profile", "Sunco 4in"])
        self.assertNotEqual(cm.exception.code, 0)


class ProfileHelpers(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(et.slugify_profile_name("Sunco 4in"), "sunco_4in")
        self.assertEqual(et.slugify_profile_name("  Foo-Bar  2 "), "foo_bar_2")

    def test_resolve_by_name_and_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, hint = et.resolve_profile_path("Sunco 4in", for_save=True, directory=tmp)
            self.assertEqual(hint, "Sunco 4in")
            self.assertEqual(path, str(Path(tmp) / "sunco_4in.json"))
            profile = _ref_profile()
            Path(path).write_text(json.dumps(profile))
            found, _ = et.resolve_profile_path("Sunco 4in", directory=tmp)
            self.assertEqual(found, path)
            found2, _ = et.resolve_profile_path("sunco 4IN", directory=tmp)
            self.assertEqual(found2, path)
            found3, _ = et.resolve_profile_path(path, directory=tmp)
            self.assertEqual(found3, path)

    def test_build_profile_excludes_start(self):
        profile = _ref_profile()
        self.assertEqual(profile["name"], "Sunco 4in")
        self.assertEqual(profile["source_uid"], "646f:001336bc")
        self.assertEqual(profile["source_rdm_start"], 33)
        self.assertEqual(profile["source_footprint"], 4)
        self.assertNotIn("dmx_start_address", profile["parameters"])
        self.assertIn("fail_mode", profile["parameters"])
        self.assertEqual(profile["parameters"]["fail_mode"]["lo"], 0x60)
        self.assertNotIn("hi", profile["parameters"]["fail_mode"])
        self.assertEqual(profile["parameters"]["network_resolution"]["hi"], 0x30)
        self.assertNotIn("lo", profile["parameters"]["network_resolution"])
        self.assertEqual(profile["parameters"]["current_cs1"]["lo"], 0x36)
        self.assertEqual(profile["parameters"]["current_cs1"]["hi"], 0x41)
        self.assertEqual(profile["parameters"]["current_cs1"]["decoded"], "310 mA")
        excluded = {item["name"] for item in profile["excluded"]}
        self.assertIn("dmx_start_address", excluded)
        self.assertIn("startup_mode", excluded)
        self.assertIn("network_channel_count", excluded)
        self.assertIn("0x3FD2", excluded)

    def test_diff_only_address_on_reference(self):
        profile = _ref_profile()
        diffs = et.diff_against_profile(REF_PARAMS, profile, 37, current_start=33)
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0]["name"], "dmx_start_address")
        self.assertEqual(diffs[0]["current"], 33)
        self.assertEqual(diffs[0]["desired"], 37)
        none = et.diff_against_profile(REF_PARAMS, profile, 33, current_start=33)
        self.assertEqual(none, [])

    def test_diff_detects_current_mismatch(self):
        profile = _ref_profile()
        params = dict(REF_PARAMS)
        params["current_cs1"] = (0x37, 0x41)  # 311 mA
        diffs = et.diff_against_profile(params, profile, 33, current_start=33)
        names = [d["name"] for d in diffs]
        self.assertEqual(names, ["current_cs1"])

    def test_planned_writes_only_start_bytes(self):
        profile = _ref_profile()
        mirrors = {0x0004: (0x30, 0x00), 0x003E: (0x00, 0xFF), 0x0052: (0x00, 0x03)}
        writes = et.planned_register_writes(REF_PARAMS, profile, 37, mirrors=mirrors)
        # Only packed start-address bytes change: 0x0001 hi and 0x0002 lo.
        self.assertEqual(set(writes), {0x0001, 0x0002})
        self.assertEqual(writes[0x0001], (0x60, 37))  # fail mode preserved
        self.assertEqual(writes[0x0002], (37, 0x30))  # resolution preserved
        none = et.planned_register_writes(REF_PARAMS, profile, 33, mirrors=mirrors)
        self.assertEqual(none, {})

    def test_planned_writes_preserve_uncertain_hi(self):
        profile = _ref_profile()
        params = dict(REF_PARAMS)
        params["interpolation"] = (0x00, 0xAB)  # Off, odd high byte on target
        params["fail_mode"] = (0x20, 0x21)
        mirrors = {0x0004: (0x30, 0x99), 0x003E: (0x12, 0xFF), 0x0052: (0x34, 0x03)}
        writes = et.planned_register_writes(params, profile, 33, mirrors=mirrors)
        self.assertIn(0x0037, writes)
        self.assertEqual(writes[0x0037], (0x0C, 0xAB))  # lo cloned, hi preserved
        self.assertIn(0x0001, writes)
        self.assertEqual(writes[0x0001], (0x60, 33))  # fail mode cloned, start preserved
        # Resolution already matches; 0x0004 lo already 0x30, hi 0x99 preserved → no write
        self.assertNotIn(0x0004, writes)

    def test_mismatch_summary(self):
        diffs = [{"name": "dmx_start_address", "current_s": "33", "desired_s": "37"}]
        self.assertEqual(et.mismatch_summary(diffs), "dmx_start_address 33->37")
        self.assertEqual(et.mismatch_summary([]), "")


if __name__ == "__main__":
    unittest.main()
