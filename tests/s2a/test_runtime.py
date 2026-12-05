from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "ios-icon-studio"
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.insert(0, str(ROOT / "scripts"))

from icon_studio import capabilities, delivery, image_ops, native
from icon_studio.png import decode_png, inspect_png, PNG_SIGNATURE
from icon_studio.safeio import StudioError, atomic_write_new, checked_path, publish_directory_exclusive, run_bounded
from ios_icon_studio import execute
from fixture import chunk, create as create_icon_fixture, png
from manifest_fixtures import build_fixtures


def minimal_icc(label: bytes = b"A") -> bytes:
    profile = bytearray(128)
    struct.pack_into(">I", profile, 0, len(profile))
    profile[8:12] = b"\x04\x30\x00\x00"
    profile[12:16] = b"mntr"
    profile[16:20] = b"RGB "
    profile[20:24] = b"XYZ "
    profile[24:36] = b"\x07\xea\x00\x01\x00\x01\x00\x00\x00\x00\x00\x00"
    profile[36:40] = b"acsp"
    profile[40:44] = b"APPL"
    profile[48:52] = label[:4].ljust(4, b" ")
    return bytes(profile)


def tiff_orientation(value: int = 6) -> bytes:
    return b"II" + struct.pack("<H", 42) + struct.pack("<I", 8) + struct.pack("<H", 1) + struct.pack("<HHI", 0x0112, 3, 1) + struct.pack("<H", value) + b"\x00\x00" + b"\x00\x00\x00\x00"


def png_with_filters(width: int, height: int, channels: int, pixels: bytes, depth: int, filters: list[int]) -> bytes:
    bpp = channels * (depth // 8)
    row_bytes = width * bpp
    raw = bytearray()
    previous = bytes(row_bytes)
    for y in range(height):
        row = pixels[y * row_bytes:(y + 1) * row_bytes]
        kind = filters[y]
        encoded = bytearray(row_bytes)
        for index, value in enumerate(row):
            left = row[index - bpp] if index >= bpp else 0
            above = previous[index]
            upper_left = previous[index - bpp] if index >= bpp else 0
            if kind == 0:
                predictor = 0
            elif kind == 1:
                predictor = left
            elif kind == 2:
                predictor = above
            elif kind == 3:
                predictor = (left + above) // 2
            else:
                p = left + above - upper_left
                pa, pb, pc = abs(p - left), abs(p - above), abs(p - upper_left)
                predictor = left if pa <= pb and pa <= pc else above if pb <= pc else upper_left
            encoded[index] = (value - predictor) & 255
        raw.append(kind)
        raw.extend(encoded)
        previous = row
    color_type = 2 if channels == 3 else 6
    return PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)) + chunk(b"sRGB", b"\x00") + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")


def run_cli(workspace: Path, request: dict, *, skill_root: Path = SKILL) -> dict:
    (workspace / "requests").mkdir(exist_ok=True)
    (workspace / "requests" / "active.json").write_text(json.dumps(request), encoding="utf-8")
    command = [sys.executable, str(skill_root / "scripts" / "ios_icon_studio.py"), "--workspace", str(workspace), "--request", "requests/active.json"]
    result = subprocess.run(command, cwd=workspace, capture_output=True, text=True, timeout=30)
    self = json.loads(result.stdout)
    self["process_exit"] = result.returncode
    self["stderr"] = result.stderr
    return self


