"""Real small 8/16-bit extraction evidence through both delivery entry points."""
import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'skills/ios-icon-studio/scripts'), str(ROOT / 'tests/s2a'), str(ROOT / 'scripts'), str(ROOT / 'tests/s2b_b3')]
from manifest_fixtures import build_fixtures
from test_f2_candidate_scope import materialize_scope_fixture, _reindex_file, _refresh_runtime, write_independent_package_zip, _record
from icon_studio import delivery
from icon_studio.extract import layer_extract_operation
from icon_studio.repair import region_repair_operation
from fixture_builder import build_case
from icon_studio.optimize import optimize_png
from icon_studio.png import encode_png_samples, inspect_png
from icon_studio.safeio import StudioError


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_json(root, path, value):
    data = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\n').encode()
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_bytes(data)
    return {'path': path, 'sha256': sha(data)}


class ExtractionDeliveryGeometry(unittest.TestCase):
    def exercise(self, depth):
        with tempfile.TemporaryDirectory(prefix='b4-g-extract-') as temp:
            root = Path(temp)
            matrix = json.loads((ROOT / 'evals/manifest-contract-cases.json').read_bytes())
            manifest = copy.deepcopy(build_fixtures(matrix, ROOT)['repair-scoped'])
            candidate = manifest['candidates'][0]
            cid, revision = candidate['candidate_id'], candidate['source']['revision_id']
            manifest['delivery_mode'] = 'optimize'
            candidate['engineering_status'] = 'scoped-delivery-complete'
            candidate['requested_roles'] = ['source-original', 'optimized-output', 'validation-record']
            next(a for a in candidate['artifacts'] if a['role'] == 'repair-output')['role'] = 'optimized-output'
            output = next(f for f in manifest['files'] if f['role'] == 'repair-output')
            output['role'] = 'optimized-output'
            next(c for c in candidate['checks'] if c['gate'] == 'repair').update(gate='optimization', id=cid + '-optimization')
            package = materialize_scope_fixture(root, manifest)
            source = next(f for f in manifest['files'] if f['role'] == 'source-original')
            maxv = (1 << depth) - 1
            foreground, background = (maxv, 0, 0), (0, 0, maxv)
            values = (*background, maxv // 2, 0, maxv // 2, *foreground)
            samples = b''.join(v.to_bytes(depth // 8, 'big') for v in values)
            raw = encode_png_samples(3, 1, depth, 2, samples, [(b'sRGB', b'\x00')])
            (package / source['path']).write_bytes(raw)
            _reindex_file(package, manifest, source['path'])
            source['facts'] = None
            candidate['source']['original_sha256'] = source['sha256']
            selection = candidate['owner_decision']['source_selection']
            if selection.get('path') == source['path']:
                selection['sha256'] = source['sha256']
            optimized, optimize_report = optimize_png(raw)
            (package / output['path']).write_bytes(optimized)
            _reindex_file(package, manifest, output['path'])
            output['facts'] = None
            source_ref = {'path': source['path'], 'sha256': source['sha256']}
            trimap_path = 'g-input/trimap.png'
            (package / 'g-input').mkdir()
            trimap = encode_png_samples(3, 1, 8, 2, bytes([0]*3 + [128]*3 + [255]*3))
            (package / trimap_path).write_bytes(trimap)
            obj = {'id': 'object', 'semantic_role': 'synthetic', 'authority': 'user-confirmed', 'authority_reference': 'synthetic fixture',
                   'alpha_class': 'mixed', 'occludes': [], 'support_mask': None, 'expected_components': None, 'expected_holes': None,
                   'expected_features': [], 'opaque_union': None, 'contamination_reference': None}
            object_ref = write_json(package, 'g-input/object-map.json', {'schema': 'ios-icon-studio-object-map-1.0',
                'canvas': {'width': 3, 'height': 1}, 'source': source_ref, 'registration': {'kind': 'integer-translation', 'dx': 0, 'dy': 0},
                'comparison': {'kind': 'sample-codes', 'max_channel_delta': 0}, 'objects': [obj], 'protected_regions': []})
            spec_ref = write_json(package, 'g-input/spec.json', {'schema': 'ios-icon-studio-layer-extraction-spec-1.0', 'object_map': object_ref,
                'object_id': 'object', 'trimap': {'path': trimap_path, 'sha256': sha(trimap)}, 'numeric_space': 'encoded',
                'space_authority': 'user-confirmed', 'method': 'known-fb-projection', 'parameters': {
                'foreground': {'kind': 'solid', 'samples': list(foreground)}, 'background': {'kind': 'solid', 'samples': list(background)}}})
            layer_extract_operation(package, {'spec': spec_ref, 'directory': 'g-extract'})
            report_path = 'g-extract/report.json'
            report = json.loads((package / report_path).read_bytes())
            new_paths = [trimap_path, object_ref['path'], spec_ref['path'], report_path] + ['g-extract/' + row['path'] for row in report['outputs']]
            validation = next(a for a in candidate['artifacts'] if a['role'] == 'validation-record')
            for path in new_paths:
                data = (package / path).read_bytes()
                manifest['files'].append(_record(path, 'validation-record', cid, revision, data, derivation='Synthetic extraction geometry control.'))
                validation['paths'].append(path)
            ref = lambda path: {'path': path, 'sha256': next(f['sha256'] for f in manifest['files'] if f['path'] == path)}
            runtime_path = next(f['path'] for f in manifest['files'] if f['role'] == 'validation-record' and f['path'] not in new_paths)
            candidate['runtime_evidence'] = {'path': runtime_path, 'sha256': '0' * 64}
            op = {'operation': report['operation'], 'status': report['status'], 'candidate_id': cid, 'source_revision_id': revision,
                  'report': ref(report_path), 'inputs': [ref(v['path']) for v in report['inputs'].values()],
                  'outputs': [ref('g-extract/' + v['path']) for v in report['outputs']]}
            runtime = {'contract_version': 'ios-icon-studio-candidate-runtime-evidence-1.1', 'candidate_id': cid,
                       'source_revision_id': revision, 'evidence_origin': 'operation-result', 'operations': {'layer_extraction': op,
                       'png_optimization': {'operation': 'image.png-optimize.v1', 'status': 'succeeded', 'candidate_id': cid,
                       'source_revision_id': revision, 'report': {'inline': optimize_report}, 'inputs': [ref(source['path'])], 'outputs': [ref(output['path'])]}}}
            _refresh_runtime(package, manifest, candidate, runtime)
            self.assertEqual(delivery.package_operation(root, {'directory': 'package', 'archive': 'valid.zip'})['status'], 'succeeded')
            write_independent_package_zip(package, manifest, root / 'valid-independent.zip')
            self.assertEqual(delivery.verify_existing_archive_operation(root, {'archive': 'valid-independent.zip'})['status'], 'succeeded')
            for i, (name, width, height, outdepth, color) in enumerate([('uncertainty.png', 2, 1, 8, 2), ('alpha-interval.png', 3, 2, depth, 2), ('layer.png', 3, 1, 8 if depth == 16 else 16, 6), ('reason.png', 3, 1, 8, 6)]):
                path = 'g-extract/' + name
                original = (package / path).read_bytes()
                channels = 3 if color == 2 else 4
                (package / path).write_bytes(encode_png_samples(width, height, outdepth, color, bytes(width * height * channels * (outdepth // 8))))
                rec = _reindex_file(package, manifest, path)
                next(x for x in op['outputs'] if x['path'] == path)['sha256'] = rec['sha256']
                next(x for x in report['outputs'] if x['path'] == name).update(sha256=rec['sha256'], bytes=rec['size_bytes'])
                write_json(package, report_path, report)
                op['report']['sha256'] = _reindex_file(package, manifest, report_path)['sha256']
                _refresh_runtime(package, manifest, candidate, runtime)
                with self.assertRaises(StudioError) as caught:
                    delivery.package_operation(root, {'directory': 'package', 'archive': f'bad-{i}.zip'})
                self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                self.assertIn('geometry' if i < 2 else 'format', str(caught.exception))
                self.assertFalse((root / f'bad-{i}.zip').exists())
                write_independent_package_zip(package, manifest, root / f'bad-independent-{i}.zip')
                with self.assertRaises(StudioError) as caught:
                    delivery.verify_existing_archive_operation(root, {'archive': f'bad-independent-{i}.zip'})
                self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                self.assertIn('geometry' if i < 2 else 'format', str(caught.exception))
                (package / path).write_bytes(original)
                rec = _reindex_file(package, manifest, path)
                next(x for x in op['outputs'] if x['path'] == path)['sha256'] = rec['sha256']
                next(x for x in report['outputs'] if x['path'] == name).update(sha256=rec['sha256'], bytes=rec['size_bytes'])
            report['registration']['canvas']['width'] = 4
            write_json(package, report_path, report)
            op['report']['sha256'] = _reindex_file(package, manifest, report_path)['sha256']
            _refresh_runtime(package, manifest, candidate, runtime)
            with self.assertRaises(StudioError) as caught:
                delivery.package_operation(root, {'directory': 'package', 'archive': 'bad-report.zip'})
            self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
            self.assertIn('registration', str(caught.exception))
            self.assertFalse((root / 'bad-report.zip').exists())
            write_independent_package_zip(package, manifest, root / 'bad-report-independent.zip')
            with self.assertRaises(StudioError) as caught:
                delivery.verify_existing_archive_operation(root, {'archive': 'bad-report-independent.zip'})
            self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
            self.assertIn('registration', str(caught.exception))

    def test_extraction_8_and_16(self):
        for depth in (8, 16):
            with self.subTest(depth=depth):
                self.exercise(depth)

class RepairDeliveryGeometry(unittest.TestCase):
    def test_repair_variants_at_native_depths(self):
        for family in ('F12', 'F13', 'F14'):
            for depth in (8, 16):
                with self.subTest(family=family, depth=depth):
                    self.exercise(family, depth)

    def exercise(self, family, depth):
        with tempfile.TemporaryDirectory(prefix='b4-g-repair-') as temp:
            root = Path(temp)
            matrix = json.loads((ROOT / 'evals/manifest-contract-cases.json').read_bytes())
            manifest = copy.deepcopy(build_fixtures(matrix, ROOT)['repair-scoped'])
            candidate = manifest['candidates'][0]
            cid, revision = candidate['candidate_id'], candidate['source']['revision_id']
            package = materialize_scope_fixture(root, manifest)
            case = build_case(package, family, depth, 'encoded', 0)
            region_repair_operation(package, {'spec': case['spec'], 'directory': case['directory']})
            spec = json.loads((package / case['spec']['path']).read_bytes())
            source_ref = spec['source']
            report_path = case['directory'] + '/report.json'
            report = json.loads((package / report_path).read_bytes())
            old_output = next(f for f in manifest['files'] if f['role'] == 'repair-output')
            old_path = old_output['path']
            manifest['files'].remove(old_output)
            (package / old_path).unlink()
            (package / old_path).parent.rmdir()
            repair_artifact = next(a for a in candidate['artifacts'] if a['role'] == 'repair-output')
            new_layer = case['directory'] + '/layer.png'
            repair_artifact['paths'] = [new_layer]
            for check in candidate['checks']:
                for evidence in check['evidence']:
                    if evidence['path'] == old_path:
                        evidence['path'] = new_layer
            candidate['source'].update(original_path=source_ref['path'], original_sha256=source_ref['sha256'])
            selection = candidate['owner_decision']['source_selection']
            if selection.get('status') == 'selected':
                selection.update(path=source_ref['path'], sha256=source_ref['sha256'])
            source_artifact = next(a for a in candidate['artifacts'] if a['role'] == 'source-original')
            validation = next(a for a in candidate['artifacts'] if a['role'] == 'validation-record')
            paths = {item['path'] for item in report['inputs']} | {item['path'] for item in report['artifacts']} | {report_path}
            for path in sorted(paths):
                data = (package / path).read_bytes()
                role = 'repair-output' if path == new_layer else 'source-original' if path == source_ref['path'] else 'validation-record'
                manifest['files'].append(_record(path, role, cid, revision, data, derivation='Synthetic repair geometry control.'))
                if role == 'source-original': source_artifact['paths'].append(path)
                if role == 'validation-record': validation['paths'].append(path)
            ref = lambda path: {'path': path, 'sha256': next(f['sha256'] for f in manifest['files'] if f['path'] == path)}
            runtime_path = next(f['path'] for f in manifest['files'] if f['role'] == 'validation-record' and f['path'] not in paths)
            candidate['runtime_evidence'] = {'path': runtime_path, 'sha256': '0' * 64}
            op = {'operation': report['operation'], 'status': report['status'], 'candidate_id': cid, 'source_revision_id': revision,
                  'report': ref(report_path), 'inputs': [ref(v['path']) for v in report['inputs']],
                  'outputs': [ref(v['path']) for v in report['artifacts']]}
            runtime = {'contract_version': 'ios-icon-studio-candidate-runtime-evidence-1.1', 'candidate_id': cid,
                       'source_revision_id': revision, 'evidence_origin': 'operation-result', 'operations': {'region_repair': op}}
            _refresh_runtime(package, manifest, candidate, runtime)
            self.assertEqual(delivery.package_operation(root, {'directory': 'package', 'archive': 'valid.zip'})['status'], 'succeeded')
            write_independent_package_zip(package, manifest, root / 'valid-independent.zip')
            self.assertEqual(delivery.verify_existing_archive_operation(root, {'archive': 'valid-independent.zip'})['status'], 'succeeded')
            names = [(name, 'geometry') for name in ('uncertainty.png', 'layer.png', 'source-error-before.png', 'upper-transmission-before.png')]
            names += [(name, 'format') for name in ('layer.png', 'uncertainty.png', 'source-error-before.png', 'upper-transmission-before.png')]
            if family == 'F12': names.extend([('opaque-union-transmission-before.png', 'geometry'), ('opaque-union-transmission-before.png', 'format')])
            for i, (name, mode) in enumerate(names):
                path = case['directory'] + '/' + name
                original = (package / path).read_bytes()
                facts = inspect_png(original)
                if mode == 'geometry':
                    width, height, outdepth, color = 1, 1, 8, 2
                else:
                    width, height, outdepth = facts['width'], facts['height'], facts['bit_depth']
                    color = 2 if facts['color_type'] == 6 else 6
                (package / path).write_bytes(encode_png_samples(width, height, outdepth, color, bytes(width * height * (3 if color == 2 else 4) * (outdepth // 8))))
                rec = _reindex_file(package, manifest, path)
                next(x for x in op['outputs'] if x['path'] == path)['sha256'] = rec['sha256']
                next(x for x in report['artifacts'] if x['path'] == path).update(sha256=rec['sha256'], bytes=rec['size_bytes'])
                write_json(package, report_path, report)
                op['report']['sha256'] = _reindex_file(package, manifest, report_path)['sha256']
                _refresh_runtime(package, manifest, candidate, runtime)
                with self.assertRaises(StudioError) as caught:
                    delivery.package_operation(root, {'directory': 'package', 'archive': f'bad-{i}.zip'})
                self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                self.assertIn(mode, str(caught.exception))
                self.assertFalse((root / f'bad-{i}.zip').exists())
                write_independent_package_zip(package, manifest, root / f'bad-independent-{i}.zip')
                with self.assertRaises(StudioError) as caught:
                    delivery.verify_existing_archive_operation(root, {'archive': f'bad-independent-{i}.zip'})
                self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                self.assertIn(mode, str(caught.exception))
                (package / path).write_bytes(original)
                rec = _reindex_file(package, manifest, path)
                next(x for x in op['outputs'] if x['path'] == path)['sha256'] = rec['sha256']
                next(x for x in report['artifacts'] if x['path'] == path).update(sha256=rec['sha256'], bytes=rec['size_bytes'])

class AuditDeliveryGeometry(unittest.TestCase):
    def test_registered_and_unknown_space(self):
        sys.path.insert(0, str(ROOT / 'tests/s2b_b1'))
        from test_layer_ops import FixtureCase
        from independent_fixtures import write_json as fixture_json
        for space, depth in (('encoded', 8), ('encoded', 16), ('unknown', 8), ('unknown', 16)):
            with self.subTest(space=space, depth=depth), tempfile.TemporaryDirectory(prefix='b4-g-audit-') as temp:
                root = Path(temp)
                matrix = json.loads((ROOT / 'evals/manifest-contract-cases.json').read_bytes())
                manifest = copy.deepcopy(build_fixtures(matrix, ROOT)['repair-scoped'])
                candidate = manifest['candidates'][0]
                cid, revision = candidate['candidate_id'], candidate['source']['revision_id']
                manifest['delivery_mode'] = 'optimize'
                candidate['engineering_status'] = 'scoped-delivery-complete'
                candidate['requested_roles'] = ['source-original', 'optimized-output', 'validation-record']
                next(a for a in candidate['artifacts'] if a['role'] == 'repair-output')['role'] = 'optimized-output'
                output = next(f for f in manifest['files'] if f['role'] == 'repair-output')
                output['role'] = 'optimized-output'
                next(c for c in candidate['checks'] if c['gate'] == 'repair').update(gate='optimization', id=cid + '-optimization')
                package = materialize_scope_fixture(root, manifest)
                fixture = FixtureCase()
                fixture.setUp()
                fixture.root = package
                (package / 'out').mkdir()
                chunks = () if space == 'unknown' else ((b'sRGB', b'\x00'),)
                pixel = (5, 6, 7, (1 << depth) - 1)
                layer, info = fixture.layer('small', 'body', 1, 1, fixture.rgba_samples([pixel], depth), depth=depth, offset=(1, 0), chunks=chunks)
                layer_ref, _ = fixture.layer_set([(layer, info)], 2, 1, space=space, authority='unknown' if space == 'unknown' else 'user-confirmed')
                source_ref = fixture.write_source('inputs/source.png', [pixel, pixel], 2, 1, depth=depth, chunks=chunks)
                obj = fixture.object_spec('body', authority='unknown' if space == 'unknown' else 'user-confirmed')
                object_ref, document = fixture.object_map(source_ref, 2, 1, [obj], comparison_delta=None if space == 'unknown' else 0, registration=(1, 0))
                if space == 'unknown':
                    document['comparison'] = None
                    object_ref = fixture_json(package, object_ref['path'], document)
                fixture.run_audit(object_ref, layer_ref)
                report_path = 'out/audit/report.json'
                report = fixture.report('out/audit')
                candidate['source'].update(original_path=source_ref['path'], original_sha256=source_ref['sha256'])
                selection = candidate['owner_decision']['source_selection']
                if selection.get('status') == 'selected': selection.update(path=source_ref['path'], sha256=source_ref['sha256'])
                optimized, optimize_report = optimize_png((package / source_ref['path']).read_bytes())
                (package / output['path']).write_bytes(optimized)
                _reindex_file(package, manifest, output['path'])
                output['facts'] = None
                source_artifact = next(a for a in candidate['artifacts'] if a['role'] == 'source-original')
                validation = next(a for a in candidate['artifacts'] if a['role'] == 'validation-record')
                paths = {v['path'] for v in report['inputs'].values()} | {'inputs/small.png', report_path} | {'out/audit/' + v['path'] for v in report['diagnostic_outputs']}
                for path in sorted(paths):
                    data = (package / path).read_bytes()
                    role = 'source-original' if path == source_ref['path'] else 'validation-record'
                    manifest['files'].append(_record(path, role, cid, revision, data, derivation='Synthetic registered audit geometry control.'))
                    (source_artifact if role == 'source-original' else validation)['paths'].append(path)
                ref = lambda path: {'path': path, 'sha256': next(f['sha256'] for f in manifest['files'] if f['path'] == path)}
                runtime_path = next(f['path'] for f in manifest['files'] if f['role'] == 'validation-record' and f['path'] not in paths)
                candidate['runtime_evidence'] = {'path': runtime_path, 'sha256': '0' * 64}
                op = {'operation': report['operation'], 'status': report['status'], 'candidate_id': cid, 'source_revision_id': revision,
                      'report': ref(report_path), 'inputs': [ref(v['path']) for v in report['inputs'].values()],
                      'outputs': [ref('out/audit/' + v['path']) for v in report['diagnostic_outputs']]}
                runtime = {'contract_version': 'ios-icon-studio-candidate-runtime-evidence-1.1', 'candidate_id': cid,
                           'source_revision_id': revision, 'evidence_origin': 'operation-result', 'operations': {'layer_audit': op,
                           'png_optimization': {'operation': 'image.png-optimize.v1', 'status': 'succeeded', 'candidate_id': cid,
                           'source_revision_id': revision, 'report': {'inline': optimize_report}, 'inputs': [ref(source_ref['path'])], 'outputs': [ref(output['path'])]}}}
                _refresh_runtime(package, manifest, candidate, runtime)
                self.assertEqual(delivery.package_operation(root, {'directory': 'package', 'archive': 'valid.zip'})['status'], 'succeeded')
                write_independent_package_zip(package, manifest, root / 'valid-independent.zip')
                self.assertEqual(delivery.verify_existing_archive_operation(root, {'archive': 'valid-independent.zip'})['status'], 'succeeded')
                composite_row = next((v for v in report['diagnostic_outputs'] if v['path'] == 'reference-composite.png'), None)
                if composite_row:
                    composite_path = 'out/audit/reference-composite.png'
                    original_composite = (package / composite_path).read_bytes()
                    wrong_depth = 16 if depth == 8 else 8
                    wrong_composite = encode_png_samples(2, 1, wrong_depth, 6, bytes(2 * 1 * 4 * (wrong_depth // 8)), [(b'sRGB', b'\x00')])
                    (package / composite_path).write_bytes(wrong_composite)
                    composite_record = _reindex_file(package, manifest, composite_path)
                    next(v for v in op['outputs'] if v['path'] == composite_path)['sha256'] = composite_record['sha256']
                    composite_row.update(sha256=composite_record['sha256'], bytes=composite_record['size_bytes'])
                    write_json(package, report_path, report)
                    op['report']['sha256'] = _reindex_file(package, manifest, report_path)['sha256']
                    _refresh_runtime(package, manifest, candidate, runtime)
                    with self.assertRaises(StudioError) as caught:
                        delivery.package_operation(root, {'directory': 'package', 'archive': 'bad-depth.zip'})
                    self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                    self.assertIn('composite format', str(caught.exception))
                    self.assertFalse((root / 'bad-depth.zip').exists())
                    write_independent_package_zip(package, manifest, root / 'bad-depth-independent.zip')
                    with self.assertRaises(StudioError) as caught:
                        delivery.verify_existing_archive_operation(root, {'archive': 'bad-depth-independent.zip'})
                    self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                    self.assertIn('composite format', str(caught.exception))
                    (package / composite_path).write_bytes(original_composite)
                    composite_record = _reindex_file(package, manifest, composite_path)
                    next(v for v in op['outputs'] if v['path'] == composite_path)['sha256'] = composite_record['sha256']
                    composite_row.update(sha256=composite_record['sha256'], bytes=composite_record['size_bytes'])
                    write_json(package, report_path, report)
                    op['report']['sha256'] = _reindex_file(package, manifest, report_path)['sha256']
                    _refresh_runtime(package, manifest, candidate, runtime)
                path = 'out/audit/ownership-mismatch.png'
                (package / path).write_bytes(encode_png_samples(1, 1, 8, 2, bytes(3)))
                record = _reindex_file(package, manifest, path)
                next(v for v in op['outputs'] if v['path'] == path)['sha256'] = record['sha256']
                next(v for v in report['diagnostic_outputs'] if v['path'] == 'ownership-mismatch.png').update(sha256=record['sha256'], bytes=record['size_bytes'])
                write_json(package, report_path, report)
                op['report']['sha256'] = _reindex_file(package, manifest, report_path)['sha256']
                _refresh_runtime(package, manifest, candidate, runtime)
                with self.assertRaises(StudioError) as caught:
                    delivery.package_operation(root, {'directory': 'package', 'archive': 'bad.zip'})
                self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                self.assertIn('geometry', str(caught.exception))
                self.assertFalse((root / 'bad.zip').exists())
                write_independent_package_zip(package, manifest, root / 'bad-independent.zip')
                with self.assertRaises(StudioError) as caught:
                    delivery.verify_existing_archive_operation(root, {'archive': 'bad-independent.zip'})
                self.assertEqual(caught.exception.code, 'operation-evidence-invalid')
                self.assertIn('geometry', str(caught.exception))
                fixture.tearDown()


if __name__ == '__main__':
    unittest.main()
