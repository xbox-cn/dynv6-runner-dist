#!/usr/bin/env python3
"""dynv6 batch runner: N lanes, each targets `count` completed accounts.

One attempt = one `full_flow_dynv6.py` process: temp mail -> signup -> v2
confirmation -> zones under dynv6.net -> apex/wildcard MX -> short-domain import.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FLOW = ROOT / "full_flow_dynv6.py"
DEFAULT_CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
DEFAULT_SHORT_KEY = "tms_qTMn4BtWiLYvCW5fAzqpeIq2gdgNmcFDbzdeGywu0hg"

FIRST = ["oliver", "sophia", "daniel", "chloe", "liam", "grace", "noah", "mia",
         "lucas", "ella", "owen", "ruby", "caleb", "ivy", "miles", "henry"]
LAST = ["brown", "miller", "turner", "wood", "hall", "young", "king", "wright",
        "green", "baker", "bennett", "foster", "hughes", "sullivan", "parker"]

_lock = threading.Lock()
_print_lock = threading.Lock()
_stop_event = threading.Event()
_active_procs: dict[int, subprocess.Popen] = {}
SITE_ERROR_RE = re.compile(
    r"429|too many|rate limit|blocked|captcha|v2 solver failed|confirmation failed|"
    r"signup failed|zone create failed|MX add failed|mail API error",
    re.I,
)


def emit(text: str) -> None:
    with _print_lock:
        print(text, flush=True)


def make_name() -> str:
    with _lock:
        return (f"{random.choice(FIRST)}.{random.choice(LAST)}"
                f"{random.randint(100000, 9999999)}")


def normalize_proxy(raw: str | None) -> str:
    p = (raw or "").strip()
    if not p:
        return ""
    if "://" not in p:
        p = "http://" + p
    return p


def find_chrome(explicit: str | None) -> str:
    if explicit:
        return explicit
    for p in (DEFAULT_CHROME,
              r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
              os.environ.get("CHROME_EXECUTABLE", "")):
        if p and Path(p).is_file():
            return p
    return DEFAULT_CHROME


def parse_result(lines: list[str], rc: int, elapsed: float) -> dict:
    text = "\n".join(lines)
    email = re.search(r"EMAIL:\s*(\S+)", text)
    pw = re.search(r"PASSWORD:\s*(\S+)", text)
    token = re.search(r"API_TOKEN:\s*(\S+)", text)
    doms = re.search(r"DOMAINS:\s*(\[.*?\])", text)
    imps = re.search(r"IMPORT_FAILURES:\s*(\[.*?\])", text)
    domains = json.loads(doms.group(1)) if doms else None
    imports = json.loads(imps.group(1)) if imps else None
    ok = rc == 0 and bool(domains)
    return {
        "status": "OK" if ok else "FAIL",
        "site_error": (not ok) and bool(SITE_ERROR_RE.search(text)),
        "rc": rc,
        "elapsed": round(elapsed, 1),
        "email": email.group(1) if email else None,
        "password": pw.group(1) if pw else None,
        "api_token": token.group(1) if token else None,
        "domains": domains,
        "import_failures": imports,
        "error_tail": None if ok else lines[-14:],
    }


def run_attempt(lane: int, attempt: int, args, env: dict[str, str]) -> dict:
    time.sleep(random.uniform(0.0, 2.0))
    child_env = env.copy()
    child_env["DYNV6_NAME_HINT"] = make_name()
    cmd = [sys.executable, "-u", str(FLOW)]
    t0 = time.time()
    lines: list[str] = []
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), env=child_env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        with _lock:
            _active_procs[proc.pid] = proc
        timed_out = threading.Event()

        def _kill_tree():
            timed_out.set()
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
                else:
                    proc.kill()
            except Exception:
                pass

        watchdog = threading.Timer(args.attempt_timeout, _kill_tree)
        watchdog.daemon = True
        watchdog.start()
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            lines.append(line)
            emit(f"[lane {lane}] {line}")
        rc = proc.wait()
        watchdog.cancel()
        result = parse_result(lines, rc, time.time() - t0)
        if timed_out.is_set():
            result["status"] = "FAIL"
            result.setdefault("error_tail", [])
            result["error_tail"] = (result["error_tail"] or []) + ["attempt timeout"]
            result["timeout"] = True
    except Exception as e:
        result = {
            "status": "FAIL", "site_error": False, "rc": -1,
            "elapsed": round(time.time() - t0, 1), "email": None,
            "password": None, "api_token": None, "domains": None,
            "import_failures": None, "error_tail": [f"{type(e).__name__}: {e}"],
        }
    finally:
        try:
            watchdog.cancel()
        except Exception:
            pass
        if proc is not None:
            with _lock:
                _active_procs.pop(proc.pid, None)
    result.update({"lane": lane, "attempt": attempt})
    emit("__RESULT__ " + json.dumps(result, ensure_ascii=False))
    with _lock:
        with (args.out_dir / "attempts.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result, ensure_ascii=False) + "\n")
    if result["status"] == "OK":
        record = {
            "state": "complete",
            "email": result.get("email"),
            "password": result.get("password"),
            "api_token": result.get("api_token"),
            "domains": result.get("domains") or [],
            "import_failures": result.get("import_failures") or [],
            "lane": lane, "attempt": attempt,
            "elapsed": result.get("elapsed"),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        with _lock:
            with (args.out_dir / "accounts.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return result


def stop_active_procs() -> None:
    with _lock:
        procs = list(_active_procs.values())
        _active_procs.clear()
    for proc in procs:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                proc.kill()
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="dynv6 batch registration")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--count", type=int, default=15)
    ap.add_argument("--zones", type=int, default=3, help="zones per account")
    ap.add_argument("--max-attempts", type=int, default=0)
    ap.add_argument("--out-dir", default="out")
    ap.add_argument("--proxy", default=os.environ.get("DYNV6_PROXY", ""))
    ap.add_argument("--chrome", default=os.environ.get("CHROME_EXECUTABLE", ""))
    ap.add_argument("--short-key", default=os.environ.get("DYNV6_SHORT_KEY", DEFAULT_SHORT_KEY))
    ap.add_argument("--site-error-limit", type=int, default=10)
    ap.add_argument("--attempt-timeout", type=int, default=600,
                    help="hard timeout per account process in seconds")
    args = ap.parse_args(argv)

    workers = max(1, min(16, args.workers))
    count = max(1, min(1000, args.count))
    zones = max(1, min(20, args.zones))
    max_attempts = max(1, args.max_attempts or count * 3)
    proxy = normalize_proxy(args.proxy)
    chrome = find_chrome(args.chrome)

    args.out_dir = Path(args.out_dir).resolve()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "accounts.jsonl").touch()
    (args.out_dir / "attempts.jsonl").touch()

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["DYNV6_HEADLESS"] = os.environ.get("DYNV6_HEADLESS", "1")
    env["DYNV6_PROXY"] = proxy
    env["DYNV6_ZONES"] = str(zones)
    env["DYNV6_MAIL_LOCK"] = str(args.out_dir / "mail.lock")
    env["DYNV6_SHORT_KEY"] = args.short_key
    env["CHROME_EXECUTABLE"] = chrome

    emit(f"[dynv6] workers={workers} count={count} zones={zones} max_attempts={max_attempts} proxy={'yes' if proxy else 'none'}")
    emit(f"[dynv6] chrome={chrome}")

    stats = {"successes": 0, "failures": 0, "site_errors": 0,
             "lanes": {str(i): {"successes": 0, "attempts": 0} for i in range(1, workers + 1)}}
    lane_targets = {i: count for i in range(1, workers + 1)}
    started = time.time()

    def lane(idx: int) -> None:
        attempt = 0
        while lane_targets[idx] > 0 and attempt < max_attempts and not _stop_event.is_set():
            attempt += 1
            with _lock:
                total_ok = stats["successes"]
            emit(f"[lane {idx}] attempt {attempt}/{max_attempts} (ok={total_ok}/{count})")
            result = run_attempt(idx, attempt, args, env)
            with _lock:
                stats["lanes"][str(idx)]["attempts"] += 1
                if result["status"] == "OK":
                    stats["successes"] += 1
                    stats["lanes"][str(idx)]["successes"] += 1
                    lane_targets[idx] -= 1
                else:
                    stats["failures"] += 1
                if result.get("site_error"):
                    stats["site_errors"] += 1
                site_total = stats["site_errors"]
            if result["status"] == "OK":
                emit(f"[lane {idx}] attempt {attempt} -> ok total ok={stats['successes']}")
            else:
                emit(f"[lane {idx}] attempt {attempt} -> fail total ok={stats['successes']} fail={stats['failures']}")
            if site_total >= args.site_error_limit and not _stop_event.is_set():
                trigger = False
                with _lock:
                    if not _stop_event.is_set():
                        _stop_event.set()
                        trigger = True
                if trigger:
                    emit("[job] dynv6 SITE CIRCUIT OPEN: stopping current job; queued jobs continue")
                    stop_active_procs()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lane, range(1, workers + 1)))

    summary = {
        "workers": workers,
        "target_per_lane": count,
        "zones_per_account": zones,
        "max_attempts": max_attempts,
        "attempts": sum(x["attempts"] for x in stats["lanes"].values()),
        "successes": stats["successes"],
        "failures": stats["failures"],
        "site_errors": stats["site_errors"],
        "site_error_limit": args.site_error_limit,
        "circuit_open": _stop_event.is_set(),
        "lanes": stats["lanes"],
        "elapsed": round(time.time() - started, 1),
    }
    (args.out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    emit("__SUMMARY__ " + json.dumps(summary, ensure_ascii=False))
    emit(f"accounts file: {args.out_dir / 'accounts.jsonl'}")
    return 0 if stats["successes"] == workers * count else 1


if __name__ == "__main__":
    raise SystemExit(main())
