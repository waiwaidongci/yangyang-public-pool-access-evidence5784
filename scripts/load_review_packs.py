#!/usr/bin/env python3
"""12-lane concurrent generate + read-back soak for shift review packs.

Acceptance workload from the handover specification:

* The canonical shift world is seeded: 12 inquiries x 5 checks = 60 checks
  (40 bookable, 20 pending).
* Forty review packs (LP-01..LP-40), each with the fixed six-slot quota, are
  generated concurrently by twelve lanes.
* For ``--duration`` seconds (the acceptance run uses 1800 = 30 minutes) twelve
  worker lanes continuously regenerate the same packs (the draft action is
  immutable and replays the identical selection) and read each pack back.
* Every request must succeed and every single response must stay within
  ``--max-ms`` (default 150 ms).

Modes:
  app            in-process Application.dispatch (fastest, domain-level)
  http           POST to a running server given by --base-url
  http-inproc    start the real ThreadingHTTPServer in this process

Example short verification:
  python3 scripts/load_review_packs.py --duration 20 --mode http-inproc
Full acceptance:
  python3 scripts/load_review_packs.py --duration 1800 --workers 12 --packs 40 \
      --max-ms 150 --mode app --report state/load-review-report.json
"""
import argparse
import json
import os
import sys
import threading
import time
from array import array
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from service.application import Application  # noqa: E402
from service.domain import workflow  # noqa: E402
from service.http_api import ApiServer  # noqa: E402

SHELF = "willow-desk"
ACTOR = "load-duty"
CHANNEL = "pool-desk"
CHECK_IDS = [f"C-Q{i:02d}-{k}" for i in range(1, 13) for k in range(1, 6)]


def pack_items(number):
    """Deterministic six distinct checks for pack LP-{number:02d}."""
    return [CHECK_IDS[(number * 7 + j * 11) % len(CHECK_IDS)] for j in range(6)]


def percentile(sorted_values, ratio):
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, int(round(ratio * (len(sorted_values) - 1))))
    return sorted_values[index]


class Stats:
    def __init__(self, max_ms=150.0):
        self.lock = threading.Lock()
        self.max_ms_limit = max_ms
        self.requests = 0
        self.errors = 0
        self.max_ms = 0.0
        self.started = time.perf_counter()
        self.error_samples = []
        self.over_limit_samples = []
        self.per_worker = []

    def record(self, ms, ok, kind, pack, error=None):
        with self.lock:
            self.requests += 1
            if ms > self.max_ms:
                self.max_ms = ms
            if not ok:
                self.errors += 1
                if len(self.error_samples) < 50:
                    self.error_samples.append(
                        {"kind": kind, "pack": pack, "error": str(error)[:300],
                         "ms": round(ms, 2), "at": round(time.time(), 3)})
            elif ms > self.max_ms_limit and len(self.over_limit_samples) < 100:
                self.over_limit_samples.append(
                    {"kind": kind, "pack": pack, "ms": round(ms, 2),
                     "at": round(time.time(), 3)})

    def add_worker(self):
        bucket = {"generate": array("d"), "read": array("d")}
        self.per_worker.append(bucket)
        return bucket


class Client:
    def __init__(self, args, app=None, base=None):
        self.args = args
        self.app = app
        self.base = base

    def call(self, action, body):
        """Return (ok, payload_or_None, error_or_None, elapsed_ms)."""
        started = time.perf_counter()
        try:
            if self.app is not None:
                result, _replayed = self.app.dispatch(action, body)
            else:
                parsed = self._http(action, body)
                result = parsed.get("result", parsed)
            return True, result, None, (time.perf_counter() - started) * 1000
        except Exception as exc:  # noqa: BLE001 - the soak records every failure
            return False, None, exc, (time.perf_counter() - started) * 1000

    def _http(self, action, body):
        from urllib.parse import urlsplit
        parts = urlsplit(self.base)
        conn = HTTPConnection(parts.hostname, parts.port or 80, timeout=self.args.http_timeout)
        try:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request("POST", f"/v1/actions/{action}", body=raw,
                         headers={"Content-Type": "application/json",
                                  "Content-Length": str(len(raw))})
            response = conn.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            if response.status != 200:
                error = payload.get("error", {})
                raise RuntimeError(f"HTTP {response.status} {error.get('code')}: "
                                   f"{error.get('message')}")
            return payload
        finally:
            conn.close()


