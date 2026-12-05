from __future__ import annotations

import json
import importlib.util
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zlib
from pathlib import Path

from independent_fixtures import linear_srgb_oracle, native_sample_metrics, png_bytes, read_filter0, sample_tuple, source_over_oracle, write_bytes, write_json


ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "ios-icon-studio"
sys.path.insert(0, str(SKILL / "scripts"))

from icon_studio.layer_ops import layer_audit_operation, reference_composite_operation
from icon_studio.safeio import StudioError, sha256_bytes
import icon_studio.layer_ops as layer_ops


SRGB = ((b"sRGB", b"\x00"),)


class FixtureCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ios-icon-studio-b1-")
        self.root = Path(self.temp.name)
        (self.root / "out").mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def layer(self, layer_id, object_id, width, height, samples, *, depth=8, color_type=6, offset=(0, 0), chunks=SRGB, transparency=None):
        chunk_list = chunks + (((b"tRNS", b"".join(value.to_bytes(2, "big") for value in transparency)),) if transparency is not None else ())
        relative = f"inputs/{layer_id}.png"
        ref = write_bytes(self.root, relative, png_bytes(width, height, depth, color_type, samples, chunk_list))
        return {"id": layer_id, "object_id": object_id, "source": ref, "offset": {"x": offset[0], "y": offset[1]}, "alpha_semantics": "straight"}, {
            "id": layer_id, "object_id": object_id, "width": width, "height": height, "samples": samples,
            "depth": depth, "color_type": color_type, "offset": offset, "transparency": transparency,
        }

    def layer_set(self, layers, width, height, *, space="encoded", authority="user-confirmed"):
        document = {"schema": "ios-icon-studio-layer-set-1.0", "canvas": {"width": width, "height": height},
                    "compositing_space": space, "space_authority": authority, "layers": [item[0] for item in layers]}
        return write_json(self.root, "inputs/layer-set.json", document), [item[1] for item in layers]

    def rgba_samples(self, pixels, depth=8):
        return b"".join(value.to_bytes(depth // 8, "big") for pixel in pixels for value in pixel)

    def write_source(self, relative, pixels, width, height, *, depth=8, color_type=6, chunks=SRGB):
        sample_bytes = self.rgba_samples(pixels, depth)
        return write_bytes(self.root, relative, png_bytes(width, height, depth, color_type, sample_bytes, chunks))

    def mask(self, relative, width, height, values):
        samples = b"".join(bytes((value, value, value)) for value in values)
        return write_bytes(self.root, relative, png_bytes(width, height, 8, 2, samples))

    @staticmethod
    def icc_chunk(color_space=b"RGB "):
        profile = bytearray(128)
        struct.pack_into(">I", profile, 0, len(profile))
        profile[12:16] = b"mntr"
        profile[16:20] = color_space
        profile[20:24] = b"XYZ "
        profile[36:40] = b"acsp"
        return b"iCCP", b"fixture-profile\x00\x00" + zlib.compress(bytes(profile))

    def object_map(self, source_ref, width, height, objects, *, comparison_delta=0, registration=(0, 0), protected=None):
        document = {"schema": "ios-icon-studio-object-map-1.0", "canvas": {"width": width, "height": height},
                    "source": source_ref, "registration": {"kind": "integer-translation", "dx": registration[0], "dy": registration[1]},
                    "comparison": {"kind": "sample-codes", "max_channel_delta": comparison_delta},
                    "objects": objects, "protected_regions": protected or []}
        return write_json(self.root, "inputs/object-map.json", document), document

    @staticmethod
    def object_spec(object_id, *, alpha_class="opaque", occludes=None, support=None, components=None, holes=None, features=None, union=None, authority="user-confirmed"):
        return {"id": object_id, "semantic_role": f"synthetic {object_id}", "authority": authority,
                "authority_reference": "fixture declaration" if authority == "user-confirmed" else None,
                "alpha_class": alpha_class, "occludes": occludes or [], "support_mask": support,
                "expected_components": components, "expected_holes": holes, "expected_features": features or [],
                "opaque_union": union, "contamination_reference": None}

    def run_composite(self, layer_ref, directory="out/composite"):
        return reference_composite_operation(self.root, {"layer_set": layer_ref, "directory": directory})

    def run_audit(self, object_ref, layer_ref, directory="out/audit"):
        return layer_audit_operation(self.root, {"object_map": object_ref, "layer_set": layer_ref, "directory": directory})

    def report(self, directory):
        return json.loads((self.root / directory / "report.json").read_text(encoding="utf-8"))


class ReferenceCompositeTests(FixtureCase):
    def test_native_depth_metrics_decode_big_endian_samples_before_subtraction(self):
        expected = bytes.fromhex("01000000")
        actual = bytes.fromhex("02000000")

        metrics = native_sample_metrics(expected, actual, 16, 2)

        self.assertEqual(metrics, {"sample_count": 2, "maximum_absolute_native_code_error": 256,
                                   "mean_absolute_native_code_error": 128.0})

    def test_depth_scaling_property_uses_each_depths_independent_oracle(self):
        outputs_by_depth = {}
        for depth in (8, 16):
            multiplier = 1 if depth == 8 else 257
            pixels = [[(11, 37, 83, 255), (71, 101, 129, 255)],
                      [(201, 91, 41, 119), (131, 211, 17, 187)]]
            layers = []
            refs = []
            for layer_index, row in enumerate(pixels):
                normalized = [tuple(value * multiplier for value in pixel) for pixel in row]
                layer, info = self.layer(f"depth-{depth}-{layer_index}", f"depth-{layer_index}", 2, 1,
                                         self.rgba_samples(normalized, depth), depth=depth)
                layers.append((layer, info))
                refs.append(info)
            layer_ref, oracle_inputs = self.layer_set(layers, 2, 1)
            expected = source_over_oracle(oracle_inputs, 2, 1, depth)
            result = self.run_composite(layer_ref, f"out/depth-{depth}")
            self.assertEqual(result["status"], "succeeded")
            header, actual, _ = read_filter0((self.root / f"out/depth-{depth}/reference-composite.png").read_bytes())
            self.assertEqual(header[2], depth)
            self.assertEqual(actual, expected)
            scale = 255 if depth == 8 else 65535
            outputs_by_depth[depth] = [int.from_bytes(actual[i:i + depth // 8], "big") / scale
                                       for i in range(0, len(actual), depth // 8)]

        rounding_bound = 0.5 / 255 + 0.5 / 65535
        for eight_bit, sixteen_bit in zip(outputs_by_depth[8], outputs_by_depth[16]):
            self.assertLessEqual(abs(eight_bit - sixteen_bit), rounding_bound + 1e-12)

    def test_sbit_is_not_color_identity_and_is_omitted_from_derived_png_at_native_depth(self):
        for depth in (8, 16):
            with self.subTest(depth=depth):
                scale = 1 << depth
                base_chunks = ((b"sRGB", b"\x00"), (b"sBIT", bytes((5, 6, 7, 8) if depth == 8 else (9, 10, 11, 12))))
                top_chunks = ((b"sRGB", b"\x00"), (b"sBIT", bytes((8, 7, 6, 5) if depth == 8 else (12, 11, 10, 9))))
                base, base_info = self.layer(f"sbit-base-{depth}", "base", 1, 1,
                                             self.rgba_samples([(100, 120, 140, scale - 1)], depth), depth=depth, chunks=base_chunks)
                top, top_info = self.layer(f"sbit-top-{depth}", "top", 1, 1,
                                           self.rgba_samples([(200, 80, 30, scale // 2)], depth), depth=depth, chunks=top_chunks)
                layer_ref, inputs = self.layer_set([(base, base_info), (top, top_info)], 1, 1)
                expected = source_over_oracle(inputs, 1, 1, depth)

                self.run_composite(layer_ref, f"out/sbit-{depth}")

                header, actual, metadata = read_filter0((self.root / f"out/sbit-{depth}/reference-composite.png").read_bytes())
                self.assertEqual(header[2], depth)
                self.assertEqual(actual, expected)
                self.assertIn((b"sRGB", b"\x00"), metadata)
                self.assertNotIn(b"sBIT", [name for name, _ in metadata])

    def test_translation_and_channel_permutation_metamorphic_controls(self):
        base_pixels = [(11, 37, 83, 255), (19, 71, 101, 255)]
        top_pixels = [(201, 91, 41, 119), (131, 211, 17, 187)]
        base, base_info = self.layer("metamorphic-base", "base", 2, 1, self.rgba_samples(base_pixels))
        top, top_info = self.layer("metamorphic-top", "top", 2, 1, self.rgba_samples(top_pixels))
        first_set, _ = self.layer_set([(base, base_info), (top, top_info)], 2, 1)
        self.run_composite(first_set, "out/metamorphic-first")
        _, first_samples, _ = read_filter0((self.root / "out/metamorphic-first/reference-composite.png").read_bytes())

        shifted_base, shifted_base_info = self.layer("metamorphic-shift-base", "base", 2, 1, self.rgba_samples(base_pixels), offset=(1, 0))
        shifted_top, shifted_top_info = self.layer("metamorphic-shift-top", "top", 2, 1, self.rgba_samples(top_pixels), offset=(1, 0))
        shifted_set, _ = self.layer_set([(shifted_base, shifted_base_info), (shifted_top, shifted_top_info)], 3, 1)
        self.run_composite(shifted_set, "out/metamorphic-shifted")
        _, shifted_samples, _ = read_filter0((self.root / "out/metamorphic-shifted/reference-composite.png").read_bytes())
        self.assertEqual(shifted_samples[:4], bytes(4))
        self.assertEqual(shifted_samples[4:], first_samples)

        permutation = (2, 0, 1)
        permuted_layers = []
        for source_layer, info, pixels, name in ((base, base_info, base_pixels, "perm-base"), (top, top_info, top_pixels, "perm-top")):
            permuted = [(pixel[permutation[0]], pixel[permutation[1]], pixel[permutation[2]], pixel[3]) for pixel in pixels]
            layer, layer_info = self.layer(name, info["object_id"], 2, 1, self.rgba_samples(permuted))
            permuted_layers.append((layer, layer_info))
        permuted_set, _ = self.layer_set(permuted_layers, 2, 1)
        self.run_composite(permuted_set, "out/metamorphic-permuted")
        _, permuted_samples, _ = read_filter0((self.root / "out/metamorphic-permuted/reference-composite.png").read_bytes())
        expected_permutation = b"".join(bytes((pixel[2], pixel[0], pixel[1], pixel[3])) for pixel in (tuple(first_samples[i:i + 4]) for i in range(0, len(first_samples), 4)))
        self.assertEqual(permuted_samples, expected_permutation)

    def test_encoded_8bit_exact_fraction_oracle_trns_offsets_order_and_hidden_rgb(self):
        width, height = 3, 2
        base_pixels = [(250, 10, 20), (80, 90, 100), (2, 3, 4), (2, 3, 4), (7, 9, 11), (90, 80, 70)]
        base = b"".join(bytes(pixel) for pixel in base_pixels)
        bottom, bottom_ref = self.layer("base", "base", width, height, base, color_type=2, transparency=(2, 3, 4))
        top_pixels = [(0, 180, 20, 128), (200, 20, 20, 0), (20, 30, 240, 255), (80, 70, 60, 64), (90, 10, 20, 0), (1, 2, 3, 255)]
        top = self.rgba_samples(top_pixels)
        top_layer, top_ref = self.layer("accent", "accent", 3, 2, top, offset=(1, 0))
        layer_ref, inputs = self.layer_set([(bottom, bottom_ref), (top_layer, top_ref)], width, height)
        expected = source_over_oracle(inputs, width, height, 8)
        before = {relative: sha256_bytes((self.root / relative).read_bytes()) for relative in ("inputs/base.png", "inputs/accent.png")}

        result = self.run_composite(layer_ref)

        self.assertEqual(result["status"], "succeeded")
        _, actual, metadata = read_filter0((self.root / "out/composite/reference-composite.png").read_bytes())
        self.assertEqual(actual, expected)
        self.assertIn((b"sRGB", b"\x00"), metadata)
        self.assertNotIn(b"tRNS", [name for name, _ in metadata])
        self.assertEqual(actual[(3 * 4):(4 * 4)], bytes((0, 0, 0, 0)))
        self.assertEqual(before["inputs/base.png"], sha256_bytes((self.root / "inputs/base.png").read_bytes()))
        self.assertEqual(before["inputs/accent.png"], sha256_bytes((self.root / "inputs/accent.png").read_bytes()))

    def test_encoded_16bit_exact_fraction_oracle_preserves_native_depth(self):
        width, height = 2, 1
        bottom_values = [(65535, 1000, 40000, 65535), (12345, 50000, 2, 32768)]
        top_values = [(4, 64000, 32000, 32768), (65535, 0, 60000, 16384)]
        bottom, bottom_ref = self.layer("base16", "base", width, height, self.rgba_samples(bottom_values, 16), depth=16)
        top, top_ref = self.layer("top16", "top", width, height, self.rgba_samples(top_values, 16), depth=16)
        layer_ref, inputs = self.layer_set([(bottom, bottom_ref), (top, top_ref)], width, height)
        expected = source_over_oracle(inputs, width, height, 16)

        result = self.run_composite(layer_ref)

        header, actual, _ = read_filter0((self.root / "out/composite/reference-composite.png").read_bytes())
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(header[2:4], (16, 6))
        self.assertEqual(actual, expected)

    def test_linear_srgb_independent_oracle_within_provisional_code_tolerance(self):
        width, height = 3, 1
        bottom_values = [(20, 40, 200, 255), (240, 100, 10, 192), (0, 0, 0, 0)]
        top_values = [(250, 80, 20, 128), (10, 220, 240, 96), (40, 60, 80, 128)]
        bottom, bottom_ref = self.layer("linear-base", "base", width, height, self.rgba_samples(bottom_values))
        top, top_ref = self.layer("linear-top", "top", width, height, self.rgba_samples(top_values))
        layer_ref, inputs = self.layer_set([(bottom, bottom_ref), (top, top_ref)], width, height, space="linear-srgb")
        expected = linear_srgb_oracle(inputs, width, height, 8)

        result = self.run_composite(layer_ref)

        header, actual, _ = read_filter0((self.root / "out/composite/reference-composite.png").read_bytes())
        self.assertEqual(result["status"], "succeeded")
        deltas = [abs(a - b) for a, b in zip(actual, expected)]
        self.assertLessEqual(max(deltas), 1)
        self.assertEqual(header[2:4], (8, 6))

    def test_linear_srgb_16bit_independent_oracle_within_provisional_code_tolerance(self):
        width, height = 2, 1
        bottom_values = [(3000, 18000, 60000, 65535), (65000, 14000, 2000, 32768)]
        top_values = [(62000, 4000, 29000, 32768), (4000, 54000, 65535, 16384)]
        bottom, bottom_ref = self.layer("linear16-base", "base", width, height, self.rgba_samples(bottom_values, 16), depth=16)
        top, top_ref = self.layer("linear16-top", "top", width, height, self.rgba_samples(top_values, 16), depth=16)
        layer_ref, inputs = self.layer_set([(bottom, bottom_ref), (top, top_ref)], width, height, space="linear-srgb")
        expected = linear_srgb_oracle(inputs, width, height, 16)

        result = self.run_composite(layer_ref)

        header, actual, _ = read_filter0((self.root / "out/composite/reference-composite.png").read_bytes())
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(header[2:4], (16, 6))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(actual, expected)), 4)

    def test_unknown_space_is_explicitly_unavailable_without_output(self):
        pixels = [(30, 40, 50, 255)]
        layer, layer_info = self.layer("unknown", "unknown", 1, 1, self.rgba_samples(pixels), chunks=())
        layer_ref, _ = self.layer_set([(layer, layer_info)], 1, 1, space="unknown", authority="unknown")

        result = self.run_composite(layer_ref)

        self.assertEqual(result["status"], "unavailable")
        self.assertFalse((self.root / "out/composite").exists())

    def test_linear_srgb_rejects_untagged_inputs(self):
        layer, info = self.layer("untagged", "object", 1, 1, self.rgba_samples([(1, 2, 3, 255)]), chunks=())
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1, space="linear-srgb")
        with self.assertRaises(StudioError) as caught:
            self.run_composite(layer_ref)
        self.assertEqual(caught.exception.code, "profile-unknown")
        self.assertFalse((self.root / "out/composite").exists())

    def test_mismatched_encoded_color_identity_fails_before_publication(self):
        first, first_info = self.layer("s1", "a", 1, 1, self.rgba_samples([(1, 2, 3, 255)]), chunks=((b"sRGB", b"\x00"),))
        second, second_info = self.layer("s2", "b", 1, 1, self.rgba_samples([(1, 2, 3, 255)]), chunks=((b"sRGB", b"\x01"),))
        layer_ref, _ = self.layer_set([(first, first_info), (second, second_info)], 1, 1)
        with self.assertRaises(StudioError) as caught:
            self.run_composite(layer_ref)
        self.assertEqual(caught.exception.code, "profile-incompatible")
        self.assertFalse((self.root / "out/composite").exists())

    def test_contradictory_srgb_metadata_is_rejected(self):
        chunks = ((b"sRGB", b"\x00"), (b"gAMA", struct.pack(">I", 100000)))
        layer, info = self.layer("contradictory", "contradictory", 1, 1, self.rgba_samples([(1, 2, 3, 255)]), chunks=chunks)
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1)
        with self.assertRaises(StudioError) as caught:
            self.run_composite(layer_ref)
        self.assertEqual(caught.exception.code, "profile-incompatible")
        self.assertFalse((self.root / "out/composite").exists())

    def test_rgb_icc_identity_is_retained_but_non_rgb_profile_is_rejected(self):
        icc = (self.icc_chunk(),)
        layer, info = self.layer("icc-rgb", "icc-rgb", 1, 1, self.rgba_samples([(7, 8, 9, 255)]), chunks=icc)
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1)
        result = self.run_composite(layer_ref)
        _, _, metadata = read_filter0((self.root / "out/composite/reference-composite.png").read_bytes())
        self.assertEqual(result["status"], "succeeded")
        self.assertIn(b"iCCP", [name for name, _ in metadata])

        bad_profile = self.layer("icc-cmyk", "icc-cmyk", 1, 1, self.rgba_samples([(7, 8, 9, 255)]), chunks=(self.icc_chunk(b"CMYK"),))[0]
        bad_set = {"schema": "ios-icon-studio-layer-set-1.0", "canvas": {"width": 1, "height": 1}, "compositing_space": "encoded", "space_authority": "user-confirmed", "layers": [bad_profile]}
        bad_layer_ref = write_json(self.root, "inputs/cmyk-layer-set.json", bad_set)
        with self.assertRaises(StudioError) as caught:
            self.run_composite(bad_layer_ref, "out/cmyk")
        self.assertEqual(caught.exception.code, "unsupported-profile")
        self.assertFalse((self.root / "out/cmyk").exists())

    def test_unsafe_output_and_existing_destination_are_no_clobber(self):
        layer, info = self.layer("one", "one", 1, 1, self.rgba_samples([(9, 8, 7, 255)]))
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1)
        with self.assertRaises(StudioError):
            self.run_composite(layer_ref, "../outside")
        destination = self.root / "out/existing"
        destination.mkdir()
        marker = destination / "retain.txt"
        marker.write_text("preserve", encoding="utf-8")
        with self.assertRaises(StudioError) as caught:
            self.run_composite(layer_ref, "out/existing")
        self.assertEqual(caught.exception.code, "destination-exists")
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserve")

    def test_repeated_composite_outputs_are_byte_identical(self):
        layer, info = self.layer("repeat", "repeat", 2, 1, self.rgba_samples([(20, 30, 40, 127), (0, 0, 0, 0)]))
        layer_ref, _ = self.layer_set([(layer, info)], 2, 1)
        self.run_composite(layer_ref, "out/first")
        first = (self.root / "out/first/reference-composite.png").read_bytes()
        self.run_composite(layer_ref, "out/second")
        second = (self.root / "out/second/reference-composite.png").read_bytes()
        self.assertEqual(first, second)


class LayerAuditTests(FixtureCase):
    def test_audit_components_hole_and_detached_feature_are_located(self):
        width, height = 6, 5
        alpha = [
            0, 0, 0, 0, 0, 0,
            0, 128, 255, 255, 0, 0,
            0, 255, 0, 255, 0, 0,
            0, 255, 255, 255, 0, 0,
            0, 0, 0, 0, 0, 128,
        ]
        pixels = [(40, 80, 120, value) for value in alpha]
        rgba = self.rgba_samples(pixels)
        layer, info = self.layer("ring-and-dot", "emblem", width, height, rgba)
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        composite = source_over_oracle(inputs, width, height, 8)
        expected_source_pixels = [tuple(composite[i:i + 4]) for i in range(0, len(composite), 4)]
        source_ref = self.write_source("inputs/source.png", expected_source_pixels, width, height)
        support = self.mask("inputs/support.png", width, height, [255 if value else 0 for value in alpha])
        hole = [0] * (width * height)
        hole[2 * width + 2] = 255
        hole_ref = self.mask("inputs/hole.png", width, height, hole)
        dot = [0] * (width * height)
        dot[-1] = 255
        dot_ref = self.mask("inputs/dot.png", width, height, dot)
        obj = self.object_spec("emblem", alpha_class="mixed", support=support,
                               components={"min": 2, "max": 2}, holes={"min": 1, "max": 1},
                               features=[{"id": "center-hole", "kind": "hole", "mask": hole_ref},
                                         {"id": "detached-dot", "kind": "detached-component", "mask": dot_ref}])
        object_ref, _ = self.object_map(source_ref, width, height, [obj])

        result = self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(report["objects"][0]["expected_components_match"], True)
        self.assertEqual(report["objects"][0]["expected_holes_match"], True)
        features = {item["id"]: item for item in report["objects"][0]["expected_features"]}
        self.assertTrue(features["center-hole"]["matches"])
        self.assertTrue(features["detached-dot"]["matches"])
        self.assertEqual(report["layer_facts"][0]["hidden_rgb_nonzero_pixels"], alpha.count(0))
        self.assertEqual(report["source_comparison"]["different_pixels"], 0)
        self.assertEqual(report["semantic_assessment"]["owner_visual_acceptance"], "not-evaluated")
        self.assertEqual(report["semantic_assessment"]["native_assembly_or_compile_gate"], "not-evaluated")

        exterior = [0] * (width * height)
        exterior[0] = 255
        exterior_ref = self.mask("inputs/exterior-transparent.png", width, height, exterior)
        exterior_obj = self.object_spec("emblem", alpha_class="mixed",
                                        features=[{"id": "exterior", "kind": "hole", "mask": exterior_ref}])
        exterior_map, _ = self.object_map(source_ref, width, height, [exterior_obj])
        self.run_audit(exterior_map, layer_ref, "out/audit-exterior-feature")
        exterior_report = self.report("out/audit-exterior-feature")
        self.assertFalse(exterior_report["objects"][0]["expected_features"][0]["matches"])

        filled_alpha = list(alpha)
        filled_alpha[2 * width + 2] = 255
        filled_layer, filled_info = self.layer("filled-ring", "emblem", width, height,
                                               self.rgba_samples([(40, 80, 120, value) for value in filled_alpha]))
        filled_layer_ref, filled_inputs = self.layer_set([(filled_layer, filled_info)], width, height)
        filled_output = source_over_oracle(filled_inputs, width, height, 8)
        filled_source_pixels = [tuple(filled_output[i:i + 4]) for i in range(0, len(filled_output), 4)]
        filled_source_ref = self.write_source("inputs/filled-source.png", filled_source_pixels, width, height)
        filled_obj = self.object_spec("emblem", alpha_class="mixed",
                                     features=[{"id": "filled-center", "kind": "hole", "mask": hole_ref}])
        filled_map, _ = self.object_map(filled_source_ref, width, height, [filled_obj])
        self.run_audit(filled_map, filled_layer_ref, "out/audit-filled-feature")
        filled_report = self.report("out/audit-filled-feature")
        self.assertFalse(filled_report["objects"][0]["expected_features"][0]["matches"])

    def test_wrong_support_map_is_not_a_pass_and_mismatch_mask_is_written(self):
        width, height = 2, 1
        layer, info = self.layer("body", "body", width, height, self.rgba_samples([(1, 2, 3, 255), (4, 5, 6, 255)]))
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        source_ref = self.write_source("inputs/source.png", [(1, 2, 3, 255), (4, 5, 6, 255)], width, height)
        support = self.mask("inputs/support.png", width, height, [255, 0])
        object_ref, _ = self.object_map(source_ref, width, height, [self.object_spec("body", support=support)])

        result = self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(report["ownership_mismatch_pixels"], 1)
        self.assertEqual(report["semantic_assessment"]["constraint_consistency"], "declared-constraint-mismatch")
        self.assertTrue((self.root / "out/audit/ownership-mismatch.png").is_file())

        header, samples, _ = read_filter0((self.root / "out/audit/ownership-mismatch.png").read_bytes())
        self.assertEqual(header[:4], (width, height, 8, 2))
        self.assertEqual(samples, bytes((0, 0, 0, 255, 255, 255)))

    def test_seam_mask_samples_match_independent_expected_values(self):
        width, height = 3, 1
        a_pixels = [(20, 30, 40, 255), (20, 30, 40, 128), (20, 30, 40, 0)]
        b_pixels = [(0, 0, 0, 0), (80, 90, 100, 128), (80, 90, 100, 255)]
        a, a_info = self.layer("mask-seam-left", "left", width, height, self.rgba_samples(a_pixels))
        b, b_info = self.layer("mask-seam-right", "right", width, height, self.rgba_samples(b_pixels))
        layer_ref, inputs = self.layer_set([(a, a_info), (b, b_info)], width, height)
        expected = source_over_oracle(inputs, width, height, 8)
        source = self.write_source("inputs/mask-seam-source.png", [tuple(expected[i:i + 4]) for i in range(0, len(expected), 4)], width, height)
        a_support = self.mask("inputs/mask-seam-a.png", width, height, [255, 255, 0])
        b_support = self.mask("inputs/mask-seam-b.png", width, height, [0, 255, 255])
        objects = [self.object_spec("left", alpha_class="antialiased-opaque", support=a_support, union="union"),
                   self.object_spec("right", alpha_class="antialiased-opaque", occludes=["left"], support=b_support, union="union")]
        object_ref, _ = self.object_map(source, width, height, objects)

        self.run_audit(object_ref, layer_ref)

        header, samples, _ = read_filter0((self.root / "out/audit/seam-transmission.png").read_bytes())
        self.assertEqual(header[:4], (width, height, 8, 2))
        self.assertEqual(samples, bytes((0, 0, 0, 63, 63, 63, 0, 0, 0)))

    def test_reference_difference_mask_has_expected_0_1_3_bitfield_values(self):
        width, height = 3, 1
        layer, info = self.layer("difference-mask-layer", "object", width, height,
                                 self.rgba_samples([(10, 20, 30, 255), (40, 50, 60, 255), (70, 80, 90, 255)]))
        layer_ref, _ = self.layer_set([(layer, info)], width, height)
        source = self.write_source("inputs/difference-mask-source.png",
                                   [(10, 20, 30, 255), (41, 50, 60, 255), (72, 80, 90, 255)], width, height)
        object_ref, _ = self.object_map(source, width, height, [self.object_spec("object")], comparison_delta=1)

        self.run_audit(object_ref, layer_ref)

        header, samples, _ = read_filter0((self.root / "out/audit/reference-difference.png").read_bytes())
        self.assertEqual(header[:4], (width, height, 8, 2))
        self.assertEqual(samples, bytes((0, 0, 0, 1, 1, 1, 3, 3, 3)))

    def test_independent_reader_checks_every_emitted_audit_png(self):
        width, height = 2, 1
        pixels = [(10, 20, 30, 255), (40, 50, 60, 255)]
        layer, info = self.layer("independent-readback", "body", width, height, self.rgba_samples(pixels))
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        expected = source_over_oracle(inputs, width, height, 8)
        source = self.write_source("inputs/readback-source.png", [tuple(expected[i:i + 4]) for i in range(0, len(expected), 4)], width, height)
        support = self.mask("inputs/readback-support.png", width, height, [255, 0])
        object_ref, _ = self.object_map(source, width, height, [self.object_spec("body", support=support)])

        self.run_audit(object_ref, layer_ref)

        report = self.report("out/audit")
        for output in report["diagnostic_outputs"]:
            header, samples, _ = read_filter0((self.root / "out/audit" / output["path"]).read_bytes())
            self.assertEqual(header[:4], (width, height, 8, 6 if output["path"] == "reference-composite.png" else 2))
            self.assertEqual(len(samples), width * height * (4 if header[3] == 6 else 3))

    def test_asymmetric_intrinsic_source_and_canvas_extents_are_accounted(self):
        layer, info = self.layer("asymmetric-layer", "body", 2, 1,
                                 self.rgba_samples([(10, 20, 30, 255), (40, 50, 60, 255)]))
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1)
        source = self.write_source("inputs/asymmetric-source.png", [(10, 20, 30, 255)] * 3, 3, 1)
        object_ref, _ = self.object_map(source, 1, 1, [self.object_spec("body")])

        self.run_audit(object_ref, layer_ref)

        report = self.report("out/audit")
        self.assertEqual(report["source_comparison"]["scope"], "overlap-only")
        self.assertEqual(report["source_comparison"]["uncompared_source_pixels"], 2)
        self.assertEqual(report["resource_bounds"]["work_units"], 40)
        self.assertGreater(report["resource_bounds"]["aggregate_input_bytes"], 0)
        self.assertLessEqual(report["resource_bounds"]["estimated_peak_buffer_bytes"], report["resource_bounds"]["maximum_estimated_peak_buffer_bytes"])

    def test_mask_dimensions_are_rejected_from_ihdr_before_decoding(self):
        wrong_size = self.mask("inputs/wrong-sized-mask.png", 2, 1, [0, 255])
        with mock.patch.object(layer_ops, "decode_png", side_effect=AssertionError("decoder should not run")):
            with self.assertRaises(StudioError) as caught:
                layer_ops._mask(self.root, wrong_size, "wrong-sized mask", 1, 1, 10**12, 1024, 1024)
        self.assertEqual(caught.exception.code, "invalid-mask")

    def test_memory_and_input_budgets_fail_before_publication(self):
        layer, info = self.layer("bounded-input", "body", 1, 1, self.rgba_samples([(1, 2, 3, 255)]))
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1)
        with mock.patch.object(layer_ops, "MAX_AGGREGATE_INPUT_BYTES", 1):
            with self.assertRaises(StudioError) as caught:
                self.run_composite(layer_ref, "out/input-overage")
        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertFalse((self.root / "out/input-overage").exists())

        source = self.write_source("inputs/bounded-source.png", [(1, 2, 3, 255)], 1, 1)
        object_ref, _ = self.object_map(source, 1, 1, [self.object_spec("body")])
        with mock.patch.object(layer_ops, "MAX_WORKING_BYTES", 12 * 1024 * 1024):
            with self.assertRaises(StudioError) as caught:
                self.run_audit(object_ref, layer_ref, "out/memory-overage")
        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertIn("estimated simultaneous", str(caught.exception))
        self.assertFalse((self.root / "out/memory-overage").exists())

    def test_expired_deadline_prevents_work_and_publication(self):
        layer, info = self.layer("expired", "body", 1, 1, self.rgba_samples([(1, 2, 3, 255)]))
        layer_ref, _ = self.layer_set([(layer, info)], 1, 1)
        with mock.patch.object(layer_ops.time, "monotonic", side_effect=(0.0, 181.0)):
            with self.assertRaises(StudioError) as caught:
                self.run_composite(layer_ref, "out/expired")
        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertFalse((self.root / "out/expired").exists())

        with mock.patch.object(layer_ops.time, "monotonic", return_value=10.0):
            with self.assertRaises(StudioError) as caught:
                layer_ops._publish(self.root, "out/expired-publish", {"result.bin": b"x"}, 9.0)
        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertFalse((self.root / "out/expired-publish").exists())

    def test_alpha_plane_checks_deadline_during_long_scan(self):
        record = {"facts": {"bit_depth": 8, "channels": 4, "width": 1, "height": 64},
                  "samples": bytes((1, 2, 3, 255)) * 64}
        with mock.patch.object(layer_ops.time, "monotonic", side_effect=(0.0, 181.0)):
            with self.assertRaises(StudioError) as caught:
                layer_ops._alpha_plane(record, 1, 64, (0, 0), 180.0)
        self.assertEqual(caught.exception.code, "limit-exceeded")

    def test_alpha_class_uses_intrinsic_samples_while_components_use_placed_canvas(self):
        layer, info = self.layer("small-opaque", "small-opaque", 1, 1, self.rgba_samples([(12, 34, 56, 255)]), offset=(1, 0))
        layer_ref, inputs = self.layer_set([(layer, info)], 3, 1)
        expected = source_over_oracle(inputs, 3, 1, 8)
        source_pixels = [tuple(expected[index:index + 4]) for index in range(0, len(expected), 4)]
        source_ref = self.write_source("inputs/source.png", source_pixels, 3, 1)
        object_ref, _ = self.object_map(source_ref, 3, 1, [self.object_spec("small-opaque", alpha_class="opaque")])

        self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        self.assertTrue(report["objects"][0]["alpha_class_conformance"])
        self.assertEqual(report["objects"][0]["observed_alpha"]["opaque_pixels"], 1)
        self.assertEqual(report["layer_facts"][0]["alpha"]["transparent_pixels"], 0)
        self.assertEqual(report["layer_facts"][0]["canvas_alpha"]["transparent_pixels"], 2)
        self.assertEqual(len(report["objects"][0]["components"]["alpha-positive"]), 1)

    def test_opaque_union_seam_transmission_is_diagnostic_not_acceptance(self):
        width, height = 3, 1
        a_pixels = [(20, 30, 40, 255), (20, 30, 40, 128), (20, 30, 40, 0)]
        b_pixels = [(0, 0, 0, 0), (80, 90, 100, 128), (80, 90, 100, 255)]
        a, a_info = self.layer("left", "left", width, height, self.rgba_samples(a_pixels))
        b, b_info = self.layer("right", "right", width, height, self.rgba_samples(b_pixels))
        layer_ref, inputs = self.layer_set([(a, a_info), (b, b_info)], width, height)
        expected = source_over_oracle(inputs, width, height, 8)
        source_pixels = [tuple(expected[i:i + 4]) for i in range(0, len(expected), 4)]
        source_ref = self.write_source("inputs/source.png", source_pixels, width, height)
        a_support = self.mask("inputs/left-mask.png", width, height, [255, 255, 0])
        b_support = self.mask("inputs/right-mask.png", width, height, [0, 255, 255])
        objects = [self.object_spec("left", alpha_class="antialiased-opaque", support=a_support, union="closed-body"),
                   self.object_spec("right", alpha_class="antialiased-opaque", occludes=["left"], support=b_support, union="closed-body")]
        object_ref, _ = self.object_map(source_ref, width, height, objects)

        self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        seam = report["opaque_union_seams"][0]
        self.assertEqual(seam["status"], "measured")
        self.assertEqual(seam["declared_union_pixels"], 3)
        self.assertEqual(seam["nonzero_transmission_pixels"], 1)
        self.assertAlmostEqual(seam["maximum_transmission"], (127 / 255) ** 2, places=3)
        self.assertTrue(seam["diagnostic_only"])
        self.assertEqual(seam["semantic_gate_effect"], "none")

    def test_seam_transmission_includes_actual_underlap_outside_member_support(self):
        width, height = 3, 1
        a_pixels = [(20, 30, 40, 255), (20, 30, 40, 128), (20, 30, 40, 128)]
        b_pixels = [(0, 0, 0, 0), (80, 90, 100, 128), (80, 90, 100, 255)]
        a, a_info = self.layer("underlap-left", "underlap-left", width, height, self.rgba_samples(a_pixels))
        b, b_info = self.layer("underlap-right", "underlap-right", width, height, self.rgba_samples(b_pixels))
        layer_ref, inputs = self.layer_set([(a, a_info), (b, b_info)], width, height)
        expected = source_over_oracle(inputs, width, height, 8)
        source_pixels = [sample_tuple(expected, index, 8, 6) for index in range(0, len(expected), 4)]
        source = self.write_source("inputs/underlap-source.png", source_pixels, width, height)
        a_support = self.mask("inputs/underlap-a-support.png", width, height, [255, 0, 0])
        b_support = self.mask("inputs/underlap-b-support.png", width, height, [0, 255, 255])
        objects = [self.object_spec("underlap-left", alpha_class="antialiased-opaque", support=a_support, union="body"),
                   self.object_spec("underlap-right", alpha_class="antialiased-opaque", support=b_support, union="body", occludes=["underlap-left"])]
        object_ref, _ = self.object_map(source, width, height, objects)

        self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        seam = report["opaque_union_seams"][0]
        self.assertAlmostEqual(seam["maximum_transmission"], (127 / 255) ** 2, places=3)
        self.assertEqual(seam["support_mismatch_pixels"], 2)
        self.assertIn("every group member", seam["transmission_scope"])
        self.assertTrue(seam["diagnostic_only"])

    def test_contamination_projection_is_advisory_and_does_not_gate(self):
        width, height = 3, 1
        pixels = [(100, 100, 100, 0), (150, 100, 100, 128), (200, 100, 100, 255)]
        layer, info = self.layer("fade-layer", "fade-object", width, height, self.rgba_samples(pixels))
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        source_ref = self.write_source("inputs/source.png", pixels, width, height)
        object_spec = self.object_spec("fade-object", alpha_class="fade")
        object_spec["contamination_reference"] = {"foreground_rgb": [100, 100, 100], "background_rgb": [200, 100, 100]}
        object_ref, _ = self.object_map(source_ref, width, height, [object_spec])

        self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        advisory = report["objects"][0]["contamination_advisory"]
        self.assertEqual(advisory["status"], "measured-advisory")
        self.assertEqual(advisory["sample_count"], 1)
        self.assertAlmostEqual(advisory["mean_beta"], 0.5)
        self.assertEqual(advisory["decision_effect"], "none")
        self.assertTrue(report["objects"][0]["alpha_class_conformance"])
        self.assertEqual(report["semantic_assessment"]["constraint_consistency"], "consistent-with-user-confirmed-declarations")

    def test_contamination_samples_are_object_local_for_8_and_16bit_in_both_layer_orders(self):
        for depth in (8, 16):
            scale = 1 if depth == 8 else 257
            for reverse in (False, True):
                with self.subTest(depth=depth, reverse=reverse):
                    object_pixels = [(150 * scale, 100 * scale, 100 * scale, 128 * scale),
                                     (125 * scale, 100 * scale, 100 * scale, 64 * scale),
                                     (175 * scale, 100 * scale, 100 * scale, 128 * scale)]
                    other_pixels = [(240 * scale, 5 * scale, 7 * scale, 255 * scale)]
                    object_layer, object_info = self.layer(
                        f"contaminated-{depth}-{reverse}", f"object-{depth}-{reverse}", 3, 1,
                        self.rgba_samples(object_pixels, depth), depth=depth)
                    other_layer, other_info = self.layer(
                        f"other-{depth}-{reverse}", f"other-object-{depth}-{reverse}", 1, 1,
                        self.rgba_samples(other_pixels, depth), depth=depth, offset=(1, 0))
                    layers = [(other_layer, other_info), (object_layer, object_info)] if reverse else [(object_layer, object_info), (other_layer, other_info)]
                    layer_ref, inputs = self.layer_set(layers, 3, 1)
                    expected = source_over_oracle(inputs, 3, 1, depth)
                    source_pixels = [sample_tuple(expected, index, depth, 6) for index in range(0, len(expected), 4 * (depth // 8))]
                    source = self.write_source(f"inputs/source-{depth}-{reverse}.png", source_pixels, 3, 1, depth=depth)
                    object_spec = self.object_spec(f"object-{depth}-{reverse}", alpha_class="fade")
                    object_spec["contamination_reference"] = {
                        "foreground_rgb": [100 * scale] * 3,
                        "background_rgb": [200 * scale, 100 * scale, 100 * scale]}
                    other_spec = self.object_spec(f"other-object-{depth}-{reverse}", alpha_class="opaque")
                    object_ref, _ = self.object_map(source, 3, 1, [other_spec, object_spec])

                    self.run_audit(object_ref, layer_ref, f"out/audit-{depth}-{reverse}")
                    report = self.report(f"out/audit-{depth}-{reverse}")
                    advisory = next(item for item in report["objects"] if item["id"] == object_spec["id"])["contamination_advisory"]
                    self.assertEqual(advisory["sample_count"], 3)
                    self.assertAlmostEqual(advisory["mean_beta"], 0.5)
                    self.assertAlmostEqual(advisory["maximum_beta"], 0.75)

    def test_feature_named_support_does_not_replace_support_ownership_mask(self):
        width, height = 4, 1
        alpha = [(20, 30, 40, 255), (50, 60, 70, 128), (80, 90, 100, 0), (110, 120, 130, 255)]
        layer, info = self.layer("colliding-mask-keys", "emblem", width, height, self.rgba_samples(alpha))
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        expected = source_over_oracle(inputs, width, height, 8)
        source_pixels = [sample_tuple(expected, index, 8, 6) for index in range(0, len(expected), 4)]
        source = self.write_source("inputs/collision-source.png", source_pixels, width, height)
        support = self.mask("inputs/collision-support.png", width, height, [255, 255, 0, 255])
        feature = self.mask("inputs/collision-feature.png", width, height, [0, 0, 0, 255])
        obj = self.object_spec("emblem", alpha_class="mixed", support=support,
                               features=[{"id": "support", "kind": "detached-component", "mask": feature}])
        object_ref, _ = self.object_map(source, width, height, [obj])

        self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        self.assertEqual(report["objects"][0]["support_ownership"]["matches"], True)
        self.assertEqual(report["objects"][0]["expected_features"][0]["matches"], True)
        self.assertEqual(report["ownership_mismatch_pixels"], 0)

    def test_space_and_object_authority_are_both_preserved_and_mismatch_is_independent(self):
        layer, info = self.layer("authority-layer", "body", 1, 1, self.rgba_samples([(10, 20, 30, 255)]))
        source = self.write_source("inputs/authority-source.png", [(10, 20, 30, 255)], 1, 1)
        cases = (("user-confirmed", "agent-proposed", "contains-agent-proposed"),
                 ("agent-proposed", "user-confirmed", "contains-agent-proposed"),
                 ("user-confirmed", "unknown", "contains-unknown"))
        for index, (space_authority, object_authority, expected_authority) in enumerate(cases):
            with self.subTest(space_authority=space_authority, object_authority=object_authority):
                layer_ref, _ = self.layer_set([(layer, info)], 1, 1, authority=space_authority)
                obj = self.object_spec("body", authority=object_authority)
                object_ref, _ = self.object_map(source, 1, 1, [obj])
                directory = f"out/authority-{index}"

                self.run_audit(object_ref, layer_ref, directory)
                report = self.report(directory)

                self.assertEqual(report["semantic_assessment"]["authority_state"], expected_authority)
                self.assertNotEqual(report["semantic_assessment"]["constraint_consistency"], "consistent-with-user-confirmed-declarations")
                self.assertEqual(report["semantic_assessment"]["observed_constraint_state"], "no-mismatch-observed")

        layer_ref, _ = self.layer_set([(layer, info)], 1, 1, authority="user-confirmed")
        proposed = self.object_spec("body", authority="agent-proposed")
        mismatching_source = self.write_source("inputs/authority-mismatch.png", [(11, 20, 30, 255)], 1, 1)
        object_ref, _ = self.object_map(mismatching_source, 1, 1, [proposed], comparison_delta=0)
        self.run_audit(object_ref, layer_ref, "out/authority-mismatch")
        report = self.report("out/authority-mismatch")
        self.assertEqual(report["semantic_assessment"]["authority_state"], "contains-agent-proposed")
        self.assertEqual(report["semantic_assessment"]["observed_constraint_state"], "observed-mismatch")
        self.assertEqual(report["semantic_assessment"]["constraint_consistency"], "declared-constraint-mismatch")

    def test_partial_registration_reports_canvas_source_and_protected_coverage(self):
        width, height = 3, 1
        pixels = [(10, 20, 30, 255)] * width
        layer, info = self.layer("partial-registration", "body", width, height, self.rgba_samples(pixels))
        layer_ref, _ = self.layer_set([(layer, info)], width, height)
        source = self.write_source("inputs/partial-source.png", [(11, 20, 30, 255), (10, 20, 30, 255)], 2, 1)
        canvas_mask = self.mask("inputs/canvas-protected.png", width, height, [255, 0, 255])
        source_mask = self.mask("inputs/source-protected.png", 2, 1, [0, 255])
        empty_mask = self.mask("inputs/empty-protected.png", width, height, [0, 0, 0])
        protected = [{"id": "canvas-region", "mask": canvas_mask, "coordinate_space": "canvas"},
                     {"id": "source-region", "mask": source_mask, "coordinate_space": "source"},
                     {"id": "empty-region", "mask": empty_mask, "coordinate_space": "canvas"}]
        obj = self.object_spec("body")
        object_ref, _ = self.object_map(source, width, height, [obj], comparison_delta=1, protected=protected)

        self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")
        comparison = report["source_comparison"]
        regions = {item["id"]: item for item in report["protected_regions"]}
        self.assertEqual(comparison["scope"], "overlap-only")
        self.assertEqual(comparison["uncompared_source_pixels"], 0)
        self.assertEqual(comparison["uncompared_canvas_pixels"], 1)
        self.assertEqual(comparison["exact_different_pixels"], 1)
        self.assertEqual(comparison["tolerance_exceeding_pixels"], 0)
        self.assertEqual(regions["canvas-region"]["coverage_status"], "partial")
        self.assertEqual(regions["canvas-region"]["exact_different_pixels"], 1)
        self.assertEqual(regions["canvas-region"]["tolerance_exceeding_pixels"], 0)
        self.assertEqual(regions["source-region"]["coverage_status"], "complete")
        self.assertEqual(regions["source-region"]["exact_different_pixels"], 0)
        self.assertEqual(regions["empty-region"]["coverage_status"], "empty-requested-region")
        self.assertEqual(report["semantic_assessment"]["constraint_consistency"], "incomplete-declarations")

    def test_full_protection_is_positive_and_tolerance_metrics_remain_distinct(self):
        width, height = 2, 1
        pixels = [(10, 20, 30, 255), (40, 50, 60, 255)]
        layer, info = self.layer("full-registration", "body", width, height, self.rgba_samples(pixels))
        layer_ref, _ = self.layer_set([(layer, info)], width, height)
        canvas_mask = self.mask("inputs/full-canvas-protected.png", width, height, [255, 255])
        source_mask = self.mask("inputs/full-source-protected.png", width, height, [255, 255])
        protected = [{"id": "canvas-full", "mask": canvas_mask, "coordinate_space": "canvas"},
                     {"id": "source-full", "mask": source_mask, "coordinate_space": "source"}]
        source = self.write_source("inputs/full-source.png", pixels, width, height)
        obj = self.object_spec("body")
        object_ref, _ = self.object_map(source, width, height, [obj], comparison_delta=1, protected=protected)

        self.run_audit(object_ref, layer_ref)
        positive = self.report("out/audit")
        self.assertEqual(positive["source_comparison"]["scope"], "full-canvas")
        self.assertTrue(all(item["coverage_status"] == "complete" for item in positive["protected_regions"]))
        self.assertEqual(positive["semantic_assessment"]["constraint_consistency"], "consistent-with-user-confirmed-declarations")

        tolerant_source = self.write_source("inputs/full-source-deltas.png", [(11, 20, 30, 255), (42, 50, 60, 255)], width, height)
        tolerant_map, _ = self.object_map(tolerant_source, width, height, [obj], comparison_delta=1, protected=protected)
        self.run_audit(tolerant_map, layer_ref, "out/audit-tolerant")
        tolerant = self.report("out/audit-tolerant")
        self.assertEqual(tolerant["source_comparison"]["exact_different_pixels"], 2)
        self.assertEqual(tolerant["source_comparison"]["tolerance_exceeding_pixels"], 1)
        canvas_result = next(item for item in tolerant["protected_regions"] if item["id"] == "canvas-full")
        self.assertEqual(canvas_result["exact_different_pixels"], 2)
        self.assertEqual(canvas_result["tolerance_exceeding_pixels"], 1)

    def test_unknown_space_keeps_coverage_facts_and_marks_model_checks_skipped(self):
        width, height = 2, 1
        layer, info = self.layer("known-pixels", "body", width, height, self.rgba_samples([(5, 6, 7, 255), (8, 9, 10, 255)]), chunks=())
        layer_ref, inputs = self.layer_set([(layer, info)], width, height, space="unknown", authority="unknown")
        source_ref = self.write_source("inputs/source.png", [(5, 6, 7, 255), (8, 9, 10, 255)], width, height, chunks=())
        protected_mask = self.mask("inputs/protected.png", width, height, [0, 255])
        protected = [{"id": "right-edge", "mask": protected_mask, "coordinate_space": "canvas"}]
        obj = self.object_spec("body", authority="unknown")
        object_ref, _ = self.object_map(source_ref, width, height, [obj], comparison_delta=None, registration=(1, 0), protected=protected)
        map_path = self.root / object_ref["path"]
        document = json.loads(map_path.read_text(encoding="utf-8"))
        document["comparison"] = None
        object_ref = write_json(self.root, object_ref["path"], document)

        result = self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        self.assertEqual(result["status"], "partial")
        self.assertEqual(report["source_comparison"]["status"], "skipped")
        self.assertEqual(report["semantic_assessment"]["constraint_consistency"], "incomplete-declarations")
        self.assertFalse(any(item["path"] == "reference-composite.png" for item in report["diagnostic_outputs"]))
        self.assertEqual(report["protected_regions"][0]["comparison_status"], "skipped")
        self.assertEqual(report["protected_regions"][0]["mask_pixels"], 1)
        self.assertEqual(report["protected_regions"][0]["compared_pixels"], 0)

    def test_unknown_space_skips_declared_seam_model(self):
        width, height = 2, 1
        a, a_info = self.layer("unknown-a", "a", width, height, self.rgba_samples([(1, 2, 3, 255)] * 2), chunks=())
        b, b_info = self.layer("unknown-b", "b", width, height, self.rgba_samples([(4, 5, 6, 255)] * 2), chunks=())
        layer_ref, _ = self.layer_set([(a, a_info), (b, b_info)], width, height, space="unknown", authority="unknown")
        source = self.write_source("inputs/source.png", [(0, 0, 0, 255)] * 2, width, height, chunks=())
        support_a = self.mask("inputs/a-support.png", width, height, [255, 255])
        support_b = self.mask("inputs/b-support.png", width, height, [255, 255])
        objects = [self.object_spec("a", authority="unknown", support=support_a, union="union"),
                   self.object_spec("b", authority="unknown", support=support_b, union="union", occludes=["a"])]
        object_ref, object_doc = self.object_map(source, width, height, objects, comparison_delta=None)
        object_doc["comparison"] = None
        object_ref = write_json(self.root, object_ref["path"], object_doc)

        result = self.run_audit(object_ref, layer_ref)
        report = self.report("out/audit")

        self.assertEqual(result["status"], "partial")
        self.assertEqual(report["opaque_union_seams"][0], {"id": "union", "status": "skipped", "reason": "unknown-compositing-space"})
        self.assertEqual(report["source_comparison"]["status"], "skipped")
        self.assertEqual(report["semantic_assessment"]["constraint_consistency"], "incomplete-declarations")

    def test_graph_cycle_hash_mismatch_and_invalid_mask_fail_without_publication(self):
        width, height = 1, 1
        a, a_info = self.layer("a", "a", width, height, self.rgba_samples([(1, 1, 1, 255)]))
        b, b_info = self.layer("b", "b", width, height, self.rgba_samples([(2, 2, 2, 255)]))
        layer_ref, inputs = self.layer_set([(a, a_info), (b, b_info)], width, height)
        source = self.write_source("inputs/source.png", [(2, 2, 2, 255)], width, height)
        cycle = [self.object_spec("a", occludes=["b"]), self.object_spec("b", occludes=["a"])]
        object_ref, _ = self.object_map(source, width, height, cycle)
        with self.assertRaises(StudioError) as caught:
            self.run_audit(object_ref, layer_ref)
        self.assertEqual(caught.exception.code, "unsupported-occlusion-cycle")
        self.assertFalse((self.root / "out/audit").exists())

        broken = dict(layer_ref)
        broken["sha256"] = "0" * 64
        with self.assertRaises(StudioError) as caught:
            self.run_composite(broken)
        self.assertEqual(caught.exception.code, "source-hash-mismatch")
        self.assertFalse((self.root / "out/composite").exists())

        bad_mask = write_bytes(self.root, "inputs/not-mask.png", png_bytes(1, 1, 8, 2, b"\x01\x02\x03"))
        invalid_objects = [self.object_spec("a", support=bad_mask), self.object_spec("b")]
        object_ref, _ = self.object_map(source, width, height, invalid_objects)
        with self.assertRaises(StudioError) as caught:
            self.run_audit(object_ref, layer_ref)
        self.assertEqual(caught.exception.code, "invalid-mask")
        self.assertFalse((self.root / "out/audit").exists())

    def test_registration_requires_integer_translation_and_overlap(self):
        width = height = 1
        layer, info = self.layer("one", "one", 1, 1, self.rgba_samples([(5, 5, 5, 255)]))
        layer_ref, inputs = self.layer_set([(layer, info)], 1, 1)
        source = self.write_source("inputs/source.png", [(5, 5, 5, 255)], 1, 1)
        object_ref, doc = self.object_map(source, 1, 1, [self.object_spec("one")], registration=(2, 0))
        with self.assertRaises(StudioError) as caught:
            self.run_audit(object_ref, layer_ref)
        self.assertEqual(caught.exception.code, "registration-no-overlap")
        doc["registration"]["kind"] = "scale"
        object_ref = write_json(self.root, object_ref["path"], doc)
        with self.assertRaises(StudioError) as caught:
            self.run_audit(object_ref, layer_ref)
        self.assertEqual(caught.exception.code, "unsupported-reference-transform")

    def test_audit_work_bound_rejects_large_candidate_set_before_source_or_output(self):
        width = height = 1024
        pixels = self.rgba_samples([(10, 20, 30, 255)] * (width * height))
        shared = write_bytes(self.root, "inputs/shared.png", png_bytes(width, height, 8, 6, pixels, SRGB))
        layers = []
        objects = []
        for index in range(16):
            layer_id = f"layer-{index}"
            object_id = f"object-{index}"
            layers.append({"id": layer_id, "object_id": object_id, "source": shared, "offset": {"x": 0, "y": 0}, "alpha_semantics": "straight"})
            objects.append(self.object_spec(object_id))
        layer_ref = write_json(self.root, "inputs/layer-set.json", {"schema": "ios-icon-studio-layer-set-1.0", "canvas": {"width": width, "height": height},
            "compositing_space": "encoded", "space_authority": "user-confirmed", "layers": layers})
        object_ref, _ = self.object_map(shared, width, height, objects)

        with self.assertRaises(StudioError) as caught:
            self.run_audit(object_ref, layer_ref)

        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertIn("weighted-pixel", str(caught.exception))
        self.assertFalse((self.root / "out/audit").exists())

    def test_report_component_count_is_aggregate_bounded(self):
        width = height = 129
        pixels = []
        for y in range(height):
            for x in range(width):
                alpha = 255 if x % 3 == 1 and y % 3 == 1 else 0
                pixels.append((2, 3, 4, alpha))
        layer, info = self.layer("many-dots", "many-dots", width, height, self.rgba_samples(pixels))
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        source = self.write_source("inputs/source.png", [(0, 0, 0, 0)] * (width * height), width, height)
        object_ref, _ = self.object_map(source, width, height, [self.object_spec("many-dots", alpha_class="mixed")])

        with self.assertRaises(StudioError) as caught:
            self.run_audit(object_ref, layer_ref)

        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertIn("Total reported connected components", str(caught.exception))
        self.assertFalse((self.root / "out/audit").exists())

    def test_actual_cli_runs_both_operations_and_contract_versions_remain_one(self):
        width = height = 2
        pixels = [(10, 20, 30, 255)] * 4
        layer, info = self.layer("cli-layer", "cli-object", width, height, self.rgba_samples(pixels))
        layer_ref, inputs = self.layer_set([(layer, info)], width, height)
        source = self.write_source("inputs/cli-source.png", pixels, width, height)
        obj = self.object_spec("cli-object")
        object_ref, _ = self.object_map(source, width, height, [obj])
        script = SKILL / "scripts" / "ios_icon_studio.py"

        requests = [
            {"contract_version": "1.0", "request_id": "cli-composite", "operation": "image.reference-composite.v1",
             "inputs": {"layer_set": layer_ref}, "outputs": {"directory": "out/cli-composite"}},
            {"contract_version": "1.0", "request_id": "cli-audit", "operation": "image.layer-audit.v1",
             "inputs": {"object_map": object_ref, "layer_set": layer_ref}, "outputs": {"directory": "out/cli-audit"}},
        ]
        for index, request in enumerate(requests):
            request_path = self.root / f"requests/{index}.json"
            request_path.parent.mkdir(exist_ok=True)
            request_path.write_text(json.dumps(request), encoding="utf-8")
            proc = subprocess.run([sys.executable, str(script), "--workspace", str(self.root), "--request", f"requests/{index}.json"],
                                  capture_output=True, text=True, check=False, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            result = json.loads(proc.stdout)
            self.assertEqual(result["contract_version"], "1.0")
            self.assertEqual(result["status"], "succeeded")
        self.assertTrue((self.root / "out/cli-composite/reference-composite.png").is_file())
        self.assertTrue((self.root / "out/cli-audit/report.json").is_file())
        if importlib.util.find_spec("jsonschema"):
            from jsonschema import Draft202012Validator
            schema_paths = {
                "object": SKILL / "references/object-map-v1.schema.json",
                "layer_set": SKILL / "references/layer-set-v1.schema.json",
                "composite_report": SKILL / "references/reference-composite-report-v1.schema.json",
                "audit_report": SKILL / "references/layer-audit-report-v1.schema.json",
            }
            documents = {
                "object": json.loads((self.root / object_ref["path"]).read_text(encoding="utf-8")),
                "layer_set": json.loads((self.root / layer_ref["path"]).read_text(encoding="utf-8")),
                "composite_report": json.loads((self.root / "out/cli-composite/report.json").read_text(encoding="utf-8")),
                "audit_report": json.loads((self.root / "out/cli-audit/report.json").read_text(encoding="utf-8")),
            }
            for name, schema_path in schema_paths.items():
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                Draft202012Validator.check_schema(schema)
                Draft202012Validator(schema).validate(documents[name])
                invalid = dict(documents[name])
                invalid["unrecognized"] = True
                self.assertFalse(Draft202012Validator(schema).is_valid(invalid), name)


if __name__ == "__main__":
    unittest.main()
