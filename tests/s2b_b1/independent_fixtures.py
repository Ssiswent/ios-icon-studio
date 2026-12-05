"""Independent stdlib-only PNG fixture, reader, hash and compositor oracle."""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from fractions import Fraction


SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _chunk(name: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF)


def png_bytes(width: int, height: int, depth: int, color_type: int, samples: bytes,
              chunks: tuple[tuple[bytes, bytes], ...] = ()) -> bytes:
    channels = 3 if color_type == 2 else 4
    bps = depth // 8
    stride = width * channels * bps
    if len(samples) != stride * height:
        raise ValueError("independent fixture sample length mismatch")
    ihdr = struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)
    raw = b"".join(b"\x00" + samples[row * stride:(row + 1) * stride] for row in range(height))
    return SIGNATURE + _chunk(b"IHDR", ihdr) + b"".join(_chunk(name, value) for name, value in chunks) + _chunk(b"IDAT", zlib.compress(raw, 6)) + _chunk(b"IEND", b"")


def read_filter0(data: bytes) -> tuple[tuple[int, int, int, int], bytes, tuple[tuple[bytes, bytes], ...]]:
    if not data.startswith(SIGNATURE):
        raise ValueError("not PNG")
    pos = len(SIGNATURE)
    chunks = []
    while pos < len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        name = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        crc = struct.unpack_from(">I", data, pos + 8 + length)[0]
        if zlib.crc32(name + payload) & 0xFFFFFFFF != crc:
            raise ValueError("bad generated CRC")
        chunks.append((name, payload))
        pos += length + 12
        if name == b"IEND":
            break
    headers = [value for name, value in chunks if name == b"IHDR"]
    if len(headers) != 1:
        raise ValueError("generated PNG has invalid IHDR count")
    header = struct.unpack(">IIBBBBB", headers[0])
    width, height, depth, color_type, compression, filtering, interlace = header
    if compression or filtering or interlace:
        raise ValueError("generated PNG uses unsupported IHDR mode")
    packed = zlib.decompress(b"".join(value for name, value in chunks if name == b"IDAT"))
    stride = width * (3 if color_type == 2 else 4) * (depth // 8)
    if len(packed) != height * (stride + 1):
        raise ValueError("generated PNG scanline size mismatch")
    rows = []
    for y in range(height):
        start = y * (stride + 1)
        if packed[start] != 0:
            raise ValueError("runtime output did not use independent filter-0 path")
        rows.append(packed[start + 1:start + 1 + stride])
    return header, b"".join(rows), tuple((name, value) for name, value in chunks if name not in {b"IHDR", b"IDAT", b"IEND"})


def json_bytes(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def write_bytes(root, relative: str, data: bytes) -> dict:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": relative, "sha256": hashlib.sha256(data).hexdigest()}


def write_json(root, relative: str, document: dict) -> dict:
    return write_bytes(root, relative, json_bytes(document))


def sample_tuple(samples: bytes, index: int, depth: int, color_type: int, transparency: tuple[int, int, int] | None = None) -> tuple[int, int, int, int]:
    channels = 3 if color_type == 2 else 4
    bps = depth // 8
    offset = index * channels * bps
    values = [int.from_bytes(samples[offset + i * bps:offset + (i + 1) * bps], "big") for i in range(channels)]
    if channels == 4:
        alpha = values[3]
    else:
        alpha = 0 if transparency is not None and tuple(values[:3]) == transparency else (1 << depth) - 1
    return values[0], values[1], values[2], alpha


def native_sample_metrics(expected: bytes, actual: bytes, depth: int, channels: int) -> dict:
    """Compare complete samples as native big-endian codes, never as storage bytes."""
    if depth not in {8, 16} or channels < 1 or len(expected) != len(actual):
        raise ValueError("incompatible native sample buffers")
    bytes_per_sample = depth // 8
    stride = channels * bytes_per_sample
    if len(expected) % stride:
        raise ValueError("sample buffer is not pixel aligned")
    deltas = [abs(int.from_bytes(expected[offset:offset + bytes_per_sample], "big") -
                  int.from_bytes(actual[offset:offset + bytes_per_sample], "big"))
              for offset in range(0, len(expected), bytes_per_sample)]
    return {"sample_count": len(deltas),
            "maximum_absolute_native_code_error": max(deltas, default=0),
            "mean_absolute_native_code_error": sum(deltas) / len(deltas) if deltas else 0.0}


def round_half_up(value: Fraction) -> int:
    if value < 0:
        return -round_half_up(-value)
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def source_over_oracle(layers: list[dict], width: int, height: int, depth: int) -> bytes:
    """Exact source-over over already quantized input samples, bottom to top."""
    maximum = (1 << depth) - 1
    output = bytearray(width * height * 4 * (depth // 8))
    for y in range(height):
        for x in range(width):
            alpha = Fraction(0)
            premultiplied = [Fraction(0), Fraction(0), Fraction(0)]
            for layer in layers:
                lx, ly = x - layer["offset"][0], y - layer["offset"][1]
                if not (0 <= lx < layer["width"] and 0 <= ly < layer["height"]):
                    continue
                index = ly * layer["width"] + lx
                red, green, blue, alpha_code = sample_tuple(layer["samples"], index, depth, layer["color_type"], layer.get("transparency"))
                incoming = Fraction(alpha_code, maximum)
                for channel, code in enumerate((red, green, blue)):
                    premultiplied[channel] = Fraction(code, maximum) * incoming + premultiplied[channel] * (1 - incoming)
                alpha = incoming + alpha * (1 - incoming)
            if alpha:
                rgb = [round_half_up(value / alpha * maximum) for value in premultiplied]
                alpha_code = round_half_up(alpha * maximum)
                if alpha_code == 0:
                    rgb = [0, 0, 0]
            else:
                rgb, alpha_code = [0, 0, 0], 0
            values = (*rgb, alpha_code)
            offset = (y * width + x) * 4 * (depth // 8)
            for index, value in enumerate(values):
                output[offset + index * (depth // 8):offset + (index + 1) * (depth // 8)] = value.to_bytes(depth // 8, "big")
    return bytes(output)


def srgb_linear(code: int, maximum: int) -> float:
    value = code / maximum
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def srgb_encode(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return 12.92 * value if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def linear_srgb_oracle(layers: list[dict], width: int, height: int, depth: int) -> bytes:
    maximum = (1 << depth) - 1
    output = bytearray(width * height * 4 * (depth // 8))
    for y in range(height):
        for x in range(width):
            alpha_out = 0.0
            premultiplied = [0.0, 0.0, 0.0]
            for layer in layers:
                lx, ly = x - layer["offset"][0], y - layer["offset"][1]
                if not (0 <= lx < layer["width"] and 0 <= ly < layer["height"]):
                    continue
                pixel = sample_tuple(layer["samples"], ly * layer["width"] + lx, depth, layer["color_type"])
                incoming = pixel[3] / maximum
                transmission = 1 - incoming
                for channel, code in enumerate(pixel[:3]):
                    premultiplied[channel] = srgb_linear(code, maximum) * incoming + premultiplied[channel] * transmission
                alpha_out = incoming + alpha_out * transmission
            out_alpha = min(maximum, max(0, int(alpha_out * maximum + 0.5)))
            if alpha_out and out_alpha:
                rgb = [min(maximum, max(0, int(srgb_encode(value / alpha_out) * maximum + 0.5))) for value in premultiplied]
            else:
                rgb = [0, 0, 0]
            offset = (y * width + x) * 4 * (depth // 8)
            for index, value in enumerate((*rgb, out_alpha)):
                output[offset + index * (depth // 8):offset + (index + 1) * (depth // 8)] = value.to_bytes(depth // 8, "big")
    return bytes(output)