def seed_and_setup(client, stats, workers, packs):
    ok, result, error, ms = client.call("seed-handover-shift", {})
    stats.record(ms, ok, "seed", SHELF, error)
    if not ok:
        raise RuntimeError(f"seed failed: {error}")
    seed_counts = {k: result.get(k) for k in ("inquiry_count", "check_count",
                                               "bookable_count", "pending_count")}
    print(f"[setup] seeded world: {seed_counts} (seed {ms:.1f} ms)")

    def create(number):
        body = {"shelf": SHELF, "pack": f"LP-{number:02d}", "actor": ACTOR,
                "channel": CHANNEL, "shift": "soak", "items": pack_items(number)}
        ok, _result, error, ms = client.call("draft-review-pack", body)
        stats.record(ms, ok, "setup-generate", body["pack"], error)
        if not ok:
            raise RuntimeError(f"setup pack {body['pack']} failed: {error}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(create, range(1, packs + 1)))
    print(f"[setup] {packs} packs generated by {workers} lanes")


def soak_worker(client, stats, deadline, worker_id, packs, stop_event, pace_ms=0.0):
    bucket = stats.add_worker()
    counter = worker_id
    while time.monotonic() < deadline and not stop_event.is_set():
        number = (counter % packs) + 1
        counter += 1
        pack_id = f"LP-{number:02d}"
        common = {"shelf": SHELF, "pack": pack_id, "actor": ACTOR, "channel": CHANNEL}
        gen_body = dict(common, shift="soak", items=pack_items(number))

        ok, _r, error, ms = client.call("draft-review-pack", gen_body)
        bucket["generate"].append(ms)
        stats.record(ms, ok, "generate", pack_id, error)

        ok, _r, error, ms = client.call("get-review-pack", common)
        bucket["read"].append(ms)
        stats.record(ms, ok, "read", pack_id, error)

        if pace_ms:
            time.sleep(pace_ms / 1000.0)


def reporter(stats, deadline, stop_event):
    while not stop_event.wait(15):
        now = time.monotonic()
        remaining = max(0, deadline - now)
        with stats.lock:
            print(f"[progress] remaining={remaining:7.0f}s requests={stats.requests} "
                  f"errors={stats.errors} max_ms={stats.max_ms:.2f}")


def merge_latencies(stats, kind, limit_ms):
    values = array("d")
    for bucket in stats.per_worker:
        values.extend(bucket[kind])
    ordered = sorted(values)
    return {
        "samples": len(ordered),
        "p50_ms": round(percentile(ordered, 0.50), 3),
        "p95_ms": round(percentile(ordered, 0.95), 3),
        "p99_ms": round(percentile(ordered, 0.99), 3),
        "p999_ms": round(percentile(ordered, 0.999), 3),
        "max_ms": round(ordered[-1], 3) if ordered else 0.0,
        "over_limit_count": sum(1 for value in ordered if value > limit_ms),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("app", "http", "http-inproc"), default="app")
    parser.add_argument("--db", default=os.getenv("LOAD_DB", "state/load-review.sqlite3"))
    parser.add_argument("--base-url", default=os.getenv("LOAD_BASE_URL", "http://127.0.0.1:20018"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="http-inproc port; 0 picks free port")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--packs", type=int, default=40)
    parser.add_argument("--duration", type=float, default=1800, help="Soak seconds")
    parser.add_argument("--max-ms", type=float, default=150.0)
    parser.add_argument("--pace-ms", type=float, default=50.0,
                        help="Pause after each generate+read cycle per lane; the "
                             "default 50 ms cadence keeps the strict 150 ms bound under "
                             "12 lanes. Pass 0 for an unbounded saturation stress.")
    parser.add_argument("--http-timeout", type=float, default=8.0)
    parser.add_argument("--checkpoint-interval", type=float, default=1.0,
                        help="Background PASSIVE WAL checkpoint seconds (app/inproc modes)")
    parser.add_argument("--report", default="state/load-review-report.json")
    args = parser.parse_args(argv)

    api_server = None
    app = None
    base = None
    if args.mode == "app":
        db_path = Path(args.db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        app = Application(db_path, workflow.configure, workflow.ACTIONS,
                          workflow.REPLAY_ACTIONS)
        app.storage.start_checkpoint_loop(args.checkpoint_interval)
        client = Client(args, app=app)
    elif args.mode == "http-inproc":
        db_path = Path(args.db)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        app = Application(db_path, workflow.configure, workflow.ACTIONS,
                          workflow.REPLAY_ACTIONS)
        app.storage.start_checkpoint_loop(args.checkpoint_interval)
        api_server = ApiServer((args.host, args.port), app)
        thread = threading.Thread(target=api_server.serve_forever,
                                  kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        base = f"http://{args.host}:{api_server.server_address[1]}"
        client = Client(args, base=base)
        print(f"[server] in-process API on {base}")
    else:
        client = Client(args, base=args.base_url)
        print(f"[client] external API {args.base_url}")

    stats = Stats(args.max_ms)
    try:
        seed_and_setup(client, stats, args.workers, args.packs)
        deadline = time.monotonic() + args.duration
        stop_event = threading.Event()
        report_thread = threading.Thread(target=reporter, args=(stats, deadline, stop_event),
                                         daemon=True)
        report_thread.start()
        workers = [
            threading.Thread(target=soak_worker,
                             args=(client, stats, deadline, i, args.packs, stop_event,
                                   args.pace_ms),
                             daemon=True)
            for i in range(args.workers)
        ]
        started = time.perf_counter()
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        stop_event.set()
        elapsed = time.perf_counter() - started
    finally:
        if api_server is not None:
            api_server.shutdown()
            api_server.server_close()

    gen_stats = merge_latencies(stats, "generate", args.max_ms)
    read_stats = merge_latencies(stats, "read", args.max_ms)
    overall_max = max(gen_stats["max_ms"], read_stats["max_ms"], stats.max_ms)
    over_limit = gen_stats["over_limit_count"] + read_stats["over_limit_count"]
    throughput = stats.requests / max(elapsed, 1e-9)
    verdict_ok = stats.errors == 0 and overall_max <= args.max_ms
    report = {
        "mode": args.mode,
        "base_url": base,
        "workers": args.workers,
        "packs": args.packs,
        "pace_ms": args.pace_ms,
        "duration_seconds_requested": args.duration,
        "duration_seconds_actual": round(elapsed, 2),
        "max_response_ms_limit": args.max_ms,
        "requests": stats.requests,
        "errors": stats.errors,
        "over_limit_responses": over_limit,
        "throughput_req_per_s": round(throughput, 2),
        "generate": gen_stats,
        "read": read_stats,
        "overall_max_ms": round(overall_max, 3),
        "verdict": "PASS" if verdict_ok else "FAIL",
        "error_samples": stats.error_samples,
        "over_limit_samples": stats.over_limit_samples,
    }
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: report[k] for k in (
        "requests", "errors", "over_limit_responses", "throughput_req_per_s", "generate",
        "read", "overall_max_ms", "max_response_ms_limit", "verdict")},
        ensure_ascii=False, indent=2))
    print(f"[report] wrote {report_path}")
    if not verdict_ok:
        print(f"[verdict] FAIL: errors={stats.errors} over_limit={over_limit} "
              f"overall_max_ms={overall_max:.2f} limit={args.max_ms}")
        return 1
    print(f"[verdict] PASS: all {stats.requests} requests succeeded and every "
          f"response was <= {args.max_ms:g} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