class PngInspectionTests(unittest.TestCase):
    def test_rgb_rgba_alpha_and_native_depth(self):
        rgb = png(2, 1, 3, bytes([0, 14, 255, 255, 128, 1]))
        facts = inspect_png(rgb)
        self.assertEqual((facts["width"], facts["height"], facts["bit_depth"], facts["color_type"]), (2, 1, 8, 2))
        self.assertFalse(facts["alpha_channel"])
        self.assertIsNone(facts["alpha_sample_range"])
        self.assertTrue(facts["fully_opaque"])
        self.assertEqual(facts["color_profile"], "sRGB-chunk")

        rgba = png(2, 1, 4, bytes([1, 2, 3, 255, 20, 30, 40, 0]))
        facts = inspect_png(rgba)
        self.assertTrue(facts["alpha_channel"])
        self.assertEqual(facts["alpha_sample_range"], [0, 255])
        self.assertFalse(facts["fully_opaque"])
        self.assertEqual(facts["transparent_pixel_count"], 1)

        rgba_opaque = png(1, 1, 4, bytes([2, 3, 4, 255]))
        facts = inspect_png(rgba_opaque)
        self.assertTrue(facts["alpha_channel"])
        self.assertTrue(facts["fully_opaque"])
        self.assertEqual(facts["alpha_sample_range"], [255, 255])

        samples16 = struct.pack(">HHHHHH", 0x0001, 0x1234, 0xABCD, 0xFFFF, 0x0200, 0x8001)
        facts, decoded = decode_png(png(2, 1, 3, samples16, depth=16))
        self.assertEqual(facts["bit_depth"], 16)
        self.assertEqual(decoded, samples16)
        self.assertEqual(facts["sample_channels_min"], [1, 0x0200, 0x8001])
        self.assertEqual(facts["sample_channels_max"], [0xFFFF, 0x1234, 0xABCD])

    def test_trns_profile_metadata_and_orientation(self):
        key = struct.pack(">HHH", 10, 20, 30)
        rgb = png(2, 1, 3, bytes([10, 20, 30, 40, 50, 60]), srgb=False, extra_chunks=((b"tRNS", key), (b"gAMA", struct.pack(">I", 45455)), (b"cHRM", struct.pack(">8I", 31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000)), (b"eXIf", tiff_orientation())))
        facts = inspect_png(rgb)
        self.assertFalse(facts["alpha_channel"])
        self.assertTrue(facts["trns_chunk"])
        self.assertEqual(facts["transparent_pixel_count"], 1)
        self.assertEqual(facts["orientation"], 6)
        self.assertEqual(facts["gamma_integer"], 45455)
        self.assertEqual(len(facts["chromaticities"]), 8)

        profile = minimal_icc(b"TST1")
        iccp = b"Fixture profile\x00\x00" + zlib.compress(profile)
        data = png(1, 1, 3, b"\x02\x03\x04", srgb=False, extra_chunks=((b"iCCP", iccp),))
        facts = inspect_png(data)
        self.assertEqual(facts["color_profile"], "embedded-icc")
        self.assertEqual(facts["icc"]["sha256"], hashlib.sha256(profile).hexdigest())
        self.assertEqual(facts["icc"]["color_space"], "RGB ")

    def test_malformed_crc_truncation_limits_and_cgbi(self):
        valid = png(1, 1, 3, b"\x01\x02\x03")
        corrupt = bytearray(valid)
        corrupt[-1] ^= 1
        with self.assertRaises(StudioError) as caught:
            inspect_png(bytes(corrupt))
        self.assertEqual(caught.exception.code, "malformed-input")
        with self.assertRaises(StudioError):
            inspect_png(valid[:-5])

        oversized_ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 16385, 1, 8, 2, 0, 0, 0))
        oversized = PNG_SIGNATURE + oversized_ihdr + chunk(b"IDAT", zlib.compress(b"\x00")) + chunk(b"IEND", b"")
        with self.assertRaises(StudioError) as caught:
            inspect_png(oversized)
        self.assertEqual(caught.exception.code, "limit-exceeded")

        bomb_ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        bomb = PNG_SIGNATURE + bomb_ihdr + chunk(b"IDAT", zlib.compress(b"\x00" + b"\x00" * 100_000)) + chunk(b"IEND", b"")
        with self.assertRaises(StudioError) as caught:
            inspect_png(bomb)
        self.assertEqual(caught.exception.code, "limit-exceeded")

        cgbi = PNG_SIGNATURE + chunk(b"CgBI", b"\x40\x00\x00\x00") + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\xff")) + chunk(b"IEND", b"")
        with self.assertRaises(StudioError) as caught:
            inspect_png(cgbi)
        self.assertEqual(caught.exception.code, "unsupported-cgbi")

        with self.assertRaises(StudioError) as caught:
            inspect_png(b"\xff\xd8\xff" + b"jpeg")
        self.assertEqual(caught.exception.code, "unsupported-format")

    def test_all_standard_filters_transparency_extremes_and_animation_boundary(self):
        pixels = bytes([9, 17, 25, 33, 41, 49, 57, 65, 73, 81, 89, 97])
        filtered = png_with_filters(2, 2, 3, pixels, 8, [0, 1])
        decoded, samples = decode_png(filtered)
        self.assertEqual(samples, pixels)
        self.assertTrue(decoded["fully_opaque"])
        for kind in (0, 1, 2, 3, 4):
            with self.subTest(filter=kind):
                self.assertEqual(decode_png(png_with_filters(2, 2, 3, pixels, 8, [kind, kind]))[1], pixels)

        transparent_key = struct.pack(">HHH", 4, 5, 6)
        fully_transparent = png(2, 1, 3, bytes([4, 5, 6]) * 2, srgb=False, extra_chunks=((b"tRNS", transparent_key),))
        facts = inspect_png(fully_transparent)
        self.assertEqual(facts["alpha_sample_range"], [0, 0])
        self.assertFalse(facts["fully_opaque"])
        mixed = png(2, 1, 3, bytes([4, 5, 6, 7, 8, 9]), srgb=False, extra_chunks=((b"tRNS", transparent_key),))
        self.assertEqual(inspect_png(mixed)["alpha_sample_range"], [0, 255])

        base = png(1, 1, 3, b"\x01\x02\x03")
        animated = PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"acTL", struct.pack(">II", 2, 0)) + chunk(b"sRGB", b"\x00") + chunk(b"IDAT", zlib.compress(b"\x00\x01\x02\x03")) + chunk(b"IEND", b"")
        self.assertTrue(base.startswith(PNG_SIGNATURE))
        with self.assertRaises(StudioError) as caught:
            inspect_png(animated)
        self.assertEqual(caught.exception.code, "unsupported-animation")

        late_profile = PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\x00\x01\x02\x03")) + chunk(b"sRGB", b"\x00") + chunk(b"IEND", b"")
        with self.assertRaises(StudioError) as caught:
            inspect_png(late_profile)
        self.assertEqual(caught.exception.code, "malformed-input")

    def test_icc_header_is_not_claimed_as_usable_profile(self):
        profile = minimal_icc(b"TEST")
        data = png(1, 1, 3, b"\x01\x02\x03", srgb=False, extra_chunks=((b"iCCP", b"fixture\x00\x00" + zlib.compress(profile)),))
        facts = inspect_png(data)
        self.assertTrue(facts["icc"]["header_consistent"])
        self.assertIn("not validated", facts["icc"]["validation"])

    @unittest.skipUnless(importlib.util.find_spec("PIL"), "Installed Pillow is an optional independent ICC fixture provider")
    def test_installed_valid_srgb_icc_profile_is_inspected_without_claiming_transform(self):
        from PIL import ImageCms
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        data = png(1, 1, 3, b"\x21\x43\x65", srgb=False, extra_chunks=((b"iCCP", b"Valid sRGB fixture\x00\x00" + zlib.compress(profile)),))
        facts = inspect_png(data)
        self.assertEqual(facts["icc"]["bytes"], len(profile))
        self.assertTrue(facts["icc"]["header_consistent"])
        self.assertIn("not validated", facts["icc"]["validation"])


class ComparisonAndExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_explicit_shift_native_depth_and_profile_boundary(self):
        (self.root / "source.png").write_bytes(png(2, 1, 3, bytes([255, 0, 0, 0, 255, 0])))
        (self.root / "candidate.png").write_bytes(png(3, 1, 3, bytes([0, 0, 255, 255, 0, 0, 0, 255, 0])))
        result = image_ops.compare_operation(self.root, {"source": "source.png", "candidate": "candidate.png", "registration": {"dx": 1, "dy": 0}, "comparison": "native-samples", "protected_regions": [{"x": 1, "y": 0, "width": 1, "height": 1}]})
        self.assertTrue(result["metrics"]["equal"])
        self.assertEqual(result["registration"]["overlap"]["pixel_count"], 2)
        self.assertEqual(result["metrics"]["protected_region_different_pixels"], [0])

        a = png(1, 1, 3, struct.pack(">HHH", 0x1000, 0x2030, 0x3040), depth=16)
        b = png(1, 1, 3, struct.pack(">HHH", 0x1001, 0x2030, 0x3040), depth=16)
        (self.root / "16a.png").write_bytes(a)
        (self.root / "16b.png").write_bytes(b)
        result = image_ops.compare_operation(self.root, {"source": "16a.png", "candidate": "16b.png", "registration": {"dx": 0, "dy": 0}, "comparison": "native-samples"})
        self.assertEqual(result["metrics"]["max_channel_delta"], round(1 / 65535, 9))
        self.assertFalse(result["metrics"]["equal"])

        icc_a = b"A\x00\x00" + zlib.compress(minimal_icc(b"AAAA"))
        icc_b = b"B\x00\x00" + zlib.compress(minimal_icc(b"BBBB"))
        (self.root / "icc-a.png").write_bytes(png(1, 1, 3, b"\x01\x02\x03", srgb=False, extra_chunks=((b"iCCP", icc_a),)))
        (self.root / "icc-b.png").write_bytes(png(1, 1, 3, b"\x01\x02\x03", srgb=False, extra_chunks=((b"iCCP", icc_b),)))
        with self.assertRaises(StudioError) as caught:
            image_ops.compare_operation(self.root, {"source": "icc-a.png", "candidate": "icc-b.png", "registration": {"dx": 0, "dy": 0}, "comparison": "visible-srgb", "background_srgb": [1, 1, 1]})
        self.assertEqual(caught.exception.code, "profile-incompatible")

    def test_native_mae_denominator_overlap_and_protected_region_coverage(self):
        source = png(2, 1, 3, bytes(6))
        candidate = png(2, 1, 3, bytes([1, 2, 3, 4, 5, 6]))
        (self.root / "samples-a.png").write_bytes(source)
        (self.root / "samples-b.png").write_bytes(candidate)
        result = image_ops.compare_operation(self.root, {"source": "samples-a.png", "candidate": "samples-b.png", "registration": {"dx": 0, "dy": 0}, "comparison": "native-samples"})
        self.assertEqual(result["metrics"]["max_channel_delta"], round(6 / 255, 9))
        self.assertEqual(result["metrics"]["mean_absolute_channel_delta"], round(21 / (2 * 3 * 255), 9))
        self.assertFalse(result["metrics"]["overlap_samples_equal"])

        source16 = png(2, 1, 4, bytes(16), depth=16)
        candidate16 = png(2, 1, 4, struct.pack(">8H", *range(1, 9)), depth=16)
        (self.root / "samples16-a.png").write_bytes(source16)
        (self.root / "samples16-b.png").write_bytes(candidate16)
        result16 = image_ops.compare_operation(self.root, {"source": "samples16-a.png", "candidate": "samples16-b.png", "registration": {"dx": 0, "dy": 0}, "comparison": "native-samples"})
        self.assertEqual(result16["metrics"]["max_channel_delta"], round(8 / 65535, 9))
        self.assertEqual(result16["metrics"]["mean_absolute_channel_delta"], round(sum(range(1, 9)) / (2 * 4 * 65535), 9))

        shifted = png(3, 1, 3, bytes([99, 98, 97, 0, 0, 0, 1, 2, 3]))
        aligned = png(2, 1, 3, bytes([0, 0, 0, 1, 2, 3]))
        (self.root / "aligned.png").write_bytes(aligned)
        (self.root / "shifted.png").write_bytes(shifted)
        result = image_ops.compare_operation(self.root, {"source": "aligned.png", "candidate": "shifted.png", "registration": {"dx": 1, "dy": 0}, "comparison": "native-samples"})
        self.assertTrue(result["metrics"]["overlap_samples_equal"])
        self.assertFalse(result["metrics"]["full_canvas_equal"])
        self.assertEqual(result["registration"]["overlap"]["candidate_pixels_excluded"], 1)
        self.assertEqual(result["metrics"]["appearance_equivalence"], "overlap-only")

        (self.root / "cropped.png").write_bytes(png(2, 1, 3, bytes([0, 0, 0, 1, 2, 3])))
        (self.root / "source3.png").write_bytes(png(3, 1, 3, bytes([0, 0, 0, 1, 2, 3, 4, 5, 6])))
        with self.assertRaises(StudioError) as caught:
            image_ops.compare_operation(self.root, {"source": "source3.png", "candidate": "cropped.png", "registration": {"dx": 0, "dy": 0}, "comparison": "native-samples", "protected_regions": [{"x": 2, "y": 0, "width": 1, "height": 1}]})
        self.assertEqual(caught.exception.code, "protected-region-uncovered")

    def test_visible_comparison_rejects_nonfinite_background_and_unknown_profile_semantics(self):
        (self.root / "a.png").write_bytes(png(1, 1, 3, b"\x01\x02\x03"))
        (self.root / "b.png").write_bytes(png(1, 1, 3, b"\x01\x02\x03"))
        request = {"source": "a.png", "candidate": "b.png", "registration": {"dx": 0, "dy": 0}, "comparison": "visible-srgb", "background_srgb": [float("nan"), 0, 0]}
        with self.assertRaises(StudioError) as caught:
            image_ops.compare_operation(self.root, request)
        self.assertEqual(caught.exception.code, "comparison-background-required")

        (self.root / "untagged.png").write_bytes(png(1, 1, 3, b"\x01\x02\x03", srgb=False))
        result = image_ops.compare_operation(self.root, {"source": "a.png", "candidate": "untagged.png", "registration": {"dx": 0, "dy": 0}, "comparison": "native-samples"})
        self.assertTrue(result["metrics"]["overlap_samples_equal"])
        self.assertFalse(result["metrics"]["semantic_equal"])
        self.assertEqual(result["metrics"]["appearance_equivalence"], "unknown-profile-or-orientation")

    def test_visible_comparison_rejects_noncanonical_orientation_without_changing_sample_mode(self):
        oriented = png(1, 1, 3, b"\x10\x20\x30", extra_chunks=((b"eXIf", tiff_orientation(6)),))
        plain = png(1, 1, 3, b"\x10\x20\x30")
        (self.root / "oriented.png").write_bytes(oriented)
        (self.root / "plain.png").write_bytes(plain)
        request = {"source": "oriented.png", "candidate": "plain.png", "registration": {"dx": 0, "dy": 0}, "comparison": "visible-srgb", "background_srgb": [0, 0, 0]}
        with self.assertRaises(StudioError) as caught:
            image_ops.compare_operation(self.root, request)
        self.assertEqual(caught.exception.code, "unsupported-orientation")

        request["comparison"] = "native-samples"
        result = image_ops.compare_operation(self.root, request)
        self.assertTrue(result["metrics"]["overlap_samples_equal"])
        self.assertFalse(result["metrics"]["semantic_equal"])
        self.assertEqual(result["metrics"]["appearance_equivalence"], "unknown-profile-or-orientation")

    def test_visible_compare_composites_hidden_rgb_and_rejects_unknown(self):
        (self.root / "hidden-red.png").write_bytes(png(1, 1, 4, bytes([255, 0, 0, 0])))
        (self.root / "hidden-blue.png").write_bytes(png(1, 1, 4, bytes([0, 0, 255, 0])))
        request = {"source": "hidden-red.png", "candidate": "hidden-blue.png", "registration": {"dx": 0, "dy": 0}, "comparison": "visible-srgb", "background_srgb": [0.2, 0.3, 0.4]}
        visible = image_ops.compare_operation(self.root, request)
        self.assertTrue(visible["metrics"]["equal"])
        request["comparison"] = "native-samples"
        native = image_ops.compare_operation(self.root, request)
        self.assertFalse(native["metrics"]["equal"])
        with self.assertRaises(StudioError) as caught:
            image_ops.compare_operation(self.root, {"source": "hidden-red.png", "candidate": "hidden-blue.png", "registration": {"dx": 900, "dy": 0}, "comparison": "visible-srgb", "background_srgb": [1, 1, 1]})
        self.assertEqual(caught.exception.code, "registration-no-overlap")

    def test_square_export_contracts(self):
        rgb = png(1024, 1024, 3, bytes([22, 91, 137]) * (1024 * 1024))
        (self.root / "source-rgb.png").write_bytes(rgb)
        review = {"result": "passed", "reviewer": "agent-self-review", "unmasked": True, "full_bleed": True, "baked_system_mask": False, "evidence": "Fixture source is full-bleed synthetic square art; no system mask or rounded cutout is present."}
        result = image_ops.square_export_operation(self.root, {"source": "source-rgb.png", "output": "out-rgb.png", "profile_interpretation": "sRGB PNG chunk; bytes copied without conversion", "visual_review": review})
        self.assertEqual((self.root / "out-rgb.png").read_bytes(), rgb)
        self.assertEqual(result["output"]["facts"]["color_type"], 2)

        rgba = png(1024, 1024, 4, bytes([22, 91, 137, 255]) * (1024 * 1024), extra_chunks=((b"sBIT", bytes([8, 8, 8, 8])), (b"tEXt", b"comment\x00discarded by safe metadata policy")))
        (self.root / "source-rgba.png").write_bytes(rgba)
        result = image_ops.square_export_operation(self.root, {"source": "source-rgba.png", "output": "out-rgba.png", "profile_interpretation": "sRGB PNG chunk; alpha channel removed after verifying every sample is 255", "visual_review": review})
        out_facts = inspect_png((self.root / "out-rgba.png").read_bytes())
        self.assertFalse(out_facts["alpha_channel"])
        self.assertFalse(out_facts["trns_chunk"])
        self.assertTrue(out_facts["fully_opaque"])
        self.assertEqual([payload for name, payload in image_ops._all_chunks((self.root / "out-rgba.png").read_bytes()) if name == b"sBIT"], [bytes([8, 8, 8])])
        self.assertNotIn(b"tEXt", [name for name, _ in image_ops._all_chunks((self.root / "out-rgba.png").read_bytes())])

        transparent = png(1024, 1024, 4, bytes([22, 91, 137, 0]) * (1024 * 1024))
        (self.root / "transparent.png").write_bytes(transparent)
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "transparent.png", "output": "bad.png", "profile_interpretation": "sRGB", "visual_review": review})
        self.assertEqual(caught.exception.code, "unsuitable-transparent-source")

        wrong_review = dict(review, baked_system_mask=True)
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "source-rgb.png", "output": "masked.png", "profile_interpretation": "sRGB", "visual_review": wrong_review})
        self.assertEqual(caught.exception.code, "visual-review-required")

        (self.root / "wrong-ratio.png").write_bytes(png(16, 8, 3, bytes([1, 2, 3]) * 128))
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "wrong-ratio.png", "output": "wrong.png", "profile_interpretation": "sRGB", "visual_review": review})
        self.assertEqual(caught.exception.code, "unsupported-export-size")

        (self.root / "unknown-profile.png").write_bytes(png(1024, 1024, 3, bytes([3, 4, 5]) * (1024 * 1024), srgb=False))
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "unknown-profile.png", "output": "unknown.png", "visual_review": review})
        self.assertEqual(caught.exception.code, "profile-unknown")

    def test_1254_square_export_downsamples_without_crop_or_alpha_and_reports_both_facts(self):
        size = 1254
        pixels = bytearray(size * size * 3)
        for y in range(size):
            for x in range(size):
                value = 255 if (x // 3) % 2 else 0
                offset = (y * size + x) * 3
                pixels[offset:offset + 3] = bytes([value, 64, 192])
        source = png(size, size, 3, bytes(pixels))
        (self.root / "source-1254.png").write_bytes(source)
        review = {"result": "passed", "reviewer": "agent-self-review", "unmasked": True, "full_bleed": True, "baked_system_mask": False, "evidence": "Known synthetic full-bleed checker source; no mask is present."}
        result = image_ops.square_export_operation(self.root, {"source": "source-1254.png", "output": "resampled.png", "profile_interpretation": "Explicit sRGB PNG chunk; synthetic source profile is known.", "visual_review": review})
        out = inspect_png((self.root / "resampled.png").read_bytes())
        self.assertEqual((out["width"], out["height"], out["color_type"], out["bit_depth"]), (1024, 1024, 2, 8))
        self.assertFalse(out["alpha_channel"])
        self.assertFalse(out["trns_chunk"])
        self.assertTrue(out["fully_opaque"])
        self.assertEqual(result["source"]["facts"]["width"], 1254)
        self.assertEqual(result["output"]["facts"]["width"], 1024)
        self.assertEqual(result["scope"]["resampling"], "separable linear-light area downsampling")
        self.assertEqual(result["source"]["sha256"], hashlib.sha256(source).hexdigest())
        self.assertLess(out["sample_channels_min"][0], 255)
        self.assertGreater(out["sample_channels_max"][0], 0)

        gamma_conflict = png(size, size, 3, bytes([10, 20, 30]) * (size * size), extra_chunks=((b"gAMA", struct.pack(">I", 40000)),))
        (self.root / "gamma-conflict.png").write_bytes(gamma_conflict)
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "gamma-conflict.png", "output": "conflict.png", "profile_interpretation": "conflicting gAMA", "visual_review": review})
        self.assertEqual(caught.exception.code, "profile-unknown")

    def test_assumed_srgb_is_explicit_derivative_only_and_rejects_competing_metadata(self):
        size = 1254
        source = png(size, size, 3, bytes([18, 91, 173]) * (size * size), srgb=False)
        source_path = self.root / "untagged-1254.png"
        source_path.write_bytes(source)
        original_hash = hashlib.sha256(source).hexdigest()
        review = {"result": "passed", "reviewer": "agent-self-review", "unmasked": True, "full_bleed": True, "baked_system_mask": False, "evidence": "Synthetic opaque full-bleed source; this test records color interpretation only."}
        assumption = {"profile": "sRGB", "authorization_reference": "test-authorization-17", "interpretation": "Owner explicitly permits sRGB interpretation for this resampled derivative only."}
        request = {"source": source_path.name, "output": "assumed-output.png", "source_profile_assumption": assumption, "visual_review": review}
        result = image_ops.square_export_operation(self.root, request)
        output_facts = inspect_png((self.root / "assumed-output.png").read_bytes())
        self.assertEqual(hashlib.sha256(source_path.read_bytes()).hexdigest(), original_hash)
        self.assertEqual(result["source"]["profile_knowledge"], "unknown")
        self.assertEqual(result["source"]["facts"]["color_profile"], "untagged")
        self.assertEqual(result["source_profile_assumption"], assumption)
        self.assertEqual(result["scope"]["assumption_applies_to"], "derivative only")
        self.assertEqual((output_facts["width"], output_facts["height"], output_facts["bit_depth"], output_facts["color_type"]), (1024, 1024, 8, 2))
        self.assertEqual(output_facts["color_profile"], "sRGB-chunk")
        self.assertEqual(output_facts["sample_channels_min"], [18, 91, 173])
        self.assertEqual(output_facts["sample_channels_max"], [18, 91, 173])
        self.assertIn("sRGB assumed for this derivative under test-authorization-17", result["derivation"])

        missing_assumption = dict(request, output="missing-assumption.png")
        missing_assumption.pop("source_profile_assumption")
        missing_assumption["profile_interpretation"] = "Assume sRGB"
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, missing_assumption)
        self.assertEqual(caught.exception.code, "profile-assumption-required")

        conflicting_chunks = ((b"gAMA", struct.pack(">I", 45455)), (b"cHRM", struct.pack(">8I", 31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000)), (b"cICP", bytes([1, 13, 0, 1])), (b"iCCP", b"Fixture\x00\x00" + zlib.compress(minimal_icc(b"F2A1"))) )
        for index, (name, payload) in enumerate(conflicting_chunks):
            with self.subTest(conflict=name):
                conflict = png(1025, 1025, 3, bytes([4, 8, 12]) * (1025 * 1025), srgb=False, extra_chunks=((name, payload),))
                path = self.root / f"conflict-{index}.png"
                path.write_bytes(conflict)
                bad = {"source": path.name, "output": f"conflict-out-{index}.png", "source_profile_assumption": assumption, "visual_review": review}
                with self.assertRaises(StudioError) as caught:
                    image_ops.square_export_operation(self.root, bad)
                self.assertEqual(caught.exception.code, "profile-unknown")

        depth16 = png(1025, 1025, 3, struct.pack(">H", 0x0101) * (1025 * 1025 * 3), depth=16, srgb=False)
        (self.root / "untagged-16.png").write_bytes(depth16)
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "untagged-16.png", "output": "depth16-out.png", "source_profile_assumption": assumption, "visual_review": review})
        self.assertEqual(caught.exception.code, "profile-unknown")

        tagged = png(1025, 1025, 3, bytes([4, 8, 12]) * (1025 * 1025))
        (self.root / "tagged-1025.png").write_bytes(tagged)
        with self.assertRaises(StudioError) as caught:
            image_ops.square_export_operation(self.root, {"source": "tagged-1025.png", "output": "tagged-assumed.png", "source_profile_assumption": assumption, "visual_review": review})
        self.assertEqual(caught.exception.code, "profile-assumption-conflicts")


