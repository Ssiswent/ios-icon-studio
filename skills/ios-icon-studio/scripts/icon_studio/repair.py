"""Bounded, explicitly authorized repair for one staged semantic layer."""

from __future__ import annotations

import json
import math
import os
import shutil
import struct
import tempfile
import time
from array import array
from collections import deque
from pathlib import Path

from .layer_ops import (
    MAX_AGGREGATE_INPUT_BYTES,
    MAX_AUDIT_WORK,
    MAX_MASKS,
    MAX_OPERATION_SECONDS,
    MAX_PUBLISHED_BYTES,
    MAX_RETAINED_METADATA_BYTES,
    MAX_WORKING_BYTES,
    _audit_graph,
    _check_time,
    _checked_png,
    _compose,
    _error,
    _integer,
    _json_bytes,
    _keys,
    _layer_set,
    _mask,
    _metadata_output,
    _object_map,
    _png,
    _pinned_bytes,
    _reference,
    _sample,
    _text,
    _validate_space,
)
from .png import MAX_DECODED_BYTES, decode_png
from .safeio import checked_path, publish_directory_exclusive, read_bounded, sha256_bytes
from .delivery import _load_json as _strict_load_json
from .extract import (REASONS as _B2_REASON_CODES, _parse_trimap as _parse_b2_trimap,
                      _parse_alpha as _parse_b2_alpha, _uncertainty_code as _b2_uncertainty_code,
                      _floor_code as _b2_floor_code, _ceil_code as _b2_ceil_code,
                      _parse_color as _parse_b2_color, _model_pixel as _b2_model_pixel)


SPEC_SCHEMA = "ios-icon-studio-region-repair-spec-1.0"
REPORT_SCHEMA = "ios-icon-studio-region-repair-report-1.0"
OPERATION = "image.region-repair.v1"
MAX_EDIT_PIXELS = 1_048_576
MAX_HARMONIC_PIXELS = 262_144
MAX_HARMONIC_ITERATIONS = 10_000
MAX_HARMONIC_WORK = 50_000_000
MAX_SHARED_WORK = 50_000_000
MAX_GEOMETRY_VERTICES = 10_000
MAX_TRUSTED_DONORS = 65_536
PROVENANCE_UNKNOWN = 0
PROVENANCE_INFERRED = 85
PROVENANCE_DERIVED = 170
PROVENANCE_MEASURED = 255
MAP_UNKNOWN_UNBOUNDED = 254
_PROVENANCE_CODES = {PROVENANCE_UNKNOWN, PROVENANCE_INFERRED, PROVENANCE_DERIVED, PROVENANCE_MEASURED}
_B2_COUNT_KEYS = {
    "scope_pixels", "outside_scope_pixels", "eligible_unknown_pixels", "resolved_unknown_pixels",
    "unknown_alpha_pixels", "unknown_color_pixels", "resolved_alpha_pixels", "resolved_color_pixels",
    "alpha_only_pixels", "inferred_alpha_pixels", "inferred_color_pixels", "derived_alpha_pixels",
    "derived_color_pixels", "measured_alpha_pixels", "measured_color_pixels",
    "zero_alpha_color_not_applicable_pixels", "abstained_unknown_pixels",
}
_SPEC_KEYS = {"schema", "layer_set", "object_map", "numeric_space", "target", "source", "edit_mask",
              "authorization", "operation", "protection", "color_fill", "exposure_scenarios",
              "max_edit_pixels", "input_origin", "source_error_authorization"}


class _SharedWorkBudget:
    def __init__(self, limit: int | None = None):
        self.limit = MAX_SHARED_WORK if limit is None else limit
        self.geometry_work_units = 0
        self.harmonic_work_units = 0

    @property
    def used(self) -> int:
        return self.geometry_work_units + self.harmonic_work_units

    @property
    def remaining(self) -> int:
        return self.limit - self.used

    def ensure(self, amount: int, category: str, label: str) -> None:
        if amount < 0 or amount > self.remaining:
            _error("limit-exceeded", f"{label} exceeds the shared geometry/harmonic work-unit budget",
                   {"category": category, "used": self.used, "requested": amount,
                    "maximum": self.limit})

    def charge(self, amount: int, category: str, label: str) -> None:
        self.ensure(amount, category, label)
        if category == "geometry":
            self.geometry_work_units += amount
        elif category == "harmonic":
            self.harmonic_work_units += amount
        else:
            _error("output-validation-failed", "Internal work-budget category is invalid")


def _half_up(numerator: int, denominator: int) -> int:
    return (2 * numerator + denominator) // (2 * denominator)


def _round_code(value: float, maximum: int) -> int:
    return max(0, min(maximum, math.floor(value * maximum + 0.5)))


