"""Image inspection, explicit registration, and independent square PNG export."""

from __future__ import annotations

import math
import struct
import zlib
from array import array
from pathlib import Path

from .png import decode_png, inspect_png, PNG_SIGNATURE
from .safeio import StudioError, atomic_write_new, checked_path, read_bounded, sha256_bytes


def inspect_operation(root: Path, source: str) -> dict:
    path = checked_path(root, source)
    data = read_bounded(path)
    if not path.is_file():
        raise StudioError("unsupported-format", "Image inspection requires a regular image file")
    facts = inspect_png(data)
    return {"status": "succeeded", "operation": "image.inspect.v1", "source": source, "facts": facts,
            "checks": ["signature", "chunk-order", "chunk-crc", "bounded-decompression", "native-sample-depth", "alpha-channel-and-opacity", "profile-chunks", "file-sha256"],
            "limitations": ["PNG RGB/RGBA 8/16-bit, noninterlaced only", "palette, grayscale, interlaced and CgBI decoding unsupported", "unknown ICC profiles are hashed and retained as unknown"]}


def _pixel_samples(facts: dict, samples: bytes, x: int, y: int) -> tuple[int, ...]:
    channels = facts["channels"]
    depth = facts["bit_depth"]
    bps = depth // 8
    offset = (y * facts["width"] + x) * channels * bps
    if depth == 8:
        return tuple(samples[offset:offset + channels])
    return struct.unpack_from(">" + "H" * channels, samples, offset)


