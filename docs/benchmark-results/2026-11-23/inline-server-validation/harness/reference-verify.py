#!/usr/bin/env python3
"""Offline, stdlib-only verification of the preserved tmpfs replay."""
import hashlib
import json
import re
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FIO = (
    'write-buffered-1m', 'read-buffered-1m', 'read-direct-1m',
    'write-fsync-1m', 'randread-4k-qd1', 'randread-4k-qd32',
    'multi-read-1m-x4', 'multi-write-1m-x4',
)
METADATA = (
    'mkdir', 'create_write_close', 'stat', 'open_read_close', 'chmod',
    'rename', 'readdir', 'unlink', 'rmdir',
)
FIO_ARMS = ('vb', 'ssh373', 'ssh377', 'ssh377x4', 'local')
OTHER_ARMS = ('vb-uncached', 'ssh377-uncached')
ALL_ARMS = FIO_ARMS + OTHER_ARMS
SSH_CACHE = ('ssh373', 'ssh377', 'ssh377x4')
FULL_LABELS = ('baseline15-full', 'direct01-full')
ALL_LABELS = ('direct01-engage',) + FULL_LABELS
DIRECT_OPCODES = {
    'Chmod', 'Create', 'GetAttr', 'Hello', 'Mkdir', 'Open', 'OpenReadFH',
    'ReadDirFH', 'ReadDirPlusFH', 'Release', 'Rename', 'Rmdir', 'Unlink',
    'WriteFH',
}
LIBAIO_SHA256 = '04a838cf4de14d747af0af4ecbeb6ebabb4beefe5700214d72b9478235a55d97'
EXTERNAL_LIB_DIR = '/dev/shm/vbaurfs-perf.dGC8pEjy/toolroot/usr/lib64'
REQUIRED_BYTES = 16 * 1024 * 1024 * 1024


class VerificationError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


def load_json(path):
    with path.open(encoding='utf-8') as stream:
        return json.load(stream)


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def sha_manifest(path):
    result = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        expected, name = line.split(maxsplit=1)
        require(re.fullmatch(r'[0-9a-f]{64}', expected) is not None,
                'bad SHA-256 in %s' % path)
        name = name.lstrip('*')
        require(name not in result, 'duplicate path in %s: %s' % (path, name))
        result[name] = expected
    return result


def key_values(path):
    result = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        key, value = line.split('=', 1)
        require(key not in result, 'duplicate key in %s: %s' % (path, key))
        result[key] = value
    return result


def fio_rate(path, workload):
    payload = load_json(path)
    jobs = payload.get('jobs')
    require(isinstance(jobs, list) and jobs, 'missing fio jobs: %s' % path)
    direction = ('read' if workload.startswith(('read', 'randread', 'multi-read'))
                 else 'write')
    total = 0
    for job in jobs:
        require(job.get('error') == 0, 'fio job error in %s' % path)
        sample = job[direction]
        if 'bw_bytes' in sample:
            total += int(sample['bw_bytes'])
        else:
            total += int(sample['bw'] * 1024)
    require(total > 0, 'nonpositive fio rate: %s' % path)
    return total / 1048576.0


def metadata_values(path, label, files=2000, directories=40):
    payload = load_json(path)
    require(payload.get('schema') == 1, 'metadata schema: %s' % path)
    require(payload.get('status') == 'ok', 'metadata status: %s' % path)
    require(payload.get('label') == label, 'metadata label: %s' % path)
    require(payload.get('files') == files, 'metadata file count: %s' % path)
    require(payload.get('directories') == directories,
            'metadata directory count: %s' % path)
    require(payload.get('payloads_verified') == files,
            'metadata payload verification count: %s' % path)
    rows = payload.get('workloads')
    require(isinstance(rows, list) and len(rows) == len(METADATA),
            'metadata workload rows: %s' % path)
    expected = {row['workload']: row for row in rows}
    require(set(expected) == set(METADATA), 'metadata workload set: %s' % path)
    result = {}
    for workload in METADATA:
        rate = float(expected[workload]['operations_per_second'])
        require(rate > 0, 'nonpositive metadata rate: %s %s' % (path, workload))
        result[workload] = rate
    return result


