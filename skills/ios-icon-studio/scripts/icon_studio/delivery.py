"""Canonical S1 manifest semantics plus real directory/ZIP verification."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import stat
import tempfile
import zipfile
import plistlib
from pathlib import Path, PurePosixPath

from .manifest_contract import check_manifest
from .safeio import MAX_INPUT_BYTES, StudioError, atomic_write_new, checked_path, portable_relative, read_bounded, sha256_bytes, sha256_file


MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_PACKAGE_FILES = 2_000
MAX_PACKAGE_BYTES = 512 * 1024 * 1024
MAX_PACKAGE_MEMBER_BYTES = 64 * 1024 * 1024
MAX_ZIP_BYTES = 512 * 1024 * 1024
MAX_ZIP_RATIO = 1_000
MAX_JSON_DEPTH = 64
MAX_JSON_NODES = 200_000


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _load_json(data: bytes, label: str, *, error_code: str = "manifest-invalid") -> object:
    try:
        document = json.loads(data, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise StudioError(error_code, f"{label} is invalid strict UTF-8 JSON: {exc}") from None
    stack = [(document, 1)]
    nodes = 0
    while stack:
        value, depth = stack.pop()
        nodes += 1
        if depth > MAX_JSON_DEPTH or nodes > MAX_JSON_NODES:
            raise StudioError(f"{error_code}-complexity-limit", f"{label} exceeds the JSON nesting or node limit")
        if isinstance(value, dict):
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)
    return document


RUNTIME_EVIDENCE_VERSION = "ios-icon-studio-candidate-runtime-evidence-1.0"
RUNTIME_EVIDENCE_VERSION_11 = "ios-icon-studio-candidate-runtime-evidence-1.1"
RUNTIME_OPERATION_NAMES = {
    "native_assembly": "icon.native-assemble.v1",
    "native_render": "icon.native-render.v1",
    "catalog_compile": "icon.catalog-compile.v1",
    "conventional_export": "image.square-export.v1",
}
RUNTIME_OPERATION_STATUSES = {"succeeded", "partial", "failed", "unavailable", "not-attempted", "recorded-unverified"}
ASSETUTIL_CANONICALIZATION = "UTF-8 compact sorted-key JSON of assetutil records after omitting volatile Timestamp fields"
HISTORICAL_LEGACY_FIXTURE_DIGESTS = {
    "ab75224e4bcf7f9acbef77316f663a70abfa5d0f4b09ffd24e15fe6e445d1144",
    "9e02824ae096e56901de39880b603dcbcccb91edf9845db82fd846a0cc05487f",
}


def _check_compile_target(target: object, report_target: object | None, package_target: dict, candidate_id: str, *, require_report_target: bool = False) -> list[str]:
    required = {"platform", "device_family", "minimum_os", "sdk", "target_devices"}
    if not isinstance(target, dict) or set(target) != required or any(target.get(key) != package_target.get(key) for key in ("platform", "device_family", "minimum_os")):
        raise StudioError("operation-evidence-invalid", f"Compile target scope differs from the package target: {candidate_id}")
    sdk_by_platform = {"ios": "iphoneos", "ipados": "iphoneos", "macos": "macosx", "tvos": "appletvos", "watchos": "watchos", "visionos": "xros"}
    platform_sdk = sdk_by_platform.get(str(package_target.get("platform", "")).casefold())
    if platform_sdk is None or target.get("sdk") != platform_sdk:
        raise StudioError("operation-evidence-invalid", f"Compile SDK does not match the declared platform: {candidate_id}")
    family = " ".join(str(package_target.get("device_family", "")).casefold().replace("&", "and").replace("+", "and").replace(",", "and").split())
    if family in {"iphone", "phone"}:
        devices = ["iphone"]
    elif family in {"ipad", "tablet"}:
        devices = ["ipad"]
    elif family in {"iphone and ipad", "ipad and iphone", "universal iphone and ipad"}:
        devices = ["iphone", "ipad"]
    else:
        raise StudioError("operation-evidence-invalid", f"Compile device-family mapping is unknown for the declared target: {candidate_id}")
    declared_devices = target.get("target_devices")
    if not isinstance(declared_devices, list) or any(not isinstance(device, str) for device in declared_devices) or len(declared_devices) != len(set(declared_devices)) or set(declared_devices) != set(devices):
        raise StudioError("operation-evidence-invalid", f"Compile target devices differ from the declared device family: {candidate_id}")
    if require_report_target and report_target is None:
        raise StudioError("operation-evidence-invalid", f"Successful compile report has no target declaration: {candidate_id}")
    if report_target is not None:
        report_required = {"sdk", "sdk_version", "minimum_deployment_target", "target_devices"}
        if (
            not isinstance(report_target, dict)
            or set(report_target) != report_required
            or report_target.get("sdk") != platform_sdk
            or not isinstance(report_target.get("sdk_version"), str)
            or not report_target["sdk_version"].strip()
        ):
            raise StudioError("operation-evidence-invalid", f"Compile report SDK differs from the declared platform: {candidate_id}")
        if package_target.get("minimum_os") is None or not isinstance(report_target.get("minimum_deployment_target"), str) or report_target.get("minimum_deployment_target") != package_target.get("minimum_os"):
            raise StudioError("operation-evidence-invalid", f"Compile minimum OS differs from the package target: {candidate_id}")
        actual_devices = report_target.get("target_devices")
        if not isinstance(actual_devices, list) or any(not isinstance(device, str) for device in actual_devices) or actual_devices != declared_devices:
            raise StudioError("operation-evidence-invalid", f"Compile report target devices differ from its candidate operation: {candidate_id}")
    return devices


def _validate_successful_compile_evidence(
    report_path: str,
    report: object,
    *,
    candidate_id: str,
    bundle_sha256: str,
    source_revision_id: str | None = None,
    target_devices: list[str],
    app_icon_name: str,
    candidate_files: dict[str, dict],
    plist_documents: dict[str, dict],
    assets_car_path: str | None = None,
    partial_plist_path: str | None = None,
    unbundled_assets_car: dict | None = None,
    unbundled_partial_plist: dict | None = None,
) -> None:
    """Apply the same recorded F1 compile-evidence checks to every scope."""
    def invalid(message: str) -> None:
        raise StudioError("operation-evidence-invalid", f"{message}: {report_path}")

    if not isinstance(report, dict) or report.get("operation") != RUNTIME_OPERATION_NAMES["catalog_compile"] or report.get("status") != "succeeded":
        invalid("Compile report is missing or does not record success")
    if report.get("input_icon_bundle_sha256") != bundle_sha256:
        invalid("Compile report is bound to a different candidate bundle")
    if report.get("candidate_id") is not None and report.get("candidate_id") != candidate_id:
        invalid("Compile report names a different candidate")
    if source_revision_id is not None and report.get("source_revision_id") is not None and report.get("source_revision_id") != source_revision_id:
        invalid("Compile report names a different source revision")
    if report.get("app_icon_name") != app_icon_name or not isinstance(app_icon_name, str) or not app_icon_name.strip():
        invalid("Compile app-icon name differs from its candidate operation evidence")

    toolchain = report.get("toolchain")
    signature = toolchain.get("xcode_signature") if isinstance(toolchain, dict) else None
    tools_available = isinstance(toolchain, dict) and all(
        isinstance(toolchain.get(name), dict)
        and toolchain[name].get("status") == "available"
        and isinstance(toolchain[name].get("version"), str)
        and toolchain[name]["version"].strip()
        and toolchain[name].get("exit_code") == 0
        for name in ("xcode", "actool", "assetutil")
    )
    authorities = signature.get("authorities") if isinstance(signature, dict) else None
    if (
        not tools_available
        or toolchain.get("DEVELOPER_DIR_passed") is not True
        or not isinstance(toolchain.get("developer_directory"), str)
        or not toolchain["developer_directory"].strip()
        or not isinstance(signature, dict)
        or signature.get("status") != "verified"
        or signature.get("identifier") != "com.apple.dt.Xcode"
        or signature.get("team_identifier") != "59GAB85EFG"
        or signature.get("deep_strict_verification_exit_code") != 0
        or not isinstance(authorities, list)
        or not authorities
        or not all(isinstance(item, str) for item in authorities)
        or not authorities[-1].startswith("Apple Root CA")
    ):
        invalid("Compile evidence lacks a verified Apple Xcode toolchain and controlled DEVELOPER_DIR context")
    command = report.get("command")
    assetutil_validation = report.get("assetutil_validation")
    assetutil_info = report.get("assetutil_info")
    if not isinstance(command, dict) or not isinstance(assetutil_validation, dict) or not isinstance(assetutil_info, dict) or command.get("exit_code") != 0 or assetutil_validation.get("exit_code") != 0 or assetutil_info.get("exit_code") != 0:
        invalid("Compile evidence does not record successful actool and assetutil commands")
    if not isinstance(assetutil_info, dict) or not isinstance(assetutil_info.get("canonical_records_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", assetutil_info["canonical_records_sha256"]) or assetutil_info.get("canonicalization") != ASSETUTIL_CANONICALIZATION:
        invalid("Compile evidence lacks the canonical assetutil --info digest and policy")

    registration = report.get("registration")
    if not isinstance(registration, dict) or registration.get("asset_catalog_valid") is not True or registration.get("partial_plist_registered") is not True or registration.get("primary_icon_name") != app_icon_name:
        invalid("Compile registration record is incomplete")
    for key in ("device_registrations", "assetutil_device_registrations", "assetutil_linked_stack_registrations"):
        values = registration.get(key)
        if not isinstance(values, dict) or any(values.get(device) is not True for device in target_devices):
            invalid(f"Compile report lacks {key} for every requested target")

    cars = [(path, item) for path, item in candidate_files.items() if item.get("role") == "validation-record" and path.casefold().endswith(".car")]
    plists = [(path, item) for path, item in candidate_files.items() if item.get("role") == "validation-record" and path.casefold().endswith(".plist")]
    if unbundled_assets_car is None:
        if assets_car_path is None:
            if len(cars) != 1:
                invalid("Compile evidence must identify exactly one candidate-owned Assets.car")
            assets_car_path = cars[0][0]
        car_record = candidate_files.get(assets_car_path)
        if not car_record or car_record.get("role") != "validation-record" or not assets_car_path.casefold().endswith(".car"):
            invalid("Compile evidence references no candidate-owned Assets.car")
        car_sha, car_bytes = car_record.get("sha256"), car_record.get("size_bytes")
    else:
        if assets_car_path is not None or not isinstance(unbundled_assets_car, dict):
            invalid("Compile evidence mixes packaged and unbundled Assets.car references")
        if cars:
            invalid("Compile evidence mixes retained Assets.car identity with packaged candidate CAR bytes")
        car_sha, car_bytes = unbundled_assets_car.get("sha256"), unbundled_assets_car.get("size_bytes")
    if report.get("assets_car_sha256") != car_sha or report.get("assets_car_bytes") != car_bytes:
        invalid("Compile evidence does not match the recorded candidate Assets.car identity")

    if unbundled_partial_plist is None:
        if partial_plist_path is None:
            adjacent = [path for path, _ in plists if path.rsplit("/", 1)[0] == report_path.rsplit("/", 1)[0]]
            if len(adjacent) != 1:
                invalid("Compile evidence must identify exactly one adjacent partial Info.plist")
            partial_plist_path = adjacent[0]
        if partial_plist_path not in dict(plists) or partial_plist_path not in plist_documents:
            invalid("Compile evidence references no candidate-owned parsed partial Info.plist")
        plist = plist_documents[partial_plist_path]
        for device in target_devices:
            key = "CFBundleIcons~ipad" if device == "ipad" else "CFBundleIcons"
            registered = plist.get(key, {}).get("CFBundlePrimaryIcon", {}).get("CFBundleIconName")
            if registered != app_icon_name or registration["device_registrations"].get(device) is not True:
                invalid(f"Partial Info.plist does not register the requested icon for {device}")
    else:
        if partial_plist_path is not None or not isinstance(unbundled_partial_plist, dict):
            invalid("Compile evidence mixes packaged and unbundled partial Info.plist references")
        if plists:
            invalid("Compile evidence mixes retained partial plist facts with packaged candidate plist bytes")
        names = unbundled_partial_plist.get("device_primary_icon_names")
        if not isinstance(names, dict) or set(names) != set(target_devices) or any(names.get(device) != app_icon_name or registration["device_registrations"].get(device) is not True for device in target_devices):
            invalid("Retained partial Info.plist registration facts do not cover every requested device")


def _runtime_document_for_candidate(candidate: dict, json_documents: dict[str, object]) -> dict | None:
    reference = candidate.get("runtime_evidence")
    if isinstance(reference, dict) and set(reference) == {"path", "sha256"}:
        document = json_documents.get(reference.get("path"))
        return document if isinstance(document, dict) else None
    if isinstance(reference, dict) and set(reference) == {"inline"}:
        document = reference.get("inline")
        return document if isinstance(document, dict) else None
    return None


def _candidate_runtime_evidence(manifest: dict, files: dict[str, dict], read_member, image_facts: dict[str, dict], json_documents: dict[str, object], plist_documents: dict[str, dict], *, validation_scope: str) -> dict:
    """Bind versioned operation records to one candidate's exact package paths and bytes."""
    candidates = manifest.get("candidates", [])
    referenced_source_maps: set[str] = set()
    referenced_compile_reports: set[str] = set()
    validated = 0

    def invalid(message: str) -> None:
        raise StudioError("operation-evidence-invalid", message)

    def check_ref(ref: object, candidate_id: str, label: str, roles: set[str] | None = None) -> tuple[str, dict]:
        if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
            invalid(f"{label} must name one full relative path and SHA-256")
        path = ref.get("path")
        record = files.get(path) if isinstance(path, str) else None
        if not record or record.get("candidate_id") != candidate_id or record.get("sha256") != ref.get("sha256"):
            invalid(f"{label} does not bind to this candidate's exact listed file: {path}")
        if roles is not None and record.get("role") not in roles:
            invalid(f"{label} has the wrong artifact role: {path}")
        return path, record

    def check_operation_document_ref(ref: object, candidate_id: str, source_revision_id: str, label: str, documents: dict[str, object]) -> tuple[str, dict, bool]:
        if isinstance(ref, dict) and set(ref) == {"path", "sha256"}:
            path, _ = check_ref(ref, candidate_id, label, {"validation-record"})
            document = documents.get(path)
            if not isinstance(document, dict):
                invalid(f"{label} is not a parsed candidate validation record: {path}")
            return path, document, True
        required = {"path", "sha256", "candidate_id", "source_revision_id", "packaged", "record", "evidence_origin"}
        if not isinstance(ref, dict) or set(ref) != required or ref.get("packaged") is not False:
            invalid(f"{label} must be a packaged validation record or an explicitly retained unbundled record")
        path, digest, record = ref.get("path"), ref.get("sha256"), ref.get("record")
        if not isinstance(path, str) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) or not isinstance(record, dict) or ref.get("candidate_id") != candidate_id or ref.get("source_revision_id") != source_revision_id:
            invalid(f"{label} has an invalid retained record identity")
        try:
            portable_relative(path)
        except StudioError:
            invalid(f"{label} path is not safe and relative: {path}")
        if path in files:
            invalid(f"{label} claims packaged bytes through an unbundled reference: {path}")
        if ref.get("evidence_origin") not in {"retained-accepted-record", "derived-regression-fixture"}:
            invalid(f"{label} has an unknown retained-record origin: {path}")
        canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
        if sha256_bytes(canonical) != digest:
            invalid(f"{label} retained-record digest does not match its canonical JSON: {path}")
        return path, record, False

    def check_compile_output_ref(ref: object, candidate_id: str, source_revision_id: str, label: str, suffix: str) -> tuple[str, dict | None, dict | None]:
        if isinstance(ref, dict) and set(ref) == {"path", "sha256"}:
            path, record = check_ref(ref, candidate_id, label, {"validation-record"})
            if not path.casefold().endswith(suffix):
                invalid(f"{label} has the wrong artifact extension: {path}")
            return path, record, None
        required = {"path", "sha256", "size_bytes", "candidate_id", "source_revision_id", "packaged"}
        if not isinstance(ref, dict) or set(ref) not in (required, required | {"device_primary_icon_names", "registration_fact_origin"}) or ref.get("packaged") is not False:
            invalid(f"{label} must be a packaged validation file or an explicitly unbundled output record")
        path, digest, size = ref.get("path"), ref.get("sha256"), ref.get("size_bytes")
        if not isinstance(path, str) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) or not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_PACKAGE_MEMBER_BYTES or ref.get("candidate_id") != candidate_id or ref.get("source_revision_id") != source_revision_id:
            invalid(f"{label} has an invalid unbundled output identity")
        try:
            portable_relative(path)
        except StudioError:
            invalid(f"{label} path is not safe and relative: {path}")
        if path in files or not path.casefold().endswith(suffix):
            invalid(f"{label} unbundled path is packaged or has the wrong extension: {path}")
        if suffix == ".plist" and set(ref) == required | {"device_primary_icon_names", "registration_fact_origin"}:
            if ref.get("registration_fact_origin") not in {"retained-accepted-record", "derived-regression-fixture"}:
                invalid(f"{label} registration facts have an unknown retained-record origin: {path}")
        elif suffix == ".plist" and set(ref) != required:
            invalid(f"{label} unbundled plist has an incomplete registration-fact record: {path}")
        elif suffix != ".plist" and set(ref) != required:
            invalid(f"{label} unbundled output has unexpected fields: {path}")
        return path, None, ref

    def check_candidate_source_ref(ref: object, candidate: dict, label: str, candidate_files: dict[str, dict]) -> tuple[str, dict | None]:
        candidate_id = candidate["candidate_id"]
        if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
            invalid(f"{label} must identify one candidate source path and digest")
        path, digest = ref.get("path"), ref.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            invalid(f"{label} has an invalid candidate source path or digest")
        try:
            portable_relative(path)
        except StudioError:
            invalid(f"{label} path is not a safe relative path: {path}")
        source = candidate["source"]
        if path != source.get("original_path") or digest != source.get("original_sha256"):
            invalid(f"{label} differs from the candidate's declared source revision: {candidate_id}")
        record = files.get(path)
        if record is not None and (record.get("candidate_id") != candidate_id or record.get("role") != "source-original" or record.get("sha256") != digest):
            invalid(f"{label} resolves to another candidate or different source bytes: {path}")
        if "source-original" in candidate["requested_roles"] and candidate_files.get(path) is None:
            invalid(f"{label} is missing from the candidate's requested source-original artifact: {path}")
        return path, record

    def bundle_digest(paths: list[str], root: str) -> str:
        digest = hashlib.sha256()
        for path in sorted(paths):
            relative = path[len(root) + 1:]
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            digest.update(bytes.fromhex(files[path]["sha256"]))
            digest.update(b"\n")
        return digest.hexdigest()

    def roots_for(candidate_id: str) -> list[str]:
        roots = set()
        for path, record in files.items():
            if record.get("candidate_id") != candidate_id or record.get("role") != "native-icon-file":
                continue
            parts = PurePosixPath(path).parts
            matches = ["/".join(parts[:index + 1]) for index, part in enumerate(parts) if part.endswith(".icon")]
            if len(matches) != 1:
                invalid(f"Native file has no unique candidate bundle root: {path}")
            roots.add(matches[0])
        return sorted(roots)

    def check_bundle_ref(ref: object, candidate_id: str, source_revision_id: str, roots: list[str], label: str) -> tuple[str, str, bool]:
        if not isinstance(ref, dict) or set(ref) != {"path", "sha256", "source_revision_id", "packaged"}:
            invalid(f"{label} lacks a candidate-scoped bundle identity")
        path, digest, packaged = ref.get("path"), ref.get("sha256"), ref.get("packaged")
        if not isinstance(path, str) or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest) or ref.get("source_revision_id") != source_revision_id or not isinstance(packaged, bool):
            invalid(f"{label} has an invalid bundle path, digest, or source revision")
        try:
            portable_relative(path)
        except StudioError:
            invalid(f"{label} path is not a safe relative path: {path}")
        if packaged:
            if path not in roots or len(roots) != 1:
                invalid(f"{label} points outside this candidate's unique editable bundle: {path}")
            bundle_paths = [name for name, record in files.items() if record.get("candidate_id") == candidate_id and record.get("role") == "native-icon-file" and name.startswith(f"{path}/")]
            if not bundle_paths or bundle_digest(bundle_paths, path) != digest:
                invalid(f"{label} digest does not match this candidate's bundle bytes: {path}")
        else:
            if path in roots or any(name == path or name.startswith(f"{path}/") for name in files):
                invalid(f"{label} claims an unbundled path that belongs to a packaged candidate: {path}")
        return path, digest, packaged

    def check_operation_shape(operation: object, key: str) -> dict:
        if not isinstance(operation, dict) or operation.get("operation") != RUNTIME_OPERATION_NAMES[key] or not isinstance(operation.get("status"), str) or operation.get("status") not in RUNTIME_OPERATION_STATUSES:
            invalid(f"Candidate runtime evidence has a missing or unrecognized {key} operation record")
        return operation

    for candidate in candidates:
        candidate_id = candidate["candidate_id"]
        source_revision_id = candidate["source"]["revision_id"]
        roles = set(candidate["requested_roles"])
        candidate_files = {path: item for path, item in files.items() if item.get("candidate_id") == candidate_id}
        artifact_records = {artifact["role"]: artifact for artifact in candidate["artifacts"]}
        checks = {check["gate"]: check for check in candidate["checks"]}
        runtime_ref = candidate.get("runtime_evidence")
        needs_record = bool(roles & {"editable-icon", "native-preview", "conventional-square-png", "appiconset"})
        if runtime_ref is None:
            if any(isinstance(json_documents.get(path), dict)
                   and json_documents[path].get("contract_version") == RUNTIME_EVIDENCE_VERSION_11
                   for path in candidate_files):
                invalid(f"Candidate {candidate_id} has an unbound runtime evidence 1.1 record")
            has_legacy_fixture = validation_scope == "historical-archive" and len(candidates) == 1 and any(
                isinstance(doc, dict) and doc.get("contract_version") == "s2a-fixture-validation-1.0"
                and files.get(path, {}).get("sha256") in HISTORICAL_LEGACY_FIXTURE_DIGESTS
                for path, doc in json_documents.items()
            )
            validation_artifact = artifact_records.get("validation-record")
            unattempted_missing_record = (
                manifest.get("delivery_mode") == "production"
                and validation_scope == "production"
                and candidate.get("attempt_status") == "unattempted"
                and "validation-record" in roles
                and validation_artifact is not None
                and validation_artifact.get("status") == "missing"
                and validation_artifact.get("paths") == []
                and not candidate_files
                and all(item.get("status") == "missing" and item.get("paths") == [] for item in artifact_records.values())
                and all(checks.get(gate, {}).get("status") != "passed" for gate in {"layer", "appearance", "conventional-png", "compile"})
                and isinstance(candidate.get("attempt_reason"), str)
                and bool(candidate["attempt_reason"].strip())
            )
            if needs_record and not (validation_scope == "historical-archive" and has_legacy_fixture) and not unattempted_missing_record:
                invalid(f"Candidate {candidate_id} lacks its versioned runtime evidence record")
            continue
        if set(runtime_ref) == {"path", "sha256"}:
            runtime_path, _ = check_ref(runtime_ref, candidate_id, f"Runtime evidence for {candidate_id}", {"validation-record"})
            evidence = json_documents.get(runtime_path)
            if not isinstance(evidence, dict):
                invalid(f"Candidate runtime evidence is not a parsed JSON validation record: {runtime_path}")
        elif set(runtime_ref) == {"inline"}:
            if "validation-record" in roles:
                invalid(f"Candidate {candidate_id} must store runtime evidence in its requested validation-record artifact")
            runtime_path = f"inline runtime evidence for {candidate_id}"
            evidence = runtime_ref.get("inline")
            if not isinstance(evidence, dict):
                invalid(f"Candidate runtime evidence inline record is malformed: {candidate_id}")
        else:
            invalid(f"Candidate {candidate_id} has an unrecognized runtime evidence reference")
        if evidence.get("contract_version") not in {RUNTIME_EVIDENCE_VERSION, RUNTIME_EVIDENCE_VERSION_11} or evidence.get("candidate_id") != candidate_id or evidence.get("source_revision_id") != source_revision_id:
            invalid(f"Candidate runtime evidence version, candidate ID, or source revision does not match: {runtime_path}")
        if not isinstance(evidence.get("evidence_origin"), str) or evidence.get("evidence_origin") not in {"operation-result", "retained-accepted-record", "derived-regression-fixture"}:
            invalid(f"Candidate runtime evidence has an unrecognized evidence origin: {runtime_path}")
        operations = evidence.get("operations")
        is_v11 = evidence.get("contract_version") == RUNTIME_EVIDENCE_VERSION_11
        if is_v11:
            from .evidence_v11 import OPERATIONS as B4_OPERATIONS, validate_operation as validate_b4_operation
        allowed_ops = set(RUNTIME_OPERATION_NAMES) | (set(B4_OPERATIONS) | {"manual_repair"} if is_v11 else set())
        if not isinstance(operations, dict) or set(operations) - allowed_ops:
            invalid(f"Candidate runtime evidence has an invalid operation map: {runtime_path}")
        if is_v11:
            for key in B4_OPERATIONS:
                if key in operations:
                    validate_b4_operation(key, operations[key], candidate_id, source_revision_id, files, json_documents, read_member, image_facts)
            declared_source = {"path": candidate["source"].get("original_path"), "sha256": candidate["source"].get("original_sha256")}
            for kind in ("layer_audit", "layer_extraction"):
                op = operations.get(kind)
                if op and op.get("status") in {"succeeded", "partial"}:
                    report_ref = op.get("report", {})
                    document = report_ref.get("inline") if set(report_ref) == {"inline"} else json_documents.get(report_ref.get("path"))
                    source_ref = document.get("inputs", {}).get("source", {}) if isinstance(document, dict) and isinstance(document.get("inputs"), dict) else {}
                    if not isinstance(source_ref, dict) or any(source_ref.get(field) != declared_source[field] for field in ("path", "sha256")):
                        invalid(f"{kind} does not bind the candidate source revision: {candidate_id}")
            repair_op = operations.get("region_repair")
            if repair_op and repair_op.get("status") in {"succeeded", "partial"} and declared_source not in repair_op["inputs"]:
                invalid(f"Repair does not bind the candidate source revision: {candidate_id}")
            inferred_paths = set()
            extraction_op = operations.get("layer_extraction")
            if extraction_op and extraction_op.get("status") in {"succeeded", "partial"}:
                extract_ref = extraction_op.get("report", {})
                extract_report = extract_ref.get("inline") if set(extract_ref) == {"inline"} else json_documents.get(extract_ref.get("path"))
                if isinstance(extract_report, dict) and extract_report.get("delivery_state") == "review-only-partial":
                    inferred_paths.update(ref["path"] for ref in extraction_op["outputs"] if PurePosixPath(ref["path"]).name == "layer.png")
            if repair_op and repair_op.get("status") in {"succeeded", "partial"}:
                inferred_paths.update(ref["path"] for ref in repair_op["outputs"] if files[ref["path"]].get("role") == "repair-output")
            optimization_op = operations.get("png_optimization")
            if optimization_op and any(ref["path"] in inferred_paths for ref in optimization_op["inputs"]):
                inferred_paths.update(ref["path"] for ref in optimization_op["outputs"])
            accepted = candidate.get("owner_decision", {}).get("final_acceptance", {}).get("accepted_outputs", [])
            if any(item.get("path") in inferred_paths for item in accepted):
                invalid(f"Review-only inferred output cannot be promoted into owner acceptance: {candidate_id}")
            manual = operations.get("manual_repair")
            if manual is not None:
                if (not isinstance(manual, dict) or set(manual) != {"kind", "runtime_attested", "reason"}
                        or manual.get("kind") != "manual" or manual.get("runtime_attested") is not False
                        or not isinstance(manual.get("reason"), str) or not manual["reason"].strip()
                        or "region_repair" in operations):
                    invalid(f"Manual repair evidence is invalid or conflicts with runtime repair: {candidate_id}")
            if checks.get("repair", {}).get("status") == "passed" and not (manual or (repair_op and repair_op.get("status") in {"succeeded", "partial"})):
                invalid(f"Passing repair requires runtime evidence or explicitly unattested manual repair: {candidate_id}")
            if checks.get("optimization", {}).get("status") == "passed" and operations.get("png_optimization", {}).get("status") != "succeeded":
                invalid(f"Passing optimization requires matching successful runtime evidence: {candidate_id}")
            if checks.get("optimization", {}).get("status") == "passed":
                optimized = operations["png_optimization"]
                expected_paths = set(artifact_records.get("optimized-output", {}).get("paths", []))
                if not expected_paths or expected_paths != {item["path"] for item in optimized["outputs"]}:
                    invalid(f"Passing optimization does not bind every requested optimized output: {candidate_id}")
            repair = operations.get("region_repair")
            if repair and repair.get("status") in {"succeeded", "partial"} and checks.get("repair", {}).get("status") == "passed":
                expected_paths = set(artifact_records.get("repair-output", {}).get("paths", []))
                observed_paths = {item["path"] for item in repair["outputs"] if files[item["path"]].get("role") == "repair-output"}
                if not expected_paths or expected_paths != observed_paths:
                    invalid(f"Passing repair does not bind every requested repair output: {candidate_id}")
            if repair and repair.get("status") in {"succeeded", "partial"} and "editable-icon" in roles:
                audit = operations.get("layer_audit")
                if not audit or audit.get("status") not in {"succeeded", "partial"}:
                    invalid(f"Native assembly after repair requires a fresh layer audit: {candidate_id}")
                audit_ref = audit.get("report", {})
                audit_report = audit_ref.get("inline") if set(audit_ref) == {"inline"} else json_documents.get(audit_ref.get("path"))
                layer_ref = audit_report.get("inputs", {}).get("layer_set", {}) if isinstance(audit_report, dict) else {}
                layer_document = json_documents.get(layer_ref.get("path")) if isinstance(layer_ref, dict) else None
                repaired = {(ref["path"], ref["sha256"]) for ref in repair["outputs"] if files[ref["path"]].get("role") == "repair-output"}
                layer_sources = {(layer.get("source", {}).get("path"), layer.get("source", {}).get("sha256")) for layer in layer_document.get("layers", []) if isinstance(layer, dict) and isinstance(layer.get("source"), dict)} if isinstance(layer_document, dict) and isinstance(layer_document.get("layers"), list) else set()
                if not repaired or not repaired.issubset(layer_sources):
                    invalid(f"Post-repair layer audit does not bind repaired layer bytes: {candidate_id}")
                if checks.get("layer", {}).get("status") == "passed" and audit_report.get("semantic_assessment", {}).get("observed_constraint_state") != "no-mismatch-observed":
                    invalid(f"Passing layer gate cannot use a mismatched or incomplete post-repair audit: {candidate_id}")
                repair_ref = repair.get("report", {})
                repair_report = repair_ref.get("inline") if set(repair_ref) == {"inline"} else json_documents.get(repair_ref.get("path"))
                if isinstance(repair_report, dict) and repair_report.get("constraints", {}).get("reaudit_required") is True:
                    specs = [json_documents.get(ref["path"]) for ref in repair["inputs"]]
                    specs = [spec for spec in specs if isinstance(spec, dict) and spec.get("schema") == "ios-icon-studio-region-repair-spec-1.0"]
                    old_map = specs[0].get("object_map") if len(specs) == 1 else None
                    new_map = audit_report.get("inputs", {}).get("object_map")
                    if not isinstance(old_map, dict) or not isinstance(new_map, dict) or old_map.get("sha256") == new_map.get("sha256"):
                        invalid(f"Invalidated repair geometry was not re-authored before audit: {candidate_id}")
        roots = roots_for(candidate_id)
        if len(roots) > 1:
            invalid(f"Candidate {candidate_id} owns more than one editable Icon Composer bundle")
        if "editable-icon" in roles:
            assembly = check_operation_shape(operations.get("native_assembly"), "native_assembly")
            artifact = artifact_records["editable-icon"]
            if assembly["status"] == "succeeded":
                if artifact["status"] != "complete" or not roots:
                    invalid(f"Successful assembly does not match the candidate's complete editable-icon artifact: {candidate_id}")
                source_map_path, source_map, source_map_packaged = check_operation_document_ref(assembly.get("source_map"), candidate_id, source_revision_id, f"Assembly source map for {candidate_id}", json_documents)
                if source_map_packaged:
                    referenced_source_maps.add(source_map_path)
                if not isinstance(source_map, dict) or source_map.get("operation") != "icon.native-assemble.v1" or source_map.get("source_revision_id") != source_revision_id:
                    invalid(f"Assembly source map does not identify this operation and source revision: {source_map_path}")
                bundle = assembly.get("bundle")
                if not isinstance(bundle, dict) or set(bundle) != {"root", "sha256"} or bundle.get("root") != roots[0]:
                    invalid(f"Assembly record does not name this candidate's full bundle root: {candidate_id}")
                bundle_path, bundle_sha, packaged = check_bundle_ref({"path": bundle.get("root"), "sha256": bundle.get("sha256"), "source_revision_id": source_revision_id, "packaged": True}, candidate_id, source_revision_id, roots, f"Assembly bundle for {candidate_id}")
                if not packaged:
                    invalid(f"Assembly output must be packaged for candidate {candidate_id}")
                bundle_files = sorted(path for path in candidate_files if path.startswith(f"{bundle_path}/"))
                expected_assets = sorted(path for path in bundle_files if path.startswith(f"{bundle_path}/Assets/"))
                asset_records = assembly.get("assets")
                if not isinstance(asset_records, list) or [item.get("path") for item in asset_records if isinstance(item, dict)] != expected_assets:
                    invalid(f"Assembly asset inventory is incomplete or crosses candidate roots: {candidate_id}")
                for item in asset_records:
                    check_ref(item, candidate_id, f"Native layer asset for {candidate_id}", {"native-icon-file"})
                    if not item["path"].startswith(f"{bundle_path}/Assets/"):
                        invalid(f"Native layer asset lies outside its candidate bundle: {item['path']}")
                layers = source_map.get("layers")
                if not isinstance(layers, list) or not layers:
                    invalid(f"Assembly source map contains no layer inventory: {candidate_id}")
                layer_asset_paths = set()
                for layer in layers:
                    if not isinstance(layer, dict) or not isinstance(layer.get("asset"), str) or PurePosixPath(layer["asset"]).name != layer["asset"] or not isinstance(layer.get("source_path"), str) or not re.fullmatch(r"[a-f0-9]{64}", str(layer.get("source_sha256", ""))):
                        invalid(f"Assembly source map has an invalid layer asset path: {candidate_id}")
                    asset_path = f"{bundle_path}/Assets/{layer['asset']}"
                    asset_record = candidate_files.get(asset_path)
                    if not asset_record or asset_record.get("role") != "native-icon-file" or asset_record.get("sha256") != layer.get("source_sha256"):
                        invalid(f"Assembly layer does not bind to its candidate bundle asset: {asset_path}")
                    layer_asset_paths.add(asset_path)
                    if is_v11 and layer.get("inferred") is True:
                        accepted = candidate.get("owner_decision", {}).get("final_acceptance", {}).get("accepted_outputs", [])
                        for accepted_item in accepted:
                            accepted_path = accepted_item.get("path")
                            accepted_role = candidate_files.get(accepted_path, {}).get("role")
                            if (accepted_path == bundle_path or str(accepted_path or "").startswith(bundle_path + "/")
                                    or accepted_role in {"native-preview", "appiconset-file"}
                                    or (accepted_role == "validation-record" and str(accepted_path or "").casefold().endswith(".car"))):
                                invalid(f"Native output with inferred layers cannot be promoted into owner acceptance: {candidate_id}")
                    source_path = layer.get("source_path")
                    if is_v11 and source_path in inferred_paths and layer.get("inferred") is not True:
                        invalid(f"Assembly cannot erase inferred reconstruction provenance: {source_path}")
                    source_record = files.get(source_path) if isinstance(source_path, str) else None
                    if is_v11 and source_record and source_record.get("role") == "source-original":
                        for kind in ("layer_extraction", "region_repair", "png_optimization"):
                            transformed = operations.get(kind)
                            if transformed and source_path not in {ref.get("path") for ref in transformed.get("inputs", [])} and any(ref.get("sha256") == source_record.get("sha256") and ref.get("path") != source_path and (kind != "layer_extraction" or PurePosixPath(ref.get("path", "")).name == "layer.png") for ref in transformed.get("outputs", [])):
                                invalid(f"Assembly source aliases a transformed output as an original: {source_path}")
                    allowed_source_roles = {"source-original"}
                    if is_v11:
                        for kind, role in (("layer_extraction", "validation-record"), ("region_repair", "repair-output"), ("png_optimization", "optimized-output")):
                            evidence_operation = operations.get(kind)
                            if evidence_operation and any(ref.get("path") == source_path for ref in evidence_operation.get("outputs", [])):
                                allowed_source_roles.add(role)
                    if source_record and (source_record.get("candidate_id") != candidate_id or source_record.get("role") not in allowed_source_roles or source_record.get("sha256") != layer.get("source_sha256")):
                        invalid(f"Assembly layer source crosses candidate ownership, role, operation, or bytes: {source_path}")
                    if source_record is None:
                        source_artifact = artifact_records.get("source-original")
                        if source_artifact and source_artifact.get("status") == "complete":
                            invalid(f"Assembly layer source is omitted from the candidate's complete source-original artifact: {source_path}")
                        try:
                            portable_relative(source_path)
                        except StudioError:
                            invalid(f"Assembly layer source path is not safe and relative: {source_path}")
                if layer_asset_paths != set(expected_assets):
                    invalid(f"Assembly bundle contains missing or unreferenced layer assets: {candidate_id}")
                source_art = source_map.get("source_artwork")
                if not isinstance(source_art, dict):
                    invalid(f"Assembly source identity is missing: {candidate_id}")
                check_candidate_source_ref({"path": source_art.get("path"), "sha256": source_art.get("sha256")}, candidate, f"Assembly source artwork for {candidate_id}", candidate_files)
                if candidate["source"].get("original_path") != source_art.get("path") or candidate["source"].get("original_sha256") != source_art.get("sha256"):
                    invalid(f"Assembly source identity differs from the candidate source revision: {candidate_id}")
                if source_art.get("path") in files:
                    source_record = files[source_art["path"]]
                    if source_record.get("candidate_id") != candidate_id or source_record.get("role") != "source-original" or source_record.get("sha256") != source_art.get("sha256"):
                        invalid(f"Assembly source artwork crosses candidate ownership: {source_art.get('path')}")
                if checks.get("layer", {}).get("status") != "passed":
                    invalid(f"Successful native assembly lacks a passing candidate layer check: {candidate_id}")
            else:
                if assembly["status"] not in {"failed", "unavailable", "not-attempted"} or artifact["status"] != "missing" or any(item.get("role") == "native-icon-file" for item in candidate_files.values()):
                    invalid(f"Unsuccessful assembly has native bundle outputs: {candidate_id}")
                if not isinstance(assembly.get("reason"), str) or not assembly["reason"].strip():
                    invalid(f"Unsuccessful assembly lacks a reason: {candidate_id}")
                if any(assembly.get(key) is not None for key in ("source_map", "bundle")) or assembly.get("assets") not in (None, []):
                    invalid(f"Unsuccessful assembly contains output references: {candidate_id}")
        elif roots:
            invalid(f"Candidate has native bundle files without requesting editable-icon: {candidate_id}")

        if "native-preview" in roles:
            render = check_operation_shape(operations.get("native_render"), "native_render")
            request_ids = candidate["appearance_request"]["ids"]
            results = render.get("results")
            if render.get("requested_appearances") != request_ids or not isinstance(results, list) or len(results) != len(request_ids):
                invalid(f"Render evidence does not preserve this candidate's requested appearance scope: {candidate_id}")
            manifest_results = candidate["appearance_results"]
            if len(manifest_results) != len(results):
                invalid(f"Render evidence result count differs from the candidate manifest: {candidate_id}")
            rendered_paths: set[str] = set()
            rendered_count = 0
            for recorded, declared in zip(results, manifest_results):
                if not isinstance(recorded, dict) or set(recorded) != {"appearance", "status", "output", "reason"} or {key: recorded.get(key) for key in ("appearance", "status", "reason")} != {key: declared.get(key) for key in ("appearance", "status", "reason")}:
                    invalid(f"Render outcomes differ from the candidate's declared outcomes: {candidate_id}")
                output = recorded.get("output")
                if recorded["status"] == "rendered":
                    path, item = check_ref(output, candidate_id, f"Rendered preview for {candidate_id}/{recorded['appearance']}", {"native-preview"})
                    if path != declared.get("output_path") or item.get("appearance") != recorded["appearance"]:
                        invalid(f"Rendered preview path or appearance differs from the candidate scope: {candidate_id}/{recorded['appearance']}")
                    if image_facts.get(path, {}).get("width") != 1024 or image_facts.get(path, {}).get("height") != 1024:
                        invalid(f"Native preview dimensions do not match the declared output: {path}")
                    rendered_paths.add(path)
                    rendered_count += 1
                elif output is not None or declared.get("output_path") is not None or not isinstance(recorded.get("reason"), str) or not recorded["reason"].strip():
                    invalid(f"Unrendered appearance has an output or lacks a reason: {candidate_id}/{recorded.get('appearance')}")
            expected_paths = set(artifact_records["native-preview"]["paths"])
            if rendered_paths != expected_paths:
                invalid(f"Candidate preview files differ from its successful render evidence: {candidate_id}")
            expected_status = "succeeded" if rendered_count == len(request_ids) and request_ids else "partial" if rendered_count else render.get("status")
            if not rendered_count and render.get("status") not in {"failed", "unavailable", "not-attempted"}:
                invalid(f"Native render without outputs cannot claim success or partial execution: {candidate_id}")
            if render.get("status") != expected_status:
                invalid(f"Native-render aggregate status contradicts its per-appearance results: {candidate_id}")
            expected_artifact_status = "complete" if rendered_count == len(request_ids) and request_ids else "partial" if rendered_count else "missing"
            if artifact_records["native-preview"]["status"] != expected_artifact_status:
                invalid(f"Native-preview artifact status contradicts candidate appearance outcomes: {candidate_id}")
            if not rendered_count and (not isinstance(render.get("reason"), str) or not render["reason"].strip()):
                invalid(f"Native render with no output lacks an explicit reason: {candidate_id}")
            bundle_ref = render.get("input_bundle")
            no_input_available = not roots and not rendered_count and bundle_ref is None and render.get("status") in {"failed", "unavailable", "not-attempted"}
            if no_input_available:
                pass
            elif roots:
                check_bundle_ref(bundle_ref, candidate_id, source_revision_id, roots, f"Render input for {candidate_id}")
                if bundle_ref.get("path") != roots[0] or bundle_ref.get("sha256") != bundle_digest([path for path, record in candidate_files.items() if record.get("role") == "native-icon-file" and path.startswith(f"{roots[0]}/")], roots[0]):
                    invalid(f"Render input bundle differs from this candidate's assembled bundle: {candidate_id}")
            else:
                check_bundle_ref(bundle_ref, candidate_id, source_revision_id, roots, f"Render input for {candidate_id}")
            if checks.get("appearance", {}).get("status") == "passed" and render.get("status") != "succeeded":
                invalid(f"A partial native render cannot satisfy the passing appearance gate: {candidate_id}")
            if render.get("status") == "succeeded" and checks.get("appearance", {}).get("status") != "passed":
                invalid(f"Successful native rendering is not reflected by its candidate appearance gate: {candidate_id}")
        elif any(item.get("role") == "native-preview" for item in candidate_files.values()):
            invalid(f"Candidate has native previews without requesting native-preview: {candidate_id}")

        compile_requested = "appiconset" in roles or checks.get("compile", {}).get("status") == "passed"
        has_catalog = any(path.casefold().endswith((".car", ".plist")) for path, item in candidate_files.items() if item.get("role") == "validation-record")
        if "editable-icon" in roles or compile_requested or has_catalog:
            compile = check_operation_shape(operations.get("catalog_compile"), "catalog_compile")
            status = compile["status"]
            input_bundle = compile.get("input_bundle")
            if compile.get("target") is None and status in {"failed", "unavailable", "not-attempted"} and input_bundle is None:
                target_devices = []
            else:
                target_devices = _check_compile_target(compile.get("target"), None, manifest.get("target", {}), candidate_id)
            if roots:
                check_bundle_ref(input_bundle, candidate_id, source_revision_id, roots, f"Compile input for {candidate_id}")
                if input_bundle.get("path") != roots[0] or input_bundle.get("sha256") != bundle_digest([path for path, record in candidate_files.items() if record.get("role") == "native-icon-file" and path.startswith(f"{roots[0]}/")], roots[0]):
                    invalid(f"Compile input bundle differs from this candidate's editable project: {candidate_id}")
            elif input_bundle is None and status in {"failed", "unavailable", "not-attempted"}:
                pass
            else:
                check_bundle_ref(input_bundle, candidate_id, source_revision_id, roots, f"Compile input for {candidate_id}")
            if status == "succeeded":
                if checks.get("compile", {}).get("status") != "passed":
                    invalid(f"Successful compilation lacks a passing candidate compile check: {candidate_id}")
                report_path, report, report_packaged = check_operation_document_ref(compile.get("report"), candidate_id, source_revision_id, f"Compile report for {candidate_id}", json_documents)
                if report_packaged:
                    referenced_compile_reports.add(report_path)
                elif report.get("candidate_id") != candidate_id or report.get("source_revision_id") != source_revision_id:
                    invalid(f"Retained compile report does not identify its candidate and source revision: {candidate_id}")
                car_path, _, unbundled_car = check_compile_output_ref(compile.get("assets_car"), candidate_id, source_revision_id, f"Compiled CAR for {candidate_id}", ".car")
                plist_path, _, unbundled_plist = check_compile_output_ref(compile.get("partial_info_plist"), candidate_id, source_revision_id, f"Compiled plist for {candidate_id}", ".plist")
                if unbundled_plist is not None and unbundled_plist.get("registration_fact_origin") not in {"retained-accepted-record", "derived-regression-fixture"}:
                    invalid(f"Unbundled partial Info.plist registration facts lack a recognized origin: {candidate_id}")
                _check_compile_target(compile.get("target"), report.get("target") if isinstance(report, dict) else None, manifest.get("target", {}), candidate_id, require_report_target=True)
                _validate_successful_compile_evidence(
                    report_path,
                    report,
                    candidate_id=candidate_id,
                    bundle_sha256=input_bundle["sha256"],
                    source_revision_id=source_revision_id,
                    target_devices=target_devices,
                    app_icon_name=compile.get("app_icon_name"),
                    candidate_files=candidate_files,
                    plist_documents=plist_documents,
                    assets_car_path=car_path if unbundled_car is None else None,
                    partial_plist_path=plist_path if unbundled_plist is None else None,
                    unbundled_assets_car=unbundled_car,
                    unbundled_partial_plist=unbundled_plist,
                )
            elif status == "recorded-unverified":
                if checks.get("compile", {}).get("status") == "passed" or not isinstance(compile.get("reason"), str) or not compile["reason"].strip():
                    invalid(f"Unverified compile record cannot satisfy a passing compile gate: {candidate_id}")
                report_path, _ = check_ref(compile.get("report"), candidate_id, f"Historical compile report for {candidate_id}", {"validation-record"})
                referenced_compile_reports.add(report_path)
                report = json_documents.get(report_path)
                if not isinstance(report, dict) or report.get("operation") != RUNTIME_OPERATION_NAMES["catalog_compile"]:
                    invalid(f"Historical compile report is missing or unrecognized for {candidate_id}")
                if report.get("input_icon_bundle_sha256") not in {None, input_bundle.get("sha256")}:
                    invalid(f"Historical compile report references another candidate bundle: {candidate_id}")
                _check_compile_target(compile.get("target"), report.get("target"), manifest.get("target", {}), candidate_id, require_report_target=report.get("status") == "succeeded")
                if report.get("status") == "succeeded":
                    report_car = compile.get("assets_car")
                    report_plist = compile.get("partial_info_plist")
                    car_path = report_car.get("path") if isinstance(report_car, dict) else None
                    plist_path = report_plist.get("path") if isinstance(report_plist, dict) else None
                    if car_path is None or plist_path is None:
                        car_matches = [path for path, item in candidate_files.items() if item.get("role") == "validation-record" and path.casefold().endswith(".car")]
                        plist_matches = [path for path in candidate_files if path.casefold().endswith(".plist")]
                        car_path = car_path or (car_matches[0] if len(car_matches) == 1 else None)
                        plist_path = plist_path or (plist_matches[0] if len(plist_matches) == 1 else None)
                    _validate_successful_compile_evidence(
                        report_path,
                        report,
                        candidate_id=candidate_id,
                        bundle_sha256=input_bundle["sha256"],
                        source_revision_id=source_revision_id,
                        target_devices=target_devices,
                        app_icon_name=report.get("app_icon_name"),
                        candidate_files=candidate_files,
                        plist_documents=plist_documents,
                        assets_car_path=car_path,
                        partial_plist_path=plist_path,
                    )
            else:
                if status not in {"failed", "unavailable", "not-attempted"} or checks.get("compile", {}).get("status") == "passed":
                    invalid(f"Compile status contradicts the candidate compile gate: {candidate_id}")
                if any(compile.get(key) is not None for key in ("report", "assets_car", "partial_info_plist")):
                    invalid(f"Unsuccessful compile operation contains output references: {candidate_id}")
                if not isinstance(compile.get("reason"), str) or not compile["reason"].strip():
                    invalid(f"Unsuccessful compile operation lacks a reason: {candidate_id}")

        if "conventional-square-png" in roles:
            conventional = check_operation_shape(operations.get("conventional_export"), "conventional_export")
            artifact = artifact_records["conventional-square-png"]
            if conventional.get("source_revision_id") != source_revision_id:
                invalid(f"Conventional export source revision differs from the candidate: {candidate_id}")
            if conventional.get("status") == "succeeded":
                if artifact["status"] != "complete" or len(artifact["paths"]) != 1:
                    invalid(f"Successful conventional export must bind exactly one complete candidate output: {candidate_id}")
                source_path, source_record = check_candidate_source_ref(conventional.get("source"), candidate, f"Conventional source for {candidate_id}", candidate_files)
                source = candidate["source"]
                if source.get("original_path") != source_path or source.get("original_sha256") != conventional.get("source", {}).get("sha256"):
                    invalid(f"Conventional export does not bind to the candidate's original source: {candidate_id}")
                output_path, output_record = check_ref(conventional.get("output"), candidate_id, f"Conventional output for {candidate_id}", {"conventional-square-png"})
                output_facts = image_facts.get(output_path)
                if artifact["paths"] != [output_path] or not output_facts:
                    invalid(f"Conventional output path or decoded facts differ from candidate evidence: {candidate_id}")
                if output_record.get("facts", {}).get("profile_interpretation") != conventional.get("profile_interpretation"):
                    invalid(f"Conventional manifest interpretation differs from operation evidence: {candidate_id}")
                assumption = conventional.get("source_profile_assumption")
                source_facts = image_facts.get(source_path) or conventional.get("source_facts")
                if not isinstance(source_facts, dict):
                    invalid(f"Conventional export must retain source PNG facts when its original is not bundled: {candidate_id}")
                if source_record is not None and conventional.get("source_facts") is not None and conventional.get("source_facts") != source_facts:
                    invalid(f"Conventional operation source facts differ from the bundled original bytes: {candidate_id}")
                source_chunk_names = conventional.get("source_metadata_chunks")
                if source_record is not None:
                    from .image_ops import _all_chunks
                    actual_chunk_names = [name.decode("ascii") for name, _ in _all_chunks(read_member(source_path, MAX_PACKAGE_MEMBER_BYTES))]
                    if source_chunk_names is not None and source_chunk_names != actual_chunk_names:
                        invalid(f"Conventional operation metadata inventory differs from the bundled source: {candidate_id}")
                    source_chunk_names = actual_chunk_names
                if not isinstance(source_chunk_names, list) or any(not isinstance(name, str) for name in source_chunk_names):
                    invalid(f"Conventional export lacks a source metadata chunk inventory: {candidate_id}")
                from .image_ops import _all_chunks, square_export_eligibility
                eligibility = square_export_eligibility(source_facts, source_chunk_names, assumption)
                if conventional.get("route") not in {None, eligibility["route"]}:
                    invalid(f"Conventional export route differs from its decoded source facts: {candidate_id}")
                source_knowledge = eligibility["source_profile_knowledge"]
                if source.get("profile", {}).get("knowledge") != source_knowledge or conventional.get("source_profile_knowledge") != source_knowledge:
                    invalid(f"Conventional export source profile knowledge contradicts the source bytes: {candidate_id}")
                if not isinstance(conventional.get("profile_interpretation"), str) or not conventional["profile_interpretation"].strip():
                    invalid(f"Conventional export lacks an explicit profile interpretation: {candidate_id}")
                if assumption is not None:
                    if not isinstance(assumption, dict) or set(assumption) != {"profile", "authorization_reference", "interpretation"} or assumption.get("profile") != "sRGB" or not isinstance(assumption.get("authorization_reference"), str) or not assumption["authorization_reference"].strip() or not isinstance(assumption.get("interpretation"), str) or not assumption["interpretation"].strip():
                        invalid(f"Conventional export has an invalid structured profile assumption: {candidate_id}")
                    if source.get("profile", {}).get("knowledge") != "unknown" or source.get("profile", {}).get("assumption") != assumption or source_facts.get("color_profile") != "untagged":
                        invalid(f"Assumed sRGB must preserve unknown source-profile knowledge: {candidate_id}")
                    if output_record.get("facts", {}).get("color_profile") != "assumed" or output_record.get("facts", {}).get("profile_interpretation") != assumption["interpretation"] or output_facts.get("color_profile") != "sRGB-chunk" or output_facts.get("bit_depth") != 8 or output_facts.get("color_type") != 2:
                        invalid(f"Assumed source profile was not recorded on the derivative: {candidate_id}")
                    if conventional.get("profile_interpretation") != assumption["interpretation"]:
                        invalid(f"Assumed sRGB interpretation differs between source and derivative records: {candidate_id}")
                else:
                    if conventional.get("source_profile_knowledge") != source.get("profile", {}).get("knowledge") or not isinstance(conventional.get("profile_interpretation"), str) or not conventional["profile_interpretation"].strip():
                        invalid(f"Conventional export lacks an explicit candidate source-profile interpretation: {candidate_id}")
                    if output_record.get("facts", {}).get("color_profile") not in {"known", "unknown"}:
                        invalid(f"Conventional export profile facts are missing or overclaimed: {candidate_id}")
                    expected_output_knowledge = "known" if output_facts.get("color_profile") == "sRGB-chunk" and output_facts.get("srgb_metadata_consistent") is True else "unknown"
                    if output_record.get("facts", {}).get("color_profile") != expected_output_knowledge:
                        invalid(f"Conventional output profile knowledge contradicts its encoded bytes: {candidate_id}")
                    if eligibility["resized"] and (output_facts.get("width") != 1024 or output_facts.get("height") != 1024 or output_facts.get("color_type") != 2 or output_facts.get("bit_depth") != 8 or output_facts.get("color_profile") != "sRGB-chunk"):
                        invalid(f"Resampled conventional export has the wrong derivative facts: {candidate_id}")
                    if not eligibility["resized"]:
                        profile_keys = ("color_profile", "icc", "srgb_rendering_intent", "gamma_integer", "chromaticities", "cicp", "srgb_metadata_consistent", "orientation")
                        if any(source_facts.get(key) != output_facts.get(key) for key in profile_keys):
                            invalid(f"A no-resample conventional export changed the source profile interpretation: {candidate_id}")
                        if source_facts.get("bit_depth") != output_facts.get("bit_depth") or output_facts.get("color_type") != 2:
                            invalid(f"A no-resample conventional export changed native sample precision or RGB type: {candidate_id}")
                        if source_record is not None:
                            source_bytes = read_member(source_path, MAX_PACKAGE_MEMBER_BYTES)
                            output_bytes = read_member(output_path, MAX_PACKAGE_MEMBER_BYTES)
                            if eligibility["route"] == "copy-rgb" and source_bytes != output_bytes:
                                invalid(f"Opaque RGB copy route changed source bytes: {candidate_id}")
                            if eligibility["route"] == "drop-opaque-rgba":
                                from .png import decode_png
                                input_facts, input_samples = decode_png(source_bytes)
                                output_facts_decoded, output_samples = decode_png(output_bytes)
                                sample_bytes = input_facts["bit_depth"] // 8
                                source_stride, output_stride = 4 * sample_bytes, 3 * sample_bytes
                                rgb_samples = bytearray(input_facts["width"] * input_facts["height"] * output_stride)
                                for pixel in range(input_facts["width"] * input_facts["height"]):
                                    source_at, output_at = pixel * source_stride, pixel * output_stride
                                    rgb_samples[output_at:output_at + output_stride] = input_samples[source_at:source_at + output_stride]
                                if bytes(rgb_samples) != output_samples or output_facts_decoded["bit_depth"] != input_facts["bit_depth"]:
                                    invalid(f"Opaque RGBA channel-removal route changed native RGB samples: {candidate_id}")
                if checks.get("conventional-png", {}).get("status") != "passed":
                    invalid(f"Successful conventional export lacks a passing candidate output check: {candidate_id}")
            else:
                if conventional.get("status") not in {"failed", "unavailable", "not-attempted"} or artifact["status"] != "missing" or conventional.get("output") is not None or not isinstance(conventional.get("reason"), str) or not conventional["reason"].strip():
                    invalid(f"Unsuccessful conventional export contradicts the candidate artifact scope: {candidate_id}")
        validated += 1

    for path, document in json_documents.items():
        if isinstance(document, dict) and document.get("operation") == RUNTIME_OPERATION_NAMES["native_assembly"]:
            if path not in referenced_source_maps and len(candidates) > 1:
                invalid(f"Unscoped native-assembly evidence in a multi-candidate package: {path}")
        if isinstance(document, dict) and document.get("operation") == RUNTIME_OPERATION_NAMES["catalog_compile"]:
            if path not in referenced_compile_reports and len(candidates) > 1:
                invalid(f"Unscoped catalog-compile evidence in a multi-candidate package: {path}")
    return {"candidate_runtime_records_validated": validated, "scope": "candidate ID, source revision, full relative paths, packaged artifact roles and bytes, retained operation-record digests, explicit unbundled output identities, decoded facts, bundle inventory, appearance outcomes, compile target and exact byte digests; omitted bytes are not inspected, and operation records are consistency evidence rather than execution attestation"}