def _linear(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def _visible_pixel(facts: dict, values: tuple[int, ...], background: tuple[float, float, float]) -> tuple[float, float, float]:
    scale = 255 if facts["bit_depth"] == 8 else 65535
    if facts["color_type"] == 6:
        rgb, alpha = values[:3], values[3] / scale
    else:
        rgb = values[:3]
        key = facts["trns_rgb_key"]
        alpha = 0.0 if key is not None and tuple(values) == tuple(key) else 1.0
    color = tuple(_linear(channel / scale) for channel in rgb)
    return tuple(alpha * c + (1 - alpha) * _linear(bg) for c, bg in zip(color, background))


def compare_operation(root: Path, request: dict) -> dict:
    source_name = request.get("source")
    candidate_name = request.get("candidate")
    source_path = checked_path(root, source_name)
    candidate_path = checked_path(root, candidate_name)
    source_data, candidate_data = read_bounded(source_path), read_bounded(candidate_path)
    a, sa = decode_png(source_data)
    b, sb = decode_png(candidate_data)
    registration = request.get("registration")
    if not isinstance(registration, dict) or set(registration) != {"dx", "dy"} or any(isinstance(registration[k], bool) or not isinstance(registration[k], int) for k in ("dx", "dy")):
        raise StudioError("invalid-registration", "Registration must declare integer dx and dy; no automatic alignment is performed")
    dx, dy = registration["dx"], registration["dy"]
    x0, y0 = max(0, -dx), max(0, -dy)
    x1, y1 = min(a["width"], b["width"] - dx), min(a["height"], b["height"] - dy)
    if x1 <= x0 or y1 <= y0:
        raise StudioError("registration-no-overlap", "Explicit translation leaves no overlapping pixels")
    mode = request.get("comparison", "native-samples")
    pixel_count = (x1 - x0) * (y1 - y0)
    if pixel_count > 4_194_304:
        raise StudioError("limit-exceeded", "A comparison is limited to 4194304 registered pixels")
    protected = request.get("protected_regions", [])
    if not isinstance(protected, list) or len(protected) > 128:
        raise StudioError("invalid-registration", "protected_regions must be a list of at most 128 rectangles")
    for rect in protected:
        if not isinstance(rect, dict) or set(rect) != {"x", "y", "width", "height"} or any(isinstance(rect[k], bool) or not isinstance(rect[k], int) or rect[k] < 0 for k in rect) or rect["width"] == 0 or rect["height"] == 0 or rect["x"] + rect["width"] > a["width"] or rect["y"] + rect["height"] > a["height"]:
            raise StudioError("invalid-registration", "Protected rectangles must be nonempty and inside the source image")
    protected_counts = [0] * len(protected)
    protected_coverage = []
    for rect in protected:
        covered_x0, covered_x1 = max(rect["x"], x0), min(rect["x"] + rect["width"], x1)
        covered_y0, covered_y1 = max(rect["y"], y0), min(rect["y"] + rect["height"], y1)
        covered = max(0, covered_x1 - covered_x0) * max(0, covered_y1 - covered_y0)
        expected = rect["width"] * rect["height"]
        if covered != expected:
            raise StudioError("protected-region-uncovered", "Every protected source rectangle must be fully covered by the registered overlap", {"rectangle": rect, "covered_pixels": covered, "uncompared_pixels": expected - covered})
        protected_coverage.append({"rectangle": rect, "compared_pixels": covered, "uncompared_pixels": 0})
    differences = 0
    maximum = 0.0
    total = 0.0
    different_bounds = None
    if mode == "native-samples":
        if (a["bit_depth"], a["color_type"]) != (b["bit_depth"], b["color_type"]):
            raise StudioError("incompatible-samples", "Native-depth equality requires identical PNG bit depth and color type")
        scale = 255 if a["bit_depth"] == 8 else 65535
        for y in range(y0, y1):
            for x in range(x0, x1):
                av, bv = _pixel_samples(a, sa, x, y), _pixel_samples(b, sb, x + dx, y + dy)
                deltas = tuple(abs(xv - yv) for xv, yv in zip(av, bv))
                delta = max(deltas, default=0)
                if delta:
                    differences += 1
                    maximum = max(maximum, float(delta))
                    total += sum(deltas)
                    different_bounds = _expand_bounds(different_bounds, x, y)
                    for index, rect in enumerate(protected):
                        if _inside(rect, x, y) and delta:
                            protected_counts[index] += 1
        alpha_semantics_equal = (a["trns_rgb_key"], a["alpha_channel"], a["alpha_sample_range"], a["fully_opaque"]) == (b["trns_rgb_key"], b["alpha_channel"], b["alpha_sample_range"], b["fully_opaque"])
        profile_facts = ("color_profile", "icc", "srgb_rendering_intent", "gamma_integer", "chromaticities", "cicp", "srgb_metadata_consistent", "orientation")
        profile_facts_equal = all(a[key] == b[key] for key in profile_facts)
        profile_interpretation_known = a["color_profile"] == b["color_profile"] == "sRGB-chunk" and a["srgb_metadata_consistent"] and b["srgb_metadata_consistent"] and a["orientation"] in {None, 1} and b["orientation"] in {None, 1}
        metric = {"space": "exact stored integer samples", "bit_depth": a["bit_depth"], "channel_count": a["channels"], "profile_conversion": False, "resampling": False, "alpha_semantics_equal": alpha_semantics_equal, "profile_facts_equal": profile_facts_equal, "profile_interpretation_known": profile_interpretation_known}
        normalized_max = maximum / scale
        normalized_mean = total / (pixel_count * a["channels"] * scale)
    elif mode == "visible-srgb":
        if a["orientation"] not in {None, 1} or b["orientation"] not in {None, 1}:
            raise StudioError("unsupported-orientation", "Visible sRGB comparison requires PNG EXIF orientation to be absent or 1")
        if a["bit_depth"] != 8 or b["bit_depth"] != 8:
            raise StudioError("unsupported-visible-comparison", "Visible comparison currently supports 8-bit tagged sRGB PNG only")
        if a["color_profile"] != "sRGB-chunk" or b["color_profile"] != "sRGB-chunk" or not a["srgb_metadata_consistent"] or not b["srgb_metadata_consistent"]:
            raise StudioError("profile-incompatible", "Visible comparison requires an explicit sRGB chunk on both PNGs; ICC conversion is not implemented")
        raw_background = request.get("background_srgb")
        if not isinstance(raw_background, list) or len(raw_background) != 3 or any(not isinstance(x, (int, float)) or isinstance(x, bool) or not math.isfinite(x) or x < 0 or x > 1 for x in raw_background):
            raise StudioError("comparison-background-required", "Visible comparison requires an explicit sRGB compositing background [0..1]")
        background = tuple(float(v) for v in raw_background)
        for y in range(y0, y1):
            for x in range(x0, x1):
                av = _visible_pixel(a, _pixel_samples(a, sa, x, y), background)
                bv = _visible_pixel(b, _pixel_samples(b, sb, x + dx, y + dy), background)
                delta = max(abs(v1 - v2) for v1, v2 in zip(av, bv))
                if delta > 1e-12:
                    differences += 1
                    maximum = max(maximum, delta)
                    total += sum(abs(v1 - v2) for v1, v2 in zip(av, bv)) / 3
                    different_bounds = _expand_bounds(different_bounds, x, y)
                    for index, rect in enumerate(protected):
                        if _inside(rect, x, y):
                            protected_counts[index] += 1
        metric = {"space": "linear-light sRGB, premultiplied and composited", "background_srgb": list(background), "profile_conversion": "none; both explicitly sRGB-tagged", "resampling": False, "profile_interpretation_known": True}
        normalized_max = maximum
        normalized_mean = total / pixel_count
    else:
        raise StudioError("unsupported-comparison", "comparison must be native-samples or visible-srgb")
    overlap_equal = differences == 0
    full_canvas_equal = overlap_equal and dx == 0 and dy == 0 and (a["width"], a["height"]) == (b["width"], b["height"])
    semantic_equal = overlap_equal
    appearance_equivalence = "equivalent-for-explicit-srgb-comparison" if mode == "visible-srgb" and overlap_equal and full_canvas_equal else "different"
    if mode == "native-samples":
        semantic_equal = overlap_equal and alpha_semantics_equal and profile_facts_equal and profile_interpretation_known
        if overlap_equal and not full_canvas_equal:
            appearance_equivalence = "overlap-only"
        elif overlap_equal and not profile_interpretation_known:
            appearance_equivalence = "unknown-profile-or-orientation"
        elif semantic_equal:
            appearance_equivalence = "equivalent-for-matching-known-profile-and-samples"
    return {
        "status": "succeeded", "operation": "image.register-compare.v1",
        "source": {"path": source_name, "sha256": sha256_bytes(source_data), "profile": a["color_profile"], "depth": a["bit_depth"]},
        "candidate": {"path": candidate_name, "sha256": sha256_bytes(candidate_data), "profile": b["color_profile"], "depth": b["bit_depth"]},
        "registration": {"kind": "explicit-integer-translation", "dx": dx, "dy": dy, "overlap": {"source_x": [x0, x1], "source_y": [y0, y1], "pixel_count": pixel_count, "source_pixels_excluded": a["width"] * a["height"] - pixel_count, "candidate_pixels_excluded": b["width"] * b["height"] - pixel_count}},
        "comparison": metric,
        "metrics": {"different_pixel_count": differences, "overlap_samples_equal": overlap_equal, "full_canvas_equal": full_canvas_equal, "semantic_equal": semantic_equal if mode == "native-samples" else None, "appearance_equivalence": appearance_equivalence, "equal": overlap_equal, "max_channel_delta": round(normalized_max, 9), "mean_absolute_channel_delta": round(normalized_mean, 9), "different_bounds": different_bounds, "protected_regions": protected, "protected_region_coverage": protected_coverage, "protected_region_different_pixels": protected_counts},
        "limitations": ["No automatic alignment, scale, rotation or warp", "Metrics do not certify semantic or owner acceptance"]}


def _expand_bounds(bounds: list[int] | None, x: int, y: int) -> list[int]:
    if bounds is None:
        return [x, y, x, y]
    bounds[0], bounds[1] = min(bounds[0], x), min(bounds[1], y)
    bounds[2], bounds[3] = max(bounds[2], x), max(bounds[3], y)
    return bounds


def _inside(rect: object, x: int, y: int) -> bool:
    if not isinstance(rect, dict) or set(rect) != {"x", "y", "width", "height"}:
        raise StudioError("invalid-registration", "Protected regions must be {x,y,width,height} rectangles")
    if any(isinstance(rect[k], bool) or not isinstance(rect[k], int) or rect[k] < 0 for k in rect):
        raise StudioError("invalid-registration", "Protected rectangle values must be nonnegative integers")
    return rect["x"] <= x < rect["x"] + rect["width"] and rect["y"] <= y < rect["y"] + rect["height"]


def _chunk(name: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF)


def _encode_rgb(width: int, height: int, depth: int, samples: bytes, metadata_chunks: list[tuple[bytes, bytes]]) -> bytes:
    channels = 3
    expected = width * height * channels * depth // 8
    if len(samples) != expected:
        raise StudioError("invalid-output", "RGB output sample buffer has the wrong byte length")
    row_bytes = width * channels * (depth // 8)
    scanlines = b"".join(b"\x00" + samples[y * row_bytes:(y + 1) * row_bytes] for y in range(height))
    result = [PNG_SIGNATURE, _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, 2, 0, 0, 0))]
    result.extend(_chunk(name, payload) for name, payload in metadata_chunks)
    result.extend([_chunk(b"IDAT", zlib.compress(scanlines, 6)), _chunk(b"IEND", b"")])
    return b"".join(result)


