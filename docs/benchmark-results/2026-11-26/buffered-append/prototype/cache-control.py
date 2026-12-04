#!/usr/bin/env python3
"""Distinguish kernel-cache visibility from delayed backend delivery on two client configurations."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

W=Path(__file__).resolve().parent
s=importlib.util.spec_from_file_location('fixture',W/'candidate/tools/test-buffered-append.py'); g=importlib.util.module_from_spec(s);s.loader.exec_module(g)
A=b'A'*4096;B=b'B'*4096

def observe(fd):
    b=os.pread(fd,8192,0)
    if b not in (A,A+B):raise ValueError('unexpected byte contents')
    return len(b)

def workload(mnt,exp,arm):
    for aliased in (False,True):
        nm='alias-test' if aliased else 'same-test'
        (exp/nm).write_bytes(A); os.link(exp/nm,exp/(nm+'-other'))
        r=os.open(mnt/(nm+'-other' if aliased else nm),os.O_RDONLY); w=os.open(mnt/nm,os.O_WRONLY|os.O_APPEND)
        try:
            if observe(r)!=4096:raise ValueError('incorrect initial state')
            if os.write(w,B)!=len(B):raise ValueError('short write')
            at_return=observe(r)
            before=(exp/nm).stat().st_size
            os.fsync(w)
            synced=observe(r)
        finally:os.close(w)
        closed=observe(r);os.close(r)
        if (exp/nm).read_bytes()!=A+B:raise ValueError('incorrect backend data after fsync/close')
        print(json.dumps(dict(arm=arm,reader='hardlink' if aliased else 'same-path',initial=4096,at_write_return=at_return,backend_after_first_read=before,after_fsync=synced,after_close=closed,backend_exact_bytes=8192)),flush=True)
    try:fd=os.open(mnt/'application-direct',os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_APPEND|os.O_DIRECT,0o600)
    except OSError as e: print(json.dumps(dict(arm=arm,application_direct_open_errno=e.errno)),flush=True)
    else: os.close(fd); print(json.dumps(dict(arm=arm,application_direct_open_errno=0)),flush=True)

if __name__=='__main__':
    if len(sys.argv)>1:
        workload(Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]);sys.exit(0)
    if not g.preflight():raise SystemExit(77)
    candidate=g.CLIENT
    for name in ('v16','candidate-default','candidate-buffered'):
        fix=g.Fixture('cache-'+name,1); child=None
        try:
            fix.start_server(); cli_log=Path(fix.root)/'client.log'
            args=[str(W/'base/build/vbaurfs-client') if name=='v16' else candidate,'--server','127.0.0.1:%s'%fix.port,'--auth-token-file',fix.token,'--foreground','--mount',fix.mnt]
            if name=='candidate-buffered': args.append('--buffered-append')
            with cli_log.open('w') as stream:cli=subprocess.Popen(args,stdout=stream,stderr=stream,env=g.clean_child_env())
            fix.clients.append(cli);fix.mounts.append(fix.mnt)
            deadline=time.monotonic()+8
            while not os.path.ismount(fix.mnt):
                if cli.poll() is not None or time.monotonic()>deadline:raise RuntimeError(cli_log.read_text())
                time.sleep(.025)
            child=subprocess.Popen([sys.executable,'-B',__file__,fix.mnt,fix.export,name]);fix.case_processes.append(child)
            if child.wait(timeout=20)!=0: raise RuntimeError(name)
        finally:
            if child is not None and child.poll() is None:child.kill()
            fix.close(); fix.remove_root()
