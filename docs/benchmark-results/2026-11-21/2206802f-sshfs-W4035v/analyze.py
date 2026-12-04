#!/usr/bin/env python3
"""Validate one fresh vbaurfs/SSHFS result set and emit complete summaries."""
import argparse
import csv
import hashlib
import json
import math
import re
import statistics
from pathlib import Path

FULL_FIO_ARMS = ('vb', 'ssh373', 'ssh377', 'ssh377x4', 'local')
FULL_META_ARMS = FULL_FIO_ARMS + ('vb-uncached', 'ssh377-uncached')
FULL_WORKLOADS = (
    'write-buffered-1m', 'read-buffered-1m', 'read-direct-1m',
    'write-fsync-1m', 'randread-4k-qd1', 'randread-4k-qd32',
    'multi-read-1m-x4', 'multi-write-1m-x4', 'metadata',
)
FULL_FIO = tuple(w for w in FULL_WORKLOADS if w != 'metadata')
META_PHASES = (
    'mkdir', 'create_write_close', 'stat', 'open_read_close', 'chmod',
    'rename', 'readdir', 'unlink', 'rmdir',
)
WRITE_WORKLOADS = ('randwrite-4k-qd1', 'randwrite-4k-qd32')
WRITE_ARMS = ('vb', 'ssh377', 'ssh377-uncached')
KIB_PER_MIB = 1024.0


def require(condition, message):
    if not condition:
        raise ValueError(message)


def finite(value, message):
    number = float(value)
    require(math.isfinite(number), message)
    return number


def load_json(path):
    with path.open(encoding='utf-8') as stream:
        value = json.load(stream)
    return value


def source_identity(root, commit):
    text = (root / 'provenance.json').read_text(encoding='utf-8')
    identity = json.loads(text)
    require(re.fullmatch(r'[0-9a-f]{40}', commit) is not None, 'bad source commit')
    require(identity['source_commit'] == commit, 'source commit does not match CLI pin')
    require(re.fullmatch(r'[0-9a-f]{64}', identity['source_archive_sha256']) is not None,
            'bad source-archive SHA256')
    return identity


def validate_trial_order(paths, arms, rep_count):
    expected = []
    for rep in range(1, rep_count + 1):
        ordered = list(arms) if rep % 2 else list(reversed(arms))
        for arm in ordered:
            expected.append((arm, 'randwrite-4k-qd1', rep))
            expected.append((arm, 'randwrite-4k-qd32', rep))
    actual = [(row['arm'], row['workload'], row['rep']) for row in paths]
    require(actual == expected, 'selective trial-order is missing, duplicated, or not alternating')


def validate_rates_mode(mode):
    require(mode in ('full', 'random-write'), 'unsupported matrix mode')


