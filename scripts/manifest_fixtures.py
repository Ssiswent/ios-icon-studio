"""Deterministically derive small contract scenarios from the two committed manifests."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path


ROLE_FILE = {"editable-icon": "native-icon-file", "appiconset": "appiconset-file"}
GATES = {
    "concept": ["brief", "concept", "visual"],
    "production": ["brief", "source", "layer", "appearance", "conventional-png", "compile", "visual"],
    "repair": ["brief", "source", "repair", "visual"],
    "optimize": ["brief", "source", "optimization", "visual"],
    "render-only": ["brief", "source", "appearance", "visual"],
}


def digest(path: str) -> str:
    return hashlib.sha256(("SYNTHETIC FIXTURE " + path).encode()).hexdigest()


def file_record(candidate_id: str, revision: str, role: str, path: str, *, appearance: str | None = None) -> dict:
    return {
        "path": path,
        "role": role,
        "sha256": digest(path),
        "size_bytes": 2048,
        "candidate_id": candidate_id,
        "appearance": appearance,
        "facts": None,
        "provenance": {
            "source_revision_ids": [revision],
            "derivation": "Synthetic contract fixture; no artifact bytes exist",
        },
    }


def evidence(path: str, candidate_id: str | None = None) -> dict:
    return {"path": path, "candidate_id": candidate_id}


def expected_gates(mode: str, roles: set[str], authorized: bool) -> list[str]:
    if mode == "concept":
        gates = ["brief", "concept", "visual"]
    elif mode == "production":
        if authorized and roles.issubset({"source-original", "validation-record"}):
            gates = ["brief", "source"]
        else:
            gates = ["brief", "source", "visual"]
            if {"editable-icon", "appiconset"} & roles:
                gates.append("layer")
    elif mode == "repair":
        gates = ["brief", "source", "repair", "visual"]
    elif mode == "optimize":
        gates = ["brief", "source", "optimization", "visual"]
    else:
        gates = ["brief", "source", "appearance", "visual"]
    if "native-preview" in roles and "appearance" not in gates:
        gates.append("appearance")
    if {"editable-icon", "appiconset"} & roles:
        for gate in ("layer", "compile"):
            if gate not in gates:
                gates.append(gate)
    if "conventional-square-png" in roles and "conventional-png" not in gates:
        gates.append("conventional-png")
    return gates


def refresh_candidate(doc: dict, candidate: dict, files: list[dict], *, states: dict[str, str] | None = None) -> None:
    states = states or {}
    own = [item for item in files if item.get("candidate_id") == candidate["candidate_id"]]
    artifacts = []
    for role in candidate["requested_roles"]:
        file_role = ROLE_FILE.get(role, role)
        paths = [item["path"] for item in own if item["role"] == file_role]
        old = next((item for item in candidate["artifacts"] if item["role"] == role), {})
        omissions = old.get("omissions", [])
        if role == "native-preview":
            missing = [item["appearance"] for item in candidate["appearance_results"] if item["status"] != "rendered"]
            if candidate["appearance_request"]["resolution"] == "unresolved":
                missing = ["appearance-scope"]
            old_reasons = {item["item"]: item for item in old.get("omissions", [])}
            omissions = [old_reasons.get(name, {"item": name, "reason": "Requested appearance has no successful output"}) for name in missing]
        status = "complete" if paths and not omissions else "partial" if paths else "missing"
        artifacts.append({"role": role, "status": status, "paths": paths, "omissions": omissions})
    candidate["artifacts"] = artifacts

    candidate["checks"] = []
    role_for_gate = {
        "source": "source-original",
        "layer": "native-icon-file",
        "appearance": "native-preview",
        "conventional-png": "conventional-square-png",
        "compile": "native-icon-file",
        "concept": "concept-art",
        "repair": "repair-output",
        "optimization": "optimized-output",
    }
    for gate in expected_gates(doc["delivery_mode"], set(candidate["requested_roles"]), doc["role_scope"]["basis"] == "authorized-subset"):
        status = states.get(gate, "passed")
        matching = [item for item in own if item["role"] == role_for_gate.get(gate)] if gate in role_for_gate else []
        if gate == "visual" and not matching:
            matching = [item for item in own if item["role"] in {
                "concept-art", "native-preview", "conventional-square-png", "repair-output", "optimized-output",
            }]
        refs = [evidence(item["path"], candidate["candidate_id"]) for item in matching]
        if status == "passed":
            refs.append(evidence("quality-report.md"))
        elif gate == "appearance" and matching:
            refs.append(evidence("quality-report.md"))
        candidate["checks"].append({
            "id": candidate["candidate_id"] + "-" + gate,
            "scope": "candidate",
            "candidate_ids": [],
            "gate": gate,
            "status": status,
            "evidence": refs if status in {"passed", "failed"} else [],
            "limitations": [] if status == "passed" else ["Synthetic case; required check was not passed"],
        })


def refresh_package(doc: dict, candidate_files: list[dict]) -> dict:
    global_files = [item for item in doc["files"] if item.get("candidate_id") is None]
    doc["files"] = global_files + candidate_files
    check = next(item for item in doc["global_checks"] if item["gate"] == "package")
    check["candidate_ids"] = [item["candidate_id"] for item in doc["candidates"]]
    check["evidence"] = [evidence(item["path"]) for item in global_files]
    return doc


def set_capabilities(doc: dict, requested: list[str], supported: list[str], unavailable: list[str] | None = None) -> None:
    unavailable = unavailable or []
    doc["capabilities"] = {
        "requested": requested,
        "supported": supported,
        "unavailable": unavailable,
        "unknown": [],
    }


def set_tool(doc: dict, key: str, status: str, *, name: str | None = None, appearances: list[str] | None = None) -> None:
    tool = doc["toolchain"][key]
    tool.update({
        "status": status,
        "name": name if status == "available" else None,
        "version": "synthetic-1" if status == "available" else None,
        "scope": "synthetic fixture only",
        "supported_appearances": appearances or [],
    })


def concept_candidate(candidate_id: str, slot: int, path: str, *, attempted: bool = True) -> tuple[dict, list[dict]]:
    revision = candidate_id + "-r1"
    owner = {
        "source_selection": {"status": "pending", "decided_at": None, "reference": None, "path": None, "sha256": None},
        "final_acceptance": {"status": "pending", "decided_at": None, "reference": None, "accepted_outputs": []},
    }
    candidate = {
        "candidate_id": candidate_id,
        "slot_index": slot,
        "label": candidate_id.replace("-", " ").title(),
        "engineering_status": "proposed-concept" if attempted else "partial",
        "attempt_status": "completed" if attempted else "unattempted",
        "attempt_reason": None if attempted else "Owner asked to stop before this candidate slot was generated.",
        "source": {
            "kind": "generated" if attempted else "unknown",
            "revision_id": revision,
            "original_path": path if attempted else None,
            "original_sha256": digest(path) if attempted else None,
            "derivation": "Synthetic separate concept image" if attempted else "No source assigned before this slot was stopped",
            "profile": {"knowledge": "unknown" if attempted else "not-applicable", "interpretation": "Synthetic; no real image bytes"},
        },
        "requested_roles": ["concept-art"],
        "appearance_request": {"mode": "explicit", "ids": [], "resolution": "resolved", "unresolved_reason": None},
        "appearance_results": [],
        "artifacts": [{
            "role": "concept-art",
            "status": "complete" if attempted else "missing",
            "paths": [path] if attempted else [],
            "omissions": [] if attempted else [{"item": "concept-art", "reason": "Candidate slot was not generated"}],
        }],
        "checks": [],
        "owner_decision": owner,
    }
    files = []
    if attempted:
        files.append(file_record(candidate_id, revision, "concept-art", path))
    return candidate, files


def concept_only(base: dict) -> dict:
    doc = copy.deepcopy(base)
    doc.update({"delivery_mode": "concept", "delivery_status": "complete", "requested_candidate_count": 2})
    doc["role_scope"] = {"basis": "mode-default", "authorization_reference": None}
    set_capabilities(doc, ["image-generation", "visual-review", "package-write"],
                     ["image-generation", "visual-review", "package-write"])
    set_tool(doc, "image_generation", "available", name="Synthetic host image tool")
    set_tool(doc, "native_assembly", "unknown")
    set_tool(doc, "native_renderer", "unknown")
    set_tool(doc, "compiler", "unknown")
    a, fa = concept_candidate("concept-orbit", 1, "concepts/concept-orbit/artwork.png")
    b, fb = concept_candidate("concept-current", 2, "concepts/concept-current/artwork.png")
    doc["candidates"] = [a, b]
    files = fa + fb
    for candidate in doc["candidates"]:
        refresh_candidate(doc, candidate, files)
    return refresh_package(doc, files)


def render_only(base: dict) -> dict:
    doc = copy.deepcopy(base)
    candidate = doc["candidates"][0]
    candidate_id = candidate["candidate_id"]
    revision = candidate["source"]["revision_id"]
    name = "VendorFutureAppearance"
    preview = next(item for item in doc["files"] if item.get("candidate_id") == candidate_id and item["role"] == "native-preview")
    new_path = "previews/" + candidate_id + "/" + name + "-1024.png"
    preview.update({"path": new_path, "sha256": digest(new_path), "appearance": name})
    doc["files"] = [item for item in doc["files"] if item.get("candidate_id") is None or item is preview]
    candidate.update({
        "engineering_status": "scoped-delivery-complete",
        "attempt_status": "completed", "attempt_reason": None,
        "source": {
            "kind": "existing-icon", "revision_id": revision,
            "original_path": "inputs/existing.icon/icon.json", "original_sha256": digest("inputs/existing.icon/icon.json"),
            "derivation": "Existing icon project supplied as the render input",
            "profile": {"knowledge": "known", "interpretation": "Synthetic project metadata"},
        },
        "requested_roles": ["native-preview"],
        "appearance_request": {"mode": "explicit", "ids": [name], "resolution": "resolved", "unresolved_reason": None},
        "appearance_results": [{"appearance": name, "status": "rendered", "output_path": new_path, "reason": None}],
        "owner_decision": {
            "source_selection": {"status": "selected", "decided_at": "2026-11-27", "reference": "Synthetic selected source",
                                 "path": "inputs/existing.icon/icon.json", "sha256": digest("inputs/existing.icon/icon.json")},
            "final_acceptance": {"status": "pending", "decided_at": None, "reference": None, "accepted_outputs": []},
        },
    })
    doc["delivery_mode"] = "render-only"
    doc["delivery_status"] = "complete"
    doc["role_scope"] = {"basis": "mode-default", "authorization_reference": None}
    set_capabilities(doc, ["native-render", "visual-review", "package-write"],
                     ["native-render", "visual-review", "package-write"])
    set_tool(doc, "native_renderer", "available", name="Synthetic renderer", appearances=[name])
    set_tool(doc, "native_assembly", "unknown")
    set_tool(doc, "compiler", "unknown")
    set_tool(doc, "image_generation", "unknown")
    refresh_candidate(doc, candidate, [preview])
    return refresh_package(doc, [preview])


def repair_scoped(base: dict) -> dict:
    doc = copy.deepcopy(base)
    candidate = doc["candidates"][0]
    candidate_id = candidate["candidate_id"]
    revision = candidate["source"]["revision_id"]
    files = [item for item in doc["files"] if item.get("candidate_id") == candidate_id and item["role"] in {"source-original", "validation-record"}]
    source_file = next(item for item in files if item["role"] == "source-original")
    repair_path = "icons/" + candidate_id + "/repair/repaired.png"
    files.append(file_record(candidate_id, revision, "repair-output", repair_path))
    candidate.update({
        "engineering_status": "targeted-repair",
        "requested_roles": ["source-original", "repair-output", "validation-record"],
        "appearance_request": {"mode": "explicit", "ids": [], "resolution": "resolved", "unresolved_reason": None},
        "appearance_results": [],
        "owner_decision": {
            "source_selection": {"status": "selected", "decided_at": "2026-11-27", "reference": "Synthetic exact source selection",
                                 "path": source_file["path"], "sha256": source_file["sha256"]},
            "final_acceptance": {"status": "pending", "decided_at": None, "reference": None, "accepted_outputs": []},
        },
    })
    doc["delivery_mode"] = "repair"
    doc["delivery_status"] = "complete"
    doc["role_scope"] = {"basis": "authorized-subset", "authorization_reference": "Synthetic targeted repair request"}
    set_capabilities(doc, ["package-write", "visual-review"], ["package-write", "visual-review"])
    for key in ("native_assembly", "native_renderer", "compiler", "image_generation"):
        set_tool(doc, key, "unknown")
    refresh_candidate(doc, candidate, files)
    return refresh_package(doc, files)


def source_art_only(base: dict) -> dict:
    doc = copy.deepcopy(base)
    candidate = doc["candidates"][0]
    candidate_id = candidate["candidate_id"]
    files = [item for item in doc["files"] if item.get("candidate_id") == candidate_id and item["role"] in {"source-original", "validation-record"}]
    candidate.update({
        "engineering_status": "source-art-only",
        "requested_roles": ["source-original", "validation-record"],
        "appearance_request": {"mode": "explicit", "ids": [], "resolution": "resolved", "unresolved_reason": None},
        "appearance_results": [],
    })
    doc["delivery_mode"] = "production"
    doc["delivery_status"] = "complete"
    doc["role_scope"] = {"basis": "authorized-subset", "authorization_reference": "Synthetic request authorizes source handoff only"}
    set_capabilities(doc, ["package-write"], ["package-write"])
    for key in ("native_assembly", "native_renderer", "compiler", "image_generation"):
        set_tool(doc, key, "unknown")
    refresh_candidate(doc, candidate, files)
    return refresh_package(doc, files)


def authorized_production_scope(base: dict, role: str, label: str) -> dict:
    doc = copy.deepcopy(base)
    candidate = doc["candidates"][0]
    candidate_id = candidate["candidate_id"]
    file_role = ROLE_FILE.get(role, role)
    files = [
        item for item in doc["files"]
        if item.get("candidate_id") == candidate_id and item["role"] == file_role
    ]
    if role == "marketing-preview":
        path = "previews/" + candidate_id + "/marketing.png"
        files = [file_record(candidate_id, candidate["source"]["revision_id"], role, path)]
    if not files:
        raise ValueError(f"authorized production fixture has no file for role {role}")

    candidate.update({
        "engineering_status": "engineering-validated-import-ready" if role in {"editable-icon", "appiconset", "conventional-square-png"} else "scoped-delivery-complete",
        "requested_roles": [role],
        "appearance_request": {"mode": "explicit", "ids": [], "resolution": "resolved", "unresolved_reason": None},
        "appearance_results": [],
    })
    doc["delivery_mode"] = "production"
    doc["delivery_status"] = "complete"
    doc["role_scope"] = {"basis": "authorized-subset", "authorization_reference": f"Synthetic {label} request"}
    requested = ["package-write", "visual-review"]
    supported = list(requested)
    if role == "conventional-square-png":
        requested.append("conventional-png-export")
        supported.append("conventional-png-export")
    elif role == "editable-icon":
        requested.extend(["native-assembly", "catalog-compile"])
        supported.extend(["native-assembly", "catalog-compile"])
    set_capabilities(doc, requested, supported)
    for key in ("native_assembly", "native_renderer", "compiler", "image_generation"):
        set_tool(doc, key, "unknown")
    if role == "editable-icon":
        set_tool(doc, "native_assembly", "available", name="Synthetic assembler")
        set_tool(doc, "compiler", "available", name="Synthetic compiler")
    refresh_candidate(doc, candidate, files)
    return refresh_package(doc, files)


def conventional_png_only(base: dict) -> dict:
    return authorized_production_scope(base, "conventional-square-png", "conventional PNG only")


def native_project_only(base: dict) -> dict:
    return authorized_production_scope(base, "editable-icon", "native project only")


def authorized_preview_only(base: dict) -> dict:
    return authorized_production_scope(base, "marketing-preview", "marketing preview only")


def one_appearance_missing(base: dict) -> dict:
    doc = copy.deepcopy(base)
    candidate = doc["candidates"][0]
    failed = candidate["appearance_request"]["ids"][-1]
    result = next(item for item in candidate["appearance_results"] if item["appearance"] == failed)
    old_path = result["output_path"]
    result.update({"status": "failed", "output_path": None, "reason": "Synthetic renderer failure for this requested appearance"})
    files = [item for item in doc["files"] if item.get("candidate_id") == candidate["candidate_id"] and item["path"] != old_path]
    candidate["engineering_status"] = "partial"
    doc["delivery_status"] = "partial"
    refresh_candidate(doc, candidate, files, states={"appearance": "failed"})
    return refresh_package(doc, files)


def native_needs_review(base: dict) -> dict:
    doc = one_appearance_missing(base)
    candidate = doc["candidates"][0]
    candidate["engineering_status"] = "native-candidate-needs-review"
    visual = next(item for item in candidate["checks"] if item["gate"] == "visual")
    visual.update({"status": "not-run", "evidence": [], "limitations": ["Synthetic case; agent visual review was not performed"]})
    return doc


def all_supported_unresolved(base: dict) -> dict:
    doc = copy.deepcopy(base)
    candidate = doc["candidates"][0]
    candidate["appearance_request"] = {
        "mode": "all-supported", "ids": [], "resolution": "unresolved",
        "unresolved_reason": "Renderer unavailable; the target-supported appearance set cannot be enumerated",
    }
    candidate["appearance_results"] = []
    preview = next(item for item in candidate["artifacts"] if item["role"] == "native-preview")
    preview["omissions"] = [{
        "item": "appearance-scope",
        "reason": "The all-supported request remains unresolved without renderer discovery",
    }]
    return doc


def mixed_candidates(base: dict) -> dict:
    doc = concept_only(base)
    first = doc["candidates"][0]
    second, _ = concept_candidate("concept-unattempted", 2, "concepts/not-created.png", attempted=False)
    doc["candidates"] = [first, second]
    doc["requested_candidate_count"] = 2
    doc["delivery_status"] = "partial"
    refresh_candidate(doc, second, doc["files"], states={"concept": "not-run", "visual": "not-run"})
    return refresh_package(doc, [item for item in doc["files"] if item.get("candidate_id") == first["candidate_id"]])


TRANSFORMS = {
    "concept-two-candidates": concept_only,
    "render-only-custom-appearance": render_only,
    "conventional-png-only": conventional_png_only,
    "native-project-only": native_project_only,
    "authorized-preview-only": authorized_preview_only,
    "repair-authorized-subset": repair_scoped,
    "authorized-source-only": source_art_only,
    "one-of-six-failed": one_appearance_missing,
    "native-visual-review-pending": native_needs_review,
    "all-supported-unresolved": all_supported_unresolved,
    "mixed-two-candidate": mixed_candidates,
}


def build_fixtures(matrix: dict, root: Path) -> dict[str, dict]:
    fixtures: dict[str, dict] = {}
    for item in matrix["positive_fixtures"]:
        source = (root / item["source"]).resolve()
        if not source.is_relative_to(root.resolve()):
            raise ValueError(f"fixture source escapes repository: {item['source']}")
        doc = json.loads(source.read_text(encoding="utf-8"))
        transform = item.get("transform")
        if transform:
            try:
                doc = TRANSFORMS[transform](doc)
            except KeyError as exc:
                raise ValueError(f"unknown manifest fixture transform: {transform}") from exc
        fixtures[item["id"]] = doc
    return fixtures
