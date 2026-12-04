#!/usr/bin/env python3
"""Summarize the two complete inline/control FIO+metadata evidence trees.

The normal replay under raw/LABEL/receipts is deliberately the same layout as
compare_full_results.py.  That preserved parser is reused for measured samples;
this file adds source/binary bindings, completion evidence, and both-leg
references without treating the chronological blocks as alternating A/B trials.
"""
import argparse
import hashlib
import importlib.util
import json
import re
import statistics
from pathlib import Path

CLIENT_SHA = '6e8910dfea95197053e9f7988885a92fa983b3300987c34077e566803bafe0d2'
SERVER_SHAS = {
    'control': 'f8d955bb80225d6bccdde664dcab989b4730bb9bb1b0f33441957642ebf0de7d',
    'inline': '596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1',
}


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def key_values(path):
    result = {}
    for line in path.read_text().splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            if key not in result:
                result[key] = value
    return result


def require(condition, message):
    if not condition:
        raise ValueError(message)


def bind_provenance(full, label):
    kind = label.removesuffix('-full')
    require(kind in SERVER_SHAS, 'unknown source label: %s' % label)
    directory = full / label / 'provenance'
    inputs = key_values(directory / 'inputs.txt')
    require(inputs.get('mode') == 'full' and inputs.get('source_dir') == kind,
            'source invocation mismatch: %s' % label)
    source_tar = directory / 'current-source.tar'
    recorded_tar_sha = (directory / 'current-source.tar.sha256').read_text().split()[0]
    require(sha256(source_tar) == recorded_tar_sha, 'source archive digest: %s' % label)
    client_rows = (directory / 'current-client-source-and-binaries.sha256').read_text().splitlines()
    client_shas = [line.split()[0] for line in client_rows
                   if line.split()[1].endswith('/%s/build/vbaurfs-client' % kind)]
    require(client_shas == [CLIENT_SHA], 'client identity: %s: %r' % (label, client_shas))
    server_path = directory / 'server-binary-and-build-log.txt'
    server_shas = [line.split()[0] for line in server_path.read_text().splitlines()
                   if re.fullmatch(r'[0-9a-f]{64}  .*/%s/build/vbaurfs-server' % kind, line)]
    require(server_shas == [SERVER_SHAS[kind]], 'server identity: %s: %r' % (label, server_shas))
    require((full / label / 'harness-logs' / (label + '.exit-status.txt')).read_text() == '0\n',
            'harness status: %s' % label)
    marker = ('COMPARISON_COMPLETE label=%s mode=full root=%s' %
              (label, inputs['run_root']))
    require(marker in (full / label / 'controller.log').read_text(),
            'validated completion marker: %s' % label)
    require((full / label / 'run-root.txt').read_text().strip() == inputs['run_root'],
            'captured run root: %s' % label)
    outer_status = full / label / 'exit-status.txt'
    # The preserved driver's EXIT-trap status was not persisted in this run.
    # Do not substitute stdout or manufacture a replacement status file.
    if outer_status.is_file():
        require(outer_status.read_text() == '0\n', 'outer driver status: %s' % label)
    return {'label': label, 'source_dir': kind, 'source_tar_sha256': recorded_tar_sha,
            'client_sha256': CLIENT_SHA, 'server_sha256': SERVER_SHAS[kind],
            'persisted_harness_exit_status': 0,
            'validated_completion_marker': marker,
            'outer_exit_trap_status_present': outer_status.is_file()}


