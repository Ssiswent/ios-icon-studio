"""Run the frozen 96-case public B3 matrix through the installed Skill CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path

from fixture_builder import WIDTH, HEIGHT, _composite, build_case
from oracle import decode_filter0, polygon_coverage_8x8, round_half_up, transmission


ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "ios-icon-studio"
RUNTIME = SKILL / "scripts" / "ios_icon_studio.py"


def _json_write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _native(samples: bytes, index: int, depth: int, channels: int, channel: int) -> int:
    step = depth // 8
    offset = (index * channels + channel) * step
    return int.from_bytes(samples[offset:offset + step], "big")


def _rgb8(samples: bytes, index: int, channel: int = 0) -> int:
    return samples[index * 3 + channel]


def _reference(root: Path, reference: dict) -> bytes:
    data = (root / reference["path"]).read_bytes()
    if _sha(data) != reference["sha256"]:
        raise AssertionError(f"input SHA mismatch: {reference['path']}")
    return data


def _png(root: Path, reference: dict) -> tuple[tuple[int, int, int, int], bytes]:
    return decode_filter0(_reference(root, reference))[:2]


def _mask(root: Path, reference: dict, count: int) -> bytearray:
    header, samples = _png(root, reference)
    if (header[0], header[1], header[2], header[3]) != (WIDTH, HEIGHT, 8, 2):
        raise AssertionError(f"invalid binary mask: {reference['path']}")
    values = bytearray(count)
    for index in range(count):
        rgb = samples[index * 3:index * 3 + 3]
        if rgb[0] != rgb[1] or rgb[1] != rgb[2] or rgb[0] not in {0, 255}:
            raise AssertionError(f"invalid binary mask samples: {reference['path']}")
        values[index] = int(rgb[0] == 255)
    return values


def _input_inventory(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): _sha(path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file() and
            not path.relative_to(root).as_posix().startswith(("out/", "requests/"))}


def _run_cli(root: Path, case: dict, log_dir: Path, label: str) -> tuple[dict, dict, Path]:
    request = {"contract_version": "1.0", "request_id": label,
               "operation": "image.region-repair.v1",
               "inputs": {"spec": case["spec"]},
               "outputs": {"directory": case["directory"]},
               "capabilities": {"required": [], "available": []},
               "provenance": {"source_hashes": [], "tool_version": "s2-b3-independent-public-evaluator"}}
    request_path = root / "requests" / f"{label}.json"
    _json_write(request_path, request)
    command = [sys.executable, str(RUNTIME), "--workspace", str(root),
               "--request", request_path.relative_to(root).as_posix()]
    completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                               timeout=240, check=False)
    log_dir.mkdir(parents=True, exist_ok=True)
    _json_write(log_dir / f"{label}.request.json", request)
    _json_write(log_dir / f"{label}.command.json", {"argv": command, "cwd": str(ROOT),
                                                       "exit_code": completed.returncode})
    (log_dir / f"{label}.stdout.txt").write_text(completed.stdout)
    (log_dir / f"{label}.stderr.txt").write_text(completed.stderr)
    if completed.returncode != 0:
        raise AssertionError(f"CLI failed for {label}: {completed.stderr or completed.stdout}")
    try:
        envelope = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"CLI returned invalid JSON for {label}: {exc}") from None
    if envelope["status"] != "partial" or envelope["outputs"] is None:
        raise AssertionError(f"CLI result is not review-only partial for {label}: {envelope}")
    report_path = root / case["directory"] / "report.json"
    report = json.loads(report_path.read_bytes())
    return envelope, report, report_path


def _pixel_tuple(samples: bytes, index: int, depth: int, channels: int = 4) -> tuple[int, ...]:
    return tuple(_native(samples, index, depth, channels, channel) for channel in range(channels))


def _compare_composites(layers_before: list[dict], layers_after: list[dict],
                        source: bytes, before: bytes, after: bytes,
                        upper_layers: list[dict], width: int, height: int,
                        depth: int, space: str) -> dict:
    maximum = (1 << depth) - 1
    expected_before = _composite(layers_before, depth, space)
    expected_after = _composite(layers_after, depth, space)
    if before != expected_before or after != expected_after:
        raise AssertionError("emitted composite differs from independent source-over oracle")
    compared = increased = max_before = max_after = 0
    zero_transmission_delta = 0
    newly_visible_pixels = 0
    before_errors = bytearray(width * height * 4 * (depth // 8))
    after_errors = bytearray(width * height * 4 * (depth // 8))
    comparable = bytearray(width * height * 3)
    newly_visible = bytearray(width * height * 3)
    channel_before_sum = [0, 0, 0, 0]
    channel_after_sum = [0, 0, 0, 0]
    channel_compared = [0, 0, 0, 0]
    channel_before_max = [0, 0, 0, 0]
    channel_after_max = [0, 0, 0, 0]
    for index in range(width * height):
        trans = transmission([_pixel_tuple(layer["samples"], index, depth)[3]
                              for layer in upper_layers], maximum)
        src, old, new = (_pixel_tuple(samples, index, depth) for samples in (source, before, after))
        if trans == 0:
            if old != new:
                zero_transmission_delta += 1
            continue
        compared += 1
        pixel_newly_visible = old[3] == 0 and new[3] > 0
        if pixel_newly_visible:
            if src[3] == 0:
                raise AssertionError("newly visible source RGB is unverifiable")
            newly_visible_pixels += 1
            newly_visible[index * 3:index * 3 + 3] = bytes((255, 255, 255))
        channels = [3]
        compare_rgb = src[3] > 0 and new[3] > 0
        if compare_rgb:
            channels.extend((0, 1, 2))
        comparable[index * 3] = 255
        comparable[index * 3 + 1] = 255 if compare_rgb else 0
        for channel in channels:
            old_defined = not (channel < 3 and old[3] == 0)
            old_error = abs(old[channel] - src[channel]) if old_defined else None
            new_error = abs(new[channel] - src[channel])
            step = depth // 8
            offset = (index * 4 + channel) * step
            after_errors[offset:offset + step] = new_error.to_bytes(step, "big")
            channel_after_sum[channel] += new_error
            channel_compared[channel] += 1
            max_after = max(max_after, new_error)
            channel_after_max[channel] = max(channel_after_max[channel], new_error)
            if old_error is not None:
                before_errors[offset:offset + step] = old_error.to_bytes(step, "big")
                channel_before_sum[channel] += old_error
                channel_before_max[channel] = max(channel_before_max[channel], old_error)
                max_before = max(max_before, old_error)
                if new_error > old_error:
                    increased += 1
            elif new_error:
                increased += 1
    per_channel = [{"channel": channel, "compared_samples": channel_compared[channel],
                    "before_error_sum": channel_before_sum[channel],
                    "after_error_sum": channel_after_sum[channel],
                    "before_error_maximum": channel_before_max[channel],
                    "after_error_maximum": channel_after_max[channel]} for channel in range(4)]
    return {"compared_pixels": compared, "increased_pixel_channels": increased,
            "maximum_before": max_before, "maximum_after": max_after,
            "authorized_increase": False, "authorized_scope_pixels": 0,
            "authorized_increase_pixels": 0, "maximum_authorized_increase": 0,
            "newly_visible_pixels": newly_visible_pixels, "per_channel": per_channel,
            "before_error": bytes(before_errors), "after_error": bytes(after_errors),
            "comparable_mask": bytes(comparable), "newly_visible_mask": bytes(newly_visible),
            "authorized_mask": bytes(width * height * 3),
            "authorized_increase_mask": bytes(width * height * 3),
            "zero_transmission_composite_delta_pixels": zero_transmission_delta}


def _verify_transmission_map(samples: bytes, depth: int, alpha_layers: list[bytes],
                             scope: bytearray | None = None) -> dict:
    maximum = (1 << depth) - 1
    count = WIDTH * HEIGHT
    nonzero = 0
    max_value = Fraction(0)
    value_sum = Fraction(0)
    value_count = 0
    for index in range(count):
        trans = transmission([_native(layer, index, depth, 4, 3) for layer in alpha_layers], maximum)
        code = round_half_up(trans * maximum)
        actual = _native(samples, index, depth, 3, 0)
        if _native(samples, index, depth, 3, 1) != actual or _native(samples, index, depth, 3, 2) != actual:
            raise AssertionError("transmission map does not replicate native values")
        expected = code if scope is None or scope[index] else 0
        if actual != expected:
            raise AssertionError(f"transmission map code mismatch at {index}: {actual} != {expected}")
        if scope is None or scope[index]:
            value_count += 1
            nonzero += int(trans > 0)
            max_value = max(max_value, trans)
            value_sum += trans
    return {"scope_pixels": value_count, "nonzero_pixels": nonzero,
            "maximum": float(max_value),
            "mean": float(value_sum / value_count) if value_count else 0.0}


def _visibility_summary(alpha_provenance: bytes, color_provenance: bytes,
                        width: int, height: int, depth: int,
                        transmission_for_index, scope: bytearray | None = None) -> dict:
    channel_counts = {
        "alpha": {"inferred_pixels": 0, "hidden_pixels": 0, "partial_pixels": 0, "visible_pixels": 0},
        "color": {"inferred_pixels": 0, "hidden_pixels": 0, "partial_pixels": 0, "visible_pixels": 0},
    }
    transmissions = []
    union_count = 0
    for index in range(width * height):
        if scope is not None and not scope[index]:
            continue
        alpha_inferred = alpha_provenance[index * 3] == 85
        color_inferred = color_provenance[index * 3] == 85
        if not alpha_inferred and not color_inferred:
            continue
        value = transmission_for_index(index)
        visibility = "hidden" if value == 0 else "visible" if value == 1 else "partial"
        transmissions.append(float(value))
        union_count += 1
        for inferred, counts in ((alpha_inferred, channel_counts["alpha"]),
                                 (color_inferred, channel_counts["color"])):
            if inferred:
                counts["inferred_pixels"] += 1
                counts[f"{visibility}_pixels"] += 1
    return {"inferred_pixels": union_count, **channel_counts,
            "maximum_transmission": max(transmissions, default=0.0),
            "mean_transmission": math.fsum(transmissions) / len(transmissions) if transmissions else 0.0}


def _assert_summary(actual: dict, expected: dict, label: str) -> None:
    if set(actual) != set(expected):
        raise AssertionError(f"{label} fields differ from independent recomputation")
    for key, value in expected.items():
        observed = actual[key]
        if isinstance(value, dict):
            _assert_summary(observed, value, f"{label}.{key}")
        elif isinstance(value, float):
            if not math.isclose(observed, value, rel_tol=0, abs_tol=1e-15):
                raise AssertionError(f"{label}.{key} differs from independent recomputation")
        elif observed != value:
            raise AssertionError(f"{label}.{key} differs from independent recomputation")


def _case_metrics(root: Path, case: dict, envelope: dict, report: dict,
                  schema_validator=None) -> dict:
    family, depth, space = case["family"], case["depth"], case["space"]
    maximum = case["maximum"]
    count = WIDTH * HEIGHT
    spec_doc = json.loads(_reference(root, case["spec"]))
    resources = report["resources"]
    if (resources["estimated_peak_bytes"] > 512 * 1024 * 1024 or
            resources["shared_work_limit"] != 50_000_000 or
            resources["shared_work_units"] != resources["geometry_work_units"] + resources["harmonic_work_units"] or
            resources["shared_work_units"] > resources["shared_work_limit"] or
            resources["harmonic_neighbor_visits"] != resources["harmonic_work_units"]):
        raise AssertionError("reported aggregate resource accounting violates the frozen caps")
    if schema_validator is not None:
        schema_validator.validate(spec_doc)
    layer_set = json.loads(_reference(root, spec_doc["layer_set"]))
    object_map = json.loads(_reference(root, spec_doc["object_map"]))
    target_entry = next(item for item in layer_set["layers"] if item["id"] == spec_doc["target"]["layer_id"])
    target_index = layer_set["layers"].index(target_entry)
    source_header, source = _png(root, spec_doc["source"])
    if source_header[3] != 6 or source_header[2] != depth:
        raise AssertionError("registered source has incorrect native PNG identity")
    input_layers = []
    for entry in layer_set["layers"]:
        header, samples = _png(root, entry["source"])
        if (header[0], header[1], header[2], header[3]) != (WIDTH, HEIGHT, depth, 6):
            raise AssertionError("fixture layer header mismatch")
        input_layers.append({"id": entry["id"], "object_id": entry["object_id"],
                             "width": WIDTH, "height": HEIGHT, "depth": depth,
                             "color_type": 6, "offset": (0, 0), "samples": samples,
                             "pixels": [_pixel_tuple(samples, i, depth) for i in range(count)]})
    output_dir = root / case["directory"]
    output_header, output_layer = decode_filter0((output_dir / "layer.png").read_bytes())[:2]
    if output_header != (WIDTH, HEIGHT, depth, 6, 0, 0, 0):
        raise AssertionError("repaired layer header is not the target's native RGBA format")
    after_layers = [dict(layer, samples=output_layer,
                         pixels=[_pixel_tuple(output_layer, i, depth) for i in range(count)])
                    if index == target_index else layer for index, layer in enumerate(input_layers)]
    before_header, before_composite = decode_filter0((output_dir / "before-composite.png").read_bytes())[:2]
    after_header, after_composite = decode_filter0((output_dir / "after-composite.png").read_bytes())[:2]
    if before_header[2:] != (depth, 6, 0, 0, 0) or after_header[2:] != (depth, 6, 0, 0, 0):
        raise AssertionError("reference composite native header mismatch")
    upper_layers = input_layers[target_index + 1:]
    source_error = _compare_composites(input_layers, after_layers, source,
                                       before_composite, after_composite,
                                       upper_layers, WIDTH, HEIGHT, depth, space)
    if source_error["increased_pixel_channels"]:
        raise AssertionError("independent per-channel source-error gate failed")
    if source_error["zero_transmission_composite_delta_pixels"]:
        raise AssertionError("zero-transmission composite changed")
    expected_source_error = {key: source_error[key] for key in (
        "compared_pixels", "increased_pixel_channels", "maximum_before", "maximum_after",
        "authorized_increase", "authorized_scope_pixels", "authorized_increase_pixels",
        "maximum_authorized_increase", "newly_visible_pixels", "per_channel")}
    expected_source_error["authorization"] = None
    expected_source_error["error_maps"] = {
        "depth": depth, "before": "source-error-before.png", "after": "source-error-after.png",
        "comparable_mask": "source-error-comparable.png",
        "newly_visible_mask": "source-error-newly-visible.png",
        "authorized_mask": "source-error-authorized-mask.png",
        "authorized_increase_mask": "source-error-authorized-increases.png"}
    if report["source_error"] != expected_source_error:
        raise AssertionError("source-error report differs from independent recomputation")
    for filename, samples, image_depth, color_type in (
            ("source-error-before.png", source_error["before_error"], depth, 6),
            ("source-error-after.png", source_error["after_error"], depth, 6),
            ("source-error-comparable.png", source_error["comparable_mask"], 8, 2),
            ("source-error-newly-visible.png", source_error["newly_visible_mask"], 8, 2),
            ("source-error-authorized-mask.png", source_error["authorized_mask"], 8, 2),
            ("source-error-authorized-increases.png", source_error["authorized_increase_mask"], 8, 2)):
        header, actual = decode_filter0((output_dir / filename).read_bytes())[:2]
        if header != (WIDTH, HEIGHT, image_depth, color_type, 0, 0, 0) or actual != samples:
            raise AssertionError(f"source-error artifact differs from independent recomputation: {filename}")
    changed_pixels = 0
    changed_samples = 0
    alpha_changed = set()
    color_changed = set()
    for index in range(count):
        before_pixel = _pixel_tuple(input_layers[target_index]["samples"], index, depth)
        after_pixel = _pixel_tuple(output_layer, index, depth)
        diffs = [channel for channel in range(4) if before_pixel[channel] != after_pixel[channel]]
        if diffs:
            changed_pixels += 1
            changed_samples += len(diffs)
            if not case["edit_mask"][index]:
                raise AssertionError("native sample changed outside the edit mask")
            if 3 in diffs:
                alpha_changed.add(index)
            if any(channel in diffs for channel in (0, 1, 2)):
                color_changed.add(index)
    if not changed_samples:
        raise AssertionError("zero-change abstention cannot pass a positive fixture")
    if changed_pixels != report["counts"]["changed_pixels"] or changed_samples != report["counts"]["changed_samples"]:
        raise AssertionError("reported layer change counts differ from native sample read-back")
    if report["counts"]["edit_pixels"] != sum(case["edit_mask"]):
        raise AssertionError("reported edit denominator differs from pinned edit mask")
    if report["counts"]["inferred_alpha_pixels"] != len(alpha_changed):
        raise AssertionError("inferred-alpha count differs from independently changed alpha samples")

    protection = spec_doc["protection"]
    layer_protection = [_mask(root, ref, count) for ref in protection["layer_samples"]]
    composite_protection = [_mask(root, ref, count) for ref in protection["composite"]]
    composite_protection.extend(_mask(root, region["mask"], count)
                                for region in object_map["protected_regions"])
    protected_layer_delta = 0
    protected_composite_delta = 0
    outside_delta = 0
    for index in range(count):
        old_pixel = _pixel_tuple(input_layers[target_index]["samples"], index, depth)
        new_pixel = _pixel_tuple(output_layer, index, depth)
        for channel, (old, new) in enumerate(zip(old_pixel, new_pixel)):
            if old != new:
                outside_delta += int(not case["edit_mask"][index])
                protected_layer_delta += int(any(mask[index] for mask in layer_protection))
        if any(mask[index] for mask in composite_protection):
            protected_composite_delta += sum(
                _native(before_composite, index, depth, 4, channel) !=
                _native(after_composite, index, depth, 4, channel) for channel in range(4))
    if outside_delta or protected_layer_delta or protected_composite_delta:
        raise AssertionError("independent sample/composite protection gate failed")
    if report["protection"]["outside_edit_changed_samples"] != outside_delta:
        raise AssertionError("out-of-mask report denominator is incorrect")
    if report["protection"]["protected_layer_changed_samples"] != protected_layer_delta:
        raise AssertionError("protected layer report denominator is incorrect")
    if report["protection"]["protected_composite_changed_samples"] != protected_composite_delta:
        raise AssertionError("protected composite report denominator is incorrect")
    if report["protection"]["zero_transmission_composite_changed_samples"] != 0:
        raise AssertionError("zero-transmission report must be exactly zero")

    before_upper_header, upper_before_samples = decode_filter0(
        (output_dir / "upper-transmission-before.png").read_bytes())[:2]
    after_upper_header, upper_after_samples = decode_filter0(
        (output_dir / "upper-transmission-after.png").read_bytes())[:2]
    expected_transmission_header = (WIDTH, HEIGHT, depth, 2, 0, 0, 0)
    if before_upper_header != expected_transmission_header or after_upper_header != expected_transmission_header:
        raise AssertionError("upper transmission map changed native depth")
    upper_before = _verify_transmission_map(upper_before_samples, depth,
                                            [layer["samples"] for layer in upper_layers])
    upper_after = _verify_transmission_map(upper_after_samples, depth,
                                           [layer["samples"] for layer in upper_layers])
    if upper_before_samples != upper_after_samples or upper_before != upper_after:
        raise AssertionError("upper-layer transmission changed with target repair")

    map_checks = {}
    for map_name, reference_name in (("alpha-provenance.png", "alpha_provenance"),
                                     ("color-provenance.png", "color_provenance"),
                                     ("applicability.png", "applicability"),
                                     ("uncertainty.png", "uncertainty"),
                                     ("alpha-interval.png", "alpha_interval")):
        before_header, before_map = _png(root, spec_doc["target"][reference_name])
        after_header, after_map = decode_filter0((output_dir / map_name).read_bytes())[:2]
        if after_header[0:4] != before_header[0:4]:
            raise AssertionError(f"B2 map output header mismatch: {map_name}")
        channels = 3
        map_depth = before_header[2]
        step = map_depth // 8
        for index in range(count):
            if not case["edit_mask"][index]:
                start = index * channels * step
                if before_map[start:start + channels * step] != after_map[start:start + channels * step]:
                    raise AssertionError(f"inherited map changed outside edit: {map_name}")
        map_checks[map_name] = {"sha256": _sha((output_dir / map_name).read_bytes()),
                                "bytes": (output_dir / map_name).stat().st_size}
    alpha_prov_header, alpha_prov = decode_filter0((output_dir / "alpha-provenance.png").read_bytes())[:2]
    color_prov_header, color_prov = decode_filter0((output_dir / "color-provenance.png").read_bytes())[:2]
    uncertainty_header, uncertainty = decode_filter0((output_dir / "uncertainty.png").read_bytes())[:2]
    alpha_interval_header, alpha_interval = decode_filter0((output_dir / "alpha-interval.png").read_bytes())[:2]
    applicability_header, applicability = decode_filter0((output_dir / "applicability.png").read_bytes())[:2]
    reason_header, reason_map = decode_filter0((output_dir / "repair-reason.png").read_bytes())[:2]
    reason_expected = {"F12": 85, "F13": 170, "F14": 255}[family]
    changed_header, changed_mask = decode_filter0((output_dir / "changed-pixels.png").read_bytes())[:2]
    if reason_header != (WIDTH, HEIGHT, 8, 2, 0, 0, 0) or changed_header != reason_header:
        raise AssertionError("changed/reason map headers are invalid")
    changed_indices = alpha_changed | color_changed
    provenance_only_header, provenance_only_map = decode_filter0(
        (output_dir / "provenance-only-changes.png").read_bytes())[:2]
    if provenance_only_header != reason_header:
        raise AssertionError("provenance-only map header is invalid")
    expected_provenance_only = bytearray(count * 3)
    provenance_only_pixels = 0
    _, original_color_provenance = _png(root, spec_doc["target"]["color_provenance"])
    for index in range(count):
        if (not any(_pixel_tuple(input_layers[target_index]["samples"], index, depth)[channel] !=
                    _pixel_tuple(output_layer, index, depth)[channel] for channel in (0, 1, 2)) and
                _rgb8(original_color_provenance, index) == 0 and _rgb8(color_prov, index) == 85):
            expected_provenance_only[index * 3:index * 3 + 3] = bytes((255, 255, 255))
            provenance_only_pixels += 1
    if provenance_only_map != bytes(expected_provenance_only):
        raise AssertionError("provenance-only map differs from native/map read-back")
    for index in range(count):
        if _rgb8(changed_mask, index) != 255 * int(index in changed_indices):
            raise AssertionError("changed-pixel map differs from the independent native sample diff")
        if _rgb8(reason_map, index) != (reason_expected if index in changed_indices else 0):
            raise AssertionError("reason map differs from the independent native sample diff")
    for index in alpha_changed:
        if _rgb8(alpha_prov, index) != 85 or _rgb8(uncertainty, index, 0) != 254:
            raise AssertionError("changed alpha did not retain inferred/unbounded provenance")
        interval = tuple(_native(alpha_interval, index, depth, 3, c) for c in range(3))
        if interval != (0, _native(output_layer, index, depth, 4, 3), maximum):
            raise AssertionError("inferred alpha interval is not the full native uncertainty interval")
    for index in color_changed:
        if _rgb8(color_prov, index) != 85 or _rgb8(uncertainty, index, 2) != 254:
            raise AssertionError("changed color did not retain inferred/unbounded provenance")
    for index in alpha_changed | color_changed:
        if _rgb8(reason_map, index) != reason_expected:
            raise AssertionError("repair-reason map code differs from the operation")
    inferred_color_count = 0
    in_scope_pixels = out_of_scope_pixels = unknown_alpha_pixels = 0
    unknown_color_pixels = color_not_applicable_pixels = 0
    for index in range(count):
        applicability_code = _rgb8(applicability, index)
        if applicability_code == 0:
            out_of_scope_pixels += 1
        else:
            in_scope_pixels += 1
            unknown_alpha_pixels += int(_rgb8(alpha_prov, index) == 0)
            if applicability_code == 3:
                color_not_applicable_pixels += 1
            elif _rgb8(color_prov, index) == 0:
                unknown_color_pixels += 1
        if family in {"F12", "F13"} and case["edit_mask"][index] and _rgb8(color_prov, index) == 85:
            if _rgb8(uncertainty, index, 2) != 254:
                raise AssertionError("synthesized color uncertainty is not unknown/unbounded")
            inferred_color_count += 1
        if family == "F12" and case["edit_mask"][index]:
            if _native(output_layer, index, depth, 4, 3) != maximum:
                raise AssertionError("opaque-union repair did not store full native target alpha")
        if family == "F13" and case["edit_mask"][index]:
            if _rgb8(color_prov, index) != 85:
                raise AssertionError("hidden-region extension did not infer newly applicable color")
    if family in {"F12", "F13"} and report["counts"]["inferred_color_pixels"] != inferred_color_count:
        raise AssertionError("inferred-color count differs from independently read provenance")
    if family == "F14" and report["counts"]["inferred_color_pixels"] != sum(case["edit_mask"]):
        raise AssertionError("targeted repair inferred-color count differs from its positive mask")
    expected_count_values = {
        "inferred_alpha_pixels": len(alpha_changed),
        "inferred_color_pixels": inferred_color_count if family in {"F12", "F13"} else sum(case["edit_mask"]),
        "unknown_alpha_pixels": unknown_alpha_pixels, "unknown_color_pixels": unknown_color_pixels,
        "in_scope_pixels": in_scope_pixels, "out_of_scope_pixels": out_of_scope_pixels,
        "in_scope_unresolved_alpha_pixels": unknown_alpha_pixels,
        "in_scope_unresolved_color_pixels": unknown_color_pixels,
        "color_not_applicable_pixels": color_not_applicable_pixels,
        "provenance_only_color_pixels": provenance_only_pixels,
    }
    for key, value in expected_count_values.items():
        if report["counts"][key] != value:
            raise AssertionError(f"repair count differs from independent map denominator: {key}")
    if (report["provenance"]["unknown_b2_placeholders_used_as_donors"] is not False or
            report["provenance"]["inherited_maps_preserved"] is not True):
        raise AssertionError("provenance report does not preserve B2 semantics")
    if report["authority"]["authorization"] != spec_doc["authorization"]["authority"]:
        raise AssertionError("authorization provenance was not carried into the report")
    if not report["constraints"]["consumed"] or not report["constraints"]["unevaluated"]:
        raise AssertionError("report does not distinguish consumed and unevaluated constraints")
    expected_invalidated = []
    if alpha_changed:
        target_object = next(obj for obj in object_map["objects"] if obj["id"] == spec_doc["target"]["object_id"])
        target_fields = [("support_mask", target_object["support_mask"] is not None),
                         ("expected_components", target_object["expected_components"] is not None),
                         ("expected_holes", target_object["expected_holes"] is not None),
                         ("opaque_union", target_object["opaque_union"] is not None)]
        if target_object["expected_features"]:
            target_fields.extend(("expected_features[" + feature["id"] + "]", True)
                                 for feature in target_object["expected_features"])
        else:
            target_fields.append(("expected_features", False))
        expected_invalidated = [{"object_id": target_object["id"], "field": field}
                                for field, present in target_fields if present]
    if (report["constraints"]["invalidated"] != expected_invalidated or
            report["constraints"]["reaudit_required"] != bool(expected_invalidated)):
        raise AssertionError("invalidated object-map constraints differ from native alpha changes")

    target_id = spec_doc["target"]["object_id"]
    participants = {target_id: ["target"]}
    actual_upper = {layer["object_id"] for layer in input_layers[target_index + 1:]
                    if any(selected and _native(layer["samples"], i, depth, 4, 3)
                           for i, selected in enumerate(case["edit_mask"]))}
    union = set(spec_doc["operation"]["opaque_union"]["members"]) if family == "F12" else set()
    scenarios = {obj for scenario in spec_doc["exposure_scenarios"] for obj in scenario["occluder_object_ids"]}
    for reason, ids in (("actual-upper", actual_upper), ("union", union),
                        ("visibility", actual_upper if family == "F13" else set()),
                        ("scenario", scenarios)):
        for object_id in ids:
            participants.setdefault(object_id, []).append(reason)
    constraints = report["constraints"]
    if constraints["participation"] != participants:
        raise AssertionError("constraint participation differs from native edit intersection")
    rows = constraints["field_status"]
    index = {(row["object_id"], row["field"]): row["status"] for row in rows}
    if len(index) != len(rows):
        raise AssertionError("duplicate constraint field")
    for obj in object_map["objects"]:
        object_id = obj["id"]
        if object_id not in participants:
            continue
        expected_class = "consumed" if object_id in union or (family == "F13" and object_id == target_id) else "unevaluated"
        if index.get((object_id, "alpha_class")) != expected_class:
            raise AssertionError("incorrect alpha class accounting")
    transmission_metrics = None
    if family == "F12":
        union_id = spec_doc["operation"]["opaque_union"]["id"]
        members = [obj for obj in object_map["objects"] if obj["opaque_union"] == union_id]
        support = bytearray(count)
        union_layers_before, union_layers_after = [], []
        for member in members:
            support_ref = member["support_mask"]
            member_support = _mask(root, support_ref, count)
            support = bytearray(int(a or b) for a, b in zip(support, member_support))
            layer_index = next(i for i, layer in enumerate(input_layers) if layer["object_id"] == member["id"])
            union_layers_before.append(input_layers[layer_index]["samples"])
            union_layers_after.append(after_layers[layer_index]["samples"])
        repair_bits = bytearray(int(case["edit_mask"][i] and support[i]) for i in range(count))
        before_union_header, before_map = decode_filter0(
            (output_dir / "opaque-union-transmission-before.png").read_bytes())[:2]
        after_union_header, after_map = decode_filter0(
            (output_dir / "opaque-union-transmission-after.png").read_bytes())[:2]
        if before_union_header != expected_transmission_header or after_union_header != expected_transmission_header:
            raise AssertionError("opaque-union transmission map headers are invalid")
        before_stats = _verify_transmission_map(before_map, depth, union_layers_before, support)
        after_stats = _verify_transmission_map(after_map, depth, union_layers_after, support)
        before_nonzero = after_nonzero = repaired_after_nonzero = outside_after_nonzero = 0
        for index in range(count):
            if not support[index]:
                continue
            before_t = transmission([_native(layer, index, depth, 4, 3) for layer in union_layers_before], maximum)
            after_t = transmission([_native(layer, index, depth, 4, 3) for layer in union_layers_after], maximum)
            before_nonzero += int(before_t > 0)
            after_nonzero += int(after_t > 0)
            if repair_bits[index]:
                if after_t != 0:
                    repaired_after_nonzero += 1
            else:
                outside_after_nonzero += int(after_t > 0)
        width_model = spec_doc["operation"]["width_model"]
        required_width = math.ceil(width_model["kernel_radius"] *
                                   max(1, width_model["source_to_destination_scale"]) +
                                   width_model["maximum_relative_displacement"])
        widths = []
        existing = added = 0
        section_count = 0
        component_widths = []
        for seam in width_model["seams"]:
            seam_widths = []
            for section in range(seam["start"], seam["end"]):
                length = 0
                for distance in range(width_model["authorized_width"]):
                    normal = seam["position"] + distance * seam["direction"]
                    x, y = (normal, section) if seam["axis"] == "x" else (section, normal)
                    if not (0 <= x < WIDTH and 0 <= y < HEIGHT):
                        break
                    index = y * WIDTH + x
                    upper_alpha = [_native(layer["samples"], index, depth, 4, 3)
                                   for layer in input_layers if layer["object_id"] in seam["upper_members"]]
                    if not any(upper_alpha) or _native(after_layers[target_index]["samples"], index, depth, 4, 3) != maximum:
                        break
                    length += 1
                    if _native(input_layers[target_index]["samples"], index, depth, 4, 3) == maximum:
                        existing += 1
                    else:
                        added += 1
                seam_widths.append(length)
            component_widths.append(min(seam_widths))
            widths.extend(seam_widths)
            section_count += len(seam_widths)
        actual_width = min(widths)
        trans_report = report["transmission"][0]
        if (actual_width < required_width or trans_report["component_widths"] != component_widths or
                trans_report["effective_overlap"] != {"maximum_width": max(widths), "existing_pixels": existing,
                                                       "new_pixels": added, "section_count": section_count}):
            raise AssertionError("effective underlap differs from decoded native overlap")
        reported_fields = {(row["object_id"], row["field"]) for row in report["constraints"]["field_status"]}
        for member in members:
            expected_fields = {"authority", "alpha_class", "occludes", "support_mask", "opaque_union",
                               "expected_components", "expected_holes", "contamination_reference"}
            expected_fields.update(f'expected_features[{feature["id"]}]' for feature in member["expected_features"])
            if not member["expected_features"]:
                expected_fields.add("expected_features")
            if any((member["id"], field) not in reported_fields for field in expected_fields):
                raise AssertionError("missing participating union constraint")
        expected_counts = {"scope_pixels": sum(support), "repaired_pixels": sum(repair_bits),
                           "before_nonzero_pixels": before_nonzero,
                           "after_nonzero_pixels": after_nonzero,
                           "repaired_after_nonzero_pixels": repaired_after_nonzero,
                           "outside_repair_after_nonzero_pixels": outside_after_nonzero,
                           "maximum_required_width": required_width,
                           "authorized_width": width_model["authorized_width"],
                           "actual_width": actual_width}
        for key, value in expected_counts.items():
            if trans_report[key] != value:
                raise AssertionError(f"underlap transmission denominator mismatch: {key}")
        if repaired_after_nonzero:
            raise AssertionError("opaque-union transmission remains in a repaired pixel")
        if trans_report["maximum_before"] != before_stats["maximum"] or trans_report["maximum_after"] != after_stats["maximum"]:
            raise AssertionError("underlap maximum transmission report mismatch")
        transmission_metrics = expected_counts

    hidden_truth_error = None
    if family == "F13":
        rings = [[(point[0], point[1]) for point in ring]
                 for ring in spec_doc["operation"]["geometry"]["rings"]]
        expected_geometry = {}
        for y in range(HEIGHT):
            for x in range(WIDTH):
                coverage = round_half_up(polygon_coverage_8x8(rings, x, y) * maximum)
                index = y * WIDTH + x
                if case["edit_mask"][index] and coverage > 0:
                    actual_alpha = _native(output_layer, index, depth, 4, 3)
                    if actual_alpha != coverage:
                        raise AssertionError(f"hidden-region coverage differs from the independent oracle at {index}")
                    expected_geometry[index] = coverage
        if not expected_geometry:
            raise AssertionError("positive hidden-region case did not change geometry")
        errors = []
        for index in expected_geometry:
            for channel in range(4):
                errors.append(abs(_native(output_layer, index, depth, 4, channel) -
                                  _native(case["truth_rgba"], index, depth, 4, channel)))
        hidden_truth_error = {"channel_count": len(errors), "maximum_absolute_native_code_error": max(errors),
                              "mean_absolute_native_code_error": math.fsum(errors) / len(errors),
                              "interpretation": "report-only; hidden truth does not affect runtime inputs"}

    baseline_transmission = lambda index: transmission(
        [_pixel_tuple(layer["samples"], index, depth)[3] for layer in upper_layers], maximum)
    expected_baseline = _visibility_summary(alpha_prov, color_prov, WIDTH, HEIGHT, depth,
                                            baseline_transmission)
    _assert_summary(report["exposure"]["baseline_upper_transmission"], expected_baseline,
                    "baseline exposure")
    exposure_union = bytearray(count * 3)
    expected_scenarios = []
    for scenario in spec_doc["exposure_scenarios"]:
        mask = _mask(root, scenario["visibility_mask"], count)
        selected_ids = set(scenario["occluder_object_ids"])
        upper_ids = {layer["object_id"] for layer in upper_layers}
        if not selected_ids or not selected_ids <= upper_ids:
            raise AssertionError("exposure scenario does not name actual upper layers")
        code = scenario["transmission_code"]

        def hypothetical_transmission(index):
            value = Fraction(1)
            for layer in upper_layers:
                if layer["object_id"] in selected_ids:
                    value *= Fraction(code, maximum)
                else:
                    alpha = _pixel_tuple(layer["samples"], index, depth)[3]
                    value *= Fraction(maximum - alpha, maximum)
            return value

        baseline_summary = _visibility_summary(alpha_prov, color_prov, WIDTH, HEIGHT, depth,
                                               baseline_transmission, mask)
        hypothetical_summary = _visibility_summary(alpha_prov, color_prov, WIDTH, HEIGHT, depth,
                                                   hypothetical_transmission, mask)
        expected_scenarios.append({"id": scenario["id"],
                                   "occluder_object_ids": scenario["occluder_object_ids"],
                                   "kind": scenario["kind"], "transmission_code": code,
                                   "affected_alpha_pixels": hypothetical_summary["alpha"]["inferred_pixels"],
                                   "affected_color_pixels": hypothetical_summary["color"]["inferred_pixels"],
                                   "baseline": baseline_summary,
                                   "hypothetical": hypothetical_summary})
        if (hypothetical_summary["alpha"]["inferred_pixels"] or
                hypothetical_summary["color"]["inferred_pixels"]):
            for index, selected in enumerate(mask):
                if selected and (_rgb8(alpha_prov, index) == 85 or _rgb8(color_prov, index) == 85):
                    exposure_union[index * 3:index * 3 + 3] = bytes((255, 255, 255))
    if report["exposure"]["scenarios"] != expected_scenarios:
        raise AssertionError("exposure scenario report differs from independent recomputation")
    exposure_header, exposure_map = decode_filter0((output_dir / "exposure.png").read_bytes())[:2]
    if exposure_header != (WIDTH, HEIGHT, 8, 2, 0, 0, 0) or exposure_map != bytes(exposure_union):
        raise AssertionError("exposure union map differs from independent recomputation")
    expected_visibility = {"hidden": 0, "partial": 0, "visible": 0}
    if family == "F13":
        for index in expected_geometry:
            value = baseline_transmission(index)
            expected_visibility["hidden" if value == 0 else
                                "visible" if value == 1 else "partial"] += 1
    if report["visibility"] != expected_visibility:
        raise AssertionError("extension visibility classification differs from independent recomputation")

    response_artifacts = envelope["outputs"]["artifacts"]
    published = {record["path"].rsplit("/", 1)[-1]: record for record in response_artifacts}
    actual_names = {path.name for path in output_dir.iterdir() if path.is_file()}
    if set(published) != actual_names:
        raise AssertionError("published artifact inventory differs from the actual output directory")
    output_layer_set = json.loads((output_dir / "layer-set.json").read_bytes())
    emitted_target = next(item for item in output_layer_set["layers"] if item["id"] == target_entry["id"])
    if emitted_target["source"] != {"path": f"{case['directory']}/layer.png",
                                    "sha256": _sha((output_dir / "layer.png").read_bytes())}:
        raise AssertionError("updated layer-set does not pin the emitted native target bytes")
    for entry in output_layer_set["layers"]:
        if entry["id"] != target_entry["id"]:
            original = next(item for item in layer_set["layers"] if item["id"] == entry["id"])
            if entry != original:
                raise AssertionError("repair changed a non-target layer-set entry")
    for name, record in published.items():
        data = (output_dir / name).read_bytes()
        if record["bytes"] != len(data) or record["sha256"] != _sha(data):
            raise AssertionError(f"published artifact failed actual read-back inventory: {name}")
    report_artifacts = {record["path"].rsplit("/", 1)[-1]: record for record in report["artifacts"]}
    if set(report_artifacts) != actual_names - {"report.json"}:
        raise AssertionError("report output artifact inventory is incomplete")

    return {"case": f"{family}-{depth}-{space}-{case['instance']:02d}",
            "status": envelope["status"], "family": family, "depth": depth, "space": space,
            "edit_pixels": report["counts"]["edit_pixels"],
            "changed_pixels": changed_pixels, "changed_samples": changed_samples,
            "alpha_changed_pixels": len(alpha_changed), "color_changed_pixels": len(color_changed),
            "source_error": expected_source_error, "transmission": transmission_metrics,
            "hidden_truth_error_report_only": hidden_truth_error,
            "exposure_scenarios": len(expected_scenarios),
            "output_hashes": {name: record["sha256"] for name, record in sorted(published.items())},
            "output_map_hashes": map_checks,
            "input_hashes": _input_inventory(root)}


def _run_mutation_controls(output: Path) -> dict:
    from fixture_builder import png_bytes

    output.mkdir(parents=True, exist_ok=True)
    baselines = {}
    with tempfile.TemporaryDirectory(prefix="b3-mutation-baselines-") as temporary:
        baseline_root = Path(temporary)
        for family in ("F12", "F13"):
            root = baseline_root / family
            root.mkdir()
            case = build_case(root, family, 8, "encoded", 0)
            envelope, report, _ = _run_cli(root, case, output / "logs", f"mutation-base-{family}")
            _case_metrics(root, case, envelope, report)
            baselines[family] = (root, case, envelope, report)

        controls = {
            "wrong-layer": "F12",
            "wrong-maps": "F12",
            "wrong-provenance": "F12",
            "wrong-authorization": "F12",
            "wrong-counts": "F12",
            "wrong-width": "F12",
            "wrong-exposure": "F13",
            "missing-output": "F12",
            "missing-union-constraint": "F12",
            "wrong-effective-overlap": "F12",
            "duplicate-constraint": "F12",
            "wrong-participation": "F12",
            "wrong-alpha-class-status": "F13",
        }
        detected = []
        for control, family in controls.items():
            baseline_root, case, envelope, original_report = baselines[family]
            root = output / "workspaces" / control
            shutil.copytree(baseline_root, root)
            report = json.loads(json.dumps(original_report))
            output_dir = root / case["directory"]
            if control == "wrong-layer":
                spec_doc = json.loads((root / case["spec"]["path"]).read_bytes())
                layer_set = json.loads((root / spec_doc["layer_set"]["path"]).read_bytes())
                source = next(item["source"] for item in layer_set["layers"]
                              if item["id"] != spec_doc["target"]["layer_id"])
                (output_dir / "layer.png").write_bytes(_reference(root, source))
            elif control == "wrong-maps":
                map_path = output_dir / "applicability.png"
                header, samples, chunks = decode_filter0(map_path.read_bytes())
                edited = next(index for index, selected in enumerate(case["edit_mask"]) if selected)
                changed = bytearray(samples)
                changed[edited * 3:edited * 3 + 3] = bytes((0, 0, 0))
                map_path.write_bytes(png_bytes(WIDTH, HEIGHT, header[2], header[3],
                                               bytes(changed), tuple(chunks)))
            elif control == "wrong-provenance":
                report["provenance"]["unknown_b2_placeholders_used_as_donors"] = True
            elif control == "wrong-authorization":
                report["authority"]["authorization"] = "agent-proposed"
            elif control == "wrong-counts":
                report["counts"]["changed_samples"] += 1
            elif control == "wrong-width":
                report["transmission"][0]["actual_width"] += 1
            elif control == "wrong-exposure":
                report["exposure"]["scenarios"][0]["hypothetical"]["inferred_pixels"] += 1
            elif control == "missing-union-constraint":
                rows = report["constraints"]["field_status"]
                del rows[next(i for i, row in enumerate(rows) if row["object_id"] == "top")]
            elif control == "duplicate-constraint":
                report["constraints"]["field_status"].append(report["constraints"]["field_status"][0])
            elif control == "wrong-participation":
                report["constraints"]["participation"]["top"].remove("actual-upper")
            elif control == "wrong-alpha-class-status":
                next(row for row in report["constraints"]["field_status"]
                     if row["object_id"] == "top" and row["field"] == "alpha_class")["status"] = "consumed"
            elif control == "wrong-effective-overlap":
                report["transmission"][0]["effective_overlap"]["existing_pixels"] += 1
            elif control == "missing-output":
                (output_dir / "layer.png").unlink()
            try:
                _case_metrics(root, case, envelope, report)
            except (AssertionError, OSError, KeyError, ValueError):
                detected.append(control)
            else:
                raise AssertionError(f"public evaluator accepted preregistered mutation: {control}")
    if detected != list(controls):
        raise AssertionError("evaluator mutation control denominator or order changed")
    result = {"status": "passed", "control_count": len(controls),
              "detected_count": len(detected), "detected": detected}
    _json_write(output / "mutation-controls.json", result)
    return result


def _run_twin_pair(output: Path, depth: int, space: str, instance: int,
                   spec_validator=None, report_validator=None) -> dict:
    label = f"F13-twin-{depth}-{space}-{instance:02d}"
    with tempfile.TemporaryDirectory(prefix="b3-twin-left-") as left_temp, tempfile.TemporaryDirectory(prefix="b3-twin-right-") as right_temp:
        left_root, right_root = Path(left_temp), Path(right_temp)
        left = build_case(left_root, "F13", depth, space, instance, twin_truth=0)
        right = build_case(right_root, "F13", depth, space, instance, twin_truth=1)
        left_inventory, right_inventory = _input_inventory(left_root), _input_inventory(right_root)
        if left_inventory != right_inventory:
            raise AssertionError("F13 twin visible inputs are not byte-identical")
        left_envelope, left_report, _ = _run_cli(left_root, left, output / "logs", label + "-left")
        right_envelope, right_report, _ = _run_cli(right_root, right, output / "logs", label + "-right")
        if report_validator is not None:
            report_validator.validate(left_report)
            report_validator.validate(right_report)
        left_metrics = _case_metrics(left_root, left, left_envelope, left_report, spec_validator)
        right_metrics = _case_metrics(right_root, right, right_envelope, right_report, spec_validator)
        left_dir, right_dir = left_root / left["directory"], right_root / right["directory"]
        left_outputs = {path.name: _sha(path.read_bytes()) for path in left_dir.iterdir()
                        if path.is_file() and path.name != "report.json"}
        right_outputs = {path.name: _sha(path.read_bytes()) for path in right_dir.iterdir()
                         if path.is_file() and path.name != "report.json"}
        if left_outputs != right_outputs:
            raise AssertionError("F13 twin scenes produced different layer/maps")
        normalized_left, normalized_right = json.loads(json.dumps(left_report)), json.loads(json.dumps(right_report))
        normalized_left["resources"]["elapsed_seconds"] = 0
        normalized_right["resources"]["elapsed_seconds"] = 0
        if normalized_left != normalized_right:
            raise AssertionError("F13 twin report semantics differ for identical visible inputs")
        if left["truth_rgba"] == right["truth_rgba"]:
            raise AssertionError("F13 twin truths must be distinct to demonstrate non-identifiability")
        return {"pair": label, "visible_inputs_identical": True,
                "layer_and_map_outputs_identical": True, "report_semantics_identical": True,
                "truth_scenes_distinct": True,
                "truth_error_left_report_only": left_metrics["hidden_truth_error_report_only"],
                "truth_error_right_report_only": right_metrics["hidden_truth_error_report_only"]}


def smoke(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise RuntimeError("jsonschema is required for the evaluator smoke check") from exc
    spec_schema = json.loads((SKILL / "references" / "region-repair-spec-v1.schema.json").read_text())
    report_schema = json.loads((SKILL / "references" / "region-repair-report-v1.schema.json").read_text())
    Draft202012Validator.check_schema(spec_schema)
    Draft202012Validator.check_schema(report_schema)
    spec_validator = Draft202012Validator(spec_schema)
    report_validator = Draft202012Validator(report_schema)
    rows = []
    for family, depth, space, instance in (("F12", 8, "encoded", 0),
                                            ("F13", 16, "linear-srgb", 3),
                                            ("F14", 16, "encoded", 5)):
        label = f"{family}-{depth}-{space}-{instance:02d}"
        with tempfile.TemporaryDirectory(prefix="b3-public-smoke-") as temp:
            case_root = Path(temp)
            case = build_case(case_root, family, depth, space, instance)
            envelope, report, _ = _run_cli(case_root, case, output / "logs", label)
            report_validator.validate(report)
            metrics = _case_metrics(case_root, case, envelope, report, spec_validator)
            metrics["passed"] = True
            rows.append(metrics)
    result = {"schema": "ios-icon-studio-s2-b3-public-smoke-1.0",
              "status": "development-smoke-passed", "case_count": len(rows), "cases": rows,
              "f13_twin_pair": _run_twin_pair(output, 8, "encoded", 0, spec_validator, report_validator),
              "limitation": "This three-case smoke check does not replace the frozen 96-case public matrix."}
    _json_write(output / "smoke-ledger.json", result)
    return result


def run(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    from f1_supplement import run_supplement

    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        Draft202012Validator = None
        report_validator = spec_validator = None
    else:
        spec_schema = json.loads((SKILL / "references" / "region-repair-spec-v1.schema.json").read_text())
        report_schema = json.loads((SKILL / "references" / "region-repair-report-v1.schema.json").read_text())
        Draft202012Validator.check_schema(spec_schema)
        Draft202012Validator.check_schema(report_schema)
        spec_validator = Draft202012Validator(spec_schema)
        report_validator = Draft202012Validator(report_schema)
    ledger = {"schema": "ios-icon-studio-s2-b3-public-evaluation-ledger-1.0",
              "matrix": {"families": ["F12", "F13", "F14"], "depths": [8, 16],
                         "spaces": ["encoded", "linear-srgb"], "instances_per_stratum": 8},
              "runtime": str(RUNTIME), "runtime_sha256": _sha(RUNTIME.read_bytes()),
              "fixture_spec_sha256": _sha((ROOT / "tests/s2b_b3/b3-fixture-spec.json").read_bytes()),
              "oracle_sha256": _sha((ROOT / "tests/s2b_b3/oracle.py").read_bytes()),
              "fixture_builder_sha256": _sha((ROOT / "tests/s2b_b3/fixture_builder.py").read_bytes()),
              "f1_supplement_sha256": _sha((ROOT / "tests/s2b_b3/f1_supplement.py").read_bytes()),
              "f1_supplement_spec_sha256": _sha((ROOT / "tests/s2b_b3/f1-supplement-spec.json").read_bytes()),
              "evaluator_sha256": _sha(Path(__file__).read_bytes()),
              "json_schema_validation": "available" if report_validator else "unavailable",
              "cases": [], "f13_twin_pairs": [], "status": "running"}
    _json_write(output / "ledger.json", ledger)
    for family in ("F12", "F13", "F14"):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                for instance in range(8):
                    case_id = f"{family}-{depth}-{space}-{instance:02d}"
                    with tempfile.TemporaryDirectory(prefix="b3-public-case-") as temp:
                        case_root = Path(temp)
                        case = build_case(case_root, family, depth, space, instance)
                        inventory = _input_inventory(case_root)
                        envelope, report, _ = _run_cli(case_root, case, output / "logs", case_id)
                        if report_validator is not None:
                            report_validator.validate(report)
                        metrics = _case_metrics(case_root, case, envelope, report, spec_validator)
                        if metrics["input_hashes"] != inventory:
                            raise AssertionError(f"fixture inputs changed during operation: {case_id}")
                        metrics["passed"] = True
                        ledger["cases"].append(metrics)
                        if instance == 0:
                            representative = output / "representative" / case_id
                            representative.mkdir(parents=True, exist_ok=True)
                            shutil.copytree(case_root / "inputs", representative / "inputs")
                            shutil.copytree(case_root / case["directory"], representative / "outputs")
                    _json_write(output / "ledger.json", ledger)
    for depth in (8, 16):
        for space in ("encoded", "linear-srgb"):
            ledger["f13_twin_pairs"].append(_run_twin_pair(
                output, depth, space, 0, spec_validator, report_validator))
            _json_write(output / "ledger.json", ledger)
    ledger["mutation_controls"] = _run_mutation_controls(output / "mutations")
    ledger["b2_b3_supplement"] = run_supplement(output / "interop")
    if len(ledger["cases"]) != 96 or len(ledger["f13_twin_pairs"]) != 4:
        raise AssertionError("public matrix denominator mismatch")
    ledger["status"] = "passed"
    ledger["input_case_count"] = len(ledger["cases"])
    ledger["twin_pair_count"] = len(ledger["f13_twin_pairs"])
    ledger["limitations"] = [
        "Synthetic public fixtures do not establish owner visual acceptance or Apple renderer equivalence.",
        "F13 hidden-truth error is report-only; identical visible twins intentionally have different truth.",
        "The exact F13 twin pairs are public controls, not private held-out fixtures.",
    ]
    _json_write(output / "ledger.json", ledger)
    return ledger


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.smoke:
        result = smoke(args.output.resolve())
        print(json.dumps({"status": result["status"], "case_count": result["case_count"]}, sort_keys=True))
    else:
        result = run(args.output.resolve())
        print(json.dumps({"status": result["status"], "input_case_count": result["input_case_count"],
                          "twin_pair_count": result["twin_pair_count"]}, sort_keys=True))
