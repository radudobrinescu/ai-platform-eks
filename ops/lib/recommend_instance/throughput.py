"""Bandwidth-aware decode throughput model (single-stream + concurrency decay)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .catalog import (
    TIME_SLICE_REPLICAS,
    WEIGHT_BYTES,
    Instance,
    _quant_compat_warning,
)
from .model import ModelSpec
from .precision import weight_bytes


# --------------------------------------------------------------------------- #
# Throughput model (PR 2)                                                     #
#                                                                             #
# Decode is HBM-bandwidth-bound: each generated token requires streaming the  #
# active model parameters from HBM through compute. Single-stream tok/s ≈     #
# kernel_efficiency × HBM_bandwidth / active_param_bytes. With concurrency,   #
# vLLM batches reads via continuous batching, so per-user tok/s decays as     #
# roughly 1/sqrt(N) until the saturation batch size, then ~1/N. Estimates are #
# first-order (±25%); validate with `vllm bench serve`.                       #
# --------------------------------------------------------------------------- #

# Empirical kernel efficiency factor — accounts for non-ideal HBM utilization,
# attention compute on KV cache (not just weight read), kernel launch overhead,
# and small allocator/fragmentation losses.
#
# Validated against vllm bench on AWQ INT4 gemma-3-27b on L40S (May 2026):
# measured ~0.56 effective bandwidth utilization, matching the int4 entry below.
#
# Lower for quantized formats (dequant overhead on the kernel path); higher for
# native dtypes (FP8 on Hopper hits very high MBU per NVIDIA spec).
DECODE_KERNEL_EFFICIENCY_BY_DTYPE = {
    "fp32":  0.70,
    "fp16":  0.65,
    "bf16":  0.65,   # Calibrated from real bench (A: gemma-3-1b on L4 = 0.65, B: SmolLM3-3B on L40S = 0.67)
    "fp8":   0.80,   # Hopper/Ada native fp8 — high MBU (not yet measured)
    "int8":  0.65,
    "int4":  0.55,   # Validated: AWQ INT4 gemma-3-27b on L40S measured 0.56
    "gptq4": 0.55,
    "awq4":  0.55,
    "nf4":   0.50,   # bitsandbytes 4-bit, slightly slower kernel
    # MXFP4: Marlin-style dequant on Ampere/Hopper ≈ int4 kernels; on
    # Blackwell it's native FP4 tensor-core (closer to fp8's MBU). Single
    # table value keeps the model simple — 0.55 is the conservative floor.
    "mxfp4": 0.55,
}

# Backwards-compat default (used if dtype not in table).
DECODE_KERNEL_EFFICIENCY = 0.70

# Multi-GPU parallelism: the time one engine step spends communicating.
#
# Tensor parallelism all-reduces after the attention and the MLP of every
# layer: per decoded token that is ~2 x layers small messages, a fixed cost
# per layer whatever the model's size (until 2026-12-05 a fixed share of the
# speed: PCIe TP2 0.5, TP4 0.25, fitted to one small model where this cost
# dominates; two GPUs then came out no faster than one).
#   NVLink: gemma-3-12b (48 layers) TP4 on A100 measured 87 tok/s against a
#           4.6-6.0 ms weight read: 0.13 ms per layer.
#   PCIe:   no measurement here; NCCL's small all-reduce over PCIe is ~1.5x
#           NVLink's latency: 0.20 ms per layer (an estimate).
# Fitted jointly on six clean benchmark runs, three GPU generations, nothing
# else on the model (us-west-2 / Stockholm, 2026-12-05/06), per-user decode at
# 1 / 8 / 32 / 64 users: gpt-oss-120b, Qwen3-30B-A3B (1 x H100), Qwen4-35B-A3B
# (1 x B200), Llama-3.3-70B FP8 (8 x H100, TP8), Amazon-FMR/Ergo on 8 x H200
# (TP4 x DP2, expert parallel) and 8 x B300 (TP8, expert parallel). In stages,
# each constant where it is identifiable: the single-GPU MoE runs give the MoE
# terms (no communication), the dense TP8 run Hopper's all-reduce, Ergo the
# expert-parallel exchange. All 24 points within 27%. Leave-one-out (fit on
# two single-GPU MoE models, predict the third): within 35% for a model not
# measured, which is the band new-model states (SPEED_UNCERTAINTY).
# (Earlier fits used Ergo alone, CPU-starved and sharing its GPUs.)
#   TP all-reduce per layer, NVLink, by GPU generation: Ampere 0.13 ms
#   (gemma-3-12b TP4 on A100, as before), Hopper 0.06 ms (the Llama), Blackwell
#   0.08 ms (Ergo on B300, which also carries its expert-parallel exchange:
#   DeepGEMM MegaMoE fuses dispatch and combine into the MoE kernel).
#   PCIe: 0.20 ms (an estimate).
TP_LAYER_LATENCY_S = {True: 0.13e-3, False: 0.20e-3}       # by has_nvlink (other GPU generations)
TP_LAYER_LATENCY_BY_ARCH = {"Ampere": 0.13e-3, "Hopper": 0.06e-3, "Blackwell": 0.08e-3}   # NVLink
# Expert parallelism's all-gather + reduce-scatter per MoE layer: Hopper 0.21
# ms (Ergo on H200, allgather_reducescatter); on Blackwell it is in the TP
# figure above.
EP_LAYER_LATENCY_S = 0.21e-3
EP_LAYER_LATENCY_BY_ARCH = {"Hopper": 0.21e-3, "Blackwell": 0.0}
# Tensor parallel across nodes (a recipe's multi_node_tp/tep): every layer's
# all-reduces cross EFA instead of NVLink. Not measured on this platform: an
# assumption from NCCL's small-message all-reduce latency over EFA (tens of
# microseconds each, two per layer), set high so the estimate does not
# overstate the speed. Expert parallelism adds its all-to-all across nodes.
INTER_NODE_TP_LAYER_LATENCY_S = 0.25e-3
INTER_NODE_EP_LAYER_LATENCY_S = 0.40e-3
# An MoE step's fixed work (router, top-k, token permute and unpermute,
# grouped-GEMM launches): 3.75 ms. A small-active MoE's step is mostly this.
# Per step, not per layer: per layer generalised worse to the model left out
# (Qwen3-30B-A3B's 48 layers would have cost more than its whole step).
MOE_STEP_OVERHEAD_S = 3.75e-3
# Expert weights stream at 1.40 of the dense kernels' efficiency, with or
# without expert parallelism (the fit's upper bound: the dense figure is a
# conservative floor for MXFP4 and BF16 expert GEMMs).
MOE_EXPERT_EFFICIENCY = 1.40
MOE_EXPERT_EFFICIENCY_EP = MOE_EXPERT_EFFICIENCY
# Pipeline parallelism: stages run one after the other for one sequence (no
# bandwidth gain), plus the bubble. Calibrated: PP4 on A100 (gemma-3-12b)
# measured 0.75 of the one-stage time.
PP_OVERHEAD        = {1: 1.00, 2: 0.85, 4: 0.75, 8: 0.65}

# Dense BF16 tensor TFLOPS per GPU (NVIDIA datasheets, without sparsity; the
# RTX PRO Blackwell figures are derived from the published FP4 TOPS and are
# approximate). Decode compute: 2 x active parameters per token.
GPU_DENSE_BF16_TFLOPS = {
    "T4": 65, "A10G": 70, "L4": 121, "L40S": 362, "RTX PRO 4500": 200, "RTX PRO 6000": 500,
    "A100 40GB": 312, "A100 80GB": 312, "H100 80GB": 989, "H200 141GB": 989,
    "B200 180GB": 2250, "B300 288GB": 2250,
}
# Share of peak a decode step's compute reaches; it binds when a step carries
# many tokens (a large batch, or the drafted tokens of speculative decoding).
# Fitted on the four speculative runs (Ergo + DSpark on H200 and B300,
# gpt-oss-120b + Eagle3 on H100, Llama-3.3-70B + Eagle3 on 8 x H100), with
# each draft's measured acceptance: 15.9% rms, worst 30%.
DECODE_MFU = 0.30
DECODE_MFU_MOE = 0.10        # an MoE's grouped expert GEMMs
# How far a speed estimate can be off for a model that was not measured
# (leave-one-out over the benchmarked models); new-model says so.
SPEED_UNCERTAINTY = 0.35
PREFILL_MFU = 0.5            # prefill is one large GEMM per layer: closer to peak


def _parallelism_efficiency(tp: int, pp: int, has_nvlink: bool) -> float:
    """The pipeline-parallel share of the roofline (display only). Tensor
    parallelism's cost is per layer now: see step_profile."""
    return PP_OVERHEAD.get(pp, 0.80)


