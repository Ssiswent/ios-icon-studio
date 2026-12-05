"""Bounded standard-PNG inspection and native-depth decoding."""

from __future__ import annotations

import hashlib
import struct
import zlib

from .safeio import MAX_INPUT_BYTES, StudioError, sha256_bytes


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PIXELS = 16_777_216
MAX_DIMENSION = 16_384
MAX_CHUNKS = 10_000
MAX_CHUNK_BYTES = 32 * 1024 * 1024
MAX_DECODED_BYTES = 64 * 1024 * 1024
MAX_PROFILE_BYTES = 4 * 1024 * 1024
COLOR_CHANNELS = {2: 3, 6: 4}


def _tiff_orientation(data: bytes) -> int | None:
    if len(data) < 8:
        raise StudioError("malformed-input", "PNG eXIf TIFF header is truncated")
    endian = data[:2]
    order = "<" if endian == b"II" else ">" if endian == b"MM" else None
    if order is None or struct.unpack_from(order + "H", data, 2)[0] != 42:
        raise StudioError("malformed-input", "PNG eXIf TIFF byte order or magic is invalid")
    ifd = struct.unpack_from(order + "I", data, 4)[0]
    if ifd > len(data) - 2:
        raise StudioError("malformed-input", "PNG eXIf IFD offset is out of bounds")
    count = struct.unpack_from(order + "H", data, ifd)[0]
    if count > 4096 or ifd + 2 + count * 12 > len(data):
        raise StudioError("malformed-input", "PNG eXIf IFD entries exceed the metadata bounds")
    for index in range(count):
        pos = ifd + 2 + index * 12
        tag, kind, items = struct.unpack_from(order + "HHI", data, pos)
        if tag == 0x0112:
            if kind != 3 or items != 1:
                raise StudioError("malformed-input", "PNG eXIf orientation field has an unsupported representation")
            value = struct.unpack_from(order + "H", data, pos + 8)[0]
            if value not in range(1, 9):
                raise StudioError("malformed-input", "PNG eXIf orientation value is invalid")
            return value
    return None


def _inflate_limited(data: bytes, limit: int, error_code: str) -> bytes:
    decoder = zlib.decompressobj()
    try:
        result = decoder.decompress(data, limit + 1)
        if len(result) > limit or decoder.unconsumed_tail:
            raise StudioError("limit-exceeded", "Compressed PNG content exceeds its decompressed-data limit")
        result += decoder.flush(limit + 1 - len(result))
    except zlib.error as exc:
        raise StudioError(error_code, f"Invalid zlib data: {exc}") from None
    if len(result) > limit:
        raise StudioError("limit-exceeded", "Compressed PNG content exceeds its decompressed-data limit")
    if not decoder.eof or decoder.unused_data:
        raise StudioError(error_code, "Compressed PNG content is truncated or has trailing data")
    return result


