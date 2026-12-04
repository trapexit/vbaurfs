#!/usr/bin/env python3
"""Require ordinary buffered append to return early and O_DIRECT append to wait on the same client."""
import argparse
import fcntl
import importlib.util
import json
import mmap
import os
from pathlib import Path
import signal
import tempfile
import threading


def run_write(fix, gate, directory, direct, create):
    name = ('direct' if direct else 'ordinary') + ('-create' if create else '-existing')
    target = directory / name
    prefix = b'' if create else b'P' * 4096
    if not create:
        target.write_bytes(prefix)
    flags = os.O_WRONLY | os.O_APPEND | (os.O_DIRECT if direct else 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(Path(fix.mnt) / name, flags, 0o600)
    try:
        if bool(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_DIRECT) != direct:
            raise AssertionError('open flags do not match test arm')
        os.fstat(fd)
        with mmap.mmap(-1, 4096) as page:
            page[:] = b'D' * 4096
            started = threading.Event()
            def write_once():
                started.set()
                return os.write(fd, page)
            pid = fix.server.pid
            os.kill(pid, signal.SIGSTOP)
            try:
                observed, status = os.waitpid(pid, os.WUNTRACED)
                if observed != pid or not os.WIFSTOPPED(status) or os.WSTOPSIG(status) != signal.SIGSTOP:
                    raise RuntimeError('did not observe child server stopped by SIGSTOP')
                write = gate.Call(write_once).start()
                if not started.wait(2):
                    raise TimeoutError('writer thread was not scheduled')
                early = write.done.wait(0.35 if direct else 2)
                before = target.read_bytes()
            finally:
                gate.resume_server(pid)
            wrote = write.finish(8, name)
            if early == direct or before != prefix or wrote != len(page):
                raise AssertionError(f'{name}: early={early}, before={len(before)}, wrote={wrote}')
        os.fsync(fd)
    finally:
        os.close(fd)
    if target.read_bytes() != prefix + b'D' * 4096:
        raise AssertionError('wrong backing bytes')
    return dict(case=name, early_return=early, before_resume_bytes=len(before), write_bytes=wrote,
                exact_final_bytes=len(prefix)+4096, server_stop_signal=os.WSTOPSIG(status))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--fixture', required=True, type=Path)
    p.add_argument('--export-parent', required=True, type=Path)
    args = p.parse_args()
    spec = importlib.util.spec_from_file_location('fixture',args.fixture)
    g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)
    if not g.preflight(): raise SystemExit(77)
    with tempfile.TemporaryDirectory(dir=args.export_parent, prefix='vbaurfs-direct-gate.') as name:
        fix = g.Fixture('strict-direct', 1); fix.export=name
        try:
            fix.start_server(); fix.start_clients()
            rows=[run_write(fix,g,Path(name),direct,create) for create in (True,False) for direct in (False,True)]
        finally:
            fix.close(); fix.remove_root()
    print(json.dumps({'export_parent':str(args.export_parent),'cases':rows},sort_keys=True))


if __name__ == '__main__':
    main()
