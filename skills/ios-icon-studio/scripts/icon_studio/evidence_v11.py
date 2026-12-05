"""Candidate-scoped B4 operation evidence checks for delivery 1.1."""
from __future__ import annotations

from pathlib import PurePosixPath

from .png import _read_chunks, decode_png
from .safeio import StudioError, portable_relative, sha256_bytes

OPERATIONS = {
    'layer_audit': 'image.layer-audit.v1',
    'layer_extraction': 'image.layer-extract.v1',
    'region_repair': 'image.region-repair.v1',
    'png_optimization': 'image.png-optimize.v1',
}


def validate_operation(key, operation, candidate_id, revision_id, files, documents, read_member, image_facts=None):
    def invalid(message):
        raise StudioError('operation-evidence-invalid', message)

    if image_facts is None:
        image_facts = {}

    if key not in OPERATIONS or not isinstance(operation, dict):
        invalid('Unrecognized B4 operation evidence')
    required = {'operation', 'status', 'candidate_id', 'source_revision_id', 'report', 'inputs', 'outputs'}
    if not isinstance(operation.get('status'), str):
        invalid('B4 operation status is invalid')
    failed = operation.get('status') in {'failed', 'unavailable', 'not-attempted'}
    if set(operation) != (required | {'reason'} if failed else required) or operation.get('operation') != OPERATIONS[key] or operation.get('candidate_id') != candidate_id or operation.get('source_revision_id') != revision_id:
        invalid('B4 operation identity or shape is invalid')
    if operation['status'] not in {'succeeded', 'partial', 'failed', 'unavailable', 'not-attempted'}:
        invalid('B4 operation status is invalid')

    def ref(value, roles=None):
        if not isinstance(value, dict) or set(value) != {'path', 'sha256'}:
            invalid('B4 artifact reference must name path and SHA-256')
        path = value['path']
        try:
            portable_relative(path)
        except StudioError:
            invalid('Unsafe B4 artifact path')
        record = files.get(path)
        if not isinstance(record, dict) or record.get('candidate_id') != candidate_id or record.get('sha256') != value['sha256'] or (roles is not None and record.get('role') not in roles):
            invalid('B4 artifact owner, hash or role does not match')
        return path

    if failed:
        if operation['report'] is not None or operation['outputs'] != [] or not isinstance(operation['inputs'], list) or not isinstance(operation['reason'], str) or not operation['reason'].strip():
            invalid('Unsuccessful B4 operation must explain its status and have no published outputs or success report')
        paths = [ref(item) for item in operation['inputs']]
        if len(paths) != len(set(paths)):
            invalid('Duplicate unsuccessful B4 operation input')
        return True

    report_ref = operation['report']
    if isinstance(report_ref, dict) and set(report_ref) == {'inline'}:
        report_path = None
        report = report_ref['inline']
    else:
        report_path = ref(report_ref, {'validation-record'})
        report = documents.get(report_path)
    if not isinstance(report, dict) or report.get('operation') != OPERATIONS[key] or report.get('status') != operation['status']:
        invalid('B4 operation and report identity or status differ')
    refs = {}
    for field in ('inputs', 'outputs'):
        array = operation[field]
        if not isinstance(array, list) or not array:
            invalid('B4 operation must bind nonempty input and output lists')
        paths = [ref(item) for item in array]
        if len(paths) != len(set(paths)):
            invalid('Duplicate B4 artifact reference')
        refs[field] = {item['path']: item['sha256'] for item in array}
    if set(refs['inputs']) & set(refs['outputs']):
        invalid('B4 input and output paths overlap')

    if key in {'layer_audit', 'layer_extraction', 'region_repair'}:
        expected_schemas = {'layer_audit': 'ios-icon-studio-layer-audit-report-1.0',
                            'layer_extraction': 'ios-icon-studio-layer-extraction-report-1.0',
                            'region_repair': 'ios-icon-studio-region-repair-report-1.0'}
        if report.get('schema') != expected_schemas[key]:
            invalid('B4 report schema is invalid')
        required_report_fields = {
            'layer_audit': {
                'schema', 'operation', 'status', 'algorithm', 'canvas',
                'compositing_space', 'space_authority', 'inputs', 'color_metadata', 'layer_facts',
                'objects', 'source_comparison', 'opaque_union_seams', 'protected_regions', 'ownership_mismatch_pixels',
                'semantic_assessment', 'diagnostic_outputs', 'resource_bounds', 'runtime', 'limitations',
            },
            'layer_extraction': {
                'schema', 'operation', 'status', 'delivery_state', 'algorithm',
                'object', 'registration', 'numeric_space', 'space_authority', 'native_depth',
                'method', 'parameters', 'object_map_scope', 'inputs', 'outputs',
                'counts', 'reason_counts', 'reason_codes', 'provenance_codes', 'applicability_encoding',
                'uncertainty_encoding', 'alpha_interval_encoding', 'uncertainty_summary', 'resource_bounds', 'native_compile',
                'owner_visual_acceptance', 'limitations', 'runtime',
            },
            'region_repair': {
                'schema', 'operation', 'status', 'delivery_status', 'numeric_space',
                'authority', 'target', 'constraints', 'inputs', 'algorithm',
                'counts', 'protection', 'transmission', 'source_error', 'exposure',
                'visibility', 'reason_map', 'provenance', 'resources', 'artifacts',
                'limitations', 'native_compile', 'owner_visual_acceptance',
            },
        }[key]
        if not required_report_fields.issubset(report):
            invalid('B4 report omits mandatory operation fields')
        required_outputs = {
            'layer_audit': {'reference-composite.png', 'ownership-mismatch.png', 'reference-difference.png', 'seam-transmission.png'},
            'layer_extraction': {'alpha-interval.png', 'alpha-provenance.png', 'applicability.png', 'color-provenance.png', 'layer.png', 'reason.png', 'uncertainty.png'},
            'region_repair': {'after-composite.png', 'alpha-interval.png', 'alpha-provenance.png', 'applicability.png', 'before-composite.png',
                              'changed-pixels.png', 'color-provenance.png', 'exposure.png', 'layer-set.json', 'layer.png',
                              'provenance-only-changes.png', 'repair-reason.png', 'source-error-after.png', 'source-error-authorized-increases.png',
                              'source-error-authorized-mask.png', 'source-error-before.png', 'source-error-comparable.png',
                              'source-error-newly-visible.png', 'uncertainty.png', 'upper-transmission-after.png', 'upper-transmission-before.png'},
        }[key]
        algorithm = report.get('algorithm')
        if not isinstance(algorithm, dict):
            invalid('B4 report algorithm is missing')
        identity = (algorithm.get('id'), algorithm.get('version'))
        allowed = {
            'layer_audit': {('layer-facts-and-consistency-audit', '1.0')},
            'layer_extraction': {('known-fb-projection', '1.0.0'), ('supplied-alpha', '1.0.0'), ('local-trusted-projection', '1.1.0')},
            'region_repair': {(f'region-repair-{kind}-{fill}', '1.0.0') for kind in ('opaque-underlap', 'hidden-region-extension', 'targeted-color-repair') for fill in ('constant', 'affine', 'harmonic')},
        }
        if any(not isinstance(value, str) for value in identity) or identity not in allowed[key]:
            invalid('B4 report algorithm or version is unsupported')
        input_records = report.get('inputs')
        if isinstance(input_records, dict):
            input_records = list(input_records.values())
        if not isinstance(input_records, list):
            invalid('B4 report input inventory is invalid')
        reported_inputs = {}
        for item in input_records:
            if (not isinstance(item, dict) or not isinstance(item.get('path'), str)
                    or item['path'] in reported_inputs or item['path'] not in refs['inputs']
                    or refs['inputs'][item['path']] != item.get('sha256')):
                invalid('B4 report input does not match candidate-scoped operation input')
            if 'bytes' in item and (type(item['bytes']) is not int or item['bytes'] != files[item['path']].get('size_bytes')):
                invalid('B4 report input byte count does not match its artifact')
            reported_inputs[item['path']] = item['sha256']
        if reported_inputs != refs['inputs']:
            invalid('B4 operation input list differs from its report')
        inventory_key = {'layer_audit': 'diagnostic_outputs', 'layer_extraction': 'outputs', 'region_repair': 'artifacts'}[key]
        inventory = report.get(inventory_key)
        if not isinstance(inventory, list):
            invalid('B4 report output inventory is invalid')
        reported = {}
        for item in inventory:
            if not isinstance(item, dict) or not isinstance(item.get('path'), str):
                invalid('B4 output inventory entry is invalid')
            if key != 'region_repair' and report_path is None:
                invalid('Relative report output names require a packaged report path')
            path = item['path'] if key == 'region_repair' else str(PurePosixPath(report_path).parent / item['path'])
            if path in reported or refs['outputs'].get(path) != item.get('sha256'):
                invalid('B4 report output does not match candidate-scoped operation output')
            if 'bytes' in item and (type(item['bytes']) is not int or item['bytes'] != files[path].get('size_bytes')):
                invalid('B4 report output byte count does not match its artifact')
            reported[path] = item['sha256']
        if reported != refs['outputs']:
            invalid('B4 operation output list differs from its report')
        actual_names = {PurePosixPath(path).name for path in reported}
        if key == 'layer_audit' and report['compositing_space'] == 'unknown' and report['status'] == 'partial':
            required_outputs -= {'reference-composite.png', 'reference-difference.png'}
        if not required_outputs.issubset(actual_names) or len(actual_names) != len(reported):
            invalid('B4 report omits mandatory semantic artifacts')
        if any('bytes' not in item for item in inventory):
            invalid('B4 report output inventory omits byte counts')
        if key != 'layer_audit' and any('bytes' not in item for item in input_records):
            invalid('B4 report input inventory omits byte counts')
        permitted_roles = {'validation-record', 'repair-output'} if key == 'region_repair' else {'validation-record'}
        if any(files[path].get('role') not in permitted_roles for path in refs['outputs']):
            invalid('B4 report output has the wrong candidate artifact role')
        if key == 'region_repair' and not any(files[path].get('role') == 'repair-output' for path in refs['outputs']):
            invalid('Repair evidence lacks its repair-output artifact')
        if key == 'region_repair' and report.get('delivery_status') != 'review-only-partial':
            invalid('Repair output must remain review-only')
        if key == 'layer_audit':
            known = report['compositing_space'] in ('encoded', 'linear-srgb')
            assessment = report['semantic_assessment']
            comparison = report['source_comparison']
            if (not isinstance(report['inputs'], dict)
                    or report['status'] != ('succeeded' if known else 'partial')
                    or report['compositing_space'] not in ('unknown', 'encoded', 'linear-srgb')
                    or not isinstance(assessment, dict) or not isinstance(comparison, dict)
                    or assessment.get('status') != 'not-an-acceptance-decision'
                    or assessment.get('owner_visual_acceptance') != 'not-evaluated'
                    or assessment.get('native_assembly_or_compile_gate') != 'not-evaluated'
                    or comparison.get('status') != ('measured' if known else 'skipped')
                    or set(report['inputs']) != {'object_map', 'layer_set', 'source'}):
                invalid('Audit report contains contradictory scope or acceptance declarations')
        if key == 'layer_extraction':
            state = 'engineering-derived-not-accepted' if report['status'] == 'succeeded' else 'review-only-partial'
            if (report['delivery_state'] != state or report['method'] != identity[0]
                    or report['native_depth'] not in (8, 16)
                    or report['native_compile'] != 'not-run' or report['owner_visual_acceptance'] != 'not-evaluated'
                    or not isinstance(report['inputs'], dict)
                    or not {'object_map', 'spec', 'source', 'trimap'}.issubset(report['inputs'])):
                invalid('Extraction report contains contradictory scope or status declarations')
            for declaration, filename in (('applicability_encoding', 'applicability.png'),
                                          ('uncertainty_encoding', 'uncertainty.png'),
                                          ('alpha_interval_encoding', 'alpha-interval.png')):
                if not isinstance(report[declaration], dict) or report[declaration].get('file') != filename:
                    invalid('Extraction report has an invalid semantic map reference')
        if key == 'region_repair':
            from .repair import _validate_report
            try:
                _validate_report(report)
            except (StudioError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
                invalid('Repair report violates its status, protection, provenance or geometry contract')
            parameters = report['algorithm']['parameters']
            if identity[0] != "region-repair-" + str(parameters['operation_kind']) + "-" + str(parameters['fill_method']):
                invalid('Repair algorithm contradicts its declared operation and fill')
            if parameters['operation_kind'] == 'opaque-underlap' and not {
                    'opaque-union-transmission-before.png', 'opaque-union-transmission-after.png'} <= actual_names:
                invalid('Underlap report omits mandatory transmission maps')
            if report['reason_map']['artifact'] != 'repair-reason.png':
                invalid('Repair reason map reference is incorrect')
            if any(type(value) is not int for value in report['protection'].values()):
                invalid('Repair protection counts must be integers')
            for path in reported:
                if report_path is None or PurePosixPath(path).parent != PurePosixPath(report_path).parent:
                    invalid('Repair artifact is outside the report output directory')
                expected_role = 'repair-output' if PurePosixPath(path).name == 'layer.png' else 'validation-record'
                if files[path].get('role') != expected_role:
                    invalid('Repair artifact has the wrong role')
        if key in {'layer_audit', 'layer_extraction', 'region_repair'}:
            from .layer_ops import MAX_CANVAS, MAX_PIXELS
            registration_report = report.get('registration')
            geometry = (report['canvas'] if key == 'layer_audit' else
                        registration_report.get('canvas') if key == 'layer_extraction' and isinstance(registration_report, dict) else
                        report['target'] if key == 'region_repair' else None)
            if not isinstance(geometry, dict):
                invalid('Operation geometry is missing')
            width, height = geometry.get('width'), geometry.get('height')
            if (type(width) is not int or type(height) is not int or not 1 <= width <= MAX_CANVAS
                    or not 1 <= height <= MAX_CANVAS or width * height > MAX_PIXELS):
                invalid('Operation geometry is outside supported bounds')
            input_docs = [documents.get(path) for path in refs['inputs']]
            object_maps = [doc for doc in input_docs if isinstance(doc, dict) and doc.get('schema') == 'ios-icon-studio-object-map-1.0']
            layer_sets = [doc for doc in input_docs if isinstance(doc, dict) and doc.get('schema') == 'ios-icon-studio-layer-set-1.0']
            if not object_maps or (key in {'layer_audit', 'region_repair'} and not layer_sets):
                invalid('Operation lacks its authoritative registration documents')
            audit_layer_depth = None
            if key == 'layer_audit':
                if len(layer_sets) != 1 or not isinstance(layer_sets[0].get('layers'), list) or not layer_sets[0]['layers']:
                    invalid('Audit layer set has no authoritative layer inventory')
                layer_depths = set()
                for layer in layer_sets[0]['layers']:
                    source = layer.get('source') if isinstance(layer, dict) else None
                    if not isinstance(source, dict) or not isinstance(source.get('path'), str) or not isinstance(source.get('sha256'), str):
                        invalid('Audit layer source reference is invalid')
                    source_file = files.get(source['path'])
                    source_facts = image_facts.get(source['path'])
                    if (not isinstance(source_file, dict) or source_file.get('candidate_id') != candidate_id
                            or source_file.get('sha256') != source['sha256'] or not isinstance(source_facts, dict)):
                        invalid('Audit layer source does not resolve to a validated packaged PNG')
                    if source_facts.get('bit_depth') not in (8, 16) or source_facts.get('color_type') not in (2, 6):
                        invalid('Audit layer source has an unsupported native format')
                    layer_depths.add(source_facts['bit_depth'])
                if len(layer_depths) != 1:
                    invalid('Audit layers do not share one native sample depth')
                audit_layer_depth = next(iter(layer_depths))
            if key in {'layer_audit', 'layer_extraction'}:
                declared_source = report['inputs']['source']
                if any(not isinstance(doc.get('source'), dict) or
                       any(doc['source'].get(field) != declared_source.get(field) for field in ('path', 'sha256'))
                       for doc in object_maps):
                    invalid('Operation source contradicts its object-map registration')
            for document in input_docs:
                if isinstance(document, dict) and document.get('schema') in {'ios-icon-studio-object-map-1.0', 'ios-icon-studio-layer-set-1.0'}:
                    if document.get('canvas') != {'width': width, 'height': height}:
                        invalid('Operation geometry contradicts input registration')
                    if key in {'layer_extraction', 'region_repair'} and document.get('schema') == 'ios-icon-studio-object-map-1.0':
                        registration = document.get('registration', {})
                        source = document.get('source', {})
                        facts = image_facts.get(source.get('path'), {}) if isinstance(source, dict) else {}
                        if (not isinstance(registration, dict) or registration.get('dx') != 0 or registration.get('dy') != 0
                                or not isinstance(source, dict) or refs['inputs'].get(source.get('path')) != source.get('sha256')
                                or (facts.get('width'), facts.get('height')) != (width, height)):
                            invalid('Operation source geometry contradicts registration')
            depth = report.get('native_depth') if key == 'layer_extraction' else report['target'].get('depth') if key == 'region_repair' else None
            target_format = None
            if key == 'region_repair':
                entries = [layer for doc in layer_sets for layer in doc.get('layers', []) if isinstance(layer, dict) and layer.get('id') == report['target']['layer_id']]
                if len(entries) != 1 or not isinstance(entries[0].get('source'), dict):
                    invalid('Repair target layer is missing from the input layer set')
                target_source = entries[0]['source']
                if refs['inputs'].get(target_source.get('path')) != target_source.get('sha256'):
                    invalid('Repair target layer does not bind an operation input')
                target_facts = image_facts.get(target_source.get('path'), {})
                target_format = (target_facts.get('bit_depth'), target_facts.get('color_type'))
                if target_format[0] != depth or target_format[1] not in (2, 6) or (target_facts.get('width'), target_facts.get('height')) != (width, height):
                    invalid('Repair target input format or geometry contradicts its report')
            if key == 'layer_extraction' and report.get('registration') != {'kind': 'identity-1-to-1', 'dx': 0, 'dy': 0, 'canvas': {'width': width, 'height': height}}:
                invalid('Extraction registration is invalid')
            if key == 'layer_extraction':
                source = report['inputs']['source']
                facts = image_facts.get(source['path'], {})
                if (facts.get('width'), facts.get('height'), facts.get('bit_depth')) != (width, height, depth):
                    invalid('Extraction source geometry or depth contradicts its report')
            for path in reported:
                if not path.lower().endswith('.png'):
                    continue
                facts = image_facts.get(path, {})
                if (facts.get('width'), facts.get('height')) != (width, height):
                    invalid('Operation artifact geometry contradicts its report')
                name = PurePosixPath(path).name
                expected = None
                if key == 'layer_audit':
                    if name == 'reference-composite.png':
                        if facts.get('color_type') != 6 or facts.get('bit_depth') != audit_layer_depth:
                            invalid('Audit composite format contradicts its contract')
                    else:
                        expected = (8, 2)
                elif key == 'layer_extraction':
                    expected = (depth, 6) if name == 'layer.png' else (depth if name == 'alpha-interval.png' else 8, 2)
                elif key == 'region_repair':
                    if name == 'layer.png':
                        expected = target_format
                    elif name in {'before-composite.png', 'after-composite.png', 'source-error-before.png', 'source-error-after.png'}:
                        expected = (depth, 6)
                    elif name != 'layer.png':
                        expected = (depth if name == 'alpha-interval.png' or 'transmission-' in name else 8, 2)
                if expected is not None and (facts.get('bit_depth'), facts.get('color_type')) != expected:
                    invalid('Operation artifact format contradicts its contract')
    else:
        if operation['status'] != 'succeeded' or len(refs['inputs']) != 1 or len(refs['outputs']) != 1:
            invalid('Optimizer evidence needs one successful input and output')
        input_path, input_hash = next(iter(refs['inputs'].items()))
        output_path, output_hash = next(iter(refs['outputs'].items()))
        if files[output_path].get('role') != 'optimized-output':
            invalid('Optimizer output has the wrong role')
        if not isinstance(report.get('algorithm'), dict) or report.get('input_sha256') != input_hash or report.get('output_sha256') != output_hash or report['algorithm'].get('id') != 'png-filter-zlib-l1' or report['algorithm'].get('version') != '1.0.0':
            invalid('Optimizer report does not bind the exact algorithm and files')
        source = read_member(input_path, 64 * 1024 * 1024)
        output = read_member(output_path, 64 * 1024 * 1024)
        a, sa = decode_png(source, allow_optional_plte=True)
        b, sb = decode_png(output, allow_optional_plte=True)
        ac, _ = _read_chunks(source)
        bc, _ = _read_chunks(output)
        if any(not isinstance(report.get(field), str) or not report[field].strip() for field in ('zlib_build', 'zlib_runtime')):
            invalid('Optimizer report lacks recorded zlib versions')
        hdr_metadata = {name.decode('ascii'): sha256_bytes(payload) for name, payload in ac if name in {b'mDCV', b'cLLI'}}
        if report.get('hdr_metadata') != hdr_metadata:
            invalid('Optimizer HDR metadata summary differs from preserved chunks')
        if sa != sb or any(a[k] != b[k] for k in ('width', 'height', 'bit_depth', 'color_type')):
            invalid('Optimizer output differs in decoded samples or IHDR')
        if [(n, p) for n, p in ac if n != b'IDAT'] != [(n, p) for n, p in bc if n != b'IDAT']:
            invalid('Optimizer output changes preserved ancillary chunk payloads or order')
        if sha256_bytes(source) != input_hash or sha256_bytes(output) != output_hash or report.get('input_bytes') != len(source) or report.get('output_bytes') != len(output) or report.get('samples_sha256') != sha256_bytes(sa):
            invalid('Optimizer report sizes, hashes or decoded samples do not match actual bytes')
        algorithm = report.get('algorithm')
        expected_algorithm = {'id': 'png-filter-zlib-l1', 'version': '1.0.0', 'filter_policies': ['0', '1', '2', '3', '4', 'minimum-signed-sum'], 'zlib_level': 9, 'zlib_strategy': 'default', 'zlib_mem_level': 8, 'zlib_window_bits': 15}
        sizes = report.get('candidate_sizes')
        if algorithm != expected_algorithm or not isinstance(sizes, list) or len(sizes) != 6 or any(type(size) is not int or size < 0 for size in sizes):
            invalid('Optimizer candidate schedule is invalid')
        def inventory(records):
            first_idat = next(index for index, (name, _) in enumerate(records) if name == b'IDAT')
            return [{'type': name.decode('ascii'), 'bytes': len(payload), 'sha256': sha256_bytes(payload),
                     'position': 'before-IDAT' if index < first_idat else 'IDAT' if name == b'IDAT' else 'after-IDAT'}
                    for index, (name, payload) in enumerate(records)]
        if report.get('chunk_inventory') != inventory(ac):
            invalid('Optimizer report input chunk placement does not match the source')
        if report.get('output_chunk_inventory') != inventory(bc):
            invalid('Optimizer report output chunk placement does not match the output')
        if [(item['type'], item['position']) for item in report['chunk_inventory'] if item['type'] != 'IDAT'] != [(item['type'], item['position']) for item in report['output_chunk_inventory'] if item['type'] != 'IDAT']:
            invalid('Optimizer report changes ancillary chunk placement')
        expected_winner = str(sizes.index(min(sizes))) if min(sizes) < len(source) else 'original'
        if report.get('winning_policy') != expected_winner or len(output) != min(len(source), *sizes):
            invalid('Optimizer result is not the reported smallest candidate')
        if report.get('disposition') != ('no-gain' if source == output else 'optimized'):
            invalid('Optimizer disposition contradicts actual bytes')
        if len(output) > len(source) or (len(output) == len(source) and source != output):
            invalid('Optimizer output violates no-gain byte identity')
    return True
