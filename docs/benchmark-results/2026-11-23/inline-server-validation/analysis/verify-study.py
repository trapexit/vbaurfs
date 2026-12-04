#!/usr/bin/env python3
"""Self-contained verification of the inline-server comparison bundle."""
import argparse
import csv
import hashlib
import importlib.util
import json
import re
import tarfile
from pathlib import Path


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def require(condition, message):
    if not condition:
        raise ValueError(message)


def json_value(value):
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def kv_file(path):
    result = {}
    for line in path.read_text().splitlines():
        for token in line.split():
            if '=' in token:
                key, value = token.split('=', 1)
                result[key] = value
    return result


def verify_source_archives(bundle, report):
    expected_client = 'ce0a694cfe6973153871b6bbf145f9217470433928e61be2d090ff627f99a02f'
    expected_servers = {
        'control': 'bad9c8ec76294c80b1ad5aa6c148c6d2ffd9d469eac2ab653b8004bbea6dd475',
        'inline': '605ffbd5deb8625a2343ea209e85cfd8fd780bab7c557159f69ab964f593a2f4',
    }
    trees = {}
    for kind in ('control', 'inline'):
        archive = bundle / 'full' / (kind + '-full') / 'provenance' / 'current-source.tar'
        assert sha256_file(archive) == report['provenance'][kind + '-full']['source_tar_sha256']
        files = {}
        with tarfile.open(archive, 'r') as stream:
            for member in stream.getmembers():
                if not member.isfile():
                    continue
                name = member.name
                if not (name.startswith('src/') or name.startswith('tests/') or
                        name.startswith('vendored/') or name == 'Makefile'):
                    continue
                if '/build/' in name or name.endswith('/build'):
                    continue
                data = stream.extractfile(member).read()
                files[name] = sha256(data)
        require(files['src/client.cpp'] == expected_client,
                'compiled client source: %s' % kind)
        require(files['src/server.cpp'] == expected_servers[kind],
                'compiled control source: %s' % kind)
        trees[kind] = files
    control, inline = trees['control'], trees['inline']
    require(control.keys() == inline.keys(),
            'compiled source file sets differ beyond named exclusions')
    differences = [name for name in control if control[name] != inline[name]]
    require(differences == ['src/server.cpp'], 'compiled-input delta: %r' % differences)
    for kind in ('control', 'inline'):
        text = (bundle / 'test-gates' / kind / 'final-gcc14-check.log').read_text()
        require('189 passed, 0 failed (189 total)' in text, 'unit gate: %s' % kind)
        require('SUMMARY: 21 ok, 2 gaps, 0 unverified' in text, 'POSIX gate: %s' % kind)
    return {'compiled_input_differences': differences,
            'compiled_source_manifest_size_per_archive': len(control),
            'control_differing_files': differences}


def verify_engagement(bundle):
    root = bundle / 'engagement' / 'raw'
    cfg = kv_file(root / 'config.txt')
    require(cfg['metrics'] == '1' and cfg['block_bytes'] == '16384' and
            cfg['iterations'] == '4096' and cfg['reps'] == '3', 'engagement configuration')
    require((root / 'cleanup-status.txt').read_text() == 'rc=0\ncleanup complete\n',
            'engagement cleanup')
    require((root / 'leftover-server.txt').stat().st_size == 0, 'engagement server cleanup')
    hashes = {}
    for line in (root / 'server-input-hashes.txt').read_text().splitlines():
        digest, name = line.split()
        if name.endswith('-server'):
            hashes[name] = digest
    require(set(hashes.values()) ==
            {'596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1'},
            'engagement server identity')
    expected_sha = kv_file(root / 'content-expectation.txt')['expected_sha256']
    for rep in range(1, 4):
        out = kv_file(root / ('append-vb-r%d.out' % rep))
        require(out['write_calls'] == '4096' and out['operation_bytes'] == '67108864',
                'engagement append call count: %d' % rep)
    rows = [json.loads(line) for line in (root / 'trials.jsonl').read_text().splitlines()]
    require(len(rows) == 12 and all(row['status'] == 'passed' and
                                    row['content_sha256'] == expected_sha for row in rows),
            'engagement payload verification')
    with (root / 'server-metrics.csv').open(newline='') as stream:
        records = list(csv.reader(stream))
    matches = [row for row in records if len(row) == 6 and row[0] == 'counter' and
               row[1] == 'server.frontend.inline_requests']
    require(len(matches) == 1, 'inline engagement counter')
    row = matches[0]
    require(row[2] == '1' and row[3] == row[4] == row[5], 'inline counter fields')
    count = int(row[3])
    require(count == 128 + 3 * 4096, 'engagement count: %d' % count)
    return {'schema': 1, 'metrics_enabled': True,
            'block_bytes': 16384, 'measured_appends': 12288,
            'warmup_appends': 128, 'expected_write_calls': 128 + 3 * 4096,
            'inline_executions': count,
            'counter_row': row, 'server_content_hashes_verified': len(rows),
            'server_sha256': next(iter(hashes.values())),
            'scope': 'Engagement evidence for the 16 KiB append probe only; not for every full-matrix workload'}