def expected_trial_order():
    expected = [(arm, 'warmup', 0, 'warmup-%s-r0.json' % arm)
                for arm in FIO_ARMS]
    for rep in range(1, 6):
        order = FIO_ARMS if rep % 2 else tuple(reversed(FIO_ARMS))
        for arm in order:
            for workload in FIO:
                expected.append((arm, workload, rep,
                                 '%s-%s-r%d.json' % (workload, arm, rep)))
            expected.append((arm, 'metadata', rep, '%s-r%d.json' % (arm, rep)))
        uncached = OTHER_ARMS if rep % 2 else tuple(reversed(OTHER_ARMS))
        for arm in uncached:
            expected.append((arm, 'metadata', rep, '%s-r%d.json' % (arm, rep)))
    return expected


def collect_full(label):
    root = ROOT / 'artifacts' / label / 'receipts'
    expected_fio = {'warmup-%s-r0.json' % arm for arm in FIO_ARMS}
    expected_fio.update('%s-%s-r%d.json' % (workload, arm, rep)
                        for arm in FIO_ARMS for workload in FIO
                        for rep in range(1, 6))
    actual_fio = {path.name for path in (root / 'fio').glob('*.json')}
    require(actual_fio == expected_fio, 'fio receipt set mismatch: %s' % label)
    expected_metadata = {'%s-warmup.json' % arm for arm in FIO_ARMS}
    expected_metadata.update('%s-r%d.json' % (arm, rep)
                             for arm in ALL_ARMS for rep in range(1, 6))
    actual_metadata = {path.name for path in (root / 'metadata').glob('*.json')}
    require(actual_metadata == expected_metadata,
            'metadata receipt set mismatch: %s' % label)

    values = {}
    for arm in FIO_ARMS:
        fio_rate(root / 'fio' / ('warmup-%s-r0.json' % arm), 'warmup')
        metadata_values(root / 'metadata' / ('%s-warmup.json' % arm),
                        arm + '-warmup', files=100, directories=4)
        for workload in FIO:
            values[(arm, workload)] = [
                fio_rate(root / 'fio' / ('%s-%s-r%d.json' % (workload, arm, rep)),
                         workload)
                for rep in range(1, 6)
            ]
    for arm in ALL_ARMS:
        for rep in range(1, 6):
            rates = metadata_values(root / 'metadata' / ('%s-r%d.json' % (arm, rep)), arm)
            for workload, rate in rates.items():
                values.setdefault((arm, 'metadata.' + workload), []).append(rate)
    require(len(values) == 103, 'workload-arm metric count: %s' % label)
    require(all(len(row) == 5 for row in values.values()),
            'repetition count: %s' % label)

    trial_path = root / 'trial-order.jsonl'
    trials = [json.loads(line) for line in trial_path.read_text().splitlines()]
    actual_order = [(row['arm'], row['workload'], row['rep'], Path(row['output']).name)
                    for row in trials]
    require(actual_order == expected_trial_order(),
            'trial order or coverage mismatch: %s' % label)
    return values


def direct_frames():
    path = ROOT / 'artifacts' / 'direct01-engage' / 'server-metrics.csv'
    require(path.read_bytes() ==
            (ROOT / 'server' / 'run' / 'direct01-engage' / 'server-metrics.csv').read_bytes(),
            'cleanup/server engagement CSV copies differ')
    direct = {}
    dispatched = {}
    summaries = {}
    counters = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        fields = line.split(',')
        if len(fields) != 6 or fields[0] not in ('counter', 'summary'):
            continue
        kind, name, count, total, low, high = fields
        require(count.isdigit() and int(count) > 0 and low == total and high == total
                if kind == 'counter' else count.isdigit() and int(count) > 0,
                'unexpected engagement metric: %s' % line)
        if kind == 'counter':
            counters[name] = int(total)
        else:
            summaries[name] = int(count)
        if kind == 'counter' and name.endswith('.direct_frames'):
            require(name not in direct, 'duplicate direct-frame counter')
            direct[name] = int(total)
        elif kind == 'counter' and name.startswith('server.dispatch.') and name.endswith('.requests'):
            dispatched[name] = int(total)
    expected = {'server.response.%s.direct_frames' % name for name in DIRECT_OPCODES}
    require(set(direct) == expected, 'direct response opcode set')
    require(all(value > 0 for value in direct.values()),
            'nonpositive direct-frame counter')
    require(set(dispatched) == {'server.dispatch.%s.requests' % name
                                for name in DIRECT_OPCODES},
            'engagement dispatch opcode set')
    queued = {}
    for opcode in DIRECT_OPCODES:
        pending = (dispatched['server.dispatch.%s.requests' % opcode] -
                   direct['server.response.%s.direct_frames' % opcode])
        require(pending >= 0, 'negative queued response count: %s' % opcode)
        if pending:
            queued[opcode] = pending
    require(sum(dispatched.values()) == 32835 and sum(direct.values()) == 32820,
            'engagement dispatch/direct totals')
    require(queued == {'GetAttr': 13, 'OpenReadFH': 1, 'Release': 1},
            'engagement queued response attribution')
    require(counters.get('server.response.batches') == 15 and
            counters.get('server.response.enqueued') == 15,
            'engagement batch/enqueue counters')
    require(summaries.get('server.response.send_ns') == 15 and
            summaries.get('server.response.enqueue_to_dequeue_ns') == 15 and
            summaries.get('server.response.direct_send_ns') == 32820,
            'engagement timing sample counts')
    require((ROOT / 'artifacts' / 'direct01-engage' /
             'server-metrics.unavailable').read_text() ==
            'server metrics unavailable after teardown; client metrics and workload receipts retained\n',
            'engagement post-teardown marker')
    return direct


