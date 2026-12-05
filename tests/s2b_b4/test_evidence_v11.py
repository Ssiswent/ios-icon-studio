"""Candidate evidence identity and actual-byte mutation controls."""
import copy
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'skills/ios-icon-studio/scripts'))
from icon_studio.evidence_v11 import validate_operation
from icon_studio.optimize import optimize_png
from icon_studio.png import encode_png_samples, _png_chunk
from icon_studio.safeio import StudioError


def digest(data):
    return hashlib.sha256(data).hexdigest()


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        source = encode_png_samples(5, 5, 8, 6, bytes(range(100)))
        output, report = optimize_png(source)
        self.contents = {'source.png': source, 'optimized.png': output}
        self.files = {'source.png': {'candidate_id': 'one', 'role': 'source-original', 'sha256': digest(source)},
                      'optimized.png': {'candidate_id': 'one', 'role': 'optimized-output', 'sha256': digest(output)},
                      'report.json': {'candidate_id': 'one', 'role': 'validation-record', 'sha256': '1'*64}}
        self.documents = {'report.json': report}
        self.operation = {'operation': 'image.png-optimize.v1', 'status': 'succeeded', 'candidate_id': 'one',
                          'source_revision_id': 'revision', 'report': {'path': 'report.json', 'sha256': '1'*64},
                          'inputs': [{'path': 'source.png', 'sha256': digest(source)}],
                          'outputs': [{'path': 'optimized.png', 'sha256': digest(output)}]}

    def verify(self, op=None):
        return validate_operation('png_optimization', op or self.operation, 'one', 'revision', self.files, self.documents,
                                  lambda path, limit: self.contents[path])

    def test_exact_binding(self):
        self.assertTrue(self.verify())

    def test_identity_role_version_status_and_hash_mutations(self):
        for field, value in [('candidate_id', 'two'), ('source_revision_id', 'old'), ('status', 'partial'), ('status', []), ('operation', 'image.inspect.v1')]:
            op = copy.deepcopy(self.operation)
            op[field] = value
            with self.subTest(field=field), self.assertRaises(StudioError):
                self.verify(op)
        for field, value in [('candidate_id', 'two'), ('role', 'validation-record'), ('sha256', '0'*64)]:
            original = self.files['optimized.png'][field]
            self.files['optimized.png'][field] = value
            with self.subTest(field=field), self.assertRaises(StudioError):
                self.verify()
            self.files['optimized.png'][field] = original
        self.documents['report.json']['algorithm']['version'] = '2.0.0'
        with self.assertRaises(StudioError):
            self.verify()
        self.documents['report.json']['algorithm'] = 'not-an-object'
        with self.assertRaises(StudioError):
            self.verify()

    def test_failure_and_unavailable_records_cannot_claim_output(self):
        for status in ('failed', 'unavailable', 'not-attempted'):
            op = copy.deepcopy(self.operation)
            op.update(status=status, report=None, outputs=[], reason='Operation did not publish an output.')
            with self.subTest(status=status):
                self.assertTrue(self.verify(op))
                op['outputs'] = copy.deepcopy(self.operation['outputs'])
                with self.assertRaises(StudioError):
                    self.verify(op)

    def test_actual_sample_substitution_rejected(self):
        self.contents['optimized.png'] = encode_png_samples(5, 5, 8, 6, bytes(100))
        with self.assertRaises(StudioError):
            self.verify()

    def test_optimizer_report_versions_and_hdr_are_bound(self):
        report = self.documents['report.json']
        for field, value in [('zlib_build', ''), ('zlib_runtime', None), ('hdr_metadata', {'mDCV': '0' * 64})]:
            original = report[field]
            report[field] = value
            with self.subTest(field=field), self.assertRaises(StudioError):
                self.verify()
            report[field] = original

    def test_actual_hdr_chunk_summary(self):
        source = encode_png_samples(5, 5, 8, 6, bytes(range(100)))
        source = source[:33] + _png_chunk(b'mDCV', bytes(24)) + _png_chunk(b'cLLI', bytes(8)) + source[33:]
        output, report = optimize_png(source)
        self.contents.update({'source.png': source, 'optimized.png': output})
        self.files['source.png']['sha256'] = digest(source)
        self.files['optimized.png']['sha256'] = digest(output)
        self.operation['inputs'][0]['sha256'] = digest(source)
        self.operation['outputs'][0]['sha256'] = digest(output)
        self.documents['report.json'] = report
        self.assertTrue(self.verify())
        report['hdr_metadata'].pop('mDCV')
        with self.assertRaises(StudioError):
            self.verify()


