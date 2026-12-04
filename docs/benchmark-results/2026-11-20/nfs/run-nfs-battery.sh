#!/usr/bin/env bash
set -euo pipefail

# Deployment observations on two pre-existing enterprise NFS mounts. These arms
# intentionally have different servers/routes; do not rank NFS versions from them.
r=/dev/shm/netcmp-xAhPJq
fio="$r/toolroot/usr/bin/fio"
nfs3_root=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-netcompare.xAhPJq/nfs-v3
nfs4_root=/v/campus/vi/appl/msml/workspace/data/musumeci/tmp/omp/vbaurfs-netcompare.xAhPJq/nfs-v4
mkdir -p "$r/receipts/nfs-fio" "$r/receipts/nfs-metadata" "$r/logs/nfs-fio"

for root in "$nfs3_root" "$nfs4_root"; do
  sources=(read-a.bin)
  for rep in 1 2 3; do sources+=("read-b-r${rep}.bin"); done
  for source in "${sources[@]}"; do
    actual=$(stat -c %s "$root/sources/$source")
    [[ $actual -eq 536870912 ]] || { echo "bad $root/sources/$source size: $actual" >&2; exit 1; }
  done
done

log_trial() {
  local arm=$1 workload=$2 rep=$3 output=$4 start=$5 end=$6 start_ns=$7 end_ns=$8
  printf '{"arm":"%s","workload":"%s","rep":%s,"output":"%s","start_epoch":%s,"end_epoch":%s,"start_epoch_ns":%s,"end_epoch_ns":%s,"loadavg":"%s"}\n' \
    "$arm" "$workload" "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns" "$(cut -d' ' -f1-3 /proc/loadavg)" >> "$r/receipts/nfs-trial-order.jsonl"
}

run_fio() {
  local arm=$1 workload=$2 rep=$3 root=$4
  shift 4
  local output="$r/receipts/nfs-fio/${workload}-${arm}-r${rep}.json"
  local temporary="${output}.tmp"
  local start end start_ns end_ns
  start_ns=$(date +%s%N)
  start=$(date +%s)
  echo "START arm=$arm workload=$workload rep=$rep time=$start"
  rm -f -- "$temporary"
  "$fio" --name="$workload" --output-format=json --output="$temporary" "$@" \
    >> "$r/logs/nfs-fio/${arm}.log" 2>&1
  mv -- "$temporary" "$output"
  end_ns=$(date +%s%N)
  end=$(date +%s)
  log_trial "$arm" "$workload" "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns"
  echo "DONE arm=$arm workload=$workload rep=$rep elapsed=$(((end_ns-start_ns)/1000000000))s"
}

run_metadata() {
  local arm=$1 rep=$2 root=$3
  local output="$r/receipts/nfs-metadata/${arm}-r${rep}.json"
  local temporary="${output}.tmp"
  local start end start_ns end_ns
  start_ns=$(date +%s%N)
  start=$(date +%s)
  echo "START arm=$arm workload=metadata rep=$rep time=$start"
  rm -f -- "$temporary"
  python3 "$r/toolroot/networkfs-metadata.py" --root "$root/work" --label "$arm" \
    --files 500 --directories 20 > "$temporary"
  mv -- "$temporary" "$output"
  end_ns=$(date +%s%N)
  end=$(date +%s)
  log_trial "$arm" metadata "$rep" "$output" "$start" "$end" "$start_ns" "$end_ns"
  echo "DONE arm=$arm workload=metadata rep=$rep elapsed=$(((end_ns-start_ns)/1000000000))s"
}

for arm in nfs3 nfs4; do
  if [[ $arm == nfs3 ]]; then root=$nfs3_root; else root=$nfs4_root; fi
  run_fio "$arm" warmup 0 "$root" \
    --directory="$root/work" --filename_format="warmup-${arm}.\$jobnum.bin" \
    --rw=write --bs=128k --size=32m --numjobs=4 --ioengine=sync --direct=0 --unlink=1
  python3 "$r/toolroot/networkfs-metadata.py" --root "$root/work" --label "${arm}-warmup" \
    --files 50 --directories 5 > "$r/receipts/nfs-metadata/${arm}-warmup.json"
done

for rep in 1 2 3; do
  if ((rep % 2)); then arms=(nfs3 nfs4); else arms=(nfs4 nfs3); fi
  for arm in "${arms[@]}"; do
    if [[ $arm == nfs3 ]]; then root=$nfs3_root; else root=$nfs4_root; fi

    run_fio "$arm" write-buffered-1m "$rep" "$root" \
      --directory="$root/work" --filename_format="${arm}-write-buffered-r${rep}.\$jobnum.bin" \
      --rw=write --bs=1m --size=512m --ioengine=sync --direct=0 --end_fsync=0 --unlink=1

    run_fio "$arm" read-buffered-1m "$rep" "$root" \
      --filename="$root/sources/read-b-r${rep}.bin" \
      --rw=read --readonly --bs=1m --size=512m --ioengine=sync --direct=0 --invalidate=1

    run_fio "$arm" read-direct-1m "$rep" "$root" \
      --filename="$root/sources/read-a.bin" \
      --rw=read --readonly --bs=1m --size=512m --ioengine=sync --direct=1 --invalidate=1

    run_fio "$arm" write-fsync-1m "$rep" "$root" \
      --directory="$root/work" --filename_format="${arm}-write-fsync-r${rep}.\$jobnum.bin" \
      --rw=write --bs=1m --size=256m --ioengine=sync --direct=0 --end_fsync=1 --unlink=1

    run_fio "$arm" randread-4k-qd1 "$rep" "$root" \
      --filename="$root/sources/read-a.bin" \
      --rw=randread --readonly --bs=4k --size=512m --ioengine=sync --direct=1 \
      --number_ios=2000 --randseed=12345 --randrepeat=1 --norandommap=1

    run_fio "$arm" randread-4k-qd32 "$rep" "$root" \
      --filename="$root/sources/read-a.bin" \
      --rw=randread --readonly --bs=4k --size=512m --ioengine=external:$r/toolroot/usr/lib64/fio/fio-libaio.so --direct=1 --iodepth=32 \
      --number_ios=2000 --randseed=12345 --randrepeat=1 --norandommap=1

    run_fio "$arm" multi-read-1m-x4 "$rep" "$root" \
      --filename="$root/sources/read-a.bin" \
      --rw=read --readonly --bs=1m --size=128m --offset_increment=128m \
      --numjobs=4 --ioengine=sync --direct=1 --invalidate=1

    run_fio "$arm" multi-write-1m-x4 "$rep" "$root" \
      --directory="$root/work" --filename_format="${arm}-multi-write-r${rep}.\$jobnum.bin" \
      --rw=write --bs=1m --size=128m --numjobs=4 --ioengine=sync --direct=0 --end_fsync=0 --unlink=1

    run_metadata "$arm" "$rep" "$root"
  done
done

echo "NFS deployment-observation battery complete"
