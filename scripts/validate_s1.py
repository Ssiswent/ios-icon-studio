#!/usr/bin/env python3
"""Offline structural and cross-field checks for the S1 Skill contracts."""

from __future__ import annotations

import copy
import datetime as dt
import json
import re
import shutil
import sys
import tempfile
import unicodedata
from pathlib import Path, PurePosixPath

from manifest_fixtures import build_fixtures

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "ios-icon-studio" / "scripts" / "icon_studio"))
from manifest_contract import check_manifest
SKILL = ROOT / "skills" / "ios-icon-studio"
SCHEMA = SKILL / "references" / "manifest-v1.schema.json"
EVALS = ROOT / "evals" / "ios-icon-studio-s1.json"
CONTRACT_CASES = ROOT / "evals" / "manifest-contract-cases.json"
REQUIRED_CATEGORIES = {
    "media-archive", "finance-expense", "fitness", "weather",
    "pet-care", "developer-tools",
}
GLOBAL_ROLES = {"readme", "gallery", "quality-report"}
IMPORTABLE_ROLES = {"editable-icon", "appiconset", "conventional-square-png"}
GATE_CAPABILITY = {
    "appearance": "native-render",
    "layer": "native-assembly",
    "compile": "catalog-compile",
    "conventional-png": "conventional-png-export",
}
def fail(message: str) -> None:
    raise ValueError(message)




