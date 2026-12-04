#!/bin/bash
# Run nine candidate pairs and nine same-binary placebo pairs synchronously.
# Usage: run-append-wait-paired.sh [/absolute/new/paired-confirmation-raw]
set -euo pipefail
umask 077

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
runner="$root/run-baseline.sh"
baseline_source=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-next-perf.hoKe9L/base
candidate_source=/v/global/user/m/mu/musumeci/tmp/omp/vbaurfs-next-perf.hoKe9L/candidate
baseline_client_sha=2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d
candidate_client_sha=2deefb07a67824174266d2f96c53ad40e8d6083e45fbbc14d0980fd260f7879d
baseline_server_sha=596b10073be5cba5a357f0239cf4109cef0148af6943ddc522cd108565f2bdd1
candidate_server_sha=737bb35ea940b7bf1d9cfe89038a4430941bd6736e6b6ffba1fd563ef05de06c
client_host=iml310.nyp-lab.ms.com
server_host=iml39.nyp-lab.ms.com
pairs=9
reps=4
port_base=${VBAURFS_PAIR_PORT_BASE:-47540}
case "$port_base" in *[!0-9]*|'') printf 'port base must be numeric\n' >&2; exit 2 ;; esac
port_base=$((10#$port_base))
placebo_port_offset=100
if [ "$port_base" -lt 1024 ] || [ "$((port_base + placebo_port_offset + 17))" -gt 65535 ]; then
  printf 'campaign port range is invalid\n' >&2
  exit 2
fi
session_id="append-wait.$(date -u +%Y%m%dT%H%M%SZ).$$.$RANDOM"

if [ "$#" -gt 1 ]; then
  printf 'usage: %s [/absolute/new/paired-confirmation-raw]\n' "$0" >&2
  exit 2
fi
raw_root=${1:-$root/paired-confirmation-raw}
case "$raw_root" in
  /*) ;;
  *) printf 'raw output must be an absolute new path\n' >&2; exit 2 ;;
esac
case "${raw_root##*/}" in
  paired-confirmation*) ;;
  *) printf 'raw output directory name must start with paired-confirmation\n' >&2; exit 2 ;;
esac
if [ -e "$raw_root" ] || [ -L "$raw_root" ]; then
  printf 'refusing existing raw output: %s\n' "$raw_root" >&2
  exit 1
fi
if [ ! -f "$runner" ]; then
  printf 'missing runner: %s\n' "$runner" >&2
  exit 1
fi
for source in "$baseline_source" "$candidate_source"; do
  for binary in vbaurfs-client vbaurfs-server; do
    if [ ! -f "$source/build/$binary" ]; then
      printf 'missing frozen binary: %s/build/%s\n' "$source" "$binary" >&2
      exit 1
    fi
  done
done
mkdir -- "$raw_root"

# The foreground runner owns its server, mounts, and runtime cleanup. Signal
# traps deliberately do not kill unrelated processes or discard raw evidence.
driver_finished=0
cleanup_driver() {
  local rc=$?
  trap - EXIT
  if [ "$driver_finished" -eq 0 ]; then
    printf 'PAIRED_DRIVER_INCOMPLETE raw_root=%s preserved=1\n' "$raw_root" >&2
  fi
  exit "$rc"
}
trap cleanup_driver EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

runner_sha=$(sha256sum -- "$runner")
runner_sha=${runner_sha%% *}
PAIRED_BASELINE_SOURCE="$baseline_source" \
PAIRED_CANDIDATE_SOURCE="$candidate_source" \
PAIRED_BASELINE_CLIENT_SHA="$baseline_client_sha" \
PAIRED_CANDIDATE_CLIENT_SHA="$candidate_client_sha" \
PAIRED_BASELINE_SERVER_SHA="$baseline_server_sha" \
PAIRED_CANDIDATE_SERVER_SHA="$candidate_server_sha" \
PAIRED_PORT_BASE="$port_base" \
PAIRED_RUNNER="$runner" PAIRED_RUNNER_SHA="$runner_sha" \
PAIRED_CLIENT_HOST="$client_host" PAIRED_SERVER_HOST="$server_host" \
python3 - "$raw_root/recipe.json" <<'PY'
import json
import os
import sys

