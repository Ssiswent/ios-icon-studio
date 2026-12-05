"""Deterministic public B3 scenes; truth is returned to the evaluator, never written as an input."""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from pathlib import Path

from oracle import composite_encoded, composite_linear, counter_bytes


PUBLIC_SEED = hashlib.sha256(b"ios-icon-studio-s2-b3-public-development-v1").digest()
SRGB = ((b"sRGB", b"\x00"),)
WIDTH = HEIGHT = 64


def _chunk(name: bytes, payload: bytes) -> bytes:
    return (struct.pack(">I", len(payload)) + name + payload +
            struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF))


def png_bytes(width: int, height: int, depth: int, color_type: int,
              samples: bytes, chunks: tuple[tuple[bytes, bytes], ...] = ()) -> bytes:
    channels = {2: 3, 6: 4}[color_type]
    stride = width * channels * (depth // 8)
    if len(samples) != stride * height:
        raise ValueError("fixture sample length mismatch")
    header = struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)
    rows = b"".join(b"\x00" + samples[y * stride:(y + 1) * stride]
                    for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) +
            b"".join(_chunk(name, value) for name, value in chunks) +
            _chunk(b"IDAT", zlib.compress(rows, 6)) + _chunk(b"IEND", b""))


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def _write(root: Path, relative: str, data: bytes) -> dict:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": relative, "sha256": hashlib.sha256(data).hexdigest()}


def _write_json(root: Path, relative: str, value: dict) -> dict:
    return _write(root, relative, _json_bytes(value))


def _write_samples(root: Path, relative: str, width: int, height: int,
                   depth: int, color_type: int, samples: bytes,
                   *, tagged: bool = True) -> dict:
    return _write(root, relative, png_bytes(width, height, depth, color_type,
                                            samples, SRGB if tagged else ()))


def _mask(root: Path, relative: str, values: bytearray | list[int]) -> dict:
    samples = bytearray()
    for value in values:
        code = 255 if value else 0
        samples.extend((code, code, code))
    return _write_samples(root, relative, WIDTH, HEIGHT, 8, 2, bytes(samples), tagged=False)


