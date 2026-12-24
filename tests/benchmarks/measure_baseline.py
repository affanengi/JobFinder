"""Baseline Performance Measurement Script for JobFinder AI.
Measures p50 and p95 latencies across core endpoints to establish empirical baselines.
"""

import json
import statistics
import time
from typing import Dict, List
from fastapi.testclient import TestClient
import httpx

import sys
import os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../../apps/api")))

from app.main import app
from app.core.auth import get_authenticated_user_id, get_optional_authenticated_user_id

TEST_USER_ID = "Sf0isG4mUuXwTQTWWwG1Wf4aIM82"

def measure_endpoint(client: TestClient, method: str, url: str, iterations: int = 10, headers: dict | None = None) -> Dict[str, float]:
    times: List[float] = []
    headers = headers or {}
    for i in range(iterations):
        start = time.perf_counter()
        resp = client.request(method, url, headers=headers)
        elapsed = (time.perf_counter() - start) * 1000.0  # in ms
        times.append(elapsed)
        if resp.status_code >= 500:
            print(f"Warning: {url} returned status {resp.status_code}")
    
    times.sort()
    p50 = statistics.median(times)
    # 95th percentile
    idx_p95 = min(int(len(times) * 0.95), len(times) - 1)
    p95 = times[idx_p95]
    avg = statistics.mean(times)
    min_t = times[0]
    max_t = times[-1]
    
    return {
        "p50_ms": round(p50, 2),
        "p95_ms": round(p95, 2),
        "avg_ms": round(avg, 2),
        "min_ms": round(min_t, 2),
        "max_ms": round(max_t, 2),
        "iterations": iterations,
    }

def run_benchmarks():
    print("=" * 70)
    print("JOBFINDER AI — EMPIRICAL BASELINE LATENCY BENCHMARK")
    print("=" * 70)

    # 1. Live Server check if running
    live_results = {}
    try:
        with httpx.Client(base_url="http://127.0.0.1:8000", timeout=10.0) as http_client:
            health_resp = http_client.get("/api/v1/health")
            if health_resp.status_code == 200:
                print("Live FastAPI server is responding on http://127.0.0.1:8000")
                times = []
                for _ in range(10):
                    t0 = time.perf_counter()
                    http_client.get("/api/v1/health")
                    times.append((time.perf_counter() - t0) * 1000.0)
                times.sort()
                live_results["live_health"] = {
                    "p50_ms": round(statistics.median(times), 2),
                    "p95_ms": round(times[int(len(times)*0.95)], 2),
                }
    except Exception as e:
        print(f"Live server check bypassed: {e}")

    # 2. TestClient with Authenticated Dependency Override
    app.dependency_overrides[get_authenticated_user_id] = lambda: TEST_USER_ID
    app.dependency_overrides[get_optional_authenticated_user_id] = lambda: TEST_USER_ID
    client = TestClient(app)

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
    print(f"\nMeasuring 10 iterations per endpoint (Authenticated User: {TEST_USER_ID}):\n")
    print(f"{'Endpoint':<35} | {'p50 (ms)':<10} | {'p95 (ms)':<10} | {'Avg (ms)':<10} | {'Min-Max (ms)':<15}")
    print("-" * 88)

    for method, url in endpoints:
        metrics = measure_endpoint(client, method, url, iterations=10, headers={"X-User-Id": TEST_USER_ID})
        results[url] = metrics
        print(f"{url:<35} | {metrics['p50_ms']:<10} | {metrics['p95_ms']:<10} | {metrics['avg_ms']:<10} | {metrics['min_ms']}-{metrics['max_ms']}")

    # 3. Measure Concurrent Burst: 7 Dashboard requests fired in sequence on TestClient
    print("\nMeasuring Dashboard Cold-Burst (all 7 endpoints in one batch):")
    burst_times = []
    dashboard_endpoints = [
        "/api/v1/profile",
        "/api/v1/recommendations",
        "/api/v1/applications",
        "/api/v1/resumes",
        "/api/v1/companies",
        "/api/v1/ai/credentials",
        "/api/v1/ai/health",
    ]
    for _ in range(5):
        t0 = time.perf_counter()
        for ep in dashboard_endpoints:
            client.get(ep, headers={"X-User-Id": TEST_USER_ID})
        burst_times.append((time.perf_counter() - t0) * 1000.0)
    burst_times.sort()
    results["dashboard_sequential_burst"] = {
        "p50_ms": round(statistics.median(burst_times), 2),
        "p95_ms": round(burst_times[int(len(burst_times)*0.95)], 2),
        "avg_ms": round(statistics.mean(burst_times), 2),
    }
    print(f"Dashboard 7-Endpoint Burst: p50 = {results['dashboard_sequential_burst']['p50_ms']} ms, p95 = {results['dashboard_sequential_burst']['p95_ms']} ms")

    # Clean up overrides
    app.dependency_overrides.clear()

    # Save to JSON
    output_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "baseline_metrics.json"))
    with open(output_path, "w") as f:
        json.dump(results, f, indent=2)
    print(f"\nBaseline metrics successfully saved to {output_path}")

if __name__ == "__main__":
    run_benchmarks()