def render_markdown(report, bm, cm):
    def display_rate(workload, value):
        return value * 256.0 if workload.startswith('randread-4k-') else value

    ssh_labels = {'ssh373': '3.7.3', 'ssh377': '3.7.7', 'ssh377x4': '3.7.7 x4'}
    lines = [
        '| Workload | Unit | Baseline vbaurfs | Direct-response vbaurfs | Best SSHFS arm | Best SSHFS | Direct / SSHFS (x) | Direct / baseline (x) | Observed result |',
        '|---|---|---:|---:|---|---:|---:|---:|---|',
    ]
    for row in report['table']:
        workload = row['workload']
        unit = ('reads/s' if workload.startswith('randread-4k-') else
                ('MiB/s' if workload in FIO else 'operations/s'))
        lines.append('| `%s` | %s | %.3f | %.3f | %s | %.3f | %.4f | %.4f | %s |' % (
            workload, unit, display_rate(workload, row['baseline']),
            display_rate(workload, row['candidate']),
            ssh_labels[row['strongest_sshfs_arm']],
            display_rate(workload, row['strongest_sshfs']),
            row['candidate_over_sshfs'], row['candidate_over_baseline'],
            'above' if row['candidate'] > row['strongest_sshfs'] else 'below'))
    lines.extend([
        '',
        'The SSHFS reference is the strongest of the three default-cache arms per workload. '
        'The uncached control compares vb-uncached against ssh377-uncached and is not mixed '
        'into that reference. Random-read rates are 4 KiB reads/s, derived from byte rates.',
        '',
        '| Uncached workload | Direct-response vb-uncached (operations/s) | ssh377-uncached (operations/s) | Ratio (x) | Observed result |',
        '|---|---:|---:|---:|---|',
    ])
    for workload in METADATA:
        name = 'metadata.' + workload
        candidate_value = cm[('vb-uncached', name)]
        ssh_value = bm[('ssh377-uncached', name)]
        ratio = report['uncached_metadata_over_ssh377_uncached'][workload]
        lines.append('| `%s` | %.3f | %.3f | %.4f | %s |' % (
            workload, candidate_value, ssh_value, ratio,
            'above' if candidate_value > ssh_value else 'below'))
    return '\n'.join(lines) + '\n'


