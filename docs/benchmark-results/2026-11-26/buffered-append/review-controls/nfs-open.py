#!/usr/bin/env python3
"""Localize the original NFS-backed open error; do not score rejected opens as writes."""
import argparse
import errno
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path


def load(name, path):
    s = importlib.util.spec_from_file_location(name, path); m = importlib.util.module_from_spec(s); s.loader.exec_module(m); return m


def opens(directory, prefix):
    results = {}
    for key, extra in [('append', os.O_APPEND), ('direct', os.O_DIRECT), ('both', os.O_DIRECT | os.O_APPEND)]:
        try: fd = os.open(directory / (prefix + key), os.O_WRONLY | os.O_CREAT | os.O_EXCL | extra, 0o600)
        except OSError as exc: results[key] = exc.errno
        else: os.close(fd); results[key] = 0
    return results


p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--prototype', type=Path, required=True)
p.add_argument('--output', type=Path, required=True)
a = p.parse_args(); g = load('fixture', a.prototype); d = load('trace', Path(__file__).with_name('direct-probe.py'))
if not g.preflight(): raise SystemExit(77)
f = g.Fixture('nfs-open', 1); trace = None
try:
    assert d.mount_entry(f.export)[1].startswith('nfs')
    result = {'native_open_errno': opens(Path(f.export), 'native-'), 'export_fs': d.mount_entry(f.export)[1]}
    f.start_server(); assert d.identity(f.server,g.SERVER,f)['identity_verified']
    trace, info = d.start_tracer(f.server.pid, f.root)
    if not info.get('attached'): raise RuntimeError('serving PID not traced: '+str(info))
    f.start_clients()
    result['mounted_open_errno'] = opens(Path(f.mnt), 'mounted-')
    d.stop_tracer(trace); trace = None
    # Keep only path-specific calls. strace can split syscall entry/return;
    # join for the same thread, never infer failure from an unfinished line.
    lines=Path(info['path']).read_text().splitlines(); pending={}; entries=[]
    for line in lines:
        fields=line.split(maxsplit=1)
        if len(fields)!=2: continue
        pid,op=fields
        if 'openat2(' in op and '"mounted-' in op:
            if '<unfinished ...>' in op: pending[pid]=op.split('<unfinished')[0]
            else: entries.append(op)
        elif '<... openat2 resumed>' in op and pid in pending:
            entries.append(pending.pop(pid)+op.split('resumed>',1)[1])
    result['backend_opens']=entries
    expected={'append':0,'direct':0,'both':errno.EINVAL}
    good=lambda line: '"mounted-both"' in line and 'O_WRONLY' in line and 'O_DIRECT' in line and 'O_APPEND' in line and '= -1 EINVAL' in line
    result['backend_combined_open_einval']=any(map(good, entries))
    result['client_sha256']=d.digest(g.CLIENT); result['server_sha256']=d.digest(g.SERVER)
    a.output.write_text(json.dumps(result,indent=2,sort_keys=True)+'\n')
    print(json.dumps(result,sort_keys=True)); assert result['native_open_errno']==result['mounted_open_errno']==expected and result['backend_combined_open_einval']
finally:
    if trace is not None:d.stop_tracer(trace)
    f.close(); f.remove_root()
