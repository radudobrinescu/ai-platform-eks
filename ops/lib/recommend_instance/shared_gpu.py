"""The KV cache of a model that shares its GPU (spec.shared).

vLLM sizes its KV cache by measuring the GPU's free memory before and after it
loads. On a time-sliced GPU that counts what a neighbour allocates meanwhile as
its own: Qwen3-0.6B got 0.76 GiB of KV cache when it started together with
another model and 4.97 GiB when it started beside a running one, so it stopped
at start or served a context window that depended on timing (bench, 2026-12-23
and 24; vLLM v0.33.0 and v0.35.0). A size given with --kv-cache-memory-bytes is
used as it is, without the measurement.

The size is what one share of the GPU leaves after the weights and vLLM's own
memory. It comes from the smallest GPU the model may share, so the manifest is
the same for every GPU type it lists (gpu_list.py).
"""
from __future__ import annotations

from .catalog import INSTANCES, TIME_SLICE_REPLICAS, nodepool_refusal

KV_CACHE_FLAG = "--kv-cache-memory-bytes"
UTILIZATION_FLAG = "--gpu-memory-utilization"
SHARE = 0.22                 # the --gpu-memory-utilization vllm-endpoint.yaml gives a shared model
# vLLM's memory beside weights and KV cache: CUDA context, activations and CUDA
# graphs. Measured 1.2 GiB (Qwen3-1.7B and 0.6B, 32 GB GPU, bench, 2026-12-24),
# rounded up: a share has no other slack.
ENGINE_OVERHEAD_GIB = 1.5
MIN_KV_GIB = 0.25            # below this a fixed size helps nobody: vLLM's own sizing stays
_STEP = 64 * 1024 ** 2       # whole 64 MiB steps


def smallest_shared_gpu_gib(per_gpu_need_gb: float, safety_margin: float) -> float | None:
    """Memory of the smallest GPU in the gpu-shared pool one share of which
    holds the model (the rule of recommend._classify_nodepool)."""
    fits = [i.vram_gb for i in INSTANCES if nodepool_refusal(i, "gpu-shared") is None
            and per_gpu_need_gb <= i.vram_gb * (1.0 - safety_margin) / TIME_SLICE_REPLICAS]
    return min(fits, default=None)


def kv_cache_bytes(weights_gb: float, per_gpu_need_gb: float, safety_margin: float) -> int:
    """Bytes of KV cache for a shared model; 0: leave the sizing to vLLM."""
    gpu = smallest_shared_gpu_gib(per_gpu_need_gb, safety_margin)
    if gpu is None:
        return 0
    free = gpu * SHARE - weights_gb - ENGINE_OVERHEAD_GIB
    return int(free * 1024 ** 3 // _STEP) * _STEP if free >= MIN_KV_GIB else 0


def flags(weights_gb: float, per_gpu_need_gb: float, safety_margin: float, given: set[str]) -> list[str]:
    """The extraArgs of a shared model, unless the operator sized the memory."""
    if given & {KV_CACHE_FLAG, UTILIZATION_FLAG}:
        return []
    size = kv_cache_bytes(weights_gb, per_gpu_need_gb, safety_margin)
    return [KV_CACHE_FLAG, str(size)] if size else []
