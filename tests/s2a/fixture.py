"""Deterministic, original Tidal Relay engineering fixture; test-only, no providers."""

from __future__ import annotations

import json
import math
import struct
import sys
import zlib
from pathlib import Path


def chunk(name: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF)


def png(width: int, height: int, channels: int, pixels: bytes, *, depth: int = 8, srgb: bool = True, extra_chunks: tuple[tuple[bytes, bytes], ...] = ()) -> bytes:
    bpc = depth // 8
    row_size = width * channels * bpc
    rows = b"".join(b"\x00" + pixels[y * row_size:(y + 1) * row_size] for y in range(height))
    color_type = {3: 2, 4: 6}[channels]
    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0))]
    if srgb:
        parts.append(chunk(b"sRGB", b"\x00"))
    parts.extend(chunk(name, payload) for name, payload in extra_chunks)
    parts.extend((chunk(b"IDAT", zlib.compress(rows, 6)), chunk(b"IEND", b"")))
    return b"".join(parts)


def blank(width: int, height: int, rgba=(0, 0, 0, 0)) -> bytearray:
    return bytearray(bytes(rgba) * (width * height))


def put(data: bytearray, width: int, height: int, x: int, y: int, rgba: tuple[int, int, int, int]) -> None:
    if 0 <= x < width and 0 <= y < height:
        at = (y * width + x) * 4
        data[at:at + 4] = bytes(rgba)


def disk(data: bytearray, width: int, height: int, cx: int, cy: int, radius: int, color: tuple[int, int, int, int]) -> None:
    r2 = radius * radius
    for y in range(cy - radius, cy + radius + 1):
        for x in range(cx - radius, cx + radius + 1):
            if (x - cx) ** 2 + (y - cy) ** 2 <= r2:
                put(data, width, height, x, y, color)


