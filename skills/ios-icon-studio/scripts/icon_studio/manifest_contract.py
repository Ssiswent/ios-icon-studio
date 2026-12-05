"""Canonical S1 manifest semantics shipped with the portable Skill."""

from __future__ import annotations

import datetime as dt
import re
import unicodedata

GLOBAL_ROLES = {"readme", "gallery", "quality-report"}
IMPORTABLE_ROLES = {"editable-icon", "appiconset", "conventional-square-png"}
GATE_CAPABILITY = {
    "appearance": "native-render",
    "layer": "native-assembly",
    "compile": "catalog-compile",
    "conventional-png": "conventional-png-export",
}

ROLE_FILE_KIND = {
    "editable-icon": "native-icon-file",
    "appiconset": "appiconset-file",
}
CANDIDATE_ROLES = {
    "concept-art", "source-original", "native-icon-file", "native-preview",
    "conventional-square-png", "validation-record", "appiconset-file",
    "marketing-preview", "app-thumbnail", "repair-output", "optimized-output",
}
DEFAULT_ROLES = {
    "concept": {"concept-art"},
    "production": {
        "source-original", "editable-icon", "native-preview",
        "conventional-square-png", "validation-record",
    },
    "repair": {"source-original", "repair-output", "validation-record"},
    "optimize": {"source-original", "optimized-output", "validation-record"},
    "render-only": {"native-preview"},
}
CAPABILITY_TOOL = {
    "native-assembly": "native_assembly",
    "native-render": "native_renderer",
    "catalog-compile": "compiler",
    "image-generation": "image_generation",
}
HEX64 = re.compile(r"^[a-f0-9]{64}$")
DRIVE = re.compile(r"^[A-Za-z]:")


def fail(message: str) -> None:
    raise ValueError(message)


def safe_path(value: str) -> bool:
    if not isinstance(value, str) or not value or value != unicodedata.normalize("NFC", value):
        return False
    if DRIVE.match(value) or value.startswith("/") or "\\" in value:
        return False
    if any(unicodedata.category(char).startswith("C") for char in value):
        return False
    if any(char in value for char in ':<>\"|?*'):
        return False
    parts = value.split("/")
    if any(part in {"", ".", ".."} or part.endswith((".", " ")) for part in parts):
        return False
    folded = value.casefold()
    if folded == "manifest.json" or folded.startswith("manifest.json/"):
        return False
    if any(part.split(".", 1)[0].upper() in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    } for part in parts):
        return False
    return True


def check_date(value: str, field: str) -> None:
    if not isinstance(value, str):
        fail(f"{field} must be an ISO date")
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        fail(f"{field} must be an ISO date")


def require_text(value: object, field: str) -> None:
    if not isinstance(value, str) or not value.strip():
        fail(f"{field} must be a nonempty string")


def required_gates(doc: dict, candidate: dict) -> set[str]:
    mode = doc["delivery_mode"]
    roles = set(candidate["requested_roles"])
    subset = doc["role_scope"]["basis"] == "authorized-subset"
    if mode == "concept":
        gates = {"brief", "concept", "visual"}
    elif mode == "production":
        if subset and roles.issubset({"source-original", "validation-record"}):
            gates = {"brief", "source"}
        else:
            gates = {"brief", "source", "visual"}
            if {"editable-icon", "appiconset"} & roles:
                gates.add("layer")
    elif mode == "repair":
        gates = {"brief", "source", "repair", "visual"}
    elif mode == "optimize":
        gates = {"brief", "source", "optimization", "visual"}
    else:
        gates = {"brief", "source", "appearance", "visual"}

    if "native-preview" in roles:
        gates.add("appearance")
    if {"editable-icon", "appiconset"} & roles:
        gates.update({"layer", "compile"})
    if "conventional-square-png" in roles:
        gates.add("conventional-png")
    return gates


