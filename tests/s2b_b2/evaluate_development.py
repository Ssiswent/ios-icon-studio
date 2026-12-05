#!/usr/bin/env python3
"""Run preregistered public B2 fixtures through the CLI and independently score outputs."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

from independent_fixtures import (
    SRGB,
    coordinate_holdout,
    generated_shape,
    opaque_source,
    pixel_bytes,
    png_bytes,
    read_filter0,
    round_half_up,
    srgb_decode,
    srgb_encode,
    write_bytes,
    write_json,
)


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "skills" / "ios-icon-studio" / "scripts" / "ios_icon_studio.py"
FIXTURE_SPEC_PATH = Path(__file__).with_name("fixture_spec.json")
FIXTURE_SPEC = json.loads(FIXTURE_SPEC_PATH.read_text(encoding="utf-8"))
METRICS = FIXTURE_SPEC["frozen_metrics"]
DEPTHS = (8, 16)
SPACES = ("encoded", "linear-srgb")


def _code(value: float, depth: int) -> int:
    return min((1 << depth) - 1, max(0, math.floor(value * ((1 << depth) - 1) + 0.5)))


def _color_at(family: str, instance: int, x: int, y: int, width: int, height: int,
              depth: int, space: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    if family == "F04-contrast-sweep":
        contrast = (0.0, 0.02, 0.05, 0.1, 0.3, 0.4, 0.6, 0.9)[instance]
        return (_code(0.05, depth), _code(0.5, depth), _code(0.6, depth)), (
            _code(0.05 + contrast, depth), _code(0.5, depth), _code(0.6, depth))
    if family == "F08-textured-colors":
        u, v = x / max(1, width - 1), y / max(1, height - 1)
        wobble = (((x * 17 + y * 29 + instance * 13) % 31) / 30 - 0.5) * 0.28
        background = (_code(0.18 + u * 0.1 + wobble, depth), _code(0.3 + v * 0.1 - wobble, depth), _code(0.68 + wobble, depth))
        foreground = (_code(0.88 - v * 0.08 - wobble, depth), _code(0.12 + u * 0.08 + wobble, depth), _code(0.15 + wobble, depth))
        return background, foreground
    if family == "F09-multimodal":
        if ((x // 5 + y // 5 + instance) % 2) == 0:
            return tuple(_code(value, depth) for value in (0.08, 0.12, 0.72)), tuple(_code(value, depth) for value in (0.9, 0.1, 0.12))
        return tuple(_code(value, depth) for value in (0.72, 0.1, 0.08)), tuple(_code(value, depth) for value in (0.12, 0.82, 0.12))
    if family == "F07-affine-colors":
        u, v = x / max(1, width - 1), y / max(1, height - 1)
        background = (0.08 + 0.12 * u, 0.16 + 0.08 * v, 0.68 + 0.12 * u)
        foreground = (0.82 - 0.1 * v, 0.1 + 0.13 * u, 0.12 + 0.1 * v)
        if space == "linear-srgb":
            background = tuple(srgb_encode(value) for value in background)
            foreground = tuple(srgb_encode(value) for value in foreground)
        return tuple(_code(value, depth) for value in background), tuple(_code(value, depth) for value in foreground)
    if family == "F10-space-mismatch":
        if instance % 2:
            return tuple(_code(value, depth) for value in (0.08, 0.16, 0.72)), tuple(_code(value, depth) for value in (0.88, 0.12, 0.08))
        return (_code(0.08, depth),) * 3, (_code(0.88, depth),) * 3
    return tuple(_code(value, depth) for value in (0.08, 0.42, 0.78)), tuple(_code(value, depth) for value in (0.9, 0.12, 0.1))


def _case_data(family: str, instance: int, depth: int, space: str) -> dict:
    width = height = 48
    if family in {"F05a-flat-translucent", "F05b-background-only"}:
        width, height = 1, 1
        alpha_code = round_half_up(Fraction((instance + 1) * ((1 << depth) - 1), 10))
        alpha = [alpha_code]
        trimap = [128]
    elif family == "F16-native-16-bit":
        width, height = 4, 1
        alphas = [0, 1 + instance % 3, 10 + instance, 65535]
        alpha = alphas
        trimap = [0, 128, 128, 255]
    else:
        coverage = generated_shape(family, instance, width, height)
        alpha = []
        trimap = []
        for y in range(height):
            for x in range(width):
                amount = coverage[y * width + x]
                if family == "F06-radial-fade" and amount:
                    distance = math.hypot((x + 0.5) - width / 2, (y + 0.5) - height / 2) / (width * 0.5)
                    amount *= max(0.25, 1.0 - min(0.75, distance * 0.65))
                scaled_alpha = amount * ((1 << depth) - 1)
                alpha_code = round_half_up(scaled_alpha) if isinstance(scaled_alpha, Fraction) else math.floor(scaled_alpha + 0.5)
                alpha.append(alpha_code)
                trimap.append(0 if alpha_code == 0 else 255 if alpha_code == (1 << depth) - 1 else 128)
        if family == "F06-radial-fade":
            interior_codes = {alpha[index] for index, amount in enumerate(coverage) if amount == 1}
            if len(interior_codes) < 2 or min(interior_codes) <= 0 or max(interior_codes) >= (1 << depth) - 1:
                raise ValueError("F06 fixture lacks multiple subopaque full-coverage interior codes")
    background_colors, foreground_colors = [], []
    source_pixels = []
    maximum = (1 << depth) - 1
    actual_space = "linear-srgb" if family == "F10-space-mismatch" else space
    for index, alpha_code in enumerate(alpha):
        x, y = index % width, index // width
        background, foreground = _color_at(family, instance, x, y, width, height, depth, space)
        background_colors.append(background)
        foreground_colors.append(foreground)
        source_pixels.append(opaque_source(background, foreground, Fraction(alpha_code, maximum), depth, actual_space))
    if family == "F04-contrast-sweep" and instance == 0:
        # The zero-contrast case is intentionally unidentifiable.
        foreground_colors = list(background_colors)
        source_pixels = list(background_colors)
    return {"width": width, "height": height, "depth": depth, "space": space, "alpha_codes": alpha,
            "trimap": trimap, "background_colors": background_colors, "foreground_colors": foreground_colors,
            "source_pixels": source_pixels, "family": family, "instance": instance}


def _rgb_data(codes: list[tuple[int, int, int]], depth: int) -> bytes:
    return b"".join(pixel_bytes(pixel, depth) for pixel in codes)


def _read_samples(data: bytes, index: int, depth: int, channels: int) -> tuple[int, ...]:
    bps = depth // 8
    start = index * channels * bps
    return tuple(int.from_bytes(data[start + item * bps:start + (item + 1) * bps], "big") for item in range(channels))


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def _work_value(code: int, depth: int, space: str) -> float:
    normalized = code / ((1 << depth) - 1)
    return srgb_decode(normalized) if space == "linear-srgb" else normalized


def _independent_known_interval(data: dict, index: int, space: str) -> tuple[float, float] | None:
    depth = data["depth"]
    maximum = (1 << depth) - 1
    actual_space = "linear-srgb" if data["family"] == "F10-space-mismatch" else space
    if actual_space != space:
        return None
    composite = data["source_pixels"][index]
    foreground = data["foreground_colors"][index]
    background = data["background_colors"][index]
    lower, upper = 0.0, 1.0
    informative = False
    for c_code, f_code, b_code in zip(composite, foreground, background):
        c_low_code, c_high_code = max(0, 2 * c_code - 1), min(2 * maximum, 2 * c_code + 1)
        c_low, c_high = c_low_code / (2 * maximum), c_high_code / (2 * maximum)
        if space == "linear-srgb":
            c_low, c_high = srgb_decode(c_low), srgb_decode(c_high)
        f_value, b_value = _work_value(f_code, depth, space), _work_value(b_code, depth, space)
        difference = f_value - b_value
        if abs(difference) <= 1e-15:
            if c_high < b_value - 1e-12 or c_low > b_value + 1e-12:
                return None
            continue
        informative = True
        values = ((c_low - b_value) / difference, (c_high - b_value) / difference)
        lower = max(lower, min(values))
        upper = min(upper, max(values))
        if lower > upper + 1e-12:
            return None
    if not informative:
        return None
    lower, upper = max(0.0, lower), min(1.0, upper)
    estimate_code = min(maximum, max(0, math.floor(((lower + upper) / 2) * maximum + 0.5)))
    low_code = max(0, math.floor(lower * maximum + 1e-12))
    high_code = min(maximum, math.ceil(upper * maximum - 1e-12))
    radius = max(estimate_code - low_code, high_code - estimate_code) / maximum
    return (lower, upper) if radius <= METRICS["known_fb"]["maximum_alpha_radius"] else None


def _truth_contrast(data: dict, index: int, space: str) -> float:
    depth = data["depth"]
    actual_space = "linear-srgb" if data["family"] == "F10-space-mismatch" else space
    foreground = [_work_value(code, depth, actual_space) for code in data["foreground_colors"][index]]
    background = [_work_value(code, depth, actual_space) for code in data["background_colors"][index]]
    return math.sqrt(sum((f - b) ** 2 for f, b in zip(foreground, background)))


def _condition_inf3(matrix: list[list[float]]) -> float:
    augmented = [row[:] + [1.0 if r == c else 0.0 for c in range(3)] for r, row in enumerate(matrix)]
    for column in range(3):
        pivot = max(range(column, 3), key=lambda row: abs(augmented[row][column]))
        if abs(augmented[pivot][column]) < 1e-12:
            return math.inf
        augmented[column], augmented[pivot] = augmented[pivot], augmented[column]
        divisor = augmented[column][column]
        augmented[column] = [value / divisor for value in augmented[column]]
        for row in range(3):
            if row != column:
                factor = augmented[row][column]
                augmented[row] = [augmented[row][i] - factor * augmented[column][i] for i in range(6)]
    norm = max(sum(abs(value) for value in row) for row in matrix)
    inverse_norm = max(sum(abs(value) for value in row[3:]) for row in augmented)
    return norm * inverse_norm


def _local_support_eligible(data: dict, index: int, space: str) -> bool:
    if _truth_contrast(data, index, space) < METRICS["positive_minimum_contrast_norm"]:
        return False
    width, height = data["width"], data["height"]
    x, y = index % width, index // width
    radius = FIXTURE_SPEC["generator_parameters"]["local_model_parameters"]["radius"]
    object_id = data["family"]
    model = FIXTURE_SPEC["generator_parameters"]["local_model_parameters"]["model_by_family"].get(data["family"], "constant")
    for label, class_value in (("background", 0), ("foreground", 255)):
        samples = []
        for sy in range(max(0, y - radius), min(height, y + radius + 1)):
            for sx in range(max(0, x - radius), min(width, x + radius + 1)):
                sample_index = sy * width + sx
                if data["trimap"][sample_index] == class_value:
                    samples.append(((sx - x) / radius, (sy - y) / radius,
                                    coordinate_holdout(object_id, sx, sy, label)))
        fit = [(sx, sy) for sx, sy, holdout in samples if not holdout]
        holdout_count = sum(holdout for _, _, holdout in samples)
        if len(samples) < 6 or holdout_count < 1 or len(fit) < (3 if model == "constant" else 4):
            return False
        if model == "affine":
            rows = [(1.0, sx, sy) for sx, sy in fit]
            normal = [[sum(row[i] * row[j] for row in rows) for j in range(3)] for i in range(3)]
            if _condition_inf3(normal) > 1000:
                return False
    return True


def _passes_ratio(numerator: int, denominator: int, threshold: float) -> bool:
    return denominator > 0 and numerator / denominator >= threshold


def _uncertainty_bound(code: int, authoritative_maximum: float | None) -> float | None:
    if code == 254:
        return None
    return code / 1000 if code < 254 else authoritative_maximum


def _alpha_interval_observation(truth_code: int, estimate_code: int, low_code: int, high_code: int,
                                depth: int) -> dict:
    maximum = (1 << depth) - 1
    return {"truth_contained": low_code <= truth_code <= high_code,
            "radius": max(estimate_code - low_code, high_code - estimate_code) / maximum,
            "absolute_error": abs(estimate_code - truth_code) / maximum}


def _inferred_alpha_summary(observations: list[dict]) -> dict:
    count = len(observations)
    covered = sum(item["truth_contained"] for item in observations)
    gross = sum(item["absolute_error"] > 0.10 for item in observations)
    return {"sample_count": count, "interval_covered": covered,
            "interval_calibration": covered / count if count else None,
            "gross_error_count": gross, "gross_error_fraction": gross / count if count else None,
            "out_of_band_count": sum(not item["alpha_band"] for item in observations),
            "radius_violations": sum(item["radius_violation"] for item in observations)}


def _counterfactual_background_metrics(data: dict, index: int, method: str, alpha_code: int,
                                       rgb_codes: tuple[int, int, int], interval_codes: tuple[int, int, int],
                                       premultiplied_code: int, uncertainty_summary: dict) -> dict:
    depth, maximum = data["depth"], (1 << data["depth"]) - 1
    space = "linear-srgb" if data["family"] == "F10-space-mismatch" else data["space"]
    alpha_output = alpha_code / maximum
    alpha_truth = data["alpha_codes"][index] / maximum
    foreground_truth = [_work_value(code, depth, space) for code in data["foreground_colors"][index]]
    foreground_output = [_work_value(code, depth, space) for code in rgb_codes]
    lower, _, upper = interval_codes
    alpha_radius = max(alpha_code - lower, upper - alpha_code) / maximum
    premultiplied_radius = _uncertainty_bound(
        premultiplied_code, uncertainty_summary.get("maximum_premultiplied_radius"))
    errors, bounds, violations = [], [], 0
    for background_code in (0, maximum, (data["instance"] * 2654435761 + index * 97) % (maximum + 1)):
        background = _work_value(background_code, depth, space)
        for channel in range(3):
            expected = alpha_truth * foreground_truth[channel] + (1 - alpha_truth) * background
            actual = alpha_output * foreground_output[channel] + (1 - alpha_output) * background
            error = abs(actual - expected)
            errors.append(error)
            if method == "known-fb-projection":
                bound = alpha_radius * abs(foreground_truth[channel] - background)
                bounds.append(bound)
                violations += int(error > bound + 1e-12)
            elif method == "supplied-alpha":
                if premultiplied_radius is None:
                    violations += 1
                else:
                    bounds.append(premultiplied_radius)
                    violations += int(error > premultiplied_radius + 1e-12)
    return {"sample_count": len(errors), "maximum_error": max(errors, default=None),
            "mae": statistics.mean(errors) if errors else None, "maximum_bound": max(bounds, default=None),
            "bound_sample_count": len(bounds), "bound_violations": violations,
            "bound_unknown": method == "supplied-alpha" and premultiplied_radius is None,
            "working_space": space, "includes_emitted_sample_codes": True, "errors": errors, "bounds": bounds}


def _requires_color_evaluation(method: str, family: str, eligible: set[int], resolved: set[int]) -> bool:
    positive_known = family in {"F02-disc-edge", "F03-rotated-polygon", "F05a-flat-translucent", "F06-radial-fade", "F06a-anchored-linear-fade", "F06b-anchored-radial-fade", "F10-space-mismatch"}
    positive_local = family in {"F02-disc-edge", "F03-rotated-polygon", "F06a-anchored-linear-fade", "F06b-anchored-radial-fade", "F07-affine-colors"}
    return bool(eligible) and not resolved and (
        (method == "known-fb-projection" and positive_known)
        or (method == "supplied-alpha" and family != "F16-native-16-bit")
        or (method == "local-trusted-projection" and positive_local))


def _positive_known_case(family: str, instance: int, space: str) -> bool:
    return family in {"F02-disc-edge", "F03-rotated-polygon", "F05a-flat-translucent", "F06-radial-fade",
                      "F06a-anchored-linear-fade", "F06b-anchored-radial-fade"} or (
        family == "F10-space-mismatch" and instance % 2 == 1 and space == "linear-srgb")


def _undefined_denominator_entries(rows: list[dict]) -> list[dict]:
    entries = []
    for row in rows:
        alpha_eligible = row.get("scored_eligible_unknown_band", 0)
        alpha_resolved = row.get("scored_resolved_unknown_band", row.get("resolved_unknown_band", 0))
        if alpha_eligible == 0 or alpha_resolved == 0:
            entries.append({"family": row["family"], "method": row["method"], "depth": row["depth"],
                            "space": row["space"], "instance": row["instance"], "metric": "alpha-accuracy",
                            "eligible": alpha_eligible, "resolved": alpha_resolved,
                            "reason": row["evaluation_scope"] if row["evaluation_scope"].startswith("unsupported-")
                            else "no independently eligible resolved alpha samples"})
        color = row.get("color_evaluation", {})
        if color.get("eligible_pixels", 0) > 0 and color.get("resolved_pixels", 0) == 0:
            entries.append({"family": row["family"], "method": row["method"], "depth": row["depth"],
                            "space": row["space"], "instance": row["instance"], "metric": "conditional-color",
                            "eligible": color["eligible_pixels"], "resolved": color["resolved_pixels"],
                            "reason": "no resolved color samples in the independently eligible set"})
        heldout = row.get("heldout_background", {})
        if row["method"] == "local-trusted-projection" and heldout.get("eligible_pixels", 0) > 0 and heldout.get("resolved_pixels", 0) == 0:
            entries.append({"family": row["family"], "method": row["method"], "depth": row["depth"],
                            "space": row["space"], "instance": row["instance"], "metric": "heldout-background",
                            "eligible": heldout["eligible_pixels"], "resolved": heldout["resolved_pixels"],
                            "reason": "no resolved colors in the independently eligible local set"})
    return entries


def _unsupported_strata(rows: list[dict]) -> list[dict]:
    groups = {}
    for row in rows:
        if not row["evaluation_scope"].startswith("unsupported-"):
            continue
        key = (row["family"], row["method"], row["depth"], row["space"])
        group = groups.setdefault(key, {"case_count": 0, "instances": [], "reason": row["evaluation_scope"]})
        group["case_count"] += 1
        group["instances"].append(row["instance"])
    return [{"family": key[0], "method": key[1], "depth": key[2], "space": key[3],
             "case_count": value["case_count"], "instances": sorted(value["instances"]), "reason": value["reason"]}
            for key, value in sorted(groups.items())]


def _pixel_contract_errors(alpha: int, rgb: tuple[int, int, int], low: int, center: int, high: int,
                           alpha_provenance: int, color_provenance: int, applicability: int) -> list[str]:
    errors = []
    if low > center or center > high:
        errors.append("alpha interval is not ordered around its estimate")
    if alpha_provenance not in {0, 85, 170, 255} or color_provenance not in {0, 85, 170, 255}:
        errors.append("provenance code is outside the declared enum")
    if applicability not in {0, 3, 7}:
        errors.append("applicability bitfield is outside the declared enum")
    if alpha == 0 and any(rgb):
        errors.append("zero-alpha output contains hidden RGB")
    if color_provenance == 0 and any(rgb):
        errors.append("unknown-color placeholder contains nonzero RGB")
    if alpha_provenance == 0 and color_provenance != 0:
        errors.append("color is marked known while alpha is unknown")
    if color_provenance != 0 and not applicability & 0b100:
        errors.append("color provenance claims a non-applicable color")
    if alpha_provenance == 0 and applicability & 0b010 == 0 and alpha != 0:
        errors.append("non-applicable alpha contains a sample")
    return errors


def _cli(root: Path, request_ref: dict) -> tuple[dict, str, int]:
    request_path = root / request_ref["path"]
    completed = subprocess.run([sys.executable, str(CLI), "--workspace", str(root), "--request", request_ref["path"]],
                               capture_output=True, text=True, timeout=30, check=False)
    try:
        response = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"CLI returned invalid JSON for {request_path.name}: {completed.stderr}") from exc
    if response.get("operation") != "image.layer-extract.v1":
        raise RuntimeError(f"CLI dispatched an unexpected operation: {response}")
    return response, completed.stderr, completed.returncode


def _artifact_contract_findings(root: Path, base_dir: Path, data: dict, response: dict, report: dict,
                                expected_inputs: dict, arrays: dict) -> list[str]:
    findings = []
    pixel_count = data["width"] * data["height"]
    expected_lengths = {"layer": pixel_count * 4 * (data["depth"] // 8),
                        "intervals": pixel_count * 3 * (data["depth"] // 8),
                        "alpha_prov": pixel_count * 3, "color_prov": pixel_count * 3,
                        "applicability": pixel_count * 3, "uncertainty": pixel_count * 3, "reason": pixel_count * 3}
    for name, expected_length in expected_lengths.items():
        if len(arrays.get(name, b"")) != expected_length:
            findings.append(f"independent read-back sample count is wrong for {name}")
            return findings
    if report.get("schema") != "ios-icon-studio-layer-extraction-report-1.0":
        findings.append("report schema identifier is invalid")
    uncertainty_encoding = report.get("uncertainty_encoding", {})
    if (uncertainty_encoding.get("finite_max_code") != 253
            or uncertainty_encoding.get("unknown_or_unbounded") != 254
            or uncertainty_encoding.get("saturation") != 255):
        findings.append("uncertainty encoding does not distinguish finite saturation from unknown values")
    if report.get("operation") != "image.layer-extract.v1" or report.get("status") != response.get("status"):
        findings.append("response/report operation or status mismatch")
    if response.get("counts") != report.get("counts"):
        findings.append("response counts differ from the retained report")
    if response.get("directory") != base_dir.relative_to(root).as_posix():
        findings.append("operation response output directory differs from read-back location")
    if (report.get("object", {}).get("id") != data["family"] or report.get("numeric_space") != data["space"]
            or report.get("native_depth") != data["depth"]):
        findings.append("report object, numerical space, or native depth differs from the independent fixture")
    uncertainty_summary = report.get("uncertainty_summary", {})
    for name in ("maximum_alpha_radius", "maximum_straight_color_radius", "maximum_premultiplied_radius"):
        value = uncertainty_summary.get(name)
        if value is not None and (not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0):
            findings.append(f"reported {name} is not a finite nonnegative radius")
    counts = report.get("counts", {})
    if counts.get("scope_pixels", -1) + counts.get("outside_scope_pixels", -1) != data["width"] * data["height"]:
        findings.append("scope counts do not match the requested canvas")
    unknown = [index for index, value in enumerate(data["trimap"]) if value == 128]
    if counts.get("eligible_unknown_pixels") != len(unknown):
        findings.append("requested unknown count does not match the independent trimap")
    observed = {"resolved_alpha_pixels": 0, "resolved_color_pixels": 0, "unknown_alpha_pixels": 0,
                "unknown_color_pixels": 0, "alpha_only_pixels": 0, "resolved_unknown_pixels": 0,
                "abstained_unknown_pixels": 0}
    reason_code_counts = {code: 0 for code in report.get("reason_codes", {}).values()}
    reason_codes = report.get("reason_codes", {})
    for index, trimap_value in enumerate(data["trimap"]):
        alpha = _read_samples(arrays["layer"], index, data["depth"], 4)[3]
        rgb = _read_samples(arrays["layer"], index, data["depth"], 4)[:3]
        low, center, high = _read_samples(arrays["intervals"], index, data["depth"], 3)
        alpha_prov = arrays["alpha_prov"][index * 3]
        color_prov = arrays["color_prov"][index * 3]
        applicability = arrays["applicability"][index * 3]
        reason = arrays["reason"][index * 3]
        uncertainty_codes = arrays["uncertainty"][index * 3:index * 3 + 3]
        if any(value != arrays["alpha_prov"][index * 3] for value in arrays["alpha_prov"][index * 3:index * 3 + 3]):
            findings.append(f"alpha provenance is not RGB-replicated at pixel {index}")
        if len(set(arrays["color_prov"][index * 3:index * 3 + 3])) != 1 or len(set(arrays["applicability"][index * 3:index * 3 + 3])) != 1 or len(set(arrays["reason"][index * 3:index * 3 + 3])) != 1:
            findings.append(f"replicated contract map differs across channels at pixel {index}")
        findings.extend(f"pixel {index}: {message}" for message in
                        _pixel_contract_errors(alpha, rgb, low, center, high, alpha_prov, color_prov, applicability))
        if alpha_prov and center != alpha:
            findings.append(f"stored alpha differs from interval estimate at pixel {index}")
        if not alpha_prov and alpha != 0:
            findings.append(f"unknown alpha placeholder is nonzero at pixel {index}")
        if applicability == 3 and high != 0:
            findings.append(f"color marked not-applicable despite positive feasible alpha at pixel {index}")
        if trimap_value == 128 and alpha_prov and applicability == 3 and high == 0:
            if uncertainty_codes[1:] != bytes((0, 0)):
                findings.append(f"exact-zero output does not report zero premultiplied and straight-color uncertainty at pixel {index}")
        if trimap_value == 128 and alpha_prov and applicability & 0b100 and not color_prov:
            if uncertainty_codes[1:] != bytes((254, 254)):
                findings.append(f"alpha-only output claims finite color uncertainty for unknown RGB at pixel {index}")
        if trimap_value == 128 and color_prov and 254 in uncertainty_codes[1:]:
            findings.append(f"resolved color output marks a conditional color bound unknown at pixel {index}")
        if trimap_value == 128 and not alpha_prov and uncertainty_codes != bytes((254, 254, 254)):
            findings.append(f"unresolved output uncertainty is not marked unknown at pixel {index}")
        if reason not in set(reason_codes.values()):
            findings.append(f"reason map contains an undeclared code at pixel {index}")
        if trimap_value == 0:
            if (rgb + (alpha, low, center, high, alpha_prov, color_prov, applicability)) != (0, 0, 0, 0, 0, 0, 0, 170, 0, 3):
                findings.append(f"known transparent endpoint differs from its independent contract at pixel {index}")
        elif trimap_value == 255:
            maximum = (1 << data["depth"]) - 1
            expected = (*data["source_pixels"][index], maximum, maximum, maximum, maximum, 170, 255, 7)
            if (rgb + (alpha, low, center, high, alpha_prov, color_prov, applicability)) != expected:
                findings.append(f"known opaque endpoint differs from its independent contract at pixel {index}")
        elif trimap_value == 64:
            if rgb != (0, 0, 0) or alpha or alpha_prov or color_prov or applicability:
                findings.append(f"outside-scope pixel contains published layer content at pixel {index}")
        if trimap_value != 128:
            continue
        observed["resolved_alpha_pixels"] += int(alpha_prov != 0)
        observed["resolved_color_pixels"] += int(color_prov != 0)
        observed["unknown_alpha_pixels"] += int(alpha_prov == 0)
        observed["unknown_color_pixels"] += int(bool(applicability & 0b100) and color_prov == 0)
        observed["alpha_only_pixels"] += int(alpha_prov != 0 and bool(applicability & 0b100) and color_prov == 0)
        fully = alpha_prov != 0 and (not applicability & 0b100 or color_prov != 0)
        observed["resolved_unknown_pixels"] += int(fully)
        observed["abstained_unknown_pixels"] += int(not fully)
        reason_code_counts[reason] = reason_code_counts.get(reason, 0) + 1
    for key, value in observed.items():
        if counts.get(key) != value:
            findings.append(f"reported {key} count does not match emitted maps")
    declared_reasons = report.get("reason_counts", {})
    for name, code in report.get("reason_codes", {}).items():
        if declared_reasons.get(name, 0) != reason_code_counts.get(code, 0):
            findings.append(f"reason count for {name} does not match emitted map")
    if sum(declared_reasons.values()) != len(unknown):
        findings.append("reason counts do not account for every requested unknown pixel")
    for name, reference in expected_inputs.items():
        record = report.get("inputs", {}).get(name)
        path = root / reference["path"]
        if record is None or any(record.get(key) != reference.get(key) for key in ("path", "sha256")):
            findings.append(f"reported input reference is missing or differs for {name}")
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != reference["sha256"]:
            findings.append(f"pinned input bytes changed or are missing for {name}")
        elif record is not None and record.get("bytes") != path.stat().st_size:
            findings.append(f"reported input byte count differs for {name}")
    if set(report.get("inputs", {})) != set(expected_inputs):
        findings.append("reported input inventory contains missing or unexpected entries")
    output_names = {"layer.png", "alpha-interval.png", "alpha-provenance.png", "color-provenance.png",
                    "applicability.png", "uncertainty.png", "reason.png"}
    output_records = {record.get("path"): record for record in report.get("outputs", [])}
    if len(report.get("outputs", [])) != len(output_names) or set(output_records) != output_names:
        findings.append("report output inventory differs from the required artifact set")
    for name in output_names:
        path = base_dir / name
        record = output_records.get(name)
        if not path.is_file() or record is None:
            findings.append(f"required output is missing: {name}")
        elif path.stat().st_size != record.get("bytes") or hashlib.sha256(path.read_bytes()).hexdigest() != record.get("sha256"):
            findings.append(f"output hash or byte count differs from report: {name}")
    published = response.get("artifacts", [])
    published_by_name = {record.get("path", "").rsplit("/", 1)[-1]: record for record in published}
    expected_published = output_names | {"report.json"}
    if len(published) != len(expected_published) or set(published_by_name) != expected_published:
        findings.append("operation response artifact inventory differs from the retained report")
    for name, record in output_records.items():
        published_record = published_by_name.get(name, {})
        if any(published_record.get(key) != record.get(key) for key in ("sha256", "bytes")):
            findings.append(f"operation response artifact digest or size differs from report: {name}")
    report_path = base_dir / "report.json"
    report_record = published_by_name.get("report.json", {})
    if not report_path.is_file() or report_record.get("bytes") != report_path.stat().st_size or report_record.get("sha256") != hashlib.sha256(report_path.read_bytes()).hexdigest():
        findings.append("operation response report artifact digest or size differs from read-back bytes")
    return findings


def _run_one(root: Path, data: dict, method: str, case_number: int) -> dict:
    width, height, depth, space = data["width"], data["height"], data["depth"], data["space"]
    base = f"inputs/case-{case_number}"
    source_ref = write_bytes(root, f"{base}/source.png", png_bytes(width, height, depth, 2, _rgb_data(data["source_pixels"], depth), SRGB))
    trimap_samples = b"".join(bytes((value, value, value)) for value in data["trimap"])
    trimap_ref = write_bytes(root, f"{base}/trimap.png", png_bytes(width, height, 8, 2, trimap_samples))
    object_id, authority = data["family"], "user-confirmed"
    object_map = {"schema": "ios-icon-studio-object-map-1.0", "canvas": {"width": width, "height": height},
                  "source": source_ref, "registration": {"kind": "integer-translation", "dx": 0, "dy": 0},
                  "comparison": {"kind": "sample-codes", "max_channel_delta": 0}, "protected_regions": [],
                  "objects": [{"id": object_id, "semantic_role": "public synthetic development object", "authority": authority,
                               "authority_reference": "public synthetic fixture declaration", "alpha_class": "mixed", "occludes": [],
                               "support_mask": None, "expected_components": None, "expected_holes": None, "expected_features": [],
                               "opaque_union": None, "contamination_reference": None}]}
    map_ref = write_json(root, f"{base}/object-map.json", object_map)
    expected_inputs = {"source": source_ref, "trimap": trimap_ref, "object_map": map_ref}
    needs_aligned_colors = method == "known-fb-projection" and data["family"] in {"F07-affine-colors", "F08-textured-colors", "F09-multimodal"}
    background = {"kind": "aligned-image", "source": write_bytes(root, f"{base}/background.png",
                            png_bytes(width, height, depth, 2, _rgb_data(data["background_colors"], depth), SRGB))} if needs_aligned_colors else None
    foreground = {"kind": "aligned-image", "source": write_bytes(root, f"{base}/foreground.png",
                            png_bytes(width, height, depth, 2, _rgb_data(data["foreground_colors"], depth), SRGB))} if needs_aligned_colors else None
    if background:
        expected_inputs["background"] = background["source"]
        expected_inputs["foreground"] = foreground["source"]
    if method == "known-fb-projection":
        if background:
            parameters = {"foreground": foreground, "background": background}
        else:
            parameters = {"foreground": {"kind": "solid", "samples": list(data["foreground_colors"][0])},
                          "background": {"kind": "solid", "samples": list(data["background_colors"][0])}}
        if data["family"] == "F05b-background-only":
            parameters["foreground"] = None
    elif method == "supplied-alpha":
        if background is None:
            parameters_background = {"kind": "solid", "samples": list(data["background_colors"][0])}
        else:
            parameters_background = background
        alpha_data = b"".join(pixel_bytes((value, value, value), depth) for value in data["alpha_codes"])
        alpha_ref = write_bytes(root, f"{base}/alpha.png", png_bytes(width, height, depth, 2, alpha_data))
        expected_inputs["supplied_alpha"] = alpha_ref
        parameters = {"background": parameters_background, "alpha": alpha_ref,
                      "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0}
    else:
        parameters = {"model": "affine" if data["family"] == "F07-affine-colors" else "constant",
                      "radius": 8, "minimum_samples": 6, "condition_limit": 1000, "fallback": "abstain",
                      "maximum_holdout_error": 0.04, "allow_inferred_alpha": True, "allow_inferred_color": True}
    spec = {"schema": "ios-icon-studio-layer-extraction-spec-1.0", "object_map": map_ref,
            "object_id": object_id, "trimap": trimap_ref, "numeric_space": space,
            "space_authority": "user-confirmed", "method": method, "parameters": parameters}
    spec_ref = write_json(root, f"{base}/spec.json", spec)
    expected_inputs["spec"] = spec_ref
    directory = f"out/case-{case_number}"
    request_ref = write_json(root, f"requests/case-{case_number}.json", {
        "contract_version": "1.0", "request_id": f"b2-{case_number}", "operation": "image.layer-extract.v1",
        "inputs": {"spec": spec_ref}, "outputs": {"directory": directory}})
    response, stderr, exit_code = _cli(root, request_ref)
    maximum = (1 << depth) - 1
    alpha_band_indices = {index for index, value in enumerate(data["trimap"])
                          if value == 128 and 0.02 <= data["alpha_codes"][index] / maximum <= 0.98}
    known_truth_eligible = {index for index in alpha_band_indices
                            if _truth_contrast(data, index, space) >= METRICS["positive_minimum_contrast_norm"]
                            and _independent_known_interval(data, index, space) is not None}
    local_truth_eligible = {index for index in alpha_band_indices if _local_support_eligible(data, index, space)}
    f10_undetectable = data["family"] == "F10-space-mismatch" and data["instance"] % 2 == 0
    f10_wrong_declared_space = data["family"] == "F10-space-mismatch" and data["instance"] % 2 == 1 and space == "encoded"
    f10_unscorable = f10_undetectable or f10_wrong_declared_space
    positive_known_family = data["family"] in {"F02-disc-edge", "F03-rotated-polygon", "F05a-flat-translucent", "F06-radial-fade", "F06a-anchored-linear-fade", "F06b-anchored-radial-fade", "F10-space-mismatch"}
    positive_local_family = data["family"] in {"F02-disc-edge", "F03-rotated-polygon", "F06a-anchored-linear-fade", "F06b-anchored-radial-fade", "F07-affine-colors"}
    if f10_unscorable:
        alpha_score_indices = set()
    elif method == "known-fb-projection" and positive_known_family:
        alpha_score_indices = known_truth_eligible
    elif method == "local-trusted-projection":
        alpha_score_indices = local_truth_eligible
    else:
        alpha_score_indices = alpha_band_indices
    eligible = len(alpha_score_indices)
    scoring_eligible = eligible
    if f10_unscorable:
        scoring_eligible = 0
    if response.get("status") not in {"succeeded", "partial"}:
        return {"family": data["family"], "method": method, "depth": depth, "space": space,
                "instance": data["instance"], "status": response.get("status"), "error": response.get("error"),
                "exit_code": exit_code, "eligible_unknown_band": eligible,
                "truth_eligible_unknown_band": len(alpha_band_indices), "scored_eligible_unknown_band": scoring_eligible,
                "resolved_unknown_band": 0,
                "resolved_alpha_unknown_band": 0, "resolved_color_unknown_band": 0,
                "resolved_unknown_pixels": 0, "unknown_unknown_pixels": 0, "coverage": 0.0 if scoring_eligible else None,
                "alpha": {"maximum_error": None, "p99_error": None, "mae": None, "mse": None,
                          "sample_count": 0, "interval_calibration": None, "gross_error_count": 0,
                          "gross_error_denominator": 0, "gross_error_fraction": None},
                "premultiplied_rgb": {"mae": None, "sample_count": 0},
                "straight_rgb_alpha_ge_0_5": {"mae": None, "sample_count": 0},
                "heldout_background": {"mae": None, "sample_count": 0},
                "reported_color_bound_violations": {"straight": 0, "premultiplied": 0},
                "passed": False, "failure_reasons": ["operation failed before producing a validated result"]}
    base_dir = root / directory
    layer_header, layer, layer_chunks = read_filter0((base_dir / "layer.png").read_bytes())
    interval_header, intervals, _ = read_filter0((base_dir / "alpha-interval.png").read_bytes())
    alpha_prov_header, alpha_prov, _ = read_filter0((base_dir / "alpha-provenance.png").read_bytes())
    color_prov_header, color_prov, _ = read_filter0((base_dir / "color-provenance.png").read_bytes())
    applicability_header, applicability_data, _ = read_filter0((base_dir / "applicability.png").read_bytes())
    uncertainty_header, uncertainty, _ = read_filter0((base_dir / "uncertainty.png").read_bytes())
    reason_header, reason_data, _ = read_filter0((base_dir / "reason.png").read_bytes())
    report = json.loads((base_dir / "report.json").read_text(encoding="utf-8"))
    arrays = {"layer": layer, "intervals": intervals, "alpha_prov": alpha_prov, "color_prov": color_prov,
              "applicability": applicability_data, "uncertainty": uncertainty, "reason": reason_data}
    contract_findings = _artifact_contract_findings(root, base_dir, data, response["outputs"], report, expected_inputs, arrays)
    expected_headers = ((layer_header, depth, 6), (interval_header, depth, 2), (alpha_prov_header, 8, 2),
                        (color_prov_header, 8, 2), (applicability_header, 8, 2), (uncertainty_header, 8, 2),
                        (reason_header, 8, 2))
    for header, expected_depth, expected_type in expected_headers:
        if (header.get("width"), header.get("height"), header.get("depth"), header.get("color_type")) != (
                width, height, expected_depth, expected_type):
            contract_findings.append("read-back PNG dimensions, native depth, or color type differ from the output contract")
    object_indices = [i for i, alpha_code in enumerate(data["alpha_codes"]) if alpha_code > 0]
    unknown_indices = [i for i, tri in enumerate(data["trimap"]) if tri == 128]
    object_alpha_resolved = sum(alpha_prov[index * 3] != 0 for index in object_indices)
    object_color_resolved = sum(color_prov[index * 3] != 0 for index in object_indices)
    unknown_alpha_resolved = sum(alpha_prov[index * 3] != 0 for index in unknown_indices)
    unknown_color_eligible = [index for index in unknown_indices if applicability_data[index * 3] & 0b100]
    unknown_color_resolved = sum(color_prov[index * 3] != 0 for index in unknown_color_eligible)
    unknown_fully_resolved = sum(alpha_prov[index * 3] != 0 and
                                 (applicability_data[index * 3] & 0b100 == 0 or color_prov[index * 3] != 0)
                                 for index in unknown_indices)
    unknown_abstained = sum(alpha_prov[index * 3] == 0 or
                            (applicability_data[index * 3] & 0b100 and color_prov[index * 3] == 0)
                            for index in unknown_indices)
    object_coverage = {"truth_object_pixels": len(object_indices), "resolved_alpha_pixels": object_alpha_resolved,
                       "resolved_color_pixels": object_color_resolved,
                       "alpha_fraction": object_alpha_resolved / len(object_indices) if object_indices else None,
                       "color_fraction": object_color_resolved / len(object_indices) if object_indices else None}
    unknown_coverage = {"requested_unknown_pixels": len(unknown_indices), "eligible_alpha_band_pixels": len(alpha_band_indices),
                        "independently_eligible_pixels": eligible,
                        "resolved_alpha_pixels": unknown_alpha_resolved, "resolved_color_applicable_pixels": unknown_color_resolved,
                        "color_applicable_pixels": len(unknown_color_eligible), "fully_resolved_pixels": unknown_fully_resolved,
                        "abstained_pixels": unknown_abstained,
                        "alpha_fraction": unknown_alpha_resolved / len(unknown_indices) if unknown_indices else None,
                        "color_fraction": unknown_color_resolved / len(unknown_color_eligible) if unknown_color_eligible else None,
                        "eligible_band_alpha_fraction": sum(alpha_prov[index * 3] != 0 for index in alpha_score_indices) / eligible if eligible else None}
    if f10_unscorable:
        color_score_indices = set()
    elif method == "known-fb-projection" and data["family"] != "F05b-background-only":
        color_score_indices = set(alpha_score_indices)
    elif method == "supplied-alpha" and data["family"] != "F16-native-16-bit":
        color_score_indices = {index for index in unknown_indices if data["alpha_codes"][index] > 0}
    elif method == "local-trusted-projection":
        color_score_indices = set(local_truth_eligible)
    else:
        color_score_indices = set()
    errors, premult_errors, straight_errors, background_errors = [], [], [], []
    counterfactual_errors, out_of_band_counterfactual_errors, counterfactual_bounds = [], [], []
    counterfactual_bound_sample_count = counterfactual_bound_violations = counterfactual_bound_unknown_count = 0
    interval_covered = 0
    interval_covered_all = 0
    interval_denominator_all = 0
    inferred_alpha_observations = []
    out_of_band_alpha_errors = []
    gross_errors = 0
    resolved_alpha = resolved_color = fully_resolved = unknown_alpha = unknown_color = 0
    resolved_alpha_band = resolved_color_band = fully_resolved_band = 0
    native_errors = []
    radius_violations = 0
    radius_violations_all = 0
    hard_endpoint_violations = 0
    straight_bound_violations = premultiplied_bound_violations = 0
    color_resolved_indices = set()
    all_color_resolved_indices = set()
    for index, trimap_value in enumerate(data["trimap"]):
        if trimap_value in {0, 255}:
            actual = _read_samples(layer, index, depth, 4)
            maximum_code = (1 << depth) - 1
            expected_rgb = (0, 0, 0) if trimap_value == 0 else data["source_pixels"][index]
            expected_alpha_code = 0 if trimap_value == 0 else maximum_code
            hard_endpoint_violations += int(actual != (*expected_rgb, expected_alpha_code))
            continue
        if trimap_value != 128:
            continue
        alpha_true = data["alpha_codes"][index] / maximum
        eligible_band = index in alpha_score_indices
        alpha_is_known = alpha_prov[index * 3] != 0
        color_is_known = color_prov[index * 3] != 0
        applicability_bits = applicability_data[index * 3]
        color_applicable = bool(applicability_bits & 0b100)
        if alpha_is_known:
            resolved_alpha += 1
            resolved_alpha_band += int(eligible_band)
        else:
            unknown_alpha += 1
        if color_is_known:
            resolved_color += 1
            resolved_color_band += int(eligible_band)
        elif color_applicable:
            unknown_color += 1
        if alpha_is_known and (not color_applicable or color_is_known):
            fully_resolved += 1
            fully_resolved_band += int(eligible_band)
        if not alpha_is_known:
            continue
        alpha_code = _read_samples(layer, index, depth, 4)[3]
        if data["family"] != "F16-native-16-bit":
            native_errors.append(abs(alpha_code - data["alpha_codes"][index]))
        alpha_estimate = alpha_code / maximum
        error = abs(alpha_estimate - alpha_true)
        interval_codes = _read_samples(intervals, index, depth, 3)
        lower, upper = interval_codes[0] / maximum, interval_codes[2] / maximum
        interval_tolerance = METRICS["interval_numeric_allowance"]
        radius_limit = METRICS["known_fb"]["maximum_alpha_radius"] if method == "known-fb-projection" else 0.08
        interval_observation = _alpha_interval_observation(
            data["alpha_codes"][index], alpha_code, *interval_codes[::2], depth)
        interval_observation["alpha_band"] = 0.02 <= alpha_true <= 0.98
        interval_observation["radius_violation"] = interval_observation["radius"] > radius_limit + interval_tolerance
        interval_denominator_all += 1
        interval_covered_all += int(interval_observation["truth_contained"])
        radius_violations_all += int(interval_observation["radius_violation"])
        if method == "local-trusted-projection":
            inferred_alpha_observations.append(interval_observation)
        if not interval_observation["alpha_band"]:
            out_of_band_alpha_errors.append(error)
        if eligible_band:
            errors.append(error)
            gross_errors += int(error > 0.10)
            interval_covered += int(interval_observation["truth_contained"])
            radius_violations += int(interval_observation["radius_violation"])
        if not color_is_known or not color_applicable:
            continue
        all_color_resolved_indices.add(index)
        if index in color_score_indices:
            color_resolved_indices.add(index)
        actual_rgb = _read_samples(layer, index, depth, 4)[:3]
        fore = data["foreground_colors"][index]
        space_truth = "linear-srgb" if data["family"] == "F10-space-mismatch" else space
        if space_truth == "linear-srgb":
            actual_work = [srgb_decode(code / maximum) for code in actual_rgb]
            fore_work = [srgb_decode(code / maximum) for code in fore]
        else:
            actual_work = [code / maximum for code in actual_rgb]
            fore_work = [code / maximum for code in fore]
        alpha_work = _read_samples(layer, index, depth, 4)[3] / maximum
        uncertainty_channels = _read_samples(uncertainty, index, 8, 3)
        uncertainty_summary = report["uncertainty_summary"]
        straight_global_bound = uncertainty_summary["maximum_straight_color_radius"]
        premult_global_bound = uncertainty_summary["maximum_premultiplied_radius"]
        straight_pixel_bound = _uncertainty_bound(uncertainty_channels[2], straight_global_bound)
        premult_pixel_bound = _uncertainty_bound(uncertainty_channels[1], premult_global_bound)
        straight_bound_violations += sum(straight_pixel_bound is None or abs(actual_work[c] - fore_work[c]) > straight_pixel_bound + 0.5 / maximum + 1e-12 for c in range(3))
        premultiplied_bound_violations += sum(premult_pixel_bound is None or abs(alpha_work * actual_work[c] - alpha_true * fore_work[c]) > premult_pixel_bound + 0.5 / maximum + 1e-12 for c in range(3))
        if index in color_score_indices:
            premult_errors.extend(abs(alpha_work * actual_work[c] - alpha_true * fore_work[c]) for c in range(3))
        if alpha_true >= 0.5 and index in alpha_score_indices:
            straight_errors.extend(abs(actual_work[c] - fore_work[c]) for c in range(3))
        background_result = _counterfactual_background_metrics(
            data, index, method, alpha_code, actual_rgb, interval_codes, uncertainty_channels[1], uncertainty_summary)
        if method == "local-trusted-projection":
            local_background_values = []
            for background_code in (0, maximum, (data["instance"] * 2654435761 + index * 97) % (maximum + 1)):
                test_background = _work_value(background_code, depth, space_truth)
                expected = [alpha_true * fore_work[c] + (1 - alpha_true) * test_background for c in range(3)]
                actual = [alpha_work * actual_work[c] + (1 - alpha_work) * test_background for c in range(3)]
                local_background_values.extend(abs(a - b) for a, b in zip(actual, expected))
            counterfactual_errors.extend(local_background_values)
            if not interval_observation["alpha_band"]:
                out_of_band_counterfactual_errors.extend(local_background_values)
            if index in local_truth_eligible:
                background_errors.extend(local_background_values)
        else:
            counterfactual_errors.extend(background_result["errors"])
            counterfactual_bounds.extend(background_result["bounds"])
            if not interval_observation["alpha_band"]:
                out_of_band_counterfactual_errors.extend(background_result["errors"])
            counterfactual_bound_sample_count += background_result["bound_sample_count"]
            counterfactual_bound_violations += background_result["bound_violations"]
            counterfactual_bound_unknown_count += int(background_result["bound_unknown"])
    coverage = len(errors) / scoring_eligible if scoring_eligible else None
    alpha_mae = statistics.mean(errors) if errors else None
    alpha_p99 = _percentile(errors, 0.99)
    calibration = interval_covered / len(errors) if errors else None
    gross_fraction = gross_errors / len(errors) if errors else None
    inferred_alpha_metrics = _inferred_alpha_summary(inferred_alpha_observations)
    out_of_band_alpha_metrics = {"sample_count": len(out_of_band_alpha_errors),
                                 "mae": statistics.mean(out_of_band_alpha_errors) if out_of_band_alpha_errors else None,
                                 "maximum_error": max(out_of_band_alpha_errors, default=None)}
    passed = True
    failure_reasons = []
    if contract_findings:
        passed = False
        failure_reasons.extend(f"artifact contract: {finding}" for finding in contract_findings)
    if data["family"] == "F01-hard-endpoints" and hard_endpoint_violations:
        passed = False
        failure_reasons.append("hard endpoint RGB or alpha did not match its independent declared expectation")
    positive_known = _positive_known_case(data["family"], data["instance"], space)
    if method == "known-fb-projection" and positive_known and known_truth_eligible and not _passes_ratio(
            len(errors), scoring_eligible, METRICS["known_fb"]["positive_eligible_coverage"]):
        passed = False
        failure_reasons.append("known-F/B positive eligible coverage below 95% or denominator undefined")
    f10_unscorable = f10_undetectable or f10_wrong_declared_space
    if method == "known-fb-projection" and not f10_unscorable and interval_covered_all != interval_denominator_all:
        passed = False
        failure_reasons.append("known-F/B interval failed independent truth containment for a derived unknown alpha")
    if method == "known-fb-projection" and not f10_unscorable and radius_violations_all:
        passed = False
        failure_reasons.append("known-F/B derived alpha exceeded the frozen 0.02 radius bound")
    if method == "supplied-alpha" and interval_covered_all != interval_denominator_all:
        passed = False
        failure_reasons.append("supplied alpha interval failed to contain its independent input code")
    if method == "supplied-alpha" and (unknown_alpha or any(
            _read_samples(layer, i, depth, 4)[3] != data["alpha_codes"][i]
            for i, value in enumerate(data["trimap"]) if value == 128)):
        passed = False
        failure_reasons.append("supplied alpha was missing or not copied exactly")
    if method == "supplied-alpha" and radius_violations_all:
        passed = False
        failure_reasons.append("supplied-alpha serialized alpha interval exceeded the frozen 0.08 radius limit")
    if method in {"known-fb-projection", "supplied-alpha"} and not f10_unscorable and (straight_bound_violations or premultiplied_bound_violations):
        passed = False
        failure_reasons.append("conditional color error exceeded the reported uncertainty bound")
    if method in {"known-fb-projection", "supplied-alpha"} and not f10_unscorable and counterfactual_bound_violations:
        passed = False
        failure_reasons.append("unused-background composite error exceeded its independent conditional bound")
    if method in {"known-fb-projection", "supplied-alpha"} and not f10_unscorable and counterfactual_bound_unknown_count:
        passed = False
        failure_reasons.append("derived color output has unknown premultiplied uncertainty for unused-background evaluation")
    if method == "known-fb-projection" and positive_known and known_truth_eligible and not counterfactual_bound_sample_count:
        passed = False
        failure_reasons.append("positive known-F/B case has no unused-background bound denominator")
    if method == "supplied-alpha" and data["family"] != "F16-native-16-bit" and color_score_indices and not counterfactual_bound_sample_count:
        passed = False
        failure_reasons.append("positive supplied-alpha case has no unused-background bound denominator")
    color_missing_indices = color_score_indices - color_resolved_indices
    if _requires_color_evaluation(method, data["family"], color_score_indices, color_resolved_indices):
        passed = False
        failure_reasons.append("positive alpha evaluation has no resolved color evaluation denominator")
    if method == "local-trusted-projection" and positive_local_family and color_missing_indices:
        passed = False
        failure_reasons.append("local held-out-background evaluation has eligible pixels with missing color output")
    if method == "local-trusted-projection" and positive_local_family and not errors:
        passed = False
        failure_reasons.append("positive local case has no resolved alpha denominator; gate is undefined")
    if errors and method == "local-trusted-projection":
        if not _passes_ratio(len(errors) - gross_errors, len(errors), 1.0 - METRICS["local_positive"]["gross_error_above_0_10_fraction"]):
            passed = False
            failure_reasons.append("local gross-error fraction exceeded 0.5%")
        if not _passes_ratio(interval_covered, len(errors), METRICS["local_positive"]["empirical_interval_calibration"]):
            passed = False
            failure_reasons.append("local empirical interval calibration below 95%")
        if data["family"] in {"F02-disc-edge", "F03-rotated-polygon", "F06a-anchored-linear-fade", "F06b-anchored-radial-fade", "F07-affine-colors"} and local_truth_eligible:
            if not _passes_ratio(len(errors), scoring_eligible, METRICS["local_positive"]["eligible_coverage"]):
                passed = False
                failure_reasons.append("local positive coverage below 90% or denominator undefined")
            if alpha_mae is None or alpha_mae > METRICS["local_positive"]["alpha_mae"] or alpha_p99 is None or alpha_p99 > METRICS["local_positive"]["alpha_p99"]:
                passed = False
                failure_reasons.append("local alpha MAE or p99 exceeded frozen gate")
            if not background_errors:
                passed = False
                failure_reasons.append("local held-out-background denominator is undefined")
            elif statistics.mean(background_errors) > METRICS["local_positive"]["heldout_background_channel_mae"]:
                passed = False
                failure_reasons.append("local held-out-background MAE exceeded 0.02")
            if _percentile(background_errors, 0.99) is not None and _percentile(background_errors, 0.99) > METRICS["local_positive"]["heldout_background_channel_p99"]:
                passed = False
                failure_reasons.append("local held-out-background p99 exceeded 0.05")
    if method == "local-trusted-projection" and radius_violations_all:
        passed = False
        failure_reasons.append("local inferred alpha exceeded its serialized 0.08 radius limit")
    if method == "local-trusted-projection" and data["family"] in {"F08-textured-colors", "F09-multimodal"} and inferred_alpha_metrics["sample_count"]:
        if not _passes_ratio(inferred_alpha_metrics["interval_covered"], inferred_alpha_metrics["sample_count"], METRICS["local_positive"]["empirical_interval_calibration"]):
            passed = False
            failure_reasons.append("all inferred F08/F09 outputs failed 95% empirical interval calibration")
        if not _passes_ratio(inferred_alpha_metrics["sample_count"] - inferred_alpha_metrics["gross_error_count"], inferred_alpha_metrics["sample_count"], 1.0 - METRICS["local_positive"]["gross_error_above_0_10_fraction"]):
            passed = False
            failure_reasons.append("all inferred F08/F09 outputs exceeded the frozen gross-error fraction")
    if method == "known-fb-projection" and data["family"] == "F05b-background-only" and resolved_alpha:
        passed = False
        failure_reasons.append("underdetermined known-F/B case resolved unknown pixels")
    evaluation_scope = "independent-quantitative-alpha-and-color-gates"
    if data["family"] == "F06-radial-fade" and method == "local-trusted-projection":
        evaluation_scope = "unsupported-local-method-no-opaque-foreground-anchors; expected abstention"
        unknown_count = sum(value == 128 for value in data["trimap"])
        if (len(local_truth_eligible) or report["reason_counts"]["insufficient-support"] < unknown_count
                or resolved_alpha or resolved_color):
            passed = False
            failure_reasons.append("F06 local method did not remain honestly unsupported without trusted opaque foreground samples")
    elif data["family"] == "F06-radial-fade":
        evaluation_scope = "known-fb-interior-radial-fade; independent quantitative alpha and color gates"
    if data["family"] == "F10-space-mismatch":
        if f10_wrong_declared_space:
            evaluation_scope = "chromatic-wrong-space-negative-control; alpha-accuracy-not-scored"
            unknown_count = sum(value == 128 for value in data["trimap"])
            if report["reason_counts"]["model-residual"] < unknown_count or resolved_alpha:
                passed = False
                failure_reasons.append("chromatic declared-space mismatch was not fully rejected as model residual")
        elif f10_undetectable:
            evaluation_scope = "grayscale-space-ambiguity-negative-control; alpha-accuracy-not-scored"
            if report["reason_counts"]["model-residual"]:
                passed = False
                failure_reasons.append("grayscale ambiguity was incorrectly claimed as a detected space mismatch")
        else:
            evaluation_scope = "correctly-declared-linear-srgb-positive-control"
    source_after = hashlib.sha256((root / source_ref["path"]).read_bytes()).hexdigest()
    if source_after != source_ref["sha256"]:
        passed = False
        failure_reasons.append("pinned source composite bytes changed during extraction")
    observed_unknown_alpha = [_read_samples(layer, i, depth, 4)[3]
                              for i, value in enumerate(data["trimap"]) if value == 128 and alpha_prov[i * 3] != 0]
    native_16_bit_contract = None
    if data["family"] == "F16-native-16-bit":
        native_16_bit_contract = []
        for index in unknown_indices:
            output_alpha = _read_samples(layer, index, depth, 4)[3]
            interval_codes = list(_read_samples(intervals, index, depth, 3))
            native_16_bit_contract.append({
                "pixel": index,
                "truth_alpha_code": data["alpha_codes"][index],
                "output_alpha_code": output_alpha,
                "interval_codes": interval_codes,
                "truth_contained": interval_codes[0] <= data["alpha_codes"][index] <= interval_codes[2],
                "alpha_provenance_code": alpha_prov[index * 3],
            })
        evaluation_scope = "native-16-bit-low-alpha-interval-and-code-contract; alpha-accuracy-not-scored"
    return {
        "family": data["family"], "method": method, "depth": depth, "space": space, "instance": data["instance"],
        "status": response["status"], "eligible_unknown_band": eligible,
        "truth_eligible_unknown_band": len(alpha_band_indices),
        "scored_eligible_unknown_band": scoring_eligible, "evaluation_scope": evaluation_scope,
        "independent_eligibility": {"alpha_band_pixels": len(alpha_band_indices),
                                    "known_fb_feasible_and_contrast_pixels": len(known_truth_eligible),
                                    "local_support_rank_and_contrast_pixels": len(local_truth_eligible),
                                    "scored_alpha_pixels": eligible},
        "resolved_unknown_band": len(errors),
        "scored_resolved_unknown_band": len(errors) if scoring_eligible else 0,
        "resolved_alpha_unknown_band": resolved_alpha_band, "resolved_color_unknown_band": resolved_color_band,
        "fully_resolved_unknown_band": fully_resolved_band,
        "resolved_alpha_unknown_pixels": resolved_alpha, "resolved_color_unknown_pixels": resolved_color,
        "resolved_unknown_pixels": fully_resolved, "unknown_alpha_pixels": unknown_alpha,
        "unknown_color_pixels": unknown_color, "coverage": coverage,
        "object_coverage": object_coverage, "unknown_coverage": unknown_coverage,
        "alpha_coverage": resolved_alpha_band / eligible if eligible and not f10_unscorable else None,
        "color_coverage": resolved_color_band / eligible if eligible and not f10_unscorable else None,
        "full_channel_coverage": fully_resolved_band / eligible if eligible and not f10_unscorable else None,
        "alpha": {"maximum_error": max(errors, default=None), "p99_error": alpha_p99, "mae": alpha_mae,
                  "mse": statistics.mean([value * value for value in errors]) if errors else None,
                  "sample_count": len(errors),
                  "interval_calibration": calibration, "gross_error_count": gross_errors, "gross_error_denominator": len(errors),
                  "gross_error_fraction": gross_fraction, "conditional_interval_violations": len(errors) - interval_covered,
                  "all_resolved_conditional_interval_violations": interval_denominator_all - interval_covered_all,
                  "all_resolved_interval_sample_count": interval_denominator_all,
                  "radius_gate_violations": radius_violations, "all_resolved_radius_gate_violations": radius_violations_all,
                  "all_inferred_outputs": inferred_alpha_metrics,
                  "out_of_band": out_of_band_alpha_metrics},
        "premultiplied_rgb": {"maximum_error": max(premult_errors, default=None), "mae": statistics.mean(premult_errors) if premult_errors else None,
                              "sample_count": len(premult_errors)},
        "straight_rgb_alpha_ge_0_5": {"mae": statistics.mean(straight_errors) if straight_errors else None, "sample_count": len(straight_errors)},
        "reported_color_bound_violations": {"straight": straight_bound_violations, "premultiplied": premultiplied_bound_violations},
        "color_evaluation": {"eligible_pixels": len(color_score_indices), "resolved_pixels": len(color_resolved_indices),
                             "missing_pixels": len(color_missing_indices)},
        "heldout_background": {"eligible_pixels": len(local_truth_eligible) if method == "local-trusted-projection" else
                                                      len(known_truth_eligible) if method == "known-fb-projection" else
                                                      len(color_score_indices),
                               "resolved_pixels": len(color_resolved_indices),
                               "all_derived_color_pixels": len(all_color_resolved_indices),
                               "missing_pixels": len(color_missing_indices),
                               "maximum_error": max(background_errors if method == "local-trusted-projection" else counterfactual_errors, default=None),
                               "mae": statistics.mean(background_errors if method == "local-trusted-projection" else counterfactual_errors) if (background_errors if method == "local-trusted-projection" else counterfactual_errors) else None,
                               "p99_error": _percentile(background_errors if method == "local-trusted-projection" else counterfactual_errors, 0.99),
                               "sample_count": len(background_errors if method == "local-trusted-projection" else counterfactual_errors),
                               "conditional_bound_samples": counterfactual_bound_sample_count,
                               "conditional_bound_violations": counterfactual_bound_violations,
                               "conditional_bound_unknown_pixels": counterfactual_bound_unknown_count,
                               "maximum_conditional_bound": max(counterfactual_bounds, default=None),
                               "out_of_band_sample_count": len(out_of_band_counterfactual_errors),
                               "out_of_band_mae": statistics.mean(out_of_band_counterfactual_errors) if out_of_band_counterfactual_errors else None},
        "counterfactual_output": {"sample_count": len(counterfactual_errors),
                                  "maximum_error": max(counterfactual_errors, default=None),
                                  "mae": statistics.mean(counterfactual_errors) if counterfactual_errors else None,
                                  "out_of_band_sample_count": len(out_of_band_counterfactual_errors),
                                  "out_of_band_mae": statistics.mean(out_of_band_counterfactual_errors) if out_of_band_counterfactual_errors else None,
                                  "error_domain": "declared working space after decoding emitted native sample codes",
                                  "conditional_bound_domain": "pre-output normalized declared working space; emitted-code error checked separately"},
        "native_alpha_code_error": {"maximum": max(native_errors, default=None), "mean": statistics.mean(native_errors) if native_errors else None},
        "hard_endpoint_violations": hard_endpoint_violations,
        "native_depth_output_codes": {"observed_distinct_codes": sorted(set(observed_unknown_alpha)),
                                       "accuracy_claim": False},
        "native_16_bit_contract": native_16_bit_contract,
        "artifact_contract_findings": contract_findings,
        "reported_counts": report["counts"], "reported_reasons": report["reason_counts"],
        "reported_resource_bounds": report["resource_bounds"], "layer_png_chunks": [name.decode("ascii") for name, _ in layer_chunks],
        "passed": passed, "failure_reasons": failure_reasons,
    }


def _families() -> list[tuple[str, list[str], tuple[int, ...], tuple[str, ...]]]:
    return [
        ("F01-hard-endpoints", ["known-fb-projection", "supplied-alpha"], DEPTHS, SPACES),
        ("F02-disc-edge", ["known-fb-projection", "local-trusted-projection"], DEPTHS, SPACES),
        ("F03-rotated-polygon", ["known-fb-projection", "local-trusted-projection"], DEPTHS, SPACES),
        ("F04-contrast-sweep", ["known-fb-projection"], DEPTHS, SPACES),
        ("F05a-flat-translucent", ["known-fb-projection", "supplied-alpha"], DEPTHS, SPACES),
        ("F05b-background-only", ["known-fb-projection"], DEPTHS, SPACES),
        ("F06-radial-fade", ["known-fb-projection", "local-trusted-projection"], DEPTHS, SPACES),
        ("F07-affine-colors", ["local-trusted-projection"], DEPTHS, SPACES),
        ("F08-textured-colors", ["local-trusted-projection"], DEPTHS, SPACES),
        ("F09-multimodal", ["local-trusted-projection"], DEPTHS, SPACES),
        ("F10-space-mismatch", ["known-fb-projection"], DEPTHS, SPACES),
        ("F16-native-16-bit", ["known-fb-projection", "supplied-alpha"], (16,), SPACES),
    ]


def run(output: Path | None) -> dict:
    fixture_spec = FIXTURE_SPEC
    expected_seed = hashlib.sha256(b"ios-icon-studio-s2-b2-public-development-v1").hexdigest()
    if fixture_spec["public_seed_sha256"] != expected_seed:
        raise ValueError("public development seed digest does not match its declared seed phrase")
    declared = {item["id"]: item for item in fixture_spec["families"]}
    planned = {family: (methods, depths, spaces) for family, methods, depths, spaces in _families()}
    if set(planned) != set(declared) - {"F19-invalid-inputs", "F20-metamorphic"}:
        raise ValueError("positive evaluator matrix does not match the frozen fixture family inventory")
    for family, (methods, depths, spaces) in planned.items():
        item = declared[family]
        if (item["methods"], tuple(item["depths"]), tuple(item["spaces"])) != (methods, depths, spaces):
            raise ValueError(f"evaluator strata differ from frozen fixture specification for {family}")
    instances = fixture_spec["public_development_instances"]
    if instances != list(fixture_spec["instance_indices"]):
        raise ValueError("public development instance range differs from the frozen fixture specification")
    negative_sources = {"F19-invalid-inputs": Path(__file__).with_name("test_layer_extract.py"),
                        "F20-metamorphic": Path(__file__).with_name("test_layer_extract.py")}
    for family, test_names in fixture_spec["negative_control_coverage"].items():
        source_text = negative_sources[family].read_text(encoding="utf-8")
        missing = [name for name in test_names if name not in source_text]
        if missing:
            raise ValueError(f"frozen negative-control coverage references missing tests for {family}: {missing}")
    for test_file, test_names in fixture_spec["f1_negative_control_coverage"].items():
        source_text = (Path(__file__).with_name(test_file)).read_text(encoding="utf-8")
        missing = [name for name in test_names if name not in source_text]
        if missing:
            raise ValueError(f"F1 negative-control coverage references missing tests in {test_file}: {missing}")
    unsupported = {(item["family"], item["method"]) for item in fixture_spec["unsupported_public_strata"]}
    if unsupported != {("F06-radial-fade", "local-trusted-projection")}:
        raise ValueError("F1 unsupported public strata differ from the frozen evaluation contract")
    rows = []
    operation_count = 0
    with tempfile.TemporaryDirectory(prefix="ios-icon-studio-b2-eval-") as temporary:
        workspace = Path(temporary)
        (workspace / "out").mkdir()
        (workspace / "requests").mkdir()
        for family, methods, depths, spaces in _families():
            for instance in instances:
                for depth in depths:
                    for space in spaces:
                        data = _case_data(family, instance, depth, space)
                        data["instance"] = instance
                        for method in methods:
                            operation_count += 1
                            rows.append(_run_one(workspace, data, method, operation_count))
    grouped = {}
    for row in rows:
        key = (row["family"], row["method"], row["depth"], row["space"])
        group = grouped.setdefault(key, {"case_count": 0, "eligible": 0, "truth_eligible": 0, "resolved": 0, "alpha_resolved": 0,
                                         "color_resolved": 0, "fully_resolved": 0, "unknown_alpha": 0, "unknown_color": 0,
                                         "color_eligible": 0, "color_metric_resolved": 0, "color_missing": 0,
                                         "failures": [], "alpha_abs_sum": 0.0, "alpha_sq_sum": 0.0,
                                         "alpha_max": None, "case_p99_max": None, "calibration_numerator": 0,
                                         "gross_errors": 0, "gross_denominator": 0, "premult_abs_sum": 0.0,
                                         "premult_count": 0, "premult_max": None, "straight_abs_sum": 0.0,
                                         "straight_count": 0, "background_abs_sum": 0.0, "background_count": 0,
                                         "background_max": None, "background_case_p99_max": None,
                                         "all_interval_samples": 0, "all_interval_violations": 0,
                                         "all_radius_violations": 0, "counterfactual_abs_sum": 0.0,
                                         "counterfactual_sample_count": 0, "counterfactual_max": None,
                                         "counterfactual_bound_samples": 0, "counterfactual_bound_violations": 0,
                                         "counterfactual_bound_unknown": 0, "out_of_band_counterfactual_abs_sum": 0.0,
                                         "out_of_band_counterfactual_sample_count": 0,
                                         "straight_bound_violations": 0, "premultiplied_bound_violations": 0,
                                         "scored_case_count": 0, "unscored_case_count": 0, "all_passed": True})
        group["case_count"] += 1
        group["eligible"] += row.get("scored_eligible_unknown_band", row["eligible_unknown_band"])
        group["truth_eligible"] += row.get("truth_eligible_unknown_band", row["eligible_unknown_band"])
        color_eval = row.get("color_evaluation", {})
        group["color_eligible"] += color_eval.get("eligible_pixels", 0)
        group["color_metric_resolved"] += color_eval.get("resolved_pixels", 0)
        group["color_missing"] += color_eval.get("missing_pixels", 0)
        scored_case = row.get("scored_eligible_unknown_band", row["eligible_unknown_band"]) > 0
        group["scored_case_count"] += int(scored_case)
        group["unscored_case_count"] += int(not scored_case)
        group["resolved"] += row.get("scored_resolved_unknown_band", row["resolved_unknown_band"] if scored_case else 0)
        if scored_case:
            group["alpha_resolved"] += row.get("resolved_alpha_unknown_band", 0)
            group["color_resolved"] += row.get("resolved_color_unknown_band", 0)
            group["fully_resolved"] += row.get("fully_resolved_unknown_band", 0)
        group["unknown_alpha"] += row.get("unknown_alpha_pixels", 0)
        group["unknown_color"] += row.get("unknown_color_pixels", 0)
        alpha_metrics = row.get("alpha", {})
        group["all_interval_samples"] += alpha_metrics.get("all_resolved_interval_sample_count", 0)
        group["all_interval_violations"] += alpha_metrics.get("all_resolved_conditional_interval_violations", 0)
        group["all_radius_violations"] += alpha_metrics.get("all_resolved_radius_gate_violations", 0)
        background = row.get("heldout_background", {})
        counterfactual = row.get("counterfactual_output", {})
        if counterfactual.get("mae") is not None:
            samples = counterfactual.get("sample_count", 0)
            group["counterfactual_abs_sum"] += counterfactual["mae"] * samples
            group["counterfactual_sample_count"] += samples
            group["counterfactual_max"] = max(group["counterfactual_max"] or 0.0, counterfactual["maximum_error"])
        group["counterfactual_bound_samples"] += background.get("conditional_bound_samples", 0)
        group["counterfactual_bound_violations"] += background.get("conditional_bound_violations", 0)
        group["counterfactual_bound_unknown"] += background.get("conditional_bound_unknown_pixels", 0)
        if counterfactual.get("out_of_band_mae") is not None:
            samples = counterfactual.get("out_of_band_sample_count", 0)
            group["out_of_band_counterfactual_abs_sum"] += counterfactual["out_of_band_mae"] * samples
            group["out_of_band_counterfactual_sample_count"] += samples
        group["all_passed"] = group["all_passed"] and row["passed"]
        if scored_case and row["alpha"]["mae"] is not None:
            count = row["alpha"]["sample_count"]
            group["alpha_abs_sum"] += row["alpha"]["mae"] * count
            group["alpha_sq_sum"] += row["alpha"]["mse"] * count
            group["alpha_max"] = max(group["alpha_max"] or 0.0, row["alpha"]["maximum_error"])
            group["case_p99_max"] = max(group["case_p99_max"] or 0.0, row["alpha"]["p99_error"])
        if scored_case:
            group["gross_errors"] += row["alpha"]["gross_error_count"]
            group["gross_denominator"] += row["alpha"]["gross_error_denominator"]
            group["calibration_numerator"] += row["alpha"]["interval_calibration"] * row["alpha"]["gross_error_denominator"] if row["alpha"]["interval_calibration"] is not None else 0
        premult = row.get("premultiplied_rgb", {})
        if scored_case and premult.get("mae") is not None:
            group["premult_abs_sum"] += premult["mae"] * premult["sample_count"]
            group["premult_count"] += premult["sample_count"]
            group["premult_max"] = max(group["premult_max"] or 0.0, premult["maximum_error"])
        straight = row.get("straight_rgb_alpha_ge_0_5", {})
        if scored_case and straight.get("mae") is not None:
            group["straight_abs_sum"] += straight["mae"] * straight["sample_count"]
            group["straight_count"] += straight["sample_count"]
        if scored_case and background.get("mae") is not None:
            group["background_abs_sum"] += background["mae"] * background["sample_count"]
            group["background_count"] += background["sample_count"]
            group["background_max"] = max(group["background_max"] or 0.0, background["maximum_error"])
            group["background_case_p99_max"] = max(group["background_case_p99_max"] or 0.0, background["p99_error"])
        if scored_case:
            bounds = row.get("reported_color_bound_violations", {})
            group["straight_bound_violations"] += bounds.get("straight", 0)
            group["premultiplied_bound_violations"] += bounds.get("premultiplied", 0)
        if not row["passed"]:
            group["failures"].append({"instance": row["instance"], "reasons": row["failure_reasons"] or [row.get("error")]})
    summary = []
    for key, values in sorted(grouped.items()):
        eligible, resolved = values["eligible"], values["resolved"]
        denominator = values["gross_denominator"]
        summary.append({"family": key[0], "method": key[1], "depth": key[2], "space": key[3],
                        "case_count": values["case_count"], "scored_case_count": values["scored_case_count"],
                        "unscored_case_count": values["unscored_case_count"], "eligible": eligible, "resolved": resolved,
                        "truth_eligible": values["truth_eligible"],
                        "resolved_alpha": values["alpha_resolved"], "resolved_color": values["color_resolved"],
                        "fully_resolved": values["fully_resolved"],
                        "observed_unknown_alpha_pixels": values["unknown_alpha"],
                        "observed_unknown_color_pixels": values["unknown_color"], "coverage": resolved / eligible if eligible else None,
                        "color_evaluation": {"eligible_pixels": values["color_eligible"],
                                             "resolved_pixels": values["color_metric_resolved"],
                                             "missing_pixels": values["color_missing"]},
                        "alpha_mae": values["alpha_abs_sum"] / denominator if denominator else None,
                        "alpha_mse": values["alpha_sq_sum"] / denominator if denominator else None,
                        "alpha_maximum_error": values["alpha_max"], "worst_case_alpha_p99": values["case_p99_max"],
                        "empirical_interval_calibration": values["calibration_numerator"] / denominator if denominator else None,
                        "gross_error_fraction": values["gross_errors"] / denominator if denominator else None,
                        "premultiplied_rgb_mae": values["premult_abs_sum"] / values["premult_count"] if values["premult_count"] else None,
                        "premultiplied_rgb_maximum_error": values["premult_max"],
                        "straight_rgb_alpha_ge_0_5_mae": values["straight_abs_sum"] / values["straight_count"] if values["straight_count"] else None,
                        "heldout_background_mae": values["background_abs_sum"] / values["background_count"] if values["background_count"] else None,
                        "heldout_background_maximum_error": values["background_max"],
                        "worst_case_heldout_background_p99": values["background_case_p99_max"],
                        "all_resolved_alpha_interval_samples": values["all_interval_samples"],
                        "all_resolved_alpha_interval_violations": values["all_interval_violations"],
                        "all_resolved_alpha_radius_violations": values["all_radius_violations"],
                        "counterfactual_background_sample_count": values["counterfactual_sample_count"],
                        "counterfactual_background_mae": values["counterfactual_abs_sum"] / values["counterfactual_sample_count"] if values["counterfactual_sample_count"] else None,
                        "counterfactual_background_maximum_error": values["counterfactual_max"],
                        "counterfactual_bound_samples": values["counterfactual_bound_samples"],
                        "counterfactual_bound_violations": values["counterfactual_bound_violations"],
                        "counterfactual_bound_unknown_pixels": values["counterfactual_bound_unknown"],
                        "out_of_band_counterfactual_sample_count": values["out_of_band_counterfactual_sample_count"],
                        "out_of_band_counterfactual_mae": values["out_of_band_counterfactual_abs_sum"] / values["out_of_band_counterfactual_sample_count"] if values["out_of_band_counterfactual_sample_count"] else None,
                        "reported_color_bound_violations": {"straight": values["straight_bound_violations"],
                                                             "premultiplied": values["premultiplied_bound_violations"]},
                        "passed": values["all_passed"], "failures": values["failures"]})
    report = {"schema": "ios-icon-studio-s2-b2-development-evaluation-1.0", "python": sys.version.split()[0],
              "public_seed_sha256": fixture_spec["public_seed_sha256"],
              "fixture_spec": "tests/s2b_b2/fixture_spec.json", "heldout_nonce_accessed": False,
              "operation_count": operation_count, "case_count": len(rows), "passed_case_count": sum(row["passed"] for row in rows),
              "failed_case_count": sum(not row["passed"] for row in rows), "strata": summary, "cases": rows,
              "unsupported_case_count": sum(row["evaluation_scope"].startswith("unsupported-") for row in rows),
              "unsupported_strata": _unsupported_strata(rows),
              "undefined_denominators": _undefined_denominator_entries(rows),
              "limitations": ["Public synthetic development only", "No held-out truth or nonce was accessed", "No result establishes arbitrary-artwork performance or owner visual acceptance"]}
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write compact metrics JSON outside the runtime workspace")
    args = parser.parse_args()
    report = run(args.output)
    print(json.dumps({key: report[key] for key in ("python", "operation_count", "case_count", "passed_case_count", "failed_case_count")}, sort_keys=True))
    print(json.dumps(report["strata"], ensure_ascii=False, sort_keys=True, indent=2))
    return 0 if report["failed_case_count"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
