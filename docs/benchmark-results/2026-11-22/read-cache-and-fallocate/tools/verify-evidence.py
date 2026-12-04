#!/usr/bin/env python3
"""Read-only consistency and reproducibility checks for this evidence bundle."""
import csv
import hashlib
import json
import math
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile

MIB = 1024 * 1024
EXPECTED_CLIENT = 'd08c2b3682d47c891d9b0b80fb03c245e4dda1922de0faa568d7b4e7b048376a'
EXPECTED_SERVER = 'a6c76d127a30764c054a9cb1de8018dabdfd6fd419ebe85a7a7f63ad204dead0'
EXPECTED_CLIENT_SOURCE = 'f0710bd7691e6971d70955dee1002d4ee4e7689917a2a5bbb5d5e744f4927999'

def failure(message):
    raise AssertionError(message)

def close(actual, expected, label):
    if not math.isclose(actual, expected, rel_tol=1e-9, abs_tol=1e-10):
        failure((label, actual, expected))

def sha_file(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(MIB), b''):
            digest.update(block)
    return digest.hexdigest()

def load_manifest(root):
    entries = {}
    for line in (root / 'SHA256SUMS').read_text().splitlines():
        if not line:
            continue
        digest, separator, name = line.partition('  ')
        if separator != '  ' or len(digest) != 64:
            failure('malformed SHA256SUMS row')
        if name in entries:
            failure('duplicate SHA256SUMS path')
        entries[name] = digest
    actual = {p.relative_to(root).as_posix(): p for p in root.rglob('*') if not p.is_dir()}
    for relative, path in actual.items():
        if path.is_symlink() or not path.is_file():
            failure(('non-regular package member', relative))
    expected_names = set(entries) | {'SHA256SUMS'}
    if set(actual) != expected_names:
        failure({'missing': sorted(set(entries) - set(actual)),
                 'extra_or_unmanifested': sorted(set(actual) - set(entries))})
    for relative, expected in entries.items():
        if sha_file(actual[relative]) != expected:
            failure(('SHA256 mismatch', relative))
    return len(entries)