recipe = {
    "schema_version": 2,
    "driver": "run-append-wait-paired.sh",
    "runner": os.environ["PAIRED_RUNNER"],
    "runner_sha256": os.environ["PAIRED_RUNNER_SHA"],
    "runner_environment": {
        "VBAURFS_BENCH_MODES": "shared single",
        "VBAURFS_BENCH_REPS": 4,
    },
    "pairs_per_series": 9,
    "measured_repetitions_per_mode": 4,
    "warmups_per_mode": 1,
    "pair_index_base": 0,
    "execution_order": {"even_pair": ["a", "b"], "odd_pair": ["b", "a"]},
    "port_scheme": {"base": int(os.environ["PAIRED_PORT_BASE"]), "placebo_offset": 100, "unique_port_per_arm": True},
    "series": {
        "candidate": {"a": "baseline", "b": "candidate"},
        "placebo": {"a": "baseline", "b": "baseline"},
    },
    "sources": {
        "baseline": {
            "path": os.environ["PAIRED_BASELINE_SOURCE"],
            "client_sha256": os.environ["PAIRED_BASELINE_CLIENT_SHA"],
            "server_sha256": os.environ["PAIRED_BASELINE_SERVER_SHA"],
        },
        "candidate": {
            "path": os.environ["PAIRED_CANDIDATE_SOURCE"],
            "client_sha256": os.environ["PAIRED_CANDIDATE_CLIENT_SHA"],
            "server_sha256": os.environ["PAIRED_CANDIDATE_SERVER_SHA"],
        },
    },
    "client_host": os.environ["PAIRED_CLIENT_HOST"],
    "server_host": os.environ["PAIRED_SERVER_HOST"],
    "delta_convention": "B-arm median minus A-arm median",
    "promotion_criterion_fixed_before_results": {
        "candidate_median_relative_gain_pct_minimum": 1.5,
        "candidate_pair_wins_required": 8,
        "candidate_median_delta_strictly_greater_than_placebo_max_absolute_delta": True,
        "candidate_busy_retry_reduction_pct_minimum": 90.0,
        "single_mode_within_placebo_bound": True,
        "candidate_server_append_gate_wait_must_fire": True,
    },
}
with open(sys.argv[1], "x", encoding="ascii") as stream:
    json.dump(recipe, stream, indent=2, sort_keys=True)
    stream.write("\n")
PY

capture_loadavg() {
  local host=$1 runtime=$2 phase=$3 require_absent=$4 destination=$5
  if [ -e "$destination" ] || [ -L "$destination" ]; then
    printf 'refusing existing loadavg capture: %s\n' "$destination" >&2
    return 1
  fi
  if ! ssh -T -o BatchMode=yes "$host" /bin/bash -s -- \
      "$host" "$runtime" "$phase" "$require_absent" \
      >"$destination" 2>"$destination.stderr" <<'REMOTE_CAPTURE'
set -euo pipefail
host=$1
runtime=$2
phase=$3
require_absent=$4
if [ "$require_absent" = yes ]; then
  for path in "$runtime" "$runtime.client" "$runtime.server"; do
    if [ -e "$path" ] || [ -L "$path" ]; then
      printf 'refusing existing runtime: %s\n' "$path" >&2
      exit 1
    fi
  done
fi
printf 'host=%s\nphase=%s\n' "$host" "$phase"
printf 'loadavg='
cat /proc/loadavg
printf 'LOADAVG_CAPTURE_COMPLETE\n'
REMOTE_CAPTURE
  then
    printf 'loadavg/runtime capture failed: host=%s phase=%s\n' "$host" "$phase" >&2
    return 1
  fi
  if ! grep -Fxq 'LOADAVG_CAPTURE_COMPLETE' "$destination"; then
    printf 'incomplete loadavg capture: %s\n' "$destination" >&2
    return 1
  fi
}

