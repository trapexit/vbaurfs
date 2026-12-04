import json, select, shlex, statistics, subprocess, sys, time
from pathlib import Path

size = int(sys.argv[1])
if size <= 0 or size > 1048576:
    raise ValueError("payload size must be 1..1048576")
n = 4096
warm = 64
ack = b"\xa5" * 8
root = Path(__file__).resolve().parent
server_code = f'''import socket
payload={size}; count={n+warm}; ack={ack!r}
ls=socket.socket();ls.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);ls.bind(("0.0.0.0",0));ls.listen(1);ls.settimeout(20)
print("PORT="+str(ls.getsockname()[1]),flush=True)
conn,addr=ls.accept();conn.settimeout(20);conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
for _ in range(count):
    remaining=payload
    while remaining:
        got=conn.recv(remaining)
        if not got:raise RuntimeError("client closed early")
        remaining-=len(got)
    conn.sendall(ack)
conn.close();ls.close();print("ECHO_SERVER_OK "+str(count),flush=True)
'''
client_code = f'''import socket,json,time
size={size};n={n};warm={warm};ack={ack!r};payload=b"R"*size
conn=socket.create_connection(("10.253.3.139",PORT),timeout=10);conn.settimeout(10);conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
values=[]
for i in range(warm+n):
    start=time.perf_counter_ns();conn.sendall(payload);remaining=len(ack);buf=b""
    while remaining:
        got=conn.recv(remaining)
        if not got:raise RuntimeError("server closed early")
        buf+=got;remaining-=len(got)
    if buf!=ack:raise RuntimeError("bad echo acknowledgement")
    elapsed=time.perf_counter_ns()-start
    if i>=warm:values.append(elapsed)
conn.close();print(json.dumps(values),flush=True)
'''
common = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
server = subprocess.Popen(common + ["iml39.nyp-lab.ms.com", "python3 -u -c " + shlex.quote(server_code)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
try:
    ready, _, _ = select.select([server.stdout], [], [], 20)
    if not ready:
        raise RuntimeError("no TCP echo readiness within 20s")
    line = server.stdout.readline()
    if not line.startswith("PORT="):
        raise RuntimeError("server readiness failed: " + line)
    port = int(line.rsplit("=", 1)[1])
    assert 1024 < port < 65536
    client = subprocess.run(common + ["iml310.nyp-lab.ms.com", "python3 -u -c " + shlex.quote(client_code.replace("PORT", str(port)))], capture_output=True, text=True, timeout=40)
    if client.returncode != 0:
        raise RuntimeError("client failed: " + client.stdout + client.stderr)
    values = json.loads(client.stdout.strip().splitlines()[-1])
    assert len(values) == n and all(isinstance(x, int) and x > 0 for x in values)
    server_out, _ = server.communicate(timeout=20)
    if server.returncode != 0:
        raise RuntimeError("server failed: " + server_out)
    ordered = sorted(values)
    report = {"kind": "TCP echo control, not a filesystem protocol", "request_bytes": size, "reply_bytes": len(ack), "measured_round_trips": n, "warmup": warm, "tcp_nodelay": 1, "epoch_ns": time.time_ns(), "round_trip_ns": values, "summary_ns": {"min": min(values), "median": statistics.median(values), "mean": statistics.mean(values), "p95": ordered[int(0.95*n)-1], "max": max(values)}, "server_response": server_out.strip()}
    path = root / ("tcp-echo-%dk.json" % (size // 1024))
    path.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "round_trip_ns"}, indent=2))
    print("evidence", path)
finally:
    if server.poll() is None:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait(timeout=5)