def expected_engineering_status(doc: dict, candidate: dict, all_files: list[dict]) -> str:
    role_records = {item["role"]: item for item in candidate["artifacts"]}
    gates = {item["gate"]: item["status"] for item in candidate["checks"]}
    complete = (
        candidate["attempt_status"] == "completed"
        and all(role_records[role]["status"] == "complete" for role in candidate["requested_roles"])
        and required_gates(doc, candidate).issubset(gates)
        and all(gates.get(gate) == "passed" for gate in required_gates(doc, candidate))
        and not any(status in {"failed", "not-run"} for status in gates.values())
    )
    if complete:
        if doc["delivery_mode"] == "concept":
            return "proposed-concept"
        if (
            doc["delivery_mode"] == "production"
            and doc["role_scope"]["basis"] == "authorized-subset"
            and set(candidate["requested_roles"]).issubset({"source-original", "validation-record"})
        ):
            return "source-art-only"
        if doc["delivery_mode"] == "repair":
            return "targeted-repair"
        if set(candidate["requested_roles"]) & IMPORTABLE_ROLES:
            return "engineering-validated-import-ready"
        return "scoped-delivery-complete"

    rendered = any(
        item["candidate_id"] == candidate["candidate_id"] and item["role"] == "native-preview"
        for item in all_files
    )
    if rendered and gates.get("visual") != "passed":
        return "native-candidate-needs-review"
    requested = set(doc["capabilities"]["requested"])
    unavailable = set(doc["capabilities"]["unavailable"]) | set(doc["capabilities"]["unknown"])
    if candidate["attempt_status"] == "unattempted" and requested & unavailable:
        return "blocked/tool-unavailable"
    return "partial"


