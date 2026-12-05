"""Bounded native-sample-exact PNG recompression."""

from __future__ import annotations

import os
import struct
import time
import zlib
from pathlib import Path

from .png import PNG_SIGNATURE, _png_chunk, _read_chunks, decode_png
from .safeio import MAX_INPUT_BYTES, StudioError, atomic_write_new, checked_path, read_bounded, sha256_bytes

_KNOWN = {b'IHDR', b'IDAT', b'IEND', b'PLTE', b'tRNS', b'iCCP', b'sRGB', b'gAMA', b'cHRM', b'eXIf', b'sBIT', b'cICP', b'bKGD', b'pHYs', b'tEXt', b'zTXt', b'iTXt', b'mDCV', b'cLLI', b'tIME', b'sPLT'}
_PRE_IDAT = {b'PLTE', b'tRNS', b'iCCP', b'sRGB', b'gAMA', b'cHRM', b'eXIf', b'sBIT', b'cICP', b'bKGD', b'pHYs', b'mDCV', b'cLLI', b'sPLT'}


def _filter(row: bytes, previous: bytes, bpp: int, kind: int) -> bytes:
    if kind == 0:
        return row
    out = bytearray(len(row))
    for i, value in enumerate(row):
        left = row[i - bpp] if i >= bpp else 0
        above = previous[i]
        upper = previous[i - bpp] if i >= bpp else 0
        if kind == 1:
            predictor = left
        elif kind == 2:
            predictor = above
        elif kind == 3:
            predictor = (left + above) // 2
        else:
            p = left + above - upper
            pa, pb, pc = abs(p - left), abs(p - above), abs(p - upper)
            predictor = left if pa <= pb and pa <= pc else above if pb <= pc else upper
        out[i] = (value - predictor) & 255
    return bytes(out)