def _read_chunks(data: bytes) -> tuple[list[tuple[bytes, bytes]], bool]:
    if len(data) > MAX_INPUT_BYTES:
        raise StudioError("limit-exceeded", "PNG exceeds the 64 MiB input limit")
    if not data.startswith(PNG_SIGNATURE):
        if data.startswith(b"\x00\x00\x00\x0cjP  \r\n\x87\n"):
            raise StudioError("unsupported-format", "JPEG 2000 is recognized but unsupported")
        if data.startswith(b"\xff\xd8\xff"):
            raise StudioError("unsupported-format", "JPEG is recognized but PNG decoding is not implemented")
        raise StudioError("unsupported-format", "Input is not a PNG file")
    offset = len(PNG_SIGNATURE)
    chunks: list[tuple[bytes, bytes]] = []
    seen_end = False
    cgbi = False
    while offset < len(data):
        if len(chunks) >= MAX_CHUNKS or offset + 12 > len(data):
            raise StudioError("malformed-input", "PNG chunk count or header is invalid")
        length = struct.unpack_from(">I", data, offset)[0]
        name = data[offset + 4:offset + 8]
        if length > MAX_CHUNK_BYTES or offset + 12 + length > len(data):
            raise StudioError("limit-exceeded" if length > MAX_CHUNK_BYTES else "malformed-input", "PNG chunk length is out of bounds or truncated")
        if not all((65 <= c <= 90) or (97 <= c <= 122) for c in name):
            raise StudioError("malformed-input", "PNG chunk type is invalid")
        payload_start = offset + 8
        payload = data[payload_start:payload_start + length]
        recorded_crc = struct.unpack_from(">I", data, payload_start + length)[0]
        actual_crc = zlib.crc32(name + payload) & 0xFFFFFFFF
        if recorded_crc != actual_crc:
            raise StudioError("malformed-input", f"PNG {name.decode('ascii')} chunk CRC mismatch")
        if not chunks and name != b"IHDR" and name != b"CgBI":
            raise StudioError("malformed-input", "PNG IHDR must be the first chunk")
        if name == b"CgBI":
            cgbi = True
        if seen_end:
            raise StudioError("malformed-input", "PNG contains bytes after IEND")
        chunks.append((name, payload))
        offset += length + 12
        if name == b"IEND":
            if length != 0:
                raise StudioError("malformed-input", "PNG IEND chunk must be empty")
            seen_end = True
            if offset != len(data):
                raise StudioError("malformed-input", "PNG has trailing bytes after IEND")
    if not seen_end:
        raise StudioError("malformed-input", "PNG is missing IEND")
    if cgbi:
        raise StudioError("unsupported-cgbi", "Apple CgBI PNG is detected but not decoded as standard PNG")
    return chunks, cgbi