def verify_read(root):
    read = root / 'read-pair'
    identities = json.loads((read / 'provenance' / 'sha256.json').read_text())
    for role in ('baseline', 'candidate', 'placebo'):
        assert identities[role] == EXPECTED_CLIENT
    for role in ('baseline', 'candidate'):
        assert identities[role + '-source:src/client.cpp'] == EXPECTED_CLIENT_SOURCE
    assert identities['server'] == EXPECTED_SERVER
    configs = {}
    for role in ('baseline', 'candidate', 'placebo'):
        configs[role] = json.loads((read / 'configs' / (role + '-effective.json')).read_text())
    assert configs['baseline']['direct-read'] == '1'
    assert configs['candidate']['direct-read'] == 'false'
    assert configs['placebo']['direct-read'] == '1'
    candidate_only = dict(configs['candidate'])
    candidate_only['direct-read'] = '1'
    assert candidate_only == configs['baseline']
    assert configs['placebo'] == configs['baseline']

    template = hashlib.sha256()
    block = bytes(range(256)) * 4096
    for _ in range(1024):
        template.update(block)
    template_sha = template.hexdigest()
    records = {}
    fio_files = sorted((read / 'receipts' / 'trials').glob('*.fio.json'))
    assert len(fio_files) == 39
    for path in fio_files:
        report = json.loads(path.read_text())
        assert report['jobs'][0]['error'] == 0
        record = json.loads(path.with_name(path.name[:-len('.fio.json')] + '.json').read_text())
        assert record['status'] == 'completed' and record['returncode'] == 0
        assert record['binary_sha256'] == EXPECTED_CLIENT
        assert record['effective_direct_read'] == ('1' if record['role'] in {'baseline','placebo'} else '0')
        assert record['read_io_bytes'] == 1073741824
        assert record['read_total_ios'] == 1024
        assert record['final_size'] == 1073741824
        assert record['final_sha256'] == record['mounted_source_sha256'] == template_sha
        assert record['source_template_sha256_after'] == template_sha
        assert record['initial_sha256'] == template_sha
        assert record['mounted_source_payload_verified'] is True
        assert record['read_source_unchanged'] is True
        assert record['client_cleanup_complete'] is True
        wrapper = record['end_epoch_ns'] - record['start_epoch_ns']
        assert wrapper == record['wrapper_interval_ns'] > 0
        close(record['performance_value'], record['read_io_bytes'] * 1e9 / wrapper, str(path))
        if record['warmup']:
            assert report['jobs'][0]['read']['io_bytes'] == record['read_io_bytes']
            assert record['fio_internal_performance_value'] == report['jobs'][0]['read']['bw_bytes']
            continue
        keyed = (record['pair_kind'], record['repetition'])
        assert record['pair_kind'] in {'candidate', 'placebo'}
        by_role = records.setdefault(keyed, {})
        assert record['role'] not in by_role
        record['fio_read_io_bytes_from_raw'] = report['jobs'][0]['read']['io_bytes']
        assert record['fio_read_io_bytes_from_raw'] == record['read_io_bytes']
        assert record['fio_internal_performance_value'] == report['jobs'][0]['read']['bw_bytes']
        by_role[record['role']] = record
    expected = {(kind, rep) for kind in ('candidate', 'placebo') for rep in range(1, 10)}
    assert set(records) == expected, (len(records), sorted(expected - set(records)))
    summary = json.loads((read / 'summary.json').read_text())
    workload = summary['workloads']['read-buffered-1m']
    assert workload['protocol_decision']['decision'] == 'NO_DEMONSTRATED_GAIN'
    computed = {}
    for kind, candidate_role in (('candidate', 'candidate_vs_baseline'), ('placebo', 'placebo_vs_baseline')):
        ratios = []
        actual_rate_ratios = []
        for rep in range(1, 10):
            pair_id = f'read-buffered-1m-{kind}-r{rep}-measured'
            # Record identities, not sequential filename guesses, determine pairing.
            staged = records[(kind, rep)]
            assert set(staged) == {'baseline', kind}
            for role in ('baseline', kind):
                assert staged[role]['pair_id'] == pair_id
            candidate = staged[kind]
            baseline = staged['baseline']
            ratios.append(candidate['performance_value'] / baseline['performance_value'])
            actual_rate_ratios.append(candidate['fio_internal_performance_value'] / baseline['fio_internal_performance_value'])
        expected_stats = workload[candidate_role]
        assert statistics.median(ratios) > 0
        close(statistics.median(ratios), expected_stats['median_speedup'], candidate_role)
        assert (sum(r > 1 for r in ratios), sum(r < 1 for r in ratios)) == (expected_stats['faster_pairs'], expected_stats['slower_pairs'])
        close(min(ratios), expected_stats['min_speedup'], candidate_role + ':min')
        close(max(ratios), expected_stats['max_speedup'], candidate_role + ':max')
        if kind == 'candidate':
            internal = workload['fio_internal_read_rate_analysis']['candidate_vs_baseline']
            close(statistics.median(actual_rate_ratios), internal['median_speedup'], 'internal-read-median')
            assert (sum(r > 1 for r in actual_rate_ratios), sum(r < 1 for r in actual_rate_ratios)) == (internal['faster_pairs'], internal['slower_pairs'])
        computed[kind] = {'median_complete_speedup': statistics.median(ratios), 'faster_pairs': sum(r > 1 for r in ratios), 'slower_pairs': sum(r < 1 for r in ratios)}
    return {'warmup_executions': 3, 'measured_executions': 36, 'paired_results': computed}

def timing(root, receipts, arm, rep):
    matches = [json.loads(line) for line in (root / 'trial-order.jsonl').read_text().splitlines() if line]
    matches = [row for row in matches if row['arm'] == arm and row['rep'] == rep and row['workload'] == 'multi-write-1m-x4']
    assert len(matches) == 1
    row = matches[0]
    report_path = receipts / 'fio' / Path(row['output']).name
    report = json.loads(report_path.read_text())
    assert len(report['jobs']) == 4
    assert all(job['error'] == 0 and job['write']['io_bytes'] == 536870912 for job in report['jobs'])
    wrapper_s = (row['end_epoch_ns'] - row['start_epoch_ns']) / 1e9
    aggregate = sum(job['write']['bw_bytes'] for job in report['jobs']) / MIB
    complete = 2048 / wrapper_s
    residual = wrapper_s - max(job['write']['runtime'] for job in report['jobs']) / 1000
    return {'complete_mibs': complete, 'fio_aggregate_mibs': aggregate, 'residual_s': residual}