def optimize_png(data: bytes, *, deadline_seconds: float = 180) -> tuple[bytes, dict]:
    start = time.monotonic()
    if deadline_seconds <= 0 or deadline_seconds > 180:
        raise StudioError('invalid-request', 'Deadline must be greater than zero and at most 180 seconds')
    deadline = start + deadline_seconds
    def check_time():
        if time.monotonic() >= deadline:
            raise StudioError('deadline-exceeded', 'PNG optimization exceeded its cooperative deadline')
    chunks, _ = _read_chunks(data)
    names = [name for name, _ in chunks]
    first = names.index(b'IDAT') if b'IDAT' in names else -1
    if first < 0:
        raise StudioError('malformed-input', 'PNG has no IDAT')
    if sum(len(payload) for name, payload in chunks if name not in {b'IDAT', b'IHDR', b'IEND'}) > 16 * 1024 * 1024:
        raise StudioError('limit-exceeded', 'PNG metadata exceeds 16 MiB')
    palette_names = set()
    for i, (name, payload) in enumerate(chunks):
        if name[2] & 32:
            raise StudioError('malformed-input', 'PNG chunk reserved bit is set')
        if name not in _KNOWN and name[0] & 32 and not name[3] & 32:
            raise StudioError('unsupported-unsafe-chunk', 'Unknown unsafe-to-copy ancillary chunk: ' + name.decode('ascii'))
        if name in _PRE_IDAT and i > first:
            raise StudioError('malformed-input', 'PNG metadata occurs after IDAT')
        if name == b'tIME':
            if names.count(name) != 1 or len(payload) != 7:
                raise StudioError('malformed-input', 'Invalid PNG modification-time chunk')
            year, month, day, hour, minute, second = struct.unpack('>HBBBBB', payload)
            if not (year and 1 <= month <= 12 and 1 <= day <= 31 and hour <= 23 and minute <= 59 and second <= 60):
                raise StudioError('malformed-input', 'Invalid PNG modification-time values')
        if name == b'pHYs' and len(payload) == 9 and payload[8] not in (0, 1):
            raise StudioError('malformed-input', 'PNG physical pixel unit is invalid')
        if name == b'sPLT':
            delimiter = payload.find(b'\x00')
            if not 1 <= delimiter <= 79 or delimiter + 2 > len(payload) or payload[delimiter + 1] not in (8, 16):
                raise StudioError('malformed-input', 'Invalid suggested-palette chunk')
            palette_name = payload[:delimiter]
            if palette_name in palette_names:
                raise StudioError('malformed-input', 'Suggested palette names must be unique')
            palette_names.add(palette_name)
            entry_size = 6 if payload[delimiter + 1] == 8 else 10
            if len(payload) <= delimiter + 2 or (len(payload) - delimiter - 2) % entry_size:
                raise StudioError('malformed-input', 'Invalid suggested-palette entries')
        if name in {b'mDCV', b'cLLI'} and (names.count(name) != 1 or len(payload) != (24 if name == b'mDCV' else 8)):
            raise StudioError('malformed-input', 'Invalid HDR metadata chunk')
    if len(chunks[0][1]) != 13:
        raise StudioError('malformed-input', 'PNG IHDR length must be 13 bytes')
    declared_width, declared_height = struct.unpack_from('>II', chunks[0][1])
    if declared_width > 2048 or declared_height > 2048:
        raise StudioError('limit-exceeded', 'PNG optimization is limited to 2048 pixels per side')
    facts, samples = decode_png(data, allow_optional_plte=True)
    background = next((payload for name, payload in chunks if name == b'bKGD'), None)
    if background is not None and facts['bit_depth'] == 8 and any(value > 255 for value in struct.unpack('>HHH', background)):
        raise StudioError('malformed-input', '8-bit PNG background sample is out of range')
    check_time()
    width, height = facts['width'], facts['height']
    if width > 2048 or height > 2048:
        raise StudioError('limit-exceeded', 'PNG optimization is limited to 2048 pixels per side')
    bpp = facts['channels'] * (facts['bit_depth'] // 8)
    row_bytes = width * bpp
    if len(samples) * 6 + len(data) > 256 * 1024 * 1024:
        raise StudioError('limit-exceeded', 'Estimated optimization buffers exceed 256 MiB')
    before = chunks[:first]
    last = first
    while last < len(chunks) and chunks[last][0] == b'IDAT':
        last += 1
    after = chunks[last:]
    prefix = PNG_SIGNATURE + b''.join(_png_chunk(name, payload) for name, payload in before)
    suffix = b''.join(_png_chunk(name, payload) for name, payload in after)
    best = data
    winner = 'original'
    sizes = []
    for policy in range(6):
        compressor = zlib.compressobj(9, zlib.DEFLATED, 15, 8, zlib.Z_DEFAULT_STRATEGY)
        compressed = bytearray()
        previous = bytes(row_bytes)
        for y in range(height):
            check_time()
            row = samples[y * row_bytes:(y + 1) * row_bytes]
            if policy == 5:
                choices = [_filter(row, previous, bpp, kind) for kind in range(5)]
                kind = min(range(5), key=lambda k: (sum(min(v, 256 - v) for v in choices[k]), k))
                filtered = choices[kind]
            else:
                kind = policy
                filtered = _filter(row, previous, bpp, kind)
            compressed.extend(compressor.compress(bytes([kind]) + filtered))
            if len(compressed) > MAX_INPUT_BYTES:
                raise StudioError('limit-exceeded', 'Compressed candidate exceeds output bound')
            previous = row
        compressed.extend(compressor.flush())
        idat = b''.join(_png_chunk(b'IDAT', bytes(compressed[i:i + 16 * 1024 * 1024])) for i in range(0, len(compressed), 16 * 1024 * 1024))
        candidate = prefix + idat + suffix
        if len(candidate) > MAX_INPUT_BYTES:
            raise StudioError('limit-exceeded', 'PNG candidate exceeds output bound')
        sizes.append(len(candidate))
        if len(candidate) < len(best):
            best, winner = candidate, str(policy)
    check_time()
    decoded_facts, decoded_samples = decode_png(best, allow_optional_plte=True)
    check_time()
    output_chunks, _ = _read_chunks(best)
    if decoded_samples != samples or any(decoded_facts[k] != facts[k] for k in ('width', 'height', 'bit_depth', 'color_type')) or [(n, p) for n, p in chunks if n != b'IDAT'] != [(n, p) for n, p in output_chunks if n != b'IDAT']:
        raise StudioError('verification-failed', 'Output differs in samples or retained chunks')
    def inventory(records):
        first_idat = next(i for i, (name, _) in enumerate(records) if name == b'IDAT')
        return [{'type': name.decode('ascii'), 'bytes': len(payload), 'sha256': sha256_bytes(payload),
                 'position': 'before-IDAT' if i < first_idat else 'IDAT' if name == b'IDAT' else 'after-IDAT'}
                for i, (name, payload) in enumerate(records)]
    output_chunks, _ = _read_chunks(best)
    return best, {'operation': 'image.png-optimize.v1', 'status': 'succeeded', 'algorithm': {'id': 'png-filter-zlib-l1', 'version': '1.0.0', 'filter_policies': ['0', '1', '2', '3', '4', 'minimum-signed-sum'], 'zlib_level': 9, 'zlib_strategy': 'default', 'zlib_mem_level': 8, 'zlib_window_bits': 15}, 'disposition': 'no-gain' if winner == 'original' else 'optimized', 'winning_policy': winner, 'candidate_sizes': sizes, 'input_bytes': len(data), 'output_bytes': len(best), 'input_sha256': sha256_bytes(data), 'output_sha256': sha256_bytes(best), 'samples_sha256': sha256_bytes(samples), 'hdr_metadata': {name.decode('ascii'): sha256_bytes(payload) for name, payload in chunks if name in {b'mDCV', b'cLLI'}}, 'zlib_runtime': zlib.ZLIB_RUNTIME_VERSION, 'zlib_build': zlib.ZLIB_VERSION, 'elapsed_seconds': time.monotonic() - start, 'estimated_buffer_bytes': len(samples) * 6 + len(data), 'chunk_inventory': inventory(chunks), 'output_chunk_inventory': inventory(output_chunks)}


def optimize_operation(root: Path, request: dict) -> dict:
    started = time.monotonic()
    if set(request) != {'source', 'source_sha256', 'destination'}:
        raise StudioError('malformed-request', 'Optimization requires source, source_sha256 and destination')
    source = read_bounded(checked_path(root, request['source']))
    if sha256_bytes(source) != request['source_sha256']:
        raise StudioError('hash-mismatch', 'Source hash does not match')
    destination = checked_path(root, request['destination'], must_exist=False)
    if destination.exists() or destination.is_symlink():
        raise StudioError('destination-exists', 'Refusing to overwrite an existing destination')
    remaining = 180 - (time.monotonic() - started)
    if remaining <= 0:
        raise StudioError('deadline-exceeded', 'PNG optimization exceeded its cooperative deadline')
    output, report = optimize_png(source, deadline_seconds=min(180, remaining))
    if time.monotonic() - started >= 180:
        raise StudioError('deadline-exceeded', 'PNG optimization exceeded its cooperative deadline')
    atomic_write_new(destination, output)
    published_stat = destination.stat()
    try:
        if read_bounded(destination) != output:
            raise StudioError('verification-failed', 'Published PNG failed read-back')
        if time.monotonic() - started >= 180:
            raise StudioError('deadline-exceeded', 'PNG optimization exceeded its cooperative deadline')
    except (OSError, StudioError):
        try:
            current_stat = destination.lstat()
            if (current_stat.st_dev, current_stat.st_ino) == (published_stat.st_dev, published_stat.st_ino):
                os.unlink(destination)
        except FileNotFoundError:
            pass
        raise
    return {'status': 'succeeded', 'operation': 'image.png-optimize.v1', 'source': request['source'], 'destination': request['destination'], 'report': report}