def verify_comparison(baseline, candidate):
    bm = {key: statistics.median(row) for key, row in baseline.items()}
    cm = {key: statistics.median(row) for key, row in candidate.items()}
    table = []
    for workload in FIO + tuple('metadata.' + name for name in METADATA):
        best_arm = max(SSH_CACHE, key=lambda arm: bm[(arm, workload)])
        best = bm[(best_arm, workload)]
        table.append({
            'workload': workload,
            'baseline': bm[('vb', workload)],
            'candidate': cm[('vb', workload)],
            'baseline_values': baseline[('vb', workload)],
            'candidate_values': candidate[('vb', workload)],
            'strongest_sshfs_arm': best_arm,
            'strongest_sshfs': best,
            'candidate_over_sshfs': cm[('vb', workload)] / best,
            'candidate_over_baseline': cm[('vb', workload)] / bm[('vb', workload)],
        })
    uncached = {workload: cm[('vb-uncached', 'metadata.' + workload)] /
                bm[('ssh377-uncached', 'metadata.' + workload)]
                for workload in METADATA}
    expected = {
        'schema': 1,
        'repetitions': 5,
        'metric_count': 17,
        'units': {
            'fio': 'MiB/s aggregate (sum of per-job bw; fallback bw*1024)',
            'metadata': 'operations/s',
        },
        'candidate_wins': sum(row['candidate'] > row['strongest_sshfs'] for row in table),
        'baseline_wins': sum(row['baseline'] > row['strongest_sshfs'] for row in table),
        'all_17_win': all(row['candidate'] > row['strongest_sshfs'] for row in table),
        'uncached_metadata_all_win': all(ratio > 1 for ratio in uncached.values()),
        'uncached_metadata_over_ssh377_uncached': uncached,
        'engagement_direct_frames': direct_frames(),
        'table': table,
    }
    actual = load_json(ROOT / 'analysis' / 'comparison.json')
    require(actual == expected, 'comparison.json differs from raw-receipt derivation')
    require(expected['candidate_wins'] == expected['baseline_wins'] == 17,
            '17-metric acceptance was not met')
    require(expected['uncached_metadata_all_win'] and len(uncached) == 9,
            'uncached metadata acceptance was not met')
    require((ROOT / 'analysis' / 'comparison.md').read_text() == render_markdown(expected, bm, cm),
            'comparison.md differs from raw-receipt derivation')
    below = {row['workload'] for row in table if row['candidate_over_baseline'] < 1}
    require(below == {'read-buffered-1m', 'read-direct-1m'},
            'candidate/baseline regression set changed')

    # Supplemental only: preserve the original baseline-only acceptance above,
    # then independently select the strongest cached SSHFS median across both
    # chronological full legs for every named workload.
    candidate_both = baseline_both = 0
    for workload in FIO + tuple('metadata.' + name for name in METADATA):
        references = [(label, arm, medians[(arm, workload)])
                      for label, medians in (('baseline15-full', bm), ('direct01-full', cm))
                      for arm in SSH_CACHE]
        best_label, best_arm, best = max(references, key=lambda row: row[2])
        require(best_label in FULL_LABELS and best_arm in SSH_CACHE and best > 0,
                'both-leg cached reference: %s' % workload)
        candidate_both += cm[('vb', workload)] > best
        baseline_both += bm[('vb', workload)] > best
    uncached_both = 0
    for workload in METADATA:
        name = 'metadata.' + workload
        best = max(bm[('ssh377-uncached', name)], cm[('ssh377-uncached', name)])
        uncached_both += cm[('vb-uncached', name)] > best
    require(candidate_both == baseline_both == 17,
            'both-leg cached SSHFS comparison did not pass 17/17')
    require(uncached_both == 9, 'both-leg uncached comparison did not pass 9/9')
    return expected, candidate_both, baseline_both, uncached_both


def runtime_hash(runtime, filename, suffix):
    rows = sha_manifest(runtime / filename)
    matches = [expected for path, expected in rows.items() if path.endswith(suffix)]
    require(len(matches) == 1, 'runtime hash for %s in %s' % (suffix, runtime))
    return matches[0]


