#!/usr/bin/env python3
"""Private mount, real backend commit, injected loss of the first WriteFH reply."""
import errno
import hashlib
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time

server, client, tmp = sys.argv[1:4]
with tempfile.TemporaryDirectory(dir=tmp, prefix='lost-ack.') as name:
    root = Path(name)
    root.chmod(0o711)  # root-squashed NFS helper must traverse to the mountpoint.
    exp, mnt = root / 'export', root / 'mount'
    exp.mkdir(); mnt.mkdir()
    key = root / 'token'; key.write_text(os.urandom(24).hex()); key.chmod(0o600)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); address = f'127.0.0.1:{sock.getsockname()[1]}'
    with (root / 'server.log').open('w+') as sl, (root / 'client.log').open('w+') as cl:
        srv = subprocess.Popen([server, '--listen', address, '--export', exp, '--auth-token-file', key], stdout=sl, stderr=sl)
        cli = None
        try:
            for i in range(120):
                if ' exporting ' in (root / 'server.log').read_text(): break
                if srv.poll() is not None: raise RuntimeError('server startup failure')
                time.sleep(.05)
            else: raise TimeoutError('server not ready')
            args = [client, '--server', address, '--mount', mnt, '--auth-token-file', key, '--foreground', '--buffered-append', '--min-connections', '2', '--max-connections', '2', '--io-timeout-ms', '5000']
            cli = subprocess.Popen(args, stdout=cl, stderr=cl)
            for i in range(120):
                if os.path.ismount(mnt): break
                if cli.poll() is not None: raise RuntimeError((root / 'client.log').read_text())
                time.sleep(.05)
            else: raise TimeoutError('client not mounted')
            code = '''import errno,os,sys
p=sys.argv[1]; payload=b'lost reply must not duplicate this record'.ljust(16384,b'.')
fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_EXCL,0o600)
try:
    assert os.write(fd,payload)==len(payload), 'write was not locally accepted'
    try: os.fsync(fd)
    except OSError as e:
        assert e.errno==errno.EIO, e
        print('accepted=16384 fsync_errno=%d'%e.errno,flush=True)
    else: raise AssertionError('missing deferred EIO for ambiguous append')
finally:
    try: os.close(fd)
    except OSError as e: assert e.errno==errno.EIO,e
'''
            run = subprocess.run([sys.executable,'-c',code,mnt/'data'],text=True,capture_output=True,timeout=20)
            if run.returncode: raise RuntimeError(run.stdout+run.stderr)
            print(run.stdout.strip())
            sl.flush(); trace=(root/'server.log').read_text(); assert trace.count('TEST_DROP_COMMITTED_WRITE 16384')==1,trace
            expected=b'lost reply must not duplicate this record'.ljust(16384,b'.'); got=(exp/'data').read_bytes()
            assert got==expected, 'wrong final backend extent or bytes'
            print('backend_bytes=%d sha256=%s committed_reply_drop=1 duplicate=0'%(len(got),hashlib.sha256(got).hexdigest()))
        finally:
            try:
                if os.path.ismount(mnt):
                    u=subprocess.run(['fusermount3','-u',mnt],capture_output=True,timeout=8)
                    if u.returncode: subprocess.run(['fusermount3','-uz',mnt],check=True,timeout=8)
            finally:
                for proc in (cli,srv):
                    if proc is not None:
                        if proc.poll() is None: proc.terminate()
                        try: proc.wait(timeout=8)
                        except subprocess.TimeoutExpired: proc.kill();proc.wait(timeout=5)
            assert not os.path.ismount(mnt)
print('LOST_ACK_GATE_PASS')
