"""Independent, test-only PNG fixtures and numeric oracles for S2-B2."""

from __future__ import annotations

import hashlib
import json
import math
import random
import struct
import zlib
from fractions import Fraction
from pathlib import Path


SEED = hashlib.sha256(b"ios-icon-studio-s2-b2-public-development-v1").digest()
SRGB = ((b"sRGB", b"\x00"),)


def family_seed(family: str, instance: int) -> bytes:
    return hashlib.sha256(SEED + b"/B2-v1/" + family.encode("utf-8") + struct.pack(">I", instance)).digest()


def coordinate_holdout(family: str, x: int, y: int, class_name: str) -> bool:
    value = hashlib.sha256(f"{family}:{x}:{y}:{class_name}".encode("utf-8")).digest()[0]
    return value % 5 == 0


def _chunk(name: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF)


def png_bytes(width: int, height: int, depth: int, color_type: int, samples: bytes,
              chunks: tuple[tuple[bytes, bytes], ...] = ()) -> bytes:
    channels = {2: 3, 6: 4}[color_type]
    stride = width * channels * (depth // 8)
    if depth not in {8, 16} or len(samples) != stride * height:
        raise ValueError("invalid independent PNG fixture samples")
    header = struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)
    rows = b"".join(b"\x00" + samples[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", header) +
            b"".join(_chunk(name, payload) for name, payload in chunks) +
            _chunk(b"IDAT", zlib.compress(rows, 9)) + _chunk(b"IEND", b""))


def json_bytes(document: dict) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


def write_bytes(root: Path, relative: str, data: bytes) -> dict:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"path": relative, "sha256": hashlib.sha256(data).hexdigest()}


def write_json(root: Path, relative: str, document: dict) -> dict:
    return write_bytes(root, relative, json_bytes(document))


