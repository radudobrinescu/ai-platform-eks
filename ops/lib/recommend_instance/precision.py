"""Which precision a model is sized for, and what vLLM must be told to serve it.

The sizing and the manifest must agree. vLLM serves a checkpoint in the format
it is stored in, and from an unquantized checkpoint it can make exactly one
other weight format while loading (FP8, `--quantization fp8`). Any other
precision needs a checkpoint that is already quantized: it can be sized, as a
what-if, but not deployed from this checkpoint.
"""

from __future__ import annotations

from .catalog import WEIGHT_BYTES
from .model import ModelSpec

UNQUANTIZED = ("bf16", "fp16", "fp32")
# Weight formats vLLM makes from an unquantized checkpoint while loading.
LOAD_TIME_WEIGHTS = {"fp8": ["--quantization", "fp8"]}
# KV-cache formats vLLM supports, by --kv-quant label.
KV_CACHE_FLAGS = {"fp16": [], "bf16": [], "fp8": ["--kv-cache-dtype", "fp8"]}


def weight_bytes(model: ModelSpec, weight_q: str) -> float:
    """Bytes the weights take at `weight_q`: the checkpoint's size on disk when
    it is stored in that format, else parameters x bytes per parameter."""
    if model.checkpoint_quant and weight_q == model.checkpoint_quant and model.checkpoint_bytes > 0:
        return float(model.checkpoint_bytes)
    return model.params * WEIGHT_BYTES[weight_q]


def resolve_weight_quant(model: ModelSpec, requested: str | None) -> str:
    """The --quant to size for. Raises ValueError with a message for the user."""
    if model.checkpoint_quant:
        if requested in (None, model.checkpoint_quant):
            return model.checkpoint_quant
        raise ValueError(
            f"{model.model_id} is already quantized ({model.checkpoint_quant_method}, sized as "
            f"{model.checkpoint_quant}); vLLM serves it in that format and cannot convert it to "
            f"{requested}. Drop --quant, or pick a checkpoint of this model in the precision you want.")
    if model.checkpoint_quant_method:
        if requested is None:
            raise ValueError(
                f"{model.model_id} is quantized with '{model.checkpoint_quant_method}', whose size the "
                f"recommender does not know. Pass --quant with its precision (e.g. --quant int4 for a "
                f"4-bit checkpoint).")
        return requested
    return requested or "bf16"


def is_stored_format(model: ModelSpec, weight_q: str) -> bool:
    """True when the checkpoint holds the weights in `weight_q` already."""
    if model.checkpoint_quant_method:
        return True                       # quantized: only its own format is allowed
    return weight_q in UNQUANTIZED


def deploy_problem(model: ModelSpec, weight_q: str, kv_q: str) -> str | None:
    """Why a manifest sized for (weight_q, kv_q) would not match what vLLM
    loads; None when it does."""
    if not is_stored_format(model, weight_q) and weight_q not in LOAD_TIME_WEIGHTS:
        return (f"--quant {weight_q} is a what-if for {model.model_id}: vLLM cannot quantize this "
                f"unquantized checkpoint to {weight_q} while loading, so the node sized for it would run "
                f"out of memory. Deploy a pre-quantized checkpoint of the model in {weight_q} instead, or "
                f"use --quant fp8, which vLLM applies while loading.")
    if kv_q not in KV_CACHE_FLAGS:
        return (f"--kv-quant {kv_q} is a what-if: vLLM has no {kv_q} KV cache. Use --kv-quant fp8 or fp16.")
    return None


def vllm_flags(model: ModelSpec, weight_q: str, kv_q: str) -> list[str]:
    """`vllm serve` flags that make vLLM serve what was sized."""
    flags: list[str] = []
    if not is_stored_format(model, weight_q):
        flags += LOAD_TIME_WEIGHTS.get(weight_q, [])
    flags += KV_CACHE_FLAGS.get(kv_q, [])
    return flags


def suggest_quant_trials(model: ModelSpec, weight_q: str) -> list[tuple[str, str, bool]]:
    """Smaller weight formats to try when nothing fits: (flag, label,
    deployable from this checkpoint). None for a checkpoint already quantized."""
    if model.checkpoint_quant_method:
        return []
    trials: list[tuple[str, str, bool]] = []
    if weight_q in UNQUANTIZED:
        trials.append(("--quant fp8", "fp8", True))
    if weight_q != "int4":
        trials.append(("--quant int4", "int4", False))
    return trials