def verify_write(root):
    receipts = root / 'fallocate-pair/artifacts/artifacts/multi-write-fallocate-ab/receipts'
    runtime = root / 'fallocate-pair/artifacts/run/multi-write-fallocate-ab'
    config = (runtime / 'config.txt').read_text().splitlines()
    assert 'metrics=1' in config and 'fallocate-ab=1' in config
    assert 'COMPARISON_COMPLETE label=multi-write-fallocate-ab' in (root / 'fallocate-console.log').read_text()
    validation = json.loads((root / 'post-capture-validation.json').read_text())
    assert validation['returncode'] == 0
    assert validation['output'].strip() == 'FALLOCATE_PROBE_ACCEPTED trials=20 variant_identities_and_alternation=exact completed_bytes=2GiB_per_trial'
    assert validation['scope'].startswith('post-capture read-only replay')
    assert 'cleanup_complete label=multi-write-fallocate-ab' in (runtime / 'cleanup.txt').read_text()
    assert (root / 'fallocate-pair/harness-logs/multi-write-fallocate-ab.exit-status.txt').read_text().strip() == '0'
    source_archive = root / 'fallocate-pair/provenance/current-source.tar'
    identities = json.loads((root / 'read-pair/provenance/sha256.json').read_text())
    client_hashes = (root / 'fallocate-pair/provenance/client-tool-and-binary-hashes.sha256').read_text().splitlines()
    assert any(line.split() and line.split()[0] == EXPECTED_CLIENT for line in client_hashes)
    server_hash = (root / 'fallocate-pair/provenance/server-binary.sha256').read_text().splitlines()[0].split()[0]
    assert server_hash == EXPECTED_SERVER
    assert sha_file(source_archive) == identities['source-archive']
    with tarfile.open(source_archive) as archive:
        client_members = [member for member in archive.getmembers() if member.name.endswith('src/client.cpp')]
        assert len(client_members) == 1, [member.name for member in client_members]
        assert hashlib.sha256(archive.extractfile(client_members[0]).read()).hexdigest() == EXPECTED_CLIENT_SOURCE
    samples = {}
    for target in ('vb', 'ssh377x4'):
        for rep in range(1, 6):
            for variant in (('keep', 'none') if rep % 2 else ('none', 'keep')):
                arm = f'{target}-{variant}'
                report_path = receipts / 'fio' / f'multi-write-1m-x4-{arm}-r{rep}.json'
                report = json.loads(report_path.read_text())
                requested = report['jobs'][0]['job options'].get('fallocate')
                assert requested == ('none' if variant == 'none' else None), (arm, requested)
                samples[(target, variant, rep)] = timing(receipts, receipts, arm, rep)
    assert len(samples) == 20
    for rep in range(1, 6):
        before = samples[('vb', 'keep', rep)]
        after = samples[('vb', 'none', rep)]
        assert after['complete_mibs'] > before['complete_mibs']
        assert after['residual_s'] < before['residual_s']
    old = json.loads((receipts / 'fallocate-analysis.json').read_text())
    with tempfile.TemporaryDirectory(prefix='vbaurfs-evidence-') as tmp:
        replay = Path(tmp) / 'receipts'
        shutil.copytree(receipts, replay)
        subprocess.run([sys.executable, str(root / 'tools/analyze-fallocate.py'), str(replay)], check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        new = json.loads((replay / 'fallocate-analysis.json').read_text())
    for field in ('variants', 'paired_none_vs_keep', 'note', 'schema'):
        assert new[field] == old[field], field
    data = {}
    with (runtime / 'client-vb-metrics.csv').open(newline='') as stream:
        for row in csv.reader(stream):
            if len(row) == 6 and row[0] == 'summary' and row[1].startswith('client.fuse.'):
                data[row[1]] = tuple(map(int, row[2:]))
    for metric, count, total in (('create', 40, 8034325), ('fallocate', 20, 2755469650), ('flush', 80, 723631), ('release', 80, 1306636), ('unlink', 40, 47500333)):
        name = f'client.fuse.{metric}.latency_ns'
        assert data[name][0] == count and data[name][1] == total, (name, data[name])
    local = {}
    for rep in range(1, 6):
        local[rep] = timing(root / 'baseline-local-context', root / 'baseline-local-context', 'local', rep)
    assert round(statistics.median(x['complete_mibs'] for x in local.values()), 3) == 1802.042
    assert round(statistics.median(x['residual_s'] for x in local.values()), 3) == 1.017
    assert round(statistics.median(x['fio_aggregate_mibs'] for x in local.values()), 3) == 19098.366
    incorrect = (root / 'diagnostics/incorrect-fallocate-control/config.txt').read_text()
    assert 'fallocate-ab=0' in incorrect and 'metrics=0' in incorrect
    assert len(list((root / 'diagnostics/incorrect-fallocate-control/fio').glob('*.json'))) == 10
    return {'accepted_trials': 20, 'rejected_control_trials': 10, 'local_context_trials': 5}

def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else '.').resolve()
    result = {'status': 'PASS', 'schema': 1, 'manifest_entries': load_manifest(root), 'read': verify_read(root), 'write': verify_write(root)}
    print(json.dumps(result, indent=2, sort_keys=True))

if __name__ == '__main__':
    main()