def read_filter0(data: bytes) -> tuple[dict, bytes, list[tuple[bytes, bytes]]]:
    signature = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(signature):
        raise ValueError("not PNG")
    position = len(signature)
    chunks: list[tuple[bytes, bytes]] = []
    compressed = bytearray()
    while position < len(data):
        length = struct.unpack_from(">I", data, position)[0]
        name = data[position + 4:position + 8]
        payload = data[position + 8:position + 8 + length]
        crc = struct.unpack_from(">I", data, position + 8 + length)[0]
        if zlib.crc32(name + payload) & 0xFFFFFFFF != crc:
            raise ValueError("PNG CRC mismatch")
        position += length + 12
        if name == b"IDAT":
            compressed.extend(payload)
        else:
            chunks.append((name, payload))
        if name == b"IEND":
            break
    ihdr = next(payload for name, payload in chunks if name == b"IHDR")
    width, height, depth, color_type, compression, filtering, interlace = struct.unpack(">IIBBBBB", ihdr)
    channels = {2: 3, 6: 4}[color_type]
    stride = width * channels * (depth // 8)
    raw = zlib.decompress(compressed)
    rows = []
    for row in range(height):
        start = row * (stride + 1)
        if raw[start] != 0:
            raise ValueError("independent reader accepts only filter-0 generated output")
        rows.append(raw[start + 1:start + stride + 1])
    return {"width": width, "height": height, "depth": depth, "color_type": color_type,
            "compression": compression, "filter": filtering, "interlace": interlace}, b"".join(rows), chunks


def round_half_up(value: Fraction) -> int:
    if value < 0:
        return -round_half_up(-value)
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def quantize(value: Fraction, depth: int) -> int:
    maximum = (1 << depth) - 1
    return min(maximum, max(0, round_half_up(value * maximum)))


def srgb_decode(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def srgb_encode(value: float) -> float:
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def pixel_bytes(pixel: tuple[int, ...], depth: int) -> bytes:
    return b"".join(value.to_bytes(depth // 8, "big") for value in pixel)


def opaque_source(background: tuple[int, int, int], foreground: tuple[int, int, int], alpha: Fraction,
                  depth: int, space: str) -> tuple[int, int, int]:
    maximum = (1 << depth) - 1
    result = []
    for back_code, fore_code in zip(background, foreground):
        if space == "encoded":
            value = alpha * Fraction(fore_code, maximum) + (1 - alpha) * Fraction(back_code, maximum)
            result.append(quantize(value, depth))
        else:
            back = srgb_decode(back_code / maximum)
            fore = srgb_decode(fore_code / maximum)
            value = alpha * fore + (1 - alpha) * back
            result.append(min(maximum, max(0, math.floor(srgb_encode(value) * maximum + 0.5))))
    return tuple(result)


def generated_shape(family: str, instance: int, width: int, height: int) -> list[Fraction]:
    """Deterministic supersampled disc/polygon edge alpha, independent of runtime."""
    rng = random.Random(int.from_bytes(family_seed(family, instance)[:8], "big"))
    center_x = width * (0.45 + rng.random() * 0.1)
    center_y = height * (0.45 + rng.random() * 0.1)
    radius = min(width, height) * (0.25 + rng.random() * 0.06)
    angle = rng.random() * math.tau
    values = []
    for y in range(height):
        for x in range(width):
            coverage = 0
            for sy in range(4):
                for sx in range(4):
                    px, py = x + (sx + 0.5) / 4, y + (sy + 0.5) / 4
                    dx, dy = px - center_x, py - center_y
                    if family == "F03-rotated-polygon":
                        rx = math.cos(angle) * dx + math.sin(angle) * dy
                        ry = -math.sin(angle) * dx + math.cos(angle) * dy
                        inside = abs(rx) < radius and abs(ry) < radius * 0.68
                    else:
                        inside = dx * dx + dy * dy < radius * radius
                    coverage += int(inside)
            values.append(Fraction(coverage, 16))
    return values


def anchored_fade_case_data(family: str, depth: int, space: str) -> dict:
    """Build independent anchored linear/radial fade fixtures for F1-F2 supplementation."""
    if family not in {"F06a-anchored-linear-fade", "F06b-anchored-radial-fade"}:
        raise ValueError("Unknown anchored-fade supplement family")
    width = height = 48
    maximum = (1 << depth) - 1
    center_x = center_y = width / 2
    fade_radius = 5.5
    background = tuple(math.floor(value * maximum + 0.5) for value in (0.08, 0.42, 0.78))
    foreground = tuple(math.floor(value * maximum + 0.5) for value in (0.9, 0.12, 0.1))
    alpha_codes, trimap, foreground_colors, background_colors, source_pixels = [], [], [], [], []
    for y in range(height):
        for x in range(width):
            dx, dy = x + 0.5 - center_x, y + 0.5 - center_y
            distance = math.hypot(dx, dy)
            if distance <= fade_radius:
                if family == "F06a-anchored-linear-fade":
                    coverage = 0.25 + 0.65 * (1 - (dx + fade_radius) / (2 * fade_radius))
                else:
                    coverage = 0.25 + 0.65 * (1 - distance / fade_radius)
                alpha_code = min(maximum, max(1, math.floor(coverage * maximum + 0.5)))
                tri = 128
            elif 6.5 <= distance <= 8.5:
                alpha_code, tri = maximum, 255
            else:
                alpha_code, tri = 0, 0
            alpha_codes.append(alpha_code)
            trimap.append(tri)
            foreground_colors.append(foreground)
            background_colors.append(background)
            source_pixels.append(opaque_source(background, foreground, Fraction(alpha_code, maximum), depth, space))
    return {"width": width, "height": height, "depth": depth, "space": space,
            "alpha_codes": alpha_codes, "trimap": trimap, "foreground_colors": foreground_colors,
            "background_colors": background_colors, "source_pixels": source_pixels,
            "family": family, "instance": 0}
