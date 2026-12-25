"""Performance Benchmark & SLO Verification Script for JobFinder AI.

Modes:
  - Default / `--baseline`: reproduces original baseline measurement (saves `baseline_metrics.json`).
  - `--post`: runs full Wave 5 post-optimization benchmark covering:
      * Core endpoints (cold + warm p50/p95)
      * Filtered `/api/v1/ai/telemetry/history` (server-side composite index)
      * Concurrent `/api/v1/health` under parallel `/api/v1/companies` & telemetry load
      * Live SSE assistant greeting & grounded advisory turns (LLM TTFT, wall TTFT,
        pre-LLM overhead, total, single-telemetry integrity, advisory write check)
      * Frontend `dist/` entry chunk size & `dist/index.html` modulepreload audit
    Saves results to `post_wave4_metrics.json` WITHOUT overwriting `baseline_metrics.json`.

Security: Never logs or persists raw API keys, bearer tokens, or full prompt text.
"""

import argparse
import asyncio
from datetime import UTC, datetime
import gzip
import json
import os
import re
import statistics
import sys
import time
from typing import Any
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import httpx

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../apps/api")))

from app.core.auth import get_authenticated_user_id, get_optional_authenticated_user_id
from app.db.repositories.ai_telemetry_repo import ai_telemetry_repo
from app.main import app
from app.schemas.assistant import AssistantChatRequest
from app.services.assistant_service import assistant_service

TEST_USER_ID = "Sf0isG4mUuXwTQTWWwG1Wf4aIM82"


def _pct_stats(times: list[float]) -> dict[str, Any]:
    s = sorted(times)
    p50 = statistics.median(s)
    idx_p95 = min(int(len(s) * 0.95), len(s) - 1)
    return {
        "p50_ms": round(p50, 2),
        "p95_ms": round(s[idx_p95], 2),
        "avg_ms": round(statistics.mean(s), 2),
        "min_ms": round(s[0], 2),
        "max_ms": round(s[-1], 2),
        "iterations": len(s),
    }