class DeliveryRoundtripTests(unittest.TestCase):
    def test_optimization_package_and_readback(self):
        import json
        import tempfile
        import copy
        import importlib
        root_dir = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root_dir / 'tests/s2a'))
        fixtures = importlib.import_module('test_f2_candidate_scope')
        from manifest_fixtures import build_fixtures
        from icon_studio import delivery
        matrix = json.loads((root_dir / 'evals/manifest-contract-cases.json').read_text())
        manifest = copy.deepcopy(build_fixtures(matrix, root_dir)['repair-scoped'])
        manifest['delivery_mode'] = 'optimize'
        candidate = manifest['candidates'][0]
        candidate['engineering_status'] = 'scoped-delivery-complete'
        candidate['requested_roles'] = ['source-original', 'optimized-output', 'validation-record']
        next(a for a in candidate['artifacts'] if a['role'] == 'repair-output')['role'] = 'optimized-output'
        output_record = next(f for f in manifest['files'] if f['role'] == 'repair-output')
        output_record['role'] = 'optimized-output'
        next(c for c in candidate['checks'] if c['gate'] == 'repair').update({'gate': 'optimization', 'id': candidate['candidate_id'] + '-optimization'})
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = fixtures.materialize_scope_fixture(root, manifest)
            source_record = next(f for f in manifest['files'] if f['role'] == 'source-original')
            source = (package / source_record['path']).read_bytes()
            output, report = optimize_png(source)
            (package / output_record['path']).write_bytes(output)
            fixtures._reindex_file(package, manifest, output_record['path'])
            report_path = next(f['path'] for f in manifest['files'] if f['role'] == 'validation-record')
            runtime = {'contract_version': 'ios-icon-studio-candidate-runtime-evidence-1.1', 'candidate_id': candidate['candidate_id'],
                       'source_revision_id': candidate['source']['revision_id'], 'evidence_origin': 'operation-result', 'operations': {}}
            op = {'operation': 'image.png-optimize.v1', 'status': 'succeeded', 'candidate_id': candidate['candidate_id'],
                  'source_revision_id': candidate['source']['revision_id'], 'report': {'inline': report},
                  'inputs': [{'path': source_record['path'], 'sha256': source_record['sha256']}],
                  'outputs': [{'path': output_record['path'], 'sha256': output_record['sha256']}]}
            runtime['operations']['png_optimization'] = op
            candidate['runtime_evidence'] = {'path': report_path, 'sha256': '0' * 64}
            fixtures._refresh_runtime(package, manifest, candidate, runtime)
            result = delivery.package_operation(root, {'directory': package.name, 'archive': 'result.zip'})
            self.assertEqual(result['status'], 'succeeded')
            verified = delivery.verify_existing_archive_operation(root, {'archive': 'result.zip'})
            self.assertEqual(verified['independent_readback']['manifest_validation'], 'passed')
            mutations = [
                lambda op: op.update(source_revision_id='stale'),
                lambda op: op.update(candidate_id='another-candidate'),
                lambda op: op.update(operation='image.inspect.v1'),
                lambda op: op.update(status='partial'),
                lambda op: op['inputs'][0].update(sha256='0' * 64),
                lambda op: op['outputs'][0].update(path=source_record['path']),
                lambda op: op['outputs'].append(copy.deepcopy(op['outputs'][0])),
                lambda op: op['report']['inline']['algorithm'].update(version='2.0.0'),
                lambda op: op['report']['inline'].update(disposition='fabricated'),
                lambda op: op['report']['inline'].update(zlib_build=''),
                lambda op: op['report']['inline'].update(zlib_runtime=None),
                lambda op: op['report']['inline'].update(hdr_metadata={'cLLI': '0' * 64}),
            ]
            for index, mutate in enumerate(mutations):
                changed = copy.deepcopy(runtime)
                mutate(changed['operations']['png_optimization'])
                fixtures._refresh_runtime(package, manifest, candidate, changed)
                with self.subTest(mutation=index), self.assertRaises(StudioError):
                    delivery.package_operation(root, {'directory': package.name, 'archive': f'bad-{index}.zip'})
                fixtures.write_independent_package_zip(package, manifest, root / f'bad-independent-{index}.zip')
                with self.subTest(readback=index), self.assertRaises(StudioError):
                    delivery.verify_existing_archive_operation(root, {'archive': f'bad-independent-{index}.zip'})
            missing = copy.deepcopy(runtime)
            missing['operations'].pop('png_optimization')
            fixtures._refresh_runtime(package, manifest, candidate, missing)
            with self.assertRaises(StudioError):
                delivery.package_operation(root, {'directory': package.name, 'archive': 'missing.zip'})
            fixtures.write_independent_package_zip(package, manifest, root / 'missing-independent.zip')
            with self.assertRaises(StudioError):
                delivery.verify_existing_archive_operation(root, {'archive': 'missing-independent.zip'})
            mixed = copy.deepcopy(runtime)
            mixed['contract_version'] = 'ios-icon-studio-candidate-runtime-evidence-1.0'
            fixtures._refresh_runtime(package, manifest, candidate, mixed)
            with self.assertRaises(StudioError):
                delivery.package_operation(root, {'directory': package.name, 'archive': 'mixed.zip'})
            fixtures.write_independent_package_zip(package, manifest, root / 'mixed-independent.zip')
            with self.assertRaises(StudioError):
                delivery.verify_existing_archive_operation(root, {'archive': 'mixed-independent.zip'})

