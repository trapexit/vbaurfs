#!/usr/bin/env python3
"""Compare the complete source-bound vbaurfs/SSHFS battery without cherry-picking."""
import json
from pathlib import Path
import statistics
import sys

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
    '/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-redesign.WCJCCvJq/vbaurfs-direct.b2juHGx7/complete-comparison')
OUT = ROOT / 'analysis'
FIO = [
    'write-buffered-1m', 'read-buffered-1m', 'read-direct-1m',
    'write-fsync-1m', 'randread-4k-qd1', 'randread-4k-qd32',
    'multi-read-1m-x4', 'multi-write-1m-x4',
]
METADATA = [
    'mkdir', 'create_write_close', 'stat', 'open_read_close', 'chmod',
    'rename', 'readdir', 'unlink', 'rmdir',
]
FIO_ARMS = ('vb', 'ssh373', 'ssh377', 'ssh377x4', 'local')
OTHER_ARMS = ('vb-uncached', 'ssh377-uncached',)
ALL_ARMS = FIO_ARMS + OTHER_ARMS
SSH_CACHE = ('ssh373', 'ssh377', 'ssh377x4')


def values(label):
    root = ROOT / 'artifacts' / label / 'receipts'
    result = {}
    for arm in FIO_ARMS:
        for workload in FIO:
            row = []
            paths = sorted((root / 'fio').glob(workload + '-' + arm + '-r[1-5].json'))
            assert len(paths) == 5, (label, arm, workload, len(paths))
            for path in paths:
                payload = json.loads(path.read_text())
                jobs = payload['jobs']
                key = 'read' if workload.startswith(('read', 'randread', 'multi-read')) else 'write'
                total = 0
                for job in jobs:
                    assert not job['error'], (path, job.get('error'))
                    if 'bw_bytes' in job[key]:
                        total += int(job[key]['bw_bytes'])
                    else:
                        total += int(job[key]['bw'] * 1024)
                assert total > 0 and not job['error'], (path, total, job.get('error'))
                row.append(total / 1048576.0)
            result[(arm, workload)] = row
    for arm in ALL_ARMS:
        for rep in range(1, 6):
            path = root / 'metadata' / ('%s-r%d.json' % (arm, rep))
            payload = json.loads(path.read_text())
            assert payload['status'] == 'ok' and payload['payloads_verified'] == 2000
            assert payload['files'] == 2000 and payload['directories'] == 40
            expected = {row['workload']: row for row in payload['workloads']}
            assert set(expected) == set(METADATA), (path, set(expected))
            for workload in METADATA:
                assert expected[workload]['operations_per_second'] > 0
                result.setdefault((arm, 'metadata.' + workload), []).append(
                    float(expected[workload]['operations_per_second']))
    return result


def medians(rows):
    return {key: statistics.median(values) for key, values in rows.items()}


def main():
    baseline = values('baseline15-full')
    candidate = values('direct01-full')
    assert len(baseline) == len(candidate) == len(ALL_ARMS) * 9 + len(FIO_ARMS) * 8 == 103
    bm, cm = medians(baseline), medians(candidate)
    table = []
    for workload in FIO + ['metadata.' + name for name in METADATA]:
        allowed = SSH_CACHE
        best_arm = max(allowed, key=lambda arm: bm[(arm, workload)])
        best = bm[(best_arm, workload)]
        row = {
            'workload': workload,
            'baseline': bm[('vb', workload)],
            'candidate': cm[('vb', workload)],
            'baseline_values': baseline[('vb', workload)],
            'candidate_values': candidate[('vb', workload)],
            'strongest_sshfs_arm': best_arm,
            'strongest_sshfs': best,
            'candidate_over_sshfs': cm[('vb', workload)] / best,
            'candidate_over_baseline': cm[('vb', workload)] / bm[('vb', workload)],
        }
        table.append(row)
    assert len(table) == 17
    uncached = {
        workload: cm[('vb-uncached', 'metadata.' + workload)] /
                  bm[('ssh377-uncached', 'metadata.' + workload)]
        for workload in METADATA
    }
    engagement_path = ROOT / 'artifacts' / 'direct01-engage' / 'server-metrics.csv'
    direct = {}
    for line in engagement_path.read_text().splitlines():
        fields = line.split(',')
        if len(fields) >= 4 and fields[0] == 'counter' and fields[1].endswith('.direct_frames'):
            direct[fields[1]] = int(fields[3])
    assert direct and sum(direct.values()) > 0, direct
    report = {
        'schema': 1,
        'repetitions': 5,
        'metric_count': len(table),
        'units': {'fio': 'MiB/s aggregate (sum of per-job bw; fallback bw*1024)',
                  'metadata': 'operations/s'},
        'candidate_wins': sum(row['candidate'] > row['strongest_sshfs'] for row in table),
        'baseline_wins': sum(row['baseline'] > row['strongest_sshfs'] for row in table),
        'all_17_win': all(row['candidate'] > row['strongest_sshfs'] for row in table),
        'uncached_metadata_all_win': all(ratio > 1 for ratio in uncached.values()),
        'uncached_metadata_over_ssh377_uncached': uncached,
        'engagement_direct_frames': direct,
        'table': table,
    }
    OUT.mkdir(exist_ok=True)
    (OUT / 'comparison.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')

    def display_rate(workload, value):
        # These two workloads use 4 KiB reads: 1 MiB/s equals 256 reads/s.
        return value * 256.0 if workload.startswith('randread-4k-') else value

    ssh_labels = {'ssh373': '3.7.3', 'ssh377': '3.7.7', 'ssh377x4': '3.7.7 x4'}
    lines = [
        '| Workload | Unit | Baseline vbaurfs | Direct-response vbaurfs | Best SSHFS arm | Best SSHFS | Direct / SSHFS (x) | Direct / baseline (x) | Observed result |',
        '|---|---|---:|---:|---|---:|---:|---:|---|',
    ]
    for row in table:
        workload = row['workload']
        unit = 'reads/s' if workload.startswith('randread-4k-') else (
            'MiB/s' if workload in FIO else 'operations/s')
        lines.append('| `%s` | %s | %.3f | %.3f | %s | %.3f | %.4f | %.4f | %s |' % (
            workload, unit,
            display_rate(workload, row['baseline']),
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
        lines.append('| `%s` | %.3f | %.3f | %.4f | %s |' % (
            workload, candidate_value, ssh_value, uncached[workload],
            'above' if candidate_value > ssh_value else 'below'))
    (OUT / 'comparison.md').write_text('\n'.join(lines) + '\n')

    print('%-30s %12s %12s %12s %8s %8s' % ('workload', 'baseline', 'candidate', 'best-sshfs', 'vs-ssh', 'vs-base'))
    for row in table:
        print('%-30s %12.2f %12.2f %12.2f %7.1f%% %7.1f%%' % (
            row['workload'], row['baseline'], row['candidate'], row['strongest_sshfs'],
            100 * row['candidate_over_sshfs'], 100 * row['candidate_over_baseline']))
    print('wins: candidate=%d/17 baseline=%d/17 uncached-metadata=%d/9' % (
        report['candidate_wins'], report['baseline_wins'], sum(v > 1 for v in uncached.values())))
    print('direct-frame engagement:', json.dumps(direct, sort_keys=True))
    print('receipt:', OUT / 'comparison.json')
    return 0 if report['all_17_win'] and report['uncached_metadata_all_win'] else 1


if __name__ == '__main__':
    sys.exit(main())