def validate_receipt_set(raw, label, comparison, verifier):
    receipts = raw / label / 'receipts'
    fio = list((receipts / 'fio').glob('*.json'))
    metadata = list((receipts / 'metadata').glob('*.json'))
    require(len(fio) == 205 and len(metadata) == 40,
            'complete receipt count: %s: %d fio/%d metadata' % (label, len(fio), len(metadata)))
    for path in fio:
        payload = json.loads(path.read_text())
        require(isinstance(payload.get('jobs'), list) and payload['jobs'],
                'empty fio jobs: %s' % path)
        require(all(job.get('error') == 0 for job in payload['jobs']), 'fio error: %s' % path)
    for path in metadata:
        payload = json.loads(path.read_text())
        require(payload.get('status') == 'ok', 'metadata failure: %s' % path)
    measured = comparison.values(label)
    require(len(measured) == 103, 'metric census: %s' % label)
    for arm in comparison.FIO_ARMS:
        warmup = receipts / 'fio' / ('warmup-%s-r0.json' % arm)
        require(warmup in fio, 'missing warmup: %s' % warmup)
        verifier.metadata_values(receipts / 'metadata' / ('%s-warmup.json' % arm),
                                 arm + '-warmup', files=100, directories=4)

    # Match the primary Class A methodology: include process setup and any
    # requested final sync by using external timestamps, not FIO's bw fields.
    gib = 1024 * 1024 * 1024
    expected_bytes = {
        'warmup': 128 * 1024 * 1024,
        'write-buffered-1m': 2 * gib,
        'read-buffered-1m': 2 * gib,
        'read-direct-1m': 2 * gib,
        'write-fsync-1m': gib,
        'randread-4k-qd1': 10000 * 4096,
        'randread-4k-qd32': 10000 * 4096,
        'multi-read-1m-x4': 2 * gib,
        'multi-write-1m-x4': 2 * gib,
    }
    direction = {name: 'read' if name.startswith(('read', 'randread', 'multi-read'))
                 else 'write' for name in expected_bytes}
    trials = [json.loads(line) for line in
              (receipts / 'trial-order.jsonl').read_text().splitlines() if line.strip()]
    require(len(trials) == 240, 'trial-order count: %s' % label)
    index = {}
    for trial in trials:
        require(trial['end_epoch_ns'] > trial['start_epoch_ns'] > 0,
                'invalid external trial interval: %s' % label)
        key = (trial['arm'], trial['workload'], trial['rep'])
        require(key not in index, 'duplicate trial: %s: %r' % (label, key))
        index[key] = trial
    expected_trials = {(arm, name, rep) for arm in comparison.FIO_ARMS
                       for name in expected_bytes
                       for rep in ([0] if name == 'warmup' else range(1, 6))}
    require({key for key in index if key[1] in expected_bytes} == expected_trials,
            'FIO trial census/order: %s' % label)
    for arm in comparison.FIO_ARMS:
        for workload in comparison.FIO:
            measured[(arm, workload)] = []
    for (arm, workload, rep), trial in index.items():
        if workload not in expected_bytes:
            continue
        path = receipts / 'fio' / Path(trial['output']).name
        require(path in fio, 'trial output binding: %s' % path)
        payload = json.loads(path.read_text())
        jobs = payload['jobs']
        count = sum(int(job[direction[workload]]['io_bytes']) for job in jobs)
        require(count == expected_bytes[workload], 'transferred bytes: %s: %r' %
                (path, (workload, count, expected_bytes[workload])))
        elapsed = (trial['end_epoch_ns'] - trial['start_epoch_ns']) / 1e9
        rate = count / 1048576 / elapsed
        require(rate > 0, 'nonpositive external FIO rate: %s' % path)
        if workload != 'warmup':
            measured[(arm, workload)].append(rate)
    return measured


