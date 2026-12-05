"""Independent public B3 fixture truth math; imports no production modules."""

from __future__ import annotations

from fractions import Fraction
import hashlib
from itertools import combinations
import math
import struct
import zlib


def counter_bytes(seed: bytes, label: str, count: int) -> bytes:
    """Stable SHA-256 counter stream, independent of Python PRNG versions."""
    output = bytearray()
    counter = 0
    prefix = seed + b"\0" + label.encode("utf-8") + b"\0"
    while len(output) < count:
        output.extend(hashlib.sha256(prefix + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(output[:count])


def decode_filter0(data: bytes) -> tuple[tuple[int, int, int, int], bytes, tuple[tuple[bytes, bytes], ...]]:
    """Independent reader for the filter-0 PNG subset emitted by B3 fixtures/runtime."""
    signature = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(signature):
        raise ValueError("PNG signature mismatch")
    position = len(signature)
    chunks = []
    idat = bytearray()
    ended = False
    while position < len(data):
        if position + 12 > len(data):
            raise ValueError("truncated PNG chunk")
        length = struct.unpack_from(">I", data, position)[0]
        name = data[position + 4:position + 8]
        end = position + 8 + length
        if end + 4 > len(data):
            raise ValueError("truncated PNG payload")
        payload = data[position + 8:end]
        crc = struct.unpack_from(">I", data, end)[0]
        if zlib.crc32(name + payload) & 0xFFFFFFFF != crc:
            raise ValueError("PNG chunk CRC mismatch")
        if name == b"IDAT":
            idat.extend(payload)
        else:
            chunks.append((name, payload))
        position = end + 4
        if name == b"IEND":
            ended = True
            break
    if not ended or position != len(data):
        raise ValueError("PNG is missing IEND or has trailing bytes")
    headers = [payload for name, payload in chunks if name == b"IHDR"]
    if len(headers) != 1:
        raise ValueError("PNG must have one IHDR")
    header = struct.unpack(">IIBBBBB", headers[0])
    width, height, depth, color_type, compression, filtering, interlace = header
    if compression or filtering or interlace or color_type not in {2, 6} or depth not in {8, 16}:
        raise ValueError("unsupported generated PNG encoding")
    channels = 3 if color_type == 2 else 4
    stride = width * channels * (depth // 8)
    raw = zlib.decompress(bytes(idat))
    if len(raw) != height * (stride + 1):
        raise ValueError("PNG scanline size mismatch")
    rows = []
    for y in range(height):
        start = y * (stride + 1)
        if raw[start] != 0:
            raise ValueError("independent evaluator supports generated filter-0 PNGs only")
        rows.append(raw[start + 1:start + 1 + stride])
    metadata = tuple((name, payload) for name, payload in chunks
                     if name not in {b"IHDR", b"IEND"})
    return header, b"".join(rows), metadata


def round_half_up(value: Fraction) -> int:
    if value < 0:
        return -round_half_up(-value)
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


def composite_encoded(layers: list[tuple[int, int, int, int]], maximum: int) -> tuple[int, int, int, int]:
    """Independent exact straight-alpha source-over; layers are bottom-to-top."""
    alpha = Fraction(0)
    premul = [Fraction(0), Fraction(0), Fraction(0)]
    for red, green, blue, coverage in layers:
        a = Fraction(coverage, maximum)
        color = (red, green, blue)
        premul = [Fraction(color[c], maximum) * a + premul[c] * (1 - a) for c in range(3)]
        alpha = a + alpha * (1 - a)
    aq = round_half_up(alpha * maximum)
    rgb = [round_half_up(value / alpha * maximum) if alpha else 0 for value in premul]
    return rgb[0], rgb[1], rgb[2], aq


def transmission(alpha_codes: list[int], maximum: int) -> Fraction:
    result = Fraction(1)
    for code in alpha_codes:
        result *= Fraction(maximum - code, maximum)
    return result


def solve_dirichlet_exact(domain: list[int], boundary: dict[int, tuple[Fraction, ...]],
                          width: int, height: int) -> dict[int, tuple[Fraction, ...]]:
    """Solve a small four-neighbor Dirichlet system with exact rational elimination."""
    ordered = sorted(domain)
    if len(ordered) != len(set(ordered)) or not ordered or not boundary:
        raise ValueError("Dirichlet domain and boundary must be nonempty and unique")
    channels = len(next(iter(boundary.values())))
    if channels < 1 or any(len(value) != channels for value in boundary.values()):
        raise ValueError("Dirichlet boundary channels are inconsistent")
    positions = {index: row for row, index in enumerate(ordered)}
    matrix = [[Fraction(0) for _ in range(len(ordered) + channels)] for _ in ordered]
    for row, index in enumerate(ordered):
        x, y = index % width, index // width
        neighbors = ([index - width] if y else []) + ([index - 1] if x else [])
        neighbors += ([index + 1] if x + 1 < width else []) + ([index + width] if y + 1 < height else [])
        if len(neighbors) != 4:
            raise ValueError("Dirichlet domain cannot touch the canvas edge")
        matrix[row][row] = Fraction(4)
        for neighbor in neighbors:
            if neighbor in positions:
                matrix[row][positions[neighbor]] -= 1
            elif neighbor in boundary:
                for channel, value in enumerate(boundary[neighbor]):
                    matrix[row][len(ordered) + channel] += value
            else:
                raise ValueError("Dirichlet boundary is incomplete")
    for column in range(len(ordered)):
        pivot = next((row for row in range(column, len(ordered)) if matrix[row][column]), None)
        if pivot is None:
            raise ValueError("Dirichlet system is singular")
        matrix[column], matrix[pivot] = matrix[pivot], matrix[column]
        divisor = matrix[column][column]
        matrix[column] = [value / divisor for value in matrix[column]]
        for row in range(len(ordered)):
            if row == column:
                continue
            factor = matrix[row][column]
            if factor:
                matrix[row] = [left - factor * right
                               for left, right in zip(matrix[row], matrix[column])]
    return {index: tuple(matrix[row][len(ordered) + channel]
                         for channel in range(channels))
            for row, index in enumerate(ordered)}


def fit_affine_exact(points: list[tuple[int, int, Fraction]]) -> tuple[Fraction, Fraction, Fraction]:
    """Recover an exact native-coordinate plane and verify every supplied sample."""
    if len(points) < 3:
        raise ValueError("an affine plane needs at least three samples")
    triple = None
    for candidate in combinations(points, 3):
        rows = [(Fraction(1), Fraction(x), Fraction(y)) for x, y, _ in candidate]
        determinant = (rows[0][0] * (rows[1][1] * rows[2][2] - rows[1][2] * rows[2][1]) -
                       rows[0][1] * (rows[1][0] * rows[2][2] - rows[1][2] * rows[2][0]) +
                       rows[0][2] * (rows[1][0] * rows[2][1] - rows[1][1] * rows[2][0]))
        if determinant:
            triple = candidate
            break
    if triple is None:
        raise ValueError("affine samples are rank deficient")

    rows = [[Fraction(1), Fraction(x), Fraction(y), value] for x, y, value in triple]
    for column in range(3):
        pivot = next(row for row in range(column, 3) if rows[row][column])
        rows[column], rows[pivot] = rows[pivot], rows[column]
        divisor = rows[column][column]
        rows[column] = [value / divisor for value in rows[column]]
        for row in range(3):
            if row != column:
                factor = rows[row][column]
                rows[row] = [left - factor * right for left, right in zip(rows[row], rows[column])]
    coefficients = tuple(rows[row][3] for row in range(3))
    if any(coefficients[0] + coefficients[1] * x + coefficients[2] * y != value
           for x, y, value in points):
        raise ValueError("samples do not lie on one exact affine plane")
    return coefficients


def srgb_eotf(value: float) -> float:
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def srgb_oetf(value: float) -> float:
    value = min(1.0, max(0.0, value))
    return value * 12.92 if value <= 0.0031308 else 1.055 * value ** (1 / 2.4) - 0.055


def composite_linear(layers: list[dict], width: int, height: int, depth: int) -> bytes:
    """Independent tagged-sRGB linear-light source-over over full-canvas RGBA layers."""
    maximum = (1 << depth) - 1
    step = depth // 8
    output = bytearray(width * height * 4 * step)
    for index in range(width * height):
        alpha_out = 0.0
        premultiplied = [0.0, 0.0, 0.0]
        for layer in layers:
            offset = index * 4 * step
            codes = [int.from_bytes(layer["samples"][offset + c * step:offset + (c + 1) * step], "big")
                     for c in range(4)]
            alpha = codes[3] / maximum
            transmission = 1.0 - alpha
            for channel in range(3):
                premultiplied[channel] = (srgb_eotf(codes[channel] / maximum) * alpha +
                                          premultiplied[channel] * transmission)
            alpha_out = alpha + alpha_out * transmission
        alpha_code = min(maximum, max(0, math.floor(alpha_out * maximum + 0.5)))
        if alpha_out and alpha_code:
            rgb = [min(maximum, max(0, math.floor(srgb_oetf(value / alpha_out) * maximum + 0.5)))
                   for value in premultiplied]
        else:
            rgb = [0, 0, 0]
        for channel, value in enumerate((*rgb, alpha_code)):
            offset = (index * 4 + channel) * step
            output[offset:offset + step] = value.to_bytes(step, "big")
    return bytes(output)


def polygon_coverage_8x8(rings: list[list[tuple[int, int]]], x: int, y: int) -> Fraction:
    """Even-odd coverage; vertices are 1/16-pixel units and samples are 8x8 centers."""
    covered = 0
    for sy in range(8):
        py = 16 * y + 1 + 2 * sy
        for sx in range(8):
            px = 16 * x + 1 + 2 * sx
            inside = False
            for ring in rings:
                previous = ring[-1]
                ring_inside = False
                for current in ring:
                    x0, y0 = previous
                    x1, y1 = current
                    if (y0 > py) != (y1 > py):
                        lhs = (px - x0) * (y1 - y0)
                        rhs = (x1 - x0) * (py - y0)
                        crosses_right = lhs < rhs if y1 > y0 else lhs > rhs
                        if crosses_right:
                            ring_inside = not ring_inside
                    previous = current
                if ring_inside:
                    inside = not inside
            covered += int(inside)
    return Fraction(covered, 64)


def native_code(value: Fraction, maximum: int) -> int:
    return max(0, min(maximum, round_half_up(value * maximum)))


def absolute_error(actual: int, expected: int) -> int:
    return abs(int(actual) - int(expected))


def summarize(values: list[int]) -> dict:
    if not values:
        return {"count": 0, "max": None, "mean": None}
    return {"count": len(values), "max": max(values), "mean": math.fsum(values) / len(values)}