def fio_samples(doc, workload, mode, expected_async_engine=None):
    jobs = doc.get('jobs')
    require(isinstance(jobs, list) and jobs, 'missing FIO jobs')
    direction = 'write' if workload == 'warmup' or workload.startswith(
        ('write', 'randwrite', 'multi-write')) else 'read'
    expected_jobs = 4 if workload.endswith('-x4') or workload == 'warmup' else 1
    require(len(jobs) == expected_jobs, '%s: expected %d jobs, got %s' %
            (workload, expected_jobs, len(jobs)))
    total_bytes = 0
    total_ios = 0
    weight_sum = 0.0
    bw_sum = 0.0
    for job in jobs:
        require(job['error'] == 0, '%s: FIO job error=%s' % (workload, job['error']))
        require(job.get('jobname') == workload, '%s: wrong job name: %s' % (workload, job.get('jobname')))
        options = job['job options']
        require(options.get('rw') == direction if workload == 'warmup' else True,
                '%s: bad warmup direction' % workload)
        if workload in ('randread-4k-qd32', 'randwrite-4k-qd32'):
            require(expected_async_engine, '%s: missing recorded async engine' % workload)
            require(options.get('ioengine') == expected_async_engine,
                    '%s: async engine mismatch: %s != %s' %
                    (workload, options.get('ioengine'), expected_async_engine))
            require(options.get('iodepth') == '32',
                    '%s: requested queue depth is not 32' % workload)
        if mode == 'random-write':
            require(options.get('rw') == workload.replace('-4k-qd1', '').replace('-4k-qd32', ''),
                    '%s: wrong rw option: %s' % (workload, options.get('rw')))
            require(options.get('bs') == '4k', '%s: wrong block size' % workload)
            require(options.get('direct') == '1', '%s: direct=1 not engaged' % workload)
            require(options.get('end_fsync') == '0', '%s: explicit end_fsync=0 is absent' % workload)
            require(options.get('fsync_on_close') == '0', '%s: fsync_on_close=0 is absent' % workload)
            require(options.get('do_verify') == '0', '%s: verification must not time extra I/O' % workload)
            depth = int(workload.rsplit('qd', 1)[1])
            require(options.get('iodepth') == str(depth) if depth == 32 else True,
                    '%s: depth is not 32' % workload)
        if direction == 'write':
            require(options.get('end_fsync', '0') == ('1' if workload == 'write-fsync-1m' else '0'),
                    '%s: wrong end_fsync policy' % workload)
        stats = job[direction]
        io_bytes = int(stats['io_bytes'])
        io_total = int(stats['total_ios'])
        require(io_bytes > 0 and io_total > 0, '%s: zero completed I/O' % workload)
        require(int(stats.get('short_ios', 0)) == 0, '%s: short I/Os occurred' % workload)
        require(int(stats.get('drop_ios', 0)) == 0, '%s: dropped I/Os occurred' % workload)
        bw = finite(stats['bw'], '%s: non-finite bandwidth' % workload)
        require(bw > 0, '%s: non-positive bandwidth' % workload)
        total_bytes += io_bytes
        total_ios += io_total
        weight_sum += io_bytes
        bw_sum += bw
    # Fio's per-job bw fields are KiB/s. Sum independent streams, never average them.
    require(weight_sum == total_bytes and total_bytes > 0, '%s: impossible byte accounting' % workload)
    if workload == 'randread-4k-qd1' or workload == 'randwrite-4k-qd1':
        require(total_bytes == 10000 * 4096 and total_ios == 10000,
                '%s: expected exactly 10,000 4-KiB I/Os; got bytes=%s ios=%s' %
                (workload, total_bytes, total_ios))
    elif workload == 'randread-4k-qd32':
        require(total_bytes == 10000 * 4096 and total_ios == 10000,
                '%s: random-read QD32 count mismatch' % workload)
    elif workload == 'randwrite-4k-qd32':
        for job in jobs:
            require(job.get('job_runtime', 0) >= 4900,
                    '%s: time-based job returned too early: %s ms' % (workload, job.get('job_runtime')))
            require(job['job options'].get('rw') == 'randwrite', '%s: wrong engine workload' % workload)
    elif workload in ('write-buffered-1m', 'read-buffered-1m', 'read-direct-1m'):
        require(total_bytes == 2 * 1024**3, '%s: expected 2 GiB; got %d' % (workload, total_bytes))
    elif workload == 'write-fsync-1m':
        require(total_bytes == 1024**3, '%s: expected 1 GiB; got %d' % (workload, total_bytes))
    elif workload.endswith('-x4'):
        require(total_bytes == 2 * 1024**3, '%s: expected four 512-MiB streams' % workload)
    elif workload == 'warmup':
        require(total_bytes == 128 * 1024**2, '%s: expected 128 MiB' % workload)
    else:
        raise ValueError('unhandled byte-count specification: %s' % workload)
    return bw_sum / KIB_PER_MIB


def metadata_samples(doc, arm, rep, model):
    require(doc.get('status') == 'ok', '%s-r%d: metadata status is not ok' % (arm, rep))
    if model == 'warmup':
        require(doc.get('files') == 100 and doc.get('directories') == 4,
                '%s-warmup: unexpected metadata size' % arm)
    else:
        require(doc.get('files') == 2000 and doc.get('directories') == 40,
                '%s-r%d: unexpected metadata size' % (arm, rep))
    require(doc.get('payloads_verified') == doc['files'],
            '%s-r%d: metadata payload verification did not cover all files' % (arm, rep))
    require(doc.get('label') == arm + ('-warmup' if model == 'warmup' else ''),
            '%s-r%d: wrong metadata label' % (arm, rep))
    rows = {}
    seen = []
    for item in doc['workloads']:
        name = item['workload']
        seen.append(name)
        value = finite(item['operations_per_second'], '%s: non-finite operation rate' % name)
        require(value > 0, '%s: non-positive operation rate' % name)
        expected_ops = doc['directories'] + 1 if name == 'readdir' else (
            doc['directories'] if name in ('mkdir', 'rmdir') else doc['files'])
        require(item['operations'] == expected_ops,
                '%s: expected %s operations, got %s' % (name, expected_ops, item['operations']))
        rows[name] = value
    require(seen == list(META_PHASES), '%s: missing, extra, or reordered metadata phases' % arm)
    return rows


