#!/usr/bin/env python3
"""Offline verification of both complete preserved comparison phases."""
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / 'SHA256SUMS'
COMMIT = '2206802faff498577bf7a0dddc5e817b6339a5db'
ARCHIVE_SHA256 = '3640a4c72fbb71f4334e85914e1a313dd267c4ec40562eeb7389dfb50122e936'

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
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def relative(path):
    return path.relative_to(ROOT).as_posix()


def files_on_disk():
    result = {}
    for path in ROOT.rglob('*'):
        require(not path.is_symlink(), 'bundle must not contain symlinks: %s' % relative(path))
        if path.is_dir():
            continue
        require(path.is_file(), 'unexpected non-regular bundle member: %s' % relative(path))
        name = relative(path)
        if name != 'SHA256SUMS':
            result[name] = sha256(path)
    return result


def read_manifest():
    rows = {}
    text = MANIFEST.read_text(encoding='ascii')
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        require(match is not None, 'invalid SHA256SUMS line')
        digest, name = match.groups()
        relative_path = PurePosixPath(name)
        require(not relative_path.is_absolute() and '..' not in relative_path.parts,
                'unsafe manifest path: %s' % name)
        require(name not in ('', '.', 'SHA256SUMS'), 'invalid manifest path: %s' % name)
        require(name not in rows, 'duplicate manifest path: %s' % name)
        rows[name] = digest
    return rows


def check_manifest():
    require(MANIFEST.is_file(), 'missing SHA256SUMS; bootstrap with --write-manifest')
    recorded = read_manifest()
    actual = files_on_disk()
    mismatched = set(actual) - set(recorded)
    mismatched.update(name for name in recorded.keys() & actual.keys()
                      if recorded[name] != actual[name])
    require(recorded == actual, 'whole-bundle hashes differ: missing=%s extra_or_changed=%s' %
            (sorted(set(recorded) - set(actual)), sorted(mismatched)))
    return len(recorded)


def write_manifest():
    rows = files_on_disk()
    MANIFEST.write_text(''.join('%s  %s\n' % (digest, name)
                               for name, digest in sorted(rows.items())), encoding='ascii')


def verify_sources_and_reports():
    phase_config = (('full', 205, 40, 240, 103, 515),
                    ('random-write', 30, 0, 30, 6, 30))
    source = None
    for phase, fio_count, metadata_count, trial_count, aggregates, scalar_count in phase_config:
        artifact = ROOT / 'artifacts' / phase
        identity = load_json(artifact / 'provenance.json')
        require(identity['source_commit'] == COMMIT, 'wrong source commit: %s' % phase)
        require(identity['source_archive_sha256'] == ARCHIVE_SHA256,
                'wrong source archive hash: %s' % phase)
        require(identity['session_root'] == '/dev/shm/vbaurfs-fresh-sshfs.Y4I3IMc4',
                'unexpected measured session root: %s' % phase)
        for field in ('vbaurfs_client_sha256', 'vbaurfs_server_sha256'):
            require(re.fullmatch(r'[0-9a-f]{64}', identity[field]) is not None,
                    'invalid binary identity: %s %s' % (phase, field))
        if source is None:
            source = identity
        else:
            require(identity == source, 'phase source identities differ')
        result = load_json(artifact / 'analysis' / 'results.json')
        require(result['mode'] == phase, 'phase mode mismatch: %s' % phase)
        require(result['source'] == identity, 'report source identity differs: %s' % phase)
        validation = result['measurement_validation']
        require(validation['fio_receipt_count'] == fio_count, 'FIO receipt count: %s' % phase)
        require(validation['metadata_receipt_count'] == metadata_count,
                'metadata receipt count: %s' % phase)
        require(validation['trial_order_count'] == trial_count, 'trial order count: %s' % phase)
        require(validation['missing_or_extra_receipts'] == 0, 'missing/extra receipts: %s' % phase)
        require(validation['failed_fio_jobs'] == 0, 'failed FIO jobs: %s' % phase)
        require(validation['short_or_dropped_ios'] == 0, 'short/dropped I/O: %s' % phase)
        require(validation['scalar_sample_count'] == scalar_count, 'scalar sample count: %s' % phase)
        require(len(result['aggregates']) == aggregates, 'aggregate count: %s' % phase)
        require(all(len(row['repetitions']) == 5 and row['unit'] for row in result['aggregates']),
                'aggregate must contain five samples and a unit: %s' % phase)
        require(len(result['comparisons']) == (17 if phase == 'full' else 2),
                'comparison workload count: %s' % phase)
        subprocess.run(['sha256sum', '--quiet', '-c', 'receipts-sha256.txt'],
                       cwd=artifact, check=True)
    return 545


def verify_queue_histograms():
    total = 0
    for phase, workloads, expected_count in (
            ('full', ('randread-4k-qd1', 'randread-4k-qd32'), 25),
            ('random-write', ('randwrite-4k-qd1', 'randwrite-4k-qd32'), 15)):
        for workload in workloads:
            depth = int(workload.rsplit('qd', 1)[1])
            paths = sorted((ROOT / 'artifacts' / phase / 'receipts' / 'fio').glob(workload + '-*.json'))
            require(len(paths) == expected_count, 'random-I/O receipt count: %s' % workload)
            for path in paths:
                jobs = load_json(path)['jobs']
                require(len(jobs) == 1, 'more than one random-I/O job: %s' % path)
                histogram = jobs[0].get('iodepth_level')
                require(isinstance(histogram, dict), 'missing actual depth histogram: %s' % path)
                peaks = [float(key) for key, value in histogram.items() if float(value) > 0]
                require(peaks and max(peaks) == depth,
                        'unexpected actual peak depth: %s (%s)' % (path, peaks))
                total += 1
    return total


def verify_programs_and_credentials():
    subprocess.run([sys.executable, 'artifacts/random-write/runtime/verify_random_writes.py',
                    'artifacts/random-write', '--include-uncached'], cwd=ROOT, check=True)
    for phase in ('full', 'random-write'):
        subprocess.run([sys.executable, 'analyze.py', 'artifacts/' + phase, '--mode', phase,
                        '--commit', COMMIT, '--negative-control'], cwd=ROOT, check=True)
    for path in ROOT.rglob('*'):
        require(not path.is_symlink(), 'bundle must not contain symlinks: %s' % relative(path))
        if path.is_file():
            require(path.name != 'token' and path.suffix not in ('.pem', '.key'),
                    'credential-shaped file in bundle: %s' % relative(path))


def main():
    if sys.argv[1:] not in ([], ['--write-manifest']):
        raise VerificationError('usage: verify.py [--write-manifest]')
    require(ROOT.name == '2206802f-sshfs-W4035v', 'unexpected bundle root name')
    if MANIFEST.exists() and '--write-manifest' not in sys.argv[1:]:
        check_manifest()
    samples = verify_sources_and_reports()
    depth_receipts = verify_queue_histograms()
    verify_programs_and_credentials()
    if '--write-manifest' in sys.argv[1:]:
        write_manifest()
    file_count = check_manifest()
    print(json.dumps({'status': 'verified', 'bundle_files': file_count,
                      'scalar_samples': samples, 'depth_histograms_verified': depth_receipts,
                      'source_commit': COMMIT}, sort_keys=True))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (VerificationError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print('verification failed: %s' % error, file=sys.stderr)
        sys.exit(1)