def max_num_seqs(inst: Instance) -> int:
    """vLLM's default limit of sequences one engine runs at once (v0.33,
    engine/arg_utils.py): 1024 on GPUs of 70 GiB or more other than A100,
    else 256. More users wait in its queue."""
    return 1024 if inst.vram_gb >= 70 and "A100" not in inst.gpu else 256


@dataclass(frozen=True)
class StepProfile:
    """The cost of one decode step of one engine (seconds). per_user_tok_s
    evaluates it at a number of running sequences."""
    weights_s:         float     # weights every step reads (an MoE: what is not an expert)
    experts_s:         float     # an MoE: all routed experts (0 for a dense model)
    active_ratio:      float     # an MoE: experts per token / experts
    kv_s_per_seq:      float     # one sequence's KV cache at `context` tokens
    compute_s_per_seq: float     # decode GEMMs of one sequence
    comm_s:            float     # all-reduce (and all-to-all) per step
    pp_factor:         float
    dp:                int       # data-parallel engines the users spread over
    max_seqs:          int       # vLLM's running-sequence limit per engine
    context:           int
    prefill_s:         float = 0.0   # one request's prompt (input_tokens), 0: not counted
    input_tokens:      int = 0
    output_tokens:     int = 0
    # Speculative decoding: tokens a draft proposes per step (0: none), and the
    # tokens a step then yields on average (1 + those accepted).
    spec_tokens:       int = 0
    spec_yield:        float = 1.0


