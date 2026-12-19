"""Unit tests for the loopback serving load generator and receipt formatter."""
from __future__ import annotations

import pytest

from spacepilot.bench.serving_load import (
    CellResult,
    RequestSample,
    aggregate_samples,
    cost_per_million_tokens,
    is_oom_error,
    parse_sse_chunk_text,
    percentile,
    render_receipt_markdown,
    select_best_cell,
    validate_loopback_url,
)


def test_validate_loopback_url_allows_local() -> None:
    assert validate_loopback_url("http://127.0.0.1:8000/") == "http://127.0.0.1:8000"
    assert validate_loopback_url("http://localhost:8001") == "http://localhost:8001"
    assert validate_loopback_url("http://[::1]:8000") == "http://[::1]:8000"


@pytest.mark.parametrize("bad_url", [
    "https://api.openai.com",
    "http://169.254.169.254",
    "file:///etc/passwd",
])
def test_validate_loopback_url_rejects_non_local(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_loopback_url(bad_url)


def test_percentile_linear_interpolation() -> None:
    assert percentile([], 95) is None
    assert percentile([42.0], 95) == 42.0
    assert percentile([10.0, 20.0, 30.0, 40.0], 50) == pytest.approx(25.0)
    assert percentile([10.0, 20.0, 30.0, 40.0], 95) == pytest.approx(38.5)


def test_cost_per_million_tokens() -> None:
    # $1.00/hr at 1000 tok/s -> 3.6M tok/hr -> $0.2778 / M tok
    assert cost_per_million_tokens(1.0, 1000.0) == pytest.approx(1_000_000.0 / 3_600_000.0)
    assert cost_per_million_tokens(0.75, 0.0) is None
    assert cost_per_million_tokens(0.75, None) is None


def test_parse_sse_chunk_text() -> None:
    assert parse_sse_chunk_text('data: {"choices":[{"delta":{"content":"hi"}}]}') == "hi"
    assert parse_sse_chunk_text("data: [DONE]") is None
    assert parse_sse_chunk_text("event: ping") is None
    assert parse_sse_chunk_text("data: not-json") is None


def test_is_oom_error() -> None:
    assert is_oom_error("torch.cuda.OutOfMemoryError: CUDA out of memory.")
    assert not is_oom_error("connection reset by peer")


def test_aggregate_samples_preserves_oom_boundary() -> None:
    samples = [
        RequestSample(ok=True, ttft_ms=100.0, itl_ms=(10.0,), output_tokens=20, wall_s=0.3),
        RequestSample(ok=False, error="CUDA out of memory", is_oom=True),
    ]
    cell = aggregate_samples(
        samples,
        runtime="vllm",
        quant="bf16",
        concurrency=32,
        hourly_rate_usd=0.75,
        total_wall_s=1.0,
    )
    assert cell.status == "oom"
    assert "out of memory" in (cell.error or "").lower()


def test_aggregate_samples_timeout_cell() -> None:
    cell = aggregate_samples(
        [RequestSample(ok=False, error="timed out", is_timeout=True)],
        runtime="sglang",
        quant="fp8",
        concurrency=50,
        hourly_rate_usd=0.75,
        total_wall_s=60.0,
    )
    assert cell.status == "timeout"


def test_select_best_cell_and_render_receipt_markdown() -> None:
    cells = [
        CellResult(
            runtime="vllm", quant="bf16", concurrency=50, status="oom", error="CUDA out of memory"
        ),
        CellResult(
            runtime="vllm", quant="fp8", concurrency=32, status="ok",
            ttft_p50_ms=120.0, ttft_p95_ms=260.0, ttft_p99_ms=310.0,
            itl_p50_ms=14.0, itl_p95_ms=22.0,
            throughput_tok_s=900.0, cost_per_million_tokens_usd=0.231,
        ),
        CellResult(
            runtime="sglang", quant="fp8", concurrency=32, status="ok",
            ttft_p50_ms=95.0, ttft_p95_ms=210.0, ttft_p99_ms=250.0,
            itl_p50_ms=11.0, itl_p95_ms=18.0,
            throughput_tok_s=1050.0, cost_per_million_tokens_usd=0.198,
        ),
        CellResult(
            runtime="sglang", quant="awq", concurrency=50, status="ok",
            ttft_p50_ms=200.0, ttft_p95_ms=420.0, ttft_p99_ms=500.0,
            itl_p50_ms=10.0, itl_p95_ms=19.0,
            throughput_tok_s=1200.0, cost_per_million_tokens_usd=0.174,
        ),
    ]
    winner = select_best_cell(cells, slo_ttft_p95_ms=300.0)
    assert winner is not None
    assert winner.runtime == "sglang"
    assert winner.quant == "fp8"

    md = render_receipt_markdown(
        cells,
        title="Qwen L40S Sweep Receipt",
        model="Qwen/Qwen3-8B",
        hardware="1x L40S 48GB (g6e.2xlarge)",
        hourly_rate_usd=0.75,
        slo_ttft_p95_ms=300.0,
        reproduce_cmd="python -m spacepilot.bench.serving_load --help",
        date="2026-12-20",
    )
    assert "provenance: flown" in md
    assert "| vllm | bf16 | 32 |" not in md
    assert "| vllm | bf16 | 50 | oom |" in md
    assert "**Winner:** `sglang`" in md
