"""Fixed B2-to-B3 public CLI interoperability cases for S2-B3-F1."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from evaluate_public import ROOT, RUNTIME, _json_write, _sha
from fixture_builder import png_bytes
from oracle import decode_filter0


STATES = ("unknown-zero-placeholder", "authoritative-exact-zero", "outside-scope",
          "alpha-applicable-color-not-applicable")
WIDTH = 5


def _write(root: Path, relative: str, data: bytes) -> dict:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": relative, "sha256": _sha(data)}


def _write_json(root: Path, relative: str, document: dict) -> dict:
    return _write(root, relative, (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode())


def _run(root: Path, request: dict, label: str, log_dir: Path) -> dict:
    request_path = root / "requests" / f"{label}.json"
    _write_json(root, request_path.relative_to(root).as_posix(), request)
    command = [sys.executable, str(RUNTIME), "--workspace", str(root),
               "--request", request_path.relative_to(root).as_posix()]
    completed = subprocess.run(command, cwd=ROOT, text=True, capture_output=True,
                               timeout=120, check=False)
    log_dir.mkdir(parents=True, exist_ok=True)
    _json_write(log_dir / f"{label}.command.json", {"argv": command, "cwd": str(ROOT),
                                                        "exit_code": completed.returncode})
    (log_dir / f"{label}.stdout.txt").write_text(completed.stdout)
    (log_dir / f"{label}.stderr.txt").write_text(completed.stderr)
    try:
        envelope = json.loads(completed.stdout)
    except json.JSONDecodeError:
        raise AssertionError(f"{label} CLI returned invalid JSON: {completed.stderr or completed.stdout}") from None
    if completed.returncode == 0 and envelope.get("status") not in {"partial", "succeeded"}:
        raise AssertionError(f"{label} CLI returned an unexpected success status: {envelope}")
    if completed.returncode != 0 and envelope.get("status") not in {"failed", "unavailable"}:
        raise AssertionError(f"{label} CLI returned an unexpected failure status: {envelope}")
    _json_write(log_dir / f"{label}.envelope.json", envelope)
    return envelope


def _state_values(state: str) -> tuple[int, ...]:
    if state == "unknown-zero-placeholder":
        return (255, 128, 128, 64, 0)
    if state == "authoritative-exact-zero":
        return (255, 128, 128, 64, 0)
    if state == "outside-scope":
        return (255, 0, 64, 0, 0)
    return (255, 0, 0, 0, 0)


def _build_case(root: Path, state: str, depth: int, space: str) -> tuple[dict, dict]:
    (root / "out").mkdir(parents=True, exist_ok=True)
    maximum = (1 << depth) - 1
    step = depth // 8
    gray = maximum // 2
    trimap = _state_values(state)
    source_samples = b"".join(gray.to_bytes(step, "big") * 3 for _ in range(WIDTH))
    source_ref = _write(root, "inputs/source.png",
                        png_bytes(WIDTH, 1, depth, 2, source_samples, ((b"sRGB", b"\x00"),)))
    trimap_samples = b"".join(bytes((value, value, value)) for value in trimap)
    trimap_ref = _write(root, "inputs/trimap.png", png_bytes(WIDTH, 1, 8, 2, trimap_samples))
    selected_index = {"unknown-zero-placeholder": 1,
                      "authoritative-exact-zero": 1,
                      "outside-scope": 2,
                      "alpha-applicable-color-not-applicable": 4}[state]
    support = bytearray(WIDTH * 3)
    support[0:3] = bytes((255,) * 3)
    support_ref = _write(root, "inputs/support.png", png_bytes(WIDTH, 1, 8, 2, bytes(support)))
    object_map = {"schema": "ios-icon-studio-object-map-1.0",
                  "canvas": {"width": WIDTH, "height": 1}, "source": source_ref,
                  "registration": {"kind": "integer-translation", "dx": 0, "dy": 0},
                  "comparison": {"kind": "sample-codes", "max_channel_delta": 0},
                  "objects": [{"id": "target", "semantic_role": "synthetic opaque target",
                               "authority": "user-confirmed", "authority_reference": "fixed B2-B3 F1 supplement",
                               "alpha_class": "antialiased-opaque", "occludes": [],
                               "support_mask": support_ref, "expected_components": None,
                               "expected_holes": None, "expected_features": [], "opaque_union": None,
                               "contamination_reference": None}], "protected_regions": []}
    object_map_ref = _write_json(root, "inputs/object-map.json", object_map)
    extraction_spec = {"schema": "ios-icon-studio-layer-extraction-spec-1.0",
                       "object_map": object_map_ref, "object_id": "target", "trimap": trimap_ref,
                       "numeric_space": space, "space_authority": "user-confirmed",
                       "method": "known-fb-projection",
                       "parameters": {"foreground": {"kind": "solid", "samples": [gray] * 3},
                                      "background": {"kind": "solid", "samples": [gray] * 3}}}
    if state == "authoritative-exact-zero":
        alpha_values = [maximum, 0, 0, 0, 0]
        alpha_samples = b"".join(value.to_bytes(step, "big") * 3 for value in alpha_values)
        alpha_ref = _write(root, "inputs/authoritative-alpha.png",
                           png_bytes(WIDTH, 1, depth, 2, alpha_samples))
        extraction_spec["method"] = "supplied-alpha"
        extraction_spec["parameters"] = {
            "background": {"kind": "solid", "samples": [gray] * 3}, "alpha": alpha_ref,
            "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0}
    extraction_ref = _write_json(root, "inputs/extraction-spec.json", extraction_spec)
    request = {"contract_version": "1.0", "request_id": f"b2-{state}-{depth}-{space}",
               "operation": "image.layer-extract.v1", "inputs": {"spec": extraction_ref},
               "outputs": {"directory": "out/extract"},
               "capabilities": {"required": [], "available": []},
               "provenance": {"source_hashes": [], "tool_version": "s2-b3-f1-fixed-public-supplement"}}
    extraction_case = {"request": request, "selected_index": selected_index,
                       "preservation_index": 2 if state in {"unknown-zero-placeholder", "authoritative-exact-zero"} else None,
                       "state": state, "depth": depth, "space": space}
    return extraction_case, object_map_ref


def _build_repair(root: Path, case: dict, object_map_ref: dict) -> dict:
    state, depth, space, selected_index = (case["state"], case["depth"], case["space"],
                                           case["selected_index"])
    width = json.loads((root / object_map_ref["path"]).read_bytes())["canvas"]["width"]
    maximum = (1 << depth) - 1
    step = depth // 8
    gray = maximum // 2
    extraction_report_path = root / "out/extract/report.json"
    extraction_report = json.loads(extraction_report_path.read_bytes())
    output_records = {record["path"]: record for record in extraction_report["outputs"]}
    refs = {"rgba": {"path": "out/extract/layer.png",
                      "sha256": output_records["layer.png"]["sha256"]}}
    for name, filename in (("alpha_provenance", "alpha-provenance.png"),
                           ("color_provenance", "color-provenance.png"),
                           ("applicability", "applicability.png"),
                           ("uncertainty", "uncertainty.png"),
                           ("alpha_interval", "alpha-interval.png")):
        refs[name] = {"path": f"out/extract/{filename}",
                      "sha256": output_records[filename]["sha256"]}
    source_ref = json.loads((root / "inputs/extraction-spec.json").read_bytes())["object_map"]
    source_ref = json.loads((root / source_ref["path"]).read_bytes())["source"]
    layer_set = {"schema": "ios-icon-studio-layer-set-1.0",
                 "canvas": {"width": width, "height": 1}, "compositing_space": space,
                 "space_authority": "user-confirmed",
                 "layers": [{"id": "target-layer", "object_id": "target", "source": refs["rgba"],
                             "offset": {"x": 0, "y": 0}, "alpha_semantics": "straight"}]}
    layer_set_ref = _write_json(root, "inputs/layer-set.json", layer_set)
    mask_samples = bytearray(width * 3)
    mask_samples[selected_index * 3:selected_index * 3 + 3] = bytes((255, 255, 255))
    edit_ref = _write(root, "inputs/edit.png", png_bytes(width, 1, 8, 2, bytes(mask_samples)))
    report_bytes = extraction_report_path.read_bytes()
    b3_spec = {"schema": "ios-icon-studio-region-repair-spec-1.0",
               "input_origin": {"mode": "b2-extraction-report",
                                "report": {"path": "out/extract/report.json",
                                           "sha256": hashlib.sha256(report_bytes).hexdigest()}},
               "layer_set": layer_set_ref, "object_map": object_map_ref,
               "numeric_space": space,
               "target": {"layer_id": "target-layer", "object_id": "target", **refs},
               "source": source_ref, "edit_mask": edit_ref,
               "authorization": {"authority": "user-confirmed",
                                 "reference": "fixed public B2-B3 F1 extension authorization",
                                 "allow_alpha": True, "allow_color": True,
                                 "allow_provenance_only": False},
               "operation": {"kind": "hidden-region-extension",
                             "reference": "fixed supplied one-pixel public geometry",
                             "opaque_union": None, "width_model": None,
                             "geometry": {"kind": "support-mask", "authority": "fixed public geometry",
                                          "support_mask": edit_ref, "fill_rule": "even-odd", "rings": [],
                                          "visibility_policy": "registered-source"}},
               "protection": {"layer_samples": [], "composite": [], "forbidden_supports": []},
               "color_fill": {"method": "constant", "donor_mask": None,
                              "explicit_rgb": [gray] * 3, "min_samples": 1,
                              "max_condition": 1000000, "max_donor_distance": 32,
                              "max_fit_residual": 4 / 255, "max_iterations": 10000,
                              "max_neighbor_visits": 50000000},
               "exposure_scenarios": [], "max_edit_pixels": 1,
               "source_error_authorization": None}
    spec_ref = _write_json(root, "inputs/repair-spec.json", b3_spec)
    return {"contract_version": "1.0", "request_id": f"b3-{state}-{depth}-{space}",
            "operation": "image.region-repair.v1", "inputs": {"spec": spec_ref},
            "outputs": {"directory": "out/repair"},
            "capabilities": {"required": [], "available": []},
            "provenance": {"source_hashes": [], "tool_version": "s2-b3-f1-fixed-public-supplement"}}


def _check_state(root: Path, case: dict, result: dict) -> dict:
    index = case["selected_index"]
    state = case["state"]
    if state == "outside-scope":
        if result["status"] not in {"failed", "unavailable"} or result["outputs"] is not None or not result.get("error"):
            raise AssertionError(f"outside-scope B3 geometry did not produce a typed failure: {result}")
        if (root / "out/repair").exists():
            raise AssertionError("outside-scope B3 failure published an output directory")
        return {"expected_b3_result": "typed-fail-no-output",
                "observed_b3_result": "typed-fail-no-output", "b3_cli_status": result["status"],
                "failure_code": result["error"]["code"]}
    if result["status"] != "partial" or not (root / "out/repair/report.json").is_file():
        raise AssertionError(f"B3 did not publish review-only output for {state}: {result}")
    report = json.loads((root / "out/repair/report.json").read_bytes())
    b3_output_hashes = {}
    for record in report["artifacts"]:
        name = record["path"].rsplit("/", 1)[-1]
        data = (root / "out/repair" / name).read_bytes()
        if record["bytes"] != len(data) or record["sha256"] != _sha(data):
            raise AssertionError(f"B3 supplement artifact failed report read-back: {name}")
        b3_output_hashes[name] = record["sha256"]
    layer_set = json.loads((root / "out/repair/layer-set.json").read_bytes())
    target = next(item for item in layer_set["layers"] if item["id"] == "target-layer")
    if target["source"] != {"path": "out/repair/layer.png",
                             "sha256": b3_output_hashes["layer.png"]}:
        raise AssertionError("B3 supplement layer set does not pin the emitted target bytes")
    _, alpha_provenance = decode_filter0((root / "out/repair/alpha-provenance.png").read_bytes())[:2]
    _, applicability = decode_filter0((root / "out/repair/applicability.png").read_bytes())[:2]
    _, repaired = decode_filter0((root / "out/repair/layer.png").read_bytes())[:2]
    alpha_code = int.from_bytes(repaired[(index * 4 + 3) * (case["depth"] // 8):
                                         (index * 4 + 4) * (case["depth"] // 8)], "big")
    if report["provenance"]["unknown_b2_placeholders_used_as_donors"] is not False:
        raise AssertionError("B3 reports use of an unresolved B2 placeholder as donor")
    if alpha_code == 0 or alpha_provenance[index * 3] != 85:
        raise AssertionError(f"B3 did not infer and record the authorized extension for {state}")
    if state == "unknown-zero-placeholder":
        preserved = case["preservation_index"]
        _, input_layer = decode_filter0((root / "out/extract/layer.png").read_bytes())[:2]
        _, input_alpha_map = decode_filter0((root / "out/extract/alpha-provenance.png").read_bytes())[:2]
        _, uncertainty = decode_filter0((root / "out/repair/uncertainty.png").read_bytes())[:2]
        if (report["counts"]["in_scope_unresolved_alpha_pixels"] != 1 or
                alpha_provenance[preserved * 3] != 0 or applicability[preserved * 3] != 7 or
                uncertainty[preserved * 3] != 254 or
                repaired[preserved * 4 * (case["depth"] // 8):
                         (preserved * 4 + 4) * (case["depth"] // 8)] !=
                input_layer[preserved * 4 * (case["depth"] // 8):
                            (preserved * 4 + 4) * (case["depth"] // 8)] or
                input_alpha_map[preserved * 3] != 0):
            raise AssertionError("unselected B2 unknown-zero placeholder was not preserved unresolved")
    elif state == "authoritative-exact-zero":
        preserved = case["preservation_index"]
        if report["provenance"]["input_origin_mode"] != "b2-extraction-report":
            raise AssertionError("B3 lost exact-zero B2 report provenance")
        _, input_layer = decode_filter0((root / "out/extract/layer.png").read_bytes())[:2]
        if (alpha_provenance[preserved * 3] != 255 or applicability[preserved * 3] != 3 or
                repaired[preserved * 4 * (case["depth"] // 8):
                         (preserved * 4 + 4) * (case["depth"] // 8)] !=
                input_layer[preserved * 4 * (case["depth"] // 8):
                            (preserved * 4 + 4) * (case["depth"] // 8)]):
            raise AssertionError("unselected authoritative exact-zero B2 samples were not preserved")
    elif state == "alpha-applicable-color-not-applicable":
        if applicability[index * 3] != 7:
            raise AssertionError("B3 did not transition applicability for the authorized extension")
    return {"expected_b3_result": "partial-with-pinned-output",
            "observed_b3_result": "partial-with-pinned-output",
            "b3_cli_status": result["status"],
            "changed_alpha_code": alpha_code,
            "output_pixel_state": {"alpha_provenance": alpha_provenance[index * 3],
                                   "applicability": applicability[index * 3],
                                   "alpha_code": alpha_code},
            "b3_output_hashes": b3_output_hashes,
            "input_origin_mode": report["provenance"]["input_origin_mode"]}


def run_supplement(output: Path) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    for state in STATES:
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                label = f"{state}-{depth}-{space}"
                root = output / "workspaces" / label
                root.mkdir(parents=True)
                case, object_map_ref = _build_case(root, state, depth, space)
                b2_envelope = _run(root, case["request"], "b2-" + label, output / "logs")
                if b2_envelope["status"] not in {"partial", "succeeded"}:
                    raise AssertionError(f"B2 extraction returned an unexpected CLI status: {label}: {b2_envelope}")
                b2_report = json.loads((root / "out/extract/report.json").read_bytes())
                _, alpha_map = decode_filter0((root / "out/extract/alpha-provenance.png").read_bytes())[:2]
                _, applicability = decode_filter0((root / "out/extract/applicability.png").read_bytes())[:2]
                _, uncertainty = decode_filter0((root / "out/extract/uncertainty.png").read_bytes())[:2]
                index = case["selected_index"]
                if state == "unknown-zero-placeholder" and (
                        alpha_map[index * 3] != 0 or applicability[index * 3] != 7 or
                        uncertainty[index * 3] != 254 or b2_report["counts"]["unknown_alpha_pixels"] < 2):
                    raise AssertionError("B2 did not emit the registered unknown-zero placeholder state")
                if state == "authoritative-exact-zero" and (
                        alpha_map[index * 3] != 255 or applicability[index * 3] != 3 or
                        b2_report["counts"]["measured_alpha_pixels"] < 2):
                    raise AssertionError("B2 did not emit measured exact-zero alpha provenance")
                if state == "outside-scope" and applicability[index * 3] != 0:
                    raise AssertionError("B2 outside-scope pixel unexpectedly became applicable")
                if state == "alpha-applicable-color-not-applicable" and applicability[index * 3] != 3:
                    raise AssertionError("B2 did not emit alpha-applicable/color-N/A state")
                _, b2_layer = decode_filter0((root / "out/extract/layer.png").read_bytes())[:2]
                b2_alpha_code = int.from_bytes(
                    b2_layer[(index * 4 + 3) * (depth // 8):(index * 4 + 4) * (depth // 8)], "big")
                b2_pixel_state = {"alpha_provenance": alpha_map[index * 3],
                                  "applicability": applicability[index * 3],
                                  "uncertainty": uncertainty[index * 3], "alpha_code": b2_alpha_code}
                b3_request = _build_repair(root, case, object_map_ref)
                b3_envelope = _run(root, b3_request, "b3-" + label, output / "logs")
                checked = _check_state(root, case, b3_envelope)
                b2_output_hashes = {record["path"]: record["sha256"]
                                    for record in b2_report["outputs"]}
                input_hashes = {path.relative_to(root).as_posix(): _sha(path.read_bytes())
                                for path in sorted((root / "inputs").rglob("*")) if path.is_file()}
                rows.append({"case": label, "state": state, "depth": depth, "space": space,
                             "b2_cli_status": b2_envelope["status"],
                             "b2_selected_pixel_state": b2_pixel_state,
                             "b2_report_sha256": _sha((root / "out/extract/report.json").read_bytes()),
                             "b2_output_hashes": b2_output_hashes,
                             "input_hashes": input_hashes,
                             **checked})
                _json_write(output / "supplement-ledger.json",
                            {"schema": "ios-icon-studio-s2-b3-f1-supplement-ledger-1.0",
                             "status": "running", "case_count": len(rows), "cases": rows})
    if len(rows) != 16:
        raise AssertionError("B2-to-B3 fixed supplement denominator mismatch")
    result = {"schema": "ios-icon-studio-s2-b3-f1-supplement-ledger-1.0",
              "status": "passed", "case_count": len(rows), "cases": rows,
              "randomized_cases": False, "held_out_access": False,
              "review_only": True}
    _json_write(output / "supplement-ledger.json", result)
    return result
