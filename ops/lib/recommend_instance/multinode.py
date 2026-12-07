"""Sizing and the manifest for a model served across several nodes.

A MultiNodeEndpoint (platform/config/kro/multinode-endpoint.yaml) runs one
model on a group of 2 to 8 identical nodes: tensor parallel over a node's
GPUs, pipeline parallel over the nodes. new-model uses it when no single
instance type fits the model, or when asked with --nodes N.

Only EFA-capable types are offered (catalog.efa_interfaces): between nodes the
pipeline stages exchange activations over the network, and without EFA that
is TCP. Every node of a group is the same type, so the manifest pins it.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass

from .cache import STREAM_ADVICE_MIN_GIB, extra_env_lines
from .catalog import INSTANCES, Instance, dedicated_nodepool, efa_interfaces, nodepool_refusal, region_offers
from .model import ModelSpec
from .precision import FIELD_FLAGS, serving_fields
from .context import AUTO_MAX_MODEL_LEN, kv_capacity_tokens
from .recipes import (EXPERT_PARALLEL_FLAG, REASONING_PARSER_FLAG, flag_names, gpu_name, recipe_env,
                      recipe_extra_args, recipe_for)
from .vram import VramEstimate

# Up to 8: a model of hundreds of GB fits only 5 or more nodes of a small-GPU
# type (Ergo, 583 GiB, on g6.48xlarge: 8x L4 = 179 GiB per node).
MIN_NODES, MAX_NODES = 2, 8
# Pipeline stages are not perfectly even: the first holds the embeddings and
# the last the LM head. Size each node for this share more than 1/N.
STAGE_IMBALANCE = 1.10
GIB = 1024 ** 3
# Above this (GiB, with 15% slack) a checkpoint may not fit a GPU node's
# default 200 GiB volume next to the images; the single-node path raises
# hfCacheSize at the same point.
LARGE_CHECKPOINT_GIB = 100


@dataclass(frozen=True)
class MultiNodeOption:
    instance:    Instance
    nodes:       int
    per_node_gb: float
    price_usd_h: float           # the whole group

    @property
    def total_gpus(self) -> int:
        return self.instance.num_gpus * self.nodes


def options(model: ModelSpec, vram: VramEstimate, *, prices: dict, safety_margin: float,
            nodes: int | None = None, instance_type: str | None = None) -> list[MultiNodeOption]:
    """Groups that fit, cheapest first (fewer nodes first at the same price)."""
    out: list[MultiNodeOption] = []
    for inst in INSTANCES:
        if efa_interfaces(inst) == 0 or (instance_type and inst.name != instance_type) or not region_offers(inst):
            continue
        if nodepool_refusal(inst, "gpu-inference") is not None or model.num_heads % inst.num_gpus:
            continue
        for n in ([nodes] if nodes else range(MIN_NODES, MAX_NODES + 1)):
            per_node = vram.total_gb / n * STAGE_IMBALANCE
            host_ok = vram.weights_gb / n + 8 <= inst.mem_gb
            if per_node <= inst.total_vram_gb * (1 - safety_margin) and host_ok:
                price = (prices or {}).get(inst.name) or inst.price_usd_h
                out.append(MultiNodeOption(inst, n, per_node, price * n))
    out.sort(key=lambda o: (o.price_usd_h, o.nodes))
    return out


def deployed(opt: MultiNodeOption, model: ModelSpec, args: argparse.Namespace):
    """The group's layout (layout.Deployed): tensor parallel over a node's GPUs,
    pipeline parallel over the nodes, and the sequences it runs at once
    (--max-num-seqs from the flags the manifest passes, else vLLM's default)."""
    from .layout import MAX_NUM_SEQS_FLAG, Deployed, _int, flag_value
    from .render import _expand_extra_args
    from .throughput import max_num_seqs
    inst = opt.instance
    recipe = recipe_for(model.architecture or "", model.model_id)
    user = _expand_extra_args(list(getattr(args, "extra_arg", None) or []))
    passed = user + recipe_extra_args(recipe, flag_names(user), recipe.layouts.get(inst.gpu) if recipe else None,
                                      inst.gpu)
    seqs = _int(flag_value(passed, MAX_NUM_SEQS_FLAG))
    return Deployed(tp=inst.num_gpus, pp=opt.nodes, max_seqs=seqs or max_num_seqs(inst),
                    max_seqs_source="vLLM's default" if seqs is None else "the manifest's flags",
                    kv_quant=args.kv_quant)


def label(lay) -> str:
    """Across nodes the pipeline comes first: "PP2 × TP8", "PP2"."""
    return " × ".join([f"PP{lay.pp}"] + ([f"TP{lay.tp}"] if lay.tp > 1 else []))


def check_request(args: argparse.Namespace) -> str | None:
    """Why a group of nodes cannot be served as asked; None when it can.

    Applies to --nodes and to the automatic fallback alike: a flag the
    MultiNodeEndpoint cannot honour is refused, never dropped."""
    nodes = getattr(args, "nodes", None)
    asked = f"--nodes {nodes}" if nodes is not None else "this model needs several nodes, and"
    if nodes is not None and not MIN_NODES <= nodes <= MAX_NODES:
        return f"--nodes {nodes}: a model is served across {MIN_NODES} to {MAX_NODES} nodes"
    if args.tier not in ("auto", "vllm"):
        return (f"{asked} --tier {args.tier}: a multi-node model is served by vLLM itself "
                f"(MultiNodeEndpoint); the llm-d tiers run on one node per replica")
    if getattr(args, "min_replicas", None) is not None:
        return (f"{asked} --min-replicas: a multi-node model runs as one group with a fixed replica "
                f"count and does not scale to zero (llm-d tier only, one node per replica)")
    if getattr(args, "tp", None) is not None:
        return (f"{asked} --tp {args.tp}: across nodes tensor parallelism is each node's GPU count "
                f"and pipeline parallelism the node count; pick the GPUs with --instance-type instead")
    if args.instance_type:
        inst = next((i for i in INSTANCES if i.name == args.instance_type), None)
        if inst is not None and efa_interfaces(inst) == 0:
            return (f"--instance-type {args.instance_type} has no EFA: across nodes the model's pipeline "
                    f"stages talk over the network. Pick a type with EFA, e.g. g6.8xlarge or p5en.48xlarge.")
    return None


def worker_memory(vram: VramEstimate, opt: MultiNodeOption, args: argparse.Namespace) -> str:
    """The pod's memory request: --worker-memory, else this node's share of the weights + 8 GiB."""
    override = getattr(args, "worker_memory", None)
    if override:
        from .render import _valid_quantity
        return _valid_quantity(override, "--worker-memory")
    return f"{max(16, math.ceil(vram.weights_gb / opt.nodes + 8))}Gi"


def build_yaml(model: ModelSpec, vram: VramEstimate, opt: MultiNodeOption,
               args: argparse.Namespace) -> tuple[str, str, str, str]:
    """(name, path, body, commit message) of the MultiNodeEndpoint."""
    from .paths import KIND_DIR, is_valid_hf_model_id, is_valid_model_name
    from .render import _expand_extra_args, _valid_parser_name, _yaml_scalar, model_name_from_id, tool_call_parser_for

    name = model_name_from_id(model.model_id)
    if not is_valid_hf_model_id(model.model_id) or not is_valid_model_name(name):
        sys.exit(f"error: refusing to emit a manifest for {model.model_id!r} (not a safe model id / name).")
    inst = opt.instance
    recipe = recipe_for(model.architecture or "", model.model_id)
    per_gpu = opt.per_node_gb / inst.num_gpus
    lines = [
        "apiVersion: kro.run/v1alpha1",
        "kind: MultiNodeEndpoint",
        "metadata:",
        f"  name: {name}",
        "  namespace: inference",
        "spec:",
        f'  model: "{model.model_id}"',
    ]
    image = getattr(args, "vllm_image", None) or (recipe.image if recipe else "")
    if image:
        origin = "set via --vllm-image" if getattr(args, "vllm_image", None) else "from the model's recipe"
        lines.append(f'  image: "{image}"   # {origin}')
    lines += [
        f"  nodes: {opt.nodes}              # one pod per node; pipeline parallel across them",
        f"  gpuCount: {inst.num_gpus}           # GPUs per node; tensor parallel inside a node",
        f"  instanceType: {inst.name}   # every node of a group the same type",
        f"  efaPerNode: {efa_interfaces(inst)}         # all the type's EFA interfaces",
        f"  maxModelLen: {getattr(args, 'max_model_len', None) or args.seq}"
        + (_AUTO_COMMENT if getattr(args, "max_model_len", None) == AUTO_MAX_MODEL_LEN else ""),
        f"  minVramPerGpuGiB: {min(int(inst.vram_gb), max(1, math.ceil(per_gpu * 1.15)))}",   # never above the chosen GPU
        *([f"  gpuNames: [{gpu_name(inst.gpu)}]   # a GPU type the model's recipe documents"]
          if gpu_name(inst.gpu) in getattr(args, "gpu_names", ()) else []),
        f'  workerMemory: "{worker_memory(vram, opt, args)}"',
    ]
    from .render import worker_cpu_line
    streamed = bool(getattr(args, "stream_from_cache", False))
    cpu_line = worker_cpu_line("MultiNodeEndpoint", inst.num_gpus, 1, inst.vcpu, args,
                               streams_large=streamed and vram.weights_gb >= STREAM_ADVICE_MIN_GIB)
    if cpu_line:
        lines.append(cpu_line)
    extra = _expand_extra_args(list(getattr(args, "extra_arg", None) or []))
    user_flags = flag_names(extra)
    if recipe and recipe.expert_parallel and EXPERT_PARALLEL_FLAG not in user_flags:
        lines.append("  expertParallel: true   # from the model's recipe")
    if getattr(args, "stream_from_cache", False):
        lines.append("  streamFromCache: true   # weights streamed from the S3 model cache into GPU memory")
    elif vram.weights_gb * 1.15 > 1000:
        lines.append(f'  hfCacheSize: "{math.ceil(vram.weights_gb * 1.15)}Gi"   # each node stages the whole checkpoint')
    override = getattr(args, "tool_call_parser", None)
    if override is not None:
        parser = "" if override.strip().lower() in ("", "none") else _valid_parser_name(override.strip(), "--tool-call-parser")
    elif recipe and recipe.tool_call_parser:
        parser = recipe.tool_call_parser
    else:
        parser = tool_call_parser_for(model.architecture)
    if parser:
        lines.append(f"  toolCallParser: {parser}")
    if recipe and recipe.reasoning_parser and REASONING_PARSER_FLAG not in user_flags:
        lines.append(f"  reasoningParser: {recipe.reasoning_parser}   # from the model's recipe")
    emitted: set[str] = set()
    for fname, value in serving_fields(model, args.quant, args.kv_quant).items():
        if FIELD_FLAGS[fname] not in user_flags:
            lines.append(f"  {fname}: {value}")
            emitted.add(FIELD_FLAGS[fname])
    # A recipe layout's flags and environment are its GPU type's (the MoE kernel
    # on H200 is Marlin, on B300 DeepGEMM): a group of those GPUs needs them as
    # one node does, though the group's parallelism is its own.
    gpu_layout = recipe.layouts.get(inst.gpu) if recipe else None
    extra = [*extra, *recipe_extra_args(recipe, user_flags | emitted, gpu_layout, inst.gpu)]
    if extra:
        lines.append("  extraArgs:   # raw vLLM flags appended to `vllm serve`")
        lines += [f"    - {_yaml_scalar(a)}" for a in extra]
    lines += extra_env_lines(vram.weights_gb, recipe_env(recipe, gpu_layout, inst.gpu),
                             streamed=streamed, pod_weights_gb=vram.weights_gb / opt.nodes)
    path = f"{KIND_DIR['MultiNodeEndpoint']}/{name}.yaml"
    return name, path, "\n".join(lines) + "\n", f"feat: deploy {name} (MultiNodeEndpoint, {opt.nodes} nodes)"


_AUTO_COMMENT = "   # the model's full window when the KV cache holds it, else the most it holds (vLLM fits it)"


def print_recommendation(model: ModelSpec, vram: VramEstimate, opt: MultiNodeOption,
                         args: argparse.Namespace, forced: bool, prices: dict | None = None,
                         price_src: str = "") -> None:
    from .render import _deploy_command, print_alternatives, single_node_alternatives
    from .ux import _fmt_monthly, _palette, _should_use_colour
    from .decision import WIDTH, _row, bullets
    from .throughput import per_user_tok_s
    if not getattr(args, "verbose", False):
        from .multinode_summary import print_summary
        print_summary(model, vram, opt, args, forced, prices, price_src)
        return
    C = _palette(_should_use_colour(args))
    inst = opt.instance
    why = "as asked with --nodes" if forced else "no single node holds it"
    recipe = recipe_for(model.architecture or "", model.model_id)
    ruler = f"  {C.DIM}{'─' * (WIDTH - 2)}{C.RESET}"
    print()
    print(f"  {C.GREEN}✓{C.RESET} {C.BOLD}{C.GREEN}MULTI-NODE{C.RESET}{C.BOLD}: {opt.nodes}× {inst.name}{C.RESET} — "
          f"one copy of the model across {opt.nodes} nodes ({why}), {opt.total_gpus}× NVIDIA {inst.gpu}")
    print(ruler)
    step = group_step(opt, model, args)
    speed = per_user_tok_s(0.0, max(1, getattr(args, "users", 1)), step)
    users = max(1, getattr(args, "users", 1))
    rows = _row("Cost", f"${opt.price_usd_h:,.2f}/hr for the {opt.nodes} nodes · "
                        f"~{_fmt_monthly(opt.price_usd_h)}/month", C)
    from .decision import _band
    rows += _row("Speed", f"~{speed:.0f} tok/s " + ("for one user" if users == 1 else f"per user with {users:,} users")
                 + f" ({_band()})"
                          + " (an estimate: pipeline parallel across nodes is the least measured layout)", C)
    rows += _row("Users", "one copy of the model (replicas: 1); raise replicas, up to 3 (one per zone), for more", C)
    if getattr(args, "max_model_len", None) == AUTO_MAX_MODEL_LEN:
        held = kv_capacity_tokens(model, args.kv_quant, opt.nodes * inst.total_vram_gb, weights_gb=vram.weights_gb)
        ctx = (f"the model's full window, {model.max_position:,} tokens per request" if held >= model.max_position
               else f"about {held:,} of the model's {model.max_position:,} tokens per request (what the GPU "
                    f"memory holds; vLLM sets the exact value at start)")
    else:
        ctx = f"{args.seq:,} tokens per request (--seq)"
    rows += _row("Context", ctx, C)
    rows += _row("GPUs", f"{inst.num_gpus}x {inst.gpu} per node x {opt.nodes} nodes · the model split: "
                         f"{inst.num_gpus} GPUs per node (tensor parallel) x {opt.nodes} nodes (pipeline parallel) · "
                         f"~{opt.per_node_gb:,.0f} of {inst.total_vram_gb:,} GB used per node · "
                         f"{efa_interfaces(inst)} EFA interface(s) per node", C)
    for line in rows:
        print(line)
    print(ruler)
    warn: list[str] = []
    if opt.price_usd_h > args.max_price:
        warn.append(f"${opt.price_usd_h:,.2f}/hr exceeds --max-price ${args.max_price:,.2f}/hr: no group of "
                    f"nodes holds the model for less.")
    if inst.needs_capacity_block:
        warn.append(f"{inst.name} usually comes through a Capacity Block: ./platformctl capacity {inst.name} "
                    f"--count {opt.nodes}")
    if recipe is not None:
        warn.append(f"The model's recipe ({recipe.source}) documents no multi-node layout: tensor parallel x "
                    f"pipeline parallel across nodes is untested for {recipe.architecture}. Prefer a region with a "
                    f"single node that holds it (./platformctl capacity <type>).")
    if getattr(args, "gpu_note", ""):
        warn.append(args.gpu_note)
    if not getattr(args, "stream_from_cache", False) and dedicated_nodepool(inst) != "gpu-large" \
            and vram.weights_gb * 1.15 > LARGE_CHECKPOINT_GIB:
        warn.append(f"Each node downloads the whole {vram.weights_gb:,.0f} GiB checkpoint to its disk, so tfvar "
                    f"gpu_node_volume_size_gib must hold it (default 200). Better: ./platformctl cache-model "
                    f"{model.model_id}, then run new-model again to stream it.")
    for line in bullets(warn, C, C.YELLOW):
        print(line)
    if gpu_name(inst.gpu) in getattr(args, "gpu_names", ()):
        print(f"    {C.DIM}GPU type: {gpu_name(inst.gpu)}, which the model's recipe documents (gpuNames); "
              f"Karpenter picks the instance.{C.RESET}")
    if getattr(args, "stream_from_cache", False):
        print(f"    {C.DIM}Weights: streamed from the S3 model cache; each node reads its own pipeline stage.{C.RESET}")
    elif dedicated_nodepool(inst) == "gpu-large":
        print(f"    {C.DIM}Weights: each node downloads the checkpoint to its local NVMe (gpu-large pool).{C.RESET}")
    if not forced:
        # A smaller precision or context may fit one node, usually for less.
        shown = single_node_alternatives(model, args, prices)
        if shown:
            print_alternatives(shown, model, C, heading="Or on one node:")
    name, path, body, _ = build_yaml(model, vram, opt, args)
    print(f"\n{C.BOLD}You'll deploy this{C.RESET} {C.DIM}→ {path}{C.RESET}")
    for ln in body.rstrip().splitlines():
        print(f"  {C.DIM}│{C.RESET} {ln}")
    print(f"\n{C.BOLD}Deploy it:{C.RESET}  "
          f"{C.CYAN}./platformctl new-model {_deploy_command(args, model.model_id)} --deploy{C.RESET}")
    print(f"  {C.DIM}Remove it later:  ./platformctl new-model --undeploy {name}{C.RESET}")


def group_step(opt: MultiNodeOption, model: ModelSpec, args: argparse.Namespace):
    """The group's decode step (throughput.StepProfile) on its deployed layout."""
    from dataclasses import replace

    from .throughput import step_profile
    recipe = recipe_for(model.architecture or "", model.model_id)
    lay = deployed(opt, model, args)
    step = step_profile(opt.instance, model, args.quant, lay.kv_quant, tp=lay.tp, pp=lay.pp,
                        context=getattr(args, "avg_context", None) or 1024,
                        expert_parallel=bool(recipe and recipe.expert_parallel),
                        input_tokens=getattr(args, "input_tokens", 0), output_tokens=getattr(args, "output_tokens", 0))
    return replace(step, max_seqs=lay.max_seqs)
