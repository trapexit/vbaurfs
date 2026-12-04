#!/usr/bin/env python3
"""Summarize the guarded fallocate A/B without conflating FIO and wrapper rates."""
import hashlib
import json
from pathlib import Path
import statistics
import sys

MIB = 1024 * 1024

def median(values):
    return statistics.median(values)

def main():
    receipts = Path(sys.argv[1]).resolve()
    rows = [json.loads(line) for line in (receipts / 'trial-order.jsonl').read_text().splitlines() if line]
    samples = {}
    for row in rows:
        if row['workload'] != 'multi-write-1m-x4':
            raise ValueError(row)
        arm = row['arm']
        rep = row['rep']
        target, variant = arm.rsplit('-', 1)
        if target not in {'vb', 'ssh377x4'} or variant not in {'keep', 'none'}:
            raise ValueError(row)
        receipt = receipts / 'fio' / Path(row['output']).name
        report = json.loads(receipt.read_text())
        wrapper_s = (row['end_epoch_ns'] - row['start_epoch_ns']) / 1e9
        written = sum(job['write']['io_bytes'] for job in report['jobs'])
        max_runtime_s = max(job['write']['runtime'] for job in report['jobs']) / 1000
        aggregate_mibs = sum(job['write']['bw_bytes'] for job in report['jobs']) / MIB
        job_mean_ms = [job['write']['lat_ns']['mean'] / 1e6 for job in report['jobs']]
        job_p95_ms = [job['write']['clat_ns']['percentile']['95.000000'] / 1e6 for job in report['jobs']]
        sample = {
            'rep': rep,
            'receipt': str(receipt),
            'receipt_sha256': hashlib.sha256(receipt.read_bytes()).hexdigest(),
            'fio_job_options': report['jobs'][0]['job options'],
            'bytes': written,
            'wrapper_s': wrapper_s,
            'complete_mibs': written / MIB / wrapper_s,
            'fio_aggregate_mibs': aggregate_mibs,
            'max_job_runtime_s': max_runtime_s,
            'residual_s': wrapper_s - max_runtime_s,
            'median_job_mean_latency_ms': median(job_mean_ms),
            'median_job_p95_latency_ms': median(job_p95_ms),
        }
        samples.setdefault((target, variant), []).append(sample)
    if len(rows) != 20 or any(len(values) != 5 for values in samples.values()):
        raise ValueError('Expected four variants with five paired repetitions')
    result = {'samples': {f'{target}-{variant}': values for (target, variant), values in samples.items()}, 'variants': {}, 'paired_none_vs_keep': {}}
    for key, values in samples.items():
        values.sort(key=lambda item: item['rep'])
        result['variants'][f'{key[0]}-{key[1]}'] = {
            field: median([item[field] for item in values])
            for field in ('wrapper_s', 'complete_mibs', 'fio_aggregate_mibs',
                          'max_job_runtime_s', 'residual_s',
                          'median_job_mean_latency_ms', 'median_job_p95_latency_ms')
        }
    for target in ('vb', 'ssh377x4'):
        pairs = list(zip(samples[(target, 'keep')], samples[(target, 'none')]))
        result['paired_none_vs_keep'][target] = {
            'complete_rate_ratios': [none['complete_mibs'] / keep['complete_mibs'] for keep, none in pairs],
            'fio_aggregate_ratios': [none['fio_aggregate_mibs'] / keep['fio_aggregate_mibs'] for keep, none in pairs],
            'residual_reduction_keep_minus_none_s': [keep['residual_s'] - none['residual_s'] for keep, none in pairs],
        }
    result['note'] = 'Residual is wrapper duration minus the longest reported FIO job runtime, not a proven contiguous teardown interval. Medians are descriptive; this is not a significance test. Metrics are on for all these variants and must not be compared absolutely with the metrics-off baseline.'
    result['schema'] = 1
    out = receipts / 'fallocate-analysis.json'
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    print('ANALYSIS=' + str(out))
    for target, stats in result['variants'].items():
        print('{0} complete={1[complete_mibs]:.3f} MiB/s fio_sum={1[fio_aggregate_mibs]:.3f} MiB/s residual={1[residual_s]:.3f}s wrapper={1[wrapper_s]:.3f}s'.format(target, stats))
    for target, stats in result['paired_none_vs_keep'].items():
        print('{0} none/keep complete_medians={1} residual_reduction_s={2}'.format(
            target,
            ','.join('{:.4f}'.format(value) for value in stats['complete_rate_ratios']),
            ','.join('{:.3f}'.format(value) for value in stats['residual_reduction_keep_minus_none_s'])))

if __name__ == '__main__':
    main()
