#!/usr/bin/env python3
"""Load test for an aanya brain: many people chatting at once plus a few
coding-agent runs, while the box's memory and load are sampled.

What it does
- Opens N concurrent ``POST /ask/stream`` requests with a one-word prompt
  as the admin (the master token in ``AANYA_API_TOKEN``), in waves, and
  records time to first byte, time to the answer, and failures.
- Optionally dispatches M background tasks AS A SIGNED-IN TEST USER (so they
  take the confined, sandboxed path) that each run a tiny coding-agent job,
  and waits for them to finish.
- Optionally samples ``free -m`` / load average on the box over SSH every
  few seconds and reports the peak.

It prints a summary and writes the raw rows to a JSON file. It never prints
a token or a password.

Usage
  AANYA_API_TOKEN=… scripts/loadtest_server.py --server https://api.doitaanya.com \\
      --streams 30 --waves 2 \\
      --agents 3 --user you@example.test --password-env LOADTEST_PASSWORD \\
      --ssh ubuntu@203.0.113.10 --ssh-key ~/.ssh/key.pem \\
      --out /tmp/loadtest.json

Costs: every stream is a real model call (one short cached prompt each) and
every agent task is a real Claude Code / Cursor run. Keep the numbers modest.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

STREAM_PROMPT = "Reply with exactly the single word: ok"
AGENT_PROMPT = (
    "Start a background task that uses the claude_code tool to create a folder named "
    "loadtest-{n} in my workspace containing one file hello.txt with the text hi. "
    "Nothing else; do not ask me anything."
)


def _req(server: str, path: str, token: str, body: dict | None = None, timeout: float = 60.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        server.rstrip("/") + path,
        data=data,
        method="POST" if body is not None else "GET",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode() or "null")


def login(server: str, email: str, password: str) -> str:
    req = urllib.request.Request(
        server.rstrip("/") + "/auth/login",
        data=json.dumps({"email": email, "password": password}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())["token"]


def one_stream(server: str, token: str, idx: int, timeout: float) -> dict:
    row = {"idx": idx, "ok": False, "ttfb_s": None, "answer_s": None, "status": None, "error": None}
    t0 = time.monotonic()
    req = urllib.request.Request(
        server.rstrip("/") + "/ask/stream",
        data=json.dumps({"text": STREAM_PROMPT}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "text/event-stream"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            row["status"] = resp.status
            first = True
            for raw in resp:
                if first:
                    row["ttfb_s"] = round(time.monotonic() - t0, 3)
                    first = False
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    ev = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if ev.get("type") == "answer":
                    row["answer_s"] = round(time.monotonic() - t0, 3)
                    row["ok"] = True
                    break
                if ev.get("type") == "error":
                    row["error"] = str(ev.get("error"))[:200]
                    break
    except urllib.error.HTTPError as exc:
        row["status"] = exc.code
        row["error"] = f"HTTP {exc.code} {exc.headers.get('Retry-After', '')}".strip()
    except Exception as exc:  # noqa: BLE001 — a load test reports, never raises
        row["error"] = f"{type(exc).__name__}: {exc}"[:200]
    row["total_s"] = round(time.monotonic() - t0, 3)
    return row


def run_streams(server: str, token: str, n: int, waves: int, timeout: float) -> list[dict]:
    rows: list[dict] = []
    lock = threading.Lock()
    for wave in range(waves):
        threads = []
        for i in range(n):
            idx = wave * n + i

            def go(idx=idx):
                r = one_stream(server, token, idx, timeout)
                with lock:
                    rows.append(r)
                    mark = "ok" if r["ok"] else "FAIL"
                    print(f"  stream {idx:3d}: {mark} ttfb={r['ttfb_s']} answer={r['answer_s']} {r['error'] or ''}", flush=True)

            t = threading.Thread(target=go, daemon=True)
            t.start()
            threads.append(t)
            time.sleep(0.05)  # a burst, not a perfectly simultaneous one
        for t in threads:
            t.join(timeout + 5)
    return rows


def run_agents(server: str, token: str, m: int, wait_s: float) -> list[dict]:
    """Ask for M agent tasks as the test user, then poll /tasks until done."""
    started = time.monotonic()
    for n in range(m):
        try:
            status, body = _req(server, "/ask", token, {"text": AGENT_PROMPT.format(n=n)}, timeout=180)
            print(f"  agent request {n}: HTTP {status} — {str((body or {}).get('answer', ''))[:120]}", flush=True)
        except urllib.error.HTTPError as exc:
            print(f"  agent request {n}: HTTP {exc.code} {exc.headers.get('Retry-After', '')}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  agent request {n}: {type(exc).__name__}: {exc}", flush=True)
    rows: list[dict] = []
    seen: dict = {}
    while time.monotonic() - started < wait_s:
        try:
            _, tasks = _req(server, "/tasks", token, timeout=30)
        except Exception as exc:  # noqa: BLE001
            print(f"  /tasks: {type(exc).__name__}: {exc}", flush=True)
            time.sleep(5)
            continue
        items = tasks.get("tasks", tasks) if isinstance(tasks, dict) else tasks
        active = 0
        for t in items or []:
            tid = str(t.get("id") or t.get("task_id"))
            st = str(t.get("status"))
            seen[tid] = {"id": tid, "title": t.get("title"), "status": st,
                         "started_at": t.get("started_at"), "finished_at": t.get("finished_at") or t.get("ended_at"),
                         "error": (t.get("error") or "")[:200]}
            if st in ("queued", "running"):
                active += 1
        print(f"  tasks: {len(seen)} seen, {active} active, {int(time.monotonic() - started)}s elapsed", flush=True)
        if seen and active == 0:
            break
        time.sleep(10)
    rows = list(seen.values())
    return rows


class BoxSampler:
    """Samples memory and load over SSH every few seconds."""

    def __init__(self, ssh: str, key: str | None, every: float = 5.0):
        self.ssh = ssh
        self.key = key
        self.every = every
        self.samples: list[dict] = []
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def _cmd(self) -> list[str]:
        base = ["ssh", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"]
        if self.key:
            base += ["-i", os.path.expanduser(self.key)]
        return base + [self.ssh, "free -m | awk 'NR==2{print $3, $7}'; cat /proc/loadavg | cut -d' ' -f1; "
                       "ps -eo rss=,args= | awk '$0 ~ /claude|cursor-agent|bwrap/ {s+=$1} END {print int(s/1024)}'"]

    def _run(self):
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                out = subprocess.run(self._cmd(), capture_output=True, text=True, timeout=20).stdout.split()
                if len(out) >= 4:
                    self.samples.append({"t": time.time(), "used_mb": int(out[0]), "avail_mb": int(out[1]),
                                         "load1": float(out[2]), "agents_mb": int(out[3])})
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(max(0.5, self.every - (time.monotonic() - t0)))

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()
        self._t.join(25)

    def summary(self) -> dict:
        if not self.samples:
            return {"samples": 0}
        return {
            "samples": len(self.samples),
            "peak_used_mb": max(s["used_mb"] for s in self.samples),
            "min_avail_mb": min(s["avail_mb"] for s in self.samples),
            "peak_load1": max(s["load1"] for s in self.samples),
            "peak_agents_mb": max(s["agents_mb"] for s in self.samples),
            "first": self.samples[0], "last": self.samples[-1],
        }


def pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round((p / 100) * (len(xs) - 1))))
    return xs[k]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", required=True)
    ap.add_argument("--streams", type=int, default=10, help="concurrent /ask/stream requests per wave")
    ap.add_argument("--waves", type=int, default=1)
    ap.add_argument("--stream-timeout", type=float, default=180.0)
    ap.add_argument("--agents", type=int, default=0, help="background coding-agent tasks as the test user")
    ap.add_argument("--agents-wait", type=float, default=900.0, help="seconds to wait for the agent tasks")
    ap.add_argument("--user", help="test user's email for the agent tasks (confined, sandboxed)")
    ap.add_argument("--password-env", default="LOADTEST_PASSWORD", help="env var holding that user's password")
    ap.add_argument("--ssh", help="user@host to sample free/load on the box")
    ap.add_argument("--ssh-key")
    ap.add_argument("--out", default="loadtest.json")
    args = ap.parse_args()

    token = os.environ.get("AANYA_API_TOKEN", "").strip()
    if not token:
        print("AANYA_API_TOKEN is not set", file=sys.stderr)
        return 2
    user_token = None
    if args.agents:
        pw = os.environ.get(args.password_env, "")
        if not (args.user and pw):
            print("--agents needs --user and the password in the env var named by --password-env", file=sys.stderr)
            return 2
        user_token = login(args.server, args.user, pw)
        print(f"signed in as {args.user} for the agent tasks")

    sampler = BoxSampler(args.ssh, args.ssh_key) if args.ssh else None
    if sampler:
        sampler.start()
    report: dict = {"server": args.server, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "streams_per_wave": args.streams, "waves": args.waves, "agents": args.agents}
    try:
        # Agents first so they are running while the streams arrive — the
        # realistic shape: builds in the background, people chatting on top.
        agent_thread = None
        agent_rows: list[dict] = []
        if args.agents and user_token:
            print(f"dispatching {args.agents} agent task(s)…", flush=True)

            def agents():
                agent_rows.extend(run_agents(args.server, user_token, args.agents, args.agents_wait))

            agent_thread = threading.Thread(target=agents, daemon=True)
            agent_thread.start()
            time.sleep(20)  # let them get going
        print(f"opening {args.streams} stream(s) x {args.waves} wave(s)…", flush=True)
        stream_rows = run_streams(args.server, token, args.streams, args.waves, args.stream_timeout)
        if agent_thread:
            print("waiting for the agent tasks…", flush=True)
            agent_thread.join(args.agents_wait + 60)
    finally:
        if sampler:
            sampler.stop()

    oks = [r for r in stream_rows if r["ok"]]
    ttfb = [r["ttfb_s"] for r in oks if r["ttfb_s"] is not None]
    ans = [r["answer_s"] for r in oks if r["answer_s"] is not None]
    errors: dict = {}
    for r in stream_rows:
        if not r["ok"]:
            errors[r["error"] or f"HTTP {r['status']}"] = errors.get(r["error"] or f"HTTP {r['status']}", 0) + 1
    report["streams"] = {
        "total": len(stream_rows), "ok": len(oks), "failed": len(stream_rows) - len(oks), "errors": errors,
        "ttfb_p50": pct(ttfb, 50), "ttfb_p95": pct(ttfb, 95),
        "answer_p50": pct(ans, 50), "answer_p95": pct(ans, 95), "answer_max": max(ans) if ans else None,
        "answer_mean": round(statistics.fmean(ans), 2) if ans else None,
        "rows": stream_rows,
    }
    report["agent_tasks"] = {
        "requested": args.agents,
        "done": sum(1 for t in agent_rows if t["status"] == "done"),
        "failed": sum(1 for t in agent_rows if t["status"] in ("failed", "interrupted")),
        "other": sum(1 for t in agent_rows if t["status"] not in ("done", "failed", "interrupted")),
        "rows": agent_rows,
    }
    report["box"] = sampler.summary() if sampler else None
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)

    s = report["streams"]
    print("\n== streams ==")
    print(f"  {s['ok']}/{s['total']} answered; p50 first byte {s['ttfb_p50']}s, p50 answer {s['answer_p50']}s, "
          f"p95 answer {s['answer_p95']}s, max {s['answer_max']}s")
    if errors:
        print(f"  failures: {errors}")
    a = report["agent_tasks"]
    if args.agents:
        print("== agent tasks ==")
        print(f"  {a['done']} done, {a['failed']} failed, {a['other']} other of {a['requested']}")
    if sampler:
        b = report["box"]
        print("== box ==")
        if b.get("samples"):
            print(f"  peak used {b['peak_used_mb']} MB, lowest available {b['min_avail_mb']} MB, "
                  f"peak load {b['peak_load1']}, peak agent processes {b['peak_agents_mb']} MB over {b['samples']} samples")
        else:
            print("  no samples (ssh failed?)")
    print(f"raw report: {args.out}")
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