class PaletteDeliveryTests(unittest.TestCase):
    def test_legacy_palette_rejection_and_v11_package(self):
        import json, tempfile, copy, importlib
        root_dir = Path(__file__).resolve().parents[2]
        sys.path.insert(0, str(root_dir / 'tests/s2a'))
        fixtures = importlib.import_module('test_f2_candidate_scope')
        from manifest_fixtures import build_fixtures
        from icon_studio import delivery
        matrix = json.loads((root_dir / 'evals/manifest-contract-cases.json').read_text())
        manifest = copy.deepcopy(build_fixtures(matrix, root_dir)['repair-scoped'])
        manifest['delivery_mode'] = 'optimize'
        candidate = manifest['candidates'][0]
        candidate['engineering_status'] = 'scoped-delivery-complete'
        candidate['requested_roles'] = ['source-original', 'optimized-output', 'validation-record']
        next(a for a in candidate['artifacts'] if a['role'] == 'repair-output')['role'] = 'optimized-output'
        output = next(f for f in manifest['files'] if f['role'] == 'repair-output')
        output['role'] = 'optimized-output'
        next(c for c in candidate['checks'] if c['gate'] == 'repair').update({'gate': 'optimization', 'id': candidate['candidate_id'] + '-optimization'})
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = fixtures.materialize_scope_fixture(root, manifest)
            source = next(f for f in manifest['files'] if f['role'] == 'source-original')
            source_path = package / source['path']
            raw = source_path.read_bytes()
            at = raw.index(b'IDAT') - 4
            raw = raw[:at] + _png_chunk(b'PLTE', bytes([1, 2, 3])) + raw[at:]
            source_path.write_bytes(raw)
            fixtures._reindex_file(package, manifest, source['path'])
            candidate['source']['original_sha256'] = source['sha256']
            selection = candidate['owner_decision']['source_selection']
            if selection.get('path') == source['path']:
                selection['sha256'] = source['sha256']
            transformed, report = optimize_png(raw)
            (package / output['path']).write_bytes(transformed)
            fixtures._reindex_file(package, manifest, output['path'])
            validation_path = next(f['path'] for f in manifest['files'] if f['role'] == 'validation-record')
            runtime = {'contract_version': 'ios-icon-studio-candidate-runtime-evidence-1.0',
                       'candidate_id': candidate['candidate_id'], 'source_revision_id': candidate['source']['revision_id'],
                       'evidence_origin': 'operation-result', 'operations': {}}
            candidate['runtime_evidence'] = {'path': validation_path, 'sha256': '0'*64}
            fixtures._refresh_runtime(package, manifest, candidate, runtime)
            with self.assertRaises(StudioError):
                delivery.package_operation(root, {'directory': 'package', 'archive': 'legacy.zip'})
            runtime['contract_version'] = 'ios-icon-studio-candidate-runtime-evidence-1.1'
            runtime['operations']['png_optimization'] = {
                'operation': 'image.png-optimize.v1', 'status': 'succeeded', 'candidate_id': candidate['candidate_id'],
                'source_revision_id': candidate['source']['revision_id'], 'report': {'inline': report},
                'inputs': [{'path': source['path'], 'sha256': source['sha256']}],
                'outputs': [{'path': output['path'], 'sha256': output['sha256']}]}
            fixtures._refresh_runtime(package, manifest, candidate, runtime)
            delivery.package_operation(root, {'directory': 'package', 'archive': 'v11.zip'})
            self.assertEqual(delivery.verify_existing_archive_operation(root, {'archive': 'v11.zip'})['status'], 'succeeded')