class SafeExecutionTests(unittest.TestCase):
    def test_path_attacks_existing_outputs_and_subprocess_timeout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "safe.txt").write_text("safe")
            for unsafe in ("../outside", "/tmp/absolute", "C:/drive", "\\\\server\\share", "a\\b", "manifest.json/child"):
                with self.subTest(unsafe=unsafe), self.assertRaises(StudioError):
                    checked_path(root, unsafe)
            (root / "link.txt").symlink_to(root / "safe.txt")
            with self.assertRaises(StudioError) as caught:
                checked_path(root, "link.txt")
            self.assertEqual(caught.exception.code, "symlink-rejected")
            out = root / "created.bin"
            atomic_write_new(out, b"first")
            with self.assertRaises(StudioError) as caught:
                atomic_write_new(out, b"second")
            self.assertEqual(caught.exception.code, "destination-exists")
            with self.assertRaises(StudioError) as caught:
                run_bounded([sys.executable, "-c", "import time; time.sleep(2)"], cwd=root, timeout=0.1)
            self.assertEqual(caught.exception.code, "tool-timeout")
            with self.assertRaises(StudioError) as caught:
                run_bounded([sys.executable, "-c", "import sys;sys.stdout.write('x'*600000);sys.stdout.flush();sys.stderr.write('y'*600000)"], cwd=root, timeout=5)
            self.assertEqual(caught.exception.code, "tool-output-limit")
            colliding = {"contract_version": "1.0", "request_id": "shadow", "operation": "image.inspect.v1", "inputs": {"source": "one.png"}, "outputs": {"source": "two.png"}}
            with self.assertRaises(StudioError) as caught:
                execute(root, colliding)
            self.assertEqual(caught.exception.code, "malformed-request")

    @unittest.skipUnless(sys.platform == "darwin", "Atomic directory publication is verified on macOS")
    def test_concurrent_no_clobber_file_and_directory_publication(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            barrier = threading.Barrier(2)
            outcomes = []
            def file_writer(payload: bytes):
                barrier.wait()
                try:
                    atomic_write_new(root / "shared.bin", payload)
                    outcomes.append("success")
                except StudioError as exc:
                    outcomes.append(exc.code)
            threads = [threading.Thread(target=file_writer, args=(payload,)) for payload in (b"one", b"two")]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            self.assertEqual(outcomes.count("success"), 1)
            self.assertEqual(outcomes.count("destination-exists"), 1)
            self.assertIn((root / "shared.bin").read_bytes(), (b"one", b"two"))

            barrier = threading.Barrier(2)
            outcomes.clear()
            stages = []
            for index in range(2):
                stage = root / f"stage-{index}"
                stage.mkdir(); (stage / "value.txt").write_text(str(index)); stages.append(stage)
            def directory_writer(stage: Path):
                barrier.wait()
                try:
                    publish_directory_exclusive(stage, root / "shared-dir")
                    outcomes.append("success")
                except StudioError as exc:
                    outcomes.append(exc.code)
            threads = [threading.Thread(target=directory_writer, args=(stage,)) for stage in stages]
            for thread in threads: thread.start()
            for thread in threads: thread.join()
            self.assertEqual(outcomes.count("success"), 1)
            self.assertEqual(outcomes.count("destination-exists"), 1)
            self.assertTrue((root / "shared-dir" / "value.txt").is_file())


class ContractAndPackageTests(unittest.TestCase):
    def test_asset_catalog_type_check_reads_only_bounded_bom_prefix(self):
        payload = b"BOMStore" + b"x" * (128 * 1024)
        requested = []
        def reader(name, limit=64 * 1024 * 1024, *, prefix=False):
            requested.append((limit, prefix))
            return payload[:limit] if prefix else payload
        manifest = {"files": [{"path": "catalog/Assets.car", "role": "validation-record", "sha256": "0" * 64, "size_bytes": len(payload)}]}
        result = delivery._validate_content_contract(manifest, reader)
        self.assertEqual(result["compiled_catalog_containers"], 1)
        self.assertEqual(requested, [(8, True)])
        payload = b"BadStore" + payload[8:]
        with self.assertRaises(StudioError) as caught:
            delivery._validate_content_contract(manifest, reader)
        self.assertEqual(caught.exception.code, "artifact-type-mismatch")

    def test_same_canonical_contract_accepts_all_s1_cases_and_rejects_mutations(self):
        matrix = json.loads((ROOT / "evals" / "manifest-contract-cases.json").read_text())
        fixtures = build_fixtures(matrix, ROOT)
        for fixture_id, manifest in fixtures.items():
            with self.subTest(fixture=fixture_id):
                delivery.validate_manifest(manifest)
        from validate_s1 import apply_mutation
        rejected = 0
        for case in matrix["negative_mutations"]:
            mutated = apply_mutation(fixtures[case["fixture"]], case["mutation"])
            try:
                delivery.validate_manifest(mutated)
            except StudioError:
                rejected += 1
        self.assertEqual(rejected, 34)

        if importlib.util.find_spec("jsonschema"):
            from jsonschema import Draft202012Validator, FormatChecker
            schema = json.loads((SKILL / "references" / "manifest-v1.schema.json").read_text())
            validator = Draft202012Validator(schema, format_checker=FormatChecker())
            for fixture_id, manifest in fixtures.items():
                self.assertFalse(list(validator.iter_errors(manifest)), fixture_id)
            for case in matrix["negative_mutations"]:
                if case["layer"] == "schema-and-cross-field":
                    self.assertTrue(list(validator.iter_errors(apply_mutation(fixtures[case["fixture"]], case["mutation"]))), case["id"])

    def test_skill_only_copy_runs_and_example_manifest_cannot_package(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            copied = root / "portable" / "ios-icon-studio"
            shutil.copytree(SKILL, copied, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            workspace = root / "task-workspace"
            workspace.mkdir()
            (workspace / "source.png").write_bytes(png(1, 1, 3, b"\x01\x02\x03"))
            request = {"contract_version": "1.0", "request_id": "skill-copy-inspect", "operation": "image.inspect.v1", "inputs": {"source": "source.png"}, "outputs": {}, "capabilities": {"required": [], "available": []}, "provenance": {"source_hashes": [], "tool_version": "test"}}
            result = run_cli(workspace, request, skill_root=copied)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["outputs"]["facts"]["width"], 1)

            pkg = workspace / "example-package"
            pkg.mkdir()
            example = json.loads((SKILL / "references" / "manifest-complete.example.json").read_text())
            (pkg / "manifest.json").write_text(json.dumps(example))
            request = {"contract_version": "1.0", "request_id": "reject-example", "operation": "delivery.package.v1", "inputs": {"directory": "example-package"}, "outputs": {"archive": "example.zip"}, "capabilities": {"required": [], "available": []}, "provenance": {"source_hashes": [], "tool_version": "test"}}
            result = run_cli(workspace, request, skill_root=copied)
            self.assertEqual(result["process_exit"], 1)
            self.assertEqual(result["error"]["code"], "example-manifest-rejected")
            self.assertFalse((workspace / "example.zip").exists())

    def test_actual_concept_package_roundtrip_and_negative_inventory(self):
        matrix = json.loads((ROOT / "evals" / "manifest-contract-cases.json").read_text())
        manifest = build_fixtures(matrix, ROOT)["concept-only"]
        self.assertEqual(manifest["delivery_mode"], "concept")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "package"
            package.mkdir()
            records = manifest["files"]
            for record in records:
                path = package / record["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                if record["role"] == "concept-art":
                    content = png(16, 16, 3, bytes([8, 70, 110]) * 256)
                elif record["role"] == "gallery":
                    content = png(2, 2, 3, bytes([10, 20, 30]) * 4)
                else:
                    content = ("Tidal Relay engineering fixture\n" * 8).encode()
                path.write_bytes(content)
                record["sha256"] = hashlib.sha256(content).hexdigest()
                record["size_bytes"] = len(content)
                record["provenance"]["derivation"] = "Actual deterministic synthetic concept fixture bytes"
            manifest["example_only"] = False
            manifest["package_id"] = "test-concept-roundtrip"
            manifest["created_at"] = "2026-11-27T10:00:00Z"
            for candidate in manifest["candidates"]:
                candidate["source"]["kind"] = "generated"
                candidate["source"]["derivation"] = "Deterministic original geometry in offline fixture"
                concept_file = next(item for item in records if item["role"] == "concept-art" and item["candidate_id"] == candidate["candidate_id"])
                candidate["source"]["original_path"] = concept_file["path"]
                candidate["source"]["original_sha256"] = concept_file["sha256"]
                for check in candidate["checks"]:
                    check["limitations"] = []
            for check in manifest["global_checks"]:
                check["limitations"] = []
            (package / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
            checked = delivery.validate_manifest(manifest, actual_package=True)
            self.assertFalse(checked["example_only"])
            files, _ = delivery._walk_package(package, manifest)
            self.assertEqual(len(files), len(records))

            archive_path = root / "actual-concept.zip"
            request = {"directory": "package", "archive": "actual-concept.zip"}
            result = delivery.package_operation(root, request)
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(result["independent_readback"]["manifest_validation"], "passed")
            self.assertEqual(result["independent_readback"]["entry_count"], len(records) + 1)
            with self.assertRaises(StudioError) as caught:
                delivery.package_operation(root, request)
            self.assertEqual(caught.exception.code, "destination-exists")

            (package / "unlisted.txt").write_text("extra")
            with self.assertRaises(StudioError) as caught:
                delivery._walk_package(package, manifest)
            self.assertEqual(caught.exception.code, "package-unlisted-file")
            (package / "unlisted.txt").unlink()
            (package / "unlisted-empty-directory").mkdir()
            with self.assertRaises(StudioError) as caught:
                delivery._walk_package(package, manifest)
            self.assertEqual(caught.exception.code, "package-unlisted-directory")

    def test_zip_attack_controls(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "bad.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("../escape", b"bad")
                archive.writestr("manifest.json", b"{}")
            with self.assertRaises(StudioError) as caught:
                delivery._verify_zip(path, {"file.txt"}, {"file.txt": {"sha256": "0" * 64, "size_bytes": 1}})
            self.assertEqual(caught.exception.code, "unsafe-path")

            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("manifest.json", b"{}")
                archive.writestr("a.txt", b"1")
                archive.writestr("a.txt", b"2")
            with self.assertRaises(StudioError) as caught:
                delivery._verify_zip(path, {"a.txt"}, {"a.txt": {"sha256": "0" * 64, "size_bytes": 1}})
            self.assertEqual(caught.exception.code, "zip-path-collision")

            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("manifest.json", b"{}")
                info = zipfile.ZipInfo("link")
                info.external_attr = (0o120777 << 16)
                archive.writestr(info, "target")
            with self.assertRaises(StudioError) as caught:
                delivery._verify_zip(path, {"link"}, {"link": {"sha256": "0" * 64, "size_bytes": 6}})
            self.assertEqual(caught.exception.code, "zip-special-file")

    def test_strict_json_existing_zip_verification_and_content_facts(self):
        with self.assertRaises(StudioError) as caught:
            delivery._load_json(b'{"a":1,"a":2}', "duplicate fixture")
        self.assertEqual(caught.exception.code, "manifest-invalid")
        with self.assertRaises(StudioError):
            delivery._load_json(b'{"value":NaN}', "non-finite fixture")

        matrix = json.loads((ROOT / "evals" / "manifest-contract-cases.json").read_text())
        manifest = build_fixtures(matrix, ROOT)["concept-only"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "package"
            package.mkdir()
            records = manifest["files"]
            for record in records:
                path = package / record["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                content = png(16, 16, 3, bytes([8, 70, 110]) * 256) if record["role"] in {"concept-art", "gallery"} else b"strict evidence fixture\n"
                path.write_bytes(content)
                record["sha256"] = hashlib.sha256(content).hexdigest()
                record["size_bytes"] = len(content)
                record["provenance"]["derivation"] = "Bounded offline content fixture"
            manifest["example_only"] = False
            manifest["package_id"] = "existing-zip-check"
            manifest["created_at"] = "2026-11-27T10:00:00Z"
            for candidate in manifest["candidates"]:
                candidate["source"]["kind"] = "generated"
                candidate["source"]["derivation"] = "Bounded offline source fixture"
                concept = next(item for item in records if item["role"] == "concept-art" and item["candidate_id"] == candidate["candidate_id"])
                candidate["source"]["original_path"] = concept["path"]
                candidate["source"]["original_sha256"] = concept["sha256"]
                for check in candidate["checks"]:
                    check["limitations"] = []
            for check in manifest["global_checks"]:
                check["limitations"] = []
            (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            result = delivery.package_operation(root, {"directory": "package", "archive": "package.zip"})
            verify = delivery.verify_existing_archive_operation(root, {"archive": "package.zip"})
            self.assertEqual(verify["archive_sha256"], result["archive_sha256"])
            self.assertEqual(verify["independent_readback"]["full_manifest_identity"], "passed")
            self.assertGreater(verify["independent_readback"]["expanded_bytes"], sum(item["size_bytes"] for item in records))

            matching = next(item for item in records if item["role"] == "concept-art")
            bad = package / matching["path"]
            matching["facts"] = {"width": 15, "height": 16, "color_profile": "known", "profile_interpretation": "deliberately wrong", "alpha_channel": False, "trns_chunk": False, "full_bleed_visual_review": True}
            matching["sha256"] = hashlib.sha256(bad.read_bytes()).hexdigest()
            (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(StudioError):
                delivery._validate_content_contract(manifest, lambda name, limit=64 * 1024 * 1024: (package / name).read_bytes())

    def test_native_icon_bundle_inventory_and_source_map_bind_actual_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            create_icon_fixture(root)
            assembly = native.assemble_operation(root, {"spec": "native-spec.json", "directory": "assembled"})
            package = root / "package"
            package.mkdir()
            for relative in ["source/tidal-relay-original.png", *[path.relative_to(root).as_posix() for path in (root / "layers").glob("*.png")]]:
                target = package / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / relative, target)
            icon_root = package / "icons" / "candidate" / "native" / "TidalRelay.icon"
            shutil.copytree(root / assembly["icon_bundle"], icon_root)
            source_map_path = package / "validation" / "source-map.json"
            source_map_path.parent.mkdir(parents=True)
            shutil.copyfile(root / assembly["source_map"], source_map_path)

            def records():
                values = []
                for path in package.rglob("*"):
                    if not path.is_file():
                        continue
                    relative = path.relative_to(package).as_posix()
                    if relative.startswith("icons/"):
                        role = "native-icon-file"
                    elif relative == "validation/source-map.json":
                        role = "validation-record"
                    else:
                        role = "source-original"
                    payload = path.read_bytes()
                    values.append({"path": relative, "role": role, "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)})
                return values

            manifest = {"files": records()}
            def reader(name, limit=64 * 1024 * 1024, *, prefix=False):
                data = (package / name).read_bytes()
                return data[:limit] if prefix else data
            self.assertEqual(delivery._validate_content_contract(manifest, reader)["native_bundles_verified"], 1)

            asset = next(path for path in (icon_root / "Assets").glob("*.png") if path.name == "00-field.png")
            asset.write_bytes(png(512, 512, 3, bytes([33, 44, 55]) * (512 * 512)))
            manifest = {"files": records()}
            with self.assertRaises(StudioError) as caught:
                delivery._validate_content_contract(manifest, reader)
            self.assertEqual(caught.exception.code, "operation-evidence-invalid")

            asset.write_bytes((root / assembly["icon_bundle"] / "Assets" / "00-field.png").read_bytes())
            icon_json = icon_root / "icon.json"
            doc = json.loads(icon_json.read_text())
            doc["groups"][0]["layers"][0]["glass"] = "yes"
            icon_json.write_text(json.dumps(doc))
            manifest = {"files": records()}
            with self.assertRaises(StudioError) as caught:
                delivery._validate_content_contract(manifest, reader)
            self.assertEqual(caught.exception.code, "invalid-icon-bundle")


class NativeMockBoundaryTests(unittest.TestCase):
    def test_tool_environment_excludes_caller_path_and_assetutil_link_is_per_target(self):
        env = capabilities.tool_environment(Path("/Applications/Trusted Xcode.app/Contents/Developer"))
        self.assertEqual(env["PATH"].split(os.pathsep)[0], "/Applications/Trusted Xcode.app/Contents/Developer/usr/bin")
        self.assertNotIn(os.environ.get("PATH", ""), env["PATH"])
        records = [
            {"AssetType": "Icon Image", "Name": "TestIcon", "NameIdentifier": 42, "Idiom": "phone", "PixelWidth": 1024, "PixelHeight": 1024, "Scale": 1},
            {"AssetType": "Icon Image", "Name": "TestIcon", "NameIdentifier": 42, "Idiom": "pad", "PixelWidth": 1024, "PixelHeight": 1024, "Scale": 1},
            {"AssetType": "IconImageStack", "Name": "TestIcon", "NameIdentifier": 42, "Layers": [{"Name": "Field", "AssetType": "IconGroup"}], "LayerCount": 1, "CanvasWidth": 1024, "CanvasHeight": 1024},
        ]
        result = native._validate_assetutil_icon_registration(records, "TestIcon", ["iphone", "ipad"])
        self.assertEqual(result["assetutil_linked_stack_registrations"], {"iphone": True, "ipad": True})
        records[1]["NameIdentifier"] = 43
        with self.assertRaises(StudioError) as caught:
            native._validate_assetutil_icon_registration(records, "TestIcon", ["iphone", "ipad"])
        self.assertEqual(caught.exception.code, "icon-registration-missing")

    def test_assetutil_evidence_digest_ignores_only_volatile_timestamps(self):
        first = [{"AssetType": "Icon Image", "Name": "Fixture", "Timestamp": 100, "PixelWidth": 1024}]
        second = [{"AssetType": "Icon Image", "Name": "Fixture", "Timestamp": 200, "PixelWidth": 1024}]
        self.assertEqual(native._canonical_assetutil_info_sha256(first), native._canonical_assetutil_info_sha256(second))
        second[0]["PixelWidth"] = 512
        self.assertNotEqual(native._canonical_assetutil_info_sha256(first), native._canonical_assetutil_info_sha256(second))

    @unittest.skipUnless(Path("/usr/bin/codesign").is_file(), "Apple signature checker is available only on macOS")
    def test_toolchain_signature_requires_expected_identity_and_apple_chain(self):
        output = "Identifier=com.apple.dt.Xcode\nAuthority=Apple Mac OS Application Signing\nAuthority=Apple Root CA\nTeamIdentifier=59GAB85EFG\n"
        success = {"returncode": 0, "stdout": "", "stderr": output, "elapsed_seconds": 0.01}
        verified = {"returncode": 0, "stdout": "", "stderr": "", "elapsed_seconds": 0.01}
        with patch.object(capabilities, "run_bounded", side_effect=[success, verified]):
            result = capabilities._verify_apple_bundle(Path("/Applications/Xcode.app"), "com.apple.dt.Xcode")
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["team_identifier"], "59GAB85EFG")
        untrusted = {"returncode": 0, "stdout": "", "stderr": output.replace("Apple Root CA", "Unknown Root"), "elapsed_seconds": 0.01}
        with patch.object(capabilities, "run_bounded", return_value=untrusted):
            with self.assertRaises(StudioError) as caught:
                capabilities._verify_apple_bundle(Path("/Applications/Untrusted.app"), "com.apple.dt.Xcode")
        self.assertEqual(caught.exception.code, "untrusted-toolchain")

    def test_missing_incompatible_and_timed_out_tool_observations(self):
        absent = capabilities._tool(Path("/definitely/missing/ios-icon-tool"), ["--help"])
        self.assertEqual(absent["status"], "unavailable")
        with tempfile.TemporaryDirectory() as temp:
            incompatible = Path(temp) / "NotDeveloper"
            incompatible.mkdir()
            with self.assertRaises(StudioError) as caught:
                capabilities.discover(str(incompatible))
            self.assertEqual(caught.exception.code, "incompatible-toolchain")

    def test_partially_successful_render_preserves_requested_scope(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            create_icon_fixture(root)
            assembly = native.assemble_operation(root, {"spec": "native-spec.json", "directory": "assembled"})
            self.assertEqual(assembly["layer_count"], 4)
            tool = root / "mock-renderer"
            tool.write_text("mock")
            available = {"selected_developer_directory": str(root / "Developer"), "native_renderer": {"status": "available", "name": "mock renderer", "path": str(tool), "version": "test"}}

            def fake_run(args, *, cwd, timeout=180, env=None):
                if "__IOS_ICON_STUDIO_CAPABILITY_PROBE__" in args:
                    return {"returncode": 255, "stdout": "", "stderr": "Unknown rendition name. Should be one of “Default”, “Dark”\n", "elapsed_seconds": 0.01}
                if "--rendition" in args:
                    rendition = args[args.index("--rendition") + 1]
                    if rendition == "Dark":
                        return {"returncode": 9, "stdout": "", "stderr": "controlled failure", "elapsed_seconds": 0.01}
                    output_path = Path(args[args.index("--output-file") + 1])
                    output_path.write_bytes(png(1024, 1024, 3, bytes([3, 4, 5]) * (1024 * 1024)))
                    return {"returncode": 0, "stdout": "", "stderr": "", "elapsed_seconds": 0.01}
                raise AssertionError("unexpected subprocess")

            with patch.object(native, "discover", return_value=available), patch.object(native, "run_bounded", side_effect=fake_run):
                result = native.render_operation(root, {"icon_bundle": assembly["icon_bundle"], "directory": "mock-previews", "appearances": ["Default", "Dark", "NotARealRendition"]})
            self.assertEqual(result["status"], "partial")
            self.assertEqual([x["appearance"] for x in result["appearance_results"]], ["Default", "Dark", "NotARealRendition"])
            self.assertEqual([x["status"] for x in result["appearance_results"]], ["rendered", "failed", "unsupported"])
            self.assertEqual(len(result["files"]), 1)
            self.assertEqual(result["input_icon_bundle_sha256"], assembly["icon_bundle_sha256"])

    def test_native_spec_requires_explicit_glass_and_rejects_unknown_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            create_icon_fixture(root)
            spec = json.loads((root / "native-spec.json").read_text())
            del spec["groups"][0]["layers"][0]["glass"]
            with self.assertRaises(StudioError):
                native._validate_icon_spec(spec)
            spec = json.loads((root / "native-spec.json").read_text())
            spec["groups"][0]["layers"][0]["silent_default"] = True
            with self.assertRaises(StudioError) as caught:
                native._validate_icon_spec(spec)
            self.assertEqual(caught.exception.code, "unsupported-schema")


if __name__ == "__main__":
    unittest.main()