def line(data: bytearray, width: int, height: int, a: tuple[int, int], b: tuple[int, int], thickness: int, color: tuple[int, int, int, int]) -> None:
    x0, y0 = a
    x1, y1 = b
    steps = max(abs(x1 - x0), abs(y1 - y0), 1)
    for step in range(steps + 1):
        x = round(x0 + (x1 - x0) * step / steps)
        y = round(y0 + (y1 - y0) * step / steps)
        disk(data, width, height, x, y, thickness // 2, color)


def polygon(data: bytearray, width: int, height: int, points: list[tuple[int, int]], color: tuple[int, int, int, int]) -> None:
    min_y, max_y = min(y for _, y in points), max(y for _, y in points)
    for y in range(min_y, max_y + 1):
        crossings = []
        for index, (x0, y0) in enumerate(points):
            x1, y1 = points[(index + 1) % len(points)]
            if (y0 <= y < y1) or (y1 <= y < y0):
                crossings.append(round(x0 + (y - y0) * (x1 - x0) / (y1 - y0)))
        crossings.sort()
        for index in range(0, len(crossings) - 1, 2):
            for x in range(crossings[index], crossings[index + 1] + 1):
                put(data, width, height, x, y, color)


def gradient(width: int, height: int) -> bytes:
    pixels = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            t = min(1.0, max(0.0, 0.62 * x / max(1, width - 1) + 0.38 * y / max(1, height - 1)))
            color = (round(10 + 21 * t), round(43 + 105 * t), round(76 + 119 * t))
            i = (y * width + x) * 3
            pixels[i:i + 3] = bytes(color)
    return bytes(pixels)


def scale_rgba(source: bytes, sw: int, sh: int, dw: int, dh: int) -> bytes:
    out = bytearray(dw * dh * 4)
    for y in range(dh):
        sy = min(sh - 1, y * sh // dh)
        for x in range(dw):
            sx = min(sw - 1, x * sw // dw)
            src, dst = (sy * sw + sx) * 4, (y * dw + x) * 4
            out[dst:dst + 4] = source[src:src + 4]
    return bytes(out)


def composite(destination: bytearray, source: bytes, width: int, height: int, scale: int = 2) -> None:
    for y in range(height):
        for x in range(width):
            si = (y * width + x) * 4
            sr, sg, sb, alpha8 = source[si:si + 4]
            alpha = alpha8 / 255.0
            if alpha == 0:
                continue
            for oy in range(scale):
                for ox in range(scale):
                    di = ((y * scale + oy) * (width * scale) + x * scale + ox) * 3
                    destination[di] = round(sr * alpha + destination[di] * (1 - alpha))
                    destination[di + 1] = round(sg * alpha + destination[di + 1] * (1 - alpha))
                    destination[di + 2] = round(sb * alpha + destination[di + 2] * (1 - alpha))


def create(root: Path) -> dict:
    (root / "source").mkdir(parents=True, exist_ok=True)
    (root / "layers").mkdir(parents=True, exist_ok=True)
    width = height = 512
    field = gradient(width, height)
    root_field = bytearray(width * height * 4)
    for i in range(width * height):
        root_field[i * 4:i * 4 + 4] = field[i * 3:i * 3 + 3] + b"\xff"
    orb = blank(width, height)
    disk(orb, width, height, 373, 132, 54, (255, 203, 115, 255))
    disk(orb, width, height, 355, 115, 15, (255, 230, 180, 220))
    tower = blank(width, height)
    polygon(tower, width, height, [(215, 414), (232, 188), (280, 188), (297, 414)], (220, 246, 244, 255))
    polygon(tower, width, height, [(198, 416), (204, 397), (308, 397), (314, 416)], (103, 202, 199, 255))
    polygon(tower, width, height, [(219, 218), (229, 190), (283, 190), (293, 218)], (255, 220, 144, 255))
    line(tower, width, height, (256, 244), (256, 368), 12, (25, 73, 91, 255))
    disk(tower, width, height, 256, 255, 13, (242, 254, 242, 255))
    signal = blank(width, height)
    disk(signal, width, height, 256, 178, 13, (255, 114, 97, 255))
    disk(signal, width, height, 256, 178, 5, (255, 238, 191, 255))
    for x, y, radius in [(120, 128, 4), (145, 170, 3), (386, 251, 4), (350, 324, 3), (98, 293, 3), (419, 370, 4)]:
        disk(signal, width, height, x, y, radius, (212, 245, 238, 235))
    layers = {"00-field.png": bytes(root_field), "01-orb.png": bytes(orb), "02-relay.png": bytes(tower), "03-signal.png": bytes(signal)}
    for name, pixels in layers.items():
        channels = 3 if name == "00-field.png" else 4
        if channels == 3:
            # Build the RGB field directly from the gradient; the semantic layer stays opaque.
            raw = field
        else:
            raw = pixels
        (root / "layers" / name).write_bytes(png(width, height, channels, raw))

    full = bytearray(gradient(1024, 1024))
    orb1024 = scale_rgba(bytes(orb), width, height, 1024, 1024)
    tower1024 = scale_rgba(bytes(tower), width, height, 1024, 1024)
    signal1024 = scale_rgba(bytes(signal), width, height, 1024, 1024)
    for layer in (orb1024, tower1024, signal1024):
        composite(full, layer, 1024, 1024, scale=1)
    original = png(1024, 1024, 3, bytes(full))
    (root / "source" / "tidal-relay-original.png").write_bytes(original)
    spec = {
        "schema_version": 1,
        "document_name": "TidalRelay",
        "source_revision_id": "tidal-relay-source-r1",
        "source_artwork": "source/tidal-relay-original.png",
        "fill": {"linear-gradient": ["extended-srgb:0.76000,0.93000,1.00000,1.00000", "extended-srgb:0.50000,0.82000,0.94000,1.00000"]},
        "squares": "shared",
        "groups": [
            {"name": "Signal", "layers": [{"name": "signal-details", "source": "layers/03-signal.png", "asset_name": "03-signal.png", "semantic_role": "small beacon and independent navigational signals", "source_region": [94, 124, 330, 256], "alpha_semantics": "straight alpha; transparent exterior is intentional", "position": {"scale": 2.0, "translation-in-points": [0, 0]}, "glass": True, "hidden-specializations": [{"appearance": "dark", "value": True}, {"appearance": "tinted", "value": True}]}], "material": {"refractivity": {"depth": 0, "enabled": False, "strength": 0.0}, "shadow": {"kind": "neutral", "opacity": 0.0}, "specular": False, "translucency": {"enabled": False, "value": 0.0}}},
            {"name": "Relay", "layers": [{"name": "relay-tower", "source": "layers/02-relay.png", "asset_name": "02-relay.png", "semantic_role": "central lighthouse-like tidal relay tower", "source_region": [198, 188, 116, 228], "alpha_semantics": "straight alpha; transparent exterior is intentional", "position": {"scale": 2.0, "translation-in-points": [0, 0]}, "glass": True}], "refractivity": {"depth": 0, "enabled": False, "strength": 0.0}, "shadow": {"kind": "neutral", "opacity": 0.0}, "specular": False, "translucency": {"enabled": False, "value": 0.0}},
            {"name": "Moon", "layers": [{"name": "moon-disc", "source": "layers/01-orb.png", "asset_name": "01-orb.png", "semantic_role": "independent warm moon disc and highlight", "source_region": [319, 78, 108, 108], "alpha_semantics": "straight alpha; antialiased edge samples retained", "position": {"scale": 2.0, "translation-in-points": [0, 0]}, "glass": True}], "refractivity": {"depth": 0, "enabled": False, "strength": 0.0}, "shadow": {"kind": "neutral", "opacity": 0.0}, "specular": False, "translucency": {"enabled": False, "value": 0.0}},
            {"name": "Field", "layers": [{"name": "tidal-field", "source": "layers/00-field.png", "asset_name": "00-field.png", "semantic_role": "full-bleed ocean-sky gradient field", "source_region": [0, 0, 512, 512], "alpha_semantics": "opaque RGB full bleed", "position": {"scale": 2.0, "translation-in-points": [0, 0]}, "glass": True, "fill-specializations": [{"appearance": "dark", "value": {"solid": "extended-srgb:0.03500,0.07500,0.22000,1.00000"}}, {"appearance": "tinted", "value": {"solid": "extended-srgb:0.92000,0.08000,0.52000,1.00000"}}]}], "refractivity": {"depth": 0, "enabled": False, "strength": 0.0}, "shadow": {"kind": "neutral", "opacity": 0.0}, "specular": False, "translucency": {"enabled": False, "value": 0.0}}
        ]
    }
    (root / "native-spec.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    expectations = Path(__file__).with_name("expected-appearances.md")
    (root / "expected-appearances.md").write_text(expectations.read_text(encoding="utf-8"), encoding="utf-8")
    return spec


if __name__ == "__main__":
    create(Path(sys.argv[1]).resolve())
