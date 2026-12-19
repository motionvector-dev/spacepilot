"""Loopback OpenAI-compatible streaming load generator and receipt formatter.

Measures TTFT, inter-token latency (ITL), aggregate throughput, and $/M tokens
against a local vLLM/SGLang server (`127.0.0.1` / `localhost` / `::1`).
OOM and timeout cells are recorded as explicit boundaries, never dropped.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.parse
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence, Tuple

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass(frozen=True)
class RequestSample:
    """Timing outcome for one streaming completion request."""

    ok: bool
    ttft_ms: Optional[float] = None
    itl_ms: Tuple[float, ...] = ()
    output_tokens: int = 0
    wall_s: float = 0.0
    error: Optional[str] = None
    is_oom: bool = False
    is_timeout: bool = False


@dataclass(frozen=True)
class CellResult:
    """Aggregated serving benchmark result for one sweep matrix cell."""

    runtime: str
    quant: str
    concurrency: int
    status: str  # "ok" | "oom" | "timeout" | "error"
    ttft_p50_ms: Optional[float] = None
    ttft_p95_ms: Optional[float] = None
    ttft_p99_ms: Optional[float] = None
    itl_p50_ms: Optional[float] = None
    itl_p95_ms: Optional[float] = None
    throughput_tok_s: Optional[float] = None
    cost_per_million_tokens_usd: Optional[float] = None
    peak_vram_gb: Optional[float] = None
    cold_load_seconds: Optional[float] = None
    error: Optional[str] = None


def validate_loopback_url(base_url: str) -> str:
    """Ensure the target server URL is HTTP/HTTPS on a loopback host."""
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing non-loopback target host {parsed.hostname!r}; "
            "serving_load only targets local servers."
        )
    return base_url.rstrip("/")


def percentile(values: Sequence[float], pct: float) -> Optional[float]:
    """Compute linear-interpolated percentile (0-100). Returns None if empty."""
    if not values:
        return None
    if not 0.0 <= pct <= 100.0:
        raise ValueError(f"Percentile must be in [0, 100], got {pct}")
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    frac = rank - lo
    return float(ordered[lo] + frac * (ordered[hi] - ordered[lo]))


def cost_per_million_tokens(
    hourly_rate_usd: float, throughput_tok_s: Optional[float]
) -> Optional[float]:
    """Derive $/M output tokens from instance hourly rate and throughput."""
    if throughput_tok_s is None or throughput_tok_s <= 0:
        return None
    if hourly_rate_usd < 0:
        raise ValueError("hourly_rate_usd cannot be negative")
    tokens_per_hour = throughput_tok_s * 3600.0
    return (hourly_rate_usd / tokens_per_hour) * 1_000_000.0


def parse_sse_chunk_text(line: str) -> Optional[str]:
    """Extract incremental delta content from one OpenAI SSE `data:` line."""
    stripped = line.strip()
    if not stripped.startswith("data:"):
        return None
    payload = stripped[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    choices = data.get("choices") or []
    if not choices:
        return None
    delta = choices[0].get("delta") or {}
    content = delta.get("content")
    return content if isinstance(content, str) and content else None


def is_oom_error(message: str) -> bool:
    """Detect common CUDA/PyTorch out-of-memory failure strings."""
    lower = message.lower()
    return "out of memory" in lower or "cuda error: out of memory" in lower


def aggregate_samples(
    samples: Iterable[RequestSample],
    *,
    runtime: str,
    quant: str,
    concurrency: int,
    hourly_rate_usd: float,
    total_wall_s: float,
    peak_vram_gb: Optional[float] = None,
    cold_load_seconds: Optional[float] = None,
) -> CellResult:
    """Aggregate per-request samples into one cell receipt."""
    items = list(samples)
    if any(s.is_oom for s in items):
        oom_err = next((s.error for s in items if s.is_oom and s.error), "CUDA OOM")
        return CellResult(
            runtime=runtime,
            quant=quant,
            concurrency=concurrency,
            status="oom",
            peak_vram_gb=peak_vram_gb,
            cold_load_seconds=cold_load_seconds,
            error=oom_err,
        )

    ok_items = [s for s in items if s.ok and s.ttft_ms is not None]
    if not ok_items:
        has_timeout = any(s.is_timeout for s in items)
        first_err = next((s.error for s in items if s.error), "no successful requests")
        return CellResult(
            runtime=runtime,
            quant=quant,
            concurrency=concurrency,
            status="timeout" if has_timeout else "error",
            peak_vram_gb=peak_vram_gb,
            cold_load_seconds=cold_load_seconds,
            error=first_err,
        )

    ttfts = [s.ttft_ms for s in ok_items if s.ttft_ms is not None]
    itls = [t for s in ok_items for t in s.itl_ms]
    total_tokens = sum(s.output_tokens for s in ok_items)
    throughput = total_tokens / total_wall_s if total_wall_s > 0 else 0.0
    cost_m = cost_per_million_tokens(hourly_rate_usd, throughput)

    return CellResult(
        runtime=runtime,
        quant=quant,
        concurrency=concurrency,
        status="ok",
        ttft_p50_ms=percentile(ttfts, 50),
        ttft_p95_ms=percentile(ttfts, 95),
        ttft_p99_ms=percentile(ttfts, 99),
        itl_p50_ms=percentile(itls, 50),
        itl_p95_ms=percentile(itls, 95),
        throughput_tok_s=throughput,
        cost_per_million_tokens_usd=cost_m,
        peak_vram_gb=peak_vram_gb,
        cold_load_seconds=cold_load_seconds,
    )


def select_best_cell(
    cells: Sequence[CellResult], slo_ttft_p95_ms: float
) -> Optional[CellResult]:
    """Return the lowest $/M-tokens cell meeting the p95 TTFT SLO."""
    eligible = [
        c
        for c in cells
        if c.status == "ok"
        and c.ttft_p95_ms is not None
        and c.ttft_p95_ms <= slo_ttft_p95_ms
        and c.cost_per_million_tokens_usd is not None
    ]
    if not eligible:
        return None
    return min(eligible, key=lambda c: c.cost_per_million_tokens_usd or float("inf"))


def _fmt(val: Optional[float], suffix: str = "", digits: int = 1) -> str:
    return f"{val:.{digits}f}{suffix}" if val is not None else "—"


def render_receipt_markdown(
    cells: Sequence[CellResult],
    *,
    title: str,
    model: str,
    hardware: str,
    hourly_rate_usd: float,
    slo_ttft_p95_ms: float,
    reproduce_cmd: str,
    date: str,
) -> str:
    """Render a shareable Markdown receipt preserving OOM/timeout rows."""
    winner = select_best_cell(cells, slo_ttft_p95_ms)
    lines = [
        f"# {title}",
        "",
        f"- **Model:** `{model}`",
        f"- **Hardware:** {hardware} (`${hourly_rate_usd:.2f}/hr`)",
        f"- **SLO:** p95 TTFT <= {slo_ttft_p95_ms:.0f} ms",
        f"- **Measured:** {date} (`provenance: flown`)",
        "",
    ]
    if winner:
        lines.append(
            f"**Winner:** `{winner.runtime}` (`{winner.quant}`, concurrency={winner.concurrency}) "
            f"at **{_fmt(winner.cost_per_million_tokens_usd, ' $/M tok', 3)}**, "
            f"p95 TTFT {_fmt(winner.ttft_p95_ms, ' ms')}, "
            f"{_fmt(winner.throughput_tok_s, ' tok/s')}."
        )
    else:
        lines.append("**Winner:** none — no evaluated cell met the SLO.")

    lines.extend([
        "",
        "| Runtime | Quant | Conc | Status | TTFT p50 | TTFT p95 | TTFT p99 | ITL p50 | tok/s | $/M tok | Note |",
        "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ])
    for c in cells:
        note = c.error or ""
        lines.append(
            f"| {c.runtime} | {c.quant} | {c.concurrency} | {c.status} "
            f"| {_fmt(c.ttft_p50_ms, ' ms')} | {_fmt(c.ttft_p95_ms, ' ms')} "
            f"| {_fmt(c.ttft_p99_ms, ' ms')} | {_fmt(c.itl_p50_ms, ' ms')} "
            f"| {_fmt(c.throughput_tok_s)} | {_fmt(c.cost_per_million_tokens_usd, '', 3)} "
            f"| {note} |"
        )
    lines.extend(["", "## Reproduce", "", "```bash", reproduce_cmd, "```", ""])
    return "\n".join(lines)


async def _send_one_stream(
    client,
    url: str,
    model: str,
    prompt: str,
    max_tokens: int,
    timeout_s: float,
) -> RequestSample:
    """Execute one streaming chat-completion call and measure TTFT/ITL."""
    import httpx

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": True,
    }
    t0 = time.perf_counter()
    first_tok_t: Optional[float] = None
    last_tok_t: Optional[float] = None
    itls: List[float] = []
    chunks = 0
    try:
        async with client.stream("POST", url, json=payload, timeout=timeout_s) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")
                return RequestSample(
                    ok=False,
                    wall_s=time.perf_counter() - t0,
                    error=f"HTTP {resp.status_code}: {body[:200]}",
                    is_oom=is_oom_error(body),
                )
            async for line in resp.aiter_lines():
                text = parse_sse_chunk_text(line)
                if text is None:
                    continue
                now = time.perf_counter()
                if first_tok_t is None:
                    first_tok_t = now
                elif last_tok_t is not None:
                    itls.append((now - last_tok_t) * 1000.0)
                last_tok_t = now
                chunks += 1
    except httpx.TimeoutException as exc:
        return RequestSample(
            ok=False, wall_s=time.perf_counter() - t0, error=str(exc), is_timeout=True
        )
    except Exception as exc:
        msg = str(exc)
        return RequestSample(
            ok=False,
            wall_s=time.perf_counter() - t0,
            error=msg,
            is_oom=is_oom_error(msg),
        )

    wall = time.perf_counter() - t0
    ttft = (first_tok_t - t0) * 1000.0 if first_tok_t is not None else None
    return RequestSample(
        ok=chunks > 0,
        ttft_ms=ttft,
        itl_ms=tuple(itls),
        output_tokens=chunks,
        wall_s=wall,
        error=None if chunks > 0 else "empty stream",
    )


async def run_load_cell(
    *,
    base_url: str,
    model: str,
    runtime: str,
    quant: str,
    concurrency: int,
    num_requests: int,
    prompt: str,
    max_tokens: int,
    hourly_rate_usd: float,
    warmup_requests: int = 2,
    timeout_s: float = 60.0,
) -> CellResult:
    """Run one bounded load test cell against a loopback OpenAI server."""
    import httpx

    root = validate_loopback_url(base_url)
    url = f"{root}/v1/chat/completions"
    sem = asyncio.Semaphore(max(1, concurrency))
    samples: List[RequestSample] = []

    async with httpx.AsyncClient() as client:
        for _ in range(max(0, warmup_requests)):
            warm = await _send_one_stream(client, url, model, prompt, min(16, max_tokens), timeout_s)
            if warm.is_oom:
                return aggregate_samples(
                    [warm],
                    runtime=runtime,
                    quant=quant,
                    concurrency=concurrency,
                    hourly_rate_usd=hourly_rate_usd,
                    total_wall_s=0.0,
                )

        async def _guarded() -> RequestSample:
            async with sem:
                return await _send_one_stream(client, url, model, prompt, max_tokens, timeout_s)

        t_start = time.perf_counter()
        samples = list(await asyncio.gather(*[_guarded() for _ in range(num_requests)]))
        total_wall_s = time.perf_counter() - t_start

    return aggregate_samples(
        samples,
        runtime=runtime,
        quant=quant,
        concurrency=concurrency,
        hourly_rate_usd=hourly_rate_usd,
        total_wall_s=total_wall_s,
    )