def verify_build_logs(bundle):
    digests = {}
    counts = {}
    for kind, tree in (('control', 'control-final'), ('inline', 'candidate-inline')):
        path = bundle / 'test-gates' / kind / 'final-gcc14-build.log'
        entries = []
        for line in path.read_text().splitlines():
            if line.startswith('make[1]: Entering directory ') or line.startswith('make[1]: Leaving directory '):
                continue
            entries.append(line.replace('/%s/' % tree, '/<SOURCE-TREE>/'))
        encoded = ('\n'.join(sorted(entries)) + '\n').encode('ascii')
        require(len(entries) >= 30, 'incomplete build log: %s' % kind)
        digests[kind] = hashlib.sha256(encoded).hexdigest()
        counts[kind] = len(entries)
    require(digests['control'] == digests['inline'],
            'normalized build commands differ: %r' % digests)
    return {'schema': 1, 'normalization': 'Control-final and candidate-inline clone labels normalized to SOURCE-TREE; make enter/leave paths excluded; command lines sorted for parallel scheduling',
            'minimum_command_lines': 30, 'command_line_count': counts,
            'normalised_command_sha256': digests, 'commands_match': True}


def verify_ascii(bundle):
    targets = [bundle / 'README.md'] + list((bundle / 'analysis').glob('*.md'))
    targets += list((bundle / 'harness').glob('*.py'))
    for path in targets:
        require(all(byte < 128 for byte in path.read_bytes()), 'non-ASCII report/tool: %s' % path)


def require_negative_rejection(bundle, append, fixture, fragments):
    negative = bundle / 'construction' / fixture
    tag = (negative / 'negative-batch-id.txt').read_text().strip()
    try:
        append.validate(negative, tag, 'negative-batch-id.txt', None)
    except ValueError as error:
        error_text = str(error)
        require(all(fragment in error_text for fragment in fragments),
                '%s failed for the wrong reason: %s' % (fixture, error_text))
        return {'fixture': fixture, 'rejected': True, 'error': error_text}
    raise AssertionError('verifier accepted negative fixture: %s' % fixture)


def negative_control_summary(bundle, append):
    mislabeled = require_negative_rejection(
        bundle, append, 'negative-control-mislabeled-16k', ('32768', '16384'))
    mislabeled.update({
        'mutation': 'One preserved valid control-r1 case copied into the control-r2 position, with case labels changed but measurement payloads retained',
        'expected_block_bytes': 32768, 'actual_block_bytes': 16384})
    duplicated = require_negative_rejection(
        bundle, append, 'negative-control-duplicate-repetition',
        ('arm/repetition coverage', "'ssh377'", '2'))
    duplicate_rows = [
        [json.loads(line) for line in trial.read_text().splitlines() if line.strip()]
        for trial in (bundle / 'construction' / 'negative-control-duplicate-repetition').glob('ab-*/*/trials.jsonl')]
    require([len(rows) for rows in duplicate_rows] == [12],
            'duplicate-repetition fixture no longer has one twelve-row trial file')
    pairs = [(row['arm'], row['rep']) for rows in duplicate_rows for row in rows]
    require(pairs.count(('ssh377', 1)) == 2 and ('ssh377', 2) not in pairs,
            'duplicate-repetition fixture lost its specific defect')
    duplicated.update({
        'mutation': 'The second ssh377 repetition row was replaced by the first, retaining twelve rows but omitting one required pair',
        'row_count': 12, 'duplicate_repetition': ['ssh377', 1],
        'missing_repetition': ['ssh377', 2]})
    return {'schema': 2, 'fixtures': [mislabeled, duplicated]}