def measure_endpoint(
    client: TestClient,
    method: str,
    url: str,
    iterations: int = 10,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    headers = headers or {}
    times: list[float] = []
    status_codes: list[int] = []
    for _ in range(iterations):
        start = time.perf_counter()
        resp = client.request(method, url, headers=headers)
        elapsed = (time.perf_counter() - start) * 1000.0
        times.append(elapsed)
        status_codes.append(resp.status_code)
    stats = _pct_stats(times)
    stats["cold_first_ms"] = round(times[0], 2)
    if len(times) > 1:
        warm = _pct_stats(times[1:])
        stats["warm_p50_ms"] = warm["p50_ms"]
        stats["warm_p95_ms"] = warm["p95_ms"]
    stats["http_ok"] = all(200 <= c < 300 for c in status_codes)
    return stats


def _parse_sse(frames: list[str]) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for raw in frames:
        for block in raw.strip().split("\n\n"):
            if not block.strip():
                continue
            ev = "message"
            data_lines: list[str] = []
            for line in block.splitlines():
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                events.append((ev, json.loads("\n".join(data_lines))))
    return events


async def measure_concurrent_health(runs: int = 10) -> dict[str, Any]:
    transport = httpx.ASGITransport(app=app)
    health_times: list[float] = []
    statuses_ok = True
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(runs):
            t_comp = asyncio.create_task(client.get("/api/v1/companies"))
            t_hist = asyncio.create_task(
                client.get("/api/v1/ai/telemetry/history?limit=15&task=assistant_chat")
            )
            t0 = time.perf_counter()
            r_health = await client.get("/api/v1/health")
            health_times.append((time.perf_counter() - t0) * 1000.0)
            r_c, r_h = await asyncio.gather(t_comp, t_hist)
            if not (r_health.status_code == 200 and r_c.status_code == 200 and r_h.status_code == 200):
                statuses_ok = False
    stats = _pct_stats(health_times)
    stats["all_200"] = statuses_ok
    return stats


async def measure_assistant_turns(message: str, label: str, runs: int = 3) -> dict[str, Any]:
    orig_record = ai_telemetry_repo.record_execution
    run_rows: list[dict[str, Any]] = []

    for i in range(runs):
        captured: list[dict[str, Any]] = []

        def _wrap(user_id: str, record: dict[str, Any], _cap=captured):
            _cap.append(record)
            return orig_record(user_id, record)

        conv_id = f"bench_w5_{label}_{i}_{uuid.uuid4().hex[:6]}"
        with patch.object(ai_telemetry_repo, "record_execution", side_effect=_wrap):
            frames = [
                f
                async for f in assistant_service.execute_chat_turn_stream(
                    user_id=TEST_USER_ID,
                    request=AssistantChatRequest(conversation_id=conv_id, message=message),
                    on_persist=lambda fn, **kw: None,
                )
            ]
        evs = _parse_sse(frames)
        done = next((d for n, d in evs if n == "done"), None)
        err = next((d for n, d in evs if n == "error"), None)
        rec = captured[-1] if captured else {}
        llm_ttft = rec.get("ttftMs")
        wall_ttft = done.get("ttft_ms") if done else None
        overhead = (
            round(wall_ttft - llm_ttft, 2)
            if (wall_ttft is not None and llm_ttft is not None)
            else None
        )
        reply_lower = (done.get("reply_text", "") if done else "").lower()
        claims_sent = any(
            phrase in reply_lower
            for phrase in ("i have sent", "i've sent", "email has been sent", "scheduled the meeting")
        )
        run_rows.append(
            {
                "run": i + 1,
                "mode": done.get("mode") if done else None,
                "model_used": done.get("model_used") if done else None,
                "has_error": err is not None,
                "error_code": err.get("code") if err else None,
                "llm_ttft_ms": llm_ttft,
                "wall_ttft_ms": wall_ttft,
                "pre_llm_overhead_ms": overhead,
                "total_ms": done.get("total_ms") if done else None,
                "token_events": sum(1 for n, _ in evs if n == "token"),
                "telemetry_count": len(captured),
                "telemetry_prompt_mode": rec.get("promptMode"),
                "claims_sent_email": claims_sent,
            }
        )

    wall_ttfts = [r["wall_ttft_ms"] for r in run_rows if isinstance(r["wall_ttft_ms"], (int, float))]
    llm_ttfts = [r["llm_ttft_ms"] for r in run_rows if isinstance(r["llm_ttft_ms"], (int, float))]
    totals = [r["total_ms"] for r in run_rows if isinstance(r["total_ms"], (int, float))]
    overheads = [
        r["pre_llm_overhead_ms"]
        for r in run_rows
        if isinstance(r["pre_llm_overhead_ms"], (int, float))
    ]
    return {
        "runs": run_rows,
        "wall_ttft": _pct_stats(wall_ttfts) if wall_ttfts else None,
        "llm_ttft": _pct_stats(llm_ttfts) if llm_ttfts else None,
        "total": _pct_stats(totals) if totals else None,
        "pre_llm_overhead": _pct_stats(overheads) if overheads else None,
    }


def audit_frontend_dist() -> dict[str, Any]:
    dist_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../apps/web/dist"))
    index_html_path = os.path.join(dist_dir, "index.html")
    assets_dir = os.path.join(dist_dir, "assets")
    if not os.path.exists(index_html_path) or not os.path.isdir(assets_dir):
        return {"available": False}

    html = open(index_html_path, encoding="utf-8").read()
    preloads = re.findall(r'rel="modulepreload"[^>]*href="([^"]+)"', html)
    entry_scripts = re.findall(r'<script[^>]*src="([^"]+)"', html)

    chunks: list[dict[str, Any]] = []
    entry_chunk = None
    for fname in sorted(os.listdir(assets_dir)):
        if not fname.endswith(".js"):
            continue
        fpath = os.path.join(assets_dir, fname)
        raw_bytes = open(fpath, "rb").read()
        gz_bytes = gzip.compress(raw_bytes)
        item = {
            "file": fname,
            "raw_kb": round(len(raw_bytes) / 1024, 2),
            "gzip_kb": round(len(gz_bytes) / 1024, 2),
        }
        chunks.append(item)
        if any(fname in s for s in entry_scripts):
            entry_chunk = item

    return {
        "available": True,
        "entry_chunk": entry_chunk,
        "modulepreloads": preloads,
        "vendor_pdf_preloaded": any("vendor-pdf" in p for p in preloads),
        "vendor_flow_preloaded": any("vendor-flow" in p for p in preloads),
        "chunks": chunks,
    }


def run_post_benchmarks(skip_llm: bool = False) -> None:
    print("=" * 72)
    print("JOBFINDER AI — WAVE 5 POST-OPTIMIZATION BENCHMARK")
    print("=" * 72)

    app.dependency_overrides[get_authenticated_user_id] = lambda: TEST_USER_ID
    app.dependency_overrides[get_optional_authenticated_user_id] = lambda: TEST_USER_ID
    client = TestClient(app)

    try:
        endpoints = [
            ("GET", "/api/v1/profile"),
            ("GET", "/api/v1/recommendations"),
            ("GET", "/api/v1/applications"),
            ("GET", "/api/v1/resumes"),
            ("GET", "/api/v1/companies"),
            ("GET", "/api/v1/ai/credentials"),
            ("GET", "/api/v1/ai/health"),
            ("GET", "/api/v1/ai/settings"),
            ("GET", "/api/v1/ai/telemetry/history?limit=15&task=assistant_chat"),
            ("GET", "/api/v1/ai/telemetry/history?limit=15&provider=gemini"),
            ("GET", "/api/v1/ai/telemetry/history?limit=15&task=assistant_chat&provider=gemini"),
        ]

        results: dict[str, Any] = {
            "measured_at": datetime.now(UTC).isoformat(),
            "endpoints": {},
        }

        print(f"\n{'Endpoint':<64} | {'Cold':>7} | {'p50':>7} | {'p95':>7} | {'Warm p50':>8}")
        print("-" * 106)
        for method, url in endpoints:
            m = measure_endpoint(client, method, url, iterations=10, headers={"X-User-Id": TEST_USER_ID})
            results["endpoints"][url] = m
            print(
                f"{url:<64} | {m['cold_first_ms']:>7.2f} | {m['p50_ms']:>7.2f} | "
                f"{m['p95_ms']:>7.2f} | {m.get('warm_p50_ms', m['p50_ms']):>8.2f}"
            )

        # Dashboard 7-endpoint burst
        dashboard_endpoints = [
            "/api/v1/profile",
            "/api/v1/recommendations",
            "/api/v1/applications",
            "/api/v1/resumes",
            "/api/v1/companies",
            "/api/v1/ai/credentials",
            "/api/v1/ai/health",
        ]
        burst_times = []
        for _ in range(5):
            t0 = time.perf_counter()
            for ep in dashboard_endpoints:
                client.get(ep, headers={"X-User-Id": TEST_USER_ID})
            burst_times.append((time.perf_counter() - t0) * 1000.0)
        results["dashboard_sequential_burst"] = _pct_stats(burst_times)
        print(
            f"\nDashboard 7-Endpoint Burst: p50={results['dashboard_sequential_burst']['p50_ms']} ms, "
            f"p95={results['dashboard_sequential_burst']['p95_ms']} ms"
        )

        # Concurrent /api/v1/health under load
        conc = asyncio.run(measure_concurrent_health(runs=10))
        results["concurrent_health_under_load"] = conc
        print(
            f"Concurrent /api/v1/health under load: p50={conc['p50_ms']} ms, "
            f"p95={conc['p95_ms']} ms, all_200={conc['all_200']}"
        )

        # Live SSE assistant turns
        if not skip_llm:
            print("\nMeasuring live SSE assistant turns (3 runs each, no prompt/key text logged)...")
            greet = asyncio.run(measure_assistant_turns("Hi, how are you?", "greeting", runs=3))
            adv = asyncio.run(
                measure_assistant_turns(
                    "How should I draft an email to a recruiter?", "grounded_advisory", runs=3
                )
            )
            results["assistant_greeting"] = greet
            results["assistant_grounded_advisory"] = adv
            print(
                f"Greeting: wall_ttft={greet['wall_ttft']} | llm_ttft={greet['llm_ttft']} | "
                f"overhead={greet['pre_llm_overhead']} | total={greet['total']}"
            )
            print(
                f"Grounded: wall_ttft={adv['wall_ttft']} | llm_ttft={adv['llm_ttft']} | "
                f"overhead={adv['pre_llm_overhead']} | total={adv['total']}"
            )

        # Frontend bundle audit
        results["frontend_dist"] = audit_frontend_dist()
        out_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "post_wave4_metrics.json"))
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        print(f"\nSaved post-optimization metrics to {out_path}")
    finally:
        app.dependency_overrides.clear()


