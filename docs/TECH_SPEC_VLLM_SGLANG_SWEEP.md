# Tech Spec: vLLM / SGLang Serving Sweep & Reproducible Receipts (L40S Wedge)

**Status:** draft  
**Date:** 2026-12-20  
**Related:** `docs/gtm/model-to-production-thesis.md`, `docs/DECISION-INBOX.md`

## Goal

Produce **one reproducible, honest datacenter receipt** answering:

> Given a pinned Qwen open-weight model, a fixed concurrency target, and an L40S (48 GB), which serving config (vLLM vs SGLang, quantization, batch/KV knobs) meets the latency SLO at the lowest `$/M tokens` — including the exact configs that OOM?

Every number is strictly `flown` (measured locally/on the box) with exact versions, hardware, timestamps, raw latencies, and a reproduce command.

## Hardware & Cost Boundary

Per `AGENTS.md`:
- Account `842954813809`, profile `antigravity-dev-user`, region `us-east-1`.
- G-family spot quota is **8 vCPU** -> at most **one** `g6e.2xlarge` (1× L40S, 48 GB VRAM, ~$0.75/hr spot).
- **Do not launch** to "check something." Run the full sweep matrix in one budgeted window with idle auto-kill enabled, targeting **≤ 2 hours (≤ $1.50)**.
- H100 comparison is phase 2 (requires quota increase or RunPod/Modal/Lambda dock).

## Deliverables

1. **Runtime Registry Entries** (`spacepilot/registry/runtimes/`)
   - `vllm.yaml` — pinned container/package version, install probe, supported modalities (`text`), OpenAI-compatible launch argv, dated `https` cites.
   - `sglang.yaml` — same provenance discipline.
   - Keep `spacepilot/web/registry.json` regenerated via the repo hook.

2. **Serving Load Generator** (`spacepilot/bench/serving_load.py` or extending `spacepilot/sweep.py`)
   - Fires bounded OpenAI-compatible `/v1/chat/completions` streaming requests against a loopback server (`127.0.0.1`).
   - Fixed prompt/output length profile (e.g., 512 input / 256 output tokens) + warmup requests excluded from metrics.
   - Records per cell:
     - `ttft_p50_ms`, `ttft_p95_ms`, `ttft_p99_ms`
     - `itl_p50_ms`, `itl_p95_ms` (inter-token latency)
     - `throughput_tok_s` (aggregate output tokens / wall second)
     - `cost_per_million_tokens_usd` (derived from `hourly_rate / (throughput_tok_s * 3600 / 1_000_000)`)
     - `peak_vram_gb`, `cold_load_seconds`
     - `status`: `"ok"` | `"oom"` | `"timeout"` | `"error"` (OOM is a **recorded boundary**, never a dropped row)

3. **Initial Sweep Matrix (Single L40S, 48 GB)**
   - **Model:** one pinned Qwen open-weight checkpoint that fits comfortably in FP8/AWQ and stresses BF16 near 48 GB.
   - **Runtimes:** `vllm`, `sglang`.
   - **Concurrency:** `1`, `8`, `32`, `50`.
   - **Knobs:** `dtype/quant` (`bf16` / `fp8` / `awq`), `max_num_seqs` (or SGLang equivalent), `gpu_memory_utilization` (`0.85`, `0.92`).
   - **Abort rule:** stop a cell immediately on OOM or 3 consecutive request timeouts; move to next cell.

4. **Receipt Output** (`spacepilot/registry/measurements/` + Markdown export)
   - Write each cell through `spacepilot/measurements.py` with `provenance: flown`.
   - Export one shareable Markdown table containing:
     - Best config meeting `p95 TTFT < 300 ms` at lowest `$/M tokens`
     - Full matrix including OOM/timeout rows
     - Exact git SHA, runtime versions, CUDA/driver versions, hourly spot rate, date, and copy-paste reproduce command.

## Acceptance Criteria

- [ ] Unit tests for load generator parsing/aggregation (no GPU required) pass in CI.
- [ ] Both `vllm.yaml` and `sglang.yaml` pass registry provenance loader checks.
- [ ] One dry-run validates the sweep plan, estimated wall time, and dollar ceiling before any AWS call.
- [ ] Published receipt can be reproduced by an external engineer from the printed command.

## Out of Scope

- Multi-GPU / TP>1 (blocked by 8 vCPU quota on AWS).
- Autoscaling / Kubernetes control plane.
- Hosted SaaS UI (wait until 3–5 design-partner pilots validate what they need).
