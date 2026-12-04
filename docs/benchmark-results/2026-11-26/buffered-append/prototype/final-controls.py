#!/usr/bin/env python3
"""Separate diagnostics; neither changes the default-reader adoption gate."""
import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

W=Path(__file__).resolve().parent
s=importlib.util.spec_from_file_location('extra',W/'edge_cases.py'); e=importlib.util.module_from_spec(s);s.loader.exec_module(e); g=e.g

def start(f,options):
    g.preflight();f.start_server()
    log=Path(f.root)/'client-extra.log'
    with log.open('w') as stream:
        c=subprocess.Popen([g.CLIENT,'--server','127.0.0.1:%s'%f.port,'--auth-token-file',f.token,'--foreground','--mount',f.mnt,'--buffered-append',*options],env=g.clean_child_env(),stdout=stream,stderr=stream)
    f.clients.append(c);f.mounts.append(f.mnt)
    deadline=time.monotonic()+8
    while not os.path.ismount(f.mnt):
        if c.poll() is not None or time.monotonic()>deadline: raise RuntimeError(log.read_text())
        time.sleep(.025)
    return c

def run_alias():
    fix=g.Fixture('forced-direct-read',1)
    try:
        start(fix,['--direct-read'])
        p=subprocess.Popen([sys.executable,'-B',str(W/'edge_cases.py'),'--alias',fix.mnt,fix.export,str(fix.server.pid)])
        fix.case_processes.append(p)
        if p.wait(timeout=20)!=0:raise ValueError('forced-direct-read alias control failed')
        print('CONTROL: --direct-read forced for this mount only (not the measured/default reader policy)',flush=True)
    finally:
        if fix.server is not None: g.resume_server(fix.server.pid)
        fix.close(); fix.remove_root()

def run_shutdown():
    fix=g.Fixture('term-pending',1);fd=None
    try:
        c=start(fix,[]); fd=os.open(Path(fix.mnt)/'payload',os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_APPEND,0o600)
        os.fstat(fd); g.stop_server(fix.server.pid)
        try:
            g.Call(e.checked_write,fd,b'T'*16384).start().finish(2,'early local accept')
            target=Path(fix.export)/'payload'; assert target.stat().st_size==0
            c.send_signal(signal.SIGTERM)
        finally:g.resume_server(fix.server.pid)
        rc=c.wait(timeout=12); data=target.read_bytes();assert data==b'T'*16384, len(data)
        print(f'PASS: SIGTERM with open handle and accepted write; server resumed; client exited rc={rc}; 16384 exact backend bytes',flush=True)
    finally:
        if fix.server is not None: g.resume_server(fix.server.pid)
        if fd is not None:
            try:os.close(fd)
            except OSError:pass
        fix.close();fix.remove_root()

if __name__=='__main__':
    if not g.preflight():raise SystemExit(77)
    results=[]
    for test in (run_alias,run_shutdown):
        try:test()
        except Exception as err:results.append((test.__name__,repr(err)))
    if results:raise SystemExit(str(results))