def _validate_content_contract(manifest: dict, read_member, *, validation_scope: str = "production") -> dict:
    """Check manifest artifact roles against decoded bytes and cross-file evidence."""
    if validation_scope not in {"production", "historical-archive"}:
        raise StudioError("validation-scope-invalid", "Content validation scope must be production or historical-archive")
    files = {item["path"]: item for item in manifest["files"]}
    if validation_scope == "historical-archive" and len(manifest.get("candidates", [])) == 1:
        legacy_records = []
        for path, item in files.items():
            if item.get("role") != "validation-record" or not path.casefold().endswith(".json"):
                continue
            document = _load_json(read_member(path, MAX_MANIFEST_BYTES), f"Historical validation JSON {path}")
            if isinstance(document, dict) and document.get("contract_version") == "s2a-fixture-validation-1.0" and sha256_bytes(read_member(path, MAX_MANIFEST_BYTES)) in HISTORICAL_LEGACY_FIXTURE_DIGESTS:
                legacy_records.append(path)
        if len(legacy_records) == 1:
            for path, item in list(files.items()):
                if item.get("role") == "appiconset-file" and path.casefold().endswith((".car", ".plist")):
                    files[path] = {**item, "role": "validation-record"}
    icon_roots: dict[str, list[str]] = {}
    car_paths: list[str] = []
    plist_paths: list[str] = []
    json_documents: dict[str, object] = {}
    image_facts: dict[str, dict] = {}
    plist_documents: dict[str, dict] = {}
    from .png import inspect_png

    v11_candidates = set()
    for candidate in manifest.get("candidates", []):
        runtime_ref = candidate.get("runtime_evidence")
        evidence = None
        if isinstance(runtime_ref, dict) and set(runtime_ref) == {"inline"}:
            evidence = runtime_ref.get("inline")
        elif isinstance(runtime_ref, dict) and set(runtime_ref) == {"path", "sha256"}:
            runtime_path = runtime_ref.get("path")
            runtime_file = files.get(runtime_path)
            if runtime_file and runtime_file.get("candidate_id") == candidate.get("candidate_id") and runtime_file.get("role") == "validation-record":
                evidence = _load_json(read_member(runtime_path, MAX_MANIFEST_BYTES), f"Candidate runtime evidence {runtime_path}")
        if isinstance(evidence, dict) and evidence.get("contract_version") == RUNTIME_EVIDENCE_VERSION_11:
            v11_candidates.add(candidate.get("candidate_id"))

    for path, item in files.items():
        role = item["role"]
        lower = path.casefold()
        if role in {"native-preview", "conventional-square-png"} and not lower.endswith(".png"):
            raise StudioError("artifact-type-mismatch", f"{role} must be delivered as a standard PNG file: {path}")
        if lower.endswith(".png"):
            data = read_member(path, 64 * 1024 * 1024)
            try:
                facts = inspect_png(data)
            except StudioError as exc:
                if exc.code != "unsupported-format" or item.get("candidate_id") not in v11_candidates:
                    raise
                facts = inspect_png(data, allow_optional_plte=True)
            image_facts[path] = facts
            if role == "native-preview" and (facts["width"], facts["height"]) != (1024, 1024):
                raise StudioError("artifact-facts-mismatch", f"Native preview must be 1024x1024: {path}")
            if role == "conventional-square-png":
                expected = item.get("facts") or {}
                if (facts["width"], facts["height"]) != (1024, 1024) or facts["alpha_channel"] or facts["trns_chunk"] or not facts["fully_opaque"]:
                    raise StudioError("artifact-facts-mismatch", f"Conventional PNG bytes are not an opaque 1024x1024 RGB image: {path}")
                actual = {"width": facts["width"], "height": facts["height"], "bit_depth": facts["bit_depth"], "alpha_channel": facts["alpha_channel"], "trns_chunk": facts["trns_chunk"]}
                if any(expected.get(key) != value for key, value in actual.items()):
                    raise StudioError("artifact-facts-mismatch", f"Conventional PNG manifest facts differ from decoded bytes: {path}")
                if facts["color_profile"] == "sRGB-chunk" and expected.get("color_profile") not in {"known", "assumed"}:
                    raise StudioError("artifact-facts-mismatch", f"Manifest misclassifies an explicit sRGB tag: {path}")
                if facts["color_profile"] in {"embedded-icc", "untagged"} and expected.get("color_profile") != "unknown":
                    raise StudioError("artifact-facts-mismatch", f"Manifest overstates an unvalidated PNG profile: {path}")
            elif item.get("facts") is not None:
                expected = item["facts"]
                actual = {"width": facts["width"], "height": facts["height"], "bit_depth": facts["bit_depth"], "alpha_channel": facts["alpha_channel"], "trns_chunk": facts["trns_chunk"]}
                if any(expected.get(key) is not None and expected.get(key) != value for key, value in actual.items()):
                    raise StudioError("artifact-facts-mismatch", f"Recorded PNG facts differ from decoded bytes: {path}")
                if expected.get("color_profile") == "known" and facts["color_profile"] != "sRGB-chunk":
                    raise StudioError("artifact-facts-mismatch", f"Manifest claims a known PNG profile without an explicit sRGB tag: {path}")
        if role == "native-icon-file":
            parts = PurePosixPath(path).parts
            roots = ["/".join(parts[:index + 1]) for index, part in enumerate(parts) if part.endswith(".icon")]
            if len(roots) != 1 or path not in {f"{roots[0]}/icon.json"} and not path.startswith(f"{roots[0]}/Assets/"):
                raise StudioError("native-bundle-invalid", f"Native bundle file is outside the observed .icon inventory: {path}")
            icon_roots.setdefault(roots[0], []).append(path)
        if role == "validation-record" and lower.endswith(".json"):
            json_documents[path] = _load_json(read_member(path, MAX_MANIFEST_BYTES), f"Validation JSON {path}")
        if role == "validation-record" and lower.endswith(".plist"):
            try:
                value = plistlib.loads(read_member(path, 16 * 1024 * 1024))
            except (plistlib.InvalidFileException, ValueError, OverflowError):
                raise StudioError("operation-evidence-invalid", f"Validation plist is malformed: {path}") from None
            if not isinstance(value, dict):
                raise StudioError("operation-evidence-invalid", f"Validation plist root must be a dictionary: {path}")
            plist_documents[path] = value
            plist_paths.append(path)
        if role == "validation-record" and lower.endswith(".car"):
            header = read_member(path, 8, prefix=True)
            if not header.startswith(b"BOMStore"):
                raise StudioError("artifact-type-mismatch", f"Compiled asset catalog does not have the Apple BOMStore container signature: {path}")
            car_paths.append(path)
        if role == "appiconset-file":
            # The actual app-icon-set validator below requires a Contents.json record.
            pass

    if icon_roots:
        from .native import validate_icon_document
        for root, paths in icon_roots.items():
            document_path = f"{root}/icon.json"
            if document_path not in files or files[document_path]["role"] != "native-icon-file":
                raise StudioError("native-bundle-invalid", f"Native bundle lacks its declared icon.json: {root}")
            document = _load_json(read_member(document_path, MAX_MANIFEST_BYTES), f"Native icon JSON {document_path}")
            bundle_files = [path for path in paths if path.startswith(f"{root}/")]
            bundle_size = sum(files[path]["size_bytes"] for path in bundle_files)
            if bundle_size > 64 * 1024 * 1024:
                raise StudioError("limit-exceeded", f"Native Icon Composer bundle exceeds the 64 MiB aggregate limit: {root}")
            asset_paths = {PurePosixPath(path).name for path in bundle_files if path.startswith(f"{root}/Assets/")}
            validate_icon_document(document, asset_paths, lambda name: read_member(f"{root}/Assets/{name}", 64 * 1024 * 1024))

    if "appiconset-file" in {item["role"] for item in files.values()}:
        roots = {"/".join(PurePosixPath(path).parts[:index + 1]) for path, item in files.items() if item["role"] == "appiconset-file" for index, part in enumerate(PurePosixPath(path).parts) if part.endswith(".appiconset")}
        for path, item in files.items():
            if item["role"] != "appiconset-file":
                continue
            parts = PurePosixPath(path).parts
            matches = ["/".join(parts[:index + 1]) for index, part in enumerate(parts) if part.endswith(".appiconset")]
            if len(matches) != 1 or path == matches[0]:
                raise StudioError("appiconset-invalid", f"App icon set file must be inside exactly one .appiconset root: {path}")
            root = matches[0]
            owner = item.get("candidate_id")
            if any(record.get("candidate_id") != owner or record.get("role") != "appiconset-file" for name, record in files.items() if name.startswith(f"{root}/")):
                raise StudioError("appiconset-invalid", f"App icon set root contains a cross-candidate or misclassified file: {root}")
        for root in roots:
            contents = f"{root}/Contents.json"
            if contents not in files or files[contents].get("role") != "appiconset-file":
                raise StudioError("appiconset-invalid", f"App icon set is missing Contents.json: {root}")
            document = _load_json(read_member(contents, MAX_MANIFEST_BYTES), f"App icon set Contents.json {contents}")
            if not isinstance(document, dict) or not isinstance(document.get("images"), list):
                raise StudioError("appiconset-invalid", f"App icon set Contents.json has no images array: {contents}")
            references = set()
            for entry in document["images"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str) or Path(entry["filename"]).name != entry["filename"]:
                    raise StudioError("appiconset-invalid", f"App icon set image record is malformed: {contents}")
                references.add(entry["filename"])
            actual = {PurePosixPath(path).name for path, item in files.items() if item["role"] == "appiconset-file" and path.startswith(f"{root}/") and path != contents}
            if references != actual:
                raise StudioError("appiconset-invalid", f"App icon set references do not match its inventoried image files: {root}")

    icon_hashes = []
    for root in icon_roots:
        bundle_digest = hashlib.sha256()
        for name in sorted(item for item in files if item.startswith(f"{root}/")):
            relative = name[len(root) + 1:]
            bundle_digest.update(relative.encode("utf-8"))
            bundle_digest.update(b"\0")
            bundle_digest.update(bytes.fromhex(files[name]["sha256"]))
            bundle_digest.update(b"\n")
        icon_hashes.append((root, bundle_digest.hexdigest()))

    runtime_validation = _candidate_runtime_evidence(manifest, files, read_member, image_facts, json_documents, plist_documents, validation_scope=validation_scope)

    for path, document in json_documents.items():
        if isinstance(document, dict) and document.get("operation") == "icon.native-assemble.v1":
            if any(
                isinstance((runtime := _runtime_document_for_candidate(candidate, json_documents)), dict)
                and isinstance(runtime.get("operations"), dict)
                and isinstance(runtime["operations"].get("native_assembly"), dict)
                and isinstance(runtime["operations"]["native_assembly"].get("source_map"), dict)
                and runtime["operations"]["native_assembly"]["source_map"].get("path") == path
                for candidate in manifest.get("candidates", [])
            ):
                continue
            if len(manifest.get("candidates", [])) > 1:
                raise StudioError("operation-evidence-invalid", f"Native source map is not scoped by a candidate runtime record: {path}")
            if not manifest.get("candidates"):
                source = document.get("source_artwork", {})
                source_record = files.get(source.get("path")) if isinstance(source, dict) else None
                roots = list(icon_roots)
                if not source_record or source_record.get("sha256") != source.get("sha256") or len(roots) != 1:
                    raise StudioError("operation-evidence-invalid", f"Native source map does not bind to its listed source and bundle: {path}")
                layers = document.get("layers")
                if not isinstance(layers, list) or not layers:
                    raise StudioError("operation-evidence-invalid", f"Native source map has no layer inventory: {path}")
                for layer in layers:
                    source_file = files.get(layer.get("source_path"))
                    asset_path = f"{roots[0]}/Assets/{layer.get('asset')}"
                    if not source_file or source_file.get("sha256") != layer.get("source_sha256") or asset_path not in files or files[asset_path].get("sha256") != layer.get("source_sha256"):
                        raise StudioError("operation-evidence-invalid", f"Native source-map layer does not bind to listed source and bundle bytes: {path}")
                continue
            candidate = manifest["candidates"][0]
            candidate_files = {name: item for name, item in files.items() if item.get("candidate_id") == candidate["candidate_id"]}
            source = document.get("source_artwork", {})
            source_record = candidate_files.get(source.get("path")) if isinstance(source, dict) else None
            if not source_record or source_record.get("role") != "source-original" or source_record.get("sha256") != source.get("sha256"):
                raise StudioError("operation-evidence-invalid", f"Historical native source map does not bind to its candidate source: {path}")
            layers = document.get("layers")
            if not isinstance(layers, list) or not layers:
                raise StudioError("operation-evidence-invalid", f"Historical native source map has no layer provenance: {path}")
            candidate_roots = {"/".join(PurePosixPath(name).parts[:index + 1]) for name, item in candidate_files.items() if item.get("role") == "native-icon-file" for index, part in enumerate(PurePosixPath(name).parts) if part.endswith(".icon")}
            if len(candidate_roots) != 1:
                raise StudioError("operation-evidence-invalid", f"Historical source map has no unique candidate bundle: {path}")
            candidate_root = next(iter(candidate_roots))
            for layer in layers:
                source_file = candidate_files.get(layer.get("source_path"))
                if not source_file or source_file.get("role") != "source-original" or source_file.get("sha256") != layer.get("source_sha256"):
                    raise StudioError("operation-evidence-invalid", f"Historical source-map layer does not bind to its candidate source: {path}")
                native_asset = f"{candidate_root}/Assets/{layer.get('asset')}"
                if native_asset not in candidate_files or candidate_files[native_asset].get("sha256") != layer.get("source_sha256"):
                    raise StudioError("operation-evidence-invalid", f"Historical source-map layer does not bind to its candidate bundle asset: {native_asset}")

    for path, document in json_documents.items():
        if isinstance(document, dict) and document.get("contract_version") == "s2a-fixture-validation-1.0":
            if validation_scope == "historical-archive" and files.get(path, {}).get("sha256") in HISTORICAL_LEGACY_FIXTURE_DIGESTS:
                continue
            if validation_scope != "historical-archive":
                raise StudioError("operation-evidence-invalid", f"Legacy fixture validation is restricted to explicit historical archive inspection: {path}")
            if len(manifest.get("candidates", [])) != 1 or files.get(path, {}).get("sha256") not in HISTORICAL_LEGACY_FIXTURE_DIGESTS:
                raise StudioError("operation-evidence-invalid", f"Legacy fixture is not one of the immutable recognized historical records: {path}")
            candidate = manifest["candidates"][0]
            requested = document.get("requested_appearances")
            rendered = document.get("rendered_appearances")
            actual_rendered = [item["appearance"] for item in candidate.get("appearance_results", []) if item.get("status") == "rendered"]
            if (
                not isinstance(requested, list)
                or requested != rendered
                or requested != candidate.get("appearance_request", {}).get("ids")
                or requested != actual_rendered
                or document.get("delivery_state") != manifest.get("delivery_status")
                or document.get("owner_source_selection") != "pending"
                or document.get("owner_final_acceptance") != "pending"
            ):
                raise StudioError("operation-evidence-invalid", f"Immutable historical record disagrees with its candidate scope or owner state: {path}")
            continue

    compile_reports = [(path, doc) for path, doc in json_documents.items() if isinstance(doc, dict) and doc.get("operation") == "icon.catalog-compile.v1"]
    legacy_fixture_scope = validation_scope == "historical-archive" and any(
        isinstance(document, dict) and document.get("contract_version") == "s2a-fixture-validation-1.0"
        and files.get(path, {}).get("sha256") in HISTORICAL_LEGACY_FIXTURE_DIGESTS
        for path, document in json_documents.items()
    )
    historical_compile_reports_consistency_only = []
    for path, report in compile_reports:
        report_is_scoped = any(
            isinstance((runtime := _runtime_document_for_candidate(candidate, json_documents)), dict)
            and isinstance(runtime.get("operations"), dict)
            and isinstance(runtime["operations"].get("catalog_compile"), dict)
            and isinstance(runtime["operations"]["catalog_compile"].get("report"), dict)
            and runtime["operations"]["catalog_compile"]["report"].get("path") == path
            for candidate in manifest.get("candidates", [])
        )
        if report_is_scoped:
            continue
        if len(manifest.get("candidates", [])) > 1:
            raise StudioError("operation-evidence-invalid", f"Compile report is not scoped by a candidate runtime record: {path}")
        if not manifest.get("candidates"):
            continue
        candidate = manifest["candidates"][0]
        candidate_id = candidate["candidate_id"]
        candidate_files = {name: item for name, item in files.items() if item.get("candidate_id") == candidate_id}
        candidate_bundle_hashes = [value for root, value in icon_hashes if any(name.startswith(f"{root}/") and item.get("candidate_id") == candidate_id for name, item in files.items())]
        if legacy_fixture_scope and (not candidate_bundle_hashes or not all(key in report for key in ("toolchain", "assetutil_info", "assetutil_validation"))):
            historical_compile_reports_consistency_only.append(path)
            continue
        if not candidate_bundle_hashes:
            raise StudioError("operation-evidence-invalid", f"Compile report has no candidate-owned Icon Composer bundle: {path}")
        bundle_sha = report.get("input_icon_bundle_sha256")
        if bundle_sha not in candidate_bundle_hashes:
            raise StudioError("operation-evidence-invalid", f"Compile report is not bound to its candidate's packaged editable icon bundle: {path}")
        report_target = report.get("target")
        devices = report_target.get("target_devices") if isinstance(report_target, dict) else None
        platform_sdk = {"ios": "iphoneos", "ipados": "iphoneos", "macos": "macosx", "tvos": "appletvos", "watchos": "watchos", "visionos": "xros"}.get(str(manifest.get("target", {}).get("platform", "")).casefold())
        target = {
            "platform": manifest.get("target", {}).get("platform"),
            "device_family": manifest.get("target", {}).get("device_family"),
            "minimum_os": manifest.get("target", {}).get("minimum_os"),
            "sdk": platform_sdk,
            "target_devices": devices,
        }
        target_devices = _check_compile_target(target, report_target, manifest.get("target", {}), candidate_id, require_report_target=True)
        _validate_successful_compile_evidence(
            path,
            report,
            candidate_id=candidate_id,
            bundle_sha256=bundle_sha,
            source_revision_id=candidate["source"]["revision_id"],
            target_devices=target_devices,
            app_icon_name=report.get("app_icon_name"),
            candidate_files=candidate_files,
            plist_documents=plist_documents,
        )

    for path, document in json_documents.items():
        if isinstance(document, dict) and document.get("contract_version") == "s2a-fixture-validation-1.0":
            if validation_scope == "historical-archive" and files.get(path, {}).get("sha256") in HISTORICAL_LEGACY_FIXTURE_DIGESTS:
                continue
            if document.get("engineering_validation") != "passed" or document.get("owner_final_acceptance") != "pending":
                raise StudioError("operation-evidence-invalid", f"Fixture validation record must separate engineering success from pending owner acceptance: {path}")
            conventionals = [name for name, item in files.items() if item["role"] == "conventional-square-png"]
            if len(conventionals) != 1 or document.get("conventional_png", {}).get("sha256") != files[conventionals[0]]["sha256"]:
                raise StudioError("operation-evidence-invalid", f"Fixture validation record does not bind its conventional output: {path}")
            requested = document.get("requested_appearances")
            results = document.get("appearance_results")
            if not isinstance(requested, list) or not isinstance(results, list) or [item.get("appearance") for item in results if isinstance(item, dict)] != requested:
                raise StudioError("operation-evidence-invalid", f"Fixture validation record does not preserve requested appearance order: {path}")

    return {"png_files_decoded": len(image_facts), "native_bundles_verified": len(icon_roots), "json_evidence_parsed": len(json_documents), "plist_evidence_parsed": len(plist_paths), "compiled_catalog_containers": len(car_paths), "candidate_runtime_evidence": runtime_validation, "validation_scope": validation_scope, "historical_compile_reports_consistency_only": historical_compile_reports_consistency_only, "scope": "content types, decoded PNG facts, candidate-scoped Icon Composer references, recorded compile evidence consistency and package structure; not independent proof that Apple tools executed"}