def _decode_srgb(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _encode_srgb(value: float) -> float:
    if not 0.0 <= value <= 1.0:
        raise ValueError("linear-sRGB result is outside [0,1]")
    return value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def _load_spec(root: Path, reference: object, deadline: float) -> tuple[dict, str, bytes]:
    path, data = _pinned_bytes(root, reference, "repair specification", "invalid-repair-spec", deadline=deadline)
    doc = _load_json(data)
    _keys(doc, _SPEC_KEYS, "repair specification", "invalid-repair-spec")
    if doc["schema"] != SPEC_SCHEMA:
        _error("invalid-repair-spec", f"spec schema must be {SPEC_SCHEMA}")
    return doc, path, data


def _load_json(data: bytes) -> dict:
    value = _strict_load_json(data, "Repair artifact", error_code="invalid-repair-spec")
    if not isinstance(value, dict):
        _error("invalid-repair-spec", "Repair specification root must be an object")
    return value


def _validate_shape(spec: dict, depth: int) -> None:
    _reference(spec["layer_set"], "layer_set", "invalid-repair-spec")
    _reference(spec["object_map"], "object_map", "invalid-repair-spec")
    _reference(spec["source"], "source", "invalid-repair-spec")
    _reference(spec["edit_mask"], "edit_mask", "invalid-repair-spec")
    if not isinstance(spec["numeric_space"], str) or spec["numeric_space"] not in {"encoded", "linear-srgb"}:
        _error("unsupported-compositing-space", "Repair numeric_space must be encoded or linear-srgb")
    target = _keys(spec["target"], {"layer_id", "object_id", "rgba", "alpha_provenance", "color_provenance",
                                    "applicability", "uncertainty", "alpha_interval"}, "target", "invalid-repair-spec")
    _text(target["layer_id"], "target.layer_id", "invalid-repair-spec", 64)
    _text(target["object_id"], "target.object_id", "invalid-repair-spec", 64)
    for name in ("rgba", "alpha_provenance", "color_provenance", "applicability", "uncertainty", "alpha_interval"):
        _reference(target[name], f"target.{name}", "invalid-repair-spec")
    origin = spec["input_origin"]
    if not isinstance(origin, dict) or origin.get("mode") not in {"b2-extraction-report", "authored-layer"}:
        _error("invalid-repair-spec", "input_origin must select a tagged B2 report or authored-layer mode")
    if origin["mode"] == "b2-extraction-report":
        origin = _keys(origin, {"mode", "report"}, "input_origin", "invalid-repair-spec")
        _reference(origin["report"], "input_origin.report", "invalid-repair-spec")
    else:
        origin = _keys(origin, {"mode", "authority_manifest"}, "input_origin", "invalid-repair-spec")
        _reference(origin["authority_manifest"], "input_origin.authority_manifest", "invalid-repair-spec")
    auth = _keys(spec["authorization"], {"authority", "reference", "allow_alpha", "allow_color",
                                         "allow_provenance_only"},
                 "authorization", "invalid-repair-spec")
    if not isinstance(auth["authority"], str) or auth["authority"] not in {"user-confirmed", "agent-proposed"}:
        _error("invalid-repair-spec", "authorization.authority is unsupported")
    _text(auth["reference"], "authorization.reference", "invalid-repair-spec", 512)
    if (type(auth["allow_alpha"]) is not bool or type(auth["allow_color"]) is not bool or
            type(auth["allow_provenance_only"]) is not bool):
        _error("invalid-repair-spec", "authorization permissions must be booleans")
    operation = _keys(spec["operation"], {"kind", "reference", "opaque_union", "geometry", "width_model"},
                      "operation", "invalid-repair-spec")
    if (not isinstance(operation["kind"], str) or
            operation["kind"] not in {"opaque-underlap", "hidden-region-extension", "targeted-color-repair"}):
        _error("invalid-repair-spec", "operation.kind is unsupported")
    _text(operation["reference"], "operation.reference", "invalid-repair-spec", 512)
    protection = _keys(spec["protection"], {"layer_samples", "composite", "forbidden_supports"},
                       "protection", "invalid-repair-spec")
    for name in ("layer_samples", "composite", "forbidden_supports"):
        if not isinstance(protection[name], list) or len(protection[name]) > MAX_MASKS:
            _error("limit-exceeded", f"protection.{name} exceeds the mask count limit")
        for index, reference in enumerate(protection[name]):
            _reference(reference, f"protection.{name}[{index}]", "invalid-repair-spec")
    fill = _keys(spec["color_fill"], {"method", "donor_mask", "explicit_rgb", "min_samples", "max_condition",
                                       "max_donor_distance", "max_fit_residual", "max_iterations", "max_neighbor_visits"},
                 "color_fill", "invalid-repair-spec")
    if not isinstance(fill["method"], str) or fill["method"] not in {"constant", "affine", "harmonic"}:
        _error("invalid-repair-spec", "color_fill.method is unsupported")
    if fill["donor_mask"] is not None:
        _reference(fill["donor_mask"], "color_fill.donor_mask", "invalid-repair-spec")
    if fill["explicit_rgb"] is not None:
        values = fill["explicit_rgb"]
        if not isinstance(values, list) or len(values) != 3:
            _error("invalid-repair-spec", "explicit_rgb must contain three native sample codes")
        for code in values:
            _integer(code, "explicit_rgb channel", "invalid-repair-spec", 0, 65535)
    _integer(fill["min_samples"], "min_samples", "invalid-repair-spec", 1, MAX_EDIT_PIXELS)
    if (isinstance(fill["max_condition"], bool) or
            not isinstance(fill["max_condition"], (int, float)) or
            not math.isfinite(fill["max_condition"]) or not 0 < fill["max_condition"] <= 1_000_000):
        _error("invalid-repair-spec", "max_condition must be greater than zero and at most 1000000")
    if (isinstance(fill["max_donor_distance"], bool) or
            not isinstance(fill["max_donor_distance"], (int, float)) or
            not math.isfinite(fill["max_donor_distance"]) or not 0 <= fill["max_donor_distance"] <= 32):
        _error("invalid-repair-spec", "max_donor_distance must be between zero and 32 pixels")
    if (isinstance(fill["max_fit_residual"], bool) or
            not isinstance(fill["max_fit_residual"], (int, float)) or
            not math.isfinite(fill["max_fit_residual"]) or not 0 <= fill["max_fit_residual"] <= 4 / 255):
        _error("invalid-repair-spec", "max_fit_residual must be between zero and four 8-bit codes")
    _integer(fill["max_iterations"], "max_iterations", "invalid-repair-spec", 1, MAX_HARMONIC_ITERATIONS)
    _integer(fill["max_neighbor_visits"], "max_neighbor_visits", "invalid-repair-spec", 1, MAX_HARMONIC_WORK)
    scenarios = spec["exposure_scenarios"]
    if not isinstance(scenarios, list) or len(scenarios) > 32:
        _error("limit-exceeded", "exposure_scenarios exceeds 32 scenarios")
    seen_scenarios = set()
    for index, item in enumerate(scenarios):
        scenario = _keys(item, {"id", "occluder_object_ids", "kind", "visibility_mask", "transmission_code"},
                         f"exposure_scenarios[{index}]", "invalid-repair-spec")
        scenario_id = _text(scenario["id"], "exposure scenario id", "invalid-repair-spec", 64)
        if scenario_id in seen_scenarios:
            _error("invalid-repair-spec", "Exposure scenario IDs must be unique")
        seen_scenarios.add(scenario_id)
        ids = scenario["occluder_object_ids"]
        if not isinstance(ids, list) or not ids or len(ids) > 16:
            _error("invalid-repair-spec", "Exposure occluders must be a unique nonempty bounded ID list")
        for object_id in ids:
            _text(object_id, "exposure occluder object id", "invalid-repair-spec", 64)
        if len(set(ids)) != len(ids):
            _error("invalid-repair-spec", "Exposure occluders must be unique")
        if not isinstance(scenario["kind"], str) or scenario["kind"] not in {"hidden", "moved", "translucent"}:
            _error("invalid-repair-spec", "Exposure scenario kind is unsupported")
        _reference(scenario["visibility_mask"], "exposure visibility mask", "invalid-repair-spec")
        _integer(scenario["transmission_code"], "exposure transmission_code", "invalid-repair-spec", 0, 65535)
        maximum = (1 << depth) - 1
        if scenario["transmission_code"] > maximum:
            _error("invalid-repair-spec", "Exposure transmission code exceeds the target native depth")
        if scenario["kind"] == "translucent" and scenario["transmission_code"] >= maximum:
            _error("invalid-repair-spec", "Translucent exposure scenarios require transmission below full visibility")
    error_authorization = spec["source_error_authorization"]
    if error_authorization is not None:
        error_authorization = _keys(
            error_authorization,
            {"authority", "reference", "mask", "channel_budgets"},
            "source_error_authorization", "invalid-repair-spec")
        if error_authorization["authority"] != "user-confirmed":
            _error("invalid-repair-spec", "Source-error increases require user-confirmed authority")
        _text(error_authorization["reference"], "source error authorization reference", "invalid-repair-spec", 512)
        _reference(error_authorization["mask"], "source-error authorization mask", "invalid-repair-spec")
        budgets = error_authorization["channel_budgets"]
        if not isinstance(budgets, list) or len(budgets) != 4:
            _error("invalid-repair-spec", "source_error_authorization.channel_budgets must contain RGBA native-code budgets")
        for value in budgets:
            _integer(value, "source error channel budget", "invalid-repair-spec", 0, (1 << depth) - 1)
    _integer(spec["max_edit_pixels"], "max_edit_pixels", "invalid-repair-spec", 1, MAX_EDIT_PIXELS)
    if spec["operation"]["kind"] == "opaque-underlap":
        union = _keys(operation["opaque_union"], {"id", "target_object_id", "members"}, "opaque_union", "invalid-repair-spec")
        _text(union["id"], "opaque_union.id", "invalid-repair-spec", 64)
        _text(union["target_object_id"], "opaque_union.target_object_id", "invalid-repair-spec", 64)
        if union["target_object_id"] != target["object_id"]:
            _error("geometry-mismatch", "Opaque-union target must equal target.object_id")
        if not isinstance(union["members"], list) or len(union["members"]) < 2 or len(union["members"]) > 16:
            _error("invalid-repair-spec", "opaque_union.members must be a unique list of 2 through 16 objects")
        for member in union["members"]:
            _text(member, "opaque_union member", "invalid-repair-spec", 64)
        if len(set(union["members"])) != len(union["members"]):
            _error("invalid-repair-spec", "opaque_union.members must be unique")
        if operation["geometry"] is not None or not isinstance(operation["width_model"], dict):
            _error("invalid-repair-spec", "opaque-underlap requires width_model and forbids geometry")
        width = _keys(operation["width_model"], {"kernel_radius", "source_to_destination_scale",
                                                  "maximum_relative_displacement", "authorized_width", "maximum_width", "seams"},
                      "width_model", "invalid-repair-spec")
        for name, high in (("kernel_radius", 256), ("maximum_relative_displacement", 256)):
            if (isinstance(width[name], bool) or not isinstance(width[name], (int, float)) or
                    not math.isfinite(width[name]) or not 0 <= width[name] <= high):
                _error("invalid-repair-spec", f"width_model.{name} is out of range")
        if (isinstance(width["source_to_destination_scale"], bool) or
                not isinstance(width["source_to_destination_scale"], (int, float)) or
                not math.isfinite(width["source_to_destination_scale"]) or
                not 0.125 <= width["source_to_destination_scale"] <= 8):
            _error("invalid-repair-spec", "source_to_destination_scale must be finite and within [0.125, 8]")
        _integer(width["authorized_width"], "authorized_width", "invalid-repair-spec", 1, 256)
        _integer(width["maximum_width"], "maximum_width", "invalid-repair-spec", 1, 256)
        seams = width["seams"]
        if not isinstance(seams, list) or not 1 <= len(seams) <= 256:
            _error("invalid-repair-spec", "Underlap requires one through 256 declared seams")
        for seam in seams:
            _keys(seam, {"axis", "direction", "position", "start", "end", "upper_members"},
                  "underlap seam", "invalid-repair-spec")
            if seam["axis"] not in ("x", "y") or type(seam["direction"]) is not int or seam["direction"] not in (-1, 1):
                _error("invalid-repair-spec", "Underlap seam requires an axis and unit normal")
            for key in ("position", "start", "end"):
                _integer(seam[key], f"seam.{key}", "invalid-repair-spec", 0, 2048)
            members = seam["upper_members"]
            if (not isinstance(members, list) or not members or
                    any(not isinstance(member, str) or member not in union["members"] for member in members)
                    or len(set(members)) != len(members)):
                _error("invalid-repair-spec", "Underlap seam requires unique declared upper member IDs")
        required = math.ceil(width["kernel_radius"] * max(1, width["source_to_destination_scale"]) +
                             width["maximum_relative_displacement"])
        if required > width["authorized_width"] or width["authorized_width"] > width["maximum_width"]:
            _error("geometry-mismatch", "Authorized underlap width does not satisfy the declared geometric bound",
                   {"required_width": required, "authorized_width": width["authorized_width"],
                    "maximum_width": width["maximum_width"]})
    elif spec["operation"]["kind"] == "hidden-region-extension":
        geometry = _keys(operation["geometry"], {"kind", "authority", "support_mask", "fill_rule", "rings",
                                                   "visibility_policy"},
                         "geometry", "invalid-repair-spec")
        _text(geometry["authority"], "geometry.authority", "invalid-repair-spec", 512)
        if geometry["visibility_policy"] not in {"hidden-only", "registered-source"}:
            _error("invalid-repair-spec", "Hidden-region geometry requires an explicit visibility policy")
        if geometry["fill_rule"] != "even-odd" or operation["opaque_union"] is not None or operation["width_model"] is not None:
            _error("invalid-repair-spec", "Hidden-region geometry requires even-odd fill and no opaque-union/width model")
        if geometry["kind"] == "support-mask":
            _reference(geometry["support_mask"], "geometry.support_mask", "invalid-repair-spec")
            if geometry["rings"]:
                _error("invalid-repair-spec", "support-mask geometry cannot also declare polygon rings")
        elif geometry["kind"] == "polygon-rings":
            if geometry["support_mask"] is not None or not isinstance(geometry["rings"], list) or not geometry["rings"]:
                _error("invalid-repair-spec", "polygon-rings geometry requires rings and no support mask")
            if len(geometry["rings"]) > 1024:
                _error("limit-exceeded", "Polygon geometry exceeds 1024 rings")
            vertices = 0
            for ring in geometry["rings"]:
                if not isinstance(ring, list) or len(ring) < 3:
                    _error("invalid-repair-spec", "Every polygon ring requires at least three vertices")
                vertices += len(ring)
                for point in ring:
                    if not isinstance(point, list) or len(point) != 2:
                        _error("invalid-repair-spec", "Polygon points must be fixed-point coordinate pairs")
                    for coordinate in point:
                        _integer(coordinate, "polygon coordinate", "invalid-repair-spec", -32768, 32768)
            if vertices > MAX_GEOMETRY_VERTICES:
                _error("limit-exceeded", "Polygon geometry exceeds 10000 total vertices")
        else:
            _error("invalid-repair-spec", "geometry.kind is unsupported")
    else:
        if operation["opaque_union"] is not None or operation["geometry"] is not None or operation["width_model"] is not None:
            _error("invalid-repair-spec", "targeted-color-repair does not accept alpha geometry or union inputs")
    if fill["method"] == "constant":
        if (fill["donor_mask"] is None) == (fill["explicit_rgb"] is None):
            _error("invalid-repair-spec", "constant fill requires exactly one explicit color or donor mask")
    elif fill["donor_mask"] is None or fill["explicit_rgb"] is not None:
        _error("invalid-repair-spec", "affine and harmonic fills require a donor mask and do not accept explicit_rgb")
    alpha_kind = operation["kind"] != "targeted-color-repair"
    if auth["allow_alpha"] != alpha_kind or not auth["allow_color"]:
        _error("invalid-repair-spec", "Authorization must explicitly permit exactly the channels required by the operation")
    if fill["method"] == "harmonic" and fill["min_samples"] < 1:
        _error("invalid-repair-spec", "Harmonic fill requires boundary samples")


def _load_map(root: Path, ref: object, label: str, width: int, height: int,
              depth: int, deadline: float, metadata_budget: int) -> dict:
    expected_depth = depth if label == "alpha interval" else 8
    rec = _png(root, ref, label, "invalid-repair-map", expected_depth=expected_depth,
               expected_color_type=2, expected_dimensions=(width, height),
               max_metadata_bytes=metadata_budget, deadline=deadline)
    if rec["facts"]["trns_chunk"]:
        _error("invalid-repair-map", f"{label} must not contain tRNS transparency")
    return rec


def _validate_provenance_maps(target: dict, layer: dict, depth: int, pixel_count: int) -> None:
    facts = layer["facts"]
    # Validate each native map as replicated provenance/applicability or a three-channel metric tuple.
    for name in ("alpha_provenance", "color_provenance", "applicability"):
        values = target[name]["samples"]
        for index in range(pixel_count):
            r, g, b = values[index * 3:index * 3 + 3]
            if r != g or g != b:
                _error("invalid-repair-map", f"{name} must replicate one map code in all RGB channels")
            if name.endswith("provenance") and r not in _PROVENANCE_CODES:
                _error("invalid-repair-map", f"{name} contains an unsupported provenance code")
            if name == "applicability" and r not in {0, 3, 7}:
                _error("invalid-repair-map", "Applicability must use the accepted replicated bitfield codes 0, 3, or 7")
    uncertainty = target["uncertainty"]["samples"]
    interval = target["alpha_interval"]["samples"]
    for index in range(pixel_count):
        center = _read_native(interval, index, 3, depth, 1)
        lower = _read_native(interval, index, 3, depth, 0)
        upper = _read_native(interval, index, 3, depth, 2)
        alpha = _sample(layer, index % facts["width"], index // facts["width"])[3]
        alpha_prov = target["alpha_provenance"]["samples"][index * 3]
        color_prov = target["color_provenance"]["samples"][index * 3]
        applicability = target["applicability"]["samples"][index * 3]
        alpha_uncertainty = uncertainty[index * 3]
        if applicability == 0:
            if alpha or alpha_prov or color_prov:
                _error("invalid-repair-map", "Out-of-scope samples must remain zero placeholders without asserted provenance")
            continue
        if alpha_prov == PROVENANCE_UNKNOWN:
            if (alpha != 0 or applicability != 7 or color_prov != PROVENANCE_UNKNOWN or
                    tuple(uncertainty[index * 3:index * 3 + 3]) != (MAP_UNKNOWN_UNBOUNDED,) * 3):
                _error("invalid-repair-map", "Unknown alpha must be an unresolved zero placeholder with both channels applicable")
            continue
        if not lower <= center <= upper or center != alpha:
            _error("invalid-repair-map", "Authoritative alpha interval center must match the target native alpha sample")
        if applicability == 3 and (alpha != 0 or upper != 0 or alpha_uncertainty != 0 or
                                   color_prov != PROVENANCE_UNKNOWN):
            _error("invalid-repair-map", "Color-not-applicable requires authoritative exact zero alpha and unknown color provenance")
        if applicability == 7 and alpha == 0 and upper == 0 and alpha_uncertainty != MAP_UNKNOWN_UNBOUNDED:
            _error("invalid-repair-map", "Authoritative exact zero-alpha samples must mark color not applicable")


def _input_origin(root: Path, spec: dict, layer_set: dict, object_map: dict,
                  width: int, height: int, depth: int, deadline: float, pinned_trimap: tuple | None) -> dict:
    origin = spec["input_origin"]
    target = spec["target"]
    map_names = ("alpha_provenance", "color_provenance", "applicability", "uncertainty", "alpha_interval")
    if origin["mode"] == "authored-layer":
        path, data = _pinned_bytes(root, origin["authority_manifest"], "authored-layer authority manifest",
                                   "invalid-repair-spec", deadline=deadline)
        manifest = _load_json(data)
        _keys(manifest, {"schema", "authority", "reference", "layer", "maps", "channel_declarations"},
              "authored-layer authority manifest", "invalid-repair-spec")
        if manifest["schema"] != "ios-icon-studio-region-repair-authority-1.0":
            _error("invalid-repair-spec", "Authored-layer authority manifest schema is invalid")
        if manifest["authority"] not in {"user-confirmed", "agent-proposed"}:
            _error("invalid-repair-spec", "Authored-layer authority must be explicit")
        _text(manifest["reference"], "authority manifest reference", "invalid-repair-spec", 512)
        layer_ref = _reference(manifest["layer"], "authority manifest layer", "invalid-repair-spec")
        if layer_ref != target["rgba"]:
            _error("source-hash-mismatch", "Authority manifest layer must match the pinned target RGBA")
        maps = _keys(manifest["maps"], set(map_names), "authority manifest maps", "invalid-repair-spec")
        for name in map_names:
            if _reference(maps[name], f"authority manifest {name}", "invalid-repair-spec") != target[name]:
                _error("source-hash-mismatch", "Authority manifest maps must match every pinned target map")
        declarations = _keys(manifest["channel_declarations"], {"alpha", "straight_color"},
                             "authority manifest channel declarations", "invalid-repair-spec")
        _keys(declarations["alpha"], {"provenance_map", "applicability_bit", "uncertainty_channel", "interval_map"},
              "alpha channel declaration", "invalid-repair-spec")
        _keys(declarations["straight_color"], {"provenance_map", "applicability_bit", "uncertainty_channel", "interval_map"},
              "straight-color channel declaration", "invalid-repair-spec")
        expected = {
            "alpha": {"provenance_map": "alpha_provenance", "applicability_bit": 2,
                      "uncertainty_channel": 0, "interval_map": "alpha_interval"},
            "straight_color": {"provenance_map": "color_provenance", "applicability_bit": 4,
                               "uncertainty_channel": 2, "interval_map": None},
        }
        if declarations != expected:
            _error("invalid-repair-spec", "Authority manifest channel declarations are inconsistent")
        return {"mode": "authored-layer", "path": path, "sha256": sha256_bytes(data), "bytes": len(data),
                "authority": manifest["authority"], "reference": manifest["reference"]}

    report_path, report_bytes = _pinned_bytes(root, origin["report"], "B2 extraction report",
                                              "invalid-repair-spec", limit=8 * 1024 * 1024,
                                              deadline=deadline)
    report = _load_json(report_bytes)
    if report.get("schema") != "ios-icon-studio-layer-extraction-report-1.0" or report.get("operation") != "image.layer-extract.v1":
        _error("invalid-repair-spec", "B2 report must identify the accepted layer-extraction operation and schema")
    report_object = report.get("object")
    pinned_object = next((item for item in object_map["objects"] if item["id"] == target["object_id"]), None)
    if (pinned_object is None or not isinstance(report_object, dict) or
            any(report_object.get(key) != pinned_object.get(key)
                for key in ("id", "semantic_role", "authority", "authority_reference")) or
            report.get("numeric_space") != spec["numeric_space"] or report.get("native_depth") != depth or
            report.get("status") not in {"partial", "succeeded"} or
            report.get("delivery_state") not in {"review-only-partial", "engineering-derived-not-accepted"} or
            (report.get("status"), report.get("delivery_state")) not in {
                ("partial", "review-only-partial"), ("succeeded", "engineering-derived-not-accepted")} or
            report.get("native_compile") != "not-run" or
            report.get("owner_visual_acceptance") != "not-evaluated" or
            report.get("registration") != {"kind": "identity-1-to-1", "dx": 0, "dy": 0,
                                             "canvas": {"width": width, "height": height}}):
        _error("source-hash-mismatch", "B2 report object, space, depth or canvas does not match the B3 target")
    if (not isinstance(report.get("algorithm"), dict) or
            report["algorithm"].get("id") != report.get("method") or
            report.get("method") not in {"known-fb-projection", "supplied-alpha", "local-trusted-projection"} or
            report["algorithm"].get("version") != ("1.1.0" if report.get("method") == "local-trusted-projection" else "1.0.0")):
        _error("invalid-repair-spec", "B2 report algorithm and method declarations do not agree")
    if report.get("provenance_codes") != {"unknown": 0, "inferred": 85, "derived": 170, "measured": 255}:
        _error("invalid-repair-map", "B2 report provenance code meanings are not the accepted B2 contract")
    applicability_encoding = report.get("applicability_encoding", {})
    if (applicability_encoding.get("bits") != {"bit0": "in-scope", "bit1": "alpha-applicable",
                                                "bit2": "straight-color-applicable"} or
            applicability_encoding.get("outside_scope") != 0 or
            applicability_encoding.get("zero_alpha_color_not_applicable") != 3 or
            applicability_encoding.get("both_channels_applicable") != 7):
        _error("invalid-repair-map", "B2 applicability encoding does not match the accepted scope/channel codes")
    uncertainty_encoding = report.get("uncertainty_encoding", {})
    if (uncertainty_encoding.get("unknown_or_unbounded") != 254 or
            uncertainty_encoding.get("saturation") != 255 or
            uncertainty_encoding.get("finite_max_code") != 253 or
            uncertainty_encoding.get("report_values_are_authoritative") is not True):
        _error("invalid-repair-map", "B2 uncertainty encoding does not distinguish unknown from finite saturation")
    interval_encoding = report.get("alpha_interval_encoding", {})
    if (interval_encoding.get("file") != "alpha-interval.png" or interval_encoding.get("depth") != depth or
            interval_encoding.get("unknown") != "ignore interval pixels where alpha provenance is zero"):
        _error("invalid-repair-map", "B2 alpha-interval encoding does not define unknown-alpha interval handling")
    inputs = report.get("inputs")
    required_inputs = {"spec", "object_map", "source", "trimap"}
    allowed_inputs = required_inputs | {"foreground", "background", "supplied_alpha"}
    if (not isinstance(inputs, dict) or not required_inputs.issubset(inputs) or
            not set(inputs).issubset(allowed_inputs)):
        _error("invalid-repair-spec", "B2 report input records do not match the accepted extraction contract")
    input_references = {}
    input_documents = {}
    for name, record in inputs.items():
        record = _keys(record, {"path", "sha256", "bytes"}, f"B2 {name} input record", "invalid-repair-spec")
        if type(record["bytes"]) is not int or record["bytes"] < 0:
            _error("invalid-repair-spec", f"B2 {name} input byte count is invalid")
        reference = _reference({"path": record["path"], "sha256": record["sha256"]},
                               f"B2 {name} input", "invalid-repair-spec")
        _, data = _pinned_bytes(root, reference, f"B2 {name} input", "source-hash-mismatch",
                                limit=MAX_AGGREGATE_INPUT_BYTES, deadline=deadline)
        if len(data) != record["bytes"]:
            _error("source-hash-mismatch", f"B2 report {name} input byte count does not match its pinned file")
        input_references[name] = reference
        if name == "spec":
            input_documents[name] = _load_json(data)
    extraction_spec = input_documents.get("spec")
    if (not isinstance(extraction_spec, dict) or
            extraction_spec.get("schema") != "ios-icon-studio-layer-extraction-spec-1.0" or
            extraction_spec.get("object_id") != target["object_id"] or
            extraction_spec.get("numeric_space") != spec["numeric_space"] or
            extraction_spec.get("space_authority") != report.get("space_authority") or
            extraction_spec.get("method") != report.get("method") or
            extraction_spec.get("parameters") != report.get("parameters")):
        _error("source-hash-mismatch", "B2 report does not match its pinned extraction specification")
    expected_inputs = {
        "object_map": _reference(extraction_spec.get("object_map"), "B2 extraction object map", "invalid-repair-spec"),
        "source": object_map["source"],
        "trimap": _reference(extraction_spec.get("trimap"), "B2 extraction trimap", "invalid-repair-spec"),
    }
    if expected_inputs["object_map"] != _reference(spec["object_map"], "B3 object map", "invalid-repair-spec"):
        _error("source-hash-mismatch", "B2 extraction specification object map differs from the B3 object map")
    parameters = extraction_spec.get("parameters")
    if not isinstance(parameters, dict):
        _error("invalid-repair-spec", "B2 extraction parameters are malformed")
    if extraction_spec["method"] == "supplied-alpha":
        expected_inputs["supplied_alpha"] = _reference(
            parameters.get("alpha"), "B2 supplied alpha", "invalid-repair-spec")
    for name in ("foreground", "background"):
        model = parameters.get(name)
        if isinstance(model, dict) and model.get("kind") == "aligned-image":
            expected_inputs[name] = _reference(model.get("source"), f"B2 {name} image", "invalid-repair-spec")
    if set(inputs) != {"spec", *expected_inputs}:
        _error("invalid-repair-spec", "B2 report input inventory differs from its pinned extraction specification")
    for name, expected_ref in expected_inputs.items():
        record = inputs[name]
        if input_references[name] != expected_ref or type(record["bytes"]) is not int:
            _error("source-hash-mismatch", f"B2 report {name} is not bound to its extraction input")
    if input_references["spec"] == input_references["object_map"]:
        _error("invalid-repair-spec", "B2 extraction specification and object map cannot share an input reference")
    output_names = {"layer.png": "rgba", "alpha-provenance.png": "alpha_provenance",
                    "color-provenance.png": "color_provenance", "applicability.png": "applicability",
                    "uncertainty.png": "uncertainty", "alpha-interval.png": "alpha_interval",
                    "reason.png": None}
    outputs = report.get("outputs")
    if not isinstance(outputs, list) or len(outputs) != len(output_names):
        _error("invalid-repair-spec", "B2 report must pin its exact RGBA, provenance, applicability, uncertainty, interval and reason outputs")
    records = {}
    reason_samples = None
    report_directory = str(Path(report_path).parent)
    for record in outputs:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "bytes"}:
            _error("invalid-repair-spec", "B2 output record is malformed")
        name = record["path"]
        if (not isinstance(name, str) or name not in output_names or name in records or
                type(record["bytes"]) is not int or record["bytes"] < 0 or
                not isinstance(record["sha256"], str)):
            _error("invalid-repair-spec", "B2 output records must be unique and use the accepted artifact names")
        actual_path = (Path(report_directory) / name).as_posix()
        data = read_bounded(checked_path(root, actual_path), MAX_AGGREGATE_INPUT_BYTES)
        if len(data) != record["bytes"] or sha256_bytes(data) != record["sha256"]:
            _error("source-hash-mismatch", "B2 output artifact bytes differ from the pinned report record")
        if name == "reason.png":
            reason_facts, reason_samples = decode_png(data)
            if (reason_facts["width"], reason_facts["height"], reason_facts["bit_depth"],
                    reason_facts["color_type"]) != (width, height, 8, 2):
                _error("invalid-repair-map", "B2 reason map has the wrong native canvas or encoding")
        target_name = output_names[name]
        if target_name is not None and target[target_name] != {"path": actual_path, "sha256": record["sha256"]}:
            _error("source-hash-mismatch", "B3 target artifact does not exactly match its B2 report output record")
        records[name] = record
    if set(records) != set(output_names):
        _error("invalid-repair-spec", "B2 report is missing a required output record")
    counts, reasons, reason_codes = report.get("counts"), report.get("reason_counts"), report.get("reason_codes")
    if (not isinstance(counts, dict) or set(counts) != _B2_COUNT_KEYS or
            not isinstance(reasons, dict) or set(reasons) != set(_B2_REASON_CODES) or
            reason_codes != _B2_REASON_CODES or
            any(type(value) is not int or value < 0 for value in reasons.values()) or
            any(type(value) is not int or value < 0 for value in counts.values())):
        _error("invalid-repair-spec", "B2 counts and reason codes do not match the accepted extraction contract")
    if pinned_trimap is None or pinned_trimap[0] != input_references["trimap"]:
        _error("source-hash-mismatch", "B2 trimap identity differs from resource preflight")
    trimap = pinned_trimap[1]
    reason_histogram = {name: 0 for name in _B2_REASON_CODES}
    reason_names = {code: name for name, code in _B2_REASON_CODES.items()}
    for index in range(width * height):
        if index % 8192 == 0:
            _check_time(deadline)
        triplet = reason_samples[index * 3:index * 3 + 3]
        reason = triplet[0]
        if triplet[0] != triplet[1] or triplet[1] != triplet[2] or reason not in _B2_REASON_CODES.values():
            _error("invalid-repair-map", "B2 reason map contains a nonreplicated or undeclared reason code")
        trimap_value = trimap[index]
        if trimap_value in {64, 128}:
            reason_histogram[reason_names[reason]] += 1
        elif reason != _B2_REASON_CODES["none"]:
            _error("invalid-repair-map", "B2 known trimap endpoints must retain the none reason code")
    if reasons != reason_histogram:
        _error("invalid-repair-map", "B2 reason counts do not exactly match eligible and outside-scope reason-map samples")
    return {"mode": "b2-extraction-report", "path": report_path, "sha256": sha256_bytes(report_bytes),
            "bytes": len(report_bytes), "report": report, "report_directory": report_directory,
            "output_records": records, "reason_samples": reason_samples, "trimap": trimap}


def _read_native(samples: bytes | bytearray, pixel: int, channels: int, depth: int, channel: int) -> int:
    offset = (pixel * channels + channel) * (depth // 8)
    if depth == 8:
        return samples[offset]
    return (samples[offset] << 8) | samples[offset + 1]


def _write_native(samples: bytearray, pixel: int, channels: int, depth: int, channel: int, value: int) -> None:
    offset = (pixel * channels + channel) * (depth // 8)
    if depth == 8:
        samples[offset] = value
    else:
        samples[offset] = value >> 8
        samples[offset + 1] = value & 255


def _triplet(sample: bytes | bytearray, index: int, channels: int, depth: int) -> tuple[int, int, int]:
    return tuple(_read_native(sample, index, channels, depth, c) for c in range(3))


def _binary_mask(root: Path, reference: object, label: str, width: int, height: int,
                 deadline: float, metadata_budget: int) -> dict:
    return _mask(root, _reference(reference, label, "invalid-repair-spec"), label, width, height,
                 deadline, width * height * 3, metadata_budget)


def _reference_inventory(root: Path, references: list[dict], deadline: float) -> dict[str, dict]:
    inventory: dict[str, dict] = {}
    total = 0
    for reference in references:
        _check_time(deadline)
        ref = _reference(reference, "repair input reference", "invalid-repair-spec")
        prior = inventory.get(ref["path"])
        if prior is not None:
            if prior["sha256"] != ref["sha256"]:
                _error("source-hash-mismatch", "One input path was pinned to conflicting digests")
            continue
        path = checked_path(root, ref["path"])
        encoded_bytes = path.stat().st_size
        total += encoded_bytes
        if total > MAX_AGGREGATE_INPUT_BYTES:
            _error("limit-exceeded", "Repair aggregate encoded inputs exceed 128 MiB",
                   {"encoded_bytes": total, "maximum": MAX_AGGREGATE_INPUT_BYTES})
        inventory[ref["path"]] = {"sha256": ref["sha256"], "encoded_bytes": encoded_bytes}
    return inventory


def _read_geometry(spec: dict, root: Path, width: int, height: int, depth: int,
                   deadline: float, geometry_masks: dict,
                   metadata_budget: int = MAX_RETAINED_METADATA_BYTES,
                   preloaded_masks: dict[str, dict] | None = None,
                   work_budget: _SharedWorkBudget | None = None) -> tuple[array, int]:
    geometry = spec["operation"]["geometry"]
    count = width * height
    coverage = array("H", [0]) * count
    shared_work = work_budget or _SharedWorkBudget()
    if geometry["kind"] == "support-mask":
        reference = _reference(geometry["support_mask"], "supplied geometry support mask", "invalid-repair-spec")
        record = (preloaded_masks or {}).get(reference["path"])
        if record is not None:
            if record["sha256"] != reference["sha256"]:
                _error("source-hash-mismatch", "Preloaded geometry mask does not match its pinned reference")
        else:
            record = _binary_mask(root, reference, "supplied geometry support mask", width, height,
                                  deadline, metadata_budget)
        geometry_masks["geometry"] = record
        shared_work.charge(count, "geometry", "Support-mask geometry validation")
        maximum = (1 << depth) - 1
        for i, value in enumerate(record["values"]):
            if i % 65536 == 0:
                _check_time(deadline)
            coverage[i] = maximum if value else 0
        return coverage, 0
    rings = geometry["rings"]
    total_vertices = sum(len(ring) for ring in rings)
    if total_vertices > MAX_GEOMETRY_VERTICES:
        _error("limit-exceeded", "Geometry exceeds the total vertex limit")
    sample_work = count * 64 * total_vertices
    shared_work.charge(sample_work, "geometry", "Supplied contour rasterization")
    maximum = (1 << depth) - 1
    samples_used = 0
    for y in range(height):
        if y % 8 == 0:
            _check_time(deadline)
        for x in range(width):
            covered = 0
            for sy in range(8):
                py = 16 * y + 1 + 2 * sy
                for sx in range(8):
                    px = 16 * x + 1 + 2 * sx
                    inside = False
                    for ring in rings:
                        previous = ring[-1]
                        ring_inside = False
                        for current in ring:
                            x0, y0 = previous
                            x1, y1 = current
                            if (y0 > py) != (y1 > py):
                                lhs = (px - x0) * (y1 - y0)
                                rhs = (x1 - x0) * (py - y0)
                                if (lhs < rhs if y1 > y0 else lhs > rhs):
                                    ring_inside = not ring_inside
                            previous = current
                        if ring_inside:
                            inside = not inside
                    covered += int(inside)
                    samples_used += 1
            coverage[y * width + x] = _half_up(covered * maximum, 64)
    return coverage, samples_used


def _working_color(rgb: tuple[int, int, int], maximum: int, space: str) -> tuple[float, float, float]:
    values = tuple(channel / maximum for channel in rgb)
    return tuple(_decode_srgb(value) for value in values) if space == "linear-srgb" else values


def _stored_color(values: tuple[float, float, float], maximum: int, space: str) -> tuple[int, int, int]:
    if any(not math.isfinite(value) or value < 0.0 or value > 1.0 for value in values):
        _error("gamut-violation", "A requested repair prediction lies outside the declared numeric gamut")
    encoded = tuple(_encode_srgb(value) for value in values) if space == "linear-srgb" else values
    return tuple(_round_code(value, maximum) for value in encoded)


def _matrix_solve3(matrix: list[list[float]], values: list[float]) -> list[float] | None:
    augmented = [list(row) + [values[index]] for index, row in enumerate(matrix)]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) < 1e-14:
            return None
        augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        augmented[column] = [entry / divisor for entry in augmented[column]]
        for row in range(3):
            if row == column:
                continue
            factor = augmented[row][column]
            if factor:
                augmented[row] = [augmented[row][index] - factor * augmented[column][index] for index in range(4)]
    return [augmented[row][3] for row in range(3)]


def _condition_inf3(matrix: list[list[float]]) -> float:
    inverse_columns = []
    for column in range(3):
        basis = [1.0 if index == column else 0.0 for index in range(3)]
        solution = _matrix_solve3(matrix, basis)
        if solution is None:
            return math.inf
        inverse_columns.append(solution)
    inverse = [[inverse_columns[column][row] for column in range(3)] for row in range(3)]
    norm_matrix = max(sum(abs(value) for value in row) for row in matrix)
    norm_inverse = max(sum(abs(value) for value in row) for row in inverse)
    return norm_matrix * norm_inverse


def _neighbor_indices(index: int, width: int, height: int):
    x, y = index % width, index // width
    if y > 0:
        yield index - width
    if x > 0:
        yield index - 1
    if x + 1 < width:
        yield index + 1
    if y + 1 < height:
        yield index + width


def _manhattan_distance_field(donors: bytearray, width: int, height: int,
                              limit: float, deadline: float) -> bytearray:
    """Conservative nearest-donor distance field; Manhattan distance never understates Euclidean distance."""
    count = width * height
    cap = min(255, math.ceil(limit) + 1)
    distances = bytearray([cap]) * count
    for index, value in enumerate(donors):
        if value:
            distances[index] = 0
    for y in range(height):
        if y % 32 == 0:
            _check_time(deadline)
        row = y * width
        for x in range(width):
            index = row + x
            best = distances[index]
            if y and distances[index - width] + 1 < best:
                best = distances[index - width] + 1
            if x and distances[index - 1] + 1 < best:
                best = distances[index - 1] + 1
            distances[index] = best
    for y in range(height - 1, -1, -1):
        if y % 32 == 0:
            _check_time(deadline)
        row = y * width
        for x in range(width - 1, -1, -1):
            index = row + x
            best = distances[index]
            if y + 1 < height and distances[index + width] + 1 < best:
                best = distances[index + width] + 1
            if x + 1 < width and distances[index + 1] + 1 < best:
                best = distances[index + 1] + 1
            distances[index] = best
    return distances


def _trusted_donors(target: dict, layer: dict, support: bytearray | None,
                    donor_mask: dict, depth: int, space: str, width: int,
                    deadline: float, upper_layers: list[dict]) -> tuple[list[tuple[int, int, tuple[float, float, float]]], bytearray]:
    count = width * layer["facts"]["height"]
    if len(donor_mask["values"]) != count:
        _error("invalid-mask", "Donor mask dimensions do not match the repair canvas")
    donors = []
    donor_bits = bytearray(count)
    maximum = (1 << depth) - 1
    alpha_provenance = target["alpha_provenance"]["samples"]
    provenance = target["color_provenance"]["samples"]
    applicability = target["applicability"]["samples"]
    uncertainty = target["uncertainty"]["samples"]
    facts = layer["facts"]
    for index, mask_value in enumerate(donor_mask["values"]):
        if not mask_value:
            continue
        if support is not None and not support[index]:
            _error("insufficient-trusted-support", "A declared donor lies outside its authoritative object support")
        x, y = index % width, index // width
        alpha = _sample(layer, x, y)[3]
        if (alpha_provenance[index * 3] not in {PROVENANCE_DERIVED, PROVENANCE_MEASURED} or
                provenance[index * 3] != PROVENANCE_MEASURED or
                applicability[index * 3] != 7 or uncertainty[index * 3 + 2] != 0 or alpha == 0):
            _error("insufficient-trusted-support", "Every donor must have authoritative alpha, measured applicable color, visible support, and zero straight-color uncertainty",
                   {"pixel": [x, y]})
        if _transmission_at(upper_layers, index, width, maximum) == 0.0:
            _error("insufficient-trusted-support", "Hidden donor samples cannot authorize a color prediction",
                   {"pixel": [x, y]})
        rgb = _triplet(layer["samples"], index, facts["channels"], depth)
        donors.append((x, y, _working_color(rgb, maximum, space)))
        donor_bits[index] = 1
        if len(donors) > MAX_TRUSTED_DONORS:
            _error("limit-exceeded", "Trusted donor samples exceed the deterministic 65536-sample cap")
    return donors, donor_bits


def _fit_affine(donors: list[tuple[int, int, tuple[float, float, float]]], width: int,
                height: int, depth: int, parameters: dict) -> tuple[list[list[float]], tuple[float, float], float, float, float]:
    if len(donors) < max(6, parameters["min_samples"]):
        _error("insufficient-trusted-support", "Affine fill has fewer than the declared minimum trusted donors",
               {"donor_count": len(donors), "minimum": max(6, parameters["min_samples"])})
    scale = max(width, height)
    origin = ((width - 1) / 2, (height - 1) / 2)
    rows = []
    gram = [[0.0] * 3 for _ in range(3)]
    for x, y, color in donors:
        row = [1.0, (x - origin[0]) / scale, (y - origin[1]) / scale]
        rows.append((row, color))
        for r in range(3):
            for c in range(3):
                gram[r][c] += row[r] * row[c]
    condition = _condition_inf3(gram)
    if not math.isfinite(condition) or condition > parameters["max_condition"]:
        _error("affine-ill-conditioned", "Affine donor geometry is rank deficient or exceeds its declared condition limit",
               {"condition_inf": condition, "maximum": parameters["max_condition"]})
    coefficients = []
    maximum_residual = 0.0
    for channel in range(3):
        rhs = [0.0, 0.0, 0.0]
        for row, color in rows:
            for index in range(3):
                rhs[index] += row[index] * color[channel]
        solved = _matrix_solve3(gram, rhs)
        if solved is None:
            _error("affine-ill-conditioned", "Affine donor fit has no stable full-rank solution")
        coefficients.append(solved)
    for row, color in rows:
        for channel in range(3):
            prediction = sum(coefficients[channel][i] * row[i] for i in range(3))
            maximum_residual = max(maximum_residual, abs(prediction - color[channel]))
    maximum = (1 << depth) - 1
    residual_limit = min(parameters["max_fit_residual"], 4 / maximum)
    if maximum_residual > residual_limit + 1e-12:
        _error("affine-model-residual", "Affine donor residual exceeds the preregistered native-depth bound",
               {"maximum_residual": maximum_residual, "maximum_allowed": residual_limit})
    return coefficients, origin, scale, maximum_residual, condition


def _harmonic_values(domain: list[int], donor_values: dict[int, tuple[float, float, float]],
                     width: int, height: int, max_iterations: int, max_work: int,
                     maximum: int, deadline: float,
                     work_budget: _SharedWorkBudget | None = None,
                     components: list[dict] | None = None) -> tuple[dict[int, tuple[float, float, float]], int, int, float]:
    shared_work = work_budget or _SharedWorkBudget()
    if len(domain) > MAX_HARMONIC_PIXELS:
        _error("limit-exceeded", "Harmonic repair exceeds 262144 editable pixels")
    validation_visits = 8 * len(domain)
    storage_residual_visits = (9 if components is not None else 4) * len(domain)
    if validation_visits + storage_residual_visits >= max_work:
        _error("limit-exceeded", "Harmonic boundary and connectivity checks exceed the neighbor-visit budget",
               {"estimated_neighbor_visits": validation_visits, "maximum": max_work})
    shared_work.charge(validation_visits, "harmonic", "Harmonic boundary and connectivity validation")
    domain_set = set(domain)
    validation_pixels = 0
    for index in domain:
        validation_pixels += 1
        if validation_pixels % 8192 == 0:
            _check_time(deadline)
        neighbors = list(_neighbor_indices(index, width, height))
        if len(neighbors) != 4:
            _error("no-trusted-boundary", "Harmonic domains touching canvas edges require explicit boundary support")
        for neighbor in neighbors:
            if neighbor not in domain_set and neighbor not in donor_values:
                _error("no-trusted-boundary", "Every harmonic domain boundary sample must be an explicit trusted donor",
                       {"pixel": [index % width, index // width], "boundary_pixel": [neighbor % width, neighbor // width]})
    remaining = set(domain)
    values: dict[int, list[float]] = {}
    ranges = {}
    for seed in sorted(domain):
        if seed not in remaining:
            continue
        remaining.remove(seed)
        queue = deque([seed])
        component = []
        boundary = set()
        while queue:
            current = queue.popleft()
            component.append(current)
            if len(component) % 8192 == 0:
                _check_time(deadline)
            for neighbor in _neighbor_indices(current, width, height):
                if neighbor in donor_values:
                    boundary.add(neighbor)
                elif neighbor in remaining:
                    remaining.remove(neighbor)
                    queue.append(neighbor)
        if not boundary:
            _error("no-trusted-boundary", "A harmonic connected component has no trusted Dirichlet boundary")
        boundary_values = [donor_values[index] for index in sorted(boundary)]
        limits = tuple((min(channel), max(channel)) for channel in zip(*boundary_values))
        initial = [low if low == high else math.fsum(channel) / len(boundary_values)
                   for (low, high), channel in zip(limits, zip(*boundary_values))]
        if components is not None:
            components.append({"pixels": component, "boundary_count": len(boundary), "working_range": limits})
        for index in component:
            if index % 8192 == 0:
                _check_time(deadline)
            values[index] = list(initial)
            ranges[index] = limits
    work_per_iteration = 8 * len(domain)
    available_local = max_work - validation_visits - storage_residual_visits
    available_shared = shared_work.remaining - storage_residual_visits
    iteration_limit = min(max_iterations, available_local // max(1, work_per_iteration),
                          available_shared // max(1, work_per_iteration))
    if iteration_limit < 1:
        _error("limit-exceeded", "Shared harmonic work budget cannot cover validation, one solver sweep, and post-storage residual")
    residual = math.inf
    visits = validation_visits
    iterations = 0
    threshold = 0.1 / maximum
    ordered_domain = sorted(domain, key=lambda index: (index // width, index % width))
    for iteration in range(iteration_limit):
        _check_time(deadline)
        shared_work.charge(work_per_iteration, "harmonic", "Harmonic solve and pre-storage residual")
        for index in ordered_domain:
            neighbors = list(_neighbor_indices(index, width, height))
            for channel, (low, high) in enumerate(ranges[index]):
                if low == high:
                    continue
                total = 0.0
                for neighbor in neighbors:
                    total += values[neighbor][channel] if neighbor in domain_set else donor_values[neighbor][channel]
                values[index][channel] = total / 4.0
            visits += 4
        iterations = iteration + 1
        residual = 0.0
        for index in ordered_domain:
            neighbors = list(_neighbor_indices(index, width, height))
            visits += 4
            for channel in range(3):
                total = sum(values[neighbor][channel] if neighbor in domain_set else donor_values[neighbor][channel]
                            for neighbor in neighbors)
                residual = max(residual, abs(4 * values[index][channel] - total))
        if residual < threshold:
            break
    if not residual < threshold:
        _error("not-converged", "Harmonic solve did not meet its strict pre-storage residual gate",
               {"iterations": iterations, "neighbor_visits": visits, "residual": residual, "maximum": threshold})
    result = {}
    for index, color in values.items():
        for channel in range(3):
            low, high = ranges[index][channel]
            if color[channel] < low - 1e-12 or color[channel] > high + 1e-12:
                _error("harmonic-maximum-principle-failed", "Harmonic result exceeded its trusted boundary range")
        result[index] = tuple(color)
    return result, iterations, visits, residual


def _predict_colors(domain: list[int], target: dict, layer: dict, donor_mask: dict | None,
                    support: bytearray | None, fill: dict, depth: int, space: str,
                    width: int, height: int, edit_bits: bytearray,
                    deadline: float, upper_layers: list[dict],
                    work_budget: _SharedWorkBudget | None = None) -> tuple[dict[int, tuple[int, int, int]], dict]:
    maximum = (1 << depth) - 1
    if not domain:
        _error("insufficient-trusted-support", "The authorized operation has no applicable color pixels to repair")
    if fill["method"] == "constant" and fill["explicit_rgb"] is not None:
        if any(value > maximum for value in fill["explicit_rgb"]):
            _error("invalid-repair-spec", "Explicit native color exceeds the declared target depth")
        native = tuple(fill["explicit_rgb"])
        return {index: native for index in domain}, {
            "fit_samples": 0, "fit_residual": 0.0, "condition": None,
            "harmonic_iterations": 0, "neighbor_visits": 0, "harmonic_residual": None,
            "harmonic_residual_post_storage": None,
            "maximum_donor_distance": None}
    assert donor_mask is not None
    donors, donor_bits = _trusted_donors(target, layer, support, donor_mask, depth, space, width,
                                         deadline, upper_layers)
    donor_count = sum(donor_bits)
    if donor_count < fill["min_samples"]:
        _error("insufficient-trusted-support", "Donor mask contains fewer than min_samples trusted samples",
               {"donor_count": donor_count, "minimum": fill["min_samples"]})
    if any(edit_bits[index] and donor_bits[index] for index in range(len(edit_bits))):
        _error("geometry-mismatch", "Trusted donor samples must be disjoint from the declared edit mask")
    donor_values = {y * width + x: color for x, y, color in donors}
    stats = {"fit_samples": len(donors), "fit_residual": 0.0, "condition": None,
             "harmonic_iterations": 0, "neighbor_visits": 0, "harmonic_residual": None,
             "harmonic_residual_post_storage": None,
             "maximum_donor_distance": None}
    if fill["method"] == "constant":
        unique = {color for _, _, color in donors}
        if len(unique) != 1:
            _error("constant-model-conflict", "A constant donor fill requires one exact common trusted color")
        native = _stored_color(next(iter(unique)), maximum, space)
        return {index: native for index in domain}, stats
    if fill["method"] == "affine":
        coefficients, origin, scale, residual, condition = _fit_affine(donors, width, height, depth, fill)
        distances = _manhattan_distance_field(donor_bits, width, height, fill["max_donor_distance"], deadline)
        colors = {}
        maximum_distance = 0
        for index in domain:
            distance = distances[index]
            maximum_distance = max(maximum_distance, distance)
            if distance < 0 or distance > fill["max_donor_distance"]:
                _error("insufficient-trusted-support", "Affine prediction exceeds the conservative Manhattan donor-distance limit",
                       {"pixel": [index % width, index // width], "distance": distance,
                        "maximum": fill["max_donor_distance"]})
            x, y = index % width, index // width
            row = (1.0, (x - origin[0]) / scale, (y - origin[1]) / scale)
            color = tuple(sum(coefficients[channel][i] * row[i] for i in range(3)) for channel in range(3))
            colors[index] = _stored_color(color, maximum, space)
        stats.update({"fit_residual": residual, "condition": condition, "maximum_donor_distance": maximum_distance})
        return colors, stats
    components = []
    harmonic, iterations, visits, residual = _harmonic_values(domain, donor_values, width, height,
                                                               fill["max_iterations"], fill["max_neighbor_visits"],
                                                               maximum, deadline, work_budget, components)
    colors = {index: _stored_color(color, maximum, space) for index, color in harmonic.items()}
    domain_set = set(domain)
    stored_values = {index: _working_color(color, maximum, space) for index, color in colors.items()}
    stored_residual = 0.0
    component_reports = []
    (work_budget or _SharedWorkBudget()).charge(9 * len(domain), "harmonic",
                                               "Post-storage harmonic residual and native range")
    for component in components:
        pixels = component["pixels"]
        limits = component["working_range"]
        lows = _stored_color(tuple(low for low, _ in limits), maximum, space)
        highs = _stored_color(tuple(high for _, high in limits), maximum, space)
        before = after = 0.0
        for ordinal, index in enumerate(pixels):
            if ordinal % 8192 == 0:
                _check_time(deadline)
            neighbors = tuple(_neighbor_indices(index, width, height))
            for channel in range(3):
                if not lows[channel] <= colors[index][channel] <= highs[channel]:
                    _error("harmonic-maximum-principle-failed",
                           "Stored harmonic sample exceeded its local native boundary range")
                for field, is_stored in ((harmonic, False), (stored_values, True)):
                    total = sum(field[neighbor][channel] if neighbor in domain_set
                                else donor_values[neighbor][channel] for neighbor in neighbors)
                    error = abs(4 * field[index][channel] - total)
                    if is_stored:
                        after = max(after, error)
                    else:
                        before = max(before, error)
        stored_residual = max(stored_residual, after)
        if len(component_reports) < 256:
            component_reports.append({"first_index": pixels[0], "pixel_count": len(pixels),
                                      "boundary_count": component["boundary_count"],
                                      "native_minimum": lows, "native_maximum": highs,
                                      "constant_channels": [low == high for low, high in limits],
                                      "iterations": iterations, "residual": before,
                                      "post_storage_residual": after, "native_range_verified": True})
    visits += 9 * len(domain)
    if visits > fill["max_neighbor_visits"]:
        _error("limit-exceeded", "Harmonic post-storage residual exceeded the declared neighbor-visit budget")
    stats.update({"harmonic_iterations": iterations, "neighbor_visits": visits,
                  "harmonic_residual": residual,
                  "harmonic_residual_post_storage": stored_residual,
                  "harmonic_component_count": len(components),
                  "harmonic_components": component_reports})
    return colors, stats


def _validate_full_canvas(layer_set: dict, object_map: dict, source: dict) -> None:
    width, height = layer_set["width"], layer_set["height"]
    if object_map["canvas"] != {"width": width, "height": height}:
        _error("geometry-mismatch", "Object map and layer set canvases differ")
    registration = object_map["registration"]
    if registration["dx"] != 0 or registration["dy"] != 0:
        _error("unsupported-reference-transform", "Repair supports identity source registration only")
    if source["facts"]["width"] != width or source["facts"]["height"] != height:
        _error("geometry-mismatch", "Registered source must match the full layer-set canvas")
    for layer in layer_set["layers"]:
        facts = layer["facts"]
        if (facts["width"], facts["height"], layer["offset"]) != (width, height, (0, 0)):
            _error("unsupported-reference-transform", "Every repair layer must use full-canvas identity registration")


def _load_target_maps(root: Path, spec: dict, layer: dict, width: int, height: int,
                      depth: int, deadline: float, metadata_budget: int) -> tuple[dict, int]:
    target = spec["target"]
    maps = {}
    retained_metadata = 0
    for name in ("alpha_provenance", "color_provenance", "applicability", "uncertainty", "alpha_interval"):
        maps[name] = _load_map(root, target[name], name.replace("_", " "), width, height,
                               depth, deadline, metadata_budget - retained_metadata)
        retained_metadata += maps[name]["metadata_bytes"]
    _validate_provenance_maps(maps, layer, depth, width * height)
    return maps, retained_metadata


def _verify_b2_map_counts(root: Path, origin: dict, target_maps: dict, width: int, height: int,
                          depth: int, deadline: float, layer: dict, source: dict) -> int:
    if origin["mode"] != "b2-extraction-report":
        return 0
    count = width * height
    trimap = origin["trimap"]
    report = origin["report"]
    method = report["method"]
    parameters = report["parameters"]
    supplied = None
    if method == "supplied-alpha":
        supplied = _parse_b2_alpha(root, parameters["alpha"], width, height, depth, deadline)["values"]
    foreground = None
    if method != "supplied-alpha" and parameters.get("foreground") is not None:
        foreground = _parse_b2_color(root, parameters["foreground"], "B2 foreground",
                                     width, height, depth, report["numeric_space"], deadline)
        if foreground["kind"] == "aligned-image":
            _validate_space([source, foreground["record"]], report["numeric_space"])
    summary = report.get("uncertainty_summary")
    keys = ("maximum_alpha_radius", "maximum_premultiplied_radius", "maximum_straight_color_radius")
    if not isinstance(summary, dict) or any(key not in summary for key in keys):
        _error("invalid-repair-map", "B2 uncertainty summary is missing")
    maxima = tuple(summary[key] for key in keys)
    if any(value is not None and (type(value) not in (int, float) or not 0 <= value <= 2)
           for value in maxima):
        _error("invalid-repair-map", "B2 uncertainty maxima must be finite nonnegative radii or null")
    exact_alpha_maximum = None
    witness_count = 0
    witnessed = [False, False]
    states = [False, False]
    uncertainty = target_maps["uncertainty"]["samples"]
    intervals = target_maps["alpha_interval"]["samples"]
    maximum = (1 << depth) - 1
    app = target_maps["applicability"]["samples"]
    alpha_prov = target_maps["alpha_provenance"]["samples"]
    color_prov = target_maps["color_provenance"]["samples"]
    actual = {key: 0 for key in _B2_COUNT_KEYS}
    for index in range(count):
        if index % 8192 == 0:
            _check_time(deadline)
        trimap_value = trimap[index]
        applicability = app[index * 3]
        alpha_value = alpha_prov[index * 3]
        color_value = color_prov[index * 3]
        x, y = index % width, index // width
        rgba = _sample(layer, x, y)
        interval = _triplet(intervals, index, 3, depth)
        codes = tuple(uncertainty[index * 3:index * 3 + 3])
        reason = origin["reason_samples"][index * 3]
        if not _valid_b2_pixel(trimap_value, rgba, interval, codes, reason,
                               (applicability, alpha_value, color_value), method, parameters,
                               maximum, depth, supplied[index] if supplied is not None else None,
                               source, x, y):
            _error("invalid-repair-map", "B2 pixel contradicts its pinned extraction state",
                   {"pixel": [x, y], "trimap": trimap_value, "reason": reason})
        if foreground is not None and (trimap_value == 255 or (trimap_value == 128 and color_value)):
            if rgba[:3] != _b2_model_pixel(foreground, index):
                _error("invalid-repair-map", "Resolved B2 RGB differs from the pinned foreground",
                       {"pixel": [x, y]})
        if trimap_value == 128 and alpha_value:
            radius = max(interval[1] - interval[0], interval[2] - interval[1]) / maximum
            summary_radius = radius
            if method == "supplied-alpha" and color_value:
                center = rgba[3] / maximum
                declared = parameters["alpha_uncertainty_radius"]
                summary_radius = max(radius, center - max(0.0, center - declared),
                                     min(1.0, center + declared) - center)
            exact_alpha_maximum = (summary_radius if exact_alpha_maximum is None else
                                   max(exact_alpha_maximum, summary_radius))
            if color_value:
                witness_count += 1
                possible = _b2_uncertainty_witnesses(radius, rgba[3] / maximum, codes[1:], maxima[1:])
                if possible is None:
                    _error("invalid-repair-map", "Resolved B2 uncertainty radii are jointly inconsistent",
                           {"pixel": [x, y]})
                states[:] = True, True
                for channel, matches in enumerate(possible):
                    witnessed[channel] |= matches
            elif applicability == 3 and not (method == "supplied-alpha" and parameters["alpha_uncertainty_radius"] == 0):
                states[0] = True
                witnessed[0] |= maxima[1] == 0
        actual["outside_scope_pixels"] += int(trimap_value == 64)
        actual["scope_pixels"] += int(trimap_value != 64)
        actual["eligible_unknown_pixels"] += int(trimap_value == 128)
        actual["zero_alpha_color_not_applicable_pixels"] += int(applicability == 3)
        actual["inferred_alpha_pixels"] += int(alpha_value == PROVENANCE_INFERRED)
        actual["derived_alpha_pixels"] += int(alpha_value == PROVENANCE_DERIVED)
        actual["measured_alpha_pixels"] += int(alpha_value == PROVENANCE_MEASURED)
        actual["inferred_color_pixels"] += int(color_value == PROVENANCE_INFERRED)
        actual["derived_color_pixels"] += int(color_value == PROVENANCE_DERIVED)
        actual["measured_color_pixels"] += int(color_value == PROVENANCE_MEASURED)
        if trimap_value == 128:
            fully_resolved = ((applicability == 3 and alpha_value != PROVENANCE_UNKNOWN) or
                              (applicability == 7 and alpha_value != PROVENANCE_UNKNOWN and
                               color_value != PROVENANCE_UNKNOWN))
            actual["resolved_unknown_pixels"] += int(fully_resolved)
            actual["abstained_unknown_pixels"] += int(not fully_resolved)
            actual["unknown_alpha_pixels"] += int(applicability == 7 and alpha_value == PROVENANCE_UNKNOWN)
            actual["unknown_color_pixels"] += int(applicability == 7 and color_value == PROVENANCE_UNKNOWN)
            actual["resolved_alpha_pixels"] += int(applicability in {3, 7} and alpha_value != PROVENANCE_UNKNOWN)
            actual["resolved_color_pixels"] += int(applicability == 7 and color_value != PROVENANCE_UNKNOWN)
            actual["alpha_only_pixels"] += int(applicability == 7 and alpha_value != PROVENANCE_UNKNOWN and
                                                color_value == PROVENANCE_UNKNOWN)
    if maxima[0] != exact_alpha_maximum or any(
            present != (value is not None) or (present and not matches)
            for present, value, matches in zip(states, maxima[1:], witnessed)):
        _error("invalid-repair-map", "B2 uncertainty maxima contradict the pinned pixel states")
    expected_counts = origin["report"]["counts"]
    requires_partial = (actual["unknown_alpha_pixels"] or actual["unknown_color_pixels"] or
                        actual["inferred_alpha_pixels"] or actual["inferred_color_pixels"] or
                        report["object"]["authority"] != "user-confirmed" or
                        report["space_authority"] != "user-confirmed")
    if report["status"] != ("partial" if requires_partial else "succeeded"):
        _error("invalid-repair-map", "B2 report status contradicts the pinned pixel states and authority")
    if expected_counts != actual:
        mismatches = {key: {"reported": expected_counts.get(key), "measured": value}
                      for key, value in actual.items() if expected_counts.get(key) != value}
        _error("invalid-repair-map", "B2 report counts do not exactly match its pinned input and output maps",
               {"mismatches": mismatches})

    return witness_count


def _b2_uncertainty_witnesses(alpha_radius: float, alpha: float, codes: tuple,
                             maxima: tuple) -> tuple[bool, bool] | None:
    p_code, f_code = codes
    p_max, f_max = maxima
    if p_max is None or f_max is None or f_max > 0.08 or p_code > 253 or f_code > 80:
        return None

    def premult(radius):
        return alpha_radius + alpha * radius

    # Search the monotone binary64 serialization within the ceiling bins.
    # Padding only the bin search brackets by a few representable neighbors
    # accommodates the multiply-by-1000 rounding. The final witness is scored
    # with the actual B2 serialization, including the singleton zero bin.
    def lower_edge(code):
        return max(0.0, (code - 1) / 1000)

    low = lower_edge(f_code)
    for _ in range(4):
        low = math.nextafter(low, 0.0)
    high = min(f_max, 0.08, math.nextafter(f_code / 1000, math.inf))
    if low > high:
        return None

    def first_true(left, right, predicate):
        # Nonnegative binary64 bit patterns have the same order as their
        # values. Searching representations bounds each search to 63 steps.
        first = int.from_bytes(struct.pack(">d", left), "big")
        last = int.from_bytes(struct.pack(">d", right), "big")
        while first < last:
            middle = (first + last) // 2
            value = struct.unpack(">d", middle.to_bytes(8, "big"))[0]
            if predicate(value):
                last = middle
            else:
                first = middle + 1
        return struct.unpack(">d", first.to_bytes(8, "big"))[0]

    def reaches(radius):
        return (_b2_uncertainty_code(radius) >= f_code and
                _b2_uncertainty_code(premult(radius)) >= p_code)

    if not reaches(high):
        return None
    if not reaches(low):
        low = first_true(low, high, reaches)
    if (_b2_uncertainty_code(low) != f_code or _b2_uncertainty_code(premult(low)) != p_code
            or premult(low) > p_max):
        return None

    def valid(radius):
        return (0 <= radius <= f_max and _b2_uncertainty_code(radius) == f_code and
                _b2_uncertainty_code(premult(radius)) == p_code and premult(radius) <= p_max)

    # The reported maximum must be reachable. Inverting the affine
    # relation gives a bracket, but cancellation can move its endpoint
    # by more than an ulp of the straight radius. Search forward instead.
    best = min(f_max, 0.08, math.nextafter(f_code / 1000, math.inf))
    if premult(low) == p_max:
        p_witness = True
    elif _b2_uncertainty_code(p_max) != p_code or premult(best) < p_max:
        p_witness = False
    else:
        right = first_true(low, best, lambda radius: premult(radius) >= p_max)
        p_witness = valid(right) and premult(right) == p_max
    return p_witness, valid(f_max)


def _valid_b2_pixel(trimap: int, rgba: tuple, interval: tuple, uncertainty: tuple, reason: int,
                    authority: tuple, method: str, parameters: dict, maximum: int, depth: int,
                    supplied: int | None, source: dict, x: int, y: int) -> bool:
    app, alpha_prov, color_prov = authority
    zero = (0, 0, 0)
    rgb, alpha = rgba[:3], rgba[3]
    if trimap == 64:
        return (authority == (0, 0, 0) and rgba == (*zero, 0) and
                interval == zero and uncertainty == zero and reason == 1)
    if trimap == 0:
        return (authority == (3, 170, 0) and rgba == (*zero, 0) and
                interval == zero and uncertainty == zero and reason == 0)
    if trimap == 255:
        return (authority == (7, 170, 255) and rgba == (*_sample(source, x, y)[:3], maximum)
                and interval == (maximum,) * 3 and uncertainty == zero and reason == 0)

    alpha_only_reasons = {2}
    if method == "supplied-alpha":
        radius = parameters.get("alpha_uncertainty_radius")
        alpha_origin = parameters.get("alpha_origin")
        if (supplied is None or alpha != supplied or
                alpha_origin not in {"geometry-prior", "pinned-layer-data"} or
                type(radius) not in {int, float} or not 0 <= radius <= 0.08):
            return False
        center = alpha / maximum
        expected_interval = ((alpha,) * 3 if radius == 0 else
                             (_b2_floor_code(max(0.0, center - radius), depth), alpha,
                              _b2_ceil_code(min(1.0, center + radius), depth)))
        if interval != expected_interval:
            return False
        expected_alpha = 255 if alpha_origin == "pinned-layer-data" else 85
        expected_color = 170 if expected_alpha == 255 else 85
        alpha_only_reasons = {3, 4, 8}
    elif method == "known-fb-projection":
        expected_alpha = expected_color = 170
    else:
        expected_alpha = 85
        expected_color = 170 if parameters.get("foreground") else 85

    if alpha_prov == 0:
        failure_reasons = {2, 3, 4, 9} if method == "known-fb-projection" else set(range(2, 10))
        return (supplied is None and authority == (7, 0, 0) and rgba == (*zero, 0)
                and uncertainty == (254, 254, 254) and reason in failure_reasons)
    low, center, high = interval
    if alpha_prov != expected_alpha or not low <= center == alpha <= high:
        return False
    alpha_radius = max(center - low, high - center) / maximum
    if uncertainty[0] != _b2_uncertainty_code(alpha_radius):
        return False
    if method != "supplied-alpha" and alpha_radius > (0.02 if method == "known-fb-projection" else 0.08):
        return False
    if app == 3:
        return (alpha == high == color_prov == 0 and rgb == zero and uncertainty == zero
                and reason == (0 if supplied is not None else 2))
    if color_prov == 0:
        return (app == 7 and high > 0 and rgb == zero and uncertainty[1:] == (254, 254)
                and reason in alpha_only_reasons and (supplied is not None or alpha == 0))
    if not (app == 7 and alpha > 0 and color_prov == expected_color and reason == 0
            and uncertainty[1] != 254 and uncertainty[2] <= 80):
        return False
    if method == "known-fb-projection":
        return uncertainty[1:] == (uncertainty[0], 0)
    return uncertainty[1] >= uncertainty[0]


def _validate_map_semantics(target_maps: dict, layer: dict, width: int, height: int,
                            depth: int) -> None:
    # Keep a separate semantic pass so callers cannot accidentally load maps without validating them.
    _validate_provenance_maps(target_maps, layer, depth, width * height)


def _check_support_mask(mask: dict, layer: dict, width: int, height: int,
                        deadline: float, label: str) -> None:
    facts = layer["facts"]
    for index in range(width * height):
        if index % 65536 == 0:
            _check_time(deadline)
        alpha = _sample(layer, index % width, index // width)[3]
        if bool(mask["values"][index]) != (alpha > 0):
            _error("geometry-mismatch", f"{label} does not exactly match the target's decoded alpha-positive support",
                   {"pixel": [index % width, index // width]})


def _object_mask_references(object_map: dict, spec: dict) -> list[dict]:
    references = []
    for obj in object_map["objects"]:
        if obj["support_mask"] is not None:
            references.append(obj["support_mask"])
        references.extend(feature["mask"] for feature in obj["expected_features"])
    references.extend(region["mask"] for region in object_map["protected_regions"])
    if spec["operation"]["kind"] == "hidden-region-extension" and spec["operation"]["geometry"]["kind"] == "support-mask":
        references.append(spec["operation"]["geometry"]["support_mask"])
    if spec["operation"]["kind"] == "opaque-underlap":
        union = spec["operation"]["opaque_union"]["id"]
        for obj in object_map["objects"]:
            if obj["opaque_union"] == union and obj["support_mask"] is not None:
                references.append(obj["support_mask"])
    references.extend(spec["protection"]["layer_samples"])
    references.extend(spec["protection"]["composite"])
    references.extend(spec["protection"]["forbidden_supports"])
    references.append(spec["edit_mask"])
    fill = spec["color_fill"]
    if fill["donor_mask"] is not None:
        references.append(fill["donor_mask"])
    references.extend(item["visibility_mask"] for item in spec["exposure_scenarios"])
    if spec["source_error_authorization"] is not None:
        references.append(spec["source_error_authorization"]["mask"])
    return references


def _preflight_origin_output_references(root: Path, spec: dict, deadline: float) -> tuple[dict[str, dict], list[dict]]:
    if spec["input_origin"]["mode"] != "b2-extraction-report":
        return {}, []
    reference = spec["input_origin"]["report"]
    report_path, report_bytes = _pinned_bytes(
        root, reference, "B2 extraction report", "invalid-repair-spec",
        limit=2 * 1024 * 1024, deadline=deadline)
    report = _load_json(report_bytes)
    outputs = report.get("outputs")
    output_names = {"layer.png", "alpha-provenance.png", "color-provenance.png",
                    "applicability.png", "uncertainty.png", "alpha-interval.png", "reason.png"}
    if not isinstance(outputs, list) or len(outputs) != len(output_names):
        _error("invalid-repair-spec", "B2 report must declare its bounded output set before image decoding")
    inputs = report.get("inputs")
    required_inputs = {"spec", "object_map", "source", "trimap"}
    allowed_inputs = required_inputs | {"foreground", "background", "supplied_alpha"}
    if (not isinstance(inputs, dict) or not required_inputs.issubset(inputs) or
            not set(inputs).issubset(allowed_inputs)):
        _error("invalid-repair-spec", "B2 report must declare its exact accepted input records before image decoding")
    input_references = {}
    for name, record in inputs.items():
        record = _keys(record, {"path", "sha256", "bytes"}, f"B2 {name} input record", "invalid-repair-spec")
        if type(record["bytes"]) is not int or record["bytes"] < 0:
            _error("invalid-repair-spec", f"B2 {name} input byte count is invalid")
        input_references[name] = _reference({"path": record["path"], "sha256": record["sha256"]},
                                             f"B2 {name} input", "invalid-repair-spec")
    report_directory = Path(report_path).parent
    refs = []
    seen = set()
    for record in outputs:
        record = _keys(record, {"path", "sha256", "bytes"}, "B2 output record", "invalid-repair-spec")
        name = record["path"]
        if (not isinstance(name, str) or name not in output_names or name in seen or
                type(record["bytes"]) is not int or record["bytes"] < 0):
            _error("invalid-repair-spec", "B2 output records must be unique bounded named artifacts")
        seen.add(name)
        refs.append(_reference({"path": (report_directory / name).as_posix(), "sha256": record["sha256"]},
                               "B2 output reference", "invalid-repair-spec"))
    if seen != output_names:
        _error("invalid-repair-spec", "B2 report is missing a required output before image decoding")
    return input_references, refs


def _preflight_png_sample_bytes(root: Path, reference: dict) -> int:
    path = checked_path(root, reference["path"])
    with path.open("rb") as stream:
        header = stream.read(33)
    if len(header) < 33 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[8:16] != b"\x00\x00\x00\rIHDR":
        return 0
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    depth, color_type = header[24], header[25]
    if width > 2048 or height > 2048 or width * height > 2048 * 2048:
        return MAX_DECODED_BYTES
    channels = 3 if color_type == 2 else 4 if color_type == 6 else None
    if channels is None or depth not in {8, 16}:
        return MAX_DECODED_BYTES
    return width * height * channels * (depth // 8)


def _predecode_resource_preflight(root: Path, spec: dict, spec_path: str,
                                  spec_reference: dict, deadline: float) -> dict:
    _validate_shape(spec, 16)
    layer_manifest = _layer_set(root, spec["layer_set"], deadline=deadline, decode_images=False)
    object_map, object_map_path, object_map_hash, object_map_bytes = _object_map(
        root, spec["object_map"], deadline)
    target_request = _keys(spec["target"], {"layer_id", "object_id", "rgba", "alpha_provenance",
                                              "color_provenance", "applicability", "uncertainty", "alpha_interval"},
                           "target", "invalid-repair-spec")
    target_layer = next((layer for layer in layer_manifest["layers"]
                         if layer["id"] == target_request["layer_id"]), None)
    if target_layer is None or target_layer["object_id"] != target_request["object_id"]:
        _error("invalid-object-map", "Target layer and object IDs do not identify the same pinned layer-set entry")
    if target_request["rgba"] != target_layer["source"]:
        _error("source-hash-mismatch", "Target RGBA reference must exactly match the pinned layer-set source")
    source_reference = _reference(spec["source"], "repair source", "invalid-repair-spec")
    if source_reference != object_map["source"]:
        _error("source-hash-mismatch", "Repair source must match the pinned B1 object-map source")
    if layer_manifest["space"] != spec["numeric_space"]:
        _error("unsupported-compositing-space", "Repair spec and B1 layer-set numeric spaces must match")
    if object_map["canvas"] != {"width": layer_manifest["width"], "height": layer_manifest["height"]}:
        _error("geometry-mismatch", "Object map and layer set canvases differ")

    operation_kind = spec["operation"]["kind"]
    external_references = [
        source_reference,
        *[ref for obj in object_map["objects"] for ref in (
            ([obj["support_mask"]] if obj["support_mask"] is not None else []) +
            [feature["mask"] for feature in obj["expected_features"]]
        )],
        *[region["mask"] for region in object_map["protected_regions"]],
        *[spec["target"][name] for name in ("alpha_provenance", "color_provenance", "applicability", "uncertainty", "alpha_interval")],
        spec["edit_mask"], *spec["protection"]["layer_samples"], *spec["protection"]["composite"],
        *spec["protection"]["forbidden_supports"],
        *([spec["color_fill"]["donor_mask"]] if spec["color_fill"]["donor_mask"] is not None else []),
        *([spec["operation"]["geometry"]["support_mask"]]
          if operation_kind == "hidden-region-extension" and
          spec["operation"]["geometry"]["kind"] == "support-mask" else []),
        *[scenario["visibility_mask"] for scenario in spec["exposure_scenarios"]],
        *([spec["source_error_authorization"]["mask"]]
          if spec["source_error_authorization"] is not None else []),
        (spec["input_origin"]["report"] if spec["input_origin"]["mode"] == "b2-extraction-report"
         else spec["input_origin"]["authority_manifest"]),
    ]
    origin_input_references, origin_output_references = _preflight_origin_output_references(root, spec, deadline)
    references = [spec_reference, spec["layer_set"],
                  {"path": layer_manifest["path"], "sha256": layer_manifest["sha256"]},
                  spec["object_map"], {"path": object_map_path, "sha256": object_map_hash},
                  *[layer["source"] for layer in layer_manifest["layers"]],
                  *external_references,
                  *origin_input_references.values(),
                  *origin_output_references]
    inventory = _reference_inventory(root, references, deadline)
    mask_references = {}
    for reference in _object_mask_references(object_map, spec):
        value = _reference(reference, "repair mask", "invalid-repair-spec")
        prior = mask_references.get(value["path"])
        if prior is not None and prior["sha256"] != value["sha256"]:
            _error("source-hash-mismatch", "A repair mask path has conflicting pinned hashes")
        mask_references[value["path"]] = value
    mask_count = len(mask_references)
    if mask_count > MAX_MASKS:
        _error("limit-exceeded", f"Repair uses {mask_count} distinct masks; the shared limit is {MAX_MASKS}")

    width, height = layer_manifest["width"], layer_manifest["height"]
    pixel_count = width * height
    encoded_bytes = sum(item["encoded_bytes"] for item in inventory.values())
    def decoded_bytes(reference: dict) -> int:
        return _preflight_png_sample_bytes(root, reference)

    layer_sample_bytes = sum(decoded_bytes(layer["source"]) for layer in layer_manifest["layers"])
    source_sample_bytes = decoded_bytes(source_reference)
    target_map_bytes = sum(decoded_bytes(spec["target"][name]) for name in
                           ("alpha_provenance", "color_provenance", "applicability", "uncertainty", "alpha_interval"))
    mask_sample_bytes = sum(decoded_bytes(reference) for reference in mask_references.values())
    mask_decoded_bytes = mask_sample_bytes + mask_count * pixel_count
    reason_sample_bytes = sum(decoded_bytes(reference) for reference in origin_output_references
                              if Path(reference["path"]).name == "reason.png")
    trimap_sample_bytes = (decoded_bytes(origin_input_references["trimap"])
                           if "trimap" in origin_input_references else 0)
    foreground_bytes = decoded_bytes(origin_input_references["foreground"]) if "foreground" in origin_input_references else 0
    largest_decode_bytes = max([foreground_bytes,layer_sample_bytes, source_sample_bytes, target_map_bytes,
                                mask_sample_bytes, reason_sample_bytes, trimap_sample_bytes, 0])
    mask_encoded_bytes = sum(inventory[path]["encoded_bytes"] for path in mask_references)
    geometry_buffer_bytes = (10 * pixel_count if operation_kind == "opaque-underlap" else
                             2 * pixel_count if operation_kind == "hidden-region-extension" else 0)
    auxiliary_map_bytes = 38 * pixel_count
    edit_collection_bytes = min(spec["max_edit_pixels"], pixel_count) * (
        768 if spec["color_fill"]["method"] == "harmonic" else 256)
    canvas_rgba_bytes = pixel_count * 8
    estimated_peak = (encoded_bytes + layer_sample_bytes + source_sample_bytes +
                      2 * target_map_bytes + mask_decoded_bytes +
                      4 * canvas_rgba_bytes + 2 * decoded_bytes(target_request["rgba"]) +
                      12 * pixel_count + auxiliary_map_bytes + geometry_buffer_bytes + reason_sample_bytes +
                      trimap_sample_bytes + pixel_count + foreground_bytes +
                      (decoded_bytes(origin_input_references["supplied_alpha"]) + 2 * pixel_count
                       if "supplied_alpha" in origin_input_references else 0) +
                      2 * largest_decode_bytes + MAX_RETAINED_METADATA_BYTES + MAX_PUBLISHED_BYTES +
                      edit_collection_bytes + 8 * 1024 * 1024)
    if estimated_peak > MAX_WORKING_BYTES + MAX_PUBLISHED_BYTES:
        _error("limit-exceeded", "Repair's predecode buffer estimate exceeds the inherited 512 MiB cap",
               {"estimated_bytes": estimated_peak,
                "maximum_bytes": MAX_WORKING_BYTES + MAX_PUBLISHED_BYTES})

    eligible_unknown_pixels = 0
    pinned_trimap = None
    validated_trimap_pixels = 0
    if spec["input_origin"]["mode"] == "b2-extraction-report":
        trimap_probe = _parse_b2_trimap(root, origin_input_references["trimap"],
                                         width, height, deadline)
        validated_trimap_pixels = len(trimap_probe["values"])
        eligible_unknown_pixels = trimap_probe["values"].count(128)
        pinned_trimap = (origin_input_references["trimap"], trimap_probe["values"])
        del trimap_probe
        if validated_trimap_pixels != pixel_count:
            _error("geometry-mismatch", "Validated B2 trimap dimensions do not match the repair canvas")

    base_work = (3 * layer_manifest["work_units"] +
                 2 * pixel_count * len(layer_manifest["layers"]) +
                 pixel_count * (32 + mask_count * 2 + len(layer_manifest["layers"]) * 3))
    upper_scan_work = min(spec["max_edit_pixels"], pixel_count) * len(layer_manifest["layers"])
    trimap_validation_work = 3 * validated_trimap_pixels
    foreground_binding_work = validated_trimap_pixels if "foreground" in origin_input_references else 0
    witness_work_upper_bound = eligible_unknown_pixels * 256
    planned_work = (base_work + upper_scan_work + trimap_validation_work +
                    foreground_binding_work + witness_work_upper_bound)
    if planned_work > MAX_AUDIT_WORK:
        _error("limit-exceeded", "Repair preflight weighted work exceeds the B1 deterministic audit bound",
               {"estimated_work_units": planned_work, "maximum": MAX_AUDIT_WORK,
                "eligible_unknown_pixels": eligible_unknown_pixels,
                "witness_work_upper_bound": witness_work_upper_bound})
    preflight_resource = {
        "base_scan_work": base_work,
        "upper_scan_work": upper_scan_work,
        "trimap_validation_work": trimap_validation_work,
        "foreground_binding_work": foreground_binding_work,
        "eligible_unknown_pixels": eligible_unknown_pixels,
        "witness_work_upper_bound_per_pixel": 256 if validated_trimap_pixels else 0,
        "reserved_witness_work": witness_work_upper_bound,
        "actual_witness_pixels": 0,
        "planned_work": planned_work,
        "work_limit": MAX_AUDIT_WORK,
    }
    support_mask_count = sum(obj["support_mask"] is not None for obj in object_map["objects"])
    geometry_work_bound = pixel_count * support_mask_count
    if operation_kind == "hidden-region-extension":
        geometry = spec["operation"]["geometry"]
        geometry_work_bound += pixel_count
        if geometry["kind"] == "polygon-rings":
            total_vertices = sum(len(ring) for ring in geometry["rings"])
            if total_vertices > MAX_GEOMETRY_VERTICES:
                _error("limit-exceeded", "Geometry exceeds the total vertex limit")
            geometry_work_bound += pixel_count * 64 * total_vertices
        else:
            geometry_work_bound += pixel_count
    elif operation_kind == "opaque-underlap":
        union_id = spec["operation"]["opaque_union"]["id"]
        union_member_count = sum(obj["opaque_union"] == union_id for obj in object_map["objects"])
        width_model = spec["operation"]["width_model"]
        geometry_work_bound += pixel_count * (3 + 5 * union_member_count + 4)
        geometry_work_bound += 2 * sum(max(0, seam["end"] - seam["start"]) *
                                   width_model["authorized_width"] * (1 + len(seam["upper_members"]))
                                   for seam in width_model["seams"])
    work_budget = _SharedWorkBudget()
    work_budget.ensure(geometry_work_bound, "geometry", "Preflight geometry work")
    return {"layer_manifest": layer_manifest, "object_map": object_map,
            "object_map_path": object_map_path, "object_map_hash": object_map_hash,
            "object_map_bytes": object_map_bytes, "target_request": target_request,
            "estimated_peak_bytes": estimated_peak, "planned_work": planned_work,
            "resource_accounting": preflight_resource, "pinned_trimap": pinned_trimap,
            "mask_references": mask_references, "mask_count": mask_count,
            "mask_encoded_bytes": mask_encoded_bytes, "work_budget": work_budget}


def _load_object_masks(root: Path, object_map: dict, spec: dict, width: int,
                       height: int, deadline: float, metadata_budget: int) -> tuple[dict, dict, int, int]:
    masks: dict[str, dict] = {}
    support_by_object: dict[str, bytearray] = {}
    references = _object_mask_references(object_map, spec)
    unique_refs = {}
    for ref in references:
        value = _reference(ref, "repair mask", "invalid-repair-spec")
        prior = unique_refs.get(value["path"])
        if prior is not None and prior["sha256"] != value["sha256"]:
            _error("source-hash-mismatch", "A repair mask path has conflicting pinned hashes")
        unique_refs[value["path"]] = value
    total_masks = len(unique_refs)
    if total_masks > MAX_MASKS:
        _error("limit-exceeded", f"Repair uses {total_masks} distinct masks; the shared limit is {MAX_MASKS}")
    total_metadata_bytes = 0
    for path, ref in unique_refs.items():
        masks[path] = _binary_mask(root, ref, f"mask {path}", width, height, deadline,
                                   metadata_budget - total_metadata_bytes)
        total_metadata_bytes += masks[path]["metadata_bytes"]
    for obj in object_map["objects"]:
        if obj["support_mask"] is not None:
            support_by_object[obj["id"]] = masks[obj["support_mask"]["path"]]["values"]
    total_bytes = sum(checked_path(root, ref["path"]).stat().st_size for ref in unique_refs.values())
    return masks, {"support": support_by_object}, total_bytes, total_metadata_bytes


def _validate_union(spec: dict, object_map: dict, layer_set: dict,
                    support_masks: dict[str, bytearray], deadline: float,
                    work_budget: _SharedWorkBudget | None = None) -> tuple[list[dict], bytearray, int]:
    request = spec["operation"]["opaque_union"]
    group_members = [obj for obj in object_map["objects"] if obj["opaque_union"] == request["id"]]
    declared_ids = sorted(obj["id"] for obj in group_members)
    if declared_ids != sorted(request["members"]):
        _error("geometry-mismatch", "opaque_union.members must exactly match the complete object-map group",
               {"declared": sorted(request["members"]), "map_members": declared_ids})
    if len(group_members) < 2:
        _error("geometry-mismatch", "Opaque underlap requires a declared multi-object opaque union")
    target_id = request["target_object_id"]
    target_layer = next((layer for layer in layer_set["layers"] if layer["object_id"] == target_id), None)
    if target_layer is None:
        _error("invalid-object-map", "Opaque-union target is absent from the layer set")
    target_index = target_layer["index"]
    selected = []
    union_support = bytearray(layer_set["width"] * layer_set["height"])
    (work_budget or _SharedWorkBudget()).charge(
        2 * layer_set["width"] * layer_set["height"] * len(group_members),
        "geometry", "Opaque-union support and membership validation")
    for obj in group_members:
        if obj["authority"] == "unknown" or obj["alpha_class"] not in {"opaque", "antialiased-opaque"}:
            _error("unsupported-opaque-union", "Opaque-union members require explicit non-unknown authority and opaque/antialiased-opaque alpha class")
        if obj["support_mask"] is None or obj["id"] not in support_masks:
            _error("unsupported-opaque-union", "Every opaque-union member requires an explicit support mask")
        layer = next((record for record in layer_set["layers"] if record["object_id"] == obj["id"]), None)
        if layer is None:
            _error("invalid-object-map", "Opaque-union member is missing its layer")
        _check_support_mask({"values": support_masks[obj["id"]]}, layer, layer_set["width"],
                            layer_set["height"], deadline,
                            f"Opaque-union member {obj['id']} support")
        if layer["index"] > target_index:
            if target_id not in obj["occludes"]:
                _error("invalid-object-map", "Every declared upper-union member must explicitly occlude the underlap target")
            selected.append(layer)
        for index, value in enumerate(support_masks[obj["id"]]):
            if index % 65536 == 0:
                _check_time(deadline)
            if value:
                union_support[index] = 1
    if target_id not in declared_ids or not selected:
        _error("unsupported-opaque-union", "The target must belong to a union with at least one declared upper member")
    selected.sort(key=lambda record: record["index"])
    return selected, union_support, target_index


def _transmission_at(layers: list[dict], index: int, width: int, maximum: int) -> float:
    numerator = 1
    for layer in layers:
        alpha = _sample(layer, index % width, index // width)[3]
        if alpha == maximum:
            return 0.0
        numerator *= maximum - alpha
    denominator = maximum ** len(layers)
    return numerator / denominator


def _transmission_code(layers: list[dict], index: int, width: int,
                       maximum: int) -> tuple[int, int, int]:
    numerator = 1
    for layer in layers:
        alpha = _sample(layer, index % width, index // width)[3]
        if alpha == maximum:
            return 0, 1, 0
        numerator *= maximum - alpha
    denominator = maximum ** len(layers)
    return numerator, denominator, _half_up(numerator * maximum, denominator)


def _transmission_map(layers: list[dict], width: int, height: int,
                      depth: int, deadline: float,
                      scope: bytearray | None = None) -> tuple[bytearray, dict]:
    maximum = (1 << depth) - 1
    count = width * height
    samples = bytearray(count * 3 * (depth // 8))
    nonzero = 0
    maximum_value = 0.0
    values_sum = 0.0
    values_count = 0
    for index in range(count):
        if index % 8192 == 0:
            _check_time(deadline)
        if scope is not None and not scope[index]:
            continue
        numerator, denominator, code = _transmission_code(layers, index, width, maximum)
        value = numerator / denominator
        nonzero += int(numerator > 0)
        maximum_value = max(maximum_value, value)
        values_sum += value
        values_count += 1
        for channel in range(3):
            _write_native(samples, index, 3, depth, channel, code)
    return samples, {"scope_pixels": values_count, "nonzero_pixels": nonzero,
                     "maximum": maximum_value,
                     "mean": values_sum / values_count if values_count else 0.0}


def _sample_image(samples: bytes | bytearray, index: int, depth: int, channel: int) -> int:
    return _read_native(samples, index, 4, depth, channel)


def _validate_png_color(record: dict, space: str, label: str) -> None:
    facts = record["facts"]
    if facts["color_type"] not in {2, 6}:
        _error("unsupported-format", f"{label} must be standard PNG RGB/RGBA")
    if facts["bit_depth"] not in {8, 16}:
        _error("unsupported-format", f"{label} must use native 8- or 16-bit samples")
    if facts["orientation"] not in {None, 1}:
        _error("unsupported-orientation", f"{label} must be in canonical PNG orientation")
    if (facts["color_profile"] != "sRGB-chunk" or facts["srgb_metadata_consistent"] is not True or
            facts["icc"] is not None):
        _error("profile-unknown", f"{label} must carry consistent explicit sRGB metadata")


def _reference_record(root: Path, reference: dict) -> dict:
    path = checked_path(root, reference["path"])
    return {"path": reference["path"], "sha256": reference["sha256"], "bytes": path.stat().st_size}


def _publish_verified(root: Path, directory: str, files: dict[str, bytes],
                      expected_pngs: dict[str, tuple[bytes, tuple[int, int, int, int]]],
                      deadline: float) -> tuple[str, list[dict]]:
    _check_time(deadline)
    destination = checked_path(root, directory, must_exist=False)
    if destination.exists() or destination.is_symlink():
        _error("destination-exists", "Refusing to overwrite the requested repair output directory")
    total_bytes = sum(len(data) for data in files.values())
    if total_bytes > MAX_PUBLISHED_BYTES:
        _error("limit-exceeded", "Repair publication exceeds the 96 MiB aggregate output bound",
               {"output_bytes": total_bytes, "maximum": MAX_PUBLISHED_BYTES})
    staging = Path(tempfile.mkdtemp(prefix=".ios-icon-studio-b3-", dir=destination.parent))
    records = []
    try:
        for name, data in sorted(files.items()):
            _check_time(deadline)
            if not name or "/" in name or name in {".", ".."}:
                _error("invalid-output", "Repair outputs must use fixed leaf filenames")
            path = staging / name
            with path.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            reread = read_bounded(path, len(data))
            if reread != data or sha256_bytes(reread) != sha256_bytes(data):
                _error("output-validation-failed", f"Staged artifact {name} failed actual filesystem read-back")
            if name in expected_pngs:
                expected_samples, expected_header = expected_pngs[name]
                facts, samples = decode_png(reread)
                actual_header = (facts["width"], facts["height"], facts["bit_depth"], facts["color_type"])
                if samples != expected_samples or actual_header != expected_header:
                    _error("output-validation-failed", f"Staged PNG {name} failed decoded sample/header read-back")
            if name == "report.json":
                _validate_report(_load_json(reread))
            if name == "layer-set.json":
                value = _load_json(reread)
                _keys(value, {"schema", "canvas", "compositing_space", "space_authority", "layers"},
                      "published layer set", "output-validation-failed")
                if value["schema"] != "ios-icon-studio-layer-set-1.0":
                    _error("output-validation-failed", "Published layer-set schema is invalid")
                if (not isinstance(value["layers"], list) or not value["layers"] or
                        len(value["layers"]) > 16):
                    _error("output-validation-failed", "Published layer-set layer list is invalid")
                output_layers = []
                for entry in value["layers"]:
                    _keys(entry, {"id", "object_id", "source", "offset", "alpha_semantics"},
                          "published layer", "output-validation-failed")
                    _keys(entry["source"], {"path", "sha256"}, "published layer source", "output-validation-failed")
                    if entry["source"]["path"] == f"{directory}/layer.png":
                        output_layers.append(entry)
                if (len(output_layers) != 1 or "layer.png" not in files or
                        output_layers[0]["source"]["sha256"] != sha256_bytes(files["layer.png"])):
                    _error("output-validation-failed", "Published layer-set does not pin the staged repaired layer")
            records.append({"path": f"{directory}/{name}", "sha256": sha256_bytes(reread), "bytes": len(reread)})
        _check_time(deadline)
        publish_directory_exclusive(staging, destination)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return directory, records


def _write_triplet(values: bytearray, index: int, value: int) -> None:
    values[index * 3:index * 3 + 3] = bytes((value, value, value))


def _read_binary_record(masks: dict, reference: dict) -> bytearray:
    return masks[reference["path"]]["values"]


def _union_transmission_stats(union_id: str, scope: bytearray, repair_bits: bytearray,
                              members: list[dict], candidate_members: list[dict],
                              width: int, height: int, depth: int,
                              deadline: float,
                              work_budget: _SharedWorkBudget | None = None) -> tuple[dict, bytearray, bytearray]:
    (work_budget or _SharedWorkBudget()).charge(
        width * height * (3 * max(len(members), len(candidate_members)) + 4),
        "geometry", "Opaque-union transmission validation")
    before_map, before_stats = _transmission_map(members, width, height, depth, deadline, scope)
    after_map, after_stats = _transmission_map(candidate_members, width, height, depth, deadline, scope)
    repaired_after_nonzero = 0
    outside_after_nonzero = 0
    for index, in_scope in enumerate(scope):
        if index % 8192 == 0:
            _check_time(deadline)
        if not in_scope:
            continue
        if _transmission_at(candidate_members, index, width, (1 << depth) - 1) > 0:
            if repair_bits[index]:
                repaired_after_nonzero += 1
            else:
                outside_after_nonzero += 1
    return ({
        "union_id": union_id,
        "scope_pixels": before_stats["scope_pixels"],
        "repaired_pixels": sum(bool(scope[index] and repair_bits[index]) for index in range(len(scope))),
        "before_nonzero_pixels": before_stats["nonzero_pixels"],
        "after_nonzero_pixels": after_stats["nonzero_pixels"],
        "repaired_after_nonzero_pixels": repaired_after_nonzero,
        "outside_repair_after_nonzero_pixels": outside_after_nonzero,
        "maximum_before": before_stats["maximum"],
        "maximum_after": after_stats["maximum"],
        "maximum_required_width": 0,
        "authorized_width": 0,
        "actual_width": 0,
        "maximum_cross_thickness": 0,
        "component_widths": [],
        "before_map": "opaque-union-transmission-before.png",
        "after_map": "opaque-union-transmission-after.png",
    }, before_map, after_map)


def _maximum_cross_thickness(mask: bytearray, width: int, height: int,
                             deadline: float,
                             work_budget: _SharedWorkBudget | None = None) -> int:
    (work_budget or _SharedWorkBudget()).charge(3 * width * height, "geometry",
                                                "Descriptive underlap thickness scan")
    horizontal = bytearray(width * height * 2)
    for y in range(height):
        if y % 64 == 0:
            _check_time(deadline)
        row = y * width
        x = 0
        while x < width:
            index = row + x
            if not mask[index]:
                x += 1
                continue
            end = x + 1
            while end < width and mask[row + end]:
                end += 1
            run = end - x
            encoded_run = run.to_bytes(2, "little")
            horizontal[(row + x) * 2:(row + end) * 2] = encoded_run * (end - x)
            x = end
    maximum_width = 0
    for x in range(width):
        if x % 64 == 0:
            _check_time(deadline)
        y = 0
        while y < height:
            index = y * width + x
            if not mask[index]:
                y += 1
                continue
            end = y + 1
            while end < height and mask[end * width + x]:
                end += 1
            vertical_run = end - y
            for row_y in range(y, end):
                pixel = row_y * width + x
                horizontal_run = int.from_bytes(horizontal[pixel * 2:pixel * 2 + 2], "little")
                maximum_width = max(maximum_width, min(horizontal_run, vertical_run))
            y = end
    return maximum_width


def _measure_supported_seam_widths(mask: bytearray, width: int, height: int,
                                   deadline: float, required_width: int = 1,
                                   maximum_width: int | None = None,
                                   work_budget: _SharedWorkBudget | None = None) -> dict:
    if len(mask) != width * height:
        _error("geometry-mismatch", "Underlap mask dimensions do not match its declared canvas")
    shared_work = work_budget or _SharedWorkBudget()
    shared_work.charge(width * height, "geometry", "Underlap component scan")
    shared_work.charge(9 * width * height, "geometry", "Underlap component traversal")
    visited = bytearray(len(mask))
    component_widths = []
    work = 0
    for seed, selected in enumerate(mask):
        if seed % 65536 == 0:
            _check_time(deadline)
        if not selected or visited[seed]:
            continue
        visited[seed] = 1
        queue = deque([seed])
        min_x = max_x = seed % width
        min_y = max_y = seed // width
        area = 0
        while queue:
            if work % 8192 == 0:
                _check_time(deadline)
            current = queue.popleft()
            x, y = current % width, current // width
            min_x, max_x = min(min_x, x), max(max_x, x)
            min_y, max_y = min(min_y, y), max(max_y, y)
            area += 1
            work += 1
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if dx == 0 and dy == 0:
                        continue
                    neighbor_x, neighbor_y = x + dx, y + dy
                    if 0 <= neighbor_x < width and 0 <= neighbor_y < height:
                        neighbor = neighbor_y * width + neighbor_x
                        if mask[neighbor] and not visited[neighbor]:
                            visited[neighbor] = 1
                            queue.append(neighbor)
        component_width = min(max_x - min_x + 1, max_y - min_y + 1)
        bounding_area = (max_x - min_x + 1) * (max_y - min_y + 1)
        if area != bounding_area:
            _error("geometry-mismatch", "Underlap repair supports only disconnected axis-aligned solid rectangles",
                   {"component_pixels": area, "bounding_box_pixels": bounding_area})
        if component_width < required_width:
            _error("geometry-mismatch", "Every disconnected underlap component must meet the required cross-section width",
                   {"component_width": component_width, "required_width": required_width})
        if maximum_width is not None and component_width > maximum_width:
            _error("geometry-mismatch", "Every disconnected underlap component must remain within the authorized width",
                   {"component_width": component_width, "maximum_width": maximum_width})
        component_widths.append(component_width)
    if not component_widths:
        _error("geometry-mismatch", "Underlap repair mask has no supported seam components")
    return {"minimum_width": min(component_widths), "maximum_width": max(component_widths),
            "component_widths": component_widths, "component_count": len(component_widths)}


def _effective_underlap(seams: list[dict], edit: bytearray, alpha_at, upper_support: dict,
                       width: int, height: int, maximum: int, required: int,
                       authorized: int, deadline: float, budget: _SharedWorkBudget,
                       post_alpha_at=None) -> dict:
    covered = bytearray(width * height)
    widths = []
    maximum_width = existing = new = maximum_edit_width = sections = 0
    for seam in seams:
        along_x = seam["axis"] == "x"
        normal_size, tangent_size = (width, height) if along_x else (height, width)
        start, end, position = seam["start"], seam["end"], seam["position"]
        direction = seam["direction"]
        if not (0 <= start < end <= tangent_size and 0 <= position < normal_size):
            _error("geometry-mismatch", "Underlap seam lies outside the canvas or has empty extent")
        members = seam["upper_members"]
        if any(member not in upper_support for member in members):
            _error("geometry-mismatch", "Underlap seam references a member that is not above the target")
        support = [upper_support[member] for member in members]
        budget.charge((end - start) * authorized * (len(support) + 1), "geometry",
                      "Effective underlap cross-sections")
        minimum_width = authorized
        for tangent in range(start, end):
            _check_time(deadline)
            overlap = edited = 0
            for step in range(authorized):
                normal = position + step * direction
                if not 0 <= normal < normal_size:
                    break
                index = tangent * width + normal if along_x else normal * width + tangent
                if not any(mask[index] for mask in support):
                    break
                before = alpha_at(index)
                after = post_alpha_at(index) if post_alpha_at is not None else (maximum if edit[index] else before)
                if after != maximum:
                    break
                if covered[index]:
                    _error("geometry-mismatch", "Declared underlap seams overlap")
                covered[index] = 1
                overlap += 1
                if before == maximum:
                    existing += 1
                else:
                    new += 1
                edited += bool(edit[index])
            if overlap < max(1, required):
                _error("geometry-mismatch", "Continuous opaque overlap under upper support is insufficient",
                       {"section": tangent, "actual_width": overlap, "required_width": required})
            minimum_width = min(minimum_width, overlap)
            maximum_width = max(maximum_width, overlap)
            maximum_edit_width = max(maximum_edit_width, edited)
            sections += 1
        widths.append(minimum_width)
    budget.charge(len(edit), "geometry", "Underlap edit coverage")
    for index, selected in enumerate(edit):
        if index % 8192 == 0:
            _check_time(deadline)
        if selected and not covered[index]:
            _error("geometry-mismatch", "Edit mask extends outside the verified underlap seams",
                   {"pixel": [index % width, index // width]})
    return {"minimum_width": min(widths), "maximum_width": maximum_width,
            "component_widths": widths, "component_count": len(widths),
            "existing_pixels": existing, "new_pixels": new, "section_count": sections,
            "maximum_edit_width": maximum_edit_width}


def _compare_source_error(before: bytes | bytearray, after: bytes | bytearray,
                          source: dict, upper_layers: list[dict], width: int,
                          height: int, depth: int, maximum: int,
                          deadline: float, edit_mask: bytearray,
                          authorization_mask: bytearray | None,
                          channel_budgets: tuple[int, int, int, int] | None) -> dict:
    compared = 0
    increases = 0
    max_before = 0
    max_after = 0
    maximum_authorized_increase = 0
    channel_before_sum = [0, 0, 0, 0]
    channel_after_sum = [0, 0, 0, 0]
    channel_compared = [0, 0, 0, 0]
    channel_before_max = [0, 0, 0, 0]
    channel_after_max = [0, 0, 0, 0]
    before_errors = bytearray(width * height * 4 * (depth // 8))
    after_errors = bytearray(width * height * 4 * (depth // 8))
    comparable = bytearray(width * height * 3)
    newly_visible = bytearray(width * height * 3)
    authorized_scope = bytearray(width * height * 3)
    authorized_increases = bytearray(width * height * 3)
    newly_visible_count = 0
    authorized_scope_count = 0
    pixel_count = width * height
    if len(edit_mask) != pixel_count or (authorization_mask is not None and len(authorization_mask) != pixel_count):
        _error("invalid-repair-spec", "Source-error authorization mask dimensions do not match the canvas")
    for index in range(width * height):
        if index % 8192 == 0:
            _check_time(deadline)
        if authorization_mask is not None and authorization_mask[index]:
            if not edit_mask[index]:
                _error("invalid-repair-spec", "Source-error authorization mask must be a subset of the declared edit mask",
                       {"pixel": [index % width, index // width]})
            authorized_scope_count += 1
            _write_triplet(authorized_scope, index, 255)
        if _transmission_at(upper_layers, index, width, maximum) == 0.0:
            continue
        source_pixel = _sample(source, index % width, index // width)
        before_pixel = tuple(_sample_image(before, index, depth, channel) for channel in range(4))
        after_pixel = tuple(_sample_image(after, index, depth, channel) for channel in range(4))
        pixel_newly_visible = before_pixel[3] == 0 and after_pixel[3] > 0
        if pixel_newly_visible:
            newly_visible_count += 1
            _write_triplet(newly_visible, index, 255)
        channels = [3]
        compare_rgb = source_pixel[3] > 0 and after_pixel[3] > 0
        if pixel_newly_visible and source_pixel[3] == 0:
            _error("visible-source-unverifiable", "Newly visible RGB cannot be verified against a fully transparent registered source",
                   {"pixel": [index % width, index // width]})
        if compare_rgb:
            channels.extend((0, 1, 2))
        compared += 1
        if channels:
            comparable[index * 3] = 255
            comparable[index * 3 + 1] = 255 if compare_rgb else 0
        for channel in channels:
            old_defined = not (channel < 3 and before_pixel[3] == 0)
            old_delta = abs(before_pixel[channel] - source_pixel[channel]) if old_defined else None
            new_delta = abs(after_pixel[channel] - source_pixel[channel])
            if old_delta is not None:
                _write_native(before_errors, index, 4, depth, channel, old_delta)
            _write_native(after_errors, index, 4, depth, channel, new_delta)
            channel_after_sum[channel] += new_delta
            channel_compared[channel] += 1
            if old_delta is not None:
                channel_before_sum[channel] += old_delta
                channel_before_max[channel] = max(channel_before_max[channel], old_delta)
                max_before = max(max_before, old_delta)
            max_after = max(max_after, new_delta)
            channel_after_max[channel] = max(channel_after_max[channel], new_delta)
            if old_delta is None:
                allowed = (channel_budgets[channel] if authorization_mask is not None and
                           authorization_mask[index] and channel_budgets is not None else 0)
                if new_delta > allowed:
                    _error("visible-source-error-increased", "Newly visible RGB exceeds its registered-source error budget",
                           {"pixel": [index % width, index // width], "channel": channel,
                            "after_error": new_delta, "maximum_allowed": allowed})
                if new_delta:
                    increases += 1
                    _write_triplet(authorized_increases, index, 255)
                    maximum_authorized_increase = max(maximum_authorized_increase, new_delta)
                continue
            budget = (channel_budgets[channel] if authorization_mask is not None and
                      authorization_mask[index] and channel_budgets is not None else 0)
            increase = new_delta - old_delta
            if increase > budget:
                _error("visible-source-error-increased", "Repair increased registered-source error beyond its scoped native-code budget",
                       {"pixel": [index % width, index // width], "channel": channel,
                        "before_error": old_delta, "after_error": new_delta,
                        "increase": increase, "maximum_allowed_increase": budget})
            if increase > 0:
                increases += 1
                _write_triplet(authorized_increases, index, 255)
                maximum_authorized_increase = max(maximum_authorized_increase, increase)
    return {"compared_pixels": compared, "increased_pixel_channels": increases,
            "maximum_before": max_before, "maximum_after": max_after,
            "authorized_increase": bool(increases and authorization_mask is not None),
            "authorized_scope_pixels": authorized_scope_count,
            "authorized_increase_pixels": sum(1 for index in range(width * height)
                                                if authorized_increases[index * 3]),
            "maximum_authorized_increase": maximum_authorized_increase,
            "newly_visible_pixels": newly_visible_count,
            "per_channel": [{"channel": channel, "compared_samples": channel_compared[channel],
                             "before_error_sum": channel_before_sum[channel],
                             "after_error_sum": channel_after_sum[channel],
                             "before_error_maximum": channel_before_max[channel],
                             "after_error_maximum": channel_after_max[channel]} for channel in range(4)],
            "before_error": bytes(before_errors), "after_error": bytes(after_errors),
            "comparable_mask": bytes(comparable), "newly_visible_mask": bytes(newly_visible),
            "authorized_mask": bytes(authorized_scope),
            "authorized_increase_mask": bytes(authorized_increases)}


def _scenario_upper_transmission(upper_layers: list[dict], selected_object_ids: set[str],
                                 target_index: int, index: int, width: int,
                                 maximum: int, transmission_code: int) -> tuple[int, int]:
    numerator, denominator = 1, 1
    selected_seen = set()
    for layer in upper_layers:
        if layer["index"] <= target_index:
            _error("geometry-mismatch", "Exposure scenarios cannot include a lower or target layer")
        if layer["object_id"] in selected_object_ids:
            selected_seen.add(layer["object_id"])
            layer_numerator, layer_denominator = transmission_code, maximum
        else:
            alpha = _sample(layer, index % width, index // width)[3]
            layer_numerator, layer_denominator = maximum - alpha, maximum
        numerator *= layer_numerator
        denominator *= layer_denominator
        divisor = math.gcd(numerator, denominator)
        if divisor:
            numerator //= divisor
            denominator //= divisor
    if selected_seen != selected_object_ids:
        _error("geometry-mismatch", "Exposure scenario IDs must resolve to actual upper layers")
    if numerator == 0:
        return 0, 1
    return numerator, denominator


def _validate_scenario_occluders(scenario: dict, object_by_id: dict[str, dict],
                                 target_id: str, target_index: int,
                                 layer_index_by_object: dict[str, int]) -> set[str]:
    selected_ids = set(scenario["occluder_object_ids"])
    for object_id in selected_ids:
        obj = object_by_id.get(object_id)
        if obj is None or object_id not in layer_index_by_object:
            _error("invalid-object-map", f"Exposure references unknown occluder {object_id}")
        if layer_index_by_object[object_id] <= target_index:
            _error("geometry-mismatch", "Exposure scenario occluders must be above the repaired target")
        if obj["authority"] == "unknown" or target_id not in obj["occludes"]:
            _error("unsupported-occlusion-authority", "Exposure scenarios must list actual authoritative upper objects that declare occlusion of the repair target",
                   {"object_id": object_id, "target_object_id": target_id})
    return selected_ids


def _classify_upper_visibility(upper_layers: list[dict], object_by_id: dict[str, dict],
                               target_id: str, target_index: int, index: int,
                               width: int, maximum: int,
                               consumed_object_ids: set[str] | None = None) -> tuple[str, tuple[int, int]]:
    numerator, denominator, _ = _transmission_code(upper_layers, index, width, maximum)
    declared_contributors = 0
    for layer in upper_layers:
        if layer["index"] <= target_index:
            _error("invalid-layer-set", "A candidate visibility layer is not above the repair target")
        alpha = _sample(layer, index % width, index // width)[3]
        if alpha == 0:
            continue
        obj = object_by_id.get(layer["object_id"])
        if obj is None or obj["authority"] == "unknown" or target_id not in obj["occludes"]:
            _error("unsupported-occlusion-authority", "Every upper layer contributing at a hidden-extension candidate must explicitly and authoritatively occlude the target",
                   {"pixel": [index % width, index // width], "object_id": layer["object_id"]})
        if consumed_object_ids is not None:
            consumed_object_ids.add(layer["object_id"])
        declared_contributors += 1
    if numerator == 0:
        if declared_contributors == 0:
            _error("unsupported-occlusion-authority", "Exact hidden status requires a declared upper occluder")
        return "hidden", (numerator, denominator)
    if numerator < denominator:
        return "partial", (numerator, denominator)
    return "visible", (numerator, denominator)


def _summarize_inferred_visibility(alpha_provenance: bytearray, color_provenance: bytearray,
                                   width: int, height: int, scope: bytearray | None,
                                   transmission_for_index, deadline: float) -> dict:
    alpha_counts = {"inferred_pixels": 0, "hidden_pixels": 0, "partial_pixels": 0, "visible_pixels": 0}
    color_counts = {"inferred_pixels": 0, "hidden_pixels": 0, "partial_pixels": 0, "visible_pixels": 0}
    values = []
    union_count = 0
    for index in range(width * height):
        if index % 8192 == 0:
            _check_time(deadline)
        if scope is not None and not scope[index]:
            continue
        alpha_inferred = alpha_provenance[index * 3] == PROVENANCE_INFERRED
        color_inferred = color_provenance[index * 3] == PROVENANCE_INFERRED
        if not alpha_inferred and not color_inferred:
            continue
        numerator, denominator = transmission_for_index(index)
        visibility = ("hidden" if numerator == 0 else
                      "visible" if numerator == denominator else "partial")
        value = numerator / denominator
        union_count += 1
        values.append(value)
        for inferred, counts in ((alpha_inferred, alpha_counts), (color_inferred, color_counts)):
            if inferred:
                counts["inferred_pixels"] += 1
                counts[f"{visibility}_pixels"] += 1
    return {"inferred_pixels": union_count, "alpha": alpha_counts, "color": color_counts,
            "maximum_transmission": max(values, default=0.0),
            "mean_transmission": math.fsum(values) / len(values) if values else 0.0}


def _validate_report(report: dict) -> None:
    required = {"schema", "operation", "status", "delivery_status", "numeric_space", "authority", "target",
                "constraints", "inputs", "algorithm", "counts", "protection", "transmission", "source_error", "exposure", "visibility",
                "reason_map", "provenance", "resources", "artifacts", "limitations", "native_compile", "owner_visual_acceptance"}
    _keys(report, required, "repair report", "output-validation-failed")
    if report["schema"] != REPORT_SCHEMA or report["operation"] != OPERATION:
        _error("output-validation-failed", "Repair report version or operation ID is invalid")
    if report["status"] != "partial" or report["delivery_status"] != "review-only-partial":
        _error("output-validation-failed", "Repair results must retain review-only partial delivery status")
    if report["native_compile"] != "not-run" or report["owner_visual_acceptance"] != "not-evaluated":
        _error("output-validation-failed", "Repair cannot claim native or owner acceptance")
    _keys(report["authority"], {"operation", "target", "authorization", "authorization_reference"},
          "report authority", "output-validation-failed")
    _keys(report["target"], {"layer_id", "object_id", "semantic_role", "alpha_class", "depth", "width", "height"},
          "report target", "output-validation-failed")
    _keys(report["constraints"], {"consumed", "invalidated", "unevaluated", "field_status", "participation",
                                  "reaudit_required", "reaudit_action"},
          "report constraints", "output-validation-failed")
    if (not isinstance(report["constraints"]["consumed"], list) or not report["constraints"]["consumed"] or
            not isinstance(report["constraints"]["invalidated"], list) or
            not isinstance(report["constraints"]["unevaluated"], list) or
            any(not isinstance(value, str) for value in report["constraints"]["consumed"] + report["constraints"]["unevaluated"]) or
            not isinstance(report["constraints"]["field_status"], list) or
            type(report["constraints"]["reaudit_required"]) is not bool):
        _error("output-validation-failed", "Repair constraint accounting is malformed")
    for item in report["constraints"]["invalidated"]:
        _keys(item, {"object_id", "field"}, "invalidated object-map constraint", "output-validation-failed")
    for item in report["constraints"]["field_status"]:
        _keys(item, {"object_id", "field", "status"}, "object-map field status", "output-validation-failed")
        if item["status"] not in {"consumed", "invalidated", "unevaluated", "not-applicable"}:
            _error("output-validation-failed", "Object-map field status is unsupported")
    rows = report["constraints"]["field_status"]
    row_keys = {(row["object_id"], row["field"]) for row in rows}
    if len(row_keys) != len(rows) or {key[0] for key in row_keys} != set(report["constraints"]["participation"]):
        _error("output-validation-failed", "Participating objects require unique constraint rows")
    resource = report["algorithm"]["resource_accounting"]
    required_resource = {"base_scan_work", "upper_scan_work", "trimap_validation_work", "foreground_binding_work",
                         "eligible_unknown_pixels", "witness_work_upper_bound_per_pixel",
                         "reserved_witness_work", "actual_witness_pixels", "planned_work", "work_limit"}
    if set(resource) != required_resource or any(type(value) is not int or value < 0 for value in resource.values()):
        _error("output-validation-failed", "Resource accounting is malformed")
    if (resource["work_limit"] != MAX_AUDIT_WORK or
            resource["actual_witness_pixels"] > resource["eligible_unknown_pixels"] or
            resource["witness_work_upper_bound_per_pixel"] != (256 if resource["trimap_validation_work"] else 0) or
            resource["planned_work"] != sum(resource[key] for key in (
                "base_scan_work", "upper_scan_work", "trimap_validation_work",
                "foreground_binding_work", "reserved_witness_work"))):
        _error("output-validation-failed", "Resource accounting totals are inconsistent")
    if resource["reserved_witness_work"] != resource["eligible_unknown_pixels"] * resource["witness_work_upper_bound_per_pixel"]:
        _error("output-validation-failed", "Reserved witness work does not match validated eligibility")
    if resource["planned_work"] != report["algorithm"]["work_units"] or resource["planned_work"] > resource["work_limit"]:
        _error("output-validation-failed", "Resource accounting planned work is inconsistent")
    if report["constraints"]["reaudit_required"] != bool(report["constraints"]["invalidated"]):
        _error("output-validation-failed", "Object-map re-audit requirement does not match invalidated fields")
    if (report["constraints"]["reaudit_required"] and
            report["constraints"]["reaudit_action"] !=
            "Re-audit or re-author invalidated object-map geometry before downstream use."):
        _error("output-validation-failed", "Invalidated object-map fields require an explicit re-audit action")
    if not report["constraints"]["reaudit_required"] and report["constraints"]["reaudit_action"] is not None:
        _error("output-validation-failed", "A re-audit action cannot be claimed without invalidated fields")
    _keys(report["algorithm"], {"id", "version", "parameters", "work_units", "resource_accounting"}, "report algorithm", "output-validation-failed")
    _keys(report["algorithm"]["parameters"],
          {"operation_kind", "fill_method", "max_edit_pixels", "min_samples", "max_condition",
           "max_donor_distance", "max_fit_residual", "kernel_radius", "source_to_destination_scale",
           "maximum_relative_displacement", "required_width", "scale_bounds", "pixel_transform_applied",
           "scale_interpretation", "minimum_component_width", "maximum_cross_thickness", "component_count",
           "authorized_width", "maximum_width",
           "geometry_supersampling", "max_iterations", "max_neighbor_visits", "donor_samples",
           "observed_fit_residual", "condition_estimate", "maximum_observed_donor_distance"},
          "report algorithm parameters", "output-validation-failed")
    _keys(report["counts"], {"edit_pixels", "changed_pixels", "changed_samples", "inferred_alpha_pixels",
                             "inferred_color_pixels", "unknown_alpha_pixels", "unknown_color_pixels",
                             "in_scope_pixels", "out_of_scope_pixels", "in_scope_unresolved_alpha_pixels",
                             "in_scope_unresolved_color_pixels", "color_not_applicable_pixels",
                             "provenance_only_color_pixels"},
          "report counts", "output-validation-failed")
    _keys(report["protection"], {"outside_edit_changed_samples", "protected_layer_changed_samples",
                                 "protected_composite_changed_samples", "zero_transmission_composite_changed_samples"},
          "report protection", "output-validation-failed")
    if any(report["protection"][key] != 0 for key in report["protection"]):
        _error("output-validation-failed", "Repair report has a nonzero protected or out-of-mask delta")
    _keys(report["source_error"], {"compared_pixels", "increased_pixel_channels", "maximum_before",
                                   "maximum_after", "authorized_increase", "authorized_scope_pixels",
                                   "authorized_increase_pixels", "maximum_authorized_increase",
                                   "newly_visible_pixels", "per_channel", "error_maps", "authorization"},
          "report source error", "output-validation-failed")
    source_error = report["source_error"]
    if (type(source_error["authorized_increase"]) is not bool or
            source_error["authorized_increase"] != (source_error["increased_pixel_channels"] > 0 and
                                                     source_error["authorization"] is not None) or
            source_error["authorized_increase_pixels"] > source_error["authorized_scope_pixels"] or
            (source_error["authorization"] is None and source_error["increased_pixel_channels"] != 0) or
            source_error["newly_visible_pixels"] > source_error["compared_pixels"] or
            not isinstance(source_error["per_channel"], list) or len(source_error["per_channel"]) != 4):
        _error("output-validation-failed", "Repair source-error authorization or counts are inconsistent")
    for channel, item in enumerate(source_error["per_channel"]):
        _keys(item, {"channel", "compared_samples", "before_error_sum", "after_error_sum",
                     "before_error_maximum", "after_error_maximum"},
              "source-error channel record", "output-validation-failed")
        if (item["channel"] != channel or item["before_error_maximum"] > source_error["maximum_before"] or
                item["after_error_maximum"] > source_error["maximum_after"]):
            _error("output-validation-failed", "Source-error channel metrics are inconsistent")
    _keys(source_error["error_maps"], {"depth", "before", "after", "comparable_mask",
                                       "newly_visible_mask", "authorized_mask", "authorized_increase_mask"},
          "source-error map references", "output-validation-failed")
    if source_error["error_maps"]["depth"] != report["target"]["depth"]:
        _error("output-validation-failed", "Source-error maps do not use the target native depth")
    if source_error["authorization"] is not None:
        _keys(source_error["authorization"], {"authority", "reference", "mask", "channel_budgets"},
              "source-error authorization", "output-validation-failed")
        _keys(source_error["authorization"]["mask"], {"path", "sha256"},
              "source-error authorization mask reference", "output-validation-failed")
        if (source_error["authorization"]["authority"] != "user-confirmed" or
                not isinstance(source_error["authorization"]["reference"], str) or
                not isinstance(source_error["authorization"]["mask"]["path"], str) or
                not isinstance(source_error["authorization"]["mask"]["sha256"], str) or
                len(source_error["authorization"]["mask"]["sha256"]) != 64 or
                not isinstance(source_error["authorization"]["channel_budgets"], list) or
                len(source_error["authorization"]["channel_budgets"]) != 4 or
                any(type(value) is not int or value < 0 or value > ((1 << report["target"]["depth"]) - 1)
                    for value in source_error["authorization"]["channel_budgets"])):
            _error("output-validation-failed", "Source-error authorization is malformed")
    if not isinstance(report["transmission"], list):
        _error("output-validation-failed", "Repair transmission report must be an array")
    for item in report["transmission"]:
        _keys(item, {"union_id", "scope_pixels", "repaired_pixels", "before_nonzero_pixels",
                     "after_nonzero_pixels", "repaired_after_nonzero_pixels",
                     "outside_repair_after_nonzero_pixels", "maximum_before", "maximum_after",
                     "maximum_required_width", "authorized_width", "actual_width",
                     "maximum_cross_thickness", "component_widths", "effective_overlap", "before_map", "after_map"},
              "report transmission", "output-validation-failed")
        if (item["repaired_pixels"] > item["scope_pixels"] or
                item["before_nonzero_pixels"] > item["scope_pixels"] or
                item["after_nonzero_pixels"] > item["scope_pixels"] or
                item["repaired_after_nonzero_pixels"] != 0 or
                item["repaired_after_nonzero_pixels"] + item["outside_repair_after_nonzero_pixels"] != item["after_nonzero_pixels"] or
                item["after_nonzero_pixels"] > item["before_nonzero_pixels"] or
                item["maximum_after"] > item["maximum_before"] or
                item["maximum_required_width"] != report["algorithm"]["parameters"]["required_width"] or
                item["authorized_width"] != report["algorithm"]["parameters"]["authorized_width"] or
                item["actual_width"] > report["algorithm"]["parameters"]["maximum_width"] or
                not isinstance(item["component_widths"], list) or not item["component_widths"] or
                len(item["component_widths"]) != report["algorithm"]["parameters"]["component_count"] or
                report["algorithm"]["parameters"]["minimum_component_width"] != item["actual_width"] or
                report["algorithm"]["parameters"]["maximum_cross_thickness"] != item["maximum_cross_thickness"] or
                min(item["component_widths"]) < item["maximum_required_width"] or
                max(item["component_widths"]) > item["authorized_width"] or
                min(item["component_widths"]) != item["actual_width"] or
                item["before_map"] != "opaque-union-transmission-before.png" or
                item["after_map"] != "opaque-union-transmission-after.png" or
                item["actual_width"] < item["maximum_required_width"] or
                item["actual_width"] > item["authorized_width"]):
            _error("output-validation-failed", "Repair transmission report violates its registered gate")
    _keys(report["provenance"], {"changed_alpha_code", "changed_color_code", "changed_uncertainty_code",
                                 "inherited_maps_preserved", "unknown_b2_placeholders_used_as_donors",
                                 "input_origin_mode"},
          "report provenance", "output-validation-failed")
    if (report["provenance"]["changed_alpha_code"] != PROVENANCE_INFERRED or
            report["provenance"]["changed_color_code"] != PROVENANCE_INFERRED or
            report["provenance"]["changed_uncertainty_code"] != MAP_UNKNOWN_UNBOUNDED or
            not report["provenance"]["inherited_maps_preserved"] or
            report["provenance"]["unknown_b2_placeholders_used_as_donors"] or
            report["provenance"]["input_origin_mode"] not in {"authored-layer", "b2-extraction-report"}):
        _error("output-validation-failed", "Repair provenance or uncertainty semantics are invalid")
    _keys(report["reason_map"], {"schema", "encoding", "codes", "artifact", "counts"}, "report reason map", "output-validation-failed")
    if report["reason_map"]["schema"] != "ios-icon-studio-region-repair-reason-1.0":
        _error("output-validation-failed", "Repair reason-map version is invalid")
    reason_counts = report["reason_map"]["counts"]
    if (set(reason_counts) != {"untouched", "opaque-underlap", "hidden-region-extension", "targeted-color-repair"} or
            any(type(value) is not int or value < 0 for value in reason_counts.values()) or
            sum(reason_counts.values()) != report["target"]["width"] * report["target"]["height"]):
        _error("output-validation-failed", "Repair reason counts do not exactly partition the native canvas")
    _keys(report["visibility"], {"hidden", "partial", "visible"},
          "extension visibility classification", "output-validation-failed")
    if any(type(value) is not int or value < 0 for value in report["visibility"].values()):
        _error("output-validation-failed", "Extension visibility counts are invalid")
    _keys(report["exposure"], {"baseline_upper_transmission", "scenarios"},
          "report exposure", "output-validation-failed")
    _keys(report["exposure"]["baseline_upper_transmission"],
          {"inferred_pixels", "alpha", "color", "maximum_transmission", "mean_transmission"},
          "baseline exposure", "output-validation-failed")
    for metric in (report["exposure"]["baseline_upper_transmission"]["alpha"],
                   report["exposure"]["baseline_upper_transmission"]["color"]):
        _keys(metric, {"inferred_pixels", "hidden_pixels", "partial_pixels", "visible_pixels"},
              "baseline inferred visibility", "output-validation-failed")
    if not isinstance(report["exposure"]["scenarios"], list):
        _error("output-validation-failed", "Exposure scenarios must be an array")
    for scenario in report["exposure"]["scenarios"]:
        _keys(scenario, {"id", "occluder_object_ids", "kind", "transmission_code",
                         "affected_alpha_pixels", "affected_color_pixels", "baseline", "hypothetical"},
              "exposure scenario", "output-validation-failed")
        for metric in (scenario["baseline"], scenario["hypothetical"]):
            _keys(metric, {"inferred_pixels", "alpha", "color", "maximum_transmission", "mean_transmission"},
                  "scenario inferred visibility", "output-validation-failed")
            for channel_metric in (metric["alpha"], metric["color"]):
                _keys(channel_metric, {"inferred_pixels", "hidden_pixels", "partial_pixels", "visible_pixels"},
                      "scenario channel visibility", "output-validation-failed")
    _keys(report["resources"], {"estimated_peak_bytes", "elapsed_seconds", "harmonic_iterations",
                                "harmonic_neighbor_visits", "harmonic_residual", "harmonic_residual_post_storage",
                                "harmonic_component_count", "harmonic_components",
                                "geometry_samples", "geometry_work_units", "harmonic_work_units",
                                "shared_work_units", "shared_work_limit"},
          "report resources", "output-validation-failed")
    resources = report["resources"]
    if (any(type(resources[key]) is not int or resources[key] < 0 for key in
            ("estimated_peak_bytes", "harmonic_iterations", "harmonic_neighbor_visits", "geometry_samples",
             "geometry_work_units", "harmonic_work_units", "shared_work_units", "shared_work_limit")) or
            isinstance(resources["elapsed_seconds"], bool) or
            not isinstance(resources["elapsed_seconds"], (int, float)) or
            not math.isfinite(resources["elapsed_seconds"]) or resources["elapsed_seconds"] < 0 or
            resources["estimated_peak_bytes"] > MAX_WORKING_BYTES + MAX_PUBLISHED_BYTES or
            resources["shared_work_units"] != resources["geometry_work_units"] + resources["harmonic_work_units"] or
            resources["shared_work_units"] > resources["shared_work_limit"] or
            resources["shared_work_limit"] != MAX_SHARED_WORK or
            resources["harmonic_neighbor_visits"] != resources["harmonic_work_units"]):
        _error("output-validation-failed", "Shared geometry/harmonic work accounting is inconsistent")
    residual = report["resources"]["harmonic_residual"]
    if residual is not None and (not isinstance(residual, (int, float)) or not math.isfinite(residual) or
                                 residual < 0 or residual >= 0.1 / ((1 << report["target"]["depth"]) - 1)):
        _error("output-validation-failed", "Harmonic residual does not satisfy the strict native-depth gate")
    stored_residual = report["resources"]["harmonic_residual_post_storage"]
    if stored_residual is not None and (not isinstance(stored_residual, (int, float)) or
                                        not math.isfinite(stored_residual) or stored_residual < 0):
        _error("output-validation-failed", "Post-storage harmonic residual is invalid")
    for artifact in report["inputs"] + report["artifacts"]:
        _keys(artifact, {"path", "sha256", "bytes"}, "report artifact", "output-validation-failed")
        if (not isinstance(artifact["path"], str) or not artifact["path"] or
                not isinstance(artifact["sha256"], str) or len(artifact["sha256"]) != 64 or
                isinstance(artifact["bytes"], bool) or not isinstance(artifact["bytes"], int) or artifact["bytes"] < 0):
            _error("output-validation-failed", "Repair report contains an invalid hash-pinned artifact record")
    artifact_names = {Path(item["path"]).name for item in report["artifacts"]}
    if any(source_error["error_maps"][name] not in artifact_names for name in
           ("before", "after", "comparable_mask", "newly_visible_mask", "authorized_mask",
            "authorized_increase_mask")):
        _error("output-validation-failed", "Source-error map references are missing from the published artifact set")


def region_repair_operation(root: Path, request: dict) -> dict:
    if set(request) != {"spec", "directory"}:
        _error("malformed-request", "image.region-repair.v1 requires inputs.spec and outputs.directory only")
    started = time.monotonic()
    deadline = started + MAX_OPERATION_SECONDS
    if not isinstance(request.get("directory"), str):
        _error("malformed-request", "outputs.directory must be a workspace-relative string")
    destination = checked_path(root, request["directory"], must_exist=False)
    if destination.exists() or destination.is_symlink():
        _error("destination-exists", "Refusing to overwrite the requested repair output directory")
    spec, spec_path, spec_bytes = _load_spec(root, request["spec"], deadline)
    if len(spec_bytes) > 2 * 1024 * 1024:
        _error("limit-exceeded", "Repair specification exceeds the 2 MiB contract bound")
    preflight = _predecode_resource_preflight(root, spec, spec_path, request["spec"], deadline)
    layer_set = _layer_set(root, spec["layer_set"], deadline=deadline)
    object_map = preflight["object_map"]
    object_map_path = preflight["object_map_path"]
    object_map_hash = preflight["object_map_hash"]
    object_map_bytes = preflight["object_map_bytes"]
    target_request = _keys(spec.get("target"), {"layer_id", "object_id", "rgba", "alpha_provenance",
                                                  "color_provenance", "applicability", "uncertainty", "alpha_interval"},
                           "target", "invalid-repair-spec")
    target_layer = next((layer for layer in layer_set["layers"] if layer["id"] == target_request["layer_id"]), None)
    if target_layer is None or target_layer["object_id"] != target_request["object_id"]:
        _error("invalid-object-map", "Target layer and object IDs do not identify the same pinned layer-set entry")
    width, height, depth = layer_set["width"], layer_set["height"], layer_set["depth"]
    pixel_count = width * height
    maximum = (1 << depth) - 1
    _validate_shape(spec, depth)
    origin_record = _input_origin(root, spec, layer_set, object_map, width, height, depth, deadline,
                                  preflight["pinned_trimap"])
    target_layer_ref = next(entry["source"] for entry in layer_set["document"]["layers"]
                            if entry["id"] == target_layer["id"])
    if target_request["rgba"] != target_layer_ref:
        _error("source-hash-mismatch", "Target RGBA reference must exactly match the pinned layer-set source")
    if target_layer["facts"]["color_type"] == 2 and target_layer["facts"]["trns_chunk"]:
        _error("unsupported-target-transparency", "Repair does not rewrite RGB targets with tRNS transparency")
    if target_layer["facts"]["color_type"] not in {2, 6}:
        _error("unsupported-format", "Repair target must be standard RGB or RGBA PNG")
    if spec["operation"]["kind"] != "targeted-color-repair" and target_layer["facts"]["color_type"] != 6:
        _error("unsupported-alpha-semantics", "Alpha repair requires an RGBA target layer")
    if layer_set["space"] != spec["numeric_space"]:
        _error("unsupported-compositing-space", "Repair spec and B1 layer-set numeric spaces must match")
    if layer_set["space"] == "unknown" or layer_set["authority"] == "unknown":
        _error("unsupported-compositing-space", "Repair requires an explicitly declared B1 numeric space")
    source_reference = _reference(spec["source"], "repair source", "invalid-repair-spec")
    map_source = object_map["source"]
    if source_reference != map_source:
        _error("source-hash-mismatch", "Repair source must match the pinned B1 object-map source")
    target_object = next((obj for obj in object_map["objects"] if obj["id"] == target_request["object_id"]), None)
    if target_object is None:
        _error("invalid-object-map", "Target object is missing from the B1 object map")
    operation_kind = spec["operation"]["kind"]
    work_budget = preflight["work_budget"]
    if target_object["contamination_reference"] is not None:
        _error("unsupported-relevant-constraint", "Target contamination references require an evaluated repair model")
    if (operation_kind in {"opaque-underlap", "hidden-region-extension"} and
            (target_object["expected_components"] is not None or target_object["expected_holes"] is not None)):
        _error("unsupported-relevant-constraint", "Alpha repair requires explicit feature masks instead of component/hole count ranges")
    if (operation_kind == "hidden-region-extension" and
            target_object["alpha_class"] not in {"opaque", "antialiased-opaque"}):
        _error("unsupported-alpha-semantics", "Hidden-region extension requires an opaque or antialiased-opaque target declaration")
    unique_mask_references = preflight["mask_references"]
    mask_count = preflight["mask_count"]
    mask_encoded_bytes = preflight["mask_encoded_bytes"]
    estimated_peak = preflight["estimated_peak_bytes"]
    planned_work = preflight["planned_work"]
    _validate_png_color(target_layer, spec["numeric_space"], "Target layer")
    source = _png(root, source_reference, "registered source", "invalid-repair-spec",
                  expected_depth=depth, expected_color_type=None,
                  expected_dimensions=(width, height),
                  max_metadata_bytes=MAX_RETAINED_METADATA_BYTES - layer_set["metadata_bytes"],
                  deadline=deadline)
    _validate_png_color(source, spec["numeric_space"], "Registered source")
    _validate_space([source, *layer_set["layers"]], spec["numeric_space"])
    _validate_full_canvas(layer_set, object_map, source)
    _audit_graph(object_map["objects"], layer_set["layers"])
    if object_map["comparison"] is None:
        _error("invalid-object-map", "Repair requires the accepted B1 native-sample comparison declaration")
    retained_metadata_bytes = layer_set["metadata_bytes"] + source["metadata_bytes"]
    remaining_metadata_bytes = MAX_RETAINED_METADATA_BYTES - retained_metadata_bytes
    target_maps, target_map_metadata_bytes = _load_target_maps(
        root, spec, target_layer, width, height, depth, deadline, remaining_metadata_bytes)
    preflight["resource_accounting"]["actual_witness_pixels"] = _verify_b2_map_counts(
        root, origin_record, target_maps, width, height, depth, deadline, target_layer, source)
    retained_metadata_bytes += target_map_metadata_bytes
    masks, mask_info, actual_mask_encoded_bytes, mask_metadata_bytes = _load_object_masks(
        root, object_map, spec, width, height, deadline,
        MAX_RETAINED_METADATA_BYTES - retained_metadata_bytes)
    retained_metadata_bytes += mask_metadata_bytes
    if retained_metadata_bytes > MAX_RETAINED_METADATA_BYTES or actual_mask_encoded_bytes != mask_encoded_bytes:
        _error("limit-exceeded", "Repair aggregate metadata or mask byte read-back differs from preflight")
    support_by_object = mask_info["support"]
    support_mask_count = sum(obj["support_mask"] is not None for obj in object_map["objects"])
    work_budget.charge(pixel_count * support_mask_count, "geometry", "Object support-mask validation")
    for obj in object_map["objects"]:
        if obj["support_mask"] is not None:
            layer = next(item for item in layer_set["layers"] if item["object_id"] == obj["id"])
            _check_support_mask({"values": support_by_object[obj["id"]]}, layer, width, height,
                                deadline, f"Object {obj['id']} support mask")
    target_support = support_by_object.get(target_request["object_id"])
    if target_support is None:
        _error("unsupported-support-authority", "Target object requires a pinned support mask consistent with its alpha samples")
    edit_mask = masks[spec["edit_mask"]["path"]]
    edit_bits = bytearray(1 if value else 0 for value in edit_mask["values"])
    edit_count = sum(edit_bits)
    if edit_count == 0 or edit_count > spec["max_edit_pixels"]:
        _error("limit-exceeded", "The declared edit mask must be nonempty and within max_edit_pixels",
               {"edit_pixels": edit_count, "maximum": spec["max_edit_pixels"]})
    input_applicability = target_maps["applicability"]["samples"]
    for index, selected in enumerate(edit_bits):
        if index % 8192 == 0:
            _check_time(deadline)
        if selected and input_applicability[index * 3] == 0:
            _error("edit-outside-scope", "Edit mask intersects an out-of-scope sample",
                   {"pixel": [index % width, index // width]})
    actual_occluders = set()
    edit_indices = [index for index, selected in enumerate(edit_bits) if selected]
    for layer in layer_set["layers"]:
        if layer["index"] <= target_layer["index"]:
            continue
        for ordinal, index in enumerate(edit_indices):
            if ordinal % 8192 == 0:
                _check_time(deadline)
            if _sample(layer, index % width, index // width)[3]:
                actual_occluders.add(layer["object_id"])
                break
    del edit_indices
    source_error_authorization = spec["source_error_authorization"]
    source_error_authorization_mask = None
    if source_error_authorization is not None:
        source_error_authorization_mask = masks[source_error_authorization["mask"]["path"]]["values"]
        for index, authorized in enumerate(source_error_authorization_mask):
            if authorized and not edit_bits[index]:
                _error("invalid-repair-spec", "Source-error authorization mask must be a subset of the edit mask",
                       {"pixel": [index % width, index // width]})
    object_features = {feature["id"]: feature for feature in target_object["expected_features"]}
    forbidden_masks = [masks[ref["path"]]["values"] for ref in spec["protection"]["forbidden_supports"]]
    for feature in target_object["expected_features"]:
        forbidden_masks.append(masks[feature["mask"]["path"]]["values"])
    layer_protection = [masks[ref["path"]]["values"] for ref in spec["protection"]["layer_samples"]]
    composite_protection = [masks[ref["path"]]["values"] for ref in spec["protection"]["composite"]]
    for region in object_map["protected_regions"]:
        if region["coordinate_space"] not in {"canvas", "source"}:
            _error("invalid-object-map", "Protected region coordinate space is unsupported")
        composite_protection.append(masks[region["mask"]["path"]]["values"])
    for index, edit in enumerate(edit_bits):
        if not edit:
            continue
        if any(values[index] for values in layer_protection):
            _error("protected-region-conflict", "Edit mask intersects layer-sample protection",
                   {"pixel": [index % width, index // width]})
        if any(values[index] for values in forbidden_masks):
            _error("protected-region-conflict", "Edit mask intersects a declared hole, feature, or forbidden support",
                   {"pixel": [index % width, index // width]})
    donor_mask = None
    if spec["color_fill"]["donor_mask"] is not None:
        donor_mask = masks[spec["color_fill"]["donor_mask"]["path"]]
    union_support = None
    union_members = []
    target_layer_index = target_layer["index"]
    required_width = 0
    actual_width = 0
    maximum_cross_thickness = 0
    seam_metrics = {"component_widths": [], "component_count": 0}
    repair_bits = None
    if operation_kind == "opaque-underlap":
        if target_object["authority"] == "unknown":
            _error("unsupported-opaque-union", "Opaque-underlap target object requires explicit authority")
        upper_members, union_support, target_layer_index = _validate_union(
            spec, object_map, layer_set, support_by_object, deadline, work_budget)
        union_id = spec["operation"]["opaque_union"]["id"]
        union_members = [layer for layer in layer_set["layers"] if layer["object_id"] in
                         {obj["id"] for obj in object_map["objects"] if obj["opaque_union"] == union_id}]
        width_model = spec["operation"]["width_model"]
        required_width = math.ceil(width_model["kernel_radius"] *
                                   max(1, width_model["source_to_destination_scale"]) +
                                   width_model["maximum_relative_displacement"])
        if required_width > width_model["authorized_width"] or width_model["authorized_width"] > width_model["maximum_width"]:
            _error("geometry-mismatch", "Underlap width is insufficient or exceeds its declared maximum")
    elif operation_kind == "hidden-region-extension":
        if not spec["operation"]["geometry"]["authority"]:
            _error("geometry-mismatch", "Hidden-region geometry requires explicit authority")
        if target_object["authority"] == "unknown":
            _error("unsupported-geometry-authority", "Target object map authority is unknown")
    else:
        if target_object["authority"] == "unknown":
            _error("unsupported-geometry-authority", "Target object map authority is unknown")
    geometry_masks = {}
    geometry_coverage = None
    geometry_samples = 0
    extension_visibility_counts = {"hidden": 0, "partial": 0, "visible": 0}
    visibility_occluder_ids = set()
    if operation_kind == "hidden-region-extension":
        geometry_coverage, geometry_samples = _read_geometry(
            spec, root, width, height, depth, deadline, geometry_masks,
            MAX_RETAINED_METADATA_BYTES - retained_metadata_bytes, masks, work_budget)
    pre_edit_pixels = []
    if operation_kind == "opaque-underlap":
        width_model = spec["operation"]["width_model"]
        seam_metrics = _effective_underlap(
            width_model["seams"], edit_bits,
            lambda index: _sample(target_layer, index % width, index // width)[3],
            {layer["object_id"]: support_by_object[layer["object_id"]] for layer in upper_members},
            width, height, maximum, required_width, width_model["authorized_width"],
            deadline, work_budget)
        actual_width = seam_metrics["minimum_width"]
        maximum_cross_thickness = seam_metrics["maximum_edit_width"]
        repair_bits = edit_bits
        pre_edit_pixels = [index for index, selected in enumerate(edit_bits) if selected]
    elif operation_kind == "hidden-region-extension":
        assert geometry_coverage is not None
        object_by_id = {obj["id"]: obj for obj in object_map["objects"]}
        alpha_provenance = target_maps["alpha_provenance"]["samples"]
        applicability_map = target_maps["applicability"]["samples"]
        alpha_interval = target_maps["alpha_interval"]["samples"]
        visibility_policy = spec["operation"]["geometry"]["visibility_policy"]
        work_budget.charge(pixel_count, "geometry", "Extension visibility classification")
        for index in range(pixel_count):
            if index % 8192 == 0:
                _check_time(deadline)
            if not edit_bits[index] or geometry_coverage[index] == 0:
                continue
            alpha = _sample(target_layer, index % width, index // width)[3]
            if alpha != 0:
                continue
            applicability_code = applicability_map[index * 3]
            interval_upper = _read_native(alpha_interval, index, 3, depth, 2)
            alpha_authority = alpha_provenance[index * 3]
            if alpha_authority == PROVENANCE_UNKNOWN:
                if applicability_code != 7:
                    _error("unsupported-alpha-semantics", "Unknown alpha candidates must remain unresolved and applicable to both channels",
                           {"pixel": [index % width, index // width]})
            elif applicability_code != 3 or interval_upper != 0:
                _error("unsupported-alpha-semantics", "Hidden-region candidates require authoritative exact zero alpha and color-not-applicable state",
                       {"pixel": [index % width, index // width]})
            visibility, _ = _classify_upper_visibility(
                [layer for layer in layer_set["layers"] if layer["index"] > target_layer_index],
                object_by_id, target_request["object_id"], target_layer_index, index, width, maximum,
                visibility_occluder_ids)
            if visibility_policy == "hidden-only" and visibility != "hidden":
                _error("geometry-mismatch", "hidden-only geometry includes a partially or fully visible candidate",
                       {"pixel": [index % width, index // width], "visibility": visibility})
            extension_visibility_counts[visibility] += 1
            pre_edit_pixels.append(index)
    else:
        for index in range(pixel_count):
            if not edit_bits[index]:
                continue
            x, y = index % width, index // width
            alpha = _sample(target_layer, x, y)[3]
            applicability = target_maps["applicability"]["samples"][index * 3]
            if alpha > 0 and applicability == 7:
                pre_edit_pixels.append(index)
    if not pre_edit_pixels:
        _error("geometry-mismatch", "The authorized edit mask has no applicable pixels for the declared operation")
    if operation_kind == "opaque-underlap":
        alpha_domain = pre_edit_pixels
        color_domain = pre_edit_pixels
    elif operation_kind == "hidden-region-extension":
        alpha_domain = pre_edit_pixels
        color_domain = pre_edit_pixels
    else:
        alpha_domain = []
        color_domain = pre_edit_pixels
    donor_upper_layers = [layer for layer in layer_set["layers"] if layer["index"] > target_layer_index]
    colors, fill_stats = _predict_colors(
        color_domain, target_maps, target_layer, donor_mask, target_support,
        spec["color_fill"], depth, spec["numeric_space"], width, height,
        edit_bits, deadline, donor_upper_layers, work_budget)
    original_layer_samples = bytes(target_layer["samples"])
    changed_layer_samples = bytearray(original_layer_samples)
    alpha_prov = bytearray(target_maps["alpha_provenance"]["samples"])
    color_prov = bytearray(target_maps["color_provenance"]["samples"])
    applicability = bytearray(target_maps["applicability"]["samples"])
    uncertainty = bytearray(target_maps["uncertainty"]["samples"])
    interval = bytearray(target_maps["alpha_interval"]["samples"])
    reason_map = bytearray(pixel_count * 3)
    alpha_changed_positions = set()
    color_changed_positions = set()
    provenance_only_positions = set()
    for index in alpha_domain:
        x, y = index % width, index // width
        if operation_kind == "opaque-underlap":
            new_alpha = maximum
            reason = 85
        else:
            assert geometry_coverage is not None
            new_alpha = geometry_coverage[index]
            reason = 170
        old_alpha = _sample(target_layer, x, y)[3]
        if new_alpha != old_alpha:
            _write_native(changed_layer_samples, index, target_layer["facts"]["channels"], depth, 3, new_alpha)
            alpha_changed_positions.add(index)
            _write_triplet(alpha_prov, index, PROVENANCE_INFERRED)
            uncertainty[index * 3] = MAP_UNKNOWN_UNBOUNDED
            uncertainty[index * 3 + 1] = MAP_UNKNOWN_UNBOUNDED
            for channel, code in enumerate((0, new_alpha, maximum)):
                _write_native(interval, index, 3, depth, channel, code)
            _write_triplet(applicability, index, 7 if new_alpha > 0 else 3)
            _write_triplet(reason_map, index, reason)
    for index, rgb in colors.items():
        prior_rgb = _triplet(original_layer_samples, index, target_layer["facts"]["channels"], depth)
        if prior_rgb != rgb:
            for channel, code in enumerate(rgb):
                _write_native(changed_layer_samples, index, target_layer["facts"]["channels"], depth, channel, code)
            color_changed_positions.add(index)
            _write_triplet(color_prov, index, PROVENANCE_INFERRED)
            uncertainty[index * 3 + 1:index * 3 + 3] = bytes((MAP_UNKNOWN_UNBOUNDED, MAP_UNKNOWN_UNBOUNDED))
            output_alpha = (_read_native(changed_layer_samples, index, target_layer["facts"]["channels"], depth, 3)
                            if target_layer["facts"]["channels"] == 4 else maximum)
            if output_alpha > 0:
                _write_triplet(applicability, index, 7)
            if index not in alpha_changed_positions:
                color_reason = (85 if operation_kind == "opaque-underlap" else
                                170 if operation_kind == "hidden-region-extension" else 255)
                _write_triplet(reason_map, index, color_reason)
        elif color_prov[index * 3] == PROVENANCE_UNKNOWN:
            if not spec["authorization"]["allow_provenance_only"]:
                _error("unauthorized-provenance-change", "Same-code inferred color requires explicit map-only authorization",
                       {"pixel": [index % width, index // width]})
            provenance_only_positions.add(index)
            color_changed_positions.add(index)
            _write_triplet(color_prov, index, PROVENANCE_INFERRED)
            uncertainty[index * 3 + 1:index * 3 + 3] = bytes((MAP_UNKNOWN_UNBOUNDED, MAP_UNKNOWN_UNBOUNDED))
            if index not in alpha_changed_positions:
                color_reason = (85 if operation_kind == "opaque-underlap" else
                                170 if operation_kind == "hidden-region-extension" else 255)
                _write_triplet(reason_map, index, color_reason)
    changed_pixels = bytearray(pixel_count * 3)
    changed_sample_count = 0
    changed_pixel_count = 0
    outside_changed = 0
    protected_layer_changed = 0
    layer_channels = target_layer["facts"]["channels"]
    for index in range(pixel_count):
        differs = False
        for channel in range(layer_channels):
            before = _read_native(original_layer_samples, index, layer_channels, depth, channel)
            after = _read_native(changed_layer_samples, index, layer_channels, depth, channel)
            if before != after:
                differs = True
                changed_sample_count += 1
                if not edit_bits[index]:
                    outside_changed += 1
                if any(mask_values[index] for mask_values in layer_protection):
                    protected_layer_changed += 1
        if differs:
            changed_pixel_count += 1
            _write_triplet(changed_pixels, index, 255)
    if outside_changed or protected_layer_changed:
        _error("output-validation-failed", "Native layer diff escaped the authorized edit/protection masks",
               {"outside_edit_changed_samples": outside_changed,
                "protected_layer_changed_samples": protected_layer_changed})
    if changed_sample_count == 0 and not provenance_only_positions:
        _error("no-op-repair", "Repair produced no changed native layer samples; no output is published")
    union_before = None
    union_member_ids = None
    if operation_kind == "opaque-underlap":
        union_member_ids = {obj["id"] for obj in object_map["objects"]
                            if obj["opaque_union"] == spec["operation"]["opaque_union"]["id"]}
        union_before = [dict(layer, samples=bytes(layer["samples"])) for layer in layer_set["layers"]
                        if layer["object_id"] in union_member_ids]
    if operation_kind == "opaque-underlap":
        measured_overlap = _effective_underlap(
            width_model["seams"], edit_bits,
            lambda index: _sample_image(original_layer_samples, index, depth, 3),
            {layer["object_id"]: support_by_object[layer["object_id"]] for layer in upper_members},
            width, height, maximum, required_width, width_model["authorized_width"], deadline, work_budget,
            post_alpha_at=lambda index: _sample_image(changed_layer_samples, index, depth, 3))
        if measured_overlap != seam_metrics:
            _error("output-validation-failed", "Stored target overlap differs from the validated seam")
    before_composite, before_facts, before_metadata = _compose(layer_set, deadline)
    target_layer["samples"] = bytes(changed_layer_samples)
    after_composite, after_facts, after_metadata = _compose(layer_set, deadline)
    protected_composite_changed = 0
    for index in range(pixel_count):
        if not any(mask_values[index] for mask_values in composite_protection):
            continue
        for channel in range(4):
            if _sample_image(before_composite, index, depth, channel) != _sample_image(after_composite, index, depth, channel):
                protected_composite_changed += 1
    upper_layers = [layer for layer in layer_set["layers"] if layer["index"] > target_layer_index]
    zero_transmission_changed = 0
    for index in range(pixel_count):
        transmission = _transmission_at(upper_layers, index, width, maximum)
        if transmission == 0.0:
            if any(_sample_image(before_composite, index, depth, channel) !=
                   _sample_image(after_composite, index, depth, channel) for channel in range(4)):
                zero_transmission_changed += 1
    if protected_composite_changed or zero_transmission_changed:
        _error("protected-composite-changed", "Repair changed an exactly protected or zero-transmission composite sample",
               {"protected_composite_changed_samples": protected_composite_changed,
                "zero_transmission_composite_changed_samples": zero_transmission_changed})
    source_error = _compare_source_error(before_composite, after_composite, source, upper_layers,
                                         width, height, depth, maximum, deadline, edit_bits,
                                         source_error_authorization_mask,
                                         (tuple(source_error_authorization["channel_budgets"])
                                          if source_error_authorization is not None else None))
    source_error_pngs = {}
    source_error_raw = {}
    for field, filename, image_depth, color_type in (
            ("before_error", "source-error-before.png", depth, 6),
            ("after_error", "source-error-after.png", depth, 6),
            ("comparable_mask", "source-error-comparable.png", 8, 2),
            ("newly_visible_mask", "source-error-newly-visible.png", 8, 2),
            ("authorized_mask", "source-error-authorized-mask.png", 8, 2),
            ("authorized_increase_mask", "source-error-authorized-increases.png", 8, 2)):
        raw = source_error.pop(field)
        source_error_raw[filename] = raw
        source_error_pngs[filename], _ = _checked_png(
            width, height, image_depth, color_type, raw, [], filename, deadline)
    source_error["error_maps"] = {
        "depth": depth,
        "before": "source-error-before.png",
        "after": "source-error-after.png",
        "comparable_mask": "source-error-comparable.png",
        "newly_visible_mask": "source-error-newly-visible.png",
        "authorized_mask": "source-error-authorized-mask.png",
        "authorized_increase_mask": "source-error-authorized-increases.png",
    }
    source_error["authorization"] = (
        {"authority": source_error_authorization["authority"],
         "reference": source_error_authorization["reference"],
         "mask": dict(source_error_authorization["mask"]),
         "channel_budgets": list(source_error_authorization["channel_budgets"])}
        if source_error_authorization is not None else None)
    transmission_reports = []
    union_transmission_before = None
    union_transmission_after = None
    if operation_kind == "opaque-underlap":
        union_id = spec["operation"]["opaque_union"]["id"]
        members_before = union_before
        members_after = [layer for layer in layer_set["layers"] if layer["object_id"] in union_member_ids]
        union_report, union_transmission_before, union_transmission_after = _union_transmission_stats(
            union_id, union_support, repair_bits, members_before, members_after,
            width, height, depth, deadline, work_budget)
        union_report["maximum_required_width"] = required_width
        union_report["authorized_width"] = spec["operation"]["width_model"]["authorized_width"]
        union_report["actual_width"] = actual_width
        union_report["maximum_cross_thickness"] = maximum_cross_thickness
        union_report["component_widths"] = seam_metrics["component_widths"]
        union_report["effective_overlap"] = {
            key: seam_metrics[key] for key in ("maximum_width", "existing_pixels", "new_pixels", "section_count")
        }
        for index in range(pixel_count):
            if index % 8192 == 0:
                _check_time(deadline)
            if union_support[index] and edit_bits[index] and _transmission_at(members_after, index, width, maximum) != 0.0:
                _error("underlap-incomplete", "Opaque-union repair failed to eliminate transmission in an authorized repair pixel",
                       {"pixel": [index % width, index // width]})
        transmission_reports.append(union_report)
    inferred_bits = bytearray(pixel_count)
    for index in range(pixel_count):
        if index % 8192 == 0:
            _check_time(deadline)
        if alpha_prov[index * 3] == PROVENANCE_INFERRED or color_prov[index * 3] == PROVENANCE_INFERRED:
            inferred_bits[index] = 1
    baseline_visibility = _summarize_inferred_visibility(
        alpha_prov, color_prov, width, height, None,
        lambda index: _transmission_code(upper_layers, index, width, maximum)[:2], deadline)
    exposure_reports = []
    exposure_union = bytearray(pixel_count * 3)
    object_by_id = {obj["id"]: obj for obj in object_map["objects"]}
    layer_index_by_object = {layer["object_id"]: layer["index"] for layer in layer_set["layers"]}
    scenario_occluder_ids = set()
    for scenario in spec["exposure_scenarios"]:
        scenario_mask = masks[scenario["visibility_mask"]["path"]]["values"]
        code = scenario["transmission_code"]
        if code > maximum:
            _error("invalid-repair-spec", "Exposure transmission code exceeds the target native depth")
        if scenario["kind"] in {"hidden", "moved"} and code != maximum:
            _error("invalid-repair-spec", "Hidden/moved exposure scenarios require explicit full transmission")
        selected_ids = _validate_scenario_occluders(
            scenario, object_by_id, target_request["object_id"], target_layer_index,
            layer_index_by_object)
        scenario_occluder_ids.update(selected_ids)
        scenario_upper = [layer for layer in upper_layers if layer["object_id"] in selected_ids]
        if {layer["object_id"] for layer in scenario_upper} != selected_ids:
            _error("geometry-mismatch", "Exposure scenario IDs must resolve to actual upper layers")
        baseline_summary = _summarize_inferred_visibility(
            alpha_prov, color_prov, width, height, scenario_mask,
            lambda index: _transmission_code(upper_layers, index, width, maximum)[:2], deadline)
        hypothetical_summary = _summarize_inferred_visibility(
            alpha_prov, color_prov, width, height, scenario_mask,
            lambda index: _scenario_upper_transmission(upper_layers, selected_ids,
                                                       target_layer_index, index, width,
                                                       maximum, code), deadline)
        affected_alpha = hypothetical_summary["alpha"]["inferred_pixels"]
        affected_color = hypothetical_summary["color"]["inferred_pixels"]
        if affected_alpha or affected_color:
            for index, selected in enumerate(scenario_mask):
                if selected and inferred_bits[index]:
                    _write_triplet(exposure_union, index, 255)
        exposure_reports.append({"id": scenario["id"],
                                 "occluder_object_ids": list(scenario["occluder_object_ids"]),
                                 "kind": scenario["kind"],
                                 "transmission_code": code,
                                 "affected_alpha_pixels": affected_alpha,
                                 "affected_color_pixels": affected_color,
                                 "baseline": baseline_summary,
                                 "hypothetical": hypothetical_summary})
    output_metadata = _metadata_output(target_layer)
    layer_png, _ = _checked_png(width, height, depth, target_layer["facts"]["color_type"],
                               bytes(changed_layer_samples), output_metadata, "Repaired layer", deadline)
    updated_layer_set = json.loads(json.dumps(layer_set["document"]))
    updated_entry = next((entry for entry in updated_layer_set["layers"] if entry["id"] == target_layer["id"]), None)
    if updated_entry is None:
        _error("output-validation-failed", "Updated layer set lost the target layer identity")
    updated_entry["source"] = {"path": f"{request['directory']}/layer.png", "sha256": sha256_bytes(layer_png)}
    updated_layer_set_bytes = _json_bytes(updated_layer_set)
    try:
        decoded_layer_set = json.loads(updated_layer_set_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _error("output-validation-failed", "Updated layer-set JSON failed actual read-back")
    if decoded_layer_set != updated_layer_set or updated_entry["source"]["sha256"] != sha256_bytes(layer_png):
        _error("output-validation-failed", "Updated layer-set hash reference did not survive read-back")
    before_png, _ = _checked_png(width, height, depth, 6, bytes(before_composite),
                                 before_metadata, "Before reference composite", deadline)
    after_png, _ = _checked_png(width, height, depth, 6, bytes(after_composite),
                                after_metadata, "After reference composite", deadline)
    changed_png, _ = _checked_png(width, height, 8, 2, bytes(changed_pixels), [], "Changed-pixel mask", deadline)
    provenance_only_mask = bytearray(pixel_count * 3)
    for index in provenance_only_positions:
        _write_triplet(provenance_only_mask, index, 255)
    provenance_only_png, _ = _checked_png(width, height, 8, 2, bytes(provenance_only_mask), [],
                                          "Provenance-only change mask", deadline)
    map_pngs = {}
    for name, data in (("alpha-provenance.png", alpha_prov), ("color-provenance.png", color_prov),
                       ("applicability.png", applicability), ("uncertainty.png", uncertainty),
                       ("alpha-interval.png", interval), ("repair-reason.png", reason_map),
                       ("exposure.png", exposure_union)):
        out_depth = depth if name == "alpha-interval.png" else 8
        map_pngs[name], _ = _checked_png(width, height, out_depth, 2, bytes(data), [], name, deadline)
    upper_transmission_before, _ = _transmission_map(upper_layers, width, height, depth, deadline)
    upper_transmission_after, _ = _transmission_map(upper_layers, width, height, depth, deadline)
    map_pngs["upper-transmission-before.png"], _ = _checked_png(
        width, height, depth, 2, bytes(upper_transmission_before), [], "Upper transmission before", deadline)
    map_pngs["upper-transmission-after.png"], _ = _checked_png(
        width, height, depth, 2, bytes(upper_transmission_after), [], "Upper transmission after", deadline)
    if operation_kind == "opaque-underlap":
        map_pngs["opaque-union-transmission-before.png"], _ = _checked_png(
            width, height, depth, 2, bytes(union_transmission_before), [],
            "Opaque-union transmission before", deadline)
        map_pngs["opaque-union-transmission-after.png"], _ = _checked_png(
            width, height, depth, 2, bytes(union_transmission_after), [],
            "Opaque-union transmission after", deadline)
    elapsed = time.monotonic() - started
    for index in range(pixel_count):
        if index % 8192 == 0:
            _check_time(deadline)
        if bool(input_applicability[index * 3]) != bool(applicability[index * 3]):
            _error("edit-outside-scope", "Repair changed the extraction scope",
                   {"pixel": [index % width, index // width]})
    in_scope_pixels = 0
    out_of_scope_pixels = 0
    alpha_unknown = 0
    color_unknown = 0
    color_not_applicable = 0
    for index in range(pixel_count):
        app_code = applicability[index * 3]
        if app_code == 0:
            out_of_scope_pixels += 1
            continue
        in_scope_pixels += 1
        alpha_unknown += int(alpha_prov[index * 3] == PROVENANCE_UNKNOWN)
        if app_code == 3:
            color_not_applicable += 1
        elif color_prov[index * 3] == PROVENANCE_UNKNOWN:
            color_unknown += 1
    parameters = {
        "operation_kind": operation_kind,
        "fill_method": spec["color_fill"]["method"],
        "max_edit_pixels": spec["max_edit_pixels"],
        "min_samples": spec["color_fill"]["min_samples"],
        "max_condition": spec["color_fill"]["max_condition"],
        "max_donor_distance": spec["color_fill"]["max_donor_distance"],
        "max_fit_residual": spec["color_fill"]["max_fit_residual"],
        "kernel_radius": (spec["operation"]["width_model"]["kernel_radius"] if spec["operation"]["width_model"] else None),
        "source_to_destination_scale": (spec["operation"]["width_model"]["source_to_destination_scale"] if spec["operation"]["width_model"] else None),
        "maximum_relative_displacement": (spec["operation"]["width_model"]["maximum_relative_displacement"] if spec["operation"]["width_model"] else None),
        "required_width": required_width if operation_kind == "opaque-underlap" else None,
        "scale_bounds": ([0.125, 8] if operation_kind == "opaque-underlap" else None),
        "pixel_transform_applied": False,
        "scale_interpretation": "width-bound-only; pixel registration remains identity",
        "minimum_component_width": actual_width if operation_kind == "opaque-underlap" else None,
        "maximum_cross_thickness": maximum_cross_thickness if operation_kind == "opaque-underlap" else None,
        "component_count": seam_metrics["component_count"] if operation_kind == "opaque-underlap" else None,
        "authorized_width": (spec["operation"]["width_model"]["authorized_width"] if spec["operation"]["width_model"] else None),
        "maximum_width": (spec["operation"]["width_model"]["maximum_width"] if spec["operation"]["width_model"] else None),
        "geometry_supersampling": (8 if operation_kind == "hidden-region-extension" and
                                   spec["operation"]["geometry"]["kind"] == "polygon-rings" else None),
        "max_iterations": spec["color_fill"]["max_iterations"],
        "max_neighbor_visits": spec["color_fill"]["max_neighbor_visits"],
        "donor_samples": fill_stats["fit_samples"],
        "observed_fit_residual": fill_stats["fit_residual"],
        "condition_estimate": fill_stats["condition"],
        "maximum_observed_donor_distance": fill_stats["maximum_donor_distance"],
    }
    artifacts = {
        "layer.png": layer_png,
        "layer-set.json": updated_layer_set_bytes,
        "alpha-provenance.png": map_pngs["alpha-provenance.png"],
        "color-provenance.png": map_pngs["color-provenance.png"],
        "applicability.png": map_pngs["applicability.png"],
        "uncertainty.png": map_pngs["uncertainty.png"],
        "alpha-interval.png": map_pngs["alpha-interval.png"],
        "repair-reason.png": map_pngs["repair-reason.png"],
        "changed-pixels.png": changed_png,
        "provenance-only-changes.png": provenance_only_png,
        "exposure.png": map_pngs["exposure.png"],
        "upper-transmission-before.png": map_pngs["upper-transmission-before.png"],
        "upper-transmission-after.png": map_pngs["upper-transmission-after.png"],
        "before-composite.png": before_png,
        "after-composite.png": after_png,
        **source_error_pngs,
    }
    if operation_kind == "opaque-underlap":
        artifacts["opaque-union-transmission-before.png"] = map_pngs["opaque-union-transmission-before.png"]
        artifacts["opaque-union-transmission-after.png"] = map_pngs["opaque-union-transmission-after.png"]
    artifact_records = [{"path": f"{request['directory']}/{name}", "sha256": sha256_bytes(data), "bytes": len(data)}
                        for name, data in sorted(artifacts.items())]
    input_references = [("spec", {"path": spec_path, "sha256": request["spec"]["sha256"]}),
                        ("layer_set", spec["layer_set"]), ("object_map", spec["object_map"]),
                        ("source", source_reference)]
    input_references.append(("input_origin", {"path": origin_record["path"], "sha256": origin_record["sha256"]}))
    input_references.extend((f"layer-{layer['id']}", layer["source"])
                            for layer in layer_set["document"]["layers"])
    for name, ref in sorted(spec["target"].items()):
        if name not in {"layer_id", "object_id"}:
            input_references.append((name, ref))
    input_references.extend((f"mask-{path}", {"path": path, "sha256": record["sha256"]})
                            for path, record in sorted(masks.items()))
    unique_input_refs = {}
    for label, ref in input_references:
        if ref["path"] in unique_input_refs and unique_input_refs[ref["path"]]["sha256"] != ref["sha256"]:
            _error("source-hash-mismatch", "Consumed inputs have conflicting hashes")
        unique_input_refs[ref["path"]] = ref
    invalidated_constraints = []
    field_status = []
    constraint_fields = [("support_mask", target_object["support_mask"] is not None),
                         ("expected_components", target_object["expected_components"] is not None),
                         ("expected_holes", target_object["expected_holes"] is not None),
                         ("opaque_union", target_object["opaque_union"] is not None)]
    if target_object["expected_features"]:
        constraint_fields.extend(("expected_features[" + feature["id"] + "]", True)
                                for feature in target_object["expected_features"])
    else:
        constraint_fields.append(("expected_features", False))
    for field, present in constraint_fields:
        if not present:
            status = "not-applicable"
        elif alpha_changed_positions:
            status = "invalidated"
            invalidated_constraints.append({"object_id": target_object["id"], "field": field})
        elif field in {"expected_components", "expected_holes", "opaque_union"}:
            status = "unevaluated"
        else:
            status = "consumed"
        field_status.append({"object_id": target_object["id"], "field": field, "status": status})
    field_status.extend((
        {"object_id": target_object["id"], "field": "authority", "status": "consumed"},
        {"object_id": target_object["id"], "field": "alpha_class",
         "status": "unevaluated" if operation_kind == "targeted-color-repair" else "consumed"},
        {"object_id": target_object["id"], "field": "contamination_reference", "status": "not-applicable"},
    ))
    participation = {target_object["id"]: ["target"]}
    for reason, object_ids in (("actual-upper", actual_occluders), ("union", union_member_ids or set()),
                               ("visibility", visibility_occluder_ids), ("scenario", scenario_occluder_ids)):
        for object_id in sorted(object_ids):
            participation.setdefault(object_id, []).append(reason)
    upper_object_ids = {layer["object_id"] for layer in upper_layers}
    participating_ids = set(participation) - {target_object["id"]}
    for obj in object_map["objects"]:
        if obj["id"] not in participating_ids:
            continue
        if obj["contamination_reference"] is not None:
            _error("unsupported-relevant-constraint", "Participating object has an unsupported contamination reference",
                   {"object_id": obj["id"]})
        reasons = participation[obj["id"]]
        authority_checked = any(reason in reasons for reason in ("union", "visibility", "scenario"))
        occlusion_checked = (any(reason in reasons for reason in ("visibility", "scenario")) or
                             ("union" in reasons and obj["id"] in upper_object_ids))
        statuses = {
            "authority": "consumed" if authority_checked else "unevaluated",
            "alpha_class": "consumed" if "union" in reasons else "unevaluated",
            "occludes": ("consumed" if occlusion_checked else
                         "unevaluated" if obj["occludes"] else "not-applicable"),
            "support_mask": "consumed" if obj["support_mask"] is not None else "not-applicable",
            "opaque_union": ("consumed" if obj["id"] in (union_member_ids or set()) else
                             "unevaluated" if obj["opaque_union"] is not None else "not-applicable"),
            "expected_components": "unevaluated" if obj["expected_components"] is not None else "not-applicable",
            "expected_holes": "unevaluated" if obj["expected_holes"] is not None else "not-applicable",
            "contamination_reference": "not-applicable",
        }
        if obj["expected_features"]:
            for feature in obj["expected_features"]:
                statuses[f'expected_features[{feature["id"]}]'] = "unevaluated"
        else:
            statuses["expected_features"] = "not-applicable"
        field_status.extend({"object_id": obj["id"], "field": field, "status": status}
                            for field, status in statuses.items())
    field_status.append({"object_id": target_object["id"], "field": "occludes",
                         "status": "unevaluated" if target_object["occludes"] else "not-applicable"})
    reason_names = {0: "untouched", 85: "opaque-underlap", 170: "hidden-region-extension", 255: "targeted-color-repair"}
    reason_counts = {name: 0 for name in reason_names.values()}
    for index in range(pixel_count):
        reason_counts[reason_names[reason_map[index * 3]]] += 1
    report = {
        "schema": REPORT_SCHEMA, "operation": OPERATION, "status": "partial",
        "delivery_status": "review-only-partial", "numeric_space": spec["numeric_space"],
        "authority": {"operation": spec["operation"]["reference"], "target": target_object["authority"],
                      "authorization": spec["authorization"]["authority"],
                      "authorization_reference": spec["authorization"]["reference"]},
        "target": {"layer_id": target_layer["id"], "object_id": target_layer["object_id"],
                   "semantic_role": target_object["semantic_role"], "alpha_class": target_object["alpha_class"],
                   "depth": depth, "width": width, "height": height},
        "constraints": {
            "consumed": [
                "Hash-pinned source, layer, object, map, mask, and specification identities.",
                "B1 layer order, identity registration, full-canvas dimensions, and explicit numeric space.",
                "Declared object support, operation authority, edit mask, and per-channel authorization.",
                "Supplied geometry, complete opaque-union membership, and native transmission where applicable.",
                "Expected feature masks, layer-sample protections, and composite protections.",
                "Trusted donor provenance, applicability, uncertainty, support, visibility, and model bounds.",
                "Native-depth source-error non-increase and zero-upper-transmission composite invariance.",
                "Exposure scenario occluder order, visibility masks, kind, and transmission code.",
                "Actual staged filesystem bytes, decoded PNG samples, report, and repaired layer-set hash read-back.",
            ],
            "unevaluated": [
                "B1 comparison tolerance; stricter per-channel repair source-error gates are used.",
                "Apple renderer behavior, native resampling, and appearance-specific output.",
                "Hidden-region semantic truth and owner visual acceptance.",
                "Contamination-reference diagnostics; the target operation does not claim decontamination.",
            ],
            "invalidated": invalidated_constraints,
            "field_status": field_status,
            "participation": participation,
            "reaudit_required": bool(invalidated_constraints),
            "reaudit_action": ("Re-audit or re-author invalidated object-map geometry before downstream use."
                               if invalidated_constraints else None),
        },
        "inputs": [_reference_record(root, ref) for _, ref in sorted(unique_input_refs.items())],
        "algorithm": {"id": f"region-repair-{operation_kind}-{spec['color_fill']['method']}",
                      "version": "1.0.0", "parameters": parameters, "work_units": planned_work,
                      "resource_accounting": preflight["resource_accounting"]},
        "counts": {"edit_pixels": edit_count, "changed_pixels": changed_pixel_count,
                   "changed_samples": changed_sample_count,
                   "inferred_alpha_pixels": len(alpha_changed_positions),
                   "inferred_color_pixels": len(color_changed_positions),
                   "unknown_alpha_pixels": alpha_unknown, "unknown_color_pixels": color_unknown,
                   "in_scope_pixels": in_scope_pixels, "out_of_scope_pixels": out_of_scope_pixels,
                   "in_scope_unresolved_alpha_pixels": alpha_unknown,
                   "in_scope_unresolved_color_pixels": color_unknown,
                   "color_not_applicable_pixels": color_not_applicable,
                   "provenance_only_color_pixels": len(provenance_only_positions)},
        "protection": {"outside_edit_changed_samples": outside_changed,
                       "protected_layer_changed_samples": protected_layer_changed,
                       "protected_composite_changed_samples": protected_composite_changed,
                       "zero_transmission_composite_changed_samples": zero_transmission_changed},
        "transmission": transmission_reports,
        "source_error": source_error,
        "visibility": extension_visibility_counts,
        "exposure": {"baseline_upper_transmission": baseline_visibility,
            "scenarios": exposure_reports},
        "reason_map": {"schema": "ios-icon-studio-region-repair-reason-1.0",
                       "encoding": "RGB8 replicated code; data only; 0 means untouched",
                       "codes": {"untouched": 0, "opaque-underlap": 85,
                                 "hidden-region-extension": 170, "targeted-color-repair": 255},
                       "artifact": "repair-reason.png", "counts": reason_counts},
        "provenance": {"changed_alpha_code": PROVENANCE_INFERRED,
                       "changed_color_code": PROVENANCE_INFERRED,
                       "changed_uncertainty_code": MAP_UNKNOWN_UNBOUNDED,
                       "inherited_maps_preserved": True,
                       "unknown_b2_placeholders_used_as_donors": False,
                       "input_origin_mode": origin_record["mode"]},
        "resources": {"estimated_peak_bytes": estimated_peak, "elapsed_seconds": round(elapsed, 6),
                      "harmonic_iterations": fill_stats["harmonic_iterations"],
                      "harmonic_neighbor_visits": fill_stats["neighbor_visits"],
                      "harmonic_residual": fill_stats["harmonic_residual"],
                      "harmonic_residual_post_storage": fill_stats["harmonic_residual_post_storage"],
                      "harmonic_component_count": fill_stats.get("harmonic_component_count", 0),
                      "harmonic_components": fill_stats.get("harmonic_components", []),
                      "geometry_samples": geometry_samples,
                      "geometry_work_units": work_budget.geometry_work_units,
                      "harmonic_work_units": work_budget.harmonic_work_units,
                      "shared_work_units": work_budget.used,
                      "shared_work_limit": work_budget.limit},
        "artifacts": artifact_records,
        "limitations": [
            "All synthesized alpha and color remain inferred and review-only.",
            "Hidden-region values are not recovered truth; exposure scenarios are hypothetical.",
            "The reference compositor is the accepted B1 numeric source-over model, not Apple renderer equivalence.",
            "Affine maximum donor distance uses a conservative Manhattan metric.",
            "No native assembly, Apple rendering, compilation, or owner visual acceptance was performed.",
        ],
        "native_compile": "not-run", "owner_visual_acceptance": "not-evaluated",
    }
    _validate_report(report)
    report_bytes = _json_bytes(report)
    if len(report_bytes) > 8 * 1024 * 1024:
        _error("limit-exceeded", "Repair report exceeds the inherited 8 MiB report limit")
    artifacts["report.json"] = report_bytes
    expected_pngs = {
        "layer.png": (bytes(changed_layer_samples),
                      (width, height, depth, target_layer["facts"]["color_type"])),
        "before-composite.png": (bytes(before_composite), (width, height, depth, 6)),
        "after-composite.png": (bytes(after_composite), (width, height, depth, 6)),
        "source-error-before.png": (source_error_raw["source-error-before.png"], (width, height, depth, 6)),
        "source-error-after.png": (source_error_raw["source-error-after.png"], (width, height, depth, 6)),
        "source-error-comparable.png": (source_error_raw["source-error-comparable.png"], (width, height, 8, 2)),
        "source-error-newly-visible.png": (source_error_raw["source-error-newly-visible.png"], (width, height, 8, 2)),
        "source-error-authorized-mask.png": (source_error_raw["source-error-authorized-mask.png"], (width, height, 8, 2)),
        "source-error-authorized-increases.png": (source_error_raw["source-error-authorized-increases.png"], (width, height, 8, 2)),
        "changed-pixels.png": (bytes(changed_pixels), (width, height, 8, 2)),
        "provenance-only-changes.png": (bytes(provenance_only_mask), (width, height, 8, 2)),
        "alpha-provenance.png": (bytes(alpha_prov), (width, height, 8, 2)),
        "color-provenance.png": (bytes(color_prov), (width, height, 8, 2)),
        "applicability.png": (bytes(applicability), (width, height, 8, 2)),
        "uncertainty.png": (bytes(uncertainty), (width, height, 8, 2)),
        "alpha-interval.png": (bytes(interval), (width, height, depth, 2)),
        "repair-reason.png": (bytes(reason_map), (width, height, 8, 2)),
        "exposure.png": (bytes(exposure_union), (width, height, 8, 2)),
        "upper-transmission-before.png": (bytes(upper_transmission_before), (width, height, depth, 2)),
        "upper-transmission-after.png": (bytes(upper_transmission_after), (width, height, depth, 2)),
    }
    if operation_kind == "opaque-underlap":
        expected_pngs["opaque-union-transmission-before.png"] = (
            bytes(union_transmission_before), (width, height, depth, 2))
        expected_pngs["opaque-union-transmission-after.png"] = (
            bytes(union_transmission_after), (width, height, depth, 2))
    directory, published = _publish_verified(root, request["directory"], artifacts, expected_pngs, deadline)
    return {"status": "partial", "operation": OPERATION, "directory": directory,
            "artifacts": published, "counts": report["counts"], "elapsed_seconds": round(time.monotonic() - started, 6)}
