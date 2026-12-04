#!/usr/bin/env python3
"""Synthetic controls for analyze-paired-client.py; never real measurements."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

scratch = Path(sys.argv[1])
analyzer = scratch / 'tools/analyze-paired-client.py'
root = scratch / 'analyzer-control-v3'
root.mkdir()
receipts = root / 'receipts'
(receipts / 'fio').mkdir(parents=True)
digests = {}
for size in (512 * 1024**2, 2 * 1024**3):
    digest = hashlib.sha256()
    for _ in range(size // 1024**2):
        digest.update(b'\x5a' * 1024**2)
    digests[size] = digest.hexdigest()
rows = []
backend = []
fio_warning = 'fio: multiple writers may overwrite blocks that belong to other jobs. This can cause verification failures.'
for arm in ('control', 'candidate', 'placebo'):
    filename = f'warmup-{arm}-r0.json'
    rows.append({'arm': arm, 'workload': 'warmup', 'rep': 0,
                 'output': '/remote/receipts/fio/' + filename})
    (receipts / 'fio' / filename).write_text(
        (fio_warning + '\n' if arm == 'control' else '') +
        json.dumps({'jobs': [{'error': 0, 'write': {'io_bytes': 32*1024**2}}] * 4}))
for study in ('actual', 'placebo'):
    counterpart = 'candidate' if study == 'actual' else 'placebo'
    for rep in range(1, 10):
        arms = ('control', counterpart) if rep % 2 else (counterpart, 'control')
        for kind in ('single', 'multi'):
            for arm in arms:
                filename = f'{study}-{kind}-{arm}-r{rep}.json'
                wall_ns = 97000000 if arm == 'candidate' else 100000000
                if arm == 'placebo':
                    wall_ns = 101000000 if rep % 2 else 99000000
                rows.append({'arm': arm, 'workload': f'{study}-{kind}', 'rep': rep,
                             'output': '/remote/receipts/fio/' + filename,
                             'start_epoch_ns': 1000000000,
                             'end_epoch_ns': 1000000000 + wall_ns,
                             'loadavg': '0.10 0.20 0.30'})
                job_count = 1 if kind == 'single' else 4
                file_bytes = 2*1024**3 if kind == 'single' else 512*1024**2
                jobs = [{'error': 0, 'usr_cpu': 1.0, 'sys_cpu': 1.0,
                         'write': {'io_bytes': file_bytes, 'bw_bytes': 1.0,
                                   'total_ios': file_bytes // 1024**2}}
                        for _ in range(job_count)]
                (receipts / 'fio' / filename).write_text(json.dumps({'jobs': jobs}))
                for job in range(job_count):
                    backend.append({'path': f'{study}-{arm}-{kind}-r{rep}.{job}.bin',
                                    'bytes': file_bytes, 'expected_value': 0x5a,
                                    'sha256': digests[file_bytes]})
(receipts / 'trial-order.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in rows))
(receipts / 'pattern-verify.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in backend))

def invoke(name):
    return subprocess.run([sys.executable, str(analyzer), str(receipts), str(root / name)],
                          text=True, capture_output=True)

run = invoke('report')
assert run.returncode == 0, run.stderr
result = json.loads(run.stdout)
assert result['metadata']['fio_trials'] == 72
assert result['metadata']['pattern_verified_backend_files'] == 180
assert result['metadata']['fio_diagnostic_prefixes'] == [['warmup-control-r0.json', fio_warning]]
assert all(item['verdict'] == 'DEMONSTRATED_GAIN' for item in result['workloads'].values())
print('SYNTHETIC_ANALYZER_VALID_FIXTURE_PASS')

warmup_path = receipts / 'fio/warmup-control-r0.json'
warmup_valid = warmup_path.read_text()
warmup_path.write_text('unsupported diagnostic prefix\n' + warmup_valid)
run = invoke('bad-prefix')
assert run.returncode != 0 and 'unsupported diagnostic prefix' in run.stderr
print('SYNTHETIC_ANALYZER_UNKNOWN_PREFIX_REJECTED')
warmup_path.write_text(warmup_valid)

bad = [dict(row) for row in backend]
bad[0]['sha256'] = '0' * 64
(receipts / 'pattern-verify.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in bad))
run = invoke('bad-hash')
assert run.returncode != 0 and 'sha256' in run.stderr
print('SYNTHETIC_ANALYZER_BAD_BACKEND_DIGEST_REJECTED')
(receipts / 'pattern-verify.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in backend))

path = receipts / 'fio/actual-multi-control-r1.json'
bad_jobs = json.loads(path.read_text())
bad_jobs['jobs'].pop()
path.write_text(json.dumps(bad_jobs))
run = invoke('bad-job')
assert run.returncode != 0 and "('actual', 'multi', 'control', 1), 3" in run.stderr
print('SYNTHETIC_ANALYZER_INCOMPLETE_FIO_JOB_REJECTED')
print('SYNTHETIC_FIXTURES_ONLY_NOT_MEASUREMENTS')