def _area_weights(source_size: int, target_size: int) -> list[list[tuple[int, float]]]:
    scale = source_size / target_size
    result = []
    for target in range(target_size):
        start, end = target * scale, (target + 1) * scale
        first, last = math.floor(start), math.ceil(end)
        weights = []
        for source in range(first, last):
            weight = max(0.0, min(end, source + 1) - max(start, source)) / scale
            if weight:
                weights.append((source, weight))
        result.append(weights)
    return result


def _resize_srgb_area(samples: bytes, size: int) -> bytes:
    """Downsample opaque RGB sRGB pixels with deterministic separable linear-light area coverage."""
    target = 1024
    intermediate_bytes = size * target * 3 * 4
    if intermediate_bytes > 64 * 1024 * 1024:
        raise StudioError("limit-exceeded", "Square export resampling intermediate exceeds 64 MiB")
    x_weights, y_weights = _area_weights(size, target), _area_weights(size, target)
    linear = tuple(_linear(value / 255) for value in range(256))
    intermediate = array("f", [0.0]) * (size * target * 3)
    for y in range(size):
        row_start = y * size * 3
        for x, weights in enumerate(x_weights):
            dest = (y * target + x) * 3
            for channel in range(3):
                intermediate[dest + channel] = sum(linear[samples[row_start + source * 3 + channel]] * weight for source, weight in weights)
    output = bytearray(target * target * 3)
    offset = 0
    for y, weights in enumerate(y_weights):
        for x in range(target):
            bases = [(source * target + x) * 3 for source, _ in weights]
            for channel in range(3):
                value = sum(intermediate[base + channel] * weight for base, (_, weight) in zip(bases, weights))
                encoded = 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055
                output[offset] = min(255, max(0, round(encoded * 255)))
                offset += 1
    return bytes(output)