def _type_ok(value: object, expected: str) -> bool:
    return {
        "object": lambda x: isinstance(x, dict),
        "array": lambda x: isinstance(x, list),
        "string": lambda x: isinstance(x, str),
        "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
        "number": lambda x: isinstance(x, (int, float)) and not isinstance(x, bool),
        "boolean": lambda x: isinstance(x, bool),
        "null": lambda x: x is None,
    }[expected](value)


def _finite_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_schema_value(value: object, schema: dict, root_schema: dict | None = None, location: str = "$", errors: list[str] | None = None) -> list[str]:
    """Implement the Draft 2020-12 keywords used by the bundled manifest schema."""
    if errors is None:
        errors = []
    root_schema = root_schema or schema
    if "$ref" in schema:
        ref = schema["$ref"]
        if not isinstance(ref, str) or not ref.startswith("#/"):
            errors.append(f"{location}: only local JSON Schema references are supported")
            return errors
        target: object = root_schema
        for part in ref[2:].split("/"):
            target = target.get(part) if isinstance(target, dict) else None
        if not isinstance(target, dict):
            errors.append(f"{location}: unresolved schema reference {ref}")
            return errors
        return validate_schema_value(value, target, root_schema, location, errors)
    for subschema in schema.get("allOf", []):
        validate_schema_value(value, subschema, root_schema, location, errors)
    if "oneOf" in schema:
        outcomes = []
        for subschema in schema["oneOf"]:
            local = validate_schema_value(value, subschema, root_schema, location, [])
            outcomes.append(not local)
        if sum(outcomes) != 1:
            errors.append(f"{location}: value must match exactly one oneOf schema")
    if "not" in schema and not validate_schema_value(value, schema["not"], root_schema, location, []):
        errors.append(f"{location}: value matches a forbidden schema")
    if "if" in schema:
        branch = "then" if not validate_schema_value(value, schema["if"], root_schema, location, []) else "else"
        if branch in schema:
            validate_schema_value(value, schema[branch], root_schema, location, errors)
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, kind) for kind in types):
            errors.append(f"{location}: expected type {types}")
            return errors
    if "const" in schema and value != schema["const"]:
        errors.append(f"{location}: expected constant {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{location}: value is outside enum")
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{location}: missing required property {name}")
        properties = schema.get("properties", {})
        for name, child in value.items():
            if name in properties:
                validate_schema_value(child, properties[name], root_schema, f"{location}.{name}", errors)
            elif schema.get("additionalProperties") is False:
                errors.append(f"{location}: unexpected property {name}")
            elif isinstance(schema.get("additionalProperties"), dict):
                validate_schema_value(child, schema["additionalProperties"], root_schema, f"{location}.{name}", errors)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{location}: fewer than minItems")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{location}: more than maxItems")
        if schema.get("uniqueItems") and len({json.dumps(item, sort_keys=True, ensure_ascii=False) for item in value}) != len(value):
            errors.append(f"{location}: array items are not unique")
        if isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                validate_schema_value(item, schema["items"], root_schema, f"{location}[{index}]", errors)
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            errors.append(f"{location}: shorter than minLength")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            errors.append(f"{location}: string does not match required pattern")
        if schema.get("format") == "date":
            try:
                dt.date.fromisoformat(value)
            except ValueError:
                errors.append(f"{location}: invalid date format")
        if schema.get("format") == "date-time":
            try:
                dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                errors.append(f"{location}: invalid date-time format")
    if isinstance(value, float) and not _finite_number(value):
        errors.append(f"{location}: non-finite JSON number")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{location}: value is below minimum")
    supported = {"$ref", "allOf", "oneOf", "not", "if", "then", "else", "type", "const", "enum", "required", "properties", "additionalProperties", "items", "minItems", "maxItems", "uniqueItems", "minLength", "pattern", "format", "minimum", "title", "description"}
    unknown = set(schema) - supported - {"$schema", "$defs"}
    if unknown:
        errors.append(f"{location}: unsupported schema keyword(s): {', '.join(sorted(unknown))}")
    return errors