def build_comparison(bundle, comparison, verifier):
    """Validate both full legs and return the complete report and its Markdown."""
    raw = bundle / 'artifacts'
    full = bundle / 'full'
    tool = Path(__file__).resolve().parent
    comparison.ROOT = bundle
    comparison.OUT = bundle / 'analysis'
    bindings = {label: bind_provenance(full, label) for label in ('control-full', 'inline-full')}
    control = validate_receipt_set(raw, 'control-full', comparison, verifier)
    inline = validate_receipt_set(raw, 'inline-full', comparison, verifier)
    bm, cm = comparison.medians(control), comparison.medians(inline)
    rows = []
    for workload in comparison.FIO + ['metadata.' + name for name in comparison.METADATA]:
        def best(values):
            arm = max(comparison.SSH_CACHE, key=lambda candidate: values[(candidate, workload)])
            return arm, values[(arm, workload)]
        bc_arm, bc = best(bm)
        bi_arm, bi = best(cm)
        strongest = max(bc, bi)
        rows.append({'workload': workload,
                     'control': bm[('vb', workload)], 'inline': cm[('vb', workload)],
                     'control_repetitions': control[('vb', workload)],
                     'inline_repetitions': inline[('vb', workload)],
                     'control_sshfs_arm': bc_arm, 'control_sshfs': bc,
                     'inline_sshfs_arm': bi_arm, 'inline_sshfs': bi,
                     'strongest_sshfs_both_legs': strongest,
                     'control_over_its_sshfs': bm[('vb', workload)] / bc,
                     'inline_over_its_sshfs': cm[('vb', workload)] / bi,
                     'inline_over_strongest_sshfs_both_legs': cm[('vb', workload)] / strongest,
                     'inline_over_control': cm[('vb', workload)] / bm[('vb', workload)]})
    uncached = []
    for workload in comparison.METADATA:
        name = 'metadata.' + workload
        bc = bm[('ssh377-uncached', name)]
        bi = cm[('ssh377-uncached', name)]
        uncached.append({'workload': name, 'control': bm[('vb-uncached', name)],
                         'inline': cm[('vb-uncached', name)],
                         'control_sshfs_uncached': bc, 'inline_sshfs_uncached': bi,
                         'control_over_same_leg_sshfs': bm[('vb-uncached', name)] / bc,
                         'inline_over_same_leg_sshfs': cm[('vb-uncached', name)] / bi,
                         'inline_over_strongest_sshfs_both_legs':
                             cm[('vb-uncached', name)] / max(bc, bi)})
    report = {'schema': 1, 'labels': ('control-full', 'inline-full'),
              'repetitions_per_full_leg': 5,
              'comparison_scope': 'Two chronological full blocks; not an alternating causal A/B matrix',
              'reference_policy': 'Per-workload strongest cached SSHFS arm, separately per leg and conservatively across both legs',
              'fio_rate_method': 'Verified transferred bytes / external nanosecond wall time, aggregated across fio jobs; internal FIO bw fields are not used',
              'metadata_rate_method': 'Preserved metadata parser operations/s and payload verification',
              'units': {'fio': 'MiB/s aggregated across fio jobs', 'metadata': 'operations/s',
                        'randread-4k-qd1': 'MiB/s in reports and samples; displayed 4 KiB reads/s = MiB/s * 256',
                        'randread-4k-qd32': 'MiB/s in reports and samples; displayed 4 KiB reads/s = MiB/s * 256'},
              'provenance': bindings,
              'reference_parser_sha256': sha256(tool / 'reference-compare-full-results.py'),
              'reference_verifier_sha256': sha256(tool / 'reference-verify.py'),
              'metric_count_per_leg': 103, 'fio_receipts_per_leg': 205,
              'metadata_receipts_per_leg': 40,
              'inline_wins_same_leg': sum(row['inline'] > row['inline_sshfs'] for row in rows),
              'inline_wins_strongest_both_legs': sum(row['inline'] > row['strongest_sshfs_both_legs'] for row in rows),
              'control_wins_strongest_both_legs': sum(row['control'] > row['strongest_sshfs_both_legs'] for row in rows),
              'inline_uncached_wins_same_leg': sum(row['inline_over_same_leg_sshfs'] > 1 for row in uncached),
              'inline_uncached_wins_strongest_both_legs': sum(row['inline_over_strongest_sshfs_both_legs'] > 1 for row in uncached),
              'table': rows, 'uncached': uncached}
    def display(workload, value):
        return value * 256 if workload.startswith('randread-4k-') else value
    labels = {'ssh373': '3.7.3', 'ssh377': '3.7.7', 'ssh377x4': '3.7.7 x4'}
    lines = ['FIO rates use verified transferred bytes divided by external nanosecond wall time, aggregated across jobs; FIO internal bw fields are not used for these rates. Metadata uses the preserved operations/s parser.', '',
             'The 17 comparisons use five repetitions per full leg. Random-read values below are 4 KiB reads/s; all other FIO values are MiB/s. SSHFS references are selected per workload, not one overall winner.', '',
             '| Workload | Unit | Control vb | Inline vb | Control best SSHFS | Inline best SSHFS | Inline / strongest SSHFS across both legs | Inline / control |',
             '|---|---|---:|---:|---:|---:|---:|---:|']
    for row in rows:
        workload = row['workload']
        unit = 'reads/s' if workload.startswith('randread-4k-') else ('MiB/s' if workload in comparison.FIO else 'ops/s')
        lines.append('| `%s` | %s | %.3f | %.3f | %s %.3f | %s %.3f | %.4f | %.4f |' % (
            workload, unit, display(workload, row['control']), display(workload, row['inline']),
            labels[row['control_sshfs_arm']], display(workload, row['control_sshfs']),
            labels[row['inline_sshfs_arm']], display(workload, row['inline_sshfs']),
            row['inline_over_strongest_sshfs_both_legs'], row['inline_over_control']))
    lines.extend(['', 'The uncached metadata control is compared against ssh377-uncached. It is not mixed into the cached-SSHFS reference.', '',
                  '| Metadata operation | Control vb-uncached ops/s | Inline vb-uncached ops/s | Control SSHFS uncached | Inline SSHFS uncached | Inline / strongest uncached SSHFS across both legs |',
                  '|---|---:|---:|---:|---:|---:|'])
    for row in uncached:
        lines.append('| `%s` | %.3f | %.3f | %.3f | %.3f | %.4f |' % (
            row['workload'], row['control'], row['inline'], row['control_sshfs_uncached'],
            row['inline_sshfs_uncached'], row['inline_over_strongest_sshfs_both_legs']))
    return report, '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--bundle', required=True, type=Path,
                        help='bundle containing artifacts/ and full/')
    args = parser.parse_args()
    bundle = args.bundle.resolve()
    tool = Path(__file__).resolve().parent
    comparison = load_module(tool / 'reference-compare-full-results.py', 'reference_comparison')
    verifier = load_module(tool / 'reference-verify.py', 'reference_verification')
    report, markdown = build_comparison(bundle, comparison, verifier)
    out = bundle / 'analysis'
    out.mkdir(exist_ok=True)
    (out / 'full-comparison.json').write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    (out / 'full-comparison.md').write_text(markdown)
    print('full receipts: 205 FIO + 40 metadata per leg; 103 workload-arm metrics x 5 per leg')
    for row in report['table']:
        print('%-30s control=%.3f inline=%.3f sshfs_control=%.3f sshfs_inline=%.3f inline_ratio=%.4f' % (
            row['workload'], row['control'], row['inline'], row['control_sshfs'], row['inline_sshfs'],
            row['inline_over_strongest_sshfs_both_legs']))
    print('inline wins: same-leg %d/17; strongest across both legs %d/17; uncached same-leg %d/9; uncached across both legs %d/9' % (
        report['inline_wins_same_leg'], report['inline_wins_strongest_both_legs'],
        report['inline_uncached_wins_same_leg'], report['inline_uncached_wins_strongest_both_legs']))


if __name__ == '__main__':
    main()
