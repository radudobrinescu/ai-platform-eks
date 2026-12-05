"""The context length a model is served with (maxModelLen), and what it gets.

By default a manifest says maxModelLen: -1 (AUTO_MAX_MODEL_LEN). vLLM (v0.33:
vllm/v1/core/kv_cache_planning.py, _auto_fit_max_model_len) then starts with
the model's full window when the KV cache holds it, otherwise with the most it
holds, and logs which ("Auto-fit max_model_len: reduced from N to M"). The
instance is still chosen for a sequence of SIZING_SEQ tokens (or the model's
window, when shorter): the context a model gets is what its node holds.

An explicit --seq N pins N. vLLM refuses a value above the model's window
("User-specified max_model_len ... is greater than the derived
max_model_len") unless the config extends the window by RoPE scaling, so
new-model refuses it first in the plain case.
"""

from __future__ import annotations

from .catalog import KV_BYTES

AUTO_MAX_MODEL_LEN = -1
SIZING_SEQ = 8192
GPU_MEMORY_UTILIZATION = 0.9        # what the serving kinds pass to vLLM
OVERHEAD = 1.15                     # weights + framework, CUDA graphs, fragmentation (vram.py's pad)


def resolve(seq: int | None, window: int, rope_scaled: bool) -> tuple[int, int, str]:
    """(sequence length to size for, maxModelLen, error).

    `seq` is --seq (None when not given); `window` the model's
    max_position_embeddings."""
    if seq is None:
        return min(SIZING_SEQ, window), AUTO_MAX_MODEL_LEN, ""
    if seq > window and not rope_scaled:
        return seq, seq, (
            f"--seq {seq:,} is longer than the model's context window ({window:,} tokens, "
            f"max_position_embeddings): vLLM refuses it at start. Use at most {window:,}, or omit --seq: "
            f"the model then gets its full window, as much of it as the node's KV cache holds.")
    return seq, seq, ""


def kv_bytes_per_token(model, kv_q: str) -> int:
    """KV cache bytes per token, every layer with full attention (an upper bound
    for models with sliding-window layers)."""
    return 2 * model.num_layers * model.num_kv_heads * model.head_dim * KV_BYTES[kv_q]


def kv_capacity_tokens(model, kv_q: str, total_vram_gb: float, *, weights_gb: float, engines: int = 1) -> int:
    """Tokens of KV cache one engine holds: the GPU memory vLLM may use, less the
    weights and their overhead, shared among `engines` data-parallel engines."""
    free_gib = total_vram_gb * GPU_MEMORY_UTILIZATION - weights_gb * OVERHEAD
    per_token = kv_bytes_per_token(model, kv_q)
    if free_gib <= 0 or per_token <= 0:
        return 0
    return int(free_gib * 1024 ** 3 / per_token) // max(1, engines)


def summary(window: int, capacity: int, sizing_seq: int) -> str:
    """One line: the context the deployment gets, for the operator."""
    sized = f"sized for {'an' if str(sizing_seq).startswith('8') else 'a'} {sizing_seq:,}-token sequence"
    if capacity >= window:
        return (f"context: the model's full window, {window:,} tokens (the KV cache holds about "
                f"{capacity:,}; instance {sized}).")
    return (f"context: about {capacity:,} of the model's {window:,} tokens (what the KV cache holds; vLLM "
            f"fits maxModelLen to it at start and logs the value; instance {sized}). For more, a larger "
            f"node, --kv-quant fp8, or --seq N to size for N.")