def decode_png(data: bytes, *, allow_optional_plte: bool = False) -> tuple[dict, bytes]:
    chunks, _ = _read_chunks(data)
    names = [name for name, _ in chunks]
    if names[0] != b"IHDR" or names[-1] != b"IEND":
        raise StudioError("malformed-input", "PNG chunk ordering is invalid")
    if names.count(b"IHDR") != 1 or names.count(b"IEND") != 1:
        raise StudioError("malformed-input", "PNG must contain exactly one IHDR and IEND")
    if any(name in {b"acTL", b"fcTL", b"fdAT"} for name in names):
        raise StudioError("unsupported-animation", "APNG animation chunks are detected but animated PNG inspection/export is unsupported")
    ihdr = chunks[0][1]
    if len(ihdr) != 13:
        raise StudioError("malformed-input", "PNG IHDR length must be 13 bytes")
    width, height, depth, color_type, compression, filtering, interlace = struct.unpack(">IIBBBBB", ihdr)
    if width == 0 or height == 0 or width > MAX_DIMENSION or height > MAX_DIMENSION or width * height > MAX_PIXELS:
        raise StudioError("limit-exceeded", "PNG dimensions exceed the 16384-per-side or 16777216-pixel limit")
    if compression != 0 or filtering != 0:
        raise StudioError("unsupported-format", "PNG compression or filter method is unsupported")
    if color_type not in COLOR_CHANNELS or depth not in {8, 16}:
        raise StudioError("unsupported-format", f"PNG color type {color_type} at {depth}-bit is outside the supported RGB/RGBA subset")
    if interlace != 0:
        raise StudioError("unsupported-format", "Interlaced PNG decoding is unsupported")
    if depth == 16 and color_type not in {2, 6}:
        raise StudioError("unsupported-format", "Only RGB and RGBA 16-bit PNG samples are supported")

    singleton = {b"tRNS", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"eXIf", b"sBIT", b"cICP", b"bKGD", b"pHYs"}
    for name in singleton:
        if names.count(name) > 1:
            raise StudioError("malformed-input", f"PNG contains duplicate {name.decode('ascii')} chunks")
    if b"iCCP" in names and b"sRGB" in names:
        raise StudioError("malformed-profile", "PNG cannot declare both iCCP and sRGB")
    idat_indices = [i for i, name in enumerate(names) if name == b"IDAT"]
    if not idat_indices or idat_indices != list(range(idat_indices[0], idat_indices[-1] + 1)):
        raise StudioError("malformed-input", "PNG IDAT chunks must be contiguous and nonempty")
    if b"PLTE" in names:
        if not allow_optional_plte:
            raise StudioError("unsupported-format", "Palette PNG is recognized but unsupported")
        palette_index = names.index(b"PLTE")
        palette = chunks[palette_index][1]
        if names.count(b"PLTE") != 1 or palette_index > idat_indices[0] or not palette or len(palette) % 3 or len(palette) > 768:
            raise StudioError("malformed-input", "Optional RGB suggested palette is duplicated, misplaced or malformed")
        if any(name in names and names.index(name) < palette_index for name in (b"tRNS", b"bKGD")):
            raise StudioError("malformed-input", "RGB tRNS and bKGD must follow an optional PLTE")
        if any(name in names and names.index(name) > palette_index for name in (b"cHRM", b"gAMA", b"iCCP", b"sBIT", b"sRGB", b"cICP", b"mDCV", b"cLLI")):
            raise StudioError("malformed-input", "PNG color metadata must precede optional PLTE")
    idat_start = idat_indices[0]
    for name in (b"tRNS", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"eXIf", b"sBIT", b"cICP"):
        if name in names and names.index(name) > idat_start:
            raise StudioError("malformed-input", f"PNG {name.decode('ascii')} chunk must precede IDAT")
    for name in names:
        if name not in {b"IHDR", b"IDAT", b"IEND", b"PLTE", b"tRNS", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"eXIf", b"sBIT", b"cICP", b"bKGD", b"pHYs", b"tEXt", b"zTXt", b"iTXt"} and 65 <= name[0] <= 90:
            raise StudioError("unsupported-format", f"Unknown critical PNG chunk {name.decode('ascii')}")

    payload_by_name = {name: payload for name, payload in chunks if name != b"IDAT"}
    if b"tRNS" in payload_by_name:
        if color_type != 2 or len(payload_by_name[b"tRNS"]) != 6:
            raise StudioError("malformed-input", "Only the six-byte RGB tRNS form is supported")
        if depth == 8 and any(value > 255 for value in struct.unpack(">HHH", payload_by_name[b"tRNS"])):
            raise StudioError("malformed-input", "8-bit RGB tRNS key exceeds the sample range")
    for name, length in ((b"sBIT", 3 if color_type == 2 else 4), (b"cICP", 4), (b"pHYs", 9), (b"bKGD", 6)):
        if name in payload_by_name and len(payload_by_name[name]) != length:
            raise StudioError("malformed-input", f"PNG {name.decode('ascii')} chunk has an invalid length")
    if b"sBIT" in payload_by_name and any(value < 1 or value > depth for value in payload_by_name[b"sBIT"]):
        raise StudioError("malformed-input", "PNG sBIT sample precision is outside the native bit depth")
    if b"sRGB" in payload_by_name and (len(payload_by_name[b"sRGB"]) != 1 or payload_by_name[b"sRGB"][0] > 3):
        raise StudioError("malformed-profile", "PNG sRGB rendering intent is invalid")
    gamma = payload_by_name.get(b"gAMA")
    if gamma is not None and (len(gamma) != 4 or struct.unpack(">I", gamma)[0] == 0):
        raise StudioError("malformed-profile", "PNG gAMA value is invalid")
    chromaticities = payload_by_name.get(b"cHRM")
    if chromaticities is not None and len(chromaticities) != 32:
        raise StudioError("malformed-profile", "PNG cHRM chunk must contain eight values")
    cmy = struct.unpack(">8I", chromaticities) if chromaticities else None
    cicp = list(payload_by_name[b"cICP"]) if b"cICP" in payload_by_name else None
    srgb_chromaticities = (31270, 32900, 64000, 33000, 30000, 60000, 15000, 6000)
    srgb_consistent = b"sRGB" in payload_by_name and cicp is None and (gamma is None or struct.unpack(">I", gamma)[0] == 45455) and (cmy is None or cmy == srgb_chromaticities)

    profile = None
    if b"iCCP" in payload_by_name:
        profile_chunk = payload_by_name[b"iCCP"]
        delimiter = profile_chunk.find(b"\x00")
        if delimiter < 1 or delimiter > 79 or delimiter + 2 > len(profile_chunk) or profile_chunk[delimiter + 1] != 0:
            raise StudioError("malformed-profile", "PNG iCCP name or compression method is invalid")
        profile_data = _inflate_limited(profile_chunk[delimiter + 2:], MAX_PROFILE_BYTES, "malformed-profile")
        if len(profile_data) < 128:
            raise StudioError("malformed-profile", "Embedded ICC profile is shorter than its header")
        declared = struct.unpack_from(">I", profile_data)[0]
        if declared != len(profile_data) or profile_data[36:40] != b"acsp":
            raise StudioError("malformed-profile", "Embedded ICC profile size or signature is invalid")
        profile = {
            "name": profile_chunk[:delimiter].decode("latin-1"),
            "sha256": sha256_bytes(profile_data),
            "declared_bytes": declared,
            "bytes": len(profile_data),
            "profile_class": profile_data[12:16].decode("ascii", "replace"),
            "color_space": profile_data[16:20].decode("ascii", "replace"),
            "pcs": profile_data[20:24].decode("ascii", "replace"),
            "header_consistent": True,
            "validation": "ICC size and header signature checked; tag table, transform behavior and colorimetric usability are not validated",
        }

    channels = COLOR_CHANNELS[color_type]
    bytes_per_sample = depth // 8
    bpp = channels * bytes_per_sample
    row_bytes = width * bpp
    expected = (row_bytes + 1) * height
    if expected > MAX_DECODED_BYTES:
        raise StudioError("limit-exceeded", "PNG decompressed scanlines exceed the 64 MiB limit")
    compressed = b"".join(payload for name, payload in chunks if name == b"IDAT")
    if len(compressed) > MAX_INPUT_BYTES:
        raise StudioError("limit-exceeded", "PNG IDAT data exceeds the input byte limit")
    raw = _inflate_limited(compressed, expected, "malformed-input")
    if len(raw) != expected:
        raise StudioError("malformed-input", "PNG decompressed scanline length does not match IHDR")
    decoded = bytearray(row_bytes * height)
    previous = bytearray(row_bytes)
    src = 0
    for row_index in range(height):
        filter_type = raw[src]
        src += 1
        row = bytearray(raw[src:src + row_bytes])
        src += row_bytes
        if filter_type > 4:
            raise StudioError("malformed-input", "PNG scanline uses an unknown filter")
        for i in (range(row_bytes) if filter_type != 0 else ()):
            left = row[i - bpp] if i >= bpp else 0
            above = previous[i]
            upper_left = previous[i - bpp] if i >= bpp else 0
            if filter_type == 1:
                row[i] = (row[i] + left) & 255
            elif filter_type == 2:
                row[i] = (row[i] + above) & 255
            elif filter_type == 3:
                row[i] = (row[i] + ((left + above) // 2)) & 255
            elif filter_type == 4:
                p = left + above - upper_left
                pa, pb, pc = abs(p - left), abs(p - above), abs(p - upper_left)
                predictor = left if pa <= pb and pa <= pc else above if pb <= pc else upper_left
                row[i] = (row[i] + predictor) & 255
        decoded[row_index * row_bytes:(row_index + 1) * row_bytes] = row
        previous = row

    samples = bytes(decoded)
    values_per_channel = width * height
    channel_min = [65535] * channels
    channel_max = [0] * channels
    alpha_range = None
    transparent_pixels = 0
    step = channels * bytes_per_sample
    key = None
    if b"tRNS" in payload_by_name:
        key = struct.unpack(">HHH", payload_by_name[b"tRNS"])
        if depth == 8 and any(v > 255 for v in key):
            raise StudioError("malformed-input", "8-bit RGB tRNS key exceeds the sample range")
    if depth == 8:
        for channel in range(channels):
            values = samples[channel::channels]
            channel_min[channel], channel_max[channel] = min(values), max(values)
        if color_type == 6:
            alpha_samples = samples[3::4]
            alpha_min, alpha_max = min(alpha_samples), max(alpha_samples)
            transparent_pixels = alpha_samples.count(0)
        elif key is not None:
            key_bytes = bytes(key)
            transparent_pixels = sum(samples[offset:offset + 3] == key_bytes for offset in range(0, len(samples), 3))
            alpha_min = 0 if transparent_pixels else 255
            alpha_max = 0 if transparent_pixels == values_per_channel else 255
    else:
        alpha_min, alpha_max = (65535, 0) if color_type == 6 else (65535, 65535)
        for offset in range(0, len(samples), step):
            vals = struct.unpack_from(">" + "H" * channels, samples, offset)
            for c, value in enumerate(vals):
                if value < channel_min[c]:
                    channel_min[c] = value
                if value > channel_max[c]:
                    channel_max[c] = value
            if color_type == 6:
                alpha = vals[3]
                alpha_min = min(alpha_min, alpha)
                alpha_max = max(alpha_max, alpha)
                if alpha == 0:
                    transparent_pixels += 1
            elif key is not None and tuple(vals) == key:
                transparent_pixels += 1
                alpha_min = 0
    if color_type == 6:
        alpha_range = [alpha_min, alpha_max]
        fully_opaque = alpha_min == (255 if depth == 8 else 65535)
        has_alpha_channel = True
    else:
        has_alpha_channel = False
        fully_opaque = transparent_pixels == 0
        if key is not None:
            maximum = 255 if depth == 8 else 65535
            alpha_range = [maximum if not transparent_pixels else 0, 0 if transparent_pixels == values_per_channel else maximum]

    orientation = _tiff_orientation(payload_by_name[b"eXIf"]) if b"eXIf" in payload_by_name else None
    facts = {
        "format": "PNG",
        "width": width,
        "height": height,
        "bit_depth": depth,
        "color_type": color_type,
        "channels": channels,
        "interlace": interlace,
        "alpha_channel": has_alpha_channel,
        "alpha_sample_range": alpha_range,
        "sample_channels_min": channel_min,
        "sample_channels_max": channel_max,
        "transparent_pixel_count": transparent_pixels,
        "fully_opaque": fully_opaque,
        "trns_chunk": b"tRNS" in payload_by_name,
        "trns_rgb_key": list(key) if key is not None else None,
        "icc": profile,
        "color_profile": "embedded-icc" if profile else "sRGB-chunk" if b"sRGB" in payload_by_name else "untagged",
        "srgb_rendering_intent": payload_by_name[b"sRGB"][0] if b"sRGB" in payload_by_name else None,
        "gamma_integer": struct.unpack(">I", gamma)[0] if gamma else None,
        "chromaticities": list(struct.unpack(">8I", chromaticities)) if chromaticities else None,
        "cicp": cicp,
        "srgb_metadata_consistent": srgb_consistent,
        "orientation": orientation,
        "unknown_ancillary_chunks": sorted({name.decode("ascii") for name in names if 97 <= name[0] <= 122 and name not in {b"tRNS", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"eXIf", b"sBIT", b"cICP", b"bKGD", b"pHYs", b"tEXt", b"zTXt", b"iTXt"} | ({b"mDCV", b"cLLI"} if allow_optional_plte else set())}),
        "native_samples_sha256": sha256_bytes(samples),
        "sample_count": values_per_channel * channels,
        "decoded_check": "passed-native-bit-depth",
        "alpha_convention": "straight-alpha-if-present; no-alpha-channel" if color_type == 2 else "straight-alpha",
    }
    if allow_optional_plte:
        facts["mdcv_sha256"] = sha256_bytes(payload_by_name[b"mDCV"]) if b"mDCV" in payload_by_name else None
        facts["clli_sha256"] = sha256_bytes(payload_by_name[b"cLLI"]) if b"cLLI" in payload_by_name else None
    return facts, samples


def inspect_png(data: bytes, *, allow_optional_plte: bool = False) -> dict:
    facts, _ = decode_png(data, allow_optional_plte=allow_optional_plte)
    facts["file_sha256"] = sha256_bytes(data)
    facts["file_bytes"] = len(data)
    facts["cgbi"] = False
    return facts


def encode_png_samples(width: int, height: int, depth: int, color_type: int, samples: bytes,
                       metadata_chunks: list[tuple[bytes, bytes]] = ()) -> bytes:
    """Write bounded native-depth RGB/RGBA samples with filter 0 and checked CRCs."""
    if (not isinstance(width, int) or isinstance(width, bool) or not isinstance(height, int) or isinstance(height, bool)
            or width < 1 or height < 1 or width > MAX_DIMENSION or height > MAX_DIMENSION
            or width * height > MAX_PIXELS or depth not in {8, 16} or color_type not in {2, 6}):
        raise StudioError("invalid-output", "PNG output dimensions, depth, or color type are unsupported")
    channels = COLOR_CHANNELS[color_type]
    bytes_per_sample = depth // 8
    row_bytes = width * channels * bytes_per_sample
    expected = row_bytes * height
    if expected > MAX_DECODED_BYTES or len(samples) != expected:
        raise StudioError("limit-exceeded", "PNG output samples exceed the decoded-byte bound or do not match IHDR")
    allowed = {b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"cICP", b"sBIT"}
    names = [name for name, _ in metadata_chunks]
    if (len(names) != len(set(names)) or any(name not in allowed for name in names)
            or (b"iCCP" in names and b"sRGB" in names)):
        raise StudioError("invalid-output", "PNG output metadata is duplicated, unsupported, or conflicting")

    compressor = zlib.compressobj(6)
    compressed = bytearray()
    for y in range(height):
        start = y * row_bytes
        compressed.extend(compressor.compress(b"\x00" + samples[start:start + row_bytes]))
    compressed.extend(compressor.flush())
    if len(compressed) > MAX_INPUT_BYTES:
        raise StudioError("limit-exceeded", "Compressed PNG output exceeds the 64 MiB bound")
    ihdr = struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)
    output = [PNG_SIGNATURE, _png_chunk(b"IHDR", ihdr)]
    output.extend(_png_chunk(name, payload) for name, payload in metadata_chunks)
    output.extend((_png_chunk(b"IDAT", bytes(compressed)), _png_chunk(b"IEND", b"")))
    return b"".join(output)


def _png_chunk(name: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF)


def encode_png_rgb(width: int, height: int, pixels: bytes, *, srgb: bool = True) -> bytes:
    if width < 1 or height < 1 or width * height > MAX_PIXELS or len(pixels) != width * height * 3:
        raise StudioError("invalid-output", "RGB pixel buffer does not match bounded dimensions")
    def chunk(name: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + name + payload + struct.pack(">I", zlib.crc32(name + payload) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + pixels[y * width * 3:(y + 1) * width * 3] for y in range(height))
    chunks = [chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))]
    if srgb:
        chunks.append(chunk(b"sRGB", b"\x00"))
    chunks.extend([chunk(b"IDAT", zlib.compress(rows, 6)), chunk(b"IEND", b"")])
    return PNG_SIGNATURE + b"".join(chunks)