def verify_provenance():
    provenance = ROOT / 'provenance'
    original = sha_manifest(provenance / 'original-input-hashes.sha256')
    selected = {
        'base-source.tar': provenance / 'base-source.tar',
        'candidate-source.tar': provenance / 'candidate-source.tar',
        'base/build/vbaurfs-client': provenance / 'binaries/base/build/vbaurfs-client',
        'base/build/vbaurfs-server': provenance / 'binaries/base/build/vbaurfs-server',
        'base/vbaurfs-server': provenance / 'binaries/base/vbaurfs-server',
        'candidate/build/vbaurfs-server': provenance / 'binaries/candidate/build/vbaurfs-server',
        'candidate/vbaurfs-server': provenance / 'binaries/candidate/vbaurfs-server',
    }
    actual_hashes = {}
    for name, path in selected.items():
        actual = sha256(path)
        require(original.get(name) == actual, 'original input hash mismatch: %s' % name)
        actual_hashes[name] = actual
    require(actual_hashes['base/build/vbaurfs-server'] ==
            actual_hashes['base/vbaurfs-server'], 'base server copies differ')
    require(actual_hashes['candidate/build/vbaurfs-server'] ==
            actual_hashes['candidate/vbaurfs-server'], 'candidate server copies differ')

    original_sources = sha_manifest(provenance / 'source-and-local-binary-hashes.sha256')
    for name in ('base-source.tar', 'candidate-source.tar'):
        matches = [value for path, value in original_sources.items()
                   if path.endswith('/' + name)]
        require(matches == [actual_hashes[name]], 'original source manifest: %s' % name)

    for manifest_name in ('remote-client-hashes.txt', 'remote-server-hashes.txt'):
        for old_path, expected in sha_manifest(provenance / manifest_name).items():
            name = old_path.split('/complete-comparison/', 1)[-1]
            require(name in actual_hashes and actual_hashes[name] == expected,
                    'remote manifest mismatch: %s' % name)
    client_staged = sha_manifest(provenance / 'client-staged-hashes.txt')
    server_staged = sha_manifest(provenance / 'server-staged-hashes.txt')
    for name in ('base/build/vbaurfs-client', 'base/vbaurfs-server',
                 'candidate/vbaurfs-server'):
        require(client_staged.get(name) == actual_hashes[name], 'client staging: %s' % name)
    for name in ('base/vbaurfs-server', 'candidate/vbaurfs-server'):
        require(server_staged.get(name) == actual_hashes[name], 'server staging: %s' % name)

    sessions = set()
    captured_lines = []
    for label in ALL_LABELS:
        runtime = ROOT / 'artifacts' / label / 'runtime'
        config = key_values(runtime / 'config.txt')
        require(config['label'] == label, 'runtime config label: %s' % label)
        expected_mode = 'metadata-probe' if label == 'direct01-engage' else 'full'
        expected_metrics = '1' if label == 'direct01-engage' else '0'
        require(config['mode'] == expected_mode and config['metrics'] == expected_metrics,
                'mode/metrics config: %s' % label)
        sessions.add(config['session'])
        server_name = ('base/vbaurfs-server' if label == 'baseline15-full'
                       else 'candidate/vbaurfs-server')
        require(config['server_bin'] == config['session'] + '/' + server_name,
                'selected server path: %s' % label)
        require(config['client_bin'] == config['session'] + '/base/build/vbaurfs-client',
                'selected client path: %s' % label)
        require(runtime_hash(runtime, 'client-hashes.txt', '/base/build/vbaurfs-client') ==
                actual_hashes['base/build/vbaurfs-client'], 'runtime client: %s' % label)
        require(runtime_hash(runtime, 'server-hashes.txt', '/' + server_name) ==
                actual_hashes[server_name], 'runtime server: %s' % label)
        require('SSHFS version 3.7.7' in (runtime / 'ssh377-version.txt').read_text(),
                'SSHFS 3.7.7 version: %s' % label)
        require('SSHFS version 3.7.3' in (runtime / 'ssh373-version.txt').read_text(),
                'SSHFS 3.7.3 version: %s' % label)
        require('max_conns=4' in (runtime / 'ssh377x4.argv').read_text(),
                'SSHFS x4 settings: %s' % label)
        require((ROOT / 'run' / label / 'cleanup.txt').read_text().strip() ==
                'cleanup_complete label=' + label, 'cleanup receipt: %s' % label)
        captured_lines.append(
            '%s client=iml310:%s/base/build/vbaurfs-client server=iml39:%s/%s verified=true' %
            (label, config['session'], config['session'], server_name))
    require(len(sessions) == 1 and next(iter(sessions)).startswith(
        '/dev/shm/vbaurfs-direct-tmpfs-'), 'replay root identity')
    require((provenance / 'captured-runtime-binary-hash-check.txt').read_text().splitlines() ==
            captured_lines, 'captured runtime binary check')

    execution = sha_manifest(provenance / 'tmpfs-execution-harness.sha256')
    require(set(execution) == {'mount-and-bench.sh', 'run-fuse-battery.sh',
                              'ssh-bound', 'vbaurfs-metadata-timed.py'},
            'execution harness manifest set')
    require(execution['mount-and-bench.sh'] ==
            '830c8cbf3fc4a4efdc67cc108b0ef1e045c85d64cfc9410ab9fa7942c61d1bd4',
            'execution mount script hash')
    require(execution == sha_manifest(provenance / 'execution-harness-hash-check.txt'),
            'execution harness check receipt')
    for name, expected in execution.items():
        require(sha256(ROOT / 'harness' / name) == expected, 'harness bytes: %s' % name)
    legacy = sha_manifest(ROOT / 'harness' / 'input-hashes.sha256')
    require(len(legacy) == 4, 'legacy harness manifest count')
    for name in ('mount-and-bench.sh', 'run-fuse-battery.sh'):
        old = next(value for path, value in legacy.items() if path.endswith('/' + name))
        require(old != execution[name], 'legacy manifest unexpectedly current: %s' % name)
    for label in ALL_LABELS:
        runtime = ROOT / 'artifacts' / label / 'runtime'
        require((runtime / 'mount-and-bench.sh').read_bytes() ==
                (ROOT / 'harness' / 'mount-and-bench.sh').read_bytes(),
                'executed mount bytes: %s' % label)
        require(sha256(runtime / 'networkfs-metadata.py') ==
                execution['vbaurfs-metadata-timed.py'], 'executed metadata bytes: %s' % label)
        require(runtime_hash(runtime, 'harness.sha256', '/harness/mount-and-bench.sh') ==
                execution['mount-and-bench.sh'], 'executed mount hash: %s' % label)
        require(runtime_hash(runtime, 'metadata-hash.txt', '/networkfs-metadata.py') ==
                execution['vbaurfs-metadata-timed.py'], 'executed metadata hash: %s' % label)

    original_tools = (provenance / 'original-script-tool-hashes.txt').read_bytes()
    require(original_tools == (provenance / 'staged-script-tool-hashes.txt').read_bytes(),
            'original/staged tool manifest mismatch')
    tool_hashes = sha_manifest(provenance / 'original-script-tool-hashes.txt')
    require(tool_hashes['toolroot/usr/lib64/libaio.so.1.0.1'] == LIBAIO_SHA256,
            'staged libaio provenance hash')
    for label in ('preflight',) + ALL_LABELS:
        receipt = key_values(provenance / ('libaio-binding-%s.txt' % label))
        require(receipt['label'] == label, 'libaio label: %s' % label)
        require(receipt['resolved_library'] == EXTERNAL_LIB_DIR + '/libaio.so.1',
                'external libaio path: %s' % label)
        require(receipt['real_library'] == EXTERNAL_LIB_DIR + '/libaio.so.1.0.1',
                'real libaio path: %s' % label)
        require(receipt['resolved_sha256'] == receipt['staged_sha256'] == LIBAIO_SHA256,
                'libaio equality/hash: %s' % label)
        require(receipt['plugin'].endswith('/toolroot/usr/lib64/fio/fio-libaio.so') and
                receipt['staged_library'].endswith('/toolroot/usr/lib64/libaio.so.1'),
                'libaio plugin/staged paths: %s' % label)

    layout = key_values(provenance / 'storage-layout.txt')
    require(layout['client_local_fstype'] == layout['server_export_fstype'] == 'tmpfs',
            'tmpfs storage layout')
    require('independent tmpfs instances on iml310 and iml39' in layout['note'],
            'independent host tmpfs note')
    for host in ('iml310.nyp-lab.ms.com', 'iml39.nyp-lab.ms.com'):
        storage = key_values(provenance / (host + '.storage.txt'))
        require(storage['host'] == host and 'tmpfs' in storage['filesystem'],
                'tmpfs host receipt: %s' % host)
        require(storage['root'] == next(iter(sessions)), 'storage root: %s' % host)
        require(int(storage['required_bytes']) == REQUIRED_BYTES,
                'storage requirement: %s' % host)
        require(int(storage['tmpfs_available_bytes']) >= REQUIRED_BYTES and
                int(storage['mem_available_bytes']) >= REQUIRED_BYTES,
                'storage capacity: %s' % host)
    require(layout['client_local_control'] == next(iter(sessions)) + '/run' and
            layout['server_export'] == next(iter(sessions)) + '/export',
            'storage layout roots')
    return len(selected)


