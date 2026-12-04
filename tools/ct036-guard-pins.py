# CT-036 / PR-157: pin the setuid-strip and xattr-namespace guards at the
# wire. Sequence (all statuses asserted):
#   1. Mknod S_IFREG|0o755|S_ISUID -> GetAttr -> mode has no S_ISUID/S_ISGID.
#   2. Chmod to 04755 -> GetAttr -> setid bits cleared.
#   3. SetXattr "security.capability" -> non-zero errno (EPERM).
#   4. SetXattr "user.test" -> status 0 (positive control), GetXattr -> 0.
#   5. GetXattr "security.capability" -> non-zero errno.
import socket, struct, subprocess, sys, os, time, stat as statmod
server_bin, export_dir = sys.argv[1], sys.argv[2]
_s = socket.socket(); _s.bind(("127.0.0.1",0)); port = _s.getsockname()[1]; _s.close()
exp = export_dir
srv = subprocess.Popen([server_bin,"--listen",f"127.0.0.1:{port}","--export",exp,"--insecure-no-auth"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
for _ in range(50):
    time.sleep(0.1)
    if srv.poll() is not None:
        break
# Wait for the listener: probe by connecting (the handshake loop below
# retries the real protocol anyway).
for _ in range(50):
    try:
        _probe = socket.create_connection(("127.0.0.1",port),timeout=0.2)
        _probe.close()
        break
    except OSError:
        time.sleep(0.1)
OP_GETATTR, OP_SETXATTR, OP_GETXATTR, OP_CHMOD, OP_MKNOD = 2, 15, 16, 24, 32
S_IFREG, S_ISUID = 0o100000, 0o4000
rc = 0
try:
    s = socket.create_connection(("127.0.0.1",port),timeout=5)
    hs = struct.pack(">IHHQQI",0x56424148,18,0,0xA1B2C3D4E5F60718,0x1122334455667788,0)
    s.sendall(hs); time.sleep(0.2); s.recv(8)
    def recv_reply(s):
        hdr = b""
        while len(hdr) < 32:
            more = s.recv(32-len(hdr))
            if not more: return None
            hdr += more
        magic,ver,op,rid,status,psize,c0,c1 = struct.unpack(">IHHQiIII",hdr)
        payload = b""
        while len(payload) < psize:
            chunk = s.recv(psize-len(payload))
            if not chunk: break
            payload += chunk
        return status, payload
    def send_req(s,rid,op,payload=b""):
        s.sendall(struct.pack(">IHHQiIII",0x56424155,18,op,rid,0,len(payload),0,0)+payload)
    def wstr(x): return struct.pack(">I",len(x))+x
    # 1. Mknod regular file with setuid bit.
    send_req(s,1,OP_MKNOD,wstr(b"/su.bin")+struct.pack(">I",S_IFREG|0o755|S_ISUID)+struct.pack(">Q",0))
    st,p = recv_reply(s)
    assert st == 0, f"mknod failed {st}"
    send_req(s,2,OP_GETATTR,wstr(b"/su.bin"))
    st_getattr,p1 = recv_reply(s)
    assert st_getattr == 0, f"getattr /su.bin status {st_getattr}"
    wire_mode = statmod.S_IMODE(struct.unpack_from(">I", p1, 16)[0])
    assert wire_mode == 0o755, f"mknod wire setid bits survived: {oct(wire_mode)}"
    real_mode = statmod.S_IMODE(os.stat(f"{exp}/su.bin").st_mode)
    assert real_mode == 0o755, f"mknod setid bits survived: {oct(real_mode)}"
    print("PASS: mknod strips S_ISUID/S_ISGID")
    # 2. Chmod to 04755.
    send_req(s,3,OP_CHMOD,wstr(b"/su.bin")+struct.pack(">I",0o4755))
    st,p = recv_reply(s)
    assert st == 0, f"chmod failed {st}"
    real_mode = statmod.S_IMODE(os.stat(f"{exp}/su.bin").st_mode)
    assert real_mode == 0o755, f"chmod setid bits survived: {oct(real_mode)}"
    print("PASS: chmod strips S_ISUID/S_ISGID")
    # 3. SetXattr security namespace -> EPERM (non-zero).
    send_req(s,4,OP_SETXATTR,wstr(b"/su.bin")+wstr(b"security.capability")+struct.pack(">I",4)+b"\x00\x00\x00\x00"+struct.pack(">i",0))
    st,p = recv_reply(s)
    assert st != 0, f"setxattr security.x accepted (status 0)!"
    print(f"PASS: setxattr security.* rejected (errno {st})")
    # 4. Positive control: user.* namespace accepted.
    send_req(s,5,OP_SETXATTR,wstr(b"/su.bin")+wstr(b"user.test")+struct.pack(">I",2)+b"hi"+struct.pack(">i",0))
    st,p = recv_reply(s)
    assert st == 0, f"user.* setxattr rejected: {st}"
    send_req(s,6,OP_GETXATTR,wstr(b"/su.bin")+wstr(b"user.test"))
    st,p = recv_reply(s)
    assert st == 0 and p == b"hi", (st,p)
    print("PASS: user.* xattr accepted and read back (positive control)")
    # 5. GetXattr security namespace -> non-zero.
    send_req(s,7,OP_GETXATTR,wstr(b"/su.bin")+wstr(b"security.capability"))
    st,p = recv_reply(s)
    assert st != 0, "getxattr security.x accepted!"
    print(f"PASS: getxattr security.* rejected (errno {st})")

    # Pin file placement independently of which open handle a particular
    # kernel chooses for mmap writeback. A misinterpreted marker appends the
    # first byte instead of overwriting it, even on a single-writer fixture.
    path = b"/positioned-page"
    with open(os.path.join(exp, os.fsdecode(path[1:])), 'wb') as f:
        f.write(b'abc')
    send_req(s,8,12,wstr(path)+struct.pack('>i',os.O_WRONLY|os.O_APPEND))
    status, payload = recv_reply(s)
    assert status == 0 and len(payload) == 8, (status,payload)
    handle, = struct.unpack('>Q',payload)
    for rid, off, marker, byte in ((9,1,8,b'X'), (10,0,0,b'Z')):
        send_req(s,rid,23,struct.pack('>QqIQQI',handle,off,1,0,0,marker)+byte)
        assert recv_reply(s) == (0,struct.pack('>II',1,0)), 'unexpected WriteFH result'
    with open(os.path.join(exp, os.fsdecode(path[1:])), 'rb') as f:
        assert f.read() == b'aXcZ', 'positional writeback or ordinary append used the wrong offset'
    print('PASS: marked writeback is positional and ordinary append preserves EOF placement')
    s.close()
except AssertionError as e:
    print(f"FAIL: {e}")
    rc = 1
finally:
    srv.terminate()
sys.exit(rc)