def receipt_manifest(root):
    lines = []
    for path in sorted((root / 'receipts').rglob('*')):
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            lines.append('%s  %s' % (digest, path.relative_to(root)))
    (root / 'receipts-sha256.txt').write_text('\n'.join(lines) + '\n', encoding='ascii')


def inspect(root, mode, expected_source, validation_only=False):
    validate_rates_mode(mode)
    identity = source_identity(root, expected_source)
    fio_root = root / 'receipts' / 'fio'
    meta_root = root / 'receipts' / 'metadata'
    failure_path = root / 'receipts' / 'failures.jsonl'
    require(not failure_path.exists() or not failure_path.read_text().strip(),
            'harness failure receipts are present')
    trial_path = root / 'receipts' / 'trial-order.jsonl'
    trial_rows = [json.loads(line) for line in trial_path.read_text().splitlines() if line.strip()]
    samples = {}
    if mode == 'full':
        arms, fio_workloads, rep_count = FULL_FIO_ARMS, FULL_FIO, 5
        expected_fio = {'warmup-%s-r0.json' % arm for arm in arms}
        expected_fio.update('%s-%s-r%d.json' % (workload, arm, rep)
                            for arm in arms for workload in fio_workloads
                            for rep in range(1, rep_count + 1))
        expected_meta = {'%s-warmup.json' % arm for arm in arms}
        expected_meta.update('%s-r%d.json' % (arm, rep) for arm in FULL_META_ARMS
                             for rep in range(1, rep_count + 1))
        expected_trials = [(arm, 'warmup', 0) for arm in arms]
        for rep in range(1, rep_count + 1):
            ordered = list(arms) if rep % 2 else list(reversed(arms))
            for arm in ordered:
                expected_trials.extend((arm, workload, rep) for workload in FULL_WORKLOADS)
            uncached = ['vb-uncached', 'ssh377-uncached']
            if rep % 2 == 0:
                uncached.reverse()
            expected_trials.extend((arm, 'metadata', rep) for arm in uncached)
    else:
        arms, fio_workloads, rep_count = WRITE_ARMS, WRITE_WORKLOADS, 5
        expected_fio = {'%s-%s-r%d.json' % (workload, arm, rep)
                        for arm in arms for workload in fio_workloads
                        for rep in range(1, rep_count + 1)}
        expected_meta = set()
        expected_trials = None
        validate_trial_order(trial_rows, arms, rep_count)
        summary = load_json(root / 'receipts' / 'discovery-summary.json')
        require(summary.get('status') == 'all_commands_succeeded', 'selective driver status is unsuccessful')
        require(summary.get('requested_reps') == 5 and summary.get('completed_trials') == 30,
                'selective trial summary count mismatch')
        require(summary.get('failed_trials') == 0 and summary.get('skipped_trials') == 90,
                'selective failure/skip count mismatch')
        skips = [json.loads(line) for line in
                 (root / 'receipts' / 'discovery-skips.jsonl').read_text().splitlines() if line.strip()]
        require(len(skips) == 90, 'precisely 90 intentionally unselected operations must be recorded')
        require(all(row.get('status') == 'skipped' and row.get('reason') == 'workload_not_selected'
                    for row in skips), 'unexpected selective skip disposition')
    actual_fio = {p.name for p in fio_root.glob('*.json')}
    actual_meta = {p.name for p in meta_root.glob('*.json')}
    require(actual_fio == expected_fio, 'FIO receipt-set mismatch: missing=%s extra=%s' %
            (sorted(expected_fio - actual_fio), sorted(actual_fio - expected_fio)))
    require(actual_meta == expected_meta, 'metadata receipt-set mismatch')
    if expected_trials is not None:
        require([(row['arm'], row['workload'], row['rep']) for row in trial_rows] == expected_trials,
                'full trial-order does not exactly cover the configured matrix')
    for rep in range(1, rep_count + 1):
        for arm in arms:
            for workload in fio_workloads:
                doc = load_json(fio_root / ('%s-%s-r%d.json' % (workload, arm, rep)))
                samples[(arm, workload, rep)] = fio_samples(
                    doc, workload, mode, identity.get('async_io_engine'))
    for arm in (FULL_FIO_ARMS if mode == 'full' else WRITE_ARMS):
        for rep in range(1, rep_count + 1):
            if mode == 'full':
                doc = load_json(meta_root / ('%s-r%d.json' % (arm, rep)))
                for name, value in metadata_samples(doc, arm, rep, 'metadata').items():
                    samples[(arm, 'metadata.' + name, rep)] = value
    for arm in FULL_META_ARMS[-2:] if mode == 'full' else ():
        for rep in range(1, rep_count + 1):
            doc = load_json(meta_root / ('%s-r%d.json' % (arm, rep)))
            for name, value in metadata_samples(doc, arm, rep, 'metadata').items():
                samples[(arm, 'metadata.' + name, rep)] = value
    if mode == 'full':
        for arm in FULL_FIO_ARMS:
            warmup = load_json(fio_root / ('warmup-%s-r0.json' % arm))
            fio_samples(warmup, 'warmup', mode)
            metadata_samples(load_json(meta_root / ('%s-warmup.json' % arm)), arm, 0, 'warmup')
    expected_points = 5 * (len(FULL_FIO_ARMS) * (len(FULL_FIO) + len(META_PHASES)) +
                           (len(FULL_META_ARMS) - len(FULL_FIO_ARMS)) * len(META_PHASES)) \
        if mode == 'full' else len(WRITE_ARMS) * 2 * 5
    require(len(samples) == expected_points,
            'sample cardinality mismatch: got %d expected %d' % (len(samples), expected_points))
    units = {}
    for arm, workload, rep in samples:
        units[(arm, workload)] = 'MiB/s' if workload in fio_workloads else 'operations/s'
    aggregates = []
    for arm, workload in sorted(units):
        values = [samples[(arm, workload, rep)] for rep in range(1, rep_count + 1)]
        med = statistics.median(values)
        mean = statistics.fmean(values)
        aggregates.append({
            'arm': arm, 'workload': workload, 'unit': units[(arm, workload)],
            'repetitions': values, 'median': med, 'mean': mean,
            'minimum': min(values), 'maximum': max(values),
            'coefficient_of_variation': statistics.stdev(values) / mean,
        })
    aggregates.sort(key=lambda row: (row['workload'], row['arm']))
    stats = {(row['arm'], row['workload']): row for row in aggregates}
    comparisons = {}
    if mode == 'full':
        for workload in FULL_FIO + tuple('metadata.' + p for p in META_PHASES):
            candidate = stats[('vb', workload)]['median']
            cached = max(stats[(arm, workload)]['median'] for arm in ('ssh373', 'ssh377', 'ssh377x4'))
            comparisons[workload] = {
                'vbaurfs_median': candidate,
                'ssh377_default_median': stats[('ssh377', workload)]['median'],
                'best_cached_sshfs_median': cached,
                'ratio_to_ssh377_default': candidate / stats[('ssh377', workload)]['median'],
                'ratio_to_best_cached_sshfs': candidate / cached,
            }
            if workload.startswith('metadata.'):
                uncached_vb = stats[('vb-uncached', workload)]['median']
                uncached_ssh = stats[('ssh377-uncached', workload)]['median']
                comparisons[workload]['uncached_vbaurfs_median'] = uncached_vb
                comparisons[workload]['uncached_ssh377_median'] = uncached_ssh
                comparisons[workload]['ratio_of_uncached_vbaurfs_to_uncached_ssh377'] = uncached_vb / uncached_ssh
    else:
        for workload in WRITE_WORKLOADS:
            denominator = stats[('ssh377', workload)]['median']
            numerator = stats[('vb', workload)]['median']
            comparisons[workload] = {
                'unit': 'IOPS',
                'vbaurfs_median': numerator * (KIB_PER_MIB / 4.0),
                'ssh377_default_median': denominator * (KIB_PER_MIB / 4.0),
                'ratio_to_ssh377_default': numerator / denominator,
                'uncached_ssh377_median': stats[('ssh377-uncached', workload)]['median'] * (KIB_PER_MIB / 4.0),
            }
            comparisons[workload]['ratio_to_uncached_ssh377'] = (
                numerator / stats[('ssh377-uncached', workload)]['median'])
    result = {
        'schema': 1, 'mode': mode, 'source': identity,
        'repetitions_per_measurement': 5,
        'measurement_validation': {
            'mode': mode,
            'scalar_sample_count': len(samples),
            'fio_receipt_count': len(expected_fio),
            'metadata_receipt_count': len(expected_meta),
            'trial_order_count': len(trial_rows),
            'missing_or_extra_receipts': 0,
            'failed_fio_jobs': 0,
            'short_or_dropped_ios': 0,
            'unexpected_trial_count': 0,
            'metadata_payloads_verified_per_arm_rep': 2000,
            'payload_audit_scope': (
                'All metadata helper payloads are verified. Large-transfer FIO workloads are '
                'validated for successful completion and exact/positive I/O counts, not '
                'byte-for-byte content equivalence.'
            ),
            'write_semantics': (
                'write-buffered and random-write measurements have explicit end_fsync=0 and '
                'fsync_on_close=0. They measure successful write completion, not an explicit '
                'fsync-mediated stable-storage barrier. The tmpfs backend excludes rotating-disk '
                'latency; this is a server-reply protocol comparison.'
            ),
            'timing_caveat': (
                'Five alternating repetitions on shared hosts are reported as medians and ranges. '
                'No causal attribution or universal performance ranking is inferred.'
            ),
        },
        'aggregates': aggregates,
        'comparisons': comparisons,
    }
    if not validation_only:
        analysis = root / 'analysis'
        analysis.mkdir(exist_ok=True)
        (analysis / 'results.json').write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
        with (analysis / 'results.csv').open('w', newline='', encoding='ascii') as stream:
            writer = csv.DictWriter(stream, fieldnames=(
                'workload', 'arm', 'unit', 'median', 'minimum', 'maximum', 'mean',
                'coefficient_of_variation', 'repetitions'))
            writer.writeheader()
            for row in aggregates:
                writer.writerow(row)
        receipt_manifest(root)
    for workload in sorted(comparisons):
        row = comparisons[workload]
        if mode == 'full':
            print('%-29s vb=%12.3f ssh377=%12.3f best-cached=%12.3f ratio=%7.3fx' %
                  (workload, row['vbaurfs_median'], row['ssh377_default_median'],
                   row['best_cached_sshfs_median'], row['ratio_to_best_cached_sshfs']))
        else:
            print('%-29s vb=%10.1f IOPS ssh377=%10.1f IOPS ratio=%7.3fx uncached=%7.3fx' %
                  (workload, row['vbaurfs_median'], row['ssh377_default_median'],
                   row['ratio_to_ssh377_default'], row['ratio_to_uncached_ssh377']))
    print('validated: mode=%s samples=%d fio_receipts=%d metadata_receipts=%d trial_receipts=%d' %
          (mode, len(samples), len(expected_fio), len(expected_meta), len(trial_rows)))
    return result


def negative_control(root, mode):
    """Reject an injected nonzero FIO error using a real, completed receipt."""
    workload = 'write-buffered-1m' if mode == 'full' else 'randwrite-4k-qd1'
    target = root / 'receipts' / 'fio' / ('%s-vb-r1.json' % workload)
    payload = load_json(target)
    payload['jobs'][0]['error'] = 5
    try:
        fio_samples(payload, workload, mode)
    except ValueError as error:
        if 'FIO job error=5' not in str(error):
            raise AssertionError('negative control failed for the wrong reason: %s' % error)
    else:
        raise AssertionError('negative control accepted a failed FIO job')
    print('negative control: nonzero FIO job error rejected')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('artifact_root', type=Path)
    parser.add_argument('--mode', choices=('full', 'random-write'), required=True)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--negative-control', action='store_true')
    args = parser.parse_args()
    inspect(args.artifact_root.resolve(), args.mode, args.commit)
    if args.negative_control:
        negative_control(args.artifact_root.resolve(), args.mode)


if __name__ == '__main__':
    main()