def apply_mutation(doc: dict, mutation: str) -> dict:
    d = copy.deepcopy(doc)
    candidate = d["candidates"][0]
    if mutation == "candidate_count_minus_one":
        d["requested_candidate_count"] -= 1
    elif mutation == "mark_unattempted_candidate_ready":
        d["candidates"][1]["engineering_status"] = "engineering-validated-import-ready"
    elif mutation == "remove_required_appearance_gate":
        candidate["checks"] = [c for c in candidate["checks"] if c["gate"] != "appearance"]
    elif mutation == "duplicate_appearance_gate_with_pass":
        original = next(c for c in candidate["checks"] if c["gate"] == "appearance")
        duplicate = copy.deepcopy(original)
        duplicate["id"] += "-contradictory"
        duplicate["status"] = "passed"
        duplicate["limitations"] = []
        candidate["checks"].append(duplicate)
    elif mutation == "duplicate_check_id":
        candidate["checks"].append(copy.deepcopy(candidate["checks"][0]))
    elif mutation in {"owner_acceptance_invalid_date", "owner_acceptance_missing_reference", "owner_acceptance_wrong_hash"}:
        file = next(f for f in d["files"] if f.get("candidate_id") == candidate["candidate_id"])
        acceptance = candidate["owner_decision"]["final_acceptance"]
        acceptance.update({"status": "accepted", "decided_at": "2026-11-27", "reference": "synthetic decision", "accepted_outputs": [{"path": file["path"], "sha256": file["sha256"]}]})
        if mutation == "owner_acceptance_invalid_date":
            acceptance["decided_at"] = "not-a-date"
        elif mutation == "owner_acceptance_missing_reference":
            acceptance["reference"] = ""
        else:
            acceptance["accepted_outputs"][0]["sha256"] = "0" * 64
    elif mutation == "acceptance_without_accepted_output":
        source = candidate["source"]
        candidate["owner_decision"]["source_selection"] = {
            "status": "selected", "decided_at": "2026-11-27", "reference": "synthetic selection",
            "path": source["original_path"], "sha256": source["original_sha256"],
        }
        candidate["owner_decision"]["final_acceptance"] = {
            "status": "accepted", "decided_at": "2026-11-27", "reference": "selection is not acceptance",
            "accepted_outputs": [],
        }
    elif mutation == "source_selection_wrong_hash":
        source = candidate["source"]
        candidate["owner_decision"]["source_selection"] = {
            "status": "selected", "decided_at": "2026-11-27", "reference": "synthetic selection",
            "path": source["original_path"], "sha256": "0" * 64,
        }
    elif mutation == "dangling_package_evidence":
        d["global_checks"][0]["evidence"].append({"path": "missing/evidence.json", "candidate_id": None})
    elif mutation == "duplicate_global_check_id":
        d["global_checks"][0]["id"] = candidate["checks"][0]["id"]
    elif mutation == "drive_path":
        next(f for f in d["files"] if f.get("candidate_id") is not None)["path"] = "C:/outside.png"
    elif mutation == "manifest_self_entry":
        d["files"].append({
            "path": "manifest.json", "role": "quality-report", "sha256": "a" * 64,
            "size_bytes": 1, "candidate_id": None, "appearance": None, "facts": None,
            "provenance": {"source_revision_ids": [], "derivation": "synthetic"},
        })
    elif mutation == "manifest_descendant_path":
        next(f for f in d["files"] if f["path"] == "README.md")["path"] = "MANIFEST.JSON/child.txt"
    elif mutation == "prefix_conflict":
        d["files"].append({
            "path": "README.md/child.txt", "role": "quality-report", "sha256": "b" * 64,
            "size_bytes": 1, "candidate_id": None, "appearance": None, "facts": None,
            "provenance": {"source_revision_ids": [], "derivation": "synthetic"},
        })
    elif mutation == "case_collision":
        clone = copy.deepcopy(next(f for f in d["files"] if f["path"] == "README.md"))
        clone["path"] = "readme.md"
        d["files"].append(clone)
    elif mutation == "orphan_candidate_file":
        clone = copy.deepcopy(next(f for f in d["files"] if f.get("candidate_id") is not None))
        clone["path"] = "icons/orphan.png"
        d["files"].append(clone)
    elif mutation == "remove_provenance":
        del next(f for f in d["files"] if f.get("candidate_id") is not None)["provenance"]
    elif mutation == "remove_png_profile_interpretation":
        next(f for f in d["files"] if f["role"] == "conventional-square-png")["facts"].pop("profile_interpretation")
    elif mutation == "png_alpha_true":
        next(f for f in d["files"] if f["role"] == "conventional-square-png")["facts"]["alpha_channel"] = True
    elif mutation == "remove_derivation":
        next(f for f in d["files"] if f.get("candidate_id") is not None)["provenance"].pop("derivation")
    elif mutation == "remove_artifact_file_link":
        candidate["artifacts"][0]["paths"] = []
        candidate["artifacts"][0]["status"] = "missing"
        candidate["artifacts"][0]["omissions"] = [{"item": "source-original", "reason": "synthetic mutation"}]
    elif mutation == "source_original_identity_missing":
        candidate["source"]["original_path"] = None
        candidate["source"]["original_sha256"] = None
    elif mutation == "source_original_identity_wrong_role":
        source_file = next(f for f in d["files"] if f.get("candidate_id") == candidate["candidate_id"] and f["role"] == "native-preview")
        candidate["source"]["original_path"] = source_file["path"]
        candidate["source"]["original_sha256"] = source_file["sha256"]
    elif mutation == "render_only_marked_import_ready":
        candidate["engineering_status"] = "engineering-validated-import-ready"
    elif mutation == "appearance_passed_without_renderer":
        check = next(item for item in candidate["checks"] if item["gate"] == "appearance")
        check.update({"status": "passed", "evidence": [{"path": "quality-report.md", "candidate_id": None}], "limitations": []})
    elif mutation in {
        "layer_passed_without_assembly",
        "compile_passed_without_compiler",
        "png_passed_without_export",
    }:
        capability, tool_key = {
            "layer_passed_without_assembly": ("native-assembly", "native_assembly"),
            "compile_passed_without_compiler": ("catalog-compile", "compiler"),
            "png_passed_without_export": ("conventional-png-export", None),
        }[mutation]
        d["capabilities"]["supported"].remove(capability)
        d["capabilities"]["unavailable"].append(capability)
        if tool_key:
            d["toolchain"][tool_key].update({"status": "unavailable", "name": None, "version": None})
    elif mutation == "claim_empty_all_supported_resolved":
        candidate["appearance_request"].update({"resolution": "resolved", "unresolved_reason": None})
    elif mutation == "mark_appearance_failed_but_keep_file":
        result = next(x for x in candidate["appearance_results"] if x["status"] == "rendered")
        result["status"] = "failed"
        result["reason"] = "Synthetic failed-render mutation"
        result["output_path"] = None
    elif mutation == "wrong_candidate_evidence_owner":
        candidate["checks"][0]["evidence"][0]["candidate_id"] = "candidate-two"
    elif mutation == "add_nonrequired_not_run_check":
        candidate["checks"].append({
            "id": candidate["candidate_id"] + "-unrequested-repair-gate",
            "scope": "candidate", "candidate_ids": [], "gate": "repair", "status": "not-run",
            "evidence": [], "limitations": ["This optional gate was recorded but not run"],
        })
    elif mutation == "accept_exact_output_hash":
        file = next(f for f in d["files"] if f.get("candidate_id") == candidate["candidate_id"] and f["role"] != "validation-record")
        candidate["owner_decision"]["final_acceptance"] = {
            "status": "accepted", "decided_at": "2026-11-27", "reference": "synthetic exact-byte acceptance",
            "accepted_outputs": [{"path": file["path"], "sha256": file["sha256"]}],
        }
    elif mutation == "reject_output_without_acceptance":
        candidate["owner_decision"]["final_acceptance"] = {
            "status": "rejected", "decided_at": "2026-11-27", "reference": "synthetic rejection",
            "accepted_outputs": [],
        }
    else:
        fail(f"unknown test mutation: {mutation}")
    return d


def expect_rejected(doc: dict, label: str) -> None:
    try:
        check_manifest(doc)
    except (KeyError, TypeError, ValueError):
        return
    fail(f"negative contract case was accepted: {label}")


