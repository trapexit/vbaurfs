#!/usr/bin/env python3
"""Validate and summarize one source-pinned append ABBA batch.

The input layout is the one produced by run-inline-abba.sh.  This intentionally
rejects a batch whose case labels or nominal configuration disagree with the
actual microprobe results.  It does not turn a desired performance direction
into a passing condition.
"""
import argparse
import hashlib
import json
import re
import shlex
import statistics
import tarfile
from pathlib import Path

ARMS = ('vb', 'ssh377', 'ssh377x4', 'ssh377-uncached')
KINDS = ('control', 'inline')
BLOCK_BYTES = tuple(16384 * i for i in range(1, 5))
PAYLOAD_BYTES = 64 * 1024 * 1024
CLIENT_SHA = '6e8910dfea95197053e9f7988885a92fa983b3300987c34077e566803bafe0d2'
SERVER_SHAS = {
    'control': 'f8d955bb80225d6bccdde664dcab989b4730bb9bb1b0f33441957642ebf0de7d',
    'inline': '596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def parse_key_values(path):
    result = {}
    for line in path.read_text().splitlines():
        for token in shlex.split(line):
            if '=' not in token:
                continue
            key, value = token.split('=', 1)
            require(key not in result, 'duplicate key %s in %s' % (key, path))
            result[key] = value
    return result


def result_fields(path):
    text = path.read_text()
    require(text.startswith('RESULT mode=append '), 'bad result signature: %s' % path)
    return parse_key_values(path)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def validate(root, tag, marker, controller_log):
    require(re.fullmatch(r'[0-9]{8}T[0-9]{6}-[0-9]+-[0-9]+', tag) is not None,
            'invalid batch tag')
    require((root / marker).read_text().strip() == tag, 'batch acceptance marker mismatch')
    samples = []
    bindings = {}
    tools = {}
    case_digests = {}
    sequence = (('inline', 1), ('control', 1), ('control', 2), ('inline', 2),
                ('control', 3), ('inline', 3), ('inline', 4), ('control', 4))
    expected_passes = ['ab-%s-r%d-%s' % (kind, case, tag) for kind, case in sequence]
    for kind in KINDS:
        for case in range(1, 5):
            mode = 'ab-%s-r%d-%s' % (kind, case, tag)
            case_dir = root / mode
            children = [path for path in case_dir.iterdir() if path.is_dir()]
            require(len(children) == 1 and children[0].name.startswith(mode + '-'),
                    'ambiguous timestamped case directory: %s' % mode)
            run = children[0]
            cfg = parse_key_values(run / 'config.txt')
            expected_block = BLOCK_BYTES[case - 1]
            expected_iterations = PAYLOAD_BYTES // expected_block
            expected_size = expected_iterations * expected_block
            require(cfg.get('mode') == mode and cfg.get('reps') == '3',
                    'case configuration mismatch: %s' % mode)
            require(cfg.get('block_bytes') == str(expected_block) and
                    cfg.get('iterations') == str(expected_iterations) and
                    cfg.get('metrics') == '0',
                    'wrong block/iteration/metrics configuration: %s '
                    '(expected block=%d iterations=%d metrics=0; actual block=%s iterations=%s metrics=%s)' %
                    (mode, expected_block, expected_iterations, cfg.get('block_bytes'),
                     cfg.get('iterations'), cfg.get('metrics')))
            require(cfg.get('client', '').endswith('/control-client'),
                    'unexpected client: %s' % mode)
            require(cfg.get('server', '').endswith('/%s-server' % kind),
                    'unexpected server: %s' % mode)
            driver = (root / (mode + '.driver.log')).read_text()
            require('APPEND_PROBE_PASS arms=4 reps=3 block=%d iterations=%d' %
                    (expected_block, expected_iterations) in driver,
                    'missing probe completion: %s' % mode)
            cleanup = (run / 'cleanup-status.txt').read_text().splitlines()
            require(cleanup in (['rc=0', 'cleanup complete'],
                                ['rc=0', 'LEFTOVER SERVER', 'cleanup complete']),
                    'bad cleanup: %s: %r' % (mode, cleanup))
            # A stale server in the old ps snapshot is only accepted when the
            # controller log's exact-pid pidfd wait is also verified below.
            for filename, role in (('client-input-hashes.txt', 'client'),
                                   ('server-input-hashes.txt', 'server')):
                for line in (run / filename).read_text().splitlines():
                    digest, binary = line.split()
                    if role == 'client' and binary.endswith('/control-client'):
                        bindings.setdefault('client', set()).add(digest)
                    elif role == 'server' and binary.endswith(('/control-server', '/inline-server')):
                        bindings.setdefault(kind, set()).add(digest)
                        require(binary.endswith('/%s-server' % kind),
                                'server-kind binding: %s: %s' % (mode, binary))
                    elif binary.endswith('networkfs-microprobe'):
                        tools.setdefault('microprobe', set()).add(digest)
                    elif binary.endswith('run-append-probe.sh'):
                        tools.setdefault('helper', set()).add(digest)
                    elif binary.endswith('/sshfs'):
                        tools.setdefault('sshfs', set()).add(digest)
            expectation = parse_key_values(run / 'content-expectation.txt')
            require(expectation['expected_bytes'] == str(expected_size),
                    'wrong content length: %s' % mode)
            content_sha = expectation['expected_sha256']
            require(re.fullmatch(r'[0-9a-f]{64}', content_sha) is not None,
                    'invalid content hash: %s' % mode)
            rows = [json.loads(line) for line in
                    (run / 'trials.jsonl').read_text().splitlines() if line.strip()]
            require(len(rows) == 12, 'sample count: %s: %d' % (mode, len(rows)))
            actual_pairs = {(row.get('arm'), row.get('rep')) for row in rows}
            expected_pairs = {(arm, rep) for arm in ARMS for rep in (1, 2, 3)}
            require(actual_pairs == expected_pairs,
                    'arm/repetition coverage: %s; missing=%r unexpected=%r' %
                    (mode, sorted(expected_pairs - actual_pairs), sorted(actual_pairs - expected_pairs)))
            archive = case_dir / 'receipts.tar.gz'
            with tarfile.open(archive, 'r:gz') as stream:
                members = {}
                for member in stream.getmembers():
                    if not member.isfile():
                        continue
                    name = Path(member.name)
                    require(not name.is_absolute() and '..' not in name.parts and
                            name.parts[0] == run.name and name.name != 'token',
                            'unsafe archive member: %s' % member.name)
                    data = stream.extractfile(member).read()
                    relative = Path(*name.parts[1:])
                    require((run / relative).read_bytes() == data,
                            'archive differs from analyzed receipt: %s/%s' % (mode, relative))
                    members[str(relative)] = sha256(data)
                require('trials.jsonl' in members and 'cleanup-status.txt' in members,
                        'incomplete receipt archive: %s' % mode)
            case_digests[mode] = members
            for row in rows:
                require(row['status'] == 'passed' and row['arm'] in ARMS and
                        row['rep'] in (1, 2, 3) and row['content_sha256'] == content_sha,
                        'bad trial: %s: %r' % (mode, row))
                fields = result_fields(run / ('append-%s-r%d.out' %
                                             (row['arm'], row['rep'])))
                parsed = {key: int(fields[key]) for key in
                          ('initial_bytes', 'final_bytes', 'operation_bytes',
                           'write_calls', 'iterations', 'block_bytes')}
                require(parsed == {'initial_bytes': 0, 'final_bytes': expected_size,
                                   'operation_bytes': expected_size,
                                   'write_calls': expected_iterations,
                                   'iterations': expected_iterations,
                                   'block_bytes': expected_block},
                        'actual microprobe operation differs: %s: %r' % (mode, parsed))
                require((run / ('append-%s-r%d.err' % (row['arm'], row['rep']))).stat().st_size == 0,
                        'nonempty timed-probe stderr: %s' % mode)
                require((run / ('warmup-%s.out' % row['arm'])).read_text().startswith(
                        'RESULT mode=append '), 'missing warmup result: %s arm=%s' % (mode, row['arm']))
                elapsed = (row['end_ns'] - row['start_ns']) / 1e9
                require(elapsed > 0, 'nonpositive elapsed time: %s' % mode)
                samples.append({'case': case, 'kind': kind, 'arm': row['arm'],
                                'rep': row['rep'], 'block_bytes': expected_block,
                                'iterations': expected_iterations, 'bytes': expected_size,
                                'elapsed_seconds': elapsed,
                                'mib_per_second': expected_size / 1048576 / elapsed,
                                'content_sha256': content_sha})
    require(len(samples) == 96, 'total sample count')
    require(len(bindings['client']) == 1 and bindings['client'] == {CLIENT_SHA},
            'shared client identity: %r' % bindings)
    for kind in KINDS:
        require(bindings[kind] == {SERVER_SHAS[kind]},
                '%s server identity: %r' % (kind, bindings[kind]))
    require(bindings['control'] != bindings['inline'],
            'control and treatment have the same server binary')
    for values in tools.values():
        require(len(values) == 1, 'inconsistent tool hashes: %r' % tools)
    if controller_log is not None:
        text = controller_log.read_text()
        passes = re.findall(r'^CASE_PASS (\S+)$', text, re.M)
        require(passes == expected_passes,
                'controller pass sequence: %r != %r' % (passes, expected_passes))
        require('PAIRED_APPEND_ABBA_PASS cases=8 repetitions_per_case=3 per_binary=12' in text and
                'NO_OWNED_LIVE_MOUNTS' in text, 'controller acceptance evidence missing')
    rows = []
    for case, block in enumerate(BLOCK_BYTES, 1):
        med = {arm: statistics.median(s['mib_per_second'] for s in samples
                                      if s['case'] == case and s['arm'] == arm)
               for arm in ARMS}
        control = [s['mib_per_second'] for s in samples
                   if s['case'] == case and s['kind'] == 'control' and s['arm'] == 'vb']
        inline = [s['mib_per_second'] for s in samples
                  if s['case'] == case and s['kind'] == 'inline' and s['arm'] == 'vb']
        require(len(control) == len(inline) == 3, 'vb pairing counts')
        rows.append({'case': case, 'block_bytes': block,
                     'payload_bytes': (PAYLOAD_BYTES // block) * block,
                     'iterations': PAYLOAD_BYTES // block,
                     'control_mib_s': statistics.median(control),
                     'inline_mib_s': statistics.median(inline),
                     'inline_delta_percent': 100 * (statistics.median(inline) /
                                                    statistics.median(control) - 1),
                     'inline_over_ssh377': statistics.median(inline) / med['ssh377'],
                     'inline_over_ssh377x4': statistics.median(inline) / med['ssh377x4'],
                     'ssh377_mib_s': med['ssh377'], 'ssh377x4_mib_s': med['ssh377x4'],
                     'ssh377_uncached_mib_s': med['ssh377-uncached'],
                     'control_repetitions_mib_s': control,
                     'inline_repetitions_mib_s': inline,
                     'ranges_nonoverlapping': min(inline) > max(control) or min(control) > max(inline)})
    return {'schema': 1, 'batch_id': tag, 'block_bytes': BLOCK_BYTES,
            'nominal_payload_bytes_per_trial': PAYLOAD_BYTES,
            'repetitions_per_arm_per_case': 3,
            'sample_count': len(samples), 'shared_client_sha256': CLIENT_SHA,
            'server_sha256': {key: next(iter(bindings[key])) for key in KINDS},
            'tool_sha256': {key: next(iter(value)) for key, value in tools.items()},
            'content_verified_server_side': True, 'controller_pass_sequence': expected_passes,
            'case_archive_member_sha256': case_digests, 'table': rows}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--tag', required=True)
    parser.add_argument('--marker', default='batch-complete.txt')
    parser.add_argument('--controller-log', type=Path)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    report = validate(args.root, args.tag, args.marker, args.controller_log)
    encoded = json.dumps(report, indent=2, sort_keys=True) + '\n'
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        (args.out / 'append-summary.json').write_text(encoded)
        lines = ['| Append block (KiB) | Calls/trial | Control (MiB/s) | Inline (MiB/s) | Delta | SSHFS 3.7.7 | SSHFS 3.7.7 x4 | SSHFS uncached |',
                 '|---:|---:|---:|---:|---:|---:|---:|---:|']
        for row in report['table']:
            lines.append('| %d | %d | %.3f | %.3f | %+.3f%% | %.3f | %.3f | %.3f |' %
                         (row['block_bytes'] // 1024, row['iterations'],
                          row['control_mib_s'], row['inline_mib_s'], row['inline_delta_percent'],
                          row['ssh377_mib_s'], row['ssh377x4_mib_s'],
                          row['ssh377_uncached_mib_s']))
        (args.out / 'append-comparison.md').write_text('\n'.join(lines) + '\n')
    print(encoded)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, AssertionError, OSError, KeyError, json.JSONDecodeError) as error:
        raise SystemExit('FAIL: %s' % error)
