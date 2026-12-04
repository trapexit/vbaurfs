#!/usr/bin/env python3
"""Inode-number reuse vs the lib's (st_dev,st_ino) sharing.
A regular file is looked up through the mount (node with armed identity),
then removed on the export behind the client's back. New objects are
created on the export until one reuses the removed file's inode number;
that object must then be reachable through the mount as itself.
argv: tools_dir server client kind(dir|file) export_root"""
import os
import sys

sys.path.insert(0, sys.argv[1])
import append_fixture as af  # noqa: E402

server_bin, client_bin, kind = sys.argv[2], sys.argv[3], sys.argv[4]
os.environ["VBAURFS_TEST_EXPORT_ROOT"] = sys.argv[5]
fx = af.Fixture("inoreuse", server_bin, client_bin,
                client_args=["--attr-timeout", "1", "--entry-timeout", "1"])
result = "NO-REUSE"
try:
    fx.start_server()
    fx.start_clients()
    exp, mnt = fx.export, fx.mnt
    os.mkdir(os.path.join(exp, "d"))
    for attempt in range(200):
        old = os.path.join(exp, "d", "victim%d" % attempt)
        with open(old, "wb") as f:
            f.write(b"v" * 10)
        old_ino = os.lstat(old).st_ino
        os.lstat(os.path.join(mnt, "d", "victim%d" % attempt))  # lib node, armed identity
        os.unlink(old)  # out of band
        made = []
        hit = None
        for j in range(50):
            new = os.path.join(exp, "n%d_%d" % (attempt, j))
            if kind == "dir":
                os.mkdir(new)
                with open(os.path.join(new, "inside"), "wb") as f:
                    f.write(b"i")
            else:
                with open(new, "wb") as f:
                    f.write(b"NEW-CONTENT")
            made.append(new)
            if os.lstat(new).st_ino == old_ino:
                hit = new
                break
        if hit is None:
            continue
        mpath = os.path.join(mnt, os.path.basename(hit))
        try:
            if kind == "dir":
                names = os.listdir(mpath)
                ok = names == ["inside"]
                detail = names
            else:
                with open(mpath, "rb") as f:
                    data = f.read()
                ok = data == b"NEW-CONTENT"
                detail = data
            result = ("OK" if ok else "WRONG") + " attempt=%d ino=%d %r" % (attempt, old_ino, detail)
        except OSError as error:
            result = "ERROR attempt=%d ino=%d %s" % (attempt, old_ino, error)
        break
finally:
    fx.close()
    fx.remove_root()
print(kind, result)
