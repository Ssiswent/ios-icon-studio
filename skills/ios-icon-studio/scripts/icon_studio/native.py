"""S0/F1-bounded semantic Icon Composer assembly, native rendering and actool."""

from __future__ import annotations

import json
import math
import os
import plistlib
import re
import shutil
import tempfile
import time
from pathlib import Path

from .capabilities import discover, tool_environment
from .png import inspect_png
from .safeio import StudioError, atomic_write_new, checked_path, publish_directory_exclusive, read_bounded, run_bounded, sha256_bytes, sha256_file


MAX_RENDER_APPEARANCES = 12
MAX_RENDER_SECONDS = 180
MAX_ICON_GROUPS = 32
MAX_ICON_LAYERS = 128
MAX_ICON_ASSET_BYTES = 64 * 1024 * 1024


def _bundle_digest(bundle: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    for path in sorted(item for item in bundle.rglob("*") if item.is_file()):
        rel = path.relative_to(bundle).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(bytes.fromhex(sha256_file(path, MAX_ICON_ASSET_BYTES)[0]))
        digest.update(b"\n")
    return digest.hexdigest()


def assemble_operation(root: Path, request: dict) -> dict:
    spec_name = request.get("spec")
    destination_name = request.get("directory")
    spec_path = checked_path(root, spec_name)
    destination = checked_path(root, destination_name, must_exist=False)
    if destination.exists() or destination.is_symlink():
        raise StudioError("destination-exists", "Assembly output already exists")
    try:
        from .delivery import _load_json
        spec = _load_json(read_bounded(spec_path, 2 * 1024 * 1024), "Native assembly spec")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise StudioError("malformed-request", "Native assembly spec must be UTF-8 JSON") from None
    _validate_icon_spec(spec)
    source_artwork_path = checked_path(root, spec["source_artwork"])
    source_artwork_bytes = read_bounded(source_artwork_path)
    source_artwork_facts = inspect_png(source_artwork_bytes)
    for group in spec["groups"]:
        for layer in group["layers"]:
            x, y, width, height = layer["source_region"]
            if x + width > source_artwork_facts["width"] or y + height > source_artwork_facts["height"]:
                raise StudioError("invalid-source-map", f"Source region is outside the original artwork: {layer['name']}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".ios-icon-assemble-", dir=destination.parent))
    try:
        icon_name = spec.get("document_name", "Icon")
        bundle = staging / f"{icon_name}.icon"
        assets = bundle / "Assets"
        assets.mkdir(parents=True)
        output_groups = []
        source_map = {"contract_version": "1.0", "operation": "icon.native-assemble.v1", "source_revision_id": spec["source_revision_id"], "source_artwork": {"path": spec["source_artwork"], "sha256": sha256_bytes(source_artwork_bytes), "facts": source_artwork_facts}, "layers": []}
        used_asset_names = set()
        total_asset_bytes = len(source_artwork_bytes)
        for group in spec["groups"]:
            out_group = {"name": group["name"], "layers": []}
            for layer in group["layers"]:
                source_rel = layer["source"]
                source_path = checked_path(root, source_rel)
                image_bytes = read_bounded(source_path)
                total_asset_bytes += len(image_bytes)
                if total_asset_bytes > MAX_ICON_ASSET_BYTES:
                    raise StudioError("limit-exceeded", "Native project source layers exceed the 64 MiB aggregate asset limit")
                image_facts = inspect_png(image_bytes)
                asset_name = layer.get("asset_name", Path(source_rel).name)
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\.png", asset_name) or asset_name.casefold() in used_asset_names:
                    raise StudioError("invalid-layer-name", "Asset names must be unique portable PNG basenames")
                used_asset_names.add(asset_name.casefold())
                (assets / asset_name).write_bytes(image_bytes)
                icon_layer = {"image-name": asset_name, "name": layer["name"], "glass": layer["glass"], "position": layer["position"]}
                for key in ("hidden-specializations", "fill-specializations"):
                    if key in layer:
                        icon_layer[key] = layer[key]
                out_group["layers"].append(icon_layer)
                source_map["layers"].append({"layer": layer["name"], "group": group["name"], "asset": asset_name, "source_path": source_rel, "source_sha256": sha256_bytes(image_bytes), "source_region": layer.get("source_region"), "semantic_role": layer["semantic_role"], "alpha_semantics": layer["alpha_semantics"], "position": layer["position"], "inferred": layer.get("inferred", False), "source_image_facts": {k: image_facts[k] for k in ("width", "height", "bit_depth", "color_type", "alpha_channel", "trns_chunk", "icc", "color_profile")}})
            out_group.update(group.get("material", {k: group[k] for k in ("refractivity", "shadow", "specular", "translucency") if k in group}))
            output_groups.append(out_group)
        icon_document = {"fill": spec["fill"], "supported-platforms": {"squares": spec.get("squares", "shared")}, "groups": output_groups}
        (bundle / "icon.json").write_text(json.dumps(icon_document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (staging / "source-map.json").write_text(json.dumps(source_map, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _validate_icon_bundle(bundle)
        publish_directory_exclusive(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    bundle_rel = f"{destination_name}/{icon_name}.icon"
    map_rel = f"{destination_name}/source-map.json"
    return {"status": "succeeded", "operation": "icon.native-assemble.v1", "icon_bundle": bundle_rel, "icon_bundle_sha256": _bundle_digest(destination / f"{icon_name}.icon"), "source_map": map_rel, "source_revision_id": spec["source_revision_id"], "layer_count": len(source_map["layers"]), "group_count": len(output_groups), "layers": source_map["layers"], "schema_subset": "S0/F1 observed icon.json raster groups, position, glass, hidden/fill specializations and material keys", "limitations": ["Semantic ownership and geometry are supplied explicitly; no flattened-image segmentation is attempted", "Only the reviewed raster-group schema subset is emitted"]}


def _validate_icon_spec(spec: object) -> None:
    if not isinstance(spec, dict) or spec.get("schema_version") != 1:
        raise StudioError("malformed-request", "Native spec requires schema_version=1")
    if set(spec) - {"schema_version", "document_name", "source_revision_id", "source_artwork", "fill", "squares", "groups"}:
        raise StudioError("unsupported-schema", "Native spec contains fields outside the reviewed subset")
    for field in ("document_name", "source_revision_id"):
        if not isinstance(spec.get(field), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", spec[field]):
            raise StudioError("malformed-request", f"Invalid {field}")
    if not isinstance(spec.get("source_artwork"), str) or not isinstance(spec.get("fill"), dict) or not isinstance(spec.get("groups"), list) or not spec["groups"] or len(spec["groups"]) > MAX_ICON_GROUPS:
        raise StudioError("malformed-request", "Native spec requires original source_artwork, fill and explicit semantic groups")
    _validate_fill(spec["fill"])
    names, layers = set(), set()
    layer_count = 0
    for group in spec["groups"]:
        if not isinstance(group, dict) or set(group) - {"name", "layers", "material", "refractivity", "shadow", "specular", "translucency"} or not isinstance(group.get("name"), str) or not group["name"].strip() or group["name"] in names:
            raise StudioError("malformed-request", "Semantic group names must be present and unique")
        names.add(group["name"])
        if not isinstance(group.get("layers"), list) or not group["layers"]:
            raise StudioError("malformed-request", f"Semantic group {group['name']} has no layers")
        material = group.get("material", {k: group[k] for k in ("refractivity", "shadow", "specular", "translucency") if k in group})
        if "material" in group and any(k in group for k in ("refractivity", "shadow", "specular", "translucency")):
            raise StudioError("malformed-request", "Specify group material either nested or directly, not both")
        if not isinstance(material, dict) or set(material) - {"refractivity", "shadow", "specular", "translucency"}:
            raise StudioError("unsupported-schema", "Group material settings are outside the reviewed S0/F1 subset")
        if "refractivity" in material:
            value = material["refractivity"]
            if not isinstance(value, dict) or set(value) != {"depth", "enabled", "strength"} or isinstance(value["depth"], bool) or not isinstance(value["depth"], int) or value["depth"] < 0 or not isinstance(value["enabled"], bool) or not _finite_number(value["strength"]) or value["strength"] < 0:
                raise StudioError("malformed-request", "refractivity must use nonnegative depth/strength and a boolean enabled flag")
        if "shadow" in material:
            value = material["shadow"]
            if not isinstance(value, dict) or set(value) != {"kind", "opacity"} or not isinstance(value["kind"], str) or not _finite_number(value["opacity"]) or not 0 <= value["opacity"] <= 1:
                raise StudioError("malformed-request", "shadow must declare kind and opacity in [0,1]")
        if "specular" in material and not isinstance(material["specular"], bool):
            raise StudioError("malformed-request", "specular must be boolean")
        if "translucency" in material:
            value = material["translucency"]
            if not isinstance(value, dict) or set(value) != {"enabled", "value"} or not isinstance(value["enabled"], bool) or not _finite_number(value["value"]) or not 0 <= value["value"] <= 1:
                raise StudioError("malformed-request", "translucency must declare a boolean and value in [0,1]")
        for layer in group["layers"]:
            required = ("name", "source", "semantic_role", "alpha_semantics", "source_region", "position")
            if not isinstance(layer, dict) or any(k not in layer for k in required):
                raise StudioError("malformed-request", "Every layer needs a name, source, semantic role, alpha semantics and position")
            if set(layer) - {"name", "source", "semantic_role", "alpha_semantics", "source_region", "position", "asset_name", "glass", "inferred", "hidden-specializations", "fill-specializations"}:
                raise StudioError("unsupported-schema", "Layer contains fields outside the reviewed Icon Composer subset")
            layer_count += 1
            if layer_count > MAX_ICON_LAYERS:
                raise StudioError("limit-exceeded", "Native spec exceeds the 128-layer limit")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", layer["name"]) or layer["name"] in layers:
                raise StudioError("invalid-layer-name", "Semantic layer names must be unique portable identifiers")
            layers.add(layer["name"])
            if not isinstance(layer["semantic_role"], str) or not layer["semantic_role"].strip() or not isinstance(layer["alpha_semantics"], str) or not layer["alpha_semantics"].strip():
                raise StudioError("malformed-request", "Semantic role and alpha semantics must be explicit")
            position = layer["position"]
            if not isinstance(position, dict) or set(position) != {"scale", "translation-in-points"} or not _finite_number(position.get("scale")) or position["scale"] <= 0 or not isinstance(position["translation-in-points"], list) or len(position["translation-in-points"]) != 2 or any(not _finite_number(v) for v in position["translation-in-points"]):
                raise StudioError("malformed-request", "Layer position requires positive scale and two translations")
            region = layer.get("source_region")
            if not isinstance(region, list) or len(region) != 4 or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in region) or region[2] == 0 or region[3] == 0:
                raise StudioError("malformed-request", "source_region must be a nonnegative [x,y,width,height] array")
            if "glass" not in layer or not isinstance(layer["glass"], bool) or not isinstance(layer.get("inferred", False), bool):
                raise StudioError("malformed-request", "glass and inferred flags must be booleans")
            for key in ("hidden-specializations", "fill-specializations"):
                if key in layer:
                    if not isinstance(layer[key], list):
                        raise StudioError("malformed-request", f"{key} must be a list")
                    for specialization in layer[key]:
                        if not isinstance(specialization, dict) or set(specialization) != {"appearance", "value"} or specialization["appearance"] not in {"dark", "tinted"}:
                            raise StudioError("malformed-request", f"Invalid {key} specialization")
                        if key == "hidden-specializations" and not isinstance(specialization["value"], bool):
                            raise StudioError("malformed-request", "hidden-specializations values must be booleans")
                        if key == "fill-specializations":
                            _validate_fill(specialization["value"])


def _finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_fill(value: object) -> None:
    if not isinstance(value, dict) or len(value) != 1:
        raise StudioError("unsupported-schema", "Only one explicit solid or two-stop linear-gradient fill is supported")
    if "solid" in value:
        colors = [value["solid"]]
    elif "linear-gradient" in value:
        colors = value["linear-gradient"]
        if not isinstance(colors, list) or len(colors) != 2:
            raise StudioError("malformed-request", "linear-gradient requires exactly two explicit color stops")
    else:
        raise StudioError("unsupported-schema", "Fill must use solid or linear-gradient")
    for color in colors:
        if not isinstance(color, str) or not color.startswith("extended-srgb:"):
            raise StudioError("malformed-request", "Fill colors must use explicit extended-srgb components")
        try:
            components = [float(item) for item in color.split(":", 1)[1].split(",")]
        except ValueError:
            raise StudioError("malformed-request", "Fill color contains a nonnumeric component") from None
        if len(components) != 4 or any(not math.isfinite(item) for item in components) or not 0 <= components[3] <= 1:
            raise StudioError("malformed-request", "Fill color requires four finite components and alpha in [0,1]")


def _validate_icon_bundle(bundle: Path) -> dict:
    if bundle.is_symlink() or not bundle.is_dir():
        raise StudioError("invalid-icon-bundle", "Icon bundle must be a regular directory")
    icon_file = bundle / "icon.json"
    if icon_file.is_symlink() or not icon_file.is_file():
        raise StudioError("invalid-icon-bundle", "Icon bundle is missing regular icon.json")
    try:
        from .delivery import _load_json
        doc = _load_json(read_bounded(icon_file, 2 * 1024 * 1024), "Icon Composer icon.json")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise StudioError("invalid-icon-bundle", "icon.json is invalid UTF-8 JSON") from None
    assets_dir = bundle / "Assets"
    if assets_dir.is_symlink() or not assets_dir.is_dir():
        raise StudioError("invalid-icon-bundle", "Icon bundle must contain an Assets directory")
    asset_paths = [path for path in assets_dir.iterdir() if path.is_file() and not path.is_symlink()]
    if sum(path.stat().st_size for path in asset_paths) > MAX_ICON_ASSET_BYTES:
        raise StudioError("limit-exceeded", "Native Icon Composer bundle assets exceed the 64 MiB aggregate limit")
    asset_names = {path.name for path in asset_paths}
    validate_icon_document(doc, asset_names, lambda name: read_bounded(assets_dir / name))
    allowed_relative = {Path("icon.json"), Path("Assets")}
    found = []
    for path in bundle.rglob("*"):
        if path.is_symlink() or (not path.is_dir() and not path.is_file()):
            raise StudioError("invalid-icon-bundle", "Icon bundle contains a symlink or special file")
        relative = path.relative_to(bundle)
        if relative.parts and relative.parts[0] == "Assets" and len(relative.parts) == 2 and path.is_file():
            allowed_relative.add(relative)
        elif relative not in allowed_relative:
            raise StudioError("invalid-icon-bundle", f"Icon bundle contains an unexpected path: {relative.as_posix()}")
        if path.is_file() and path.parent == assets_dir:
            found.append(path.name)
    if sorted(found) != sorted(asset_names):
        raise StudioError("invalid-icon-bundle", "Icon bundle asset inventory contains unexpected paths")
    return doc


def validate_icon_document(doc: object, asset_names: set[str], load_asset) -> dict:
    if not isinstance(doc, dict) or set(doc) - {"fill", "supported-platforms", "groups"} or not isinstance(doc.get("groups"), list) or not doc["groups"] or len(doc["groups"]) > MAX_ICON_GROUPS:
        raise StudioError("invalid-icon-bundle", "icon.json must contain a bounded semantic group document")
    _validate_fill(doc.get("fill"))
    platforms = doc.get("supported-platforms")
    if not isinstance(platforms, dict) or set(platforms) - {"squares"} or not isinstance(platforms.get("squares"), str):
        raise StudioError("invalid-icon-bundle", "Icon Composer supported-platforms must declare square support")
    refs, group_names, layer_names = [], set(), set()
    total_layers = 0
    for group in doc["groups"]:
        material_keys = {"refractivity", "shadow", "specular", "translucency"}
        if not isinstance(group, dict) or set(group) - ({"name", "layers"} | material_keys) or not isinstance(group.get("name"), str) or not group["name"].strip() or group["name"] in group_names or not isinstance(group.get("layers"), list) or not group["layers"]:
            raise StudioError("invalid-icon-bundle", "Icon Composer group has unknown fields, duplicate names or no layers")
        group_names.add(group["name"])
        for layer in group["layers"]:
            allowed = {"image-name", "name", "glass", "position", "hidden-specializations", "fill-specializations"}
            if not isinstance(layer, dict) or set(layer) - allowed or not {"image-name", "name", "glass", "position"}.issubset(layer):
                raise StudioError("invalid-icon-bundle", "Icon Composer layer fields are invalid or incomplete")
            image_name, name = layer["image-name"], layer["name"]
            if not isinstance(image_name, str) or Path(image_name).name != image_name or not image_name.endswith(".png") or image_name in refs or image_name not in asset_names:
                raise StudioError("invalid-icon-bundle", "Icon Composer image references must be unique, present PNG basenames")
            if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) or name in layer_names or not isinstance(layer["glass"], bool):
                raise StudioError("invalid-icon-bundle", "Icon Composer layer name or explicit glass intent is invalid")
            position = layer["position"]
            if not isinstance(position, dict) or set(position) != {"scale", "translation-in-points"} or not _finite_number(position.get("scale")) or position["scale"] <= 0 or not isinstance(position.get("translation-in-points"), list) or len(position["translation-in-points"]) != 2 or any(not _finite_number(v) for v in position["translation-in-points"]):
                raise StudioError("invalid-icon-bundle", "Icon Composer layer position is invalid")
            for key in ("hidden-specializations", "fill-specializations"):
                if key in layer:
                    values = layer[key]
                    if not isinstance(values, list) or len(values) > 2:
                        raise StudioError("invalid-icon-bundle", f"{key} must be a bounded list")
                    for item in values:
                        if not isinstance(item, dict) or set(item) != {"appearance", "value"} or item["appearance"] not in {"dark", "tinted"}:
                            raise StudioError("invalid-icon-bundle", f"{key} entry is malformed")
                        if key == "hidden-specializations" and not isinstance(item["value"], bool):
                            raise StudioError("invalid-icon-bundle", "Hidden specialization values must be boolean")
                        if key == "fill-specializations":
                            _validate_fill(item["value"])
            refs.append(image_name)
            layer_names.add(name)
            total_layers += 1
            if total_layers > MAX_ICON_LAYERS:
                raise StudioError("limit-exceeded", "Icon Composer document exceeds the 128-layer limit")
            inspect_png(load_asset(image_name))
        _validate_material_fields(group)
    if set(refs) != asset_names:
        raise StudioError("invalid-icon-bundle", "Icon Composer bundle contains unreferenced or missing asset files")
    return doc


def _validate_material_fields(group: dict) -> None:
    if "refractivity" in group:
        value = group["refractivity"]
        if not isinstance(value, dict) or set(value) != {"depth", "enabled", "strength"} or isinstance(value["depth"], bool) or not isinstance(value["depth"], int) or value["depth"] < 0 or not isinstance(value["enabled"], bool) or not _finite_number(value["strength"]) or value["strength"] < 0:
            raise StudioError("invalid-icon-bundle", "Icon Composer refractivity material is malformed")
    if "shadow" in group:
        value = group["shadow"]
        if not isinstance(value, dict) or set(value) != {"kind", "opacity"} or not isinstance(value["kind"], str) or not _finite_number(value["opacity"]) or not 0 <= value["opacity"] <= 1:
            raise StudioError("invalid-icon-bundle", "Icon Composer shadow material is malformed")
    if "specular" in group and not isinstance(group["specular"], bool):
        raise StudioError("invalid-icon-bundle", "Icon Composer specular material is malformed")
    if "translucency" in group:
        value = group["translucency"]
        if not isinstance(value, dict) or set(value) != {"enabled", "value"} or not isinstance(value["enabled"], bool) or not _finite_number(value["value"]) or not 0 <= value["value"] <= 1:
            raise StudioError("invalid-icon-bundle", "Icon Composer translucency material is malformed")


def _discover_renditions(renderer: str, bundle: Path, probe_output: Path, cwd: Path, design_generation: int, env: dict[str, str]) -> tuple[list[str], dict]:
    args = [renderer, str(bundle), "--export-image", "--output-file", str(probe_output), "--platform", "iOS", "--rendition", "__IOS_ICON_STUDIO_CAPABILITY_PROBE__", "--width", "1024", "--height", "1024", "--scale", "1", "--design-generation", str(design_generation)]
    result = run_bounded(args, cwd=cwd, timeout=30, env=env)
    text = result["stdout"] + result["stderr"]
    match = re.search(r"one of\s+(.+?)(?:\n|$)", text, re.IGNORECASE)
    if result["returncode"] == 0 or not match:
        raise StudioError("rendition-discovery-failed", "Renderer did not disclose supported rendition names in the invalid-name probe", {"exit_code": result["returncode"], "diagnostic": text[:1500]})
    names = re.findall(r"[“\"]([^”\"]+)[”\"]", match.group(1))
    names = [item for item in names if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", item)]
    if not names:
        raise StudioError("rendition-discovery-failed", "Renderer returned no parseable rendition names")
    return names, {"exit_code": result["returncode"], "diagnostic": text[:1500]}


def render_operation(root: Path, request: dict) -> dict:
    bundle_name, output_name = request.get("icon_bundle"), request.get("directory")
    bundle = checked_path(root, bundle_name)
    destination = checked_path(root, output_name, must_exist=False)
    _validate_icon_bundle(bundle)
    requested = request.get("appearances")
    if not isinstance(requested, list) or not requested or len(requested) > MAX_RENDER_APPEARANCES or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name) for name in requested) or len(requested) != len(set(requested)):
        raise StudioError("malformed-request", f"appearances must be 1-{MAX_RENDER_APPEARANCES} unique rendition identifiers")
    target = request.get("target", {})
    platform_name = target.get("platform", "iOS") if isinstance(target, dict) else "iOS"
    design_generation = target.get("design_generation", 27) if isinstance(target, dict) else 27
    if platform_name != "iOS" or design_generation not in {26, 27}:
        raise StudioError("unsupported-target", "This native renderer subset supports iOS and design generation 26 or 27")
    caps = discover(request.get("developer_directory"))
    renderer = caps.get("native_renderer", {})
    if renderer.get("status") != "available" or not renderer.get("path"):
        return {"status": "unavailable", "operation": "icon.native-render.v1", "requested_appearances": requested, "appearance_results": [{"appearance": item, "status": "unavailable", "output_path": None, "reason": "Verified Xcode-bundled Icon Composer renderer is unavailable"} for item in requested], "supported_appearances": [], "toolchain": renderer}
    developer = Path(caps["selected_developer_directory"])
    env = tool_environment(developer)
    input_bundle_sha256 = _bundle_digest(bundle)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".ios-icon-render-", dir=destination.parent))
    try:
        started = time.monotonic()
        deadline = started + MAX_RENDER_SECONDS
        supported, probe = _discover_renditions(renderer["path"], bundle, staging / "rendition-probe.png", staging, design_generation, env)
        try:
            (staging / "rendition-probe.png").unlink()
        except FileNotFoundError:
            pass
        results, files = [], []
        for appearance in requested:
            if appearance not in supported:
                results.append({"appearance": appearance, "status": "unsupported", "output_path": None, "reason": "The selected renderer did not advertise this appearance"})
                continue
            out_name = f"{appearance}-1024.png"
            out_path = staging / out_name
            args = [renderer["path"], str(bundle), "--export-image", "--output-file", str(out_path), "--platform", platform_name, "--rendition", appearance, "--width", "1024", "--height", "1024", "--scale", "1", "--design-generation", str(design_generation)]
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StudioError("render-time-limit", "The 180-second total native render budget was exhausted")
                command = run_bounded(args, cwd=staging, timeout=max(1, min(45, int(remaining))), env=env)
                if command["returncode"] != 0 or not out_path.is_file():
                    raise StudioError("render-failed", "Renderer did not produce an output PNG", {"exit_code": command["returncode"], "stderr": command["stderr"][:1000]})
                data = read_bounded(out_path)
                facts = inspect_png(data)
                if (facts["width"], facts["height"]) != (1024, 1024):
                    raise StudioError("render-output-invalid", "Native renderer output dimensions differ from requested 1024x1024")
                results.append({"appearance": appearance, "status": "rendered", "output_path": f"{output_name}/{out_name}", "reason": None})
                files.append({"path": f"{output_name}/{out_name}", "sha256": sha256_bytes(data), "size_bytes": len(data), "facts": facts, "elapsed_seconds": command["elapsed_seconds"], "input_icon_bundle_sha256": input_bundle_sha256})
            except StudioError as exc:
                results.append({"appearance": appearance, "status": "failed", "output_path": None, "reason": f"{exc.code}: {exc}"})
                try:
                    out_path.unlink()
                except FileNotFoundError:
                    pass
        successful = sum(item["status"] == "rendered" for item in results)
        status = "succeeded" if successful == len(requested) else "partial" if successful else "failed"
        if successful:
            publish_directory_exclusive(staging, destination)
        else:
            shutil.rmtree(staging, ignore_errors=True)
        return {"status": status, "operation": "icon.native-render.v1", "requested_appearances": requested, "supported_appearances": supported, "appearance_results": results, "files": files, "input_icon_bundle_sha256": input_bundle_sha256, "total_elapsed_seconds": round(time.monotonic() - started, 4), "toolchain": {"name": renderer["name"], "path": renderer["path"], "version": renderer["version"], "developer_directory": str(developer), "DEVELOPER_DIR_passed": True}, "rendition_probe": probe, "target": {"platform": platform_name, "design_generation": design_generation}, "limitations": ["Apple internal ictool CLI has no private/future-version stability guarantee", "Output existence, native PNG facts and hashes do not prove visual or owner acceptance"]}
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise


def _validate_assetutil_icon_registration(records: list, app_icon: str, devices: list[str]) -> dict:
    stack_records = [item for item in records if isinstance(item, dict) and item.get("AssetType") == "IconImageStack" and item.get("Name") == app_icon and isinstance(item.get("NameIdentifier"), int) and not isinstance(item.get("NameIdentifier"), bool) and isinstance(item.get("Layers"), list) and item.get("Layers") and isinstance(item.get("LayerCount"), int) and not isinstance(item.get("LayerCount"), bool) and 0 < item["LayerCount"] <= len(item["Layers"]) and item.get("CanvasWidth") == 1024 and item.get("CanvasHeight") == 1024 and any(isinstance(layer, dict) and layer.get("AssetType") == "IconGroup" for layer in item["Layers"])]
    stack_ids = {item["NameIdentifier"] for item in stack_records}
    assetutil_registrations = {}
    linked_stack_registrations = {}
    for device in devices:
        idiom = "pad" if device == "ipad" else "phone"
        target_images = [item for item in records if isinstance(item, dict) and item.get("AssetType") == "Icon Image" and item.get("Name") == app_icon and item.get("Idiom") == idiom]
        assetutil_registrations[device] = bool(target_images) and all(item.get("PixelWidth") == 1024 and item.get("PixelHeight") == 1024 and item.get("Scale") == 1 for item in target_images)
        linked_stack_registrations[device] = bool(target_images) and all(isinstance(item.get("NameIdentifier"), int) and not isinstance(item.get("NameIdentifier"), bool) and item["NameIdentifier"] in stack_ids for item in target_images)
    stack_registered = bool(stack_records)
    if not all(assetutil_registrations.values()) or not stack_registered or not all(linked_stack_registrations.values()):
        raise StudioError("icon-registration-missing", "Assets.car does not contain a linked icon image stack for every requested target idiom", {"assetutil_registrations": assetutil_registrations, "linked_stack_registrations": linked_stack_registrations, "stack_registered": stack_registered})
    return {"assetutil_device_registrations": assetutil_registrations, "assetutil_linked_stack_registrations": linked_stack_registrations, "icon_stack_registered": stack_registered}


def _canonical_assetutil_records(value: object) -> object:
    if isinstance(value, dict):
        return {key: _canonical_assetutil_records(item) for key, item in value.items() if key != "Timestamp"}
    if isinstance(value, list):
        return [_canonical_assetutil_records(item) for item in value]
    return value


def _canonical_assetutil_info_sha256(records: object) -> str:
    canonical = json.dumps(_canonical_assetutil_records(records), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return sha256_bytes(canonical)


def compile_operation(root: Path, request: dict) -> dict:
    bundle_name, output_name = request.get("icon_bundle"), request.get("directory")
    bundle = checked_path(root, bundle_name)
    destination = checked_path(root, output_name, must_exist=False)
    _validate_icon_bundle(bundle)
    app_icon = request.get("app_icon_name")
    minimum = request.get("minimum_deployment_target")
    devices = request.get("target_devices", ["iphone", "ipad"])
    if not isinstance(app_icon, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", app_icon):
        raise StudioError("malformed-request", "app_icon_name must be a portable identifier")
    if not isinstance(minimum, str) or not re.fullmatch(r"\d+(?:\.\d+){0,2}", minimum):
        raise StudioError("malformed-request", "minimum_deployment_target must be an explicit numeric version")
    if not isinstance(devices, list) or not devices or len(devices) != len(set(devices)) or any(item not in {"iphone", "ipad", "ipod"} for item in devices):
        raise StudioError("malformed-request", "target_devices must contain unique supported Apple device families")
    caps = discover(request.get("developer_directory"))
    if caps.get("catalog_compile", {}).get("status") != "available":
        return {"status": "unavailable", "operation": "icon.catalog-compile.v1", "reason": "Selected Xcode actool or assetutil is unavailable", "toolchain": caps.get("apple_tools")}
    developer = Path(caps["selected_developer_directory"])
    env = tool_environment(developer)
    input_bundle_sha256 = _bundle_digest(bundle)
    actool = str(developer / "usr" / "bin" / "actool")
    assetutil = caps["apple_tools"]["assetutil"]["path"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".ios-icon-compile-", dir=destination.parent))
    partial = staging / "partial.plist"
    deadline = time.monotonic() + MAX_COMPILE_SECONDS
    args = [actool, "--output-format", "human-readable-text", "--notices", "--warnings", "--errors", "--platform", "iphoneos", "--minimum-deployment-target", minimum]
    for device in devices:
        args.extend(["--target-device", device])
    args.extend(["--compile", str(staging), "--output-partial-info-plist", str(partial), "--app-icon", app_icon, str(bundle)])
    try:
        command = run_bounded(args, cwd=staging, timeout=max(1, min(120, int(deadline - time.monotonic()))), env=env)
        car = staging / "Assets.car"
        if command["returncode"] != 0 or not car.is_file() or not partial.is_file():
            raise StudioError("catalog-compile-failed", "actool did not produce both Assets.car and partial Info.plist", {"exit_code": command["returncode"], "stdout": command["stdout"][:3000], "stderr": command["stderr"][:3000]})
        with partial.open("rb") as handle:
            plist = plistlib.load(handle)
        device_registrations = {}
        for device in devices:
            plist_key = "CFBundleIcons~ipad" if device == "ipad" else "CFBundleIcons"
            registered_name = plist.get(plist_key, {}).get("CFBundlePrimaryIcon", {}).get("CFBundleIconName")
            device_registrations[device] = registered_name == app_icon
        if not all(device_registrations.values()):
            raise StudioError("icon-registration-missing", f"partial Info.plist does not register {app_icon} for every requested device", {"device_registrations": device_registrations})
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StudioError("tool-timeout", "The total 180-second isolated catalog validation budget was exhausted")
        validate = run_bounded([assetutil, "--validate-file", str(car)], cwd=staging, timeout=max(1, min(30, int(remaining))), env=env)
        if validate["returncode"] != 0:
            raise StudioError("asset-catalog-invalid", "assetutil --validate-file rejected Assets.car", {"stderr": validate["stderr"][:3000]})
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StudioError("tool-timeout", "The total 180-second isolated catalog validation budget was exhausted")
        info = run_bounded([assetutil, "--info", str(car)], cwd=staging, timeout=max(1, min(30, int(remaining))), env=env)
        if info["returncode"] != 0:
            raise StudioError("asset-catalog-info-failed", "assetutil --info failed", {"stderr": info["stderr"][:2000]})
        try:
            records = json.loads(info["stdout"])
        except json.JSONDecodeError:
            raise StudioError("asset-catalog-info-invalid", "assetutil --info did not return JSON") from None
        types = {}
        for item in records:
            if isinstance(item, dict) and isinstance(item.get("AssetType"), str):
                types[item["AssetType"]] = types.get(item["AssetType"], 0) + 1
        if types.get("IconGroup", 0) < 1 or types.get("IconImageStack", 0) < 1:
            raise StudioError("icon-registration-missing", "Assets.car lacks IconGroup or IconImageStack records")
        assetutil_registration = _validate_assetutil_icon_registration(records, app_icon, devices)
        report = {"operation": "icon.catalog-compile.v1", "status": "succeeded", "input_icon_bundle_sha256": input_bundle_sha256, "toolchain": {"xcode": caps["xcode"], "actool": caps["apple_tools"]["actool"], "assetutil": caps["apple_tools"]["assetutil"], "xcode_signature": caps["xcode_signature"], "developer_directory": str(developer), "DEVELOPER_DIR_passed": True}, "target": {"sdk": "iphoneos", "sdk_version": caps.get("iphoneos_sdk_version"), "minimum_deployment_target": minimum, "target_devices": devices}, "app_icon_name": app_icon, "registration": {"partial_plist_registered": True, "primary_icon_name": app_icon, "device_registrations": device_registrations, "asset_catalog_valid": True, "asset_type_counts": types, **assetutil_registration}, "command": {"arguments": args, "exit_code": command["returncode"], "elapsed_seconds": command["elapsed_seconds"]}, "assetutil_validation": {"exit_code": validate["returncode"], "elapsed_seconds": validate["elapsed_seconds"]}, "assetutil_info": {"exit_code": info["returncode"], "elapsed_seconds": info["elapsed_seconds"], "canonical_records_sha256": _canonical_assetutil_info_sha256(records), "canonicalization": "UTF-8 compact sorted-key JSON of assetutil records after omitting volatile Timestamp fields"}, "assets_car_sha256": sha256_file(car)[0], "assets_car_bytes": car.stat().st_size, "scope": "isolated asset catalog compilation and per-target registration only; no app target build, archive, signing, provisioning or installation"}
        report_path = staging / "compile-report.json"
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        publish_directory_exclusive(staging, destination)
        return report | {"status": "succeeded", "output_directory": output_name, "input_icon_bundle_sha256": input_bundle_sha256, "assets_car": f"{output_name}/Assets.car", "partial_info_plist": f"{output_name}/partial.plist", "compile_report": f"{output_name}/compile-report.json"}
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise


MAX_COMPILE_SECONDS = 180