def validate_manifest(document: object, skill_root: Path | None = None, *, actual_package: bool = False) -> dict:
    if not isinstance(document, dict):
        raise StudioError("manifest-invalid", "Manifest root must be an object")
    base = skill_root or Path(__file__).resolve().parents[2]
    schema_path = base / "references" / "manifest-v1.schema.json"
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise StudioError("schema-unavailable", "Bundled S1 manifest schema is missing or malformed") from None
    errors = validate_schema_value(document, schema)
    if errors:
        raise StudioError("manifest-schema-invalid", errors[0], {"count": len(errors)})
    try:
        check_manifest(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise StudioError("manifest-contract-invalid", str(exc)) from None
    if actual_package and document.get("example_only") is not False:
        raise StudioError("example-manifest-rejected", "example_only=true cannot pass actual package validation")
    return {"json_schema": "bundled Draft 2020-12 supported-keyword validator passed", "s1_cross_field": "canonical Skill implementation passed", "example_only": document["example_only"]}


def _walk_package(directory: Path, manifest: dict) -> tuple[list[tuple[str, Path]], int]:
    listed = {item["path"]: item for item in manifest["files"]}
    if len(listed) != len(manifest["files"]) or len(listed) > MAX_PACKAGE_FILES:
        raise StudioError("package-file-limit", "Manifest has duplicate paths or exceeds 2000 listed files")
    actual: dict[str, Path] = {}
    actual_directories: set[str] = set()
    total = 0
    for path in directory.rglob("*"):
        rel = path.relative_to(directory).as_posix()
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            raise StudioError("package-special-file", f"Package contains a symlink or special file: {rel}")
        if stat.S_ISDIR(mode):
            portable_relative(rel)
            actual_directories.add(rel)
            continue
        if rel == "manifest.json":
            continue
        portable_relative(rel)
        if rel in actual:
            raise StudioError("package-path-collision", f"Duplicate package path: {rel}")
        if rel not in listed:
            raise StudioError("package-unlisted-file", f"Unlisted package file: {rel}")
        digest, size = sha256_file(path, MAX_PACKAGE_MEMBER_BYTES)
        total += size
        if total > MAX_PACKAGE_BYTES:
            raise StudioError("package-size-limit", "Package exceeds the 512 MiB expanded-size limit")
        expected = listed[rel]
        if digest != expected["sha256"] or size != expected["size_bytes"]:
            raise StudioError("package-file-integrity", f"Listed size or SHA-256 differs for {rel}")
        actual[rel] = path
    missing = set(listed) - set(actual)
    if missing:
        raise StudioError("package-missing-file", f"Manifest lists missing file(s): {', '.join(sorted(missing)[:8])}")
    expected_directories = {
        "/".join(parts[:index])
        for item in listed.values()
        for parts in [PurePosixPath(item["path"]).parts]
        for index in range(1, len(parts))
    }
    unexpected_directories = actual_directories - expected_directories
    if unexpected_directories:
        raise StudioError("package-unlisted-directory", f"Package contains unlisted empty or extra directory: {sorted(unexpected_directories)[0]}")
    manifest_path = directory / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise StudioError("package-manifest-missing", "Package root must contain a regular manifest.json")
    manifest_bytes = read_bounded(manifest_path, MAX_MANIFEST_BYTES)
    if total + len(manifest_bytes) > MAX_PACKAGE_BYTES:
        raise StudioError("package-size-limit", "Package and manifest exceed the 512 MiB expanded-size limit")
    return sorted(actual.items()), total


def _verify_zip(path: Path, expected_paths: set[str] | None = None, expected_files: dict[str, dict] | None = None, expected_manifest: dict | None = None, *, validation_scope: str = "production") -> dict:
    size = path.stat().st_size
    if size > MAX_ZIP_BYTES:
        raise StudioError("zip-size-limit", "ZIP exceeds the 512 MiB size limit")
    try:
        archive = zipfile.ZipFile(path, "r")
    except (OSError, zipfile.BadZipFile):
        raise StudioError("zip-invalid", "ZIP central directory is invalid") from None
    with archive:
        infos = archive.infolist()
        if not infos or len(infos) > MAX_PACKAGE_FILES + 1:
            raise StudioError("zip-entry-limit", "ZIP entry count is empty or exceeds the package limit")
        by_name = {}
        folded = set()
        total = 0
        for info in infos:
            name = info.filename
            portable_relative(name, allow_manifest=True)
            if name.endswith("/") or name.casefold() in folded or name in by_name:
                raise StudioError("zip-path-collision", f"ZIP contains a directory, duplicate or case collision: {name}")
            folded.add(name.casefold())
            mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(mode)
            if stat.S_ISLNK(mode) or file_type not in {0, stat.S_IFREG}:
                raise StudioError("zip-special-file", f"ZIP member is not a regular file: {name}")
            if info.flag_bits & 1:
                raise StudioError("zip-encrypted", "Encrypted ZIP members are unsupported")
            if info.file_size > MAX_PACKAGE_MEMBER_BYTES and name != "manifest.json":
                raise StudioError("zip-size-limit", f"ZIP member exceeds the 64 MiB per-file limit: {name}")
            if info.file_size and (info.compress_size == 0 or info.file_size / info.compress_size > MAX_ZIP_RATIO):
                raise StudioError("zip-ratio-limit", f"ZIP member compression ratio exceeds {MAX_ZIP_RATIO}:1: {name}")
            total += info.file_size
            if total > MAX_PACKAGE_BYTES:
                raise StudioError("zip-size-limit", "ZIP expanded size exceeds 512 MiB")
            by_name[name] = info
        folded_names = sorted((name.casefold(), name) for name in by_name)
        for index, (folded_name, name) in enumerate(folded_names):
            if any(next_folded.startswith(folded_name + "/") for next_folded, _ in folded_names[index + 1:]):
                raise StudioError("zip-path-conflict", f"ZIP file/directory prefix conflict: {name}")
        if "manifest.json" not in by_name or by_name["manifest.json"].file_size > MAX_MANIFEST_BYTES:
            raise StudioError("manifest-size-limit", "Zipped manifest exceeds 2 MiB")
        manifest_info = by_name["manifest.json"]
        with archive.open(manifest_info, "r") as member:
            manifest_bytes = member.read(MAX_MANIFEST_BYTES + 1)
        if len(manifest_bytes) != manifest_info.file_size or len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise StudioError("manifest-size-limit", "Zipped manifest expanded beyond its declared bounded size")
        document = _load_json(manifest_bytes, "Zipped manifest")
        validate_manifest(document, actual_package=True)
        manifest_files = {file["path"]: file for file in document["files"]}
        document_paths = set(manifest_files)
        if expected_paths is not None and document_paths != expected_paths:
            raise StudioError("zip-manifest-mismatch", "Zipped manifest paths differ from the filesystem-validated inventory")
        if expected_files is not None and manifest_files != expected_files:
            raise StudioError("zip-manifest-mismatch", "Zipped manifest file records differ from the filesystem-validated inventory")
        if expected_manifest is not None and document != expected_manifest:
            raise StudioError("zip-manifest-mismatch", "Zipped manifest identity differs from the full filesystem-validated manifest")
        expected_all = document_paths | {"manifest.json"}
        if set(by_name) != expected_all:
            missing = expected_all - set(by_name)
            extra = set(by_name) - expected_all
            raise StudioError("zip-entry-set-mismatch", f"ZIP entries differ from manifest; missing={sorted(missing)[:4]}, extra={sorted(extra)[:4]}")
        if total > MAX_PACKAGE_BYTES:
            raise StudioError("zip-size-limit", "ZIP expanded size, including manifest, exceeds 512 MiB")
        checked = {"manifest.json": sha256_bytes(manifest_bytes)}
        for name, info in by_name.items():
            if name == "manifest.json":
                continue
            digest = hashlib.sha256()
            count = 0
            with archive.open(info, "r") as member:
                while True:
                    chunk = member.read(1024 * 1024)
                    if not chunk:
                        break
                    count += len(chunk)
                    if count > info.file_size or count > MAX_PACKAGE_MEMBER_BYTES:
                        raise StudioError("zip-size-limit", f"ZIP member expanded past its declared size: {name}")
                    digest.update(chunk)
            expected = manifest_files[name]
            if count != expected["size_bytes"] or digest.hexdigest() != expected["sha256"]:
                raise StudioError("zip-file-integrity", f"ZIP member size or SHA-256 mismatch: {name}")
            checked[name] = digest.hexdigest()
        bad = archive.testzip()
        if bad is not None:
            raise StudioError("zip-crc-failed", f"ZIP CRC failed for {bad}")
        def read_member(name: str, limit: int = MAX_INPUT_BYTES, *, prefix: bool = False) -> bytes:
            info = by_name.get(name)
            if info is None or not prefix and info.file_size > limit:
                raise StudioError("artifact-size-limit", f"Artifact is missing or exceeds its content-validation limit: {name}")
            with archive.open(info, "r") as member:
                content = member.read(limit if prefix else limit + 1)
            if prefix:
                return content
            if len(content) != info.file_size or len(content) > limit:
                raise StudioError("artifact-size-limit", f"Artifact expanded beyond its content-validation limit: {name}")
            return content
        content_validation = _validate_content_contract(document, read_member, validation_scope=validation_scope)
        return {"entry_count": len(infos), "expanded_bytes": total, "verified_member_hashes": checked, "manifest_validation": "passed", "content_validation": content_validation, "validation_scope": validation_scope, "crc": "passed", "full_manifest_identity": "passed"}


def package_operation(root: Path, request: dict) -> dict:
    directory_name = request.get("directory")
    archive_name = request.get("archive")
    directory = checked_path(root, directory_name)
    destination = checked_path(root, archive_name, must_exist=False)
    if not directory.is_dir():
        raise StudioError("invalid-package-directory", "delivery.package.v1 expects a package directory")
    if destination == directory or directory in destination.parents:
        raise StudioError("invalid-package-output", "ZIP destination must be outside the input package directory")
    manifest_path = checked_path(root, f"{directory_name}/manifest.json", allow_manifest=True)
    raw = read_bounded(manifest_path, MAX_MANIFEST_BYTES)
    manifest = _load_json(raw, "Manifest")
    validation = validate_manifest(manifest, actual_package=True)
    files, expanded = _walk_package(directory, manifest)
    actual_paths = {name: path for name, path in files}
    def read_member(name: str, limit: int = MAX_INPUT_BYTES, *, prefix: bool = False) -> bytes:
        path = actual_paths[name]
        if prefix:
            with path.open("rb") as handle:
                return handle.read(limit)
        return read_bounded(path, limit)
    content_validation = _validate_content_contract(manifest, read_member)
    if destination.exists() or destination.is_symlink():
        raise StudioError("destination-exists", "Refusing to overwrite existing ZIP")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".ios-icon-package-", suffix=".zip", dir=destination.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    expected_files = {item["path"]: item for item in manifest["files"]}
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
            all_items = [("manifest.json", manifest_path)] + files
            for name, path in all_items:
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | 0o644) << 16
                with archive.open(info, "w") as member, path.open("rb") as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        member.write(chunk)
        readback = _verify_zip(temporary, set(expected_files), expected_files, manifest)
        try:
            os.link(temporary, destination, follow_symlinks=False)
        except FileExistsError:
            raise StudioError("destination-exists", "A concurrent writer created the requested ZIP path") from None
        temporary.unlink()
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    archive_sha, archive_bytes = sha256_file(destination, MAX_ZIP_BYTES)
    return {"status": "succeeded", "operation": "delivery.package.v1", "directory": directory_name, "archive": archive_name, "archive_sha256": archive_sha, "archive_bytes": archive_bytes, "file_count": len(files), "expanded_bytes": expanded + len(raw), "manifest_validation": validation, "content_validation": content_validation, "independent_readback": readback, "no_clobber": "atomic hard-link publication; concurrent destination creation fails"}


def verify_existing_archive_operation(root: Path, request: dict) -> dict:
    archive_name = request.get("archive")
    validation_scope = request.get("validation_scope", "production")
    if validation_scope not in {"production", "historical-archive"}:
        raise StudioError("validation-scope-invalid", "Existing-archive verification scope must be production or historical-archive")
    archive_path = checked_path(root, archive_name)
    readback = _verify_zip(archive_path, validation_scope=validation_scope)
    digest, size = sha256_file(archive_path, MAX_ZIP_BYTES)
    return {"status": "succeeded", "operation": "delivery.verify-existing.v1", "archive": archive_name, "archive_sha256": digest, "archive_bytes": size, "validation_scope": validation_scope, "independent_readback": readback, "note": "Verifies structure, decoded artifact types/facts, manifest consistency, recorded operation evidence bindings, hashes and CRC; historical-archive scope is read-only legacy compatibility and does not authorize new-package creation; no scope proves Apple tools executed or visual/owner acceptance."}
