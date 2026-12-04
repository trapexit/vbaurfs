#!/usr/bin/env python3
"""Re-derive 16 KiB append rates and percentiles from the raw per-call receipts."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median
import sys


def load(p): return json.loads(p.read_bytes())

def check(ok, err):
    if not ok: raise ValueError(err)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    root = parser.parse_args().directory
    run = load(root/'results.json')
    cleanup = load(root/'launcher-status.json')
    wk=run['append_workload']; mode=wk['mode']
    check(mode in ('fsync-close','close-only'),'unknown completion boundary')
    synced=mode=='fsync-close'
    arms=('v16-strict','candidate-off','candidate-buffered','ssh-cached','ssh-strict') if synced else ('candidate-off','candidate-buffered','ssh-cached')
    check(run['status']=='COMPLETE' and not run['cleanup_errors'],'incomplete')
    check(all(cleanup[k]==0 for k in ('driver_rc','analysis_rc','client_rescue_rc','server_rescue_rc','collection_rc','client_runtime_remove_rc','server_runtime_remove_rc')),'launcher or cleanup failure')
    check({d['name'] for d in run['arms']}==set(arms),'incorrect arm set')
    sizes=wk['size_mibs']; rounds=wk['rounds']
    check(wk['record_bytes']==16384 and sizes==[64,128] and rounds==7,'wrong geometry')
    opts=run['candidate_option_engagement']
    check(opts['ok'] and opts['differences']=={'buffered-append':{'off':'0','buffered':'true'}} and run['metrics_environment']['metrics_enabled'] is False,'option/metrics mismatch')
    cells={}; warm=[]
    for r in run['append_trials']:
        size,a,i=(r['size_mib'],r['arm'],r['rep']); ident=(size,a,i)
        n=r['records']; nbytes=n*16384; v=r['backend_verification']; l=load(root/r['latency_artifact'])
        lat=sorted(l['write_latencies_ns'])
        check((l['size_mib'],l['arm'],l['rep'])==ident and l['measured']==r['measured'] and l['record_bytes']==16384,'raw identity')
        check(l['count']==len(lat)==n and n>0 and lat[0]>0 and sum(lat)<=r['write_ns'],'write durations')
        check(r['integrity_ok'] and r['backend_ok_immediately_after_close'] and not r['application_errors'] and v['ok'] and v['per_writer_order_ok'] and v['size']==r['bytes']==nbytes==size*1048576==r['client_size_after_close'] and v['sha256']==r['expected_sha256'],'application/backend mismatch')
        check(r['mode']==mode and ((r['fsync_ns'] is not None and r['fsync_ns']>0) if synced else r['fsync_ns'] is None),'wrong synchronization policy')
        check(r['open_to_close_ns']>=sum(r[k] or 0 for k in ('open_ns','write_ns','fsync_ns','close_ns')),'wrong timing boundary')
        tail=[lat[(n*q+99)//100-1] for q in (50,95,99)]
        check(tail==[r['latency']['p%d_ns'%q] for q in (50,95,99)],'percentile mismatch')
        fields=[size*1e9/r['write_ns'],size*1e9/r['open_to_close_ns'],*[t/1000 for t in tail],r['fsync_ns']/1e6 if synced else None,r['close_ns']/1e6]
        if r['measured']:
            check(ident not in cells,'duplicate'); cells[ident]=fields
        else: warm.append(ident)
    check(set(cells)=={(s,a,i) for s in sizes for a in arms for i in range(rounds)},'incomplete/extra measured cells')
    check(sorted(warm)==sorted((sizes[0],a,-1) for a in arms),'warmups')
    o=csv.writer(sys.stdout,lineterminator='\n');o.writerow(['MiB','arm','write_MiB_s','open_to_close_MiB_s','p50_us','p95_us','p99_us','fsync_ms','close_ms'])
    for s in sizes:
        for a in arms:
            o.writerow([s,a,*['%.3f'%median(v) if v[0] is not None else 'n/a' for v in zip(*(cells[s,a,i] for i in range(rounds)))]])
        ratios=[cells[s,'candidate-buffered',i][1]/cells[s,'candidate-off',i][1] for i in range(rounds)]
        print(f'{s} MiB median paired full rate ratio={median(ratios):.6f}; >=1.20 in {sum(r>=1.2 for r in ratios)}/{rounds}',file=sys.stderr)

if __name__=='__main__': main()