verify_local_arm() {
  local source=$1 expected_client=$2 expected_server=$3
  local client_line server_line actual_client actual_server
  client_line=$(sha256sum -- "$source/build/vbaurfs-client")
  server_line=$(sha256sum -- "$source/build/vbaurfs-server")
  actual_client=${client_line%% *}
  actual_server=${server_line%% *}
  if [ "$actual_client" != "$expected_client" ] || [ "$actual_server" != "$expected_server" ]; then
    printf 'frozen binary hash mismatch under %s\n' "$source" >&2
    return 1
  fi
  printf '%s  %s\n%s  %s\n' \
    "$actual_client" "$source/build/vbaurfs-client" \
    "$actual_server" "$source/build/vbaurfs-server"
}

verify_raw_hash() {
  local hashes=$1 binary=$2 expected=$3
  awk -v binary="$binary" -v expected="$expected" '
    $2 ~ ("/" binary "$") && $1 == expected { matches += 1 }
    END { exit(matches == 1 ? 0 : 1) }
  ' "$hashes"
}

sequence=0
for series in candidate placebo; do
  for ((pair=0; pair<pairs; ++pair)); do
    if ((pair % 2 == 0)); then
      order=(a b)
    else
      order=(b a)
    fi
    pair_dir="$raw_root/series-$series/$(printf 'pair-%02d' "$pair")"
    if [ -e "$pair_dir" ] || [ -L "$pair_dir" ]; then
      printf 'refusing existing pair directory: %s\n' "$pair_dir" >&2
      exit 1
    fi
    mkdir -p -- "$pair_dir"

    for position in 0 1; do
      side=${order[$position]}
      case "$series:$side" in
        candidate:a) variant=baseline ;;
        candidate:b) variant=candidate ;;
        placebo:a|placebo:b) variant=baseline ;;
        *) printf 'internal series/side error\n' >&2; exit 2 ;;
      esac
      if [ "$variant" = baseline ]; then
        source=$baseline_source
        expected_client=$baseline_client_sha
        expected_server=$baseline_server_sha
        expect_wait=0
      else
        source=$candidate_source
        expected_client=$candidate_client_sha
        expected_server=$candidate_server_sha
        expect_wait=1
      fi

      arm_base="$pair_dir/$side-$variant"
      arm_raw="$arm_base.raw"
      runner_log="$arm_base.runner.log"
      metadata="$arm_base.execution.json"
      port=$((port_base + 2 * pair + position))
      if [ "$series" = placebo ]; then port=$((port + placebo_port_offset)); fi
      runtime="/dev/shm/$session_id.series-$series.pair-$(printf '%02d' "$pair").$side"
      for path in "$arm_raw" "$runner_log" "$metadata" "$runtime"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
          printf 'refusing existing arm path: %s\n' "$path" >&2
          exit 1
        fi
      done

      identity=$(verify_local_arm "$source" "$expected_client" "$expected_server")
      printf '%s\n' "$identity" >"$arm_base.driver-executable.sha256"
      started=$(date -u +%Y-%m-%dT%H:%M:%SZ)
      capture_loadavg "$client_host" "$runtime" start yes "$arm_base.load-start.$client_host.txt"
      capture_loadavg "$server_host" "$runtime" start yes "$arm_base.load-start.$server_host.txt"

      set +e
      VBAURFS_BENCH_SOURCE="$source" \
      VBAURFS_BENCH_RUNTIME="$runtime" \
      VBAURFS_BENCH_OUT="$arm_raw" \
      VBAURFS_BENCH_PORT="$port" \
      VBAURFS_BENCH_MODES="shared single" \
      VBAURFS_BENCH_REPS="$reps" \
      VBAURFS_BENCH_EXPECT_APPEND_WAIT="$expect_wait" \
        /bin/bash "$runner" >"$runner_log" 2>&1
      runner_rc=$?
      set -e

      # The runner is always synchronous. Capture both end loads even after a
      # runner failure, then stop without starting any subsequent arm.
      end_client_rc=0
      end_server_rc=0
      set +e
      capture_loadavg "$client_host" "$runtime" end no "$arm_base.load-end.$client_host.txt"
      end_client_rc=$?
      capture_loadavg "$server_host" "$runtime" end no "$arm_base.load-end.$server_host.txt"
      end_server_rc=$?
      set -e
      ended=$(date -u +%Y-%m-%dT%H:%M:%SZ)

      validation_error=
      if [ "$runner_rc" -eq 0 ]; then
        for required in shared.results.jsonl shared-client-a.log shared-client-b.log \
            single.results.jsonl single-client-a.log single-client-b.log \
            shared-warmup.json single-warmup.json lab-identities.txt frozen-binary.sha256 \
            server-metrics.csv server-config.ini retry-totals.txt negative-control.log; do
          if [ ! -f "$arm_raw/$required" ]; then
            validation_error="$validation_error missing:$required"
          fi
        done
        if [ -z "$validation_error" ]; then
          verify_raw_hash "$arm_raw/frozen-binary.sha256" vbaurfs-client "$expected_client" || \
            validation_error="$validation_error client-hash-mismatch"
          verify_raw_hash "$arm_raw/frozen-binary.sha256" vbaurfs-server "$expected_server" || \
            validation_error="$validation_error server-hash-mismatch"
          grep -Fqx 'workers=16' "$arm_raw/server-config.ini" || \
            validation_error="$validation_error server-worker-config-mismatch"
          if [ "$expect_wait" = 1 ]; then
            server_waits=$(awk -F, '$2=="server.write.append_gate.waits" {sum += $4} END {print sum + 0}' \
              "$arm_raw/server-metrics.csv")
            if [ "$server_waits" -le 0 ]; then
              validation_error="$validation_error append-wait-not-engaged"
            else
              printf 'APPEND_WAIT_ENGAGED waits=%s\n' "$server_waits" >"$arm_raw/server-wait-validation.txt"
            fi
          fi
        fi
      fi
      status=completed
      if [ "$runner_rc" -ne 0 ] || [ "$end_client_rc" -ne 0 ] || \
          [ "$end_server_rc" -ne 0 ] || [ -n "$validation_error" ]; then
        status=failed
      fi

      PAIRED_META_SERIES="$series" PAIRED_META_PAIR="$pair" PAIRED_META_SIDE="$side" \
      PAIRED_META_POSITION="$position" PAIRED_META_SEQUENCE="$sequence" \
      PAIRED_META_VARIANT="$variant" PAIRED_META_SOURCE="$source" \
      PAIRED_META_CLIENT_SHA="$expected_client" PAIRED_META_SERVER_SHA="$expected_server" \
      PAIRED_META_EXPECT_WAIT="$expect_wait" PAIRED_META_RUNTIME="$runtime" PAIRED_META_PORT="$port" PAIRED_META_RAW_ROOT="$raw_root" \
      PAIRED_META_ARM_BASE="$arm_base" PAIRED_META_ARM_RAW="$arm_raw" \
      PAIRED_META_RUNNER="$runner" PAIRED_META_RUNNER_RC="$runner_rc" \
      PAIRED_META_STATUS="$status" PAIRED_META_VALIDATION_ERROR="$validation_error" \
      PAIRED_META_STARTED="$started" PAIRED_META_ENDED="$ended" \
      PAIRED_META_END_CLIENT_RC="$end_client_rc" PAIRED_META_END_SERVER_RC="$end_server_rc" \
      PAIRED_META_CLIENT_HOST="$client_host" PAIRED_META_SERVER_HOST="$server_host" \
      python3 - "$metadata" <<'PY'