def verify_statuses_and_credentials():
    for label in ALL_LABELS:
        require((ROOT / 'harness-logs' / (label + '.exit-status.txt')).read_text() == '0\n',
                'nonzero harness status: %s' % label)
    require((ROOT / 'analysis' / 'compare.exit-status.txt').read_text() == '0\n',
            'nonzero comparison status')
    require((ROOT / 'analysis' / 'compare.stderr.txt').stat().st_size == 0,
            'comparison stderr is nonempty')
    require(not (ROOT / 'exit-status.txt').exists(),
            'unexpectedly recreated outer exit-status.txt')

    forbidden_names = re.compile(r'(^token$|\.(pem|key|p12|pfx)$|^id_rsa|^id_ed25519|^\.env$)',
                                 re.IGNORECASE)
    secrets = (
        re.compile(rb'-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----'),
        re.compile(rb'\bAKIA[0-9A-Z]{16}\b'),
        re.compile(rb'\bgh[pousr]_[A-Za-z0-9_]{20,}\b'),
        re.compile(rb'Bearer\s+[A-Za-z0-9._~+/=-]{16,}'),
    )
    files = [path for path in ROOT.rglob('*') if path.is_file()]
    for path in files:
        require(not forbidden_names.search(path.name),
                'credential-shaped filename: %s' % path.relative_to(ROOT))
        data = path.read_bytes()
        for pattern in secrets:
            require(pattern.search(data) is None,
                    'secret-shaped content: %s' % path.relative_to(ROOT))
    for path in ROOT.glob('artifacts/*/runtime/*.argv'):
        text = path.read_text(encoding='utf-8')
        require('--auth-token-file' not in text or '/token' in text,
                'unexpected authentication argv: %s' % path)
        require(not re.search(r'--(?:auth-)?token(?:=|\s+)[^/\s]', text),
                'inline token in argv: %s' % path)
    for path in (ROOT / 'README.md', ROOT / 'verify.py',
                 ROOT / 'analysis' / 'comparison.md', ROOT / 'analysis' / 'comparison.json'):
        require(all(byte < 128 for byte in path.read_bytes()),
                'non-ASCII authored/analysis document: %s' % path.name)
    return len(files)