def write_summaries(bundle, frozen, append):
    source_report = verify_source_archives(bundle, frozen)
    engagement = verify_engagement(bundle)
    build = verify_build_logs(bundle)
    reports = {'engagement-summary.json': engagement,
               'source-input-identity.json': source_report,
               'build-command-identity.json': build,
               'negative-control.json': negative_control_summary(bundle, append)}
    for name, report in reports.items():
        (bundle / 'analysis' / name).write_text(
            json.dumps(report, indent=2, sort_keys=True) + '\n')
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', required=True, type=Path)
    parser.add_argument('--manifest', default='SHA256SUMS')
    parser.add_argument('--summaries-only', action='store_true',
                        help='derive only the four summary metadata files; this is not bundle acceptance')
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    if args.summaries_only:
        frozen = json.loads((bundle / 'analysis' / 'full-comparison.json').read_text())
        append = load(bundle / 'harness' / 'analyze-append-abba.py', 'append_summary_generation')
        write_summaries(bundle, frozen, append)
        print('Generated four metadata summaries; full bundle verification was NOT run.')
        return
    append = load(bundle / 'harness' / 'analyze-append-abba.py', 'append_validation')
    tag = (bundle / 'append' / 'batch-complete.txt').read_text().strip()
    report = append.validate(bundle / 'append', tag, 'batch-complete.txt',
                             bundle / 'append' / 'controller.log')
    expected = json.loads((bundle / 'analysis' / 'append-summary.json').read_text())
    require(json_value(report) == expected, 'append report differs from frozen summary')
    full = load(bundle / 'harness' / 'analyze-full.py', 'full_validation')
    comparison = load(bundle / 'harness' / 'reference-compare-full-results.py', 'compare_validation')
    verifier = load(bundle / 'harness' / 'reference-verify.py', 'reference_validation')
    frozen = json.loads((bundle / 'analysis' / 'full-comparison.json').read_text())
    computed, markdown = full.build_comparison(bundle, comparison, verifier)
    require(json_value(computed) == frozen, 'complete full comparison differs from frozen report')
    require(markdown.encode('ascii') == (bundle / 'analysis' / 'full-comparison.md').read_bytes(),
            'rendered full-matrix Markdown differs from complete recomputation')
    summary_names = ('engagement-summary.json', 'source-input-identity.json',
                     'build-command-identity.json', 'negative-control.json')
    frozen_summaries = {name: json.loads((bundle / 'analysis' / name).read_text())
                        for name in summary_names}
    summaries = write_summaries(bundle, frozen, append)
    for name, summary in summaries.items():
        require(json_value(summary) == frozen_summaries[name],
                'derived summary differs from frozen record: %s' % name)
    engagement = summaries['engagement-summary.json']
    verify_ascii(bundle)
    require(not any(path.is_symlink() for path in bundle.rglob('*')), 'symlink in evidence bundle')
    forbidden = re.compile(r'(^token$|\.(pem|key|p12|pfx)$|^id_rsa|^id_ed25519|^\.env$)', re.I)
    content_patterns = [re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----'),
                        re.compile(rb'\bAKIA[0-9A-Z]{16}\b'),
                        re.compile(rb'\bgh[pousr]_[A-Za-z0-9_]{20,}\b'),
                        re.compile(rb'Bearer\s+[A-Za-z0-9._~+/=-]{16,}')]
    files = [path for path in bundle.rglob('*') if path.is_file()]
    for path in files:
        require(not forbidden.search(path.name), 'credential-shaped name: %s' % path)
        data = path.read_bytes()
        require(not any(pattern.search(data) for pattern in content_patterns),
                'credential-shaped content: %s' % path)
    manifest = bundle / args.manifest
    require(manifest.is_file(), 'manifest absent: %s' % manifest)
    expected_files = {str(path.relative_to(bundle)) for path in files if path != manifest}
    observed_files = set()
    for line in manifest.read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        require(re.fullmatch(r'[0-9a-f]{64}', digest) is not None, 'bad manifest digest')
        name = name.lstrip('*').removeprefix('./')
        require(name not in observed_files, 'duplicate manifest path: %s' % name)
        observed_files.add(name)
        require(name in expected_files, 'unexpected manifest path: %s' % name)
        require(sha256_file(bundle / name) == digest, 'manifest digest: %s' % name)
    require(observed_files == expected_files, 'manifest does not cover every bundled file')
    print('PASS append: 96 trials, exact binary bindings, actual block sizes, whole-call payload sizes, ABBA order and content hashes')
    print('PASS full: complete reports/Markdown and source/binary provenance recomputed for both legs')
    print('PASS source: only server.cpp differs across the compiled source/input file sets; shared client and release flags match')
    print('PASS engagement: %d appends = %d inline executions' %
          (engagement['expected_write_calls'], engagement['inline_executions']))
    print('PASS gates: both 189 unit-test and 21-OK/two-known-gap POSIX summaries')
    print('PASS packaging: %d files, no symlinks, credential scan, and complete checksum manifest' % len(expected_files))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, AssertionError, OSError, KeyError, json.JSONDecodeError) as error:
        raise SystemExit('FAIL: %s' % error)
