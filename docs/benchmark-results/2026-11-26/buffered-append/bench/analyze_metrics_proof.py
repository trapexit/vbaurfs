#!/usr/bin/env python3
"""Extract mechanism counters from one unscored metrics-on append leg."""
import argparse
import csv
import json
import pathlib


def last_metric(path, name, kind="summary"):
    found = None
    if not path.exists():
        return None
    for fields in csv.reader(path.read_text(encoding="ascii", errors="replace").splitlines()):
        if len(fields) == 6 and fields[0] == kind and fields[1] == name:
            found = {
                "type": fields[0], "name": fields[1], "count": int(fields[2]),
                "total": int(fields[3]), "min": int(fields[4]), "max": int(fields[5]),
                "mean": int(fields[3]) / int(fields[2]) if int(fields[2]) else None,
                "artifact": path.name,
            }
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("result", type=pathlib.Path)
    args = parser.parse_args()
    data = json.loads((args.result / "results.json").read_text(encoding="ascii"))
    trials = data.get("append_trials", [])
    success = (data.get("status") == "COMPLETE" and len(trials) == 1 and
               trials[0].get("integrity_ok") and not data.get("cleanup_errors") and
               data.get("metrics_environment", {}).get("metrics_enabled") is True)
    server_write = last_metric(args.result / "server.log", "server.write.handle.requested_bytes")
    server_written = last_metric(args.result / "server.log", "server.write.handle.written_bytes")
    arm = data["arms"][0]["name"]
    send = last_metric(args.result / (arm + ".log"), "transport.sender.bytes")
    expected_records = data["unscored_diagnostic"]["application_write_calls"]
    expected_bytes = data["unscored_diagnostic"]["application_payload_bytes"]
    checks = {
        "one_verified_trial": success,
        "server_write_metric_present": server_write is not None,
        "server_written_metric_present": server_written is not None,
        "client_send_metric_present": send is not None,
        "all_application_bytes_reached_server": bool(
            server_written and server_written["total"] == expected_bytes),
    }
    if server_write:
        checks["server_write_request_total_matches_application_bytes"] = (
            server_write["total"] == expected_bytes)
    output = {
        "schema_version": 1, "arm": arm,
        "score": "UNSCORED METRICS-ON MECHANISM PROOF; NOT A PERFORMANCE TRIAL",
        "binary_sha256": data.get("binary_sha256"),
        "candidate_config": data.get("metrics_proof_config"),
        "application_write_calls": expected_records,
        "application_payload_bytes": expected_bytes,
        "application_record_bytes": data["unscored_diagnostic"]["application_record_bytes"],
        "backend_integrity_ok": trials[0].get("integrity_ok") if trials else False,
        "server_write_handle_requested_bytes": server_write,
        "server_write_handle_written_bytes": server_written,
        "server_writefh_requests_per_application_write": (
            server_write["count"] / expected_records if server_write else None),
        "transport_sender_bytes": send,
        "transport_sender_scope": (
            "All client sender writes on this fresh mount, including control frames. "
            "The runtime exports count,total,min,max; mean is derived. "
            "A bucketed per-size histogram is not exported and is not fabricated here."),
        "checks": checks, "complete": all(checks.values()),
    }
    (args.result / "metrics-analysis.json").write_text(
        json.dumps(output, indent=2, sort_keys=True) + "\n", encoding="ascii")
    lines = [
        "UNSCORED metrics proof arm=%s" % arm,
        "application writes=%d bytes=%d" % (expected_records, expected_bytes),
        "server WriteFH requested: %s" % json.dumps(server_write, sort_keys=True),
        "server WriteFH written: %s" % json.dumps(server_written, sort_keys=True),
        "transport sends: %s" % json.dumps(send, sort_keys=True),
        "complete=%s" % output["complete"],
    ]
    (args.result / "metrics-analysis.txt").write_text("\n".join(lines) + "\n", encoding="ascii")
    print("\n".join(lines))
    return 0 if output["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
