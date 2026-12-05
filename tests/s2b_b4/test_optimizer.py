"""Independent scanline decoder and initial native-sample optimizer checks."""
import hashlib
import json
import random
import subprocess
import tempfile
import struct
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'skills/ios-icon-studio/scripts'))
from icon_studio.optimize import optimize_operation, optimize_png
from icon_studio.png import decode_png, encode_png_samples, _png_chunk
from icon_studio.safeio import StudioError


def oracle(data):
    chunks = []
    pos = 8
    while pos < len(data):
        length = int.from_bytes(data[pos:pos + 4], 'big')
        name = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        assert zlib.crc32(name + payload) & 0xffffffff == int.from_bytes(data[pos + 8 + length:pos + 12 + length], 'big')
        chunks.append((name, payload))
        pos += 12 + length
    w, h, depth, ct, _, _, _ = struct.unpack('>IIBBBBB', chunks[0][1])
    bpp = (3 if ct == 2 else 4) * (depth // 8)
    stride = w * bpp
    raw = zlib.decompress(b''.join(p for n, p in chunks if n == b'IDAT'))
    rows = []
    for y in range(h):
        kind = raw[y * (stride + 1)]
        encoded = raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)]
        row = bytearray()
        previous = rows[-1] if rows else bytes(stride)
        for i, v in enumerate(encoded):
            a = row[i - bpp] if i >= bpp else 0
            b = previous[i]
            c = previous[i - bpp] if i >= bpp else 0
            p = a + b - c
            distances = [abs(p - a), abs(p - b), abs(p - c)]
            predict = [0, a, b, (a + b) // 2, (a, b, c)[distances.index(min(distances))]][kind]
            row.append((v + predict) % 256)
        rows.append(bytes(row))
    return b''.join(rows), [(n, p) for n, p in chunks if n != b'IDAT']


class OptimizerTests(unittest.TestCase):
    def test_native_depths_and_hidden_samples(self):
        for depth in (8, 16):
            for color in (2, 6):
                n = 3 if color == 2 else 4
                samples = bytes((i * 37 + i // 7) % 256 for i in range(16 * 12 * n * depth // 8))
                source = encode_png_samples(16, 12, depth, color, samples)
                output, report = optimize_png(source)
                self.assertEqual(oracle(source), oracle(output))
                self.assertEqual(oracle(output)[0], samples)
                self.assertLessEqual(len(output), len(source))
                self.assertEqual(len(report['candidate_sizes']), 6)
                self.assertEqual(output, optimize_png(source)[0])

    def test_unknown_unsafe_rejected_and_safe_preserved(self):
        source = encode_png_samples(2, 2, 8, 2, bytes(12))
        index = source.index(b'IDAT') - 4
        safe = source[:index] + _png_chunk(b'vpAg', b'abc') + source[index:]
        output, _ = optimize_png(safe)
        self.assertEqual(oracle(safe), oracle(output))
        unsafe = source[:index] + _png_chunk(b'vpAG', b'abc') + source[index:]
        with self.assertRaises(StudioError) as ctx:
            optimize_png(unsafe)
        self.assertEqual(ctx.exception.code, 'unsupported-unsafe-chunk')

    def test_strict_improvement_and_original_bytes_on_no_gain(self):
        samples = bytes([17, 24, 31]) * 512
        source = encode_png_samples(32, 16, 8, 2, samples)
        start = source.index(b'IDAT') - 4
        end = source.index(b'IEND') - 4
        raw = b''.join(b'\x00' + samples[y*96:(y+1)*96] for y in range(16))
        weak = source[:start] + _png_chunk(b'IDAT', zlib.compress(raw, 0)) + source[end:]
        output, report = optimize_png(weak)
        self.assertEqual(report['disposition'], 'optimized')
        self.assertLess(len(output), len(weak))
        self.assertEqual(oracle(weak), oracle(output))
        repeat, no_gain = optimize_png(output)
        self.assertEqual(no_gain['disposition'], 'no-gain')
        self.assertEqual(repeat, output)

    def test_split_idat_and_metadata(self):
        width, height = 9, 5
        rows = [bytes((x * 13 + y * 31) % 256 for x in range(width * 3)) for y in range(height)]
        raw = bytearray()
        prior = bytes(width * 3)
        for kind, row in enumerate(rows):
            raw.append(kind)
            for i, value in enumerate(row):
                left = row[i - 3] if i >= 3 else 0
                up = prior[i]
                corner = prior[i - 3] if i >= 3 else 0
                p = left + up - corner
                ds = [abs(p-left), abs(p-up), abs(p-corner)]
                pred = [0, left, up, (left+up)//2, (left, up, corner)[ds.index(min(ds))]][kind]
                raw.append((value - pred) % 256)
            prior = row
        packed = zlib.compress(raw)
        signature = b"\x89PNG\r\n\x1a\n"
        source = (signature + _png_chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
                  + _png_chunk(b'tRNS', struct.pack('>HHH', 2, 3, 4))
                  + _png_chunk(b'sBIT', bytes([8, 8, 8]))
                  + _png_chunk(b'mDCV', bytes(24)) + _png_chunk(b'cLLI', bytes(8))
                  + _png_chunk(b'tEXt', b'author\0synthetic') + _png_chunk(b'vpAg', b'before')
                  + _png_chunk(b'IDAT', packed[:len(packed)//2]) + _png_chunk(b'IDAT', packed[len(packed)//2:])
                  + _png_chunk(b'vpAg', b'after') + _png_chunk(b'tEXt', b'after\0text') + _png_chunk(b'IEND', b''))
        output, _ = optimize_png(source)
        self.assertEqual(oracle(source), oracle(output))
        self.assertEqual(oracle(output)[0], b''.join(rows))

    def test_failed_output_readback_removes_published_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = encode_png_samples(2, 2, 8, 2, bytes(12))
            (root / 'in.png').write_bytes(source)
            with patch('icon_studio.optimize.read_bounded', side_effect=[source, b'bad']):
                with self.assertRaises(StudioError):
                    optimize_operation(root, {'source': 'in.png', 'source_sha256': hashlib.sha256(source).hexdigest(), 'destination': 'out.png'})
            self.assertFalse((root / 'out.png').exists())

    def test_cli_hash_and_no_clobber(self):
        cli = Path(__file__).resolve().parents[2] / 'skills/ios-icon-studio/scripts/ios_icon_studio.py'
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = encode_png_samples(4, 4, 8, 6, bytes(range(64)))
            (root / 'in.png').write_bytes(source)
            request = {'contract_version': '1.0', 'request_id': 'test', 'operation': 'image.png-optimize.v1',
                       'inputs': {'source': 'in.png', 'source_sha256': hashlib.sha256(source).hexdigest()},
                       'outputs': {'destination': 'out.png'}}
            (root / 'request.json').write_text(json.dumps(request))
            command = [sys.executable, str(cli), '--workspace', temp, '--request', 'request.json']
            first = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertEqual(oracle(source), oracle((root / 'out.png').read_bytes()))
            second = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(json.loads(second.stdout)['error']['code'], 'destination-exists')
            request['inputs']['source_sha256'] = '0' * 64
            request['outputs']['destination'] = 'another.png'
            (root / 'request.json').write_text(json.dumps(request))
            third = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(json.loads(third.stdout)['error']['code'], 'hash-mismatch')
            self.assertFalse((root / 'another.png').exists())
            request['inputs']['source_sha256'] = hashlib.sha256(source).hexdigest()
            request['outputs']['destination'] = '../escape.png'
            (root / 'request.json').write_text(json.dumps(request))
            fourth = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(json.loads(fourth.stdout)['error']['code'], 'unsafe-path')

    def test_native_16bit_precision_hidden_rgb_and_profile_chunks(self):
        values = [0x0102, 0x1234, 0xfedc, 0, 0x0001, 0x00ff, 0xabcd, 1,
                  0x4321, 0x7777, 0x2222, 65535, 0xabab, 0x4242, 0x1010, 32768]
        samples = b''.join(v.to_bytes(2, 'big') for v in values)
        source = encode_png_samples(4, 1, 16, 6, samples)
        index = source.index(b'IDAT') - 4
        icc = bytearray(128)
        struct.pack_into('>I', icc, 0, len(icc))
        icc[36:40] = b'acsp'
        exif = b'II' + struct.pack('<HIHI', 42, 8, 0, 0)
        chunks = (_png_chunk(b'iCCP', b'unknown-profile\0\0' + zlib.compress(icc))
                  + _png_chunk(b'eXIf', exif) + _png_chunk(b'iTXt', b'comment\0\0\0\0\0synthetic')
                  + _png_chunk(b'mDCV', bytes(24)) + _png_chunk(b'cLLI', bytes(8)))
        source = source[:index] + chunks + source[index:]
        output, _ = optimize_png(source)
        self.assertEqual(oracle(source), oracle(output))
        self.assertEqual(oracle(output)[0], samples)
        self.assertNotEqual(samples[:2], samples[2:4])

    def test_rgb_optional_suggested_palette_is_preserved_without_conversion(self):
        for color, channels in ((2, 3), (6, 4)):
            samples = bytes(range(8 * channels))
            source = encode_png_samples(4, 2, 8, color, samples)
            at = source.index(b'IDAT') - 4
            source = source[:at] + _png_chunk(b'PLTE', bytes([1, 2, 3, 4, 5, 6])) + source[at:]
            with self.assertRaises(StudioError):
                decode_png(source)
            output, _ = optimize_png(source)
            self.assertEqual(oracle(source), oracle(output))
            self.assertEqual(decode_png(output, allow_optional_plte=True)[1], samples)
            duplicate = source[:at] + _png_chunk(b'PLTE', bytes([1, 2, 3])) + source[at:]
            with self.assertRaises(StudioError):
                optimize_png(duplicate)

    def test_dimension_bound_rejects_before_decompression(self):
        source = (b'\x89PNG\r\n\x1a\n' + _png_chunk(b'IHDR', struct.pack('>IIBBBBB', 2049, 1, 8, 2, 0, 0, 0))
                  + _png_chunk(b'IDAT', zlib.compress(b'\x00')) + _png_chunk(b'IEND', b''))
        with self.assertRaises(StudioError) as caught:
            optimize_png(source)
        self.assertEqual(caught.exception.code, 'limit-exceeded')

    def test_unknown_critical_and_reserved_bit_are_rejected(self):
        source = encode_png_samples(2, 2, 8, 2, bytes(12))
        pos = source.index(b'IDAT') - 4
        for chunk in (b'VpAg', b'vpag'):
            candidate = source[:pos] + _png_chunk(chunk, b'opaque') + source[pos:]
            with self.subTest(chunk=chunk), self.assertRaises(StudioError):
                optimize_png(candidate)

    def test_filter_order_and_deflate_failures(self):
        signature = b'\x89PNG\r\n\x1a\n'
        header = _png_chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0))
        end = _png_chunk(b'IEND', b'')
        valid = zlib.compress(b'\x00\x01\x02\x03')
        cases = [signature + header + _png_chunk(b'IDAT', zlib.compress(b'\x05\x01\x02\x03')) + end,
                 signature + header + _png_chunk(b'IDAT', valid[:-1]) + end,
                 signature + header + _png_chunk(b'IDAT', valid + b'trailing') + end,
                 signature + header + _png_chunk(b'IDAT', valid[:4]) + _png_chunk(b'tEXt', b'k\0v') + _png_chunk(b'IDAT', valid[4:]) + end,
                 signature + header + _png_chunk(b'IDAT', zlib.compress(bytes(100000))) + end]
        for candidate in cases:
            with self.subTest(size=len(candidate)), self.assertRaises(StudioError):
                optimize_png(candidate)

    def test_metadata_and_encoded_input_bounds(self):
        source = encode_png_samples(1, 1, 8, 2, bytes(3))
        pos = source.index(b'IDAT') - 4
        candidate = source[:pos] + _png_chunk(b'tEXt', b'x' * (16 * 1024 * 1024 + 1)) + source[pos:]
        with self.assertRaises(StudioError) as caught:
            optimize_png(candidate)
        self.assertEqual(caught.exception.code, 'limit-exceeded')
        with self.assertRaises(StudioError) as caught:
            optimize_png(b'\x89PNG\r\n\x1a\n' + bytes(64 * 1024 * 1024))
        self.assertEqual(caught.exception.code, 'limit-exceeded')

    def test_corrupt_and_unsupported_inputs(self):
        source = encode_png_samples(2, 2, 8, 2, bytes(12))
        bad_crc = bytearray(source)
        bad_crc[-1] ^= 1
        index = source.index(b'IDAT') - 4
        cases = [bytes(bad_crc), source + b'garbage', source[:index] + _png_chunk(b'IDAT', b'bad') + source[index:],
                 source[:index] + _png_chunk(b'acTL', b'\0' * 8) + source[index:]]
        for sample in cases:
            with self.subTest(size=len(sample)):
                with self.assertRaises(StudioError):
                    optimize_png(sample)

    def test_16bit_replicated_and_true_precision_twins(self):
        for values in ([i * 257 for i in range(24)], [i * 257 + (1 if i % 3 == 0 else 0) for i in range(24)]):
            samples = b''.join(value.to_bytes(2, 'big') for value in values)
            source = encode_png_samples(4, 2, 16, 2, samples)
            output, _ = optimize_png(source)
            self.assertEqual(oracle(output)[0], samples)
            self.assertEqual(oracle(output), oracle(source))

    def test_incompressible_no_gain_keeps_original_bytes(self):
        rng = random.Random(20261201)
        samples = bytes(rng.randrange(256) for _ in range(64 * 64 * 3))
        source = encode_png_samples(64, 64, 8, 2, samples)
        output, report = optimize_png(source)
        self.assertEqual(report['disposition'], 'no-gain')
        self.assertEqual(source, output)

    def test_deadline_after_publication_removes_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = encode_png_samples(1, 1, 8, 2, bytes(3))
            (root / 'in.png').write_bytes(source)
            with patch('icon_studio.optimize.optimize_png', return_value=(source, {})):
                with patch('icon_studio.optimize.time.monotonic', side_effect=[0.0, 0.0, 0.0, 181.0]):
                    with self.assertRaises(StudioError) as caught:
                        optimize_operation(root, {'source': 'in.png', 'source_sha256': hashlib.sha256(source).hexdigest(), 'destination': 'out.png'})
            self.assertEqual(caught.exception.code, 'deadline-exceeded')
            self.assertFalse((root / 'out.png').exists())

    def test_mid_search_timeout_does_not_publish_a_candidate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = encode_png_samples(8, 8, 8, 2, bytes(8 * 8 * 3))
            (root / 'in.png').write_bytes(source)
            calls = iter([0.0] * 15 + [181.0] * 100)
            with patch('icon_studio.optimize.time.monotonic', side_effect=lambda: next(calls)):
                with self.assertRaises(StudioError) as caught:
                    optimize_operation(root, {'source': 'in.png', 'source_sha256': hashlib.sha256(source).hexdigest(), 'destination': 'out.png'})
            self.assertEqual(caught.exception.code, 'deadline-exceeded')
            self.assertFalse((root / 'out.png').exists())

    def test_deadline_rejects(self):
        source = encode_png_samples(1, 1, 8, 2, bytes(3))
        with self.assertRaises(StudioError):
            optimize_png(source, deadline_seconds=1e-12)


if __name__ == '__main__':
    unittest.main()