def check_manifest(doc: dict) -> None:
    if doc.get("contract_version") != "1.0":
        fail("unsupported manifest contract version")
    if not isinstance(doc.get("example_only"), bool):
        fail("example_only must be explicit for both examples and real deliveries")
    if doc.get("role_scope", {}).get("basis") == "authorized-subset":
        require_text(doc["role_scope"].get("authorization_reference"), "role_scope.authorization_reference")
    elif doc.get("role_scope", {}).get("basis") == "mode-default":
        if doc["role_scope"].get("authorization_reference") is not None:
            fail("mode-default scope cannot carry an authorization reference")
    else:
        fail("unknown role-scope basis")

    candidates = doc.get("candidates", [])
    requested_count = doc.get("requested_candidate_count")
    if not isinstance(requested_count, int) or isinstance(requested_count, bool) or requested_count < 1:
        fail("requested_candidate_count must be a positive integer")
    if len(candidates) != requested_count:
        fail("candidate slots do not preserve requested_candidate_count")
    ids = [c.get("candidate_id") for c in candidates]
    slots = [c.get("slot_index") for c in candidates]
    if any(not isinstance(value, str) or not value for value in ids) or len(ids) != len(set(ids)):
        fail("candidate IDs must be present and unique")
    if sorted(slots) != list(range(1, requested_count + 1)):
        fail("candidate slot indices must account for every requested slot exactly once")
    known_ids = set(ids)

    capabilities = doc.get("capabilities", {})
    requested_caps = set(capabilities.get("requested", []))
    supported_caps = set(capabilities.get("supported", []))
    unavailable_caps = set(capabilities.get("unavailable", []))
    unknown_caps = set(capabilities.get("unknown", []))
    if len(supported_caps) != len(capabilities.get("supported", [])) or len(unavailable_caps) != len(capabilities.get("unavailable", [])) or len(unknown_caps) != len(capabilities.get("unknown", [])):
        fail("capability classifications contain duplicates")
    if supported_caps & unavailable_caps or supported_caps & unknown_caps or unavailable_caps & unknown_caps:
        fail("capability classifications must be disjoint")
    if supported_caps | unavailable_caps | unknown_caps != requested_caps:
        fail("every requested capability must be classified exactly once")
    for capability, tool_key in CAPABILITY_TOOL.items():
        if capability not in requested_caps:
            continue
        expected = "available" if capability in supported_caps else "unavailable" if capability in unavailable_caps else "unknown"
        if doc["toolchain"][tool_key]["status"] != expected:
            fail(f"capability/toolchain status mismatch for {capability}")

    renderer = doc["toolchain"]["native_renderer"]
    supported_appearances = renderer.get("supported_appearances", [])
    if len(supported_appearances) != len(set(supported_appearances)):
        fail("renderer supported appearance names must be unique")
    if renderer["status"] != "available" and supported_appearances:
        fail("unavailable or unknown renderer cannot claim supported appearances")

    files = doc.get("files", [])
    by_path: dict[str, dict] = {}
    folded_paths: dict[str, str] = {}
    path_keys: list[tuple[str, str]] = []
    for item in files:
        path = item.get("path")
        if not safe_path(path):
            fail(f"unsafe or non-portable package path: {path!r}")
        folded = path.casefold()
        if folded in folded_paths:
            fail(f"case-fold path collision: {folded_paths[folded]} and {path}")
        folded_paths[folded] = path
        by_path[path] = item
        path_keys.append((folded, path))
        if not HEX64.fullmatch(item.get("sha256", "")):
            fail(f"invalid file digest: {path}")
        size = item.get("size_bytes")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            fail(f"invalid file size: {path}")
        candidate_id = item.get("candidate_id")
        if candidate_id is None:
            if item.get("role") not in GLOBAL_ROLES:
                fail(f"candidate artifact lacks candidate ownership: {path}")
        elif candidate_id not in known_ids:
            fail(f"file references unknown candidate: {path}")
        elif item.get("role") not in CANDIDATE_ROLES:
            fail(f"candidate file has a package-only role: {path}")
        provenance = item.get("provenance", {})
        require_text(provenance.get("derivation"), f"file derivation: {path}")
        if candidate_id is not None:
            owner = next(c for c in candidates if c["candidate_id"] == candidate_id)
            revisions = provenance.get("source_revision_ids", [])
            if owner["source"]["revision_id"] not in revisions:
                fail(f"candidate file provenance omits source revision: {path}")
        role = item.get("role")
        if role == "native-preview":
            require_text(item.get("appearance"), f"native appearance label: {path}")
        elif item.get("appearance") is not None:
            fail(f"non-preview file cannot claim an appearance: {path}")
        if role == "conventional-square-png":
            facts = item.get("facts")
            if not isinstance(facts, dict):
                fail(f"conventional PNG facts are required: {path}")
            if (facts.get("width"), facts.get("height")) != (1024, 1024):
                fail(f"conventional PNG must be 1024x1024: {path}")
            if facts.get("alpha_channel") is not False or facts.get("trns_chunk") is not False:
                fail(f"conventional PNG must encode no alpha channel or tRNS: {path}")
            if facts.get("full_bleed_visual_review") is not True:
                fail(f"conventional PNG needs full-bleed visual review: {path}")
            if facts.get("color_profile") not in {"known", "assumed", "unknown"}:
                fail(f"conventional PNG profile status must be recorded: {path}")
            require_text(facts.get("profile_interpretation"), f"conventional PNG profile interpretation: {path}")

    folded_sorted = sorted(path_keys)
    for index, (folded, path) in enumerate(folded_sorted):
        for next_folded, next_path in folded_sorted[index + 1:]:
            if next_folded.startswith(folded + "/"):
                fail(f"file/directory path conflict: {path} and {next_path}")

    candidate_file_membership: dict[str, list[str]] = {candidate_id: [] for candidate_id in ids}
    for path, item in by_path.items():
        if item.get("candidate_id") is not None:
            candidate_file_membership[item["candidate_id"]].append(path)

    role_to_file = {**ROLE_FILE_KIND, **{r: r for r in CANDIDATE_ROLES if r not in ROLE_FILE_KIND}}
    check_ids: set[str] = set()
    all_check_records: list[tuple[dict, str | None]] = []
    complete_candidates: list[bool] = []
    for candidate in candidates:
        candidate_id = candidate["candidate_id"]
        requested_roles = candidate.get("requested_roles", [])
        if len(requested_roles) != len(set(requested_roles)):
            fail(f"duplicate requested role for {candidate_id}")
        if not requested_roles:
            fail(f"candidate has no requested artifact roles: {candidate_id}")
        if doc["role_scope"]["basis"] == "mode-default" and not DEFAULT_ROLES[doc["delivery_mode"]].issubset(set(requested_roles)):
            fail(f"mode-default roles were silently narrowed for {candidate_id}")
        if "native-preview" in requested_roles and "native-render" not in requested_caps:
            fail(f"native-preview request omits native-render capability: {candidate_id}")
        if "editable-icon" in requested_roles and "native-assembly" not in requested_caps:
            fail(f"editable-icon request omits native-assembly capability: {candidate_id}")
        if {"editable-icon", "appiconset"} & set(requested_roles) and "catalog-compile" not in requested_caps:
            fail(f"native catalog output request omits catalog-compile capability: {candidate_id}")
        if "conventional-square-png" in requested_roles and "conventional-png-export" not in requested_caps:
            fail(f"conventional PNG request omits its capability: {candidate_id}")

        source = candidate.get("source", {})
        require_text(source.get("revision_id"), f"source revision: {candidate_id}")
        require_text(source.get("derivation"), f"source derivation: {candidate_id}")
        source_profile = source.get("profile", {})
        if not isinstance(source_profile, dict):
            fail(f"source profile record must be an object: {candidate_id}")
        source_assumption = source_profile.get("assumption")
        if source_assumption is not None:
            if (
                not isinstance(source_assumption, dict)
                or set(source_assumption) != {"profile", "authorization_reference", "interpretation"}
                or source_assumption.get("profile") != "sRGB"
                or not isinstance(source_assumption.get("authorization_reference"), str)
                or not source_assumption["authorization_reference"].strip()
                or not isinstance(source_assumption.get("interpretation"), str)
                or not source_assumption["interpretation"].strip()
                or source_profile.get("knowledge") != "unknown"
            ):
                fail(f"source profile assumptions must be authorized sRGB derivatives with original knowledge unknown: {candidate_id}")
        source_path, source_hash = source.get("original_path"), source.get("original_sha256")
        if (source_path is None) != (source_hash is None):
            fail(f"source path and hash must be present together: {candidate_id}")
        if source_path is not None:
            if not safe_path(source_path) or not HEX64.fullmatch(source_hash or ""):
                fail(f"source path/hash pair is invalid: {candidate_id}")
            if source_path in by_path:
                sf = by_path[source_path]
                if sf.get("candidate_id") != candidate_id or sf.get("sha256") != source_hash:
                    fail(f"source path/hash does not match its candidate file: {candidate_id}")

        request = candidate.get("appearance_request", {})
        req_mode, req_ids = request.get("mode"), request.get("ids", [])
        resolution = request.get("resolution")
        reason = request.get("unresolved_reason")
        if len(req_ids) != len(set(req_ids)):
            fail(f"duplicate requested appearance: {candidate_id}")
        if req_mode == "explicit":
            if resolution != "resolved" or reason is not None:
                fail(f"explicit appearance scope must remain resolved: {candidate_id}")
        elif req_mode == "all-supported":
            if resolution == "resolved":
                if not req_ids or req_ids != supported_appearances or reason is not None:
                    fail(f"all-supported scope must preserve the discovered set: {candidate_id}")
            elif resolution == "unresolved":
                if req_ids or not reason:
                    fail(f"unresolved all-supported scope must retain its reason: {candidate_id}")
            else:
                fail(f"invalid all-supported scope resolution: {candidate_id}")
        else:
            fail(f"unknown appearance request mode: {candidate_id}")
        results = candidate.get("appearance_results", [])
        result_ids = [r.get("appearance") for r in results]
        if len(result_ids) != len(set(result_ids)):
            fail(f"duplicate appearance result: {candidate_id}")
        if "native-preview" in requested_roles:
            if resolution == "unresolved":
                if results:
                    fail(f"unresolved appearance scope cannot claim per-appearance results: {candidate_id}")
            elif set(result_ids) != set(req_ids) or len(result_ids) != len(req_ids):
                fail(f"appearance results do not preserve requested scope: {candidate_id}")
        elif req_ids or results or req_mode == "all-supported":
            fail(f"unrequested native appearance scope was recorded: {candidate_id}")

        artifacts = candidate.get("artifacts", [])
        artifact_roles = [a.get("role") for a in artifacts]
        if len(artifact_roles) != len(set(artifact_roles)) or set(artifact_roles) != set(requested_roles):
            fail(f"requested roles and artifact records differ: {candidate_id}")
        referenced_paths: list[str] = []
        artifact_by_role = {a["role"]: a for a in artifacts}
        runtime_evidence = candidate.get("runtime_evidence")
        if runtime_evidence is not None:
            if not isinstance(runtime_evidence, dict):
                fail(f"candidate runtime evidence must be a path reference or inline record: {candidate_id}")
            if set(runtime_evidence) == {"path", "sha256"}:
                evidence_path, evidence_hash = runtime_evidence.get("path"), runtime_evidence.get("sha256")
                evidence_file = by_path.get(evidence_path) if isinstance(evidence_path, str) else None
                validation_artifact = artifact_by_role.get("validation-record")
                if (
                    "validation-record" not in requested_roles
                    or not safe_path(evidence_path)
                    or not isinstance(evidence_hash, str)
                    or not HEX64.fullmatch(evidence_hash)
                    or not evidence_file
                    or evidence_file.get("candidate_id") != candidate_id
                    or evidence_file.get("role") != "validation-record"
                    or evidence_file.get("sha256") != evidence_hash
                    or not validation_artifact
                    or evidence_path not in validation_artifact.get("paths", [])
                ):
                    fail(f"candidate runtime evidence must reference its own requested validation-record bytes: {candidate_id}")
            elif set(runtime_evidence) == {"inline"}:
                inline = runtime_evidence.get("inline")
                if "validation-record" in requested_roles or not (({"editable-icon", "native-preview", "conventional-square-png", "appiconset"} | ({"repair-output", "optimized-output"} if isinstance(inline, dict) and inline.get("contract_version") == "ios-icon-studio-candidate-runtime-evidence-1.1" else set())) & set(requested_roles)):
                    fail(f"inline runtime evidence is reserved for operation scopes without a validation-record role: {candidate_id}")
                if (
                    not isinstance(inline, dict)
                    or inline.get("contract_version") not in {"ios-icon-studio-candidate-runtime-evidence-1.0", "ios-icon-studio-candidate-runtime-evidence-1.1"}
                    or inline.get("candidate_id") != candidate_id
                    or inline.get("source_revision_id") != source.get("revision_id")
                    or inline.get("evidence_origin") not in {"operation-result", "retained-accepted-record", "derived-regression-fixture"}
                    or not isinstance(inline.get("operations"), dict)
                ):
                    fail(f"inline runtime evidence does not match its candidate identity: {candidate_id}")
            else:
                fail(f"candidate runtime evidence has an unrecognized representation: {candidate_id}")
        for artifact in artifacts:
            role, status = artifact["role"], artifact["status"]
            paths, omissions = artifact.get("paths", []), artifact.get("omissions", [])
            if len(paths) != len(set(paths)):
                fail(f"duplicate artifact path: {candidate_id}/{role}")
            if status == "complete" and (not paths or omissions):
                fail(f"complete artifact needs paths and no omissions: {candidate_id}/{role}")
            if status == "partial" and (not paths or not omissions):
                fail(f"partial artifact needs present paths and explicit omissions: {candidate_id}/{role}")
            if status == "missing" and (paths or not omissions):
                fail(f"missing artifact needs reasons and no paths: {candidate_id}/{role}")
            for path in paths:
                item = by_path.get(path)
                if not item:
                    fail(f"artifact references an unlisted file: {candidate_id}/{role}/{path}")
                if item.get("candidate_id") != candidate_id or item.get("role") != role_to_file[role]:
                    fail(f"artifact path has wrong owner or file role: {candidate_id}/{role}/{path}")
                referenced_paths.append(path)
            omission_items = [o.get("item") for o in omissions]
            if len(omission_items) != len(set(omission_items)):
                fail(f"duplicate omission item: {candidate_id}/{role}")
            for omission in omissions:
                require_text(omission.get("reason"), f"omission reason: {candidate_id}/{role}")
            if role != "native-preview" and status == "partial" and not omissions:
                fail(f"partial artifact needs an omission reason: {candidate_id}/{role}")

        if len(referenced_paths) != len(set(referenced_paths)):
            fail(f"artifact file is assigned more than once: {candidate_id}")
        if set(referenced_paths) != set(candidate_file_membership[candidate_id]):
            fail(f"orphan or unaccounted candidate file: {candidate_id}")
        source_artifact = artifact_by_role.get("source-original")
        if source_artifact and source_artifact["status"] == "complete":
            if source_path is None or source_hash is None or source_path not in source_artifact["paths"]:
                fail(f"complete source-original artifact must match the candidate source identity: {candidate_id}")
            source_file = by_path[source_path]
            if (
                source_file.get("role") != "source-original"
                or source_file.get("candidate_id") != candidate_id
                or source_file.get("sha256") != source_hash
            ):
                fail(f"source identity must reference its exact source-original file: {candidate_id}")

        if "native-preview" in requested_roles:
            artifact = artifact_by_role["native-preview"]
            rendered_paths: set[str] = set()
            missing_names: set[str] = set()
            for result in results:
                appearance, state = result["appearance"], result["status"]
                path = result.get("output_path")
                if state == "rendered":
                    if path is None or path not in by_path:
                        fail(f"rendered appearance lacks an actual listed output: {candidate_id}/{appearance}")
                    item = by_path[path]
                    if item.get("candidate_id") != candidate_id or item.get("role") != "native-preview" or item.get("appearance") != appearance:
                        fail(f"rendered appearance output does not match its file record: {candidate_id}/{appearance}")
                    if appearance not in supported_appearances:
                        fail(f"successful output claims an undiscovered appearance: {appearance}")
                    rendered_paths.add(path)
                else:
                    if path is not None or not result.get("reason"):
                        fail(f"non-rendered appearance needs a reason and no output path: {candidate_id}/{appearance}")
                    if state == "unsupported" and appearance in supported_appearances:
                        fail(f"appearance is marked unsupported despite runtime support: {appearance}")
                    if state == "unavailable" and renderer["status"] == "available":
                        fail(f"appearance says renderer unavailable while renderer is available: {appearance}")
                    missing_names.add(appearance)
            if resolution == "unresolved":
                missing_names.add("appearance-scope")
            if set(artifact["paths"]) != rendered_paths:
                fail(f"native-preview artifact paths must be exactly successful outputs: {candidate_id}")
            omission_names = {o["item"] for o in artifact["omissions"]}
            if omission_names != missing_names:
                fail(f"native-preview omissions do not account for requested failures: {candidate_id}")
            expected_artifact_state = "complete" if not missing_names else "partial" if rendered_paths else "missing"
            if artifact["status"] != expected_artifact_state:
                fail(f"native-preview artifact status contradicts appearance results: {candidate_id}")

        owner = candidate.get("owner_decision", {})
        selection = owner.get("source_selection", {})
        select_state = selection.get("status")
        select_date, select_ref = selection.get("decided_at"), selection.get("reference")
        select_path, select_hash = selection.get("path"), selection.get("sha256")
        if select_state in {"selected", "rejected"}:
            check_date(select_date, f"source-selection date for {candidate_id}")
            require_text(select_ref, f"source-selection reference for {candidate_id}")
            if (select_path is None) != (select_hash is None):
                fail(f"source-selection path/hash must be a pair: {candidate_id}")
            if select_state == "selected":
                if select_path != source_path or select_hash != source_hash or source_path is None:
                    fail(f"selected source does not match candidate source provenance: {candidate_id}")
            if select_path is not None:
                if not safe_path(select_path) or not HEX64.fullmatch(select_hash or ""):
                    fail(f"source-selection path/hash is invalid: {candidate_id}")
                if select_path in by_path:
                    sf = by_path[select_path]
                    if sf.get("candidate_id") != candidate_id or sf.get("sha256") != select_hash:
                        fail(f"source-selection hash does not match the exact candidate source: {candidate_id}")
        elif select_state in {"pending", "not-required"}:
            if any(value is not None for value in (select_date, select_ref, select_path, select_hash)):
                fail(f"pending/not-required source selection cannot claim a decision: {candidate_id}")
        else:
            fail(f"unknown source-selection state: {candidate_id}")

        acceptance = owner.get("final_acceptance", {})
        accept_state = acceptance.get("status")
        accept_date, accept_ref = acceptance.get("decided_at"), acceptance.get("reference")
        accepted_outputs = acceptance.get("accepted_outputs", [])
        if accept_state in {"accepted", "rejected"}:
            check_date(accept_date, f"final-acceptance date for {candidate_id}")
            require_text(accept_ref, f"final-acceptance reference for {candidate_id}")
            if accept_state == "accepted" and not accepted_outputs:
                fail(f"accepted owner decision needs exact accepted output hashes: {candidate_id}")
            if accept_state == "rejected" and accepted_outputs:
                fail(f"rejected owner decision cannot list accepted outputs: {candidate_id}")
            seen_accepted: set[str] = set()
            for accepted in accepted_outputs:
                path = accepted.get("path")
                if not safe_path(path) or path in seen_accepted or path not in by_path:
                    fail(f"owner decision references an unsafe, duplicate or unlisted output: {candidate_id}")
                seen_accepted.add(path)
                if by_path[path].get("candidate_id") != candidate_id or by_path[path].get("sha256") != accepted.get("sha256"):
                    fail(f"owner acceptance hash does not match exact candidate bytes: {path}")
        elif accept_state in {"pending", "not-required"}:
            if accept_date is not None or accept_ref is not None or accepted_outputs:
                fail(f"pending/not-required acceptance cannot claim a decision: {candidate_id}")
        else:
            fail(f"unknown final-acceptance state: {candidate_id}")

        checks = candidate.get("checks", [])
        candidate_gates: set[str] = set()
        for item in checks:
            if item.get("scope") != "candidate" or item.get("candidate_ids"):
                fail(f"candidate check has wrong structured scope: {candidate_id}")
            if item["id"] in check_ids:
                fail(f"duplicate check ID: {item['id']}")
            check_ids.add(item["id"])
            if item["gate"] in candidate_gates:
                fail(f"multiple authoritative checks for one gate: {candidate_id}/{item['gate']}")
            candidate_gates.add(item["gate"])
            all_check_records.append((item, candidate_id))
            capability = GATE_CAPABILITY.get(item["gate"])
            if item["status"] == "passed" and capability and capability not in supported_caps:
                fail(f"operation gate cannot pass without a discovered capability: {candidate_id}/{item['gate']}")
        must_check = required_gates(doc, candidate)
        if not must_check.issubset(candidate_gates):
            fail(f"required check records are incomplete: {candidate_id}")
        complete_candidates.append(
            candidate["attempt_status"] == "completed"
            and all(artifact_by_role[r]["status"] == "complete" for r in requested_roles)
            and all(next(x for x in checks if x["gate"] == gate)["status"] == "passed" for gate in must_check)
            and not any(x["status"] in {"failed", "not-run"} for x in checks)
        )
        expected_status = expected_engineering_status(doc, candidate, files)
        if candidate.get("engineering_status") != expected_status:
            fail(f"candidate engineering status contradicts its own records: {candidate_id}")

    global_role_files = [item for item in files if item.get("candidate_id") is None]
    for role in GLOBAL_ROLES:
        matches = [item for item in global_role_files if item["role"] == role]
        if len(matches) > 1:
            fail(f"duplicate package-level role file: {role}")

    all_checks = doc.get("global_checks", [])
    global_gates: set[str] = set()
    for item in all_checks:
        if item.get("scope") != "package":
            fail("global check must declare package scope")
        if item["id"] in check_ids:
            fail(f"duplicate check ID: {item['id']}")
        check_ids.add(item["id"])
        if item["gate"] in global_gates:
            fail(f"multiple authoritative package checks for gate: {item['gate']}")
        global_gates.add(item["gate"])
        all_check_records.append((item, None))
        if any(candidate_id not in known_ids for candidate_id in item.get("candidate_ids", [])):
            fail(f"package check names an unknown candidate: {item['id']}")
    if sum(item.get("gate") == "package" for item in all_checks) != 1:
        fail("exactly one authoritative package check is required")

    for item, check_candidate in all_check_records:
        evidence = item.get("evidence", [])
        if item["status"] == "passed" and not evidence:
            fail(f"passing check needs evidence: {item['id']}")
        if item["status"] != "passed" and not item.get("limitations"):
            fail(f"non-passing check needs a reason: {item['id']}")
        seen_evidence: set[tuple[str, str | None]] = set()
        for reference in evidence:
            path, owner_id = reference.get("path"), reference.get("candidate_id")
            if (path, owner_id) in seen_evidence:
                fail(f"duplicate evidence reference: {item['id']}/{path}")
            seen_evidence.add((path, owner_id))
            file = by_path.get(path)
            if not file:
                fail(f"dangling check evidence path: {item['id']}/{path}")
            if file.get("candidate_id") != owner_id:
                fail(f"check evidence owner does not match file owner: {item['id']}/{path}")
            if check_candidate is not None:
                if owner_id not in {None, check_candidate}:
                    fail(f"candidate check references another candidate's evidence: {item['id']}/{path}")
            elif owner_id is not None and owner_id not in item.get("candidate_ids", []):
                fail(f"package check evidence candidate is not declared: {item['id']}/{path}")

    global_check = next(item for item in all_checks if item["gate"] == "package")
    package_complete = (
        all(complete_candidates)
        and global_check["status"] == "passed"
        and not any(item["status"] in {"failed", "not-run"} for item in all_checks)
        and GLOBAL_ROLES.issubset({item["role"] for item in global_role_files})
    )
    expected_delivery = "complete" if package_complete else "partial"
    if doc.get("delivery_status") != expected_delivery:
        fail("aggregate delivery status contradicts candidate and package results")
