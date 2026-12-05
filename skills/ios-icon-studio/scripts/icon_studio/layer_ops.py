"""Bounded reference compositing and explicit layer-map diagnostics."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import struct
import tempfile
import time
from array import array
from pathlib import Path

from .delivery import _load_json
from .image_ops import _linear
from .png import decode_png, encode_png_samples, _read_chunks
from .safeio import StudioError, MAX_INPUT_BYTES, checked_path, publish_directory_exclusive, read_bounded, sha256_bytes


MAX_CANVAS = 2048
MAX_PIXELS = MAX_CANVAS * MAX_CANVAS
MAX_LAYERS = 16
MAX_OBJECTS = 16
MAX_MASKS = 32
MAX_WORKING_BYTES = 416 * 1024 * 1024
MAX_AGGREGATE_INPUT_BYTES = 128 * 1024 * 1024
MAX_RETAINED_METADATA_BYTES = 4 * 1024 * 1024
MAX_PUBLISHED_BYTES = 96 * 1024 * 1024
MAX_COMPOSITE_WORK = 33_554_432
MAX_AUDIT_WORK = 320_000_000
MAX_COMPONENTS = 4096
MAX_PROVISIONAL_LABELS = 8192
MAX_OPERATION_SECONDS = 180
MAX_CONTRACT_BYTES = 2 * 1024 * 1024
_HASH = re.compile(r"^[0-9a-f]{64}$")
_COLOR_CHUNKS = {b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"cICP", b"sBIT"}
_ALPHA_CLASSES = {"opaque", "antialiased-opaque", "translucent", "fade", "mixed"}


def _error(code: str, message: str, details: dict | None = None) -> None:
    raise StudioError(code, message, details)


def _keys(value: object, expected: set[str], label: str, code: str) -> dict:
    if not isinstance(value, dict) or set(value) != expected:
        _error(code, f"{label} must contain exactly: {', '.join(sorted(expected))}")
    return value


def _text(value: object, label: str, code: str, limit: int = 128) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(ch) < 32 for ch in value):
        _error(code, f"{label} must be a nonempty bounded string")
    return value


def _integer(value: object, label: str, code: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        _error(code, f"{label} must be an integer from {low} through {high}")
    return value


def _digest(value: object, label: str, code: str) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        _error(code, f"{label} must be a lowercase SHA-256 hex digest")
    return value


def _reference(value: object, label: str, code: str) -> dict:
    ref = _keys(value, {"path", "sha256"}, label, code)
    _text(ref["path"], f"{label}.path", code, 512)
    _digest(ref["sha256"], f"{label}.sha256", code)
    return ref


def _pinned_bytes(root: Path, value: object, label: str, code: str, limit: int = MAX_INPUT_BYTES,
                  deadline: float | None = None) -> tuple[str, bytes]:
    if deadline is not None:
        _check_time(deadline)
    ref = _reference(value, label, code)
    path = checked_path(root, ref["path"])
    data = read_bounded(path, limit)
    if deadline is not None:
        _check_time(deadline)
    actual = sha256_bytes(data)
    if actual != ref["sha256"]:
        _error("source-hash-mismatch", f"{label} SHA-256 does not match its pinned digest", {"path": ref["path"], "expected": ref["sha256"], "actual": actual})
    return ref["path"], data


def _pinned_json(root: Path, value: object, label: str, schema: str, code: str,
                 deadline: float | None = None) -> tuple[dict, str, str, int]:
    path, data = _pinned_bytes(root, value, label, code, MAX_CONTRACT_BYTES, deadline)
    document = _load_json(data, label, error_code=code)
    if deadline is not None:
        _check_time(deadline)
    if not isinstance(document, dict) or document.get("schema") != schema:
        _error(code, f"{label} schema must be {schema}")
    return document, path, sha256_bytes(data), len(data)


def _png(root: Path, ref: object, label: str, code: str, max_sample_bytes: int | None = None,
         expected_depth: int | None = None, expected_color_type: int | None = None,
         expected_dimensions: tuple[int, int] | None = None, max_metadata_bytes: int | None = None,
         deadline: float | None = None, max_pixel_count: int | None = None) -> dict:
    path, data = _pinned_bytes(root, ref, label, code, deadline=deadline)
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 33 and data[8:16] == b"\x00\x00\x00\rIHDR":
        width, height, depth, color_type, _, _, _ = struct.unpack_from(">IIBBBBB", data, 16)
        if width > MAX_CANVAS or height > MAX_CANVAS or width * height > MAX_PIXELS:
            _error("limit-exceeded", f"{label} exceeds the B1 2048-pixel side or pixel-count limit")
        if max_pixel_count is not None and width * height > max_pixel_count:
            _error("limit-exceeded", f"{label} dimensions exceed the remaining B1 work budget", {"pixel_count": width * height, "remaining_pixel_budget": max_pixel_count})
        if expected_depth is not None and depth != expected_depth:
            _error("incompatible-samples", f"{label} native bit depth differs from the other B1 inputs")
        if expected_color_type is not None and color_type != expected_color_type:
            _error("invalid-mask", f"{label} must use RGB color type")
        if expected_dimensions is not None and (width, height) != expected_dimensions:
            _error("invalid-mask", f"{label} dimensions must match its declared coordinate space")
        channels = 3 if color_type == 2 else 4 if color_type == 6 else None
        if channels is not None and depth in {8, 16} and max_sample_bytes is not None:
            estimated = width * height * channels * (depth // 8)
            if estimated > max_sample_bytes:
                _error("limit-exceeded", f"{label} decoded samples exceed the remaining B1 aggregate memory budget", {"estimated_bytes": estimated, "remaining_bytes": max_sample_bytes})
    if deadline is not None:
        _check_time(deadline)
    declared_metadata_bytes = 0
    position = 8
    chunk_index = 0
    while position + 12 <= len(data):
        chunk_index += 1
        if deadline is not None and chunk_index % 256 == 0:
            _check_time(deadline)
        chunk_length = struct.unpack_from(">I", data, position)[0]
        chunk_name = data[position + 4:position + 8]
        chunk_end = position + 12 + chunk_length
        if chunk_end > len(data):
            break
        if chunk_name in _COLOR_CHUNKS:
            declared_metadata_bytes += chunk_length
        position = chunk_end
    if max_metadata_bytes is not None and declared_metadata_bytes > max_metadata_bytes:
        _error("limit-exceeded", f"{label} retained color metadata exceeds the B1 metadata budget", {"estimated_bytes": declared_metadata_bytes, "remaining_bytes": max_metadata_bytes})
    facts, samples = decode_png(data)
    if deadline is not None:
        _check_time(deadline)
    if facts["orientation"] not in {None, 1}:
        _error("unsupported-orientation", f"{label} PNG orientation must be absent or 1")
    if facts["width"] > MAX_CANVAS or facts["height"] > MAX_CANVAS:
        _error("limit-exceeded", f"{label} exceeds the B1 2048-pixel side limit")
    chunks, _ = _read_chunks(data)
    if deadline is not None:
        _check_time(deadline)
    color_chunks = [(name, payload) for name, payload in chunks if name in _COLOR_CHUNKS]
    metadata_bytes = sum(len(payload) for _, payload in color_chunks)
    if max_metadata_bytes is not None and metadata_bytes > max_metadata_bytes:
        _error("limit-exceeded", f"{label} retained color metadata exceeds the B1 metadata budget")
    return {"path": path, "sha256": ref["sha256"], "facts": facts, "samples": samples,
            "chunks": color_chunks, "input_bytes": len(data), "metadata_bytes": metadata_bytes}


def _canvas(value: object, label: str, code: str) -> tuple[int, int]:
    canvas = _keys(value, {"width", "height"}, label, code)
    width = _integer(canvas["width"], f"{label}.width", code, 1, MAX_CANVAS)
    height = _integer(canvas["height"], f"{label}.height", code, 1, MAX_CANVAS)
    if width * height > MAX_PIXELS:
        _error("limit-exceeded", f"{label} pixel count exceeds the B1 limit")
    return width, height


def _metadata_key(record: dict) -> tuple:
    facts = record["facts"]
    values = {name: payload for name, payload in record["chunks"]}
    return (
        facts["icc"]["sha256"] if facts["icc"] else None,
        tuple((name, values.get(name)) for name in (b"cICP", b"sRGB", b"gAMA", b"cHRM")),
    )


def _metadata_output(record: dict) -> list[tuple[bytes, bytes]]:
    result = []
    for name, payload in record["chunks"]:
        if name not in _COLOR_CHUNKS or name == b"sBIT":
            continue
        result.append((name, payload))
    return result


def _validate_space(records: list[dict], space: str) -> None:
    if space == "unknown":
        return
    if not records:
        _error("invalid-layer-set", "At least one layer is required")
    identity = _metadata_key(records[0])
    if any(_metadata_key(record) != identity for record in records[1:]):
        _error("profile-incompatible", "Encoded reference inputs must have identical color-identity metadata")
    if any(record["facts"]["color_profile"] == "sRGB-chunk" and record["facts"]["srgb_metadata_consistent"] is not True for record in records):
        _error("profile-incompatible", "Inputs contain contradictory sRGB color metadata")
    if any(record["facts"]["icc"] is not None and record["facts"]["icc"]["color_space"] != "RGB " for record in records):
        _error("unsupported-profile", "B1 RGB samples require an RGB ICC profile; no profile conversion is performed")
    if space == "linear-srgb":
        for record in records:
            facts = record["facts"]
            if facts["color_profile"] != "sRGB-chunk" or facts["srgb_metadata_consistent"] is not True or facts["icc"] is not None:
                _error("profile-unknown", "Linear reference composition requires consistently tagged sRGB on every input")


def _validate_authority(space: str, authority: str, label: str, code: str) -> None:
    if space not in {"encoded", "linear-srgb", "unknown"}:
        _error(code, f"{label} must be encoded, linear-srgb, or unknown")
    allowed = {"user-confirmed", "agent-proposed", "unknown"}
    if authority not in allowed or (space == "unknown") != (authority == "unknown"):
        _error(code, f"{label} authority must agree with its declared compositing space")


def _layer_set(root: Path, ref: object, *, enforce_composite_work: bool = True,
               deadline: float | None = None, decode_images: bool = True) -> dict:
    code = "invalid-layer-set"
    document, path, digest, contract_bytes = _pinned_json(root, ref, "layer set", "ios-icon-studio-layer-set-1.0", code, deadline)
    _keys(document, {"schema", "canvas", "compositing_space", "space_authority", "layers"}, "layer set", code)
    width, height = _canvas(document["canvas"], "layer set canvas", code)
    space, authority = document["compositing_space"], document["space_authority"]
    _validate_authority(space, authority, "layer-set compositing-space", code)
    layers = document["layers"]
    if not isinstance(layers, list) or not 1 <= len(layers) <= MAX_LAYERS:
        _error("limit-exceeded", f"Layer set must contain 1 through {MAX_LAYERS} layers")
    source_refs = []
    prepared_layers = []
    layer_ids, object_ids = set(), set()
    for index, item in enumerate(layers):
        layer = _keys(item, {"id", "object_id", "source", "offset", "alpha_semantics"}, f"layer {index}", code)
        layer_id = _text(layer["id"], f"layer {index} id", code, 64)
        object_id = _text(layer["object_id"], f"layer {index} object_id", code, 64)
        if layer_id in layer_ids or object_id in object_ids:
            _error(code, "B1 requires unique layer IDs and a one-to-one layer/object mapping")
        layer_ids.add(layer_id)
        object_ids.add(object_id)
        if layer["alpha_semantics"] != "straight":
            _error("unsupported-alpha-semantics", "PNG inputs must declare straight alpha")
        offset = _keys(layer["offset"], {"x", "y"}, f"layer {layer_id} offset", code)
        x = _integer(offset["x"], f"layer {layer_id} offset.x", code, -MAX_CANVAS, MAX_CANVAS)
        y = _integer(offset["y"], f"layer {layer_id} offset.y", code, -MAX_CANVAS, MAX_CANVAS)
        source_ref = _reference(layer["source"], f"layer {index} source", code)
        source_refs.append(source_ref)
        prepared_layers.append({"id": layer_id, "object_id": object_id, "source": source_ref,
                               "offset": (x, y), "index": index})
    aggregate_input_bytes, largest_input_bytes = _aggregate_reference_bytes(
        root, source_refs, contract_bytes, contract_bytes, deadline if deadline is not None else time.monotonic() + MAX_OPERATION_SECONDS)
    work = width * height * len(layers)
    if enforce_composite_work and work > MAX_COMPOSITE_WORK:
        _error("limit-exceeded", "Layer-set canvas/layer work exceeds the deterministic B1 bound", {"work_units": work, "maximum": MAX_COMPOSITE_WORK})
    if not decode_images:
        return {"document": document, "path": path, "sha256": digest, "width": width, "height": height,
                "space": space, "authority": authority, "layers": prepared_layers, "depth": None,
                "object_ids": object_ids, "working_bytes": 0, "work_units": work,
                "intrinsic_pixels": 0, "input_bytes": aggregate_input_bytes,
                "largest_input_bytes": largest_input_bytes, "largest_sample_bytes": 0,
                "metadata_bytes": 0}
    maximum_work = MAX_COMPOSITE_WORK if enforce_composite_work else MAX_AUDIT_WORK
    records, retained_bytes = [], 0
    retained_metadata_bytes = 0
    intrinsic_pixels = 0
    largest_sample_bytes = 0
    common_depth = None
    for layer in prepared_layers:
        layer_id, object_id = layer["id"], layer["object_id"]
        encoded_input_bytes = checked_path(root, layer["source"]["path"]).stat().st_size
        layer_sample_budget = (MAX_WORKING_BYTES - retained_bytes - 3 * encoded_input_bytes -
                               MAX_RETAINED_METADATA_BYTES - 2 * 1024 * 1024) // 3
        record = _png(root, layer["source"], f"layer {layer_id}", code, layer_sample_budget, common_depth,
                      deadline=deadline, max_metadata_bytes=MAX_RETAINED_METADATA_BYTES - retained_metadata_bytes,
                      max_pixel_count=maximum_work - work - intrinsic_pixels)
        facts = record["facts"]
        if common_depth is None:
            common_depth = facts["bit_depth"]
        elif facts["bit_depth"] != common_depth:
            _error("incompatible-samples", "All B1 layers must use the same native sample depth")
        if facts["width"] * facts["height"] > MAX_PIXELS:
            _error("limit-exceeded", f"Layer {layer_id} exceeds the B1 pixel limit")
        retained_bytes += len(record["samples"])
        largest_sample_bytes = max(largest_sample_bytes, len(record["samples"]))
        retained_metadata_bytes += record["metadata_bytes"]
        intrinsic_pixels += facts["width"] * facts["height"]
        if retained_bytes > MAX_WORKING_BYTES:
            _error("limit-exceeded", "Decoded layer sample memory exceeds the B1 working-memory bound", {"bytes": retained_bytes, "maximum": MAX_WORKING_BYTES})
        record.update({"id": layer_id, "object_id": object_id, "offset": layer["offset"], "index": layer["index"]})
        records.append(record)
    if retained_bytes > MAX_WORKING_BYTES:
        _error("limit-exceeded", "Decoded layer sample memory exceeds the B1 working-memory bound", {"bytes": retained_bytes, "maximum": MAX_WORKING_BYTES})
    if retained_metadata_bytes > MAX_RETAINED_METADATA_BYTES:
        _error("limit-exceeded", "Layer-set retained color metadata exceeds the aggregate bound")
    _validate_space(records, space)
    return {"document": document, "path": path, "sha256": digest, "width": width, "height": height,
            "space": space, "authority": authority, "layers": records, "depth": common_depth,
            "object_ids": object_ids, "working_bytes": retained_bytes, "work_units": work,
            "intrinsic_pixels": intrinsic_pixels, "input_bytes": aggregate_input_bytes,
            "largest_input_bytes": largest_input_bytes, "largest_sample_bytes": largest_sample_bytes,
            "metadata_bytes": retained_metadata_bytes}


def _sample(record: dict, x: int, y: int) -> tuple[int, int, int, int]:
    facts, samples = record["facts"], record["samples"]
    depth, channels = facts["bit_depth"], facts["channels"]
    bps = depth // 8
    offset = (y * facts["width"] + x) * channels * bps
    if depth == 8:
        values = samples[offset:offset + channels]
        rgb = (values[0], values[1], values[2])
        alpha = values[3] if channels == 4 else (0 if facts["trns_rgb_key"] is not None and rgb == tuple(facts["trns_rgb_key"]) else 255)
    else:
        rgb = tuple((samples[offset + i * 2] << 8) | samples[offset + i * 2 + 1] for i in range(3))
        alpha = ((samples[offset + 6] << 8) | samples[offset + 7]) if channels == 4 else (0 if facts["trns_rgb_key"] is not None and rgb == tuple(facts["trns_rgb_key"]) else 65535)
    return rgb[0], rgb[1], rgb[2], alpha


def _half_up_ratio(numerator: int, denominator: int) -> int:
    return (2 * numerator + denominator) // (2 * denominator)


def _check_time(deadline: float) -> None:
    if time.monotonic() > deadline:
        _error("limit-exceeded", "B1 operation exceeded its cooperative 180-second time bound")


def _encode_srgb(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def _compose(layer_set: dict, deadline: float) -> tuple[bytearray, dict, list[tuple[bytes, bytes]]]:
    if layer_set["space"] == "unknown":
        _error("unsupported-compositing-space", "Unknown compositing space is facts-only and cannot produce a reference composite")
    width, height, depth = layer_set["width"], layer_set["height"], layer_set["depth"]
    scale = 255 if depth == 8 else 65535
    output = bytearray(width * height * 4 * (depth // 8))
    out_pos = 0
    layers = layer_set["layers"]
    for y in range(height):
        if y % 16 == 0:
            _check_time(deadline)
        for x in range(width):
            if layer_set["space"] == "encoded":
                premul = [0, 0, 0]
                alpha_num, denominator = 0, 1
                for layer in layers:
                    lx, ly = x - layer["offset"][0], y - layer["offset"][1]
                    facts = layer["facts"]
                    if lx < 0 or ly < 0 or lx >= facts["width"] or ly >= facts["height"]:
                        continue
                    red, green, blue, alpha = _sample(layer, lx, ly)
                    if alpha == 0:
                        continue
                    if alpha == scale:
                        premul, alpha_num, denominator = [red, green, blue], 1, 1
                        continue
                    inverse = scale - alpha
                    premul = [sample * alpha * denominator + inverse * premul[channel] for channel, sample in enumerate((red, green, blue))]
                    alpha_num = alpha * denominator + inverse * alpha_num
                    denominator *= scale
                if alpha_num:
                    out_alpha = _half_up_ratio(scale * alpha_num, denominator)
                    rgb = [_half_up_ratio(value, alpha_num) for value in premul] if out_alpha else [0, 0, 0]
                else:
                    rgb, out_alpha = (0, 0, 0), 0
            else:
                premul = [0.0, 0.0, 0.0]
                alpha_out = 0.0
                for layer in layers:
                    lx, ly = x - layer["offset"][0], y - layer["offset"][1]
                    facts = layer["facts"]
                    if lx < 0 or ly < 0 or lx >= facts["width"] or ly >= facts["height"]:
                        continue
                    red, green, blue, alpha_value = _sample(layer, lx, ly)
                    alpha = alpha_value / scale
                    if alpha == 0:
                        continue
                    transmission = 1.0 - alpha
                    colors = (_linear(red / scale), _linear(green / scale), _linear(blue / scale))
                    premul = [colors[c] * alpha + premul[c] * transmission for c in range(3)]
                    alpha_out = alpha + alpha_out * transmission
                out_alpha = min(scale, max(0, math.floor(alpha_out * scale + 0.5)))
                if alpha_out > 0:
                    rgb = [min(scale, max(0, math.floor(_encode_srgb(value / alpha_out) * scale + 0.5))) for value in premul]
                else:
                    rgb = [0, 0, 0]
                if out_alpha == 0:
                    rgb = [0, 0, 0]
            values = (*rgb, out_alpha)
            if depth == 8:
                output[out_pos:out_pos + 4] = bytes(values)
                out_pos += 4
            else:
                for value in values:
                    output[out_pos] = value >> 8
                    output[out_pos + 1] = value & 255
                    out_pos += 2
    metadata = _metadata_output(layers[0])
    return output, {"width": width, "height": height, "depth": depth}, metadata


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _checked_png(width: int, height: int, depth: int, color_type: int, samples: bytes,
                 metadata: list[tuple[bytes, bytes]], label: str, deadline: float) -> tuple[bytes, dict]:
    _check_time(deadline)
    encoded = encode_png_samples(width, height, depth, color_type, samples, metadata)
    _check_time(deadline)
    facts, reread = decode_png(encoded)
    _check_time(deadline)
    if reread != samples or (facts["width"], facts["height"], facts["bit_depth"], facts["color_type"]) != (width, height, depth, color_type):
        _error("output-validation-failed", f"{label} failed bounded PNG sample/header read-back")
    return encoded, facts


def _publish(root: Path, directory: object, files: dict[str, bytes], deadline: float) -> tuple[str, list[dict]]:
    _check_time(deadline)
    if not isinstance(directory, str):
        _error("unsafe-path", "outputs.directory must be a workspace-relative path")
    destination = checked_path(root, directory, must_exist=False)
    if sum(len(data) for data in files.values()) > MAX_PUBLISHED_BYTES:
        _error("limit-exceeded", "B1 publication exceeds the 96 MiB aggregate output bound")
    if destination.exists() or destination.is_symlink():
        _error("destination-exists", "Refusing to overwrite the requested output directory")
    stage = Path(tempfile.mkdtemp(prefix=".ios-icon-studio-b1-", dir=destination.parent))
    records = []
    try:
        for name, data in sorted(files.items()):
            _check_time(deadline)
            if "/" in name or name in {"", ".", ".."}:
                _error("invalid-output", "B1 output names are fixed leaf names")
            path = stage / name
            with path.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            records.append({"path": f"{directory}/{name}", "sha256": sha256_bytes(data), "bytes": len(data)})
            _check_time(deadline)
        _check_time(deadline)
        publish_directory_exclusive(stage, destination)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return directory, records


def reference_composite_operation(root: Path, request: dict) -> dict:
    if set(request) != {"layer_set", "directory"}:
        _error("malformed-request", "image.reference-composite.v1 requires only layer_set and outputs.directory")
    started = time.monotonic()
    deadline = started + MAX_OPERATION_SECONDS
    layer_set = _layer_set(root, request["layer_set"], deadline=deadline)
    output_sample_bytes = layer_set["width"] * layer_set["height"] * 4 * (layer_set["depth"] // 8)
    layer_decode_peak_bytes = (layer_set["working_bytes"] + 2 * layer_set["largest_sample_bytes"] +
                               3 * layer_set["largest_input_bytes"] + MAX_RETAINED_METADATA_BYTES + 2 * 1024 * 1024)
    output_peak_bytes = (layer_set["working_bytes"] + 8 * output_sample_bytes + layer_set["metadata_bytes"] +
                         3 * layer_set["largest_input_bytes"] + 2 * 1024 * 1024)
    estimated_peak_bytes = max(layer_decode_peak_bytes, output_peak_bytes)
    if estimated_peak_bytes > MAX_WORKING_BYTES:
        _error("limit-exceeded", "Reference composition estimated simultaneous buffers exceed the B1 working-memory bound", {"estimated_bytes": estimated_peak_bytes, "maximum_bytes": MAX_WORKING_BYTES})
    composite_work = layer_set["work_units"] + layer_set["intrinsic_pixels"]
    if composite_work > MAX_COMPOSITE_WORK:
        _error("limit-exceeded", "Canvas and intrinsic source scan work exceeds the deterministic B1 bound", {"work_units": composite_work, "maximum": MAX_COMPOSITE_WORK})
    maximum_output = layer_set["width"] * layer_set["height"] * 4 * (layer_set["depth"] // 8) + 1024 * 1024
    if maximum_output > MAX_PUBLISHED_BYTES:
        _error("limit-exceeded", "Reference composite output exceeds the B1 aggregate output bound")
    if layer_set["space"] == "unknown":
        return {"status": "unavailable", "operation": "image.reference-composite.v1", "reason": "unknown-compositing-space",
                "layer_set": {"path": layer_set["path"], "sha256": layer_set["sha256"]},
                "limitations": ["Facts may be inspected, but an unknown numeric space never produces a guessed composite"]}
    samples, png_facts, metadata = _compose(layer_set, deadline)
    png, facts = _checked_png(png_facts["width"], png_facts["height"], png_facts["depth"], 6, samples, metadata, "Reference composite", deadline)
    composite = {"path": "reference-composite.png", "sha256": sha256_bytes(png), "bytes": len(png), "facts": facts}
    report = {
        "schema": "ios-icon-studio-reference-composite-report-1.0",
        "operation": "image.reference-composite.v1", "algorithm": {"id": "exact-source-over" if layer_set["space"] == "encoded" else "linear-srgb-source-over", "version": "1.0"},
        "status": "succeeded", "canvas": {"width": layer_set["width"], "height": layer_set["height"]},
        "compositing_space": layer_set["space"], "space_authority": layer_set["authority"],
        "color_metadata": {"input_identity": "ICC digest and cICP/sRGB/gAMA/cHRM metadata were identical; sBIT is sample precision and was excluded from color identity",
                            "output_policy": "compatible color identity chunks are retained; unrelated ancillary chunks and source-only transparency metadata are omitted",
                            "composite_metadata_chunks": [name.decode("ascii") for name, _ in metadata]},
        "rounding": "one final half-up quantization; zero-alpha straight RGB is zero" if layer_set["space"] == "encoded" else "IEEE-754 double; one final sRGB encoding and half-up quantization",
        "layers": [{"id": item["id"], "object_id": item["object_id"], "path": item["path"], "sha256": item["sha256"], "offset": {"x": item["offset"][0], "y": item["offset"][1]}, "width": item["facts"]["width"], "height": item["facts"]["height"], "depth": item["facts"]["bit_depth"], "sample_sha256": item["facts"]["native_samples_sha256"]} for item in layer_set["layers"]],
        "layer_set": {"path": layer_set["path"], "sha256": layer_set["sha256"]}, "output": composite,
        "resource_bounds": {"work_units": composite_work, "maximum_work_units": MAX_COMPOSITE_WORK, "retained_sample_bytes": layer_set["working_bytes"], "maximum_retained_sample_bytes": MAX_WORKING_BYTES, "estimated_peak_buffer_bytes": estimated_peak_bytes, "maximum_estimated_peak_buffer_bytes": MAX_WORKING_BYTES, "aggregate_input_bytes": layer_set["input_bytes"], "maximum_aggregate_input_bytes": MAX_AGGREGATE_INPUT_BYTES, "retained_color_metadata_bytes": layer_set["metadata_bytes"], "maximum_retained_color_metadata_bytes": MAX_RETAINED_METADATA_BYTES, "maximum_seconds": MAX_OPERATION_SECONDS},
        "runtime": {"python": os.sys.version.split()[0], "zlib": __import__("zlib").ZLIB_VERSION, "elapsed_seconds": round(time.monotonic() - started, 6)},
        "limitations": ["This reference is not an Icon Composer renderer emulator", "No scale, noninteger transform, blend mode, matte inference or color conversion is performed", "Encoded values are numeric samples, not a claim of colorimetric equivalence"],
    }
    _check_time(deadline)
    report_bytes = _json_bytes(report)
    _check_time(deadline)
    files = {"reference-composite.png": png, "report.json": report_bytes}
    if len(files["report.json"]) > 8 * 1024 * 1024:
        _error("limit-exceeded", "Reference composite JSON report exceeds the 8 MiB output bound")
    directory, published = _publish(root, request["directory"], files, deadline)
    return {"status": "succeeded", "operation": "image.reference-composite.v1", "directory": directory,
            "artifacts": published, "composite_facts": facts, "elapsed_seconds": round(time.monotonic() - started, 6)}


def _range(value: object, label: str, code: str) -> dict | None:
    if value is None:
        return None
    bounds = _keys(value, {"min", "max"}, label, code)
    minimum = _integer(bounds["min"], f"{label}.min", code, 0, MAX_COMPONENTS)
    maximum = _integer(bounds["max"], f"{label}.max", code, minimum, MAX_COMPONENTS)
    return {"min": minimum, "max": maximum}


def _object_map(root: Path, ref: object, deadline: float | None = None) -> tuple[dict, str, str, int]:
    code = "invalid-object-map"
    doc, path, digest, contract_bytes = _pinned_json(root, ref, "object map", "ios-icon-studio-object-map-1.0", code, deadline)
    _keys(doc, {"schema", "canvas", "source", "registration", "comparison", "objects", "protected_regions"}, "object map", code)
    width, height = _canvas(doc["canvas"], "object-map canvas", code)
    doc["canvas"] = {"width": width, "height": height}
    doc["source"] = _reference(doc["source"], "object-map source", code)
    reg = _keys(doc["registration"], {"kind", "dx", "dy"}, "source registration", code)
    if reg["kind"] != "integer-translation":
        _error("unsupported-reference-transform", "B1 source registration is integer translation at equal pixel scale")
    reg["dx"] = _integer(reg["dx"], "registration.dx", code, -MAX_CANVAS, MAX_CANVAS)
    reg["dy"] = _integer(reg["dy"], "registration.dy", code, -MAX_CANVAS, MAX_CANVAS)
    comparison = doc["comparison"]
    if comparison is not None:
        comparison = _keys(comparison, {"kind", "max_channel_delta"}, "source comparison", code)
        if comparison["kind"] != "sample-codes":
            _error(code, "B1 audit comparison kind must be sample-codes")
        comparison["max_channel_delta"] = _integer(comparison["max_channel_delta"], "comparison.max_channel_delta", code, 0, 4)
    objects = doc["objects"]
    if not isinstance(objects, list) or not 1 <= len(objects) <= MAX_OBJECTS:
        _error("limit-exceeded", f"Object map must contain 1 through {MAX_OBJECTS} objects")
    ids, normalized = set(), []
    fields = {"id", "semantic_role", "authority", "authority_reference", "alpha_class", "occludes", "support_mask", "expected_components", "expected_holes", "expected_features", "opaque_union", "contamination_reference"}
    for index, item in enumerate(objects):
        obj = _keys(item, fields, f"object {index}", code)
        obj_id = _text(obj["id"], f"object {index} id", code, 64)
        _text(obj["semantic_role"], f"object {obj_id} semantic_role", code)
        if obj_id in ids:
            _error(code, "Object IDs must be unique")
        ids.add(obj_id)
        authority = obj["authority"]
        if authority not in {"user-confirmed", "agent-proposed", "unknown"}:
            _error(code, f"Object {obj_id} authority is invalid")
        ref = obj["authority_reference"]
        if ref is not None:
            _text(ref, f"Object {obj_id} authority_reference", code, 512)
        if authority == "user-confirmed" and ref is None or authority == "unknown" and ref is not None:
            _error(code, f"Object {obj_id} authority reference is inconsistent")
        if obj["alpha_class"] not in _ALPHA_CLASSES:
            _error(code, f"Object {obj_id} alpha_class is invalid")
        occludes = obj["occludes"]
        if not isinstance(occludes, list) or len(occludes) > MAX_OBJECTS or any(not isinstance(i, str) for i in occludes) or len(set(occludes)) != len(occludes):
            _error(code, f"Object {obj_id} occludes must be a unique bounded ID list")
        obj["support_mask"] = None if obj["support_mask"] is None else _reference(obj["support_mask"], f"Object {obj_id} support_mask", code)
        obj["expected_components"] = _range(obj["expected_components"], f"Object {obj_id} expected_components", code)
        obj["expected_holes"] = _range(obj["expected_holes"], f"Object {obj_id} expected_holes", code)
        features = obj["expected_features"]
        if not isinstance(features, list) or len(features) > 32:
            _error(code, f"Object {obj_id} expected_features must be a list of at most 32 masks")
        feature_ids = set()
        for feature in features:
            feature = _keys(feature, {"id", "kind", "mask"}, f"Object {obj_id} feature", code)
            feature_id = _text(feature["id"], "feature id", code, 64)
            if feature_id in feature_ids or feature["kind"] not in {"detached-component", "hole"}:
                _error(code, f"Object {obj_id} feature IDs or kinds are invalid")
            feature_ids.add(feature_id)
            feature["mask"] = _reference(feature["mask"], f"Feature {feature_id} mask", code)
        group = obj["opaque_union"]
        if group is not None:
            _text(group, f"Object {obj_id} opaque_union", code, 64)
            if obj["alpha_class"] not in {"opaque", "antialiased-opaque"} or obj["support_mask"] is None:
                _error(code, "Opaque-union seam diagnostics require an opaque object and declared support mask")
        contamination = obj["contamination_reference"]
        if contamination is not None:
            contamination = _keys(contamination, {"foreground_rgb", "background_rgb"}, "contamination_reference", code)
            for channel_name in ("foreground_rgb", "background_rgb"):
                values = contamination[channel_name]
                if not isinstance(values, list) or len(values) != 3:
                    _error(code, f"{channel_name} must contain three native sample values")
        normalized.append(obj)
    for obj in normalized:
        if any(ref not in ids for ref in obj["occludes"]) or obj["id"] in obj["occludes"]:
            _error(code, f"Object {obj['id']} has a missing or self occlusion reference")
    protected = doc["protected_regions"]
    if not isinstance(protected, list) or len(protected) > MAX_MASKS:
        _error("limit-exceeded", "protected_regions exceeds the B1 mask limit")
    protected_ids = set()
    for region in protected:
        region = _keys(region, {"id", "mask", "coordinate_space"}, "protected region", code)
        region_id = _text(region["id"], "protected region id", code, 64)
        if region_id in protected_ids or region["coordinate_space"] not in {"canvas", "source"}:
            _error(code, "Protected region IDs or coordinate_space are invalid")
        protected_ids.add(region_id)
        region["mask"] = _reference(region["mask"], f"Protected region {region_id} mask", code)
    return doc, path, digest, contract_bytes


def _mask(root: Path, ref: dict, label: str, width: int, height: int, deadline: float,
          max_sample_bytes: int, max_metadata_bytes: int) -> dict:
    sample_budget = min(max_sample_bytes, width * height * 3)
    record = _png(root, ref, label, "invalid-mask", max_sample_bytes=sample_budget,
                  expected_depth=8, expected_color_type=2, expected_dimensions=(width, height), deadline=deadline,
                  max_metadata_bytes=max_metadata_bytes)
    facts, samples = record["facts"], record["samples"]
    if facts["color_type"] != 2 or facts["bit_depth"] != 8 or facts["trns_chunk"]:
        _error("invalid-mask", f"{label} must be 8-bit RGB PNG without alpha or tRNS")
    values = bytearray(width * height)
    for index in range(width * height):
        if index % 65536 == 0:
            _check_time(deadline)
        red, green, blue = samples[index * 3:index * 3 + 3]
        if red != green or green != blue or red not in {0, 255}:
            _error("invalid-mask", f"{label} must use equal RGB channels with only 0 and 255 values")
        values[index] = red
    return {"path": record["path"], "sha256": record["sha256"], "values": values, "width": width, "height": height,
            "metadata_bytes": record["metadata_bytes"]}


def _aggregate_reference_bytes(root: Path, refs: list[dict], initial: int, largest: int,
                               deadline: float) -> tuple[int, int]:
    total = initial
    for ref in refs:
        _check_time(deadline)
        path = checked_path(root, ref["path"])
        file_bytes = path.stat().st_size
        total += file_bytes
        largest = max(largest, file_bytes)
        if total > MAX_AGGREGATE_INPUT_BYTES:
            _error("limit-exceeded", "Audit referenced files exceed the aggregate encoded-input bound", {"estimated_bytes": total, "maximum_bytes": MAX_AGGREGATE_INPUT_BYTES})
    return total, largest


def _find(parent: list[int], item: int) -> int:
    root = item
    while parent[root] != root:
        root = parent[root]
    while parent[item] != item:
        parent[item], item = root, parent[item]
    return root


def _components(binary: bytearray, width: int, height: int, connectivity: int, deadline: float,
                include_labels: bool = False) -> list[dict] | tuple[list[dict], array]:
    count = width * height
    labels = array("I", [0]) * count
    parent = [0]
    next_label = 0
    for y in range(height):
        if y % 32 == 0:
            _check_time(deadline)
        row = y * width
        for x in range(width):
            index = row + x
            if not binary[index]:
                continue
            neighbors = []
            if x and labels[index - 1]:
                neighbors.append(labels[index - 1])
            if y:
                if connectivity == 8 and x and labels[index - width - 1]:
                    neighbors.append(labels[index - width - 1])
                if labels[index - width]:
                    neighbors.append(labels[index - width])
                if connectivity == 8 and x + 1 < width and labels[index - width + 1]:
                    neighbors.append(labels[index - width + 1])
            if not neighbors:
                next_label += 1
                if next_label > MAX_PROVISIONAL_LABELS:
                    _error("limit-exceeded", "Connected-component provisional-label limit exceeded")
                parent.append(next_label)
                labels[index] = next_label
            else:
                roots = [_find(parent, int(label)) for label in neighbors]
                root = min(roots)
                for other in roots:
                    if other != root:
                        parent[other] = root
                labels[index] = root
    stats: dict[int, list[int | bool]] = {}
    for index, label in enumerate(labels):
        if index % 65536 == 0:
            _check_time(deadline)
        if not label:
            continue
        root = _find(parent, int(label))
        x, y = index % width, index // width
        current = stats.get(root)
        if current is None:
            stats[root] = [1, x, y, x, y, x == 0 or y == 0 or x == width - 1 or y == height - 1]
        else:
            current[0] = int(current[0]) + 1
            current[1], current[2] = min(int(current[1]), x), min(int(current[2]), y)
            current[3], current[4] = max(int(current[3]), x), max(int(current[4]), y)
            current[5] = bool(current[5]) or x == 0 or y == 0 or x == width - 1 or y == height - 1
    if len(stats) > MAX_COMPONENTS:
        _error("limit-exceeded", "Reported component count exceeds the B1 limit")
    ordered = sorted(stats.items(), key=lambda item: (int(item[1][2]), int(item[1][1])))
    root_ids = {root: index + 1 for index, (root, _) in enumerate(ordered)}
    result = [{"id": i + 1, "area": int(value[0]), "bounds": [int(value[1]), int(value[2]), int(value[3]), int(value[4])], "touches_canvas_edge": bool(value[5])} for i, (_, value) in enumerate(ordered)]
    if include_labels:
        for index, label in enumerate(labels):
            if label:
                labels[index] = root_ids[_find(parent, int(label))]
        return result, labels
    return result


def _alpha_plane(record: dict, canvas_width: int, canvas_height: int, offset: tuple[int, int], deadline: float) -> bytearray | array:
    facts, samples = record["facts"], record["samples"]
    depth, maximum = facts["bit_depth"], 255 if facts["bit_depth"] == 8 else 65535
    channels, count = facts["channels"], facts["width"] * facts["height"]
    plane: bytearray | array = bytearray(canvas_width * canvas_height) if depth == 8 else array("H", [0]) * (canvas_width * canvas_height)
    width, height = facts["width"], facts["height"]
    ox, oy = offset
    x0, y0 = max(0, -ox), max(0, -oy)
    x1, y1 = min(width, canvas_width - ox), min(height, canvas_height - oy)
    if x1 <= x0 or y1 <= y0:
        return plane
    if channels == 4:
        if depth == 8:
            for y in range(y0, y1):
                if y % 32 == 0:
                    _check_time(deadline)
                src = (y * width + x0) * 4 + 3
                dst = (y + oy) * canvas_width + x0 + ox
                for x in range(x0, x1):
                    plane[dst] = samples[src]
                    src += 4
                    dst += 1
            return plane
        for y in range(y0, y1):
            if y % 32 == 0:
                _check_time(deadline)
            src = (y * width + x0) * 8 + 6
            dst = (y + oy) * canvas_width + x0 + ox
            for x in range(x0, x1):
                plane[dst] = (samples[src] << 8) | samples[src + 1]
                src += 8
                dst += 1
        return plane
    key = facts["trns_rgb_key"]
    if key is None:
        for y in range(y0, y1):
            if y % 32 == 0:
                _check_time(deadline)
            dst = (y + oy) * canvas_width + x0 + ox
            plane[dst:dst + x1 - x0] = bytearray([maximum]) * (x1 - x0) if depth == 8 else array("H", [maximum]) * (x1 - x0)
        return plane
    bps = depth // 8
    for y in range(y0, y1):
        if y % 32 == 0:
            _check_time(deadline)
        src = (y * width + x0) * channels * bps
        dst = (y + oy) * canvas_width + x0 + ox
        for x in range(x0, x1):
            if depth == 8:
                transparent = tuple(samples[src:src + 3]) == tuple(key)
            else:
                rgb = tuple((samples[src + i * 2] << 8) | samples[src + i * 2 + 1] for i in range(3))
                transparent = rgb == tuple(key)
            plane[dst] = 0 if transparent else maximum
            src += channels * bps
            dst += 1
    return plane


def _alpha_stats(plane: bytearray | array, maximum: int, deadline: float) -> dict:
    min_alpha, max_alpha = maximum, 0
    transparent = partial = opaque = 0
    for index, alpha in enumerate(plane):
        if index % 65536 == 0:
            _check_time(deadline)
        min_alpha, max_alpha = min(min_alpha, alpha), max(max_alpha, alpha)
        if alpha == 0:
            transparent += 1
        elif alpha == maximum:
            opaque += 1
        else:
            partial += 1
    return {"minimum": min_alpha, "maximum": max_alpha, "transparent_pixels": transparent,
            "partial_pixels": partial, "opaque_pixels": opaque, "sample_maximum": maximum}


def _intrinsic_alpha_stats(record: dict, maximum: int, deadline: float) -> dict:
    facts = record["facts"]
    minimum, maximum_alpha = maximum, 0
    transparent = partial = opaque = 0
    count = facts["width"] * facts["height"]
    for index in range(count):
        if index % 65536 == 0:
            _check_time(deadline)
        x, y = index % facts["width"], index // facts["width"]
        alpha = _sample(record, x, y)[3]
        minimum, maximum_alpha = min(minimum, alpha), max(maximum_alpha, alpha)
        if alpha == 0:
            transparent += 1
        elif alpha == maximum:
            opaque += 1
        else:
            partial += 1
    return {"minimum": minimum, "maximum": maximum_alpha, "transparent_pixels": transparent,
            "partial_pixels": partial, "opaque_pixels": opaque, "sample_maximum": maximum}


def _range_match(value: int, expected: dict | None) -> bool | None:
    if expected is None:
        return None
    return expected["min"] <= value <= expected["max"]


def _audit_graph(objects: list[dict], layers: list[dict]) -> None:
    ids = {obj["id"] for obj in objects}
    layer_ids = {layer["object_id"]: layer["index"] for layer in layers}
    if ids != set(layer_ids):
        _error("invalid-object-map", "Object map and layer set must have exactly the same one-to-one object IDs")
    graph = {obj["id"]: obj["occludes"] for obj in objects}
    state: dict[str, int] = {}
    def visit(node: str) -> None:
        if state.get(node) == 1:
            _error("unsupported-occlusion-cycle", "Occlusion graph contains a cycle; split the interlocking object")
        if state.get(node) == 2:
            return
        state[node] = 1
        for lower in graph[node]:
            visit(lower)
        state[node] = 2
    for node in sorted(ids):
        visit(node)
    for front, lowers in graph.items():
        for lower in lowers:
            if layer_ids[front] <= layer_ids[lower]:
                _error("invalid-layer-set", f"Occlusion order requires {front} after {lower}")


def _source_pixel(record: dict, x: int, y: int) -> tuple[int, int, int, int]:
    return _sample(record, x, y)


def _registration_bounds(source: dict, object_map: dict, width: int, height: int) -> tuple[int, int, int, int]:
    facts = source["facts"]
    dx, dy = object_map["registration"]["dx"], object_map["registration"]["dy"]
    x0, y0 = max(0, -dx), max(0, -dy)
    x1, y1 = min(width, facts["width"] - dx), min(height, facts["height"] - dy)
    if x1 <= x0 or y1 <= y0:
        _error("registration-no-overlap", "Source registration leaves no overlapping pixels")
    return x0, y0, x1, y1


def _coverage_status(total: int, compared: int) -> str:
    if total == 0:
        return "empty-requested-region"
    if compared == 0:
        return "uncovered"
    if compared < total:
        return "partial"
    return "complete"


def _compare_reference(source: dict, composite_facts: dict, composite_samples: bytes, object_map: dict,
                       width: int, height: int, deadline: float) -> tuple[dict, bytearray, list[dict]]:
    facts = source["facts"]
    depth = facts["bit_depth"]
    if composite_facts["bit_depth"] != depth:
        _error("incompatible-samples", "Source and reference composite depths differ")
    x0, y0, x1, y1 = _registration_bounds(source, object_map, width, height)
    dx, dy = object_map["registration"]["dx"], object_map["registration"]["dy"]
    tolerance = object_map["comparison"]["max_channel_delta"]
    exact_different = tolerance_exceeding = max_delta = total = samples_seen = 0
    hidden_rgb_ignored = visible_rgb_compared = 0
    diff = bytearray(width * height)
    for y in range(y0, y1):
        if y % 32 == 0:
            _check_time(deadline)
        sy = y + dy
        for x in range(x0, x1):
            sx = x + dx
            src = _source_pixel(source, sx, sy)
            index = (y * width + x) * 4 * (depth // 8)
            if depth == 8:
                out = tuple(composite_samples[index:index + 4])
            else:
                out = tuple((composite_samples[index + i * 2] << 8) | composite_samples[index + i * 2 + 1] for i in range(4))
            deltas = [abs(src[3] - out[3])]
            if src[3] != 0 and out[3] != 0:
                visible_rgb_compared += 1
                deltas.extend(abs(src[i] - out[i]) for i in range(3))
            else:
                hidden_rgb_ignored += 1
            samples_seen += len(deltas)
            total += sum(deltas)
            delta = max(deltas)
            max_delta = max(max_delta, delta)
            exact = delta > 0
            exceeds_tolerance = delta > tolerance
            exact_different += exact
            tolerance_exceeding += exceeds_tolerance
            diff[y * width + x] = (1 if exact else 0) | (2 if exceeds_tolerance else 0)
    protected_results = []
    for region in object_map["protected_regions"]:
        mask = region["mask_data"]
        total_mask = compared = exact_region_diff = tolerance_region_diff = 0
        if region["coordinate_space"] == "canvas":
            for i, value in enumerate(mask):
                if i % 65536 == 0:
                    _check_time(deadline)
                if value:
                    total_mask += 1
                    x, y = i % width, i // width
                    if x0 <= x < x1 and y0 <= y < y1:
                        compared += 1
                        exact_region_diff += bool(diff[i] & 1)
                        tolerance_region_diff += bool(diff[i] & 2)
        else:
            for i, value in enumerate(mask):
                if i % 65536 == 0:
                    _check_time(deadline)
                if value:
                    total_mask += 1
                    sx, sy = i % facts["width"], i // facts["width"]
                    x, y = sx - dx, sy - dy
                    if x0 <= x < x1 and y0 <= y < y1:
                        compared += 1
                        exact_region_diff += bool(diff[y * width + x] & 1)
                        tolerance_region_diff += bool(diff[y * width + x] & 2)
        protected_results.append({"id": region["id"], "coordinate_space": region["coordinate_space"], "mask_pixels": total_mask,
                                  "compared_pixels": compared, "uncompared_pixels": total_mask - compared,
                                  "coverage_status": _coverage_status(total_mask, compared),
                                  "exact_different_pixels": exact_region_diff, "tolerance_exceeding_pixels": tolerance_region_diff,
                                  "different_pixels": tolerance_region_diff,
                                  "coverage_fraction": compared / total_mask if total_mask else None,
                                  "comparison_status": "measured"})
    overlap_pixels = (x1 - x0) * (y1 - y0)
    uncompared_source = facts["width"] * facts["height"] - overlap_pixels
    uncompared_canvas = width * height - overlap_pixels
    return ({"status": "measured", "registration": {"kind": "integer-translation", "dx": dx, "dy": dy},
             "scope": "full-canvas" if uncompared_source == 0 and uncompared_canvas == 0 else "overlap-only",
             "overlap_pixels": overlap_pixels, "uncompared_source_pixels": uncompared_source,
             "uncompared_canvas_pixels": uncompared_canvas,
             "comparison": "native stored sample codes; RGB is compared only when both source and composite alpha are nonzero",
             "visible_rgb_compared_pixels": visible_rgb_compared, "hidden_rgb_ignored_pixels": hidden_rgb_ignored,
             "tolerance_codes": tolerance, "exact_different_pixels": exact_different,
             "tolerance_exceeding_pixels": tolerance_exceeding, "different_pixels": tolerance_exceeding,
             "maximum_channel_delta": max_delta,
             "mean_absolute_sample_delta": total / samples_seen if samples_seen else 0.0,
             "protected_regions": protected_results}, diff, protected_results)


def _protected_coverage(object_map: dict, source: dict, width: int, height: int, deadline: float) -> list[dict]:
    facts = source["facts"]
    dx, dy = object_map["registration"]["dx"], object_map["registration"]["dy"]
    x0, y0, x1, y1 = _registration_bounds(source, object_map, width, height)
    results = []
    for region in object_map["protected_regions"]:
        mask = region["mask_data"]
        total_mask = compared = 0
        if region["coordinate_space"] == "canvas":
            for index, value in enumerate(mask):
                if index % 65536 == 0:
                    _check_time(deadline)
                if value:
                    total_mask += 1
                    x, y = index % width, index // width
                    compared += x0 <= x < x1 and y0 <= y < y1
        else:
            for index, value in enumerate(mask):
                if index % 65536 == 0:
                    _check_time(deadline)
                if value:
                    total_mask += 1
                    sx, sy = index % facts["width"], index // facts["width"]
                    x, y = sx - dx, sy - dy
                    compared += x0 <= x < x1 and y0 <= y < y1
        results.append({"id": region["id"], "coordinate_space": region["coordinate_space"], "mask_pixels": total_mask,
                        "compared_pixels": compared, "uncompared_pixels": total_mask - compared,
                        "coverage_status": _coverage_status(total_mask, compared),
                        "exact_different_pixels": None, "tolerance_exceeding_pixels": None,
                        "different_pixels": None, "coverage_fraction": compared / total_mask if total_mask else None,
                        "comparison_status": "skipped"})
    return results


def _audit_layers(root: Path, request: dict, started: float, deadline: float) -> dict:
    if set(request) != {"object_map", "layer_set", "directory"}:
        _error("malformed-request", "image.layer-audit.v1 requires only object_map, layer_set, and outputs.directory")
    layer_set = _layer_set(root, request["layer_set"], enforce_composite_work=False, deadline=deadline)
    object_map, object_map_path, object_map_hash, object_map_bytes = _object_map(root, request["object_map"], deadline)
    if (object_map["canvas"]["width"], object_map["canvas"]["height"]) != (layer_set["width"], layer_set["height"]):
        _error("geometry-mismatch", "Object-map and layer-set canvases differ")
    _audit_graph(object_map["objects"], layer_set["layers"])
    width, height, count = layer_set["width"], layer_set["height"], layer_set["width"] * layer_set["height"]
    mask_count = sum((obj["support_mask"] is not None) + len(obj["expected_features"]) for obj in object_map["objects"]) + len(object_map["protected_regions"])
    if mask_count > MAX_MASKS:
        _error("limit-exceeded", "Object map exceeds the B1 total mask count")
    mask_refs = []
    for obj in object_map["objects"]:
        if obj["support_mask"] is not None:
            mask_refs.append(obj["support_mask"])
        mask_refs.extend(feature["mask"] for feature in obj["expected_features"])
    mask_refs.extend(region["mask"] for region in object_map["protected_regions"])
    aggregate_input_bytes, largest_input_bytes = _aggregate_reference_bytes(
        root, [object_map["source"], *mask_refs], layer_set["input_bytes"] + object_map_bytes,
        max(layer_set["largest_input_bytes"], object_map_bytes), deadline)
    source_mask_count = sum(region["coordinate_space"] == "source" for region in object_map["protected_regions"])
    base_work_units = count * (15 * len(layer_set["layers"]) + 16 * len(object_map["objects"]) + 2 * mask_count + 4)
    base_work_units += layer_set["intrinsic_pixels"]
    minimum_work_before_source = base_work_units + count * (mask_count - source_mask_count)
    source_pixel_budget = (MAX_AUDIT_WORK - minimum_work_before_source) // (1 + source_mask_count)
    if source_pixel_budget < 1:
        _error("limit-exceeded", "Audit canvas and intrinsic work exceed the deterministic B1 weighted-pixel bound", {"work_units": minimum_work_before_source, "maximum": MAX_AUDIT_WORK})
    source_input_bytes = checked_path(root, object_map["source"]["path"]).stat().st_size
    source_sample_budget = (MAX_WORKING_BYTES - layer_set["working_bytes"] - 3 * source_input_bytes -
                            MAX_RETAINED_METADATA_BYTES - 2 * 1024 * 1024) // 3
    source = _png(root, object_map["source"], "registered source", "invalid-object-map",
                   source_sample_budget, layer_set["depth"], deadline=deadline,
                   max_metadata_bytes=MAX_RETAINED_METADATA_BYTES - layer_set["metadata_bytes"],
                   max_pixel_count=source_pixel_budget)
    if source["facts"]["bit_depth"] != layer_set["depth"]:
        _error("incompatible-samples", "Registered source and layers must use the same native sample depth")
    if source["facts"]["width"] > MAX_CANVAS or source["facts"]["height"] > MAX_CANVAS:
        _error("limit-exceeded", "Registered source exceeds the B1 dimensions")
    known_space = layer_set["space"] != "unknown"
    if known_space and object_map["comparison"] is None:
        _error("invalid-object-map", "Known-space audits require an explicit sample-code comparison tolerance")
    if not known_space and object_map["comparison"] is not None:
        _error("invalid-object-map", "Unknown-space audits cannot declare a compositing comparison")
    all_records = [source] + layer_set["layers"]
    if known_space:
        _validate_space(all_records, layer_set["space"])
    source_pixels = source["facts"]["width"] * source["facts"]["height"]
    work_units = minimum_work_before_source + source_pixels * (1 + source_mask_count)
    if work_units > MAX_AUDIT_WORK:
        _error("limit-exceeded", "Audit source, intrinsic and canvas work exceeds the deterministic B1 bound", {"work_units": work_units, "maximum": MAX_AUDIT_WORK})
    canvas_masks = sum((obj["support_mask"] is not None) + len(obj["expected_features"]) for obj in object_map["objects"]) + sum(region["coordinate_space"] == "canvas" for region in object_map["protected_regions"])
    source_masks = sum(region["coordinate_space"] == "source" for region in object_map["protected_regions"])
    mask_bytes = canvas_masks * count + source_masks * source_pixels
    alpha_plane_bytes = count * len(layer_set["layers"]) * (1 if layer_set["depth"] == 8 else 2)
    component_scratch_bytes = count * 9 + 2 * 1024 * 1024
    composite_sample_bytes = count * 4 * (layer_set["depth"] // 8) if known_space else 0
    composite_buffer_bytes = 8 * composite_sample_bytes + count * 4 + 1024 * 1024 if known_space else 0
    diagnostic_buffer_bytes = count * 18
    max_mask_pixels = 0
    for region in object_map["protected_regions"]:
        mw, mh = (width, height) if region["coordinate_space"] == "canvas" else (source["facts"]["width"], source["facts"]["height"])
        max_mask_pixels = max(max_mask_pixels, mw * mh)
    for obj in object_map["objects"]:
        for _ in ([obj["support_mask"]] if obj["support_mask"] is not None else []) + [feature["mask"] for feature in obj["expected_features"]]:
            max_mask_pixels = max(max_mask_pixels, count)
    mask_temp_bytes = 9 * max_mask_pixels
    contract_and_report_bytes = 10 * 1024 * 1024
    working_bytes = (layer_set["working_bytes"] + len(source["samples"]) + mask_bytes + alpha_plane_bytes +
                     component_scratch_bytes + composite_buffer_bytes + diagnostic_buffer_bytes + mask_temp_bytes +
                     2 * len(source["samples"]) + 2 * layer_set["largest_sample_bytes"] +
                     layer_set["metadata_bytes"] + source["metadata_bytes"] + 3 * largest_input_bytes +
                     MAX_RETAINED_METADATA_BYTES + contract_and_report_bytes)
    if working_bytes > MAX_WORKING_BYTES:
        _error("limit-exceeded", "Audit estimated simultaneous sample, label, mask, metadata and output buffers exceed the B1 bound", {"estimated_bytes": working_bytes, "maximum": MAX_WORKING_BYTES})
    planned_output_bytes = count * 3 * 3 + (count * 4 * (layer_set["depth"] // 8) if known_space else 0) + 8 * 1024 * 1024
    if planned_output_bytes > MAX_PUBLISHED_BYTES:
        _error("limit-exceeded", "Layer audit planned output exceeds the B1 aggregate publication bound", {"estimated_bytes": planned_output_bytes, "maximum": MAX_PUBLISHED_BYTES})
    source_overlap = (max(0, -object_map["registration"]["dx"]), max(0, -object_map["registration"]["dy"]),
                      min(width, source["facts"]["width"] - object_map["registration"]["dx"]),
                      min(height, source["facts"]["height"] - object_map["registration"]["dy"]))
    if source_overlap[2] <= source_overlap[0] or source_overlap[3] <= source_overlap[1]:
        _error("registration-no-overlap", "Source registration leaves no overlapping pixels")

    masks: dict[tuple[str, ...], dict] = {}
    for obj in object_map["objects"]:
        if obj["support_mask"] is not None:
            masks[("support", obj["id"])] = _mask(root, obj["support_mask"], f"{obj['id']} support mask", width, height, deadline, max(0, MAX_WORKING_BYTES - working_bytes + 9 * count), MAX_RETAINED_METADATA_BYTES - layer_set["metadata_bytes"] - source["metadata_bytes"])
        for feature in obj["expected_features"]:
            masks[("feature", obj["id"], feature["id"])] = _mask(root, feature["mask"], f"{obj['id']} feature {feature['id']} mask", width, height, deadline, max(0, MAX_WORKING_BYTES - working_bytes + 9 * count), MAX_RETAINED_METADATA_BYTES - layer_set["metadata_bytes"] - source["metadata_bytes"])
    for region in object_map["protected_regions"]:
        mw, mh = (width, height) if region["coordinate_space"] == "canvas" else (source["facts"]["width"], source["facts"]["height"])
        region_mask = _mask(root, region["mask"], f"protected region {region['id']} mask", mw, mh, deadline,
                            max(0, MAX_WORKING_BYTES - working_bytes + 9 * mw * mh),
                            MAX_RETAINED_METADATA_BYTES - layer_set["metadata_bytes"] - source["metadata_bytes"])
        region["mask_data"] = region_mask["values"]
        region["mask_metadata_bytes"] = region_mask["metadata_bytes"]

    maximum = 255 if layer_set["depth"] == 8 else 65535
    layer_by_object = {layer["object_id"]: layer for layer in layer_set["layers"]}
    layer_facts, object_facts = [], []
    component_total = 0
    authority_states = {layer_set["authority"]}
    alpha_by_object = {}
    for layer in layer_set["layers"]:
        _check_time(deadline)
        plane = _alpha_plane(layer, width, height, layer["offset"], deadline)
        layer["alpha_plane"] = plane
        alpha_by_object[layer["object_id"]] = plane
        alpha = _intrinsic_alpha_stats(layer, maximum, deadline)
        canvas_alpha = _alpha_stats(plane, maximum, deadline)
        layer["intrinsic_alpha_stats"] = alpha
        zero_rgb = 0
        facts = layer["facts"]
        if alpha["transparent_pixels"]:
            for ly in range(facts["height"]):
                if ly % 32 == 0:
                    _check_time(deadline)
                for lx in range(facts["width"]):
                    values = _sample(layer, lx, ly)
                    if values[3] == 0 and any(values[:3]):
                        zero_rgb += 1
        layer_facts.append({"id": layer["id"], "object_id": layer["object_id"], "path": layer["path"], "sha256": layer["sha256"],
                            "dimensions": [facts["width"], facts["height"]], "offset": {"x": layer["offset"][0], "y": layer["offset"][1]},
                            "bit_depth": facts["bit_depth"], "color_type": facts["color_type"], "profile_identity_sha256": sha256_bytes(repr(_metadata_key(layer)).encode()),
                            "alpha": alpha, "canvas_alpha": canvas_alpha, "hidden_rgb_nonzero_pixels": zero_rgb})

    ownership_mismatch = bytearray(count)
    semantic_mismatch_count = 0
    for obj in object_map["objects"]:
        layer = layer_by_object[obj["id"]]
        plane = alpha_by_object[obj["id"]]
        support = masks.get(("support", obj["id"]), {}).get("values")
        stats = layer["intrinsic_alpha_stats"]
        alpha_results = {}
        thresholds = (("alpha-positive", lambda value: value > 0), ("alpha-at-least-half", lambda value: 2 * value >= maximum), ("fully-opaque", lambda value: value == maximum))
        for name, predicate in thresholds:
            binary = bytearray(len(plane))
            for index, value in enumerate(plane):
                if index % 65536 == 0:
                    _check_time(deadline)
                binary[index] = 1 if predicate(value) else 0
            component_output = _components(binary, width, height, 8, deadline, include_labels=name == "alpha-positive")
            if name == "alpha-positive":
                alpha_results[name], component_labels = component_output
            else:
                alpha_results[name] = component_output
            del binary
        zero_binary = bytearray(len(plane))
        for index, value in enumerate(plane):
            if index % 65536 == 0:
                _check_time(deadline)
            zero_binary[index] = 1 if value == 0 else 0
        background_components, background_labels = _components(zero_binary, width, height, 4, deadline, include_labels=True)
        holes = [component for component in background_components if not component["touches_canvas_edge"]]
        hole_component_ids = {component["id"] for component in holes}
        expected_components_match = _range_match(len(alpha_results["alpha-positive"]), obj["expected_components"])
        expected_holes_match = _range_match(len(holes), obj["expected_holes"])
        missing_support = extra_support = 0
        if support is not None:
            for canvas_index in range(count):
                if canvas_index % 65536 == 0:
                    _check_time(deadline)
                has_alpha = plane[canvas_index] > 0
                expects_alpha = support[canvas_index] == 255
                if has_alpha and not expects_alpha:
                    extra_support += 1
                    ownership_mismatch[canvas_index] = 255
                elif expects_alpha and not has_alpha:
                    missing_support += 1
                    ownership_mismatch[canvas_index] = 255
        feature_results = []
        primary_component_id = max(alpha_results["alpha-positive"], key=lambda component: (component["area"], -component["id"]), default=None)
        for feature in obj["expected_features"]:
            feature_mask = masks[("feature", obj["id"], feature["id"])]["values"]
            pixels = covered = 0
            feature_component_ids = set()
            enclosed_hole_ids = set()
            outside_hole_pixels = 0
            for i, value in enumerate(feature_mask):
                if i % 65536 == 0:
                    _check_time(deadline)
                if value:
                    pixels += 1
                    if background_labels[i] in hole_component_ids:
                        enclosed_hole_ids.add(int(background_labels[i]))
                    elif plane[i] == 0:
                        outside_hole_pixels += 1
                    if plane[i] > 0:
                        covered += 1
                        feature_component_ids.add(component_labels[i])
            if feature["kind"] == "hole":
                matches = pixels > 0 and covered == 0 and outside_hole_pixels == 0 and len(enclosed_hole_ids) == 1
                result = {"id": feature["id"], "kind": feature["kind"], "expected_pixels": pixels,
                          "occupied_pixels": covered, "outside_enclosed_hole_pixels": outside_hole_pixels,
                          "enclosed_hole_component_ids": sorted(enclosed_hole_ids), "matches": matches}
            else:
                primary_id = primary_component_id["id"] if primary_component_id else None
                matches = pixels > 0 and covered == pixels and len(feature_component_ids) == 1 and primary_id not in feature_component_ids
                result = {"id": feature["id"], "kind": feature["kind"], "expected_pixels": pixels, "covered_pixels": covered,
                          "coverage_fraction": covered / pixels if pixels else None, "component_ids": sorted(feature_component_ids),
                          "primary_component_id": primary_id, "matches": matches}
            feature_results.append(result)
            if not result["matches"]:
                semantic_mismatch_count += 1
        class_match = None
        if obj["alpha_class"] == "opaque":
            class_match = stats["partial_pixels"] == 0 and stats["transparent_pixels"] == 0
        elif obj["alpha_class"] == "antialiased-opaque":
            class_match = stats["opaque_pixels"] > 0 and stats["partial_pixels"] > 0
        elif obj["alpha_class"] == "translucent":
            class_match = stats["partial_pixels"] > 0 and stats["opaque_pixels"] == 0
        elif obj["alpha_class"] == "fade":
            class_match = stats["partial_pixels"] > 0 and stats["minimum"] < stats["maximum"]
        elif obj["alpha_class"] == "mixed":
            class_match = stats["transparent_pixels"] > 0 and stats["partial_pixels"] > 0 and stats["opaque_pixels"] > 0
        reported_components = sum(len(value) for value in alpha_results.values()) + len(holes)
        component_total += reported_components
        if component_total > MAX_COMPONENTS:
            _error("limit-exceeded", "Total reported connected components exceed the B1 limit")
        if class_match is False or expected_components_match is False or expected_holes_match is False or missing_support or extra_support:
            semantic_mismatch_count += 1
        authority_states.add(obj["authority"])
        object_facts.append({"id": obj["id"], "semantic_role": obj["semantic_role"], "authority": obj["authority"],
                             "authority_reference": obj["authority_reference"], "alpha_class": obj["alpha_class"],
                             "observed_alpha": stats, "alpha_class_conformance": class_match,
                             "components": {"alpha-positive": alpha_results["alpha-positive"], "alpha-at-least-half": alpha_results["alpha-at-least-half"], "fully-opaque": alpha_results["fully-opaque"]},
                             "holes": holes, "expected_components": obj["expected_components"], "expected_components_match": expected_components_match,
                             "expected_holes": obj["expected_holes"], "expected_holes_match": expected_holes_match,
                             "support_ownership": None if support is None else {"expected_pixels": sum(value == 255 for value in support), "missing_layer_pixels": missing_support, "unmapped_layer_pixels": extra_support, "matches": missing_support == 0 and extra_support == 0},
                             "expected_features": feature_results})

        contamination = obj["contamination_reference"]
        if contamination is not None:
            fg, bg = contamination["foreground_rgb"], contamination["background_rgb"]
            if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > maximum for value in fg + bg):
                _error("invalid-object-map", "Contamination reference samples must fit the native input depth")
            delta = [bg[i] - fg[i] for i in range(3)]
            denominator = sum(value * value for value in delta)
            valid, beta_sum, beta_max = 0, 0.0, None
            if denominator:
                f = layer["facts"]
                for p in range(f["width"] * f["height"]):
                    if p % 65536 == 0:
                        _check_time(deadline)
                    px, py = p % f["width"], p // f["width"]
                    pixel = _sample(layer, px, py)
                    if pixel[3] in {0, maximum}:
                        continue
                    color = pixel[:3]
                    beta = sum((color[i] - fg[i]) * delta[i] for i in range(3)) / denominator
                    valid += 1
                    beta_sum += beta
                    beta_max = beta if beta_max is None else max(beta_max, beta)
            object_facts[-1]["contamination_advisory"] = {"status": "measured-advisory" if denominator else "skipped-low-contrast-reference",
                    "sample_count": valid, "mean_beta": beta_sum / valid if valid else None,
                                                           "maximum_beta": beta_max, "decision_effect": "none"}
        del background_labels, zero_binary, component_labels

    ownership_mismatch_count = sum(value != 0 for value in ownership_mismatch)
    composite_png = None
    composite_facts = None
    source_comparison = {"status": "skipped", "reason": "unknown-compositing-space", "model_diagnostics": "not-run"}
    difference_mask = None
    protected_results = _protected_coverage(object_map, source, width, height, deadline)
    if known_space:
        composite_samples, composite_descriptor, metadata = _compose(layer_set, deadline)
        composite_png, composite_facts = _checked_png(width, height, layer_set["depth"], 6, composite_samples,
                                                     metadata, "Audit reference composite", deadline)
        source_comparison, difference_mask, protected_results = _compare_reference(source, composite_facts, composite_samples, object_map, width, height, deadline)
        for result in protected_results:
            result["comparison_status"] = "measured"

    seam_groups: dict[str, list[dict]] = {}
    for obj in object_map["objects"]:
        if obj["opaque_union"] is not None:
            seam_groups.setdefault(obj["opaque_union"], []).append(obj)
    seam_mask = bytearray(count)
    seam_results = []
    for group_id, members in sorted(seam_groups.items()):
        if not known_space:
            seam_results.append({"id": group_id, "status": "skipped", "reason": "unknown-compositing-space"})
            continue
        if len(members) < 2:
            seam_results.append({"id": group_id, "status": "skipped", "reason": "opaque-union-needs-at-least-two-objects"})
            continue
        max_transmission, nonzero, declared_pixels = 0.0, 0, 0
        group_support_mismatch = sum(
            (item["support_ownership"]["missing_layer_pixels"] + item["support_ownership"]["unmapped_layer_pixels"])
            for item in object_facts if item["id"] in {member["id"] for member in members} and item["support_ownership"] is not None)
        for i in range(count):
            if i % width == 0 and i // width % 64 == 0:
                _check_time(deadline)
            declared = any(masks[("support", obj["id"])]["values"][i] == 255 for obj in members)
            if declared:
                transmission = 1.0
                for obj in members:
                    transmission *= 1.0 - alpha_by_object[obj["id"]][i] / maximum
                declared_pixels += 1
                nonzero += transmission > 0
                max_transmission = max(max_transmission, transmission)
                seam_mask[i] = max(seam_mask[i], min(255, math.floor(transmission * 255 + 0.5)))
        seam_results.append({"id": group_id, "status": "measured", "declared_union_pixels": declared_pixels,
                             "support_mismatch_pixels": group_support_mismatch,
                             "nonzero_transmission_pixels": nonzero, "maximum_transmission": max_transmission,
                             "transmission_scope": "union-of-declared-support; alpha of every group member is included",
                             "diagnostic_only": True, "semantic_gate_effect": "none"})

    for region, result in zip(object_map["protected_regions"], protected_results):
        region["coverage_result"] = result
    authority_status = "contains-unknown" if "unknown" in authority_states else "contains-agent-proposed" if "agent-proposed" in authority_states else "all-user-confirmed"
    observed_mismatch = bool(semantic_mismatch_count or ownership_mismatch_count or source_comparison.get("tolerance_exceeding_pixels", 0))
    protected_coverage_complete = all(item["coverage_status"] == "complete" for item in protected_results)
    comparison_coverage_complete = known_space and source_comparison.get("scope") == "full-canvas"
    fully_measured = comparison_coverage_complete and protected_coverage_complete
    if observed_mismatch:
        observed_constraint_state = "observed-mismatch"
    elif fully_measured:
        observed_constraint_state = "no-mismatch-observed"
    else:
        observed_constraint_state = "not-fully-measured"
    if observed_mismatch:
        constraint_state = "declared-constraint-mismatch"
    elif not fully_measured or authority_status == "contains-unknown":
        constraint_state = "incomplete-declarations"
    elif authority_status == "all-user-confirmed":
        constraint_state = "consistent-with-user-confirmed-declarations"
    elif authority_status == "contains-agent-proposed":
        constraint_state = "consistent-with-unconfirmed-agent-proposals"
    else:
        constraint_state = "incomplete-declarations"

    def diagnostic_samples(values: bytearray) -> bytes:
        result = bytearray(count * 3)
        for index, value in enumerate(values):
            if index % 65536 == 0:
                _check_time(deadline)
            result[index * 3:index * 3 + 3] = bytes((value, value, value))
        return bytes(result)

    diagnostic_pngs = {}
    for name, values in (("ownership-mismatch.png", ownership_mismatch), ("seam-transmission.png", seam_mask)):
        samples = diagnostic_samples(values)
        encoded, _ = _checked_png(width, height, 8, 2, samples, [], name, deadline)
        diagnostic_pngs[name] = encoded
    if difference_mask is not None:
        samples = diagnostic_samples(difference_mask)
        diagnostic_pngs["reference-difference.png"], _ = _checked_png(width, height, 8, 2, samples, [], "reference-difference.png", deadline)
    diagnostic_records = [{"path": name, "sha256": sha256_bytes(data), "bytes": len(data)} for name, data in sorted(diagnostic_pngs.items())]
    composite_record = None if composite_png is None else {"path": "reference-composite.png", "sha256": sha256_bytes(composite_png), "bytes": len(composite_png)}
    report = {
        "schema": "ios-icon-studio-layer-audit-report-1.0", "operation": "image.layer-audit.v1",
        "status": "succeeded" if known_space else "partial", "algorithm": {"id": "layer-facts-and-consistency-audit", "version": "1.0"},
        "canvas": {"width": width, "height": height}, "compositing_space": layer_set["space"], "space_authority": layer_set["authority"],
        "inputs": {"object_map": {"path": object_map_path, "sha256": object_map_hash}, "layer_set": {"path": layer_set["path"], "sha256": layer_set["sha256"]},
                   "source": {"path": source["path"], "sha256": source["sha256"]}},
        "color_metadata": {"input_identity": "ICC digest and cICP/sRGB/gAMA/cHRM metadata checked for known space; sBIT is sample precision, not color identity" if known_space else "not-checked-unknown-space",
                            "output_policy": "compatible color identity chunks are retained; unrelated ancillary chunks and source-only transparency metadata are omitted",
                            "composite_metadata_chunks": [name.decode("ascii") for name, _ in _metadata_output(layer_set["layers"][0])] if known_space else []},
        "layer_facts": layer_facts, "objects": object_facts, "source_comparison": source_comparison,
        "opaque_union_seams": seam_results, "protected_regions": protected_results,
        "ownership_mismatch_pixels": ownership_mismatch_count,
        "semantic_assessment": {"status": "not-an-acceptance-decision", "authority_state": authority_status,
                                "observed_constraint_state": observed_constraint_state, "constraint_consistency": constraint_state,
                                "owner_visual_acceptance": "not-evaluated", "native_assembly_or_compile_gate": "not-evaluated"},
        "diagnostic_outputs": ([composite_record] if composite_record else []) + diagnostic_records,
        "resource_bounds": {"work_units": work_units, "maximum_work_units": MAX_AUDIT_WORK, "estimated_peak_buffer_bytes": working_bytes,
                            "maximum_estimated_peak_buffer_bytes": MAX_WORKING_BYTES, "aggregate_input_bytes": aggregate_input_bytes,
                            "maximum_aggregate_input_bytes": MAX_AGGREGATE_INPUT_BYTES, "retained_color_metadata_bytes": layer_set["metadata_bytes"] + source["metadata_bytes"],
                            "maximum_retained_color_metadata_bytes": MAX_RETAINED_METADATA_BYTES, "maximum_components": MAX_COMPONENTS,
                            "maximum_seconds": MAX_OPERATION_SECONDS},
        "runtime": {"python": os.sys.version.split()[0], "zlib": __import__("zlib").ZLIB_VERSION,
                    "elapsed_seconds": round(time.monotonic() - started, 6)},
        "limitations": ["Audit computes declared facts and consistency diagnostics; it does not infer semantic ownership, repair samples, or pass native or owner-acceptance gates",
                        "One layer per object; integer translation only; no scaling, blend modes, matte inference, or hidden-content recovery",
                        "Contamination indicators are advisory only; component or alpha heuristics do not decide correctness",
                        "PNG output read-back uses the same bounded runtime decoder; independent fixture readers are used by regression tests"] + (["Unknown compositing space: reference composite and color-dependent source comparison were explicitly skipped; color/profile identity was not checked"] if not known_space else []),
    }
    files = dict(diagnostic_pngs)
    if composite_png is not None:
        files["reference-composite.png"] = composite_png
    _check_time(deadline)
    files["report.json"] = _json_bytes(report)
    _check_time(deadline)
    if len(files["report.json"]) > 8 * 1024 * 1024:
        _error("limit-exceeded", "Layer audit JSON report exceeds the 8 MiB output bound")
    _check_time(deadline)
    directory, published = _publish(root, request["directory"], files, deadline)
    return {"status": report["status"], "operation": "image.layer-audit.v1", "directory": directory,
            "artifacts": published, "constraint_consistency": constraint_state,
            "composite_produced": composite_png is not None, "elapsed_seconds": round(time.monotonic() - started, 6)}


def layer_audit_operation(root: Path, request: dict) -> dict:
    started = time.monotonic()
    return _audit_layers(root, request, started, started + MAX_OPERATION_SECONDS)
