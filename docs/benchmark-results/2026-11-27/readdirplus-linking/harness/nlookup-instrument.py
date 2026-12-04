#!/usr/bin/env python3
"""Patch a SCRATCH copy of vendored/libfuse/lib/fuse.cpp with test-only
nlookup accounting. Never applied to the repo tree.

Ledger per nodeid (f.lock held at every site):
  given      lookup references handed to the kernel (every inc_nlookup
             except remember_node's retention reference)
  forgotten  references the kernel returned via FORGET/BATCH_FORGET
  undone     references returned by unlink_readdirplus_window
At DESTROY the ledger is written to $VBAURFS_NLOOKUP_LEDGER as
"nodeid given forgotten undone nlookup_now remembered".

Fault: when $VBAURFS_FAIL_RDP_REPLY=N, the Nth READDIRPLUS reply that
linked at least one record is not sent; the lib treats it as a failed
write and replies EIO to the kernel instead.
argv: path/to/fuse.cpp"""
import sys

path = sys.argv[1]
s = open(path).read()


def sub(old, new, count=1):
    global s
    n = s.count(old)
    assert n == count, (old[:80], n)
    s = s.replace(old, new)


sub('#include <string>\n#include <vector>\n',
    '#include <string>\n#include <vector>\n#include <map>\n#include <atomic>\n')

# ledger
sub('static struct fuse f = {};\n',
    'static struct fuse f = {};\n'
    'struct NlLedger { uint64_t given = 0, forgotten = 0, undone = 0; };\n'
    'static std::map<uint64_t,NlLedger> g_nl;\n'
    'static bool g_nl_retain = false;\n'
    'static std::atomic<long> g_fail_rdp{-1};\n')

sub('static\nvoid\ninc_nlookup(node_t *node)\n{\n  if(!node->nlookup)\n    node->refctr++;\n  node->nlookup++;\n}\n',
    'static\nvoid\ninc_nlookup(node_t *node)\n{\n  if(!node->nlookup)\n    node->refctr++;\n  node->nlookup++;\n'
    '  if(!g_nl_retain)\n    g_nl[node->nodeid].given++;\n}\n')

sub('  inc_nlookup(node);\n  node->remembered = true;\n',
    '  g_nl_retain = true;\n  inc_nlookup(node);\n  g_nl_retain = false;\n  node->remembered = true;\n')

# root's initial reference is not a kernel lookup
sub('  inc_nlookup(root);\n  hash_id(root);\n',
    '  g_nl_retain = true;\n  inc_nlookup(root);\n  g_nl_retain = false;\n  hash_id(root);\n')

sub('  assert(node->nlookup >= nlookup);\n  node->nlookup -= nlookup;\n',
    '  if(node->nlookup < nlookup)\n'
    '    fprintf(stderr,"NLOOKUP UNDERFLOW nodeid=%llu have=%llu forget=%llu\\n",'
    '(unsigned long long)nodeid,(unsigned long long)node->nlookup,(unsigned long long)nlookup);\n'
    '  g_nl[nodeid].forgotten += nlookup;\n'
    '  node->nlookup -= nlookup;\n')

# undo bookkeeping: unlink_readdirplus_window calls forget_node; tag it.
sub('      forget_node(dp->entry.nodeid,1);\n',
    '      {\n        mutex_lockguard(f.lock);\n        g_nl[dp->entry.nodeid].undone++;\n        g_nl[dp->entry.nodeid].forgotten--;\n      }\n'
    '      forget_node(dp->entry.nodeid,1);\n')

# create/tmpfile placeholder nodes take and drop their own reference
# internally; they are not kernel lookups.
sub('    node = fresh_node_locked(false);\n    if(node != NULL)\n      {\n        inc_nlookup(node);\n        hash_id(node);\n      }\n',
    '    node = fresh_node_locked(false);\n    if(node != NULL)\n      {\n        g_nl_retain = true;\n        inc_nlookup(node);\n        g_nl_retain = false;\n        hash_id(node);\n      }\n',
    count=2)

# fault injection on the delivery reply
sub('  if((fuse_reply_buf(req_,buf,size) != 0) && linked)\n    unlink_readdirplus_window(buf,size);\n',
    '  if(linked && (g_fail_rdp.load() < 0))\n'
    '    {\n      const char *e = getenv("VBAURFS_FAIL_RDP_REPLY");\n      g_fail_rdp.store(e ? atol(e) : 0);\n    }\n'
    '  if(linked && (g_fail_rdp.load() > 0) && (g_fail_rdp.fetch_sub(1) == 1))\n'
    '    {\n      fprintf(stderr,"FAULT: dropping linked READDIRPLUS reply\\n");\n'
    '      unlink_readdirplus_window(buf,size);\n      fuse_reply_err(req_,EIO);\n      return;\n    }\n'
    '  if((fuse_reply_buf(req_,buf,size) != 0) && linked)\n    unlink_readdirplus_window(buf,size);\n')

# dump on every STATFS (the driver calls os.statvfs on the mount after
# removing every name), so the ledger never depends on DESTROY, which a
# plain FUSE mount does not receive.
sub('fuse_lib_statfs(fuse_req_t            *req_,\n                struct fuse_in_header *hdr_)\n{\n',
    'fuse_lib_statfs(fuse_req_t            *req_,\n                struct fuse_in_header *hdr_)\n{\n'
    '  {\n    const char *p = getenv("VBAURFS_NLOOKUP_LEDGER");\n'
    '    FILE *o = (p != NULL) ? fopen(p,"w") : NULL;\n'
    '    if(o != NULL)\n      {\n        mutex_lockguard(f.lock);\n'
    '        for(const auto &kv : g_nl)\n          {\n'
    '            node_t *n = get_node(kv.first);\n'
    '            fprintf(o,"%llu %llu %llu %llu %llu %d\\n",(unsigned long long)kv.first,'
    '(unsigned long long)kv.second.given,(unsigned long long)kv.second.forgotten,'
    '(unsigned long long)kv.second.undone,(unsigned long long)(n ? n->nlookup : 0),'
    '(n ? (int)n->remembered : -1));\n          }\n        fclose(o);\n      }\n  }\n')

open(path, "w").write(s)
print("instrumented", path)