def main():
    require(ROOT.name == 'tmpfs-validation', 'unexpected bundle root')
    baseline = collect_full('baseline15-full')
    candidate = collect_full('direct01-full')
    engagement = ROOT / 'artifacts' / 'direct01-engage' / 'receipts'
    require({path.name for path in (engagement / 'metadata').glob('*.json')} == {'vb-r1.json'},
            'engagement metadata receipt set')
    metadata_values(engagement / 'metadata' / 'vb-r1.json', 'vb')
    engage_trials = [json.loads(line) for line in
                     (engagement / 'trial-order.jsonl').read_text().splitlines()]
    require([(row['arm'], row['workload'], row['rep'], Path(row['output']).name)
             for row in engage_trials] == [('vb', 'metadata', 1, 'vb-r1.json')],
            'engagement trial order')
    print('PASS raw receipts: 103 workload-arm metrics x 5 per full leg; '
          '400 fio + 70 metadata result receipts; all warmups checked')
    report, candidate_both, baseline_both, uncached_both = verify_comparison(baseline, candidate)
    print('PASS derived comparison: candidate 17/17, baseline 17/17, '
          'uncached metadata 9/9; all arrays, medians, ratios and report rows match')
    print('PASS supplemental both-leg maxima: candidate %d/17, baseline %d/17, '
          'vb-uncached %d/9' % (candidate_both, baseline_both, uncached_both))
    print('PASS engagement: %d opcodes, 32835 dispatched = %d direct + 15 queued; '
          'cleanup CSV and post-teardown marker checked' %
          (len(report['engagement_direct_frames']),
           sum(report['engagement_direct_frames'].values())))
    selected = verify_provenance()
    print('PASS provenance: %d selected source/binary files, all 3 runtime identities, '
          'execution harness, 4 libaio bindings and both tmpfs hosts' % selected)
    files = verify_statuses_and_credentials()
    print('PASS completion/credentials: 3 zero harness statuses, compare status 0, '
          'outer status file absent, %d files scanned' % files)
    print('PASS tmpfs-validation offline verification')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (VerificationError, AssertionError, KeyError, ValueError, OSError,
            json.JSONDecodeError) as error:
        print('FAIL: %s' % error, file=sys.stderr)
        sys.exit(1)