def _bytes_per_param(model: ModelSpec, weight_q: str) -> float:
    return weight_bytes(model, weight_q) / model.params if model.params else WEIGHT_BYTES[weight_q]


def _active_params(model: ModelSpec) -> float:
    if model.active_params:
        return float(model.active_params)
    if model.is_moe and model.num_experts > 0 and model.active_experts > 0:
        # A config without expert sizes: ~85 % of an MoE's weights are experts.
        return model.params * (0.15 + 0.85 * model.active_experts / model.num_experts)
    return float(model.params)


def step_profile(inst: Instance, model: ModelSpec, weight_q: str, kv_q: str = "fp16", *, tp: int = 1,
                 pp: int = 1, dp: int = 1, context: int = 1024, expert_parallel: bool = False,
                 shared_mode: bool = False, input_tokens: int = 0, output_tokens: int = 0,
                 nodes: int = 1) -> StepProfile:
    """`nodes` > 1: the tensor-parallel group spans that many nodes (its
    all-reduces cross EFA); 1: it stays inside one node."""
    from .vram import kv_bytes
    bw = inst.hbm_bandwidth_tb_s * 1e12 * max(1, tp)
    if shared_mode:
        bw /= TIME_SLICE_REPLICAS
    eff = DECODE_KERNEL_EFFICIENCY_BY_DTYPE.get(weight_q, DECODE_KERNEL_EFFICIENCY)
    if _quant_compat_warning(inst, weight_q, kv_q) is not None:
        eff *= 0.5                                   # software kernels for an unsupported dtype
    per_param = _bytes_per_param(model, weight_q)
    moe = model.is_moe and model.num_experts > 0 and model.active_experts > 0
    if moe:
        experts = model.expert_params or model.params * 0.85
        ratio = model.active_experts / model.num_experts
    else:
        experts, ratio = 0.0, 0.0
    moe_model = model.is_moe and model.num_experts > 0 and model.active_experts > 0
    flops = (GPU_DENSE_BF16_TFLOPS.get(inst.gpu, 100) * 1e12 * max(1, tp)
             * (DECODE_MFU_MOE if moe_model else DECODE_MFU))
    comm = 0.0
    if tp > 1 and nodes > 1:
        comm = model.num_layers * INTER_NODE_TP_LAYER_LATENCY_S
        if moe and expert_parallel:
            comm += model.num_layers * INTER_NODE_EP_LAYER_LATENCY_S
    elif tp > 1:
        tp_lat = (TP_LAYER_LATENCY_BY_ARCH.get(inst.arch_family, TP_LAYER_LATENCY_S[True]) if inst.has_nvlink
                  else TP_LAYER_LATENCY_S[False])
        comm = model.num_layers * tp_lat
        if moe and expert_parallel:
            comm += model.num_layers * EP_LAYER_LATENCY_BY_ARCH.get(inst.arch_family, EP_LAYER_LATENCY_S)
    if moe:
        comm += MOE_STEP_OVERHEAD_S
    # What every step reads besides the experts: from the active parameters when
    # known (a checkpoint can hold parts no token reads, e.g. a vision tower or a
    # draft layer), else everything that is not an expert.
    non_expert = model.params - experts
    if moe and model.active_params:
        non_expert = max(0.0, model.active_params - experts * ratio)
    return StepProfile(
        weights_s=non_expert * per_param / (bw * eff),
        experts_s=experts * per_param / (bw * eff * (MOE_EXPERT_EFFICIENCY_EP if expert_parallel and tp > 1
                                                   else MOE_EXPERT_EFFICIENCY)),
        active_ratio=ratio,
        kv_s_per_seq=kv_bytes(model, kv_q, max(1, context)) / (bw * eff) if bw else 0.0,
        compute_s_per_seq=2 * _active_params(model) / flops,
        comm_s=comm,
        pp_factor=PP_OVERHEAD.get(pp, 0.80),
        dp=max(1, dp),
        max_seqs=max_num_seqs(inst),
        context=context,
        prefill_s=(2 * _active_params(model) * input_tokens
                   / (GPU_DENSE_BF16_TFLOPS.get(inst.gpu, 100) * 1e12 * max(1, tp) * PREFILL_MFU)
                   if input_tokens and output_tokens else 0.0),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def step_time(p: StepProfile, seqs: int, tokens: int = 1) -> float:
    """One engine step with `seqs` sequences running, each carrying `tokens`
    (1 + the drafted tokens a step checks with speculative decoding): the
    experts and the compute grow with the tokens, the KV read with the
    sequences."""
    n = max(1, min(seqs, p.max_seqs))
    t = n * max(1, tokens)
    # Routing concentrates across sequences (a batch of them touches far fewer
    # experts than independent routing would); the drafted tokens of one
    # sequence spread like independent tokens (gpt-oss + Eagle3: checking 8
    # tokens cost ~2.5 normal steps for one user).
    # never less than one token's experts (one sequence reads its full top-k)
    b_eff = max(1.0, min(n, MOE_EFFECTIVE_BATCH_SCALE * math.sqrt(n))) * max(1, tokens)
    touched = (1.0 - (1.0 - p.active_ratio) ** b_eff) if p.experts_s else 0.0
    memory = p.weights_s + p.experts_s * touched + n * p.kv_s_per_seq
    return max(memory, t * p.compute_s_per_seq) + p.comm_s


def with_speculative(p: StepProfile, drafted: int, accepted: float) -> StepProfile:
    """The step profile of a model served with speculative decoding: each step
    checks `drafted` tokens per sequence and yields 1 + `accepted`."""
    from dataclasses import replace
    return replace(p, spec_tokens=max(0, drafted), spec_yield=1.0 + max(0.0, min(accepted, drafted)))


# Concurrency curve: per-user tok/s = single_stream × decay(N).
#
# Below the saturation batch B_sat, throughput-per-user is roughly FLAT — vLLM's
# continuous batching amortizes weight reads across the entire batch "for free"
# in the bandwidth-bound regime. Empirically (gemma-3-27b INT4 on L40S, seq=4K)
# per-user tok/s drops only ~5% from N=1 to N=16, then ~10% by N=32, ~35% by N=64.
#
# Above B_sat, decay is sub-linear at 1/sqrt(N/B_sat) — continuous batching
# still provides amortization even at high concurrency, so degradation is
# gentler than the naive 1/N model. The formula is continuous at the crossover.
#
# B_sat=24 calibrated against scenarios A/B/D — measured per-user tok/s holds
# essentially flat through N=16, very gentle drop through N=32, then degrades
# above. Was 16 (predicted-was-too-pessimistic at N=32 across all scenarios).
SATURATION_BATCH = 24


def _active_param_bytes(model: ModelSpec, weight_q: str) -> float:
    """Bytes of model parameters streamed per decoded token.

    For dense models, this is the full parameter set in the chosen weight dtype.
    For MoE models, only the active experts are streamed per token, so this is
    correspondingly smaller (e.g. Mixtral 8x7B: 2/8 of FFN params per token).
    """
    # Bytes per parameter as stored: for a pre-quantized checkpoint its real
    # size, which includes the scales and any layers kept at higher precision.
    bytes_per = weight_bytes(model, weight_q) / model.params if model.params else WEIGHT_BYTES[weight_q]
    if model.is_moe and model.num_experts > 0 and model.active_experts > 0:
        # Conservative approximation: ~85% of params live in FFN/expert layers
        # for typical MoE models; the 15% non-expert (attention, embed, norms)
        # is always streamed. This avoids the trap of assuming the full active
        # ratio applies to every byte of the model.
        active_ratio = model.active_experts / model.num_experts
        non_expert_share = 0.15
        effective_ratio = non_expert_share + (1.0 - non_expert_share) * active_ratio
        return model.params * bytes_per * effective_ratio
    return model.params * bytes_per


def single_stream_decode_tok_s(
    inst:        Instance,
    model:       ModelSpec,
    weight_q:    str,
    total_gpus:  int,
    shared_mode: bool = False,
    kv_q:        str = "fp16",
    tp_degree:   int = 1,
    pp_degree:   int = 1,
    expert_parallel: bool = False,
) -> float:
    """Estimated single-user decode tok/s: one sequence through one engine step
    (step_profile). Decode is bound by HBM bandwidth: the step reads the active
    weights once over the tensor-parallel GPUs' bandwidth, then communicates.
    Pipeline parallelism does not add bandwidth for one sequence (its stages
    run in turn); time-slicing (shared_mode) divides the bandwidth by the
    number of tenants; a dtype without native kernels on this GPU runs at
    about half speed."""
    if inst.hbm_bandwidth_tb_s <= 0 or model.params <= 0:
        return 0.0
    p = step_profile(inst, model, weight_q, kv_q, tp=tp_degree, pp=pp_degree, context=1,
                     expert_parallel=expert_parallel, shared_mode=shared_mode)
    return p.pp_factor / step_time(p, 1)


# MoE under load. Each token reads its own top-k experts, so a batch of B tokens
# on one engine reads the experts the batch touches together, and per-user
# speed falls as that set grows. With independent routing a batch touches a
# fraction 1 - (1 - k/E)^B of the experts. Tokens of one prompt share experts,
# so the batch behaves like a smaller one: B_eff = min(B, 2.5 * sqrt(B)).
# Calibrated on Amazon-FMR/Ergo (256 experts, top-8, MXFP4) on 8x H200,
# TP4 x DP2, 2026-12-03: per-user tok/s at 8 / 32 / 64 users measured 0.72 /
# 0.49 / 0.39 of a single stream; this gives 0.70 / 0.46 / 0.39 (the
# independent-routing formula alone 0.70 / 0.36 / 0.26). One measurement:
# refine with more MoE models. This curve (MoeProfile, for callers that know
# only a single-stream figure) keeps it; the step model's own is below.
MOE_LEGACY_BATCH_SCALE = 2.5
# The step model's: a batch of B sequences touches experts like
# min(B, 0.5 * sqrt(B)) independent tokens, jointly fitted with the MoE terms
# above (gpt-oss-120b: 64 users read ~a fifth of what independent routing
# would; reading more would exceed the H100's memory bandwidth at the measured
# speed).
MOE_EFFECTIVE_BATCH_SCALE = 0.5


@dataclass(frozen=True)
class MoeProfile:
    active_ratio:     float          # experts per token / experts
    non_expert_share: float = 0.15   # as _active_param_bytes
    dp:               int = 1        # data-parallel engines the users spread over


def moe_profile(model: ModelSpec | None, dp: int = 1) -> MoeProfile | None:
    if model is None or not (model.is_moe and model.num_experts > 0 and model.active_experts > 0):
        return None
    return MoeProfile(model.active_experts / model.num_experts, dp=max(1, dp))


def _touched_experts(active_ratio: float, batch: int) -> float:
    """Share of the experts a batch of `batch` tokens reads (see above)."""
    b_eff = min(batch, MOE_LEGACY_BATCH_SCALE * math.sqrt(batch))
    return 1.0 - (1.0 - active_ratio) ** b_eff


def _moe_load_ratio(moe: MoeProfile, per_engine: int) -> float:
    """Per-user speed at `per_engine` concurrent tokens, as a share of one."""
    touched = _touched_experts(moe.active_ratio, per_engine)
    s = moe.non_expert_share
    return (s + (1 - s) * moe.active_ratio) / (s + (1 - s) * touched)


def per_user_tok_s(single_stream: float, concurrency: int, moe: "MoeProfile | StepProfile | None" = None) -> float:
    """Per-user decode tok/s with `concurrency` users.

    With a StepProfile: the users spread over its data-parallel engines, and
    each engine's step (step_time) grows with the KV its sequences read, the
    experts they touch and, at large batches, compute; above vLLM's
    running-sequence limit the rest wait. Without one (callers that only know a
    single-stream figure): the earlier curve, flat to SATURATION_BATCH, then
    1/sqrt(N / SATURATION_BATCH), and an MoE's experts as below."""
    if isinstance(moe, StepProfile):
        per_engine = math.ceil(max(1, concurrency) / moe.dp)
        running = min(per_engine, moe.max_seqs)
        speed = moe.pp_factor * moe.spec_yield / step_time(moe, running, 1 + moe.spec_tokens)
        if moe.prefill_s and moe.output_tokens:
            # Prompts take their share of the engine: each request's prefill
            # pauses every running sequence for its duration.
            turn = moe.output_tokens / speed + moe.prefill_s
            busy = min(0.95, per_engine * moe.prefill_s / turn)
            speed *= 1.0 - busy
        return speed * running / per_engine           # the queued ones get a share of the time
    if concurrency <= 1 or single_stream <= 0:
        return single_stream
    per_engine = math.ceil(concurrency / moe.dp) if moe else concurrency
    dense = (single_stream if per_engine <= SATURATION_BATCH
             else single_stream / math.sqrt(per_engine / SATURATION_BATCH))
    if moe is None:
        return dense
    return min(dense, single_stream * _moe_load_ratio(moe, per_engine))