def square_export_eligibility(facts: dict, metadata_chunks: list[str], profile_assumption: dict | None) -> dict:
    """Classify the same bounded export routes used by execution and package validation."""
    if facts.get("orientation") not in {None, 1}:
        raise StudioError("orientation-unsupported", "PNG EXIF orientation must be absent or 1; no implicit orientation transform is applied")
    width, height = facts.get("width"), facts.get("height")
    if not isinstance(width, int) or not isinstance(height, int) or width != height or width < 1024:
        raise StudioError("unsupported-export-size", "Conventional export requires a square source at least 1024x1024; crop and upscale are unsupported")
    if width > 2048:
        raise StudioError("unsupported-export-size", "Conventional export resampling is bounded to square sources no larger than 2048x2048")
    if not facts.get("fully_opaque") or facts.get("trns_chunk"):
        raise StudioError("unsuitable-transparent-source", "Conventional output requires fully opaque pixels and no tRNS chunk")
    if facts.get("color_type") not in {2, 6}:
        raise StudioError("unsupported-format", "Square export supports RGB/RGBA PNG only")
    if profile_assumption is not None and (
        not isinstance(profile_assumption, dict)
        or set(profile_assumption) != {"profile", "authorization_reference", "interpretation"}
        or profile_assumption.get("profile") != "sRGB"
        or not isinstance(profile_assumption.get("authorization_reference"), str)
        or not profile_assumption["authorization_reference"].strip()
        or not isinstance(profile_assumption.get("interpretation"), str)
        or not profile_assumption["interpretation"].strip()
    ):
        raise StudioError("profile-assumption-invalid", "An assumed-sRGB interpretation needs a profile, authorization reference, and explanation")

    names = set(metadata_chunks)
    resized = width != 1024
    if not resized:
        if profile_assumption is not None:
            raise StudioError("profile-assumption-not-applicable", "Assumed sRGB applies only when the derivative is resampled and tagged")
        return {"route": "copy-rgb" if facts["color_type"] == 2 else "drop-opaque-rgba", "resized": False,
                "source_profile_knowledge": "known" if facts.get("color_profile") == "sRGB-chunk" and facts.get("srgb_metadata_consistent") is True else "unknown"}

    if facts.get("bit_depth") != 8 or facts.get("icc") is not None or names & {"cICP", "eXIf"}:
        raise StudioError("profile-unknown", "Resizing is limited to opaque 8-bit PNGs without ICC, cICP or orientation metadata")
    if facts.get("color_profile") == "sRGB-chunk" and facts.get("srgb_metadata_consistent") is True:
        if profile_assumption is not None:
            raise StudioError("profile-assumption-conflicts", "An assumed profile cannot override a source already tagged as consistent sRGB")
        return {"route": "resample-tagged-srgb", "resized": True, "source_profile_knowledge": "known"}
    if facts.get("color_profile") == "untagged":
        conflicting = names & {"iCCP", "sRGB", "gAMA", "cHRM", "cICP", "bKGD", "sBIT"}
        if conflicting or facts.get("unknown_ancillary_chunks"):
            raise StudioError("profile-unknown", "Assumed-sRGB resizing rejects untagged PNGs with competing or unknown ancillary color metadata")
        if profile_assumption is None:
            raise StudioError("profile-assumption-required", "Untagged resizing requires an explicit structured sRGB assumption and authorization reference")
        return {"route": "resample-assumed-srgb", "resized": True, "source_profile_knowledge": "unknown"}
    raise StudioError("profile-unknown", "Resizing requires a consistent sRGB tag or an explicitly authorized assumption for otherwise untagged samples")