class ReportBindingTests(unittest.TestCase):
    def test_minimal_report_shape_is_rejected_for_all_report_types(self):
        cases = [
            ('layer_audit', 'image.layer-audit.v1', 'ios-icon-studio-layer-audit-report-1.0', 'succeeded', {'id': 'layer-facts-and-consistency-audit', 'version': '1.0'}, 'diagnostic_outputs'),
            ('layer_extraction', 'image.layer-extract.v1', 'ios-icon-studio-layer-extraction-report-1.0', 'partial', {'id': 'known-fb-projection', 'version': '1.0.0'}, 'outputs'),
            ('region_repair', 'image.region-repair.v1', 'ios-icon-studio-region-repair-report-1.0', 'partial', {'id': 'region-repair-targeted-color-repair-constant', 'version': '1.0.0'}, 'artifacts'),
        ]
        for key, name, schema, status, algorithm, output_key in cases:
            with self.subTest(key=key):
                output_path = 'reports/output.png'
                report = {'operation': name, 'status': status, 'schema': schema, 'algorithm': algorithm,
                          'inputs': {'source': {'path': 'source.png', 'sha256': 'a'*64, 'bytes': 10}},
                          output_key: [{'path': output_path if key == 'region_repair' else 'output.png', 'sha256': 'b'*64, 'bytes': 11}]}
                if key == 'region_repair':
                    report['delivery_status'] = 'review-only-partial'
                files = {'source.png': {'candidate_id': 'c', 'role': 'source-original', 'sha256': 'a'*64, 'size_bytes': 10},
                         output_path: {'candidate_id': 'c', 'role': 'repair-output' if key == 'region_repair' else 'validation-record', 'sha256': 'b'*64, 'size_bytes': 11},
                         'reports/report.json': {'candidate_id': 'c', 'role': 'validation-record', 'sha256': 'c'*64}}
                op = {'operation': name, 'status': status, 'candidate_id': 'c', 'source_revision_id': 'r',
                      'report': {'path': 'reports/report.json', 'sha256': 'c'*64},
                      'inputs': [{'path': 'source.png', 'sha256': 'a'*64}],
                      'outputs': [{'path': output_path, 'sha256': 'b'*64}]}
                documents = {'reports/report.json': report}
                with self.assertRaises(StudioError):
                    validate_operation(key, op, 'c', 'r', files, documents, lambda p, limit: b'')
                report[output_key][0]['sha256'] = '0'*64
                with self.assertRaises(StudioError):
                    validate_operation(key, op, 'c', 'r', files, documents, lambda p, limit: b'')
                report[output_key][0]['sha256'] = 'b'*64
                report[output_key][0]['bytes'] = 12
                with self.assertRaises(StudioError):
                    validate_operation(key, op, 'c', 'r', files, documents, lambda p, limit: b'')
                report[output_key][0]['bytes'] = 11
                report['algorithm']['version'] = 'bad'
                with self.assertRaises(StudioError):
                    validate_operation(key, op, 'c', 'r', files, documents, lambda p, limit: b'')


if __name__ == '__main__':
    unittest.main()