def _put_native(samples: bytearray, index: int, channels: int, depth: int,
                channel: int, value: int) -> None:
    offset = (index * channels + channel) * (depth // 8)
    samples[offset:offset + depth // 8] = value.to_bytes(depth // 8, "big")


def _rgba_pixel(samples: bytes | bytearray, index: int, depth: int) -> tuple[int, int, int, int]:
    offset = index * 4 * (depth // 8)
    step = depth // 8
    return tuple(int.from_bytes(samples[offset + c * step:offset + (c + 1) * step], "big")
                 for c in range(4))


def _replicated_map(root: Path, relative: str, values: list[tuple[int, int, int]]) -> dict:
    raw = bytearray()
    for triplet in values:
        raw.extend(triplet)
    return _write_samples(root, relative, WIDTH, HEIGHT, 8, 2, bytes(raw), tagged=False)


def _interval_map(root: Path, relative: str, values: list[tuple[int, int, int]], depth: int) -> dict:
    raw = bytearray()
    for triplet in values:
        for value in triplet:
            raw.extend(value.to_bytes(depth // 8, "big"))
    return _write_samples(root, relative, WIDTH, HEIGHT, depth, 2, bytes(raw), tagged=False)


def _object(object_id: str, *, alpha_class: str, support: dict,
            occludes: list[str] | None = None, union: str | None = None,
            features: list[dict] | None = None) -> dict:
    return {"id": object_id, "semantic_role": f"public fixture {object_id}",
            "authority": "user-confirmed", "authority_reference": "public synthetic fixture declaration",
            "alpha_class": alpha_class, "occludes": occludes or [], "support_mask": support,
            "expected_components": None, "expected_holes": None,
            "expected_features": features or [], "opaque_union": union,
            "contamination_reference": None}


def _composite(layers: list[dict], depth: int, space: str) -> bytes:
    if space == "encoded":
        output = bytearray(WIDTH * HEIGHT * 4 * (depth // 8))
        step = depth // 8
        maximum = (1 << depth) - 1
        for index in range(WIDTH * HEIGHT):
            pixel = composite_encoded([layer["pixels"][index] for layer in layers], maximum)
            for channel, value in enumerate(pixel):
                offset = (index * 4 + channel) * step
                output[offset:offset + step] = value.to_bytes(step, "big")
        return bytes(output)
    return composite_linear(layers, WIDTH, HEIGHT, depth)


def build_case(root: Path, family: str, depth: int, space: str, instance: int,
               *, twin_truth: int = 0, color_profile: str = "constant") -> dict:
    if family not in {"F12", "F13", "F14"} or depth not in {8, 16} or space not in {"encoded", "linear-srgb"} or not 0 <= instance < 8:
        raise ValueError("unsupported public B3 stratum")
    (root / "inputs").mkdir(parents=True, exist_ok=True)
    (root / "out").mkdir(parents=True, exist_ok=True)
    maximum = (1 << depth) - 1
    step = depth // 8
    stream = counter_bytes(PUBLIC_SEED, f"{family}/{depth}/{space}/{instance}", 128)
    color = tuple(maximum // 5 + int.from_bytes(stream[i:i + step], "big") % (maximum * 3 // 5)
                  for i in (0, step, 2 * step))
    if (color_profile not in {"constant", "affine", "affine-linear"} or
            (color_profile == "affine" and (family != "F14" or space != "encoded")) or
            (color_profile == "affine-linear" and family != "F14")):
        raise ValueError("affine public fields are defined for F14 with their declared numeric space")

    def field_color(x: int, y: int) -> tuple[int, int, int]:
        if color_profile == "constant":
            return color
        dx = x - (x0 + 10)
        dy = y - (y0 + 8)
        if color_profile == "affine-linear":
            linear_code_limit = maximum * 4045 // 100000
            slope = max(1, linear_code_limit // 20)
            base = max(0, linear_code_limit // 8)
            return (max(0, base + slope * dx), max(0, base + slope * dy), base)
        base = tuple(maximum // 4 + value for value in (11, 23, 37))
        slopes = ((2, 3), (4, 1), (1, 2))
        return tuple(base[c] + slopes[c][0] * dx + slopes[c][1] * dy for c in range(3))

    x0 = 12 + (instance % 4) * 9
    y0 = 13 + ((instance // 2) % 3) * 10
    target = bytearray(WIDTH * HEIGHT * 4 * step)
    target_alpha = bytearray(WIDTH * HEIGHT)
    top = bytearray(WIDTH * HEIGHT * 4 * step)
    top_alpha = bytearray(WIDTH * HEIGHT)
    truth = bytearray(target)
    edit = bytearray(WIDTH * HEIGHT)
    donor = bytearray(WIDTH * HEIGHT)
    layer_protect = bytearray(WIDTH * HEIGHT)
    composite_protect = bytearray(WIDTH * HEIGHT)
    exposure_masks: dict[str, bytearray] = {}
    hole_values = bytearray(WIDTH * HEIGHT)
    corrected_pixels: list[tuple[int, int, int, int]]

    if family == "F12":
        repair_side = 2 + instance % 3
        edit_xy = {(x0 + dx, y0 + dy) for dy in range(1, repair_side + 1)
                   for dx in range(1, repair_side + 1)}
        top_xy = {(x0 + dx, y0 + dy) for dy in range(repair_side + 2)
                  for dx in range(repair_side + 2)}
        donor_xy = {(x0 + 7 + dx, y0 + 7 + dy) for dy in range(2) for dx in range(2)}
        donor_codes = [1, maximum - 1, maximum, maximum // 2]
        donor_codes = donor_codes[instance % 4:] + donor_codes[:instance % 4]
        donor_alpha = {point: donor_codes[i] for i, point in enumerate(sorted(donor_xy, key=lambda p: (p[1], p[0])))}
        for index in range(WIDTH * HEIGHT):
            x, y = index % WIDTH, index // WIDTH
            alpha = donor_alpha.get((x, y), 0)
            target_alpha[index] = int(alpha > 0)
            rgb = color
            if alpha:
                donor[index] = 1
            _put_native(target, index, 4, depth, 0, rgb[0])
            _put_native(target, index, 4, depth, 1, rgb[1])
            _put_native(target, index, 4, depth, 2, rgb[2])
            _put_native(target, index, 4, depth, 3, alpha)
            corrected = (*rgb, maximum if (x, y) in edit_xy else alpha)
            for channel, value in enumerate(corrected):
                _put_native(truth, index, 4, depth, channel, value)
            if (x, y) in edit_xy:
                edit[index] = 1
            if (x, y) in top_xy:
                alpha_top = (maximum - 1 if (x, y) in edit_xy else
                             1 if (x, y) == (x0, y0) else
                             maximum if (x, y) == (x0 + repair_side + 1, y0 + repair_side + 1) else
                             maximum - 2)
                top_alpha[index] = 1
                _put_native(top, index, 4, depth, 0, (color[0] + 17) % maximum)
                _put_native(top, index, 4, depth, 1, (color[1] + 31) % maximum)
                _put_native(top, index, 4, depth, 2, (color[2] + 43) % maximum)
                _put_native(top, index, 4, depth, 3, alpha_top)
        operation = {"kind": "opaque-underlap", "reference": "public fixture underlap authority",
                     "opaque_union": {"id": "fixture-union", "target_object_id": "target",
                                      "members": ["target", "top"]},
                     "geometry": None,
                     "width_model": {"kernel_radius": 1, "source_to_destination_scale": 1,
                                     "maximum_relative_displacement": 1,
                                     "authorized_width": 4, "maximum_width": 4,
                                     "seams": [{"axis": "x", "direction": 1, "position": x0 + 1,
                                                "start": y0 + 1, "end": y0 + 1 + repair_side,
                                                "upper_members": ["top"]}]}}
        alpha_allowed = True
        union_id = "fixture-union"
        top_member_ids = ["top"]
        target_authority = "antialiased-opaque"
    elif family == "F13":
        existing_xy = {(x0 + dx, y0 + dy) for dy in range(2) for dx in range(2)}
        extension_side = 2 + instance % 4
        region_xy = {(x0 + 5 + dx, y0 + 5 + dy) for dy in range(extension_side)
                     for dx in range(extension_side)}
        top_xy = {(x, y) for x, y in region_xy}
        donor_xy = existing_xy
        donor_codes = [1, maximum - 1, maximum, maximum // 2]
        donor_codes = donor_codes[instance % 4:] + donor_codes[:instance % 4]
        donor_alpha = {point: donor_codes[i] for i, point in enumerate(sorted(donor_xy, key=lambda p: (p[1], p[0])))}
        for index in range(WIDTH * HEIGHT):
            x, y = index % WIDTH, index // WIDTH
            alpha = donor_alpha.get((x, y), 0)
            if alpha:
                target_alpha[index] = 1
                donor[index] = 1
            _put_native(target, index, 4, depth, 0, color[0])
            _put_native(target, index, 4, depth, 1, color[1])
            _put_native(target, index, 4, depth, 2, color[2])
            _put_native(target, index, 4, depth, 3, alpha)
            for channel, value in enumerate((*color, alpha)):
                _put_native(truth, index, 4, depth, channel, value)
            if (x, y) in region_xy:
                edit[index] = 1
                true_color = (color if twin_truth == 0 else
                              tuple(maximum - channel for channel in color))
                truth_alpha = maximum
                for channel, value in enumerate((*true_color, truth_alpha)):
                    _put_native(truth, index, 4, depth, channel, value)
                top_alpha[index] = 1
                _put_native(top, index, 4, depth, 0, (color[0] + 101) % maximum)
                _put_native(top, index, 4, depth, 1, (color[1] + 73) % maximum)
                _put_native(top, index, 4, depth, 2, (color[2] + 59) % maximum)
                _put_native(top, index, 4, depth, 3, maximum)
        rings = [[[16 * (x0 + 5), 16 * (y0 + 5)], [16 * (x0 + 5 + extension_side), 16 * (y0 + 5)],
                  [16 * (x0 + 5 + extension_side), 16 * (y0 + 5 + extension_side)],
                  [16 * (x0 + 5), 16 * (y0 + 5 + extension_side)]]]
        operation = {"kind": "hidden-region-extension", "reference": "public supplied geometry",
                     "opaque_union": None,
                     "geometry": {"kind": "polygon-rings", "authority": "public synthetic exact rectangle",
                                  "support_mask": None, "fill_rule": "even-odd", "rings": rings,
                                  "visibility_policy": "hidden-only"},
                     "width_model": None}
        alpha_allowed = True
        union_id = None
        top_member_ids = ["top"]
        target_authority = "antialiased-opaque"
        for kind, code in (("hidden", maximum), ("moved", maximum),
                           ("translucent", maximum // 2)):
            scenario_mask = bytearray(WIDTH * HEIGHT)
            for x, y in region_xy:
                scenario_mask[y * WIDTH + x] = 1
            exposure_masks[kind] = scenario_mask
    else:
        left = x0 + 10
        top_y = y0 + 8
        repair_side = 1 + instance % 3
        repair_left, repair_top = left + 2, top_y + 2
        edit_xy = {(repair_left + dx, repair_top + dy)
                   for dy in range(repair_side) for dx in range(repair_side)}
        donor_xy = {(left + dx, top_y + dy) for dy in range(7) for dx in range(7)} - edit_xy
        for index in range(WIDTH * HEIGHT):
            x, y = index % WIDTH, index // WIDTH
            inside = left <= x < left + 7 and top_y <= y < top_y + 7
            alpha = (maximum - 1 if inside and (x == left or y == top_y) else
                     maximum if inside else 0)
            target_alpha[index] = int(alpha > 0)
            if (x, y) in donor_xy:
                donor[index] = 1
            desired_color = field_color(x, y)
            pixel_color = desired_color
            if (x, y) in edit_xy:
                pixel_color = tuple(maximum - channel for channel in desired_color)
                edit[index] = 1
            for channel, value in enumerate((*pixel_color, alpha)):
                _put_native(target, index, 4, depth, channel, value)
            for channel, value in enumerate((*desired_color, alpha)):
                _put_native(truth, index, 4, depth, channel, value)
            if (left + 0, top_y + 6) == (x, y):
                layer_protect[index] = 1
            if (left + 6, top_y + 0) == (x, y):
                composite_protect[index] = 1
        hole_x, hole_y = left + 5, top_y + 5
        hole_values[hole_y * WIDTH + hole_x] = 1
        target_alpha[hole_y * WIDTH + hole_x] = 0
        for channel in range(4):
            _put_native(target, hole_y * WIDTH + hole_x, 4, depth, channel, 0)
            _put_native(truth, hole_y * WIDTH + hole_x, 4, depth, channel, 0)
        donor[hole_y * WIDTH + hole_x] = 0
        operation = {"kind": "targeted-color-repair", "reference": "public targeted repair authority",
                     "opaque_union": None, "geometry": None, "width_model": None}
        alpha_allowed = False
        union_id = None
        top_member_ids = []
        target_authority = "antialiased-opaque"

    target_ref = _write_samples(root, "inputs/target.png", WIDTH, HEIGHT, depth, 6,
                                bytes(target), tagged=True)
    target_layer_doc = {"id": "target-layer", "object_id": "target", "source": target_ref,
                        "offset": {"x": 0, "y": 0}, "alpha_semantics": "straight"}
    layer_samples = [{"id": "target-layer", "object_id": "target", "width": WIDTH, "height": HEIGHT,
                      "samples": bytes(target), "pixels": [_rgba_pixel(target, i, depth) for i in range(WIDTH * HEIGHT)],
                      "depth": depth, "color_type": 6, "offset": (0, 0)}]
    if family in {"F12", "F13"}:
        top_ref = _write_samples(root, "inputs/top.png", WIDTH, HEIGHT, depth, 6, bytes(top), tagged=True)
        top_layer_doc = {"id": "top-layer", "object_id": "top", "source": top_ref,
                         "offset": {"x": 0, "y": 0}, "alpha_semantics": "straight"}
        target_layer_doc_list = [target_layer_doc, top_layer_doc]
        layer_samples.append({"id": "top-layer", "object_id": "top", "width": WIDTH, "height": HEIGHT,
                              "samples": bytes(top), "pixels": [_rgba_pixel(top, i, depth) for i in range(WIDTH * HEIGHT)],
                              "depth": depth, "color_type": 6, "offset": (0, 0)})
    else:
        target_layer_doc_list = [target_layer_doc]
    layer_set_doc = {"schema": "ios-icon-studio-layer-set-1.0",
                     "canvas": {"width": WIDTH, "height": HEIGHT},
                     "compositing_space": space, "space_authority": "user-confirmed",
                     "layers": target_layer_doc_list}
    layer_set_ref = _write_json(root, "inputs/layer-set.json", layer_set_doc)

    target_support = _mask(root, "inputs/target-support.png", target_alpha)
    target_features = []
    if family == "F14":
        hole_ref = _mask(root, "inputs/target-hole.png", hole_values)
        target_features = [{"id": "intentional-hole", "kind": "hole", "mask": hole_ref}]
    target_object = _object("target", alpha_class=target_authority, support=target_support,
                            union=union_id, features=target_features)
    objects = [target_object]
    if family in {"F12", "F13"}:
        top_support = _mask(root, "inputs/top-support.png", top_alpha)
        objects.append(_object("top", alpha_class="antialiased-opaque" if family == "F12" else "opaque",
                               support=top_support, occludes=["target"], union=union_id))

    corrected_layers = [dict(layer_samples[0], samples=bytes(truth),
                             pixels=[_rgba_pixel(truth, i, depth) for i in range(WIDTH * HEIGHT)])]
    if len(layer_samples) > 1:
        corrected_layers.append(layer_samples[1])
    source_samples = _composite(corrected_layers, depth, space)
    source_ref = _write_samples(root, "inputs/source.png", WIDTH, HEIGHT, depth, 6,
                                source_samples, tagged=True)
    protected_regions = []
    if family == "F14":
        composite_ref = _mask(root, "inputs/composite-protection.png", composite_protect)
        protected_regions = [{"id": "composite-protection", "mask": composite_ref,
                              "coordinate_space": "canvas"}]
    object_map_doc = {"schema": "ios-icon-studio-object-map-1.0",
                      "canvas": {"width": WIDTH, "height": HEIGHT}, "source": source_ref,
                      "registration": {"kind": "integer-translation", "dx": 0, "dy": 0},
                      "comparison": {"kind": "sample-codes", "max_channel_delta": 4},
                      "objects": objects, "protected_regions": protected_regions}
    object_map_ref = _write_json(root, "inputs/object-map.json", object_map_doc)

    alpha_maps: list[tuple[int, int, int]] = []
    color_maps: list[tuple[int, int, int]] = []
    applicability_maps: list[tuple[int, int, int]] = []
    uncertainty_maps: list[tuple[int, int, int]] = []
    interval_maps: list[tuple[int, int, int]] = []
    for index in range(WIDTH * HEIGHT):
        alpha = _rgba_pixel(target, index, depth)[3]
        alpha_maps.append((170, 170, 170))
        if family == "F14" and edit[index]:
            color_maps.append((0, 0, 0))
            uncertainty_maps.append((0, 254, 254))
            applicability_maps.append((7, 7, 7))
        elif alpha > 0:
            color_maps.append((255, 255, 255))
            uncertainty_maps.append((0, 0, 0))
            applicability_maps.append((7, 7, 7))
        else:
            color_maps.append((0, 0, 0))
            uncertainty_maps.append((0, 0, 0))
            applicability_maps.append((3, 3, 3))
        interval_maps.append((alpha, alpha, alpha))
    map_refs = {
        "alpha_provenance": _replicated_map(root, "inputs/alpha-provenance.png", alpha_maps),
        "color_provenance": _replicated_map(root, "inputs/color-provenance.png", color_maps),
        "applicability": _replicated_map(root, "inputs/applicability.png", applicability_maps),
        "uncertainty": _replicated_map(root, "inputs/uncertainty.png", uncertainty_maps),
        "alpha_interval": _interval_map(root, "inputs/alpha-interval.png", interval_maps, depth),
    }
    edit_ref = _mask(root, "inputs/edit-mask.png", edit)
    donor_ref = _mask(root, "inputs/donor-mask.png", donor)
    protection = {"layer_samples": [], "composite": [], "forbidden_supports": []}
    if family == "F14":
        layer_ref = _mask(root, "inputs/layer-protection.png", layer_protect)
        composite_ref = _mask(root, "inputs/composite-protection-explicit.png", composite_protect)
        protection["layer_samples"] = [layer_ref]
        protection["composite"] = [composite_ref]

    scenario_specs = []
    for kind, mask_values in exposure_masks.items():
        mask_ref = _mask(root, f"inputs/exposure-{kind}.png", mask_values)
        code = maximum // 2 if kind == "translucent" else maximum
        scenario_specs.append({"id": kind, "occluder_object_ids": ["top"], "kind": kind,
                               "visibility_mask": mask_ref, "transmission_code": code})
    target_doc = {"layer_id": "target-layer", "object_id": "target", "rgba": target_ref,
                  **map_refs}
    authority_manifest = {
        "schema": "ios-icon-studio-region-repair-authority-1.0",
        "authority": "user-confirmed",
        "reference": "public synthetic authored-layer authority",
        "layer": target_ref,
        "maps": map_refs,
        "channel_declarations": {
            "alpha": {"provenance_map": "alpha_provenance", "applicability_bit": 2,
                      "uncertainty_channel": 0, "interval_map": "alpha_interval"},
            "straight_color": {"provenance_map": "color_provenance", "applicability_bit": 4,
                               "uncertainty_channel": 2, "interval_map": None},
        },
    }
    authority_ref = _write_json(root, "inputs/repair-authority.json", authority_manifest)
    spec_doc = {"schema": "ios-icon-studio-region-repair-spec-1.0",
                "input_origin": {"mode": "authored-layer", "authority_manifest": authority_ref},
                "layer_set": layer_set_ref, "object_map": object_map_ref,
                "numeric_space": space,
                "target": target_doc,
                "source": source_ref, "edit_mask": edit_ref,
                "authorization": {"authority": "user-confirmed", "reference": "public synthetic fixture authorization",
                                  "allow_alpha": alpha_allowed, "allow_color": True,
                                  "allow_provenance_only": True},
                "operation": operation,
                "protection": protection,
                "color_fill": {"method": "constant", "donor_mask": donor_ref, "explicit_rgb": None,
                               "min_samples": 1, "max_condition": 1_000_000,
                               "max_donor_distance": 32, "max_fit_residual": 4 / 255,
                               "max_iterations": 10_000, "max_neighbor_visits": 50_000_000},
                "exposure_scenarios": scenario_specs, "max_edit_pixels": 4096,
                "source_error_authorization": None}
    spec_ref = _write_json(root, "inputs/repair-spec.json", spec_doc)
    return {"family": family, "depth": depth, "space": space, "instance": instance,
            "root": str(root), "spec": spec_ref, "directory": f"out/{family}-{depth}-{space}-{instance}",
            "truth_rgba": bytes(truth), "input_rgba": bytes(target), "edit_mask": bytes(edit),
            "donor_mask": bytes(donor), "maximum": maximum,
            "layer_protection": bytes(layer_protect), "composite_protection": bytes(composite_protect),
            "top_alpha": bytes(top_alpha), "union_id": union_id,
            "top_object_ids": top_member_ids, "geometry": operation["geometry"]}
