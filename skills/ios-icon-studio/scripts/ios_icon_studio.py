#!/usr/bin/env python3
"""Run one versioned iOS Icon Studio operation from a Skill-only copy."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from icon_studio.capabilities import discover
from icon_studio.delivery import _load_json, package_operation, verify_existing_archive_operation
from icon_studio.image_ops import compare_operation, inspect_operation, square_export_operation
from icon_studio.extract import layer_extract_operation
from icon_studio.layer_ops import layer_audit_operation, reference_composite_operation
from icon_studio.repair import region_repair_operation
from icon_studio.optimize import optimize_operation
from icon_studio.native import assemble_operation, compile_operation, render_operation
from icon_studio.safeio import StudioError, checked_path, read_bounded, workspace_root


OPERATIONS = {
    "runtime.capabilities.v1",
    "image.inspect.v1",
    "image.register-compare.v1",
    "image.reference-composite.v1",
    "icon.native-assemble.v1",
    "icon.native-render.v1",
    "icon.catalog-compile.v1",
    "image.square-export.v1",
    "delivery.package.v1",
    "delivery.verify-existing.v1",
    "image.layer-audit.v1",
    "image.layer-extract.v1",
    "image.region-repair.v1",
    "image.png-optimize.v1",
    "image.generate.v1",
}


def execute(root: Path, request: dict) -> dict:
    if not isinstance(request, dict):
        raise StudioError("malformed-request", "Request root must be a JSON object")
    allowed = {"contract_version", "request_id", "operation", "inputs", "outputs", "capabilities", "provenance"}
    if set(request) - allowed:
        raise StudioError("malformed-request", "Request contains unrecognized top-level fields")
    if request.get("contract_version") != "1.0":
        raise StudioError("unsupported-contract", "contract_version must be 1.0")
    request_id = request.get("request_id")
    operation = request.get("operation")
    if not isinstance(request_id, str) or not request_id or len(request_id) > 128 or any(ord(c) < 32 for c in request_id):
        raise StudioError("malformed-request", "request_id must be a nonempty string of at most 128 characters")
    if operation not in OPERATIONS:
        raise StudioError("unsupported-operation", f"Unknown operation: {operation!r}")
    inputs, outputs = request.get("inputs", {}), request.get("outputs", {})
    if not isinstance(inputs, dict) or not isinstance(outputs, dict):
        raise StudioError("malformed-request", "inputs and outputs must be objects")
    shadowed = set(inputs) & set(outputs)
    if shadowed:
        raise StudioError("malformed-request", "Input and output names must be disjoint", {"names": sorted(shadowed)})
    merged = dict(inputs)
    merged.update(outputs)
    if operation == "runtime.capabilities.v1":
        result = {"status": "succeeded", "operation": operation, "capabilities": discover(inputs.get("developer_directory"))}
    elif operation == "image.inspect.v1":
        result = inspect_operation(root, inputs.get("source"))
    elif operation == "image.register-compare.v1":
        result = compare_operation(root, inputs)
    elif operation == "image.reference-composite.v1":
        result = reference_composite_operation(root, merged)
    elif operation == "icon.native-assemble.v1":
        result = assemble_operation(root, merged)
    elif operation == "icon.native-render.v1":
        result = render_operation(root, merged)
    elif operation == "icon.catalog-compile.v1":
        result = compile_operation(root, merged)
    elif operation == "image.square-export.v1":
        result = square_export_operation(root, merged)
    elif operation == "delivery.package.v1":
        result = package_operation(root, merged)
    elif operation == "delivery.verify-existing.v1":
        result = verify_existing_archive_operation(root, inputs)
    elif operation == "image.layer-audit.v1":
        result = layer_audit_operation(root, merged)
    elif operation == "image.layer-extract.v1":
        result = layer_extract_operation(root, merged)
    elif operation == "image.png-optimize.v1":
        result = optimize_operation(root, merged)
    elif operation == "image.region-repair.v1":
        result = region_repair_operation(root, merged)
    else:
        result = {"status": "unavailable", "operation": operation, "reason": "Image generation is host-agent-owned; this script cannot discover or call host ImageGen or external providers"}
    status = result.get("status", "failed")
    return {"contract_version": "1.0", "request_id": request_id, "operation": operation, "status": status, "outputs": result, "error": None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, help="Task-owned workspace root")
    parser.add_argument("--request", required=True, help="Workspace-relative JSON request path")
    args = parser.parse_args()
    request_id, operation = None, None
    try:
        root = workspace_root(args.workspace)
        request_path = checked_path(root, args.request)
        raw = read_bounded(request_path, 2 * 1024 * 1024)
        request = _load_json(raw, "Request", error_code="malformed-request")
        request_id = request.get("request_id") if isinstance(request, dict) else None
        operation = request.get("operation") if isinstance(request, dict) else None
        result = execute(root, request)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["status"] in {"succeeded", "partial", "unavailable"} else 1
    except StudioError as exc:
        status = "unavailable" if exc.code.startswith(("unsupported", "profile-unknown", "atomic-directory-publish-unavailable")) else "failed"
        print(json.dumps({"contract_version": "1.0", "request_id": request_id, "operation": operation, "status": status, "outputs": None, "error": {"code": exc.code, "message": str(exc), "details": exc.details}}, ensure_ascii=False, sort_keys=True))
        return 1
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({"contract_version": "1.0", "request_id": request_id, "operation": operation, "status": "failed", "outputs": None, "error": {"code": "operation-failed", "message": str(exc)}}, ensure_ascii=False, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
