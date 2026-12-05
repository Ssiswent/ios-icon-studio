"""Validate genuine public synthetic repair evidence at both native depths."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'tests/s2b_b3'), str(ROOT / 'skills/ios-icon-studio/scripts')]
from fixture_builder import build_case
from icon_studio.evidence_v11 import validate_operation
from icon_studio.png import inspect_png
from icon_studio.repair import region_repair_operation
from icon_studio.safeio import StudioError, sha256_bytes


class GeneratedRepairGeometryTests(unittest.TestCase):
    def test_actual_repair_outputs_at_native_depths(self):
        for family in ('F12', 'F13', 'F14'):
            for depth in (8, 16):
                with self.subTest(family=family, depth=depth), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    case = build_case(root, family, depth, 'encoded', 0)
                    region_repair_operation(root, {'spec': case['spec'], 'directory': case['directory']})
                    report_path = case['directory'] + '/report.json'
                    report = json.loads((root / report_path).read_bytes())
                    files, documents, facts = {}, {}, {}
                    refs = {'inputs': [], 'outputs': []}
                    for field, entries in [('inputs', report['inputs']), ('outputs', report['artifacts'])]:
                        for entry in entries:
                            path = entry['path']
                            data = (root / path).read_bytes()
                            role = 'repair-output' if field == 'outputs' and Path(path).name == 'layer.png' else 'validation-record'
                            files[path] = {'candidate_id': 'c', 'role': role, 'sha256': sha256_bytes(data), 'size_bytes': len(data)}
                            refs[field].append({'path': path, 'sha256': sha256_bytes(data)})
                            if path.endswith('.json'):
                                documents[path] = json.loads(data)
                            if path.endswith('.png'):
                                facts[path] = inspect_png(data)
                    report_hash = sha256_bytes((root / report_path).read_bytes())
                    files[report_path] = {'candidate_id': 'c', 'role': 'validation-record', 'sha256': report_hash}
                    documents[report_path] = report
                    op = {'operation': 'image.region-repair.v1', 'status': 'partial', 'candidate_id': 'c', 'source_revision_id': 'r',
                          'report': {'path': report_path, 'sha256': report_hash}, **refs}
                    verify = lambda: validate_operation('region_repair', op, 'c', 'r', files, documents,
                                                        lambda path, limit: (root / path).read_bytes(), facts)
                    self.assertTrue(verify())
                    for name in ('uncertainty.png', 'layer.png'):
                        path = next(item['path'] for item in refs['outputs'] if Path(item['path']).name == name)
                        original = facts[path]['width']
                        facts[path]['width'] = original + 1
                        with self.assertRaises(StudioError) as rejected:
                            verify()
                        self.assertEqual(rejected.exception.code, 'operation-evidence-invalid')
                        facts[path]['width'] = original


class GeneratedAuditGeometryTests(unittest.TestCase):
    def test_registered_intrinsic_layer_and_unknown_space(self):
        sys.path.insert(0, str(ROOT / 'tests/s2b_b1'))
        from test_layer_ops import FixtureCase
        for space in ('encoded', 'unknown'):
            fixture = FixtureCase()
            fixture.setUp()
            try:
                layer, info = fixture.layer('small', 'body', 1, 1, fixture.rgba_samples([(5, 6, 7, 255)]), offset=(1, 0), chunks=() if space == 'unknown' else ((b'sRGB', b'\x00'),))
                layer_ref, _ = fixture.layer_set([(layer, info)], 2, 1, space=space, authority='unknown' if space == 'unknown' else 'user-confirmed')
                source = fixture.write_source('inputs/source.png', [(5, 6, 7, 255), (5, 6, 7, 255)], 2, 1, chunks=() if space == 'unknown' else ((b'sRGB', b'\x00'),))
                obj = fixture.object_spec('body', authority='unknown' if space == 'unknown' else 'user-confirmed')
                object_ref, document = fixture.object_map(source, 2, 1, [obj], comparison_delta=None if space == 'unknown' else 0, registration=(1, 0))
                if space == 'unknown':
                    from independent_fixtures import write_json
                    document['comparison'] = None
                    object_ref = write_json(fixture.root, object_ref['path'], document)
                fixture.run_audit(object_ref, layer_ref)
                report_path = 'out/audit/report.json'
                report = fixture.report('out/audit')
                files, documents, facts = {}, {}, {}
                inputs, outputs = [], []
                for item in report['inputs'].values():
                    path = item['path']
                    data = (fixture.root / path).read_bytes()
                    files[path] = {'candidate_id': 'c', 'role': 'validation-record', 'sha256': sha256_bytes(data)}
                    inputs.append({'path': path, 'sha256': sha256_bytes(data)})
                    if path.endswith('.json'):
                        documents[path] = json.loads(data)
                    if path.endswith('.png'):
                        facts[path] = inspect_png(data)
                layer_path = layer['source']['path']
                layer_bytes = (fixture.root / layer_path).read_bytes()
                files[layer_path] = {'candidate_id': 'c', 'role': 'source-original', 'sha256': sha256_bytes(layer_bytes),
                                     'size_bytes': len(layer_bytes)}
                facts[layer_path] = inspect_png(layer_bytes)
                for item in report['diagnostic_outputs']:
                    path = 'out/audit/' + item['path']
                    data = (fixture.root / path).read_bytes()
                    files[path] = {'candidate_id': 'c', 'role': 'validation-record', 'sha256': sha256_bytes(data), 'size_bytes': len(data)}
                    outputs.append({'path': path, 'sha256': sha256_bytes(data)})
                    facts[path] = inspect_png(data)
                report_hash = sha256_bytes((fixture.root / report_path).read_bytes())
                files[report_path] = {'candidate_id': 'c', 'role': 'validation-record', 'sha256': report_hash}
                documents[report_path] = report
                op = {'operation': 'image.layer-audit.v1', 'status': report['status'], 'candidate_id': 'c', 'source_revision_id': 'r',
                      'report': {'path': report_path, 'sha256': report_hash}, 'inputs': inputs, 'outputs': outputs}
                self.assertTrue(validate_operation('layer_audit', op, 'c', 'r', files, documents,
                                                   lambda path, limit: (fixture.root / path).read_bytes(), facts))
            finally:
                fixture.tearDown()


if __name__ == '__main__':
    unittest.main()