import json
import os
import sys

env = os.environ
root = env["PAIRED_META_RAW_ROOT"]
base = env["PAIRED_META_ARM_BASE"]
client = env["PAIRED_META_CLIENT_HOST"]
server = env["PAIRED_META_SERVER_HOST"]
relative = lambda path: os.path.relpath(path, root)
record = {
    "schema_version": 2,
    "sequence": int(env["PAIRED_META_SEQUENCE"]),
    "series": env["PAIRED_META_SERIES"],
    "pair": int(env["PAIRED_META_PAIR"]),
    "side": env["PAIRED_META_SIDE"],
    "position_in_pair": int(env["PAIRED_META_POSITION"]),
    "variant": env["PAIRED_META_VARIANT"],
    "started_utc": env["PAIRED_META_STARTED"],
    "ended_utc": env["PAIRED_META_ENDED"],
    "source": env["PAIRED_META_SOURCE"],
    "runtime": env["PAIRED_META_RUNTIME"],
    "port": int(env["PAIRED_META_PORT"]),
    "raw_dir": relative(env["PAIRED_META_ARM_RAW"]),
    "runner_log": relative(base + ".runner.log"),
    "driver_executable_sha256": relative(base + ".driver-executable.sha256"),
    "expected_hashes": {
        "client_sha256": env["PAIRED_META_CLIENT_SHA"],
        "server_sha256": env["PAIRED_META_SERVER_SHA"],
    },
    "expected_server_append_wait": env["PAIRED_META_EXPECT_WAIT"] == "1",
    "runner": {
        "path": env["PAIRED_META_RUNNER"],
        "environment": {
            "VBAURFS_BENCH_SOURCE": env["PAIRED_META_SOURCE"],
            "VBAURFS_BENCH_RUNTIME": env["PAIRED_META_RUNTIME"],
            "VBAURFS_BENCH_OUT": env["PAIRED_META_ARM_RAW"],
            "VBAURFS_BENCH_MODES": "shared single",
            "VBAURFS_BENCH_REPS": "4",
            "VBAURFS_BENCH_PORT": env["PAIRED_META_PORT"],
            "VBAURFS_BENCH_EXPECT_APPEND_WAIT": env["PAIRED_META_EXPECT_WAIT"],
        },
        "exit_code": int(env["PAIRED_META_RUNNER_RC"]),
        "status": env["PAIRED_META_STATUS"],
        "validation_error": env["PAIRED_META_VALIDATION_ERROR"],
    },
    "loadavg": {
        "start": {
            client: relative(base + ".load-start." + client + ".txt"),
            server: relative(base + ".load-start." + server + ".txt"),
        },
        "end": {
            client: relative(base + ".load-end." + client + ".txt"),
            server: relative(base + ".load-end." + server + ".txt"),
        },
        "end_capture_exit_codes": {
            "client": int(env["PAIRED_META_END_CLIENT_RC"]),
            "server": int(env["PAIRED_META_END_SERVER_RC"]),
        },
    },
}
with open(sys.argv[1], "x", encoding="ascii") as stream:
    json.dump(record, stream, indent=2, sort_keys=True)
    stream.write("\n")