def square_export_operation(root: Path, request: dict) -> dict:
    source_name = request.get("source")
    output_name = request.get("output")
    source_path = checked_path(root, source_name)
    output_path = checked_path(root, output_name, must_exist=False)
    source_data = read_bounded(source_path)
    facts, samples = decode_png(source_data)
    chunks = _all_chunks(source_data)
    metadata_chunks = [name.decode("ascii") for name, _ in chunks]
    profile_assumption = request.get("source_profile_assumption")
    eligibility = square_export_eligibility(facts, metadata_chunks, profile_assumption)
    review = request.get("visual_review")
    if not isinstance(review, dict) or review.get("result") != "passed" or review.get("reviewer") not in {"agent-self-review", "owner"} or review.get("unmasked") is not True or review.get("full_bleed") is not True or review.get("baked_system_mask") is not False or not isinstance(review.get("evidence"), str) or not review["evidence"].strip():
        raise StudioError("visual-review-required", "Visual evidence must explicitly attest to unmasked, full-bleed art with no baked system mask")
    profile_interpretation = request.get("profile_interpretation")
    if profile_assumption is not None:
        if profile_interpretation is not None and profile_interpretation != profile_assumption["interpretation"]:
            raise StudioError("profile-assumption-invalid", "Free-form and structured profile interpretations conflict")
        profile_interpretation = profile_assumption["interpretation"]
    if not isinstance(profile_interpretation, str) or not profile_interpretation.strip():
        raise StudioError("profile-unknown", "An explicit source profile interpretation is required")
    resized = eligibility["resized"]
    if profile_assumption is not None and not resized:
        raise StudioError("profile-assumption-not-applicable", "Assumed sRGB applies only when the derivative is resampled and tagged")
    if resized:
        names = {name for name, _ in chunks}
        if facts["color_profile"] == "sRGB-chunk" and facts["srgb_metadata_consistent"]:
            output_srgb_intent = next(payload for name, payload in chunks if name == b"sRGB")
            source_profile_knowledge = "known"
            derivation_profile = "explicit sRGB"
        elif facts["color_profile"] == "untagged":
            output_srgb_intent = b"\x00"
            source_profile_knowledge = "unknown"
            derivation_profile = f"sRGB assumed for this derivative under {profile_assumption['authorization_reference']}"
        else:
            raise StudioError("profile-unknown", "Resizing requires a consistent sRGB tag or an explicitly authorized assumption for otherwise untagged samples")
        if facts["color_type"] == 6:
            samples = bytes(samples[index] for index in range(len(samples)) if index % 4 != 3)
        rgb = _resize_srgb_area(samples, facts["width"])
        output = _encode_rgb(1024, 1024, 8, rgb, [(b"sRGB", output_srgb_intent)])
        derivation = f"opaque 8-bit {derivation_profile} source downsampled from {facts['width']}x{facts['height']} to 1024x1024 by separable linear-light area coverage; no crop, stretch or system mask"
    elif facts["color_type"] == 2:
        output = source_data
        derivation = "lossless byte-for-byte copy of an already 1024x1024 opaque RGB PNG"
    elif facts["color_type"] == 6:
        channels, bps = facts["channels"], facts["bit_depth"] // 8
        pixel_bytes = channels * bps
        rgb = bytearray(facts["width"] * facts["height"] * 3 * bps)
        dest = 0
        for offset in range(0, len(samples), pixel_bytes):
            if facts["bit_depth"] == 8:
                if samples[offset + 3] != 255:
                    raise StudioError("unsuitable-transparent-source", "RGBA source contains non-opaque alpha samples")
                rgb[dest:dest + 3] = samples[offset:offset + 3]
            else:
                alpha = struct.unpack_from(">H", samples, offset + 6)[0]
                if alpha != 65535:
                    raise StudioError("unsuitable-transparent-source", "16-bit RGBA source contains non-opaque alpha samples")
                rgb[dest:dest + 6] = samples[offset:offset + 6]
            dest += 3 * bps
        allowed = {b"sRGB", b"iCCP", b"gAMA", b"cHRM", b"cICP", b"eXIf", b"sBIT", b"pHYs", b"bKGD"}
        metadata = [(name, payload[:3] if name == b"sBIT" and len(payload) == 4 else payload) for name, payload in _all_chunks(source_data) if name in allowed]
        output = _encode_rgb(facts["width"], facts["height"], facts["bit_depth"], bytes(rgb), metadata)
        derivation = "decoded and re-encoded opaque RGBA samples with the alpha channel removed; allowlisted color/physical metadata retained, unsafe ancillary metadata omitted; no color conversion or resampling"
    else:
        raise StudioError("unsupported-format", "Square export supports RGB/RGBA PNG only")
    out_facts, _ = decode_png(output)
    if (out_facts["width"], out_facts["height"], out_facts["color_type"], out_facts["trns_chunk"], out_facts["fully_opaque"]) != (1024, 1024, 2, False, True):
        raise StudioError("output-validation-failed", "Encoded square output did not meet the RGB opaque no-tRNS contract")
    atomic_write_new(output_path, output)
    input_chunks = [name.decode("ascii") for name, _ in _all_chunks(source_data)]
    output_chunks = [name.decode("ascii") for name, _ in _all_chunks(output)]
    source_profile_knowledge = source_profile_knowledge if resized else "known" if facts["color_profile"] == "sRGB-chunk" and facts["srgb_metadata_consistent"] else "unknown"
    return {"status": "succeeded", "operation": "image.square-export.v1", "source": {"path": source_name, "sha256": sha256_bytes(source_data), "profile_knowledge": source_profile_knowledge, "facts": facts, "metadata_chunks": input_chunks}, "output": {"path": output_name, "sha256": sha256_bytes(output), "bytes": len(output), "facts": out_facts, "metadata_chunks": output_chunks}, "derivation": derivation, "profile_interpretation": profile_interpretation.strip(), "source_profile_assumption": profile_assumption, "visual_review": review, "scope": {"dimensions": "1024x1024", "alpha_channel": False, "trns_chunk": False, "resampling": "separable linear-light area downsampling" if resized else "none", "color_conversion": "sRGB transfer decode/encode for resampling" if resized else "none", "source_profile_knowledge": source_profile_knowledge, "assumption_applies_to": "derivative only" if profile_assumption is not None else None, "system_mask_applied": False, "metadata_policy": "sRGB rendering intent retained for tagged input; an explicit assumed-sRGB interpretation is written only to the derivative; safe color and physical metadata retained on opaque-RGBA channel removal; opaque RGB 1024 input copied byte-for-byte", "dropped_metadata_chunks": sorted(set(input_chunks) - set(output_chunks))}, "limitations": ["Tool validates declared visual review evidence but does not judge arbitrary art", "Only square opaque 8-bit sRGB downsampling from 1025-2048 pixels is supported; crop, upscale, arbitrary ICC transforms and 16-bit downconversion are unsupported"]}


def _all_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    offset = len(PNG_SIGNATURE)
    chunks = []
    while offset + 12 <= len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        name = data[offset + 4:offset + 8]
        payload = data[offset + 8:offset + 8 + length]
        chunks.append((name, payload))
        offset += length + 12
    return chunks