def check_skill_references(skill_root: Path) -> int:
    root = skill_root.resolve()
    link_count = 0
    for markdown in root.rglob("*.md"):
        content = markdown.read_text(encoding="utf-8")
        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", content):
            if target.startswith(("https://", "http://", "#", "mailto:")):
                continue
            relative = target.split("#", 1)[0].split("?", 1)[0]
            if not relative:
                continue
            resolved = (markdown.parent / relative).resolve()
            if not resolved.is_relative_to(root):
                fail(f"Skill reference escapes its distributable root: {markdown.name} -> {target}")
            if not resolved.is_file():
                fail(f"broken local Skill reference: {markdown.name} -> {target}")
            link_count += 1
    return link_count


def main() -> int:
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    skill_lines = len(skill_text.splitlines())
    if skill_lines >= 500:
        fail(f"SKILL.md must remain below 500 lines; found {skill_lines}")
    if "/Users/" in "\n".join(path.read_text(encoding="utf-8") for path in SKILL.rglob("*.md")):
        fail("portable Skill references contain a local absolute user path")
    link_count = check_skill_references(SKILL)
    with tempfile.TemporaryDirectory(prefix="ios-icon-studio-skill-") as temporary:
        isolated_skill = Path(temporary) / SKILL.name
        shutil.copytree(SKILL, isolated_skill)
        isolated_link_count = check_skill_references(isolated_skill)
        if isolated_link_count != link_count:
            fail("isolated Skill reference check visited a different link set")

    suite = json.loads(EVALS.read_text(encoding="utf-8"))
    cases = suite.get("cases", [])
    ids = [case.get("id") for case in cases]
    if len(cases) < 18 or len(ids) != len(set(ids)):
        fail("evaluation suite needs at least 18 cases with unique IDs")
    if not REQUIRED_CATEGORIES.issubset({case.get("category") for case in cases}):
        fail("evaluation suite omits one or more unrelated app categories")
    required_case_fields = {"id", "category", "request", "capabilities", "expected_route", "references", "critical_decisions", "forbidden", "pass_criteria", "visual_expectations"}
    for case in cases:
        if not required_case_fields.issubset(case):
            fail(f"evaluation case lacks required fields: {case.get('id')}")
        for reference in case["references"]:
            if not (SKILL / reference).is_file():
                fail(f"evaluation case points to missing Skill reference: {case['id']} -> {reference}")

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    if schema.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
        fail("manifest schema must declare JSON Schema 2020-12")
    matrix = json.loads(CONTRACT_CASES.read_text(encoding="utf-8"))
    positives = matrix.get("positive_fixtures", [])
    negatives = matrix.get("negative_mutations", [])
    if len(positives) < 7 or len(negatives) < 18:
        fail("contract matrix lacks required positive or negative coverage")
    loaded = build_fixtures(matrix, ROOT)
    if set(loaded) != {item["id"] for item in positives}:
        fail("positive fixture builder did not produce every committed case")
    for item in positives:
        doc = loaded[item["id"]]
        check_manifest(doc)
    for case in negatives:
        base = loaded.get(case["fixture"])
        if base is None:
            fail(f"negative case references unknown fixture: {case['fixture']}")
        expect_rejected(apply_mutation(base, case["mutation"]), case["id"])

    positive_mutations = matrix.get("positive_mutations", [])
    for case in positive_mutations:
        base = loaded.get(case["fixture"])
        if base is None:
            fail(f"positive mutation references unknown fixture: {case['fixture']}")
        check_manifest(apply_mutation(base, case["mutation"]))

    # Positive mutation proves exact owner acceptance is valid and independent of selection.
    accepted = copy.deepcopy(loaded["full-production"])
    accepted_candidate = accepted["candidates"][0]
    accepted_file = next(f for f in accepted["files"] if f.get("candidate_id") == accepted_candidate["candidate_id"] and f["role"] == "native-preview")
    accepted_candidate["owner_decision"]["final_acceptance"] = {
        "status": "accepted", "decided_at": "2026-11-27", "reference": "synthetic exact-byte acceptance",
        "accepted_outputs": [{"path": accepted_file["path"], "sha256": accepted_file["sha256"]}],
    }
    check_manifest(accepted)

    print(f"S1 static/cross-field validation: PASS; Skill lines={skill_lines}; local links={link_count}")
    print(f"Isolated portable Skill references: PASS; scratch copy contains only the canonical Skill; checked={isolated_link_count}")
    print(f"Offline design suite: PASS; cases={len(cases)}; six unrelated app categories covered")
    print(f"Manifest fixtures: PASS; {len(positives)} positive scopes including no-backend, partial appearance and mixed candidates")
    print(f"Contract mutations: PASS; negative={len(negatives)} rejected; positive decision mutations={len(positive_mutations)} accepted")
    print("Checks validate metadata only; no image bytes, archives, native outputs, providers, or production tools were inspected.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        print(f"S1 static/cross-field validation: FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
