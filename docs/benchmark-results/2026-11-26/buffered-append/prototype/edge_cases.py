#!/usr/bin/env python3
"""Supplemental mount checks for buffered append. Run with candidate and v16 server paths in the environment."""
import errno
import importlib.util
import mmap
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('gates', HERE/'candidate/tools/test-buffered-append.py')
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
APP = os.O_WRONLY | os.O_APPEND


def checked_write(fd, data):
    n = os.write(fd, data)
    if n != len(data):
        raise ValueError(f'expected write of {len(data)}, got {n}')


def direct_gate(mnt, exp, srv):
    # Open every fd before pausing service: an open itself needs an RPC.
    with mmap.mmap(-1, 4096) as aligned:
        aligned[:] = b'D' * 4096
        try:
            direct = os.open(mnt/'direct', APP | os.O_CREAT | os.O_EXCL | os.O_DIRECT, 0o600)
        except OSError as e:
            if e.errno != errno.EINVAL: raise
            print('UNTESTED: kernel/mount rejected application O_DIRECT append open (EINVAL) before write',flush=True)
            return
        os.fstat(direct)
        g.stop_server(srv)
        try:
            op = g.Call(checked_write, direct, aligned).start()
            op.require_blocked(.30, 'application O_DIRECT append')
        finally:
            g.resume_server(srv)
        op.finish(8, 'application O_DIRECT append')
        os.close(direct)
        assert (exp/'direct').read_bytes() == aligned[:]
        print('PASS: aligned application O_DIRECT append waited for remote service; exact 4096 bytes', flush=True)

def alias_gate(mnt, exp, srv):
    (exp/'src').write_bytes(b'A'*4096)
    os.link(exp/'src', exp/'alias')
    rd = os.open(mnt/'alias', os.O_RDONLY)
    wr = os.open(mnt/'src', APP)
    with mmap.mmap(-1,8192) as aligned:
        assert os.preadv(rd,[aligned],0) == 4096 and aligned[:4096] == b'A'*4096
        os.fstat(wr)
        g.stop_server(srv)
        try:
            pending = g.Call(checked_write,wr,b'B'*4096).start()
            pending.finish(2,'locally accepted append before alias read')
            assert (exp/'src').stat().st_size == 4096
            reader = g.Call(os.preadv, rd, [aligned],0).start()
            reader.require_blocked(.25,'same-mount alias read')
        finally:
            g.resume_server(srv)
        count = reader.finish(8,'same-mount alias read after service resumes')
        assert count == 8192 and aligned[:] == b'A'*4096 + b'B'*4096, count
    os.close(rd); os.close(wr)
    print('PASS: previously opened hardlink returned accepted suffix, without writer fsync/close', flush=True)

def capacity_gate(mnt, exp, srv):
    fds = [os.open(mnt/f'cap-{i:02d}', APP | os.O_CREAT | os.O_EXCL,0o600) for i in range(17)]
    for f in fds:
        os.fstat(f)
    g.stop_server(srv)
    try:
        for i in range(16):
            g.Call(checked_write, fds[i],bytes([i])*4096).start().finish(2,f'buffered handle {i}')
        overflow = g.Call(checked_write, fds[16],b'Q'*4096).start()
        overflow.require_blocked(.30,'17th append')
        assert all((exp/f'cap-{i:02d}').stat().st_size == 0 for i in range(17))
    finally:
        g.resume_server(srv)
    overflow.finish(10,'17th append after server resume')
    for i,fd in enumerate(fds):
        os.fsync(fd); os.close(fd)
        assert (exp/f'cap-{i:02d}').read_bytes() == ((bytes([i]) if i < 16 else b'Q')*4096)
    reuse = os.open(mnt/'cap-16',APP)
    os.fstat(reuse)
    g.stop_server(srv)
    try:
        g.Call(checked_write,reuse,b'R'*4096).start().finish(2,'recycled buffered slot')
        assert (exp/'cap-16').stat().st_size == 4096
    finally:
        g.resume_server(srv)
    os.close(reuse)
    assert (exp/'cap-16').read_bytes() == b'Q'*4096+b'R'*4096
    print('PASS: 16 handles accepted, 17th waited, freed slot reused; every file exact', flush=True)


def partial(mnt, exp, srv):
    # First flight can commit only a prefix; next staged group must never run.
    fd = os.open(mnt/'partial',APP|os.O_CREAT|os.O_EXCL,0o600)
    os.fstat(fd)
    g.stop_server(srv)
    try:
        g.Call(checked_write,fd,b'A'*16384).start().finish(2,'first accepted append')
        g.Call(checked_write,fd,b'B'*16384).start().finish(2,'second accepted append')
        assert (exp/'partial').stat().st_size == 0
        barrier = g.Call(os.fsync,fd).start()
        barrier.require_blocked(.25,'partial-commit fsync')
    finally:
        g.resume_server(srv)
    e = barrier.outcome(8,'partial-commit fsync after resume')
    assert isinstance(e,OSError), e
    try: os.close(fd)
    except OSError: pass
    got = (exp/'partial').read_bytes()
    assert got == b'A'*8192, len(got)
    print(f'PASS: 32768 bytes accepted; real short commit 8192; fsync errno={e.errno}; exact prefix and no replay',flush=True)


if __name__ == '__main__':
    cases = {'--direct':direct_gate,'--alias':alias_gate,'--capacity':capacity_gate,'--partial':partial}
    if len(sys.argv)>1 and sys.argv[1] in cases:
        fn = cases[sys.argv[1]]
        fn(Path(sys.argv[2]),Path(sys.argv[3]),int(sys.argv[4]))
    else:
        if not g.preflight(): raise SystemExit(77)
        failures = []
        selected = sys.argv[1:] or ['direct','alias','capacity','partial']
        for label in selected:
            if '--'+label not in cases: raise ValueError(label)
            limit = 8192 if label == 'partial' else None
            fix = g.Fixture(label, 1, file_limit=limit)
            try:
                fix.start_server(); fix.start_clients()
                child = subprocess.Popen([sys.executable,'-B',__file__,'--'+label,fix.mnt,fix.export,str(fix.server.pid)])
                fix.case_processes.append(child)
                if child.wait(timeout=55) != 0: failures.append(label)
            finally:
                if fix.server is not None and fix.server.poll() is None: g.resume_server(fix.server.pid)
                if fix.case_processes and fix.case_processes[0].poll() is None: fix.case_processes[0].kill()
                fix.close(); fix.remove_root()
        if failures: raise SystemExit('Failed cases: '+', '.join(failures))