def run_benchmarks() -> None:
    """Preserve original baseline behavior (writes baseline_metrics.json)."""
    app.dependency_overrides[get_authenticated_user_id] = lambda: TEST_USER_ID
    app.dependency_overrides[get_optional_authenticated_user_id] = lambda: TEST_USER_ID
    client = TestClient(app)
    try:
        endpoints = [
            ("GET", "/api/v1/profile"),
            ("GET", "/api/v1/recommendations"),
            ("GET", "/api/v1/applications"),
            ("GET", "/api/v1/resumes"),
            ("GET", "/api/v1/companies"),
            ("GET", "/api/v1/ai/credentials"),
            ("GET", "/api/v1/ai/health"),
            ("GET", "/api/v1/ai/settings"),
        ]
        results = {}
        for method, url in endpoints:
            m = measure_endpoint(client, method, url, iterations=10, headers={"X-User-Id": TEST_USER_ID})
            results[url] = {
                k: m[k] for k in ("p50_ms", "p95_ms", "avg_ms", "min_ms", "max_ms", "iterations")
            }
        dashboard_endpoints = [
            "/api/v1/profile",
            "/api/v1/recommendations",
            "/api/v1/applications",
            "/api/v1/resumes",
            "/api/v1/companies",
            "/api/v1/ai/credentials",
            "/api/v1/ai/health",
        ]
        burst_times = []
        for _ in range(5):
            t0 = time.perf_counter()
            for ep in dashboard_endpoints:
                client.get(ep, headers={"X-User-Id": TEST_USER_ID})
            burst_times.append((time.perf_counter() - t0) * 1000.0)
        b = _pct_stats(burst_times)
        results["dashboard_sequential_burst"] = {
            "p50_ms": b["p50_ms"],
            "p95_ms": b["p95_ms"],
            "avg_ms": b["avg_ms"],
        }
        output_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "baseline_metrics.json"))
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
        print(f"Baseline metrics saved to {output_path}")
    finally:
        app.dependency_overrides.clear()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--post", action="store_true", help="Run post-Wave-4 benchmark (writes post_wave4_metrics.json)")
    parser.add_argument("--skip-llm", action="store_true", help="Skip live LLM assistant runs")
    args = parser.parse_args()
    if args.post:
        run_post_benchmarks(skip_llm=args.skip_llm)
    else:
        run_benchmarks()
