#!/usr/bin/env python3
"""everything-find: fast filename search via Everything (es.exe) with ripgrep fallback.

Contract:
  - Input:  argv[1] = search query (filename substring)
  - Output: JSON {"results": [{"path": "...", "name": "..."}], "source": "es|rg", "latency_ms": N}
  - Budget: 100ms for es.exe; on timeout/failure, fall back to scoped ripgrep
  - Fallback: rg --files -g '<query>' within A:/HermesHome (scoped, not whole-disk)

This script is a first-class convergence product: it is called by the
behavior module via script:<name> resolution, with the framework enforcing
a timeout contract and requiring stdout JSON.
"""
import json
import subprocess
import sys
import time

ES_EXE = r"A:\HermesHome\tools\everything\es.exe"
FALLBACK_ROOT = r"A:\HermesHome"
FALLBACK_GLOB = sys.argv[1] if len(sys.argv) > 1 else "*"
BUDGET_MS = 100


def search_es(query: str) -> dict:
    """Query Everything index via es.exe (filename search, milliseconds)."""
    start = time.time()
    try:
        result = subprocess.run(
            [ES_EXE, query, "-n", "10", "-csv"],
            capture_output=True, text=True, timeout=BUDGET_MS / 1000,
        )
        elapsed_ms = int((time.time() - start) * 1000)
        if result.returncode != 0:
            return {"results": [], "source": "es", "latency_ms": elapsed_ms,
                    "error": result.stderr.strip()}
        lines = [l for l in result.stdout.strip().splitlines() if l]
        results = []
        for line in lines[:10]:
            parts = line.split(",")
            if len(parts) >= 2:
                results.append({"path": parts[0], "name": parts[-1]})
        return {"results": results, "source": "es", "latency_ms": elapsed_ms}
    except subprocess.TimeoutExpired:
        return {"results": [], "source": "es", "latency_ms": BUDGET_MS,
                "error": "es.exe timed out"}


def search_rg(query: str) -> dict:
    """Fallback: scoped ripgrep content search within FALLBACK_ROOT."""
    start = time.time()
    try:
        result = subprocess.run(
            ["rg", "--files", "-g", f"*{query}*", FALLBACK_ROOT],
            capture_output=True, text=True, timeout=5,
        )
        elapsed_ms = int((time.time() - start) * 1000)
        lines = [l for l in result.stdout.strip().splitlines() if l][:10]
        results = [{"path": l, "name": l.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]}
                   for l in lines]
        return {"results": results, "source": "rg", "latency_ms": elapsed_ms}
    except Exception as exc:
        return {"results": [], "source": "rg", "latency_ms": 0,
                "error": str(exc)}


def main() -> int:
    query = sys.argv[1] if len(sys.argv) > 1 else ""
    if not query:
        print(json.dumps({"results": [], "source": "none", "latency_ms": 0,
                          "error": "no query provided"}))
        return 2
    es_result = search_es(query)
    if es_result["results"]:
        print(json.dumps(es_result, ensure_ascii=False))
        return 0
    # Fallback to scoped ripgrep
    rg_result = search_rg(query)
    print(json.dumps(rg_result, ensure_ascii=False))
    return 1 if rg_result.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