PY
      if [ "$status" != completed ]; then
        printf 'arm failed: series=%s pair=%s side=%s runner_rc=%s%s\n' \
          "$series" "$pair" "$side" "$runner_rc" "$validation_error" >&2
        exit 1
      fi
      printf 'PAIRED_ARM_COMPLETE series=%s pair=%02d position=%d side=%s variant=%s sequence=%d\n' \
        "$series" "$pair" "$position" "$side" "$variant" "$sequence"
      sequence=$((sequence + 1))
    done
  done
done

PAIRED_COMPLETE_ARMS="$sequence" python3 - "$raw_root/driver-complete.json" <<'PY'
import json
import os
import sys

completed = int(os.environ["PAIRED_COMPLETE_ARMS"])
if completed != 4 * 9:
    raise SystemExit("internal completion count mismatch: %d" % completed)
record = {
    "schema_version": 2,
    "complete": True,
    "series": ["candidate", "placebo"],
    "pairs_per_series": 9,
    "measured_repetitions_per_mode": 4,
    "warmups_per_mode": 1,
    "arms_completed": completed,
    "modes": ["shared", "single"],
    "measured_samples_per_series_side_per_mode": 36,
    "measured_samples_per_series_side": 72,
    "server_metrics_scope": "one final snapshot covering both modes",
}
with open(sys.argv[1], "x", encoding="ascii") as stream:
    json.dump(record, stream, indent=2, sort_keys=True)
    stream.write("\n")
PY

driver_finished=1
printf 'PAIRED_CONFIRMATION_COMPLETE raw_root=%s\n' "$raw_root"
