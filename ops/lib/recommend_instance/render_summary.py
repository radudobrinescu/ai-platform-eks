"""new-model's default output for a model on one node or a fleet of them.

Short, and from the same numbers as --verbose (render.print_human): the pick,
its speed, context, serving and weights, the other types the model fits on,
what the operator must act on, and the manifest. Shape: summary_parts.py.
"""

from __future__ import annotations

import argparse
import math

from . import summary_parts as sp
from .cache import STREAM_ADVICE_MIN_GIB, cache_bucket
from .catalog import CATALOG_PRICING_REGION, dedicated_nodepool, nodepool_refusal
from .context import AUTO_MAX_MODEL_LEN
from .decision import context_tokens
from .precision import deploy_problem
from .recipes import recipe_for
from .recommend import Option
from .render import (COLD_START_MAX_S, _deploy_command, _no_price_flag, build_endpoint_yaml, cold_start_seconds,
                     disagg_maxima, int4_alternative, llmd_replica_range, pick_tier, resolve_kind, table_options)
from .scaling import MIN_USABLE_TOK_S, ScalingRecommendation, users_at_once
from .throughput import per_user_tok_s
from .ux import _palette, _should_use_colour


def _speed(o: Option, users: int) -> float:
    return per_user_tok_s(o.single_stream_tok_s, max(1, users), o.step or o.moe)


def _floor(args: argparse.Namespace) -> float:
    return getattr(args, "speed_floor", 0.0) or MIN_USABLE_TOK_S


def replicas_of(kind: str, args, scaling) -> tuple[int, int]:
    """(fewest, most) replicas the manifest runs."""
    if kind == "LLMDEndpoint":
        return llmd_replica_range(args, scaling)
    if kind == "LLMDDisaggEndpoint":
        prefill, decode = disagg_maxima(args, scaling)
        return 2, prefill + decode
    n = scaling[0].replicas if scaling else 1
    return n, n


# --------------------------------------------------------------------------- #
# The rows under the pick                                                     #
# --------------------------------------------------------------------------- #

def pick_line(o: Option, kind: str, args, scaling, price_src: str, C: type) -> str:
    """"→ p5e.48xlarge · 8× H200 141 GB · TP4 × DP2 · $63.30/hr (...)"; for
    several replicas the price goes to its own row (cost_text)."""
    low, high = replicas_of(kind, args, scaling)
    inst = o.instance
    count = "" if high == 1 else (f"{high}× " if low == high else f"{low}–{high}× ")
    layout = f" · {o.layout.label}" if o.total_gpus > 1 else ""
    head = f"{C.GREEN}→{C.RESET} {C.BOLD}{count}{inst.name}{C.RESET} · {sp.gpus_text(inst, o.total_gpus)}"
    if high > 1:
        return f"{head} each{layout}"
    origin = sp.price_origin(price_src, args.region)
    return f"{head}{layout} · {sp.money(o.price_usd_h)} ({sp.monthly(o.price_usd_h)}, {origin})"


def cost_text(o: Option, kind: str, args, scaling, price_src: str) -> str:
    """The price of several replicas: each, and at the most the manifest runs."""
    low, high = replicas_of(kind, args, scaling)
    origin = sp.price_origin(price_src, args.region)
    if low == high:
        return (f"{sp.money(o.price_usd_h * high)} for {high} replicas ({sp.money(o.price_usd_h)} each; "
                f"{sp.monthly(o.price_usd_h * high)}, {origin})")
    return (f"{sp.money(o.price_usd_h)} per replica, up to {sp.money(o.price_usd_h * high)} at {high} "
            f"({sp.monthly(o.price_usd_h * high)}, {origin})")


def serving_replicas(kind: str, args, scaling) -> tuple[int, str]:
    """The replicas that serve the answers at the most the manifest runs, and
    their name: with P/D, the decode pool."""
    if kind == "LLMDDisaggEndpoint":
        return disagg_maxima(args, scaling)[1], "decode replicas"
    return replicas_of(kind, args, scaling)[1], "replicas"


def fleet_speed(o: Option, args, kind: str, scaling) -> float:
    """Per-user speed with the users spread over the most replicas the manifest
    runs. With P/D the decode replicas process no prompts (the prefill pool does)."""
    n, _ = serving_replicas(kind, args, scaling)
    load = math.ceil(args.target_users / n)
    if kind == "LLMDDisaggEndpoint" and o.step is not None:
        from dataclasses import replace
        return per_user_tok_s(o.single_stream_tok_s, load, replace(o.step, prefill_s=0.0))
    return _speed(o, load)


def speed_text(o: Option, vram, args, kind: str, scaling) -> str:
    u = users_at_once(o, vram, args.safety_margin, _floor(args))
    if scaling and args.target_users:
        n, what = serving_replicas(kind, args, scaling)
        load = math.ceil(args.target_users / n)
        over = f"; past {u.users:,} concurrent per replica the rest queue" if u.at_cap and load > u.users else ""
        fleet = f"~{fleet_speed(o, args, kind, scaling):.0f} tok/s each at {args.target_users:,} concurrent users over {n} {what}{over}"
        return users_words(u, _floor(args), [fleet], capacity=False)
    asked = [f"~{_speed(o, args.users):.0f} tok/s each at {args.users:,} concurrent users"] if 1 < args.users != u.users else []
    return users_words(u, _floor(args), asked)


def users_words(u, floor: float, extra: list[str], capacity: bool = True) -> str:
    """"~89 tok/s for one user · ~24 tok/s each at 64 concurrent users (max;
    more queue) (estimated, ±35%)": one user, `extra`, then (with `capacity`)
    the most concurrent users."""
    parts = [f"~{u.one_user:.0f} tok/s for one user", *extra]
    if capacity and u.at_cap and u.users > 1:
        parts.append(f"~{u.speed:.0f} tok/s each at {u.users:,} concurrent users (max; more queue)")
    elif capacity and u.users > 1:
        parts.append(f"{floor:.0f} tok/s or more each for up to {u.users:,} concurrent users")
    elif capacity and u.one_user < floor:
        parts.append(f"below a usable {floor:.0f} tok/s")
    return " · ".join(parts) + f" ({sp.band()})"


def context_text(model, vram, o: Option, args) -> str:
    if getattr(args, "max_model_len", None) != AUTO_MAX_MODEL_LEN:
        return f"{args.seq:,} tokens per request (--seq)"
    held = context_tokens(model, vram, o, args)
    if held >= model.max_position:
        return f"the model's full window, {model.max_position:,} tokens per request"
    return f"up to ~{round(held, -2):,} tokens per request"


def serving_text(kind: str, model, o: Option, args, scaling, shared: bool) -> str:
    low, high = replicas_of(kind, args, scaling)
    if kind == "LLMDEndpoint":
        tier = (f"llm-d, scales to zero, up to {high} replicas" if low == 0
                else f"llm-d, {low}–{high} replicas (autoscaled)")
    elif kind == "LLMDDisaggEndpoint":
        prefill, decode = disagg_maxima(args, scaling)
        tier = f"llm-d P/D, prefill 1–{prefill} and decode 1–{decode} replicas"
    else:
        tier = "vLLM" + (f", {high} replicas" if high > 1 else "")
    parts = [tier]
    if shared:
        each = o.amortised_price_usd_h
        parts.append("shares its GPU with up to 3 other models" + (f" (~${each:,.2f}/hr each)" if each else ""))
    if getattr(args, "instance_type", None) and kind == "VLLMEndpoint":
        parts.append(f"pinned to {args.instance_type}")
    recipe = recipe_for(model.architecture or "", model.model_id)
    if recipe is not None:
        parts.append(sp.recipe_words(recipe, model.model_id))
    if getattr(args, "speculative_on", False):
        parts.append(sp.speculative_words(recipe))
    return " · ".join(parts)


def weights_text(vram, o: Option, args, kind: str, shared: bool, model) -> str:
    pool = "gpu-shared" if shared else dedicated_nodepool(o.instance)
    where = ("streamed from the S3 model cache" if getattr(args, "stream_from_cache", False)
             else f"{vram.weights_gb:,.0f} GiB, downloaded from Hugging Face"
             + (" to the node's local NVMe" if pool == "gpu-large" else ""))
    if kind == "LLMDDisaggEndpoint" and _disagg_pools(model, args):
        return f"{where} · gpu-prefill and gpu-decode pools"
    return where + (f" · {pool} pool" if pool != "gpu-inference" else "")


def _disagg_pools(model, args) -> bool:
    from .render import PD_SPLIT_MIN_PARAMS
    return model.params >= PD_SPLIT_MIN_PARAMS


# --------------------------------------------------------------------------- #
# Warnings: only what the operator must act on or should know first          #
# --------------------------------------------------------------------------- #

def warnings(model, vram, best: Option, o: Option, args, price_src: str, kind: str, scaling) -> list[str]:
    inst = o.instance
    out = [deploy_problem(model, args.quant, args.kv_quant, short=True) or "", best.quant_warning or ""]
    if o.over_price_ceiling:
        out.append(f"{sp.money(o.price_usd_h)} exceeds --max-price ${args.max_price:,.2f}/hr: nothing cheaper fits.")
    if inst.needs_capacity_block:
        # Scarce, not impossible: B300 launched as Spot in us-west-2 (2026-12-06),
        # B200 did not launch there at all (Spot or On-Demand).
        out.append(f"{inst.name} is often available only through a Capacity Block. If the node does not "
                   f"launch: ./platformctl capacity {inst.name}, then gpu_capacity_reservation_ids in the env's tfvars.")
    if o.no_regional_price:
        out.append(f"{inst.name}: {_no_price_flag(args.region)} (the price shown is {CATALOG_PRICING_REGION}'s).")
    if not o.in_cluster:
        out.append(f"{inst.name} cannot be launched by this cluster (the gpu-inference NodePool requires "
                   f"{nodepool_refusal(inst, 'gpu-inference')}): the pod would stay Pending.")
    if "⚠" in price_src:
        out.append(f"Prices are the static {CATALOG_PRICING_REGION} list, not {args.region}'s: "
                   f"--refresh-prices with AWS credentials.")
    out += weights_warnings(model, vram, args)
    out += recipe_warnings(model, o, args)
    out.append(routing_shortfall(o, args, kind, scaling))
    if scaling and scaling[0].slo_unmet:
        out.append(f"No fleet reaches {args.target_tok_s:,.0f} tok/s each: a single user gets "
                   f"~{_speed(o, 1):.0f} on {inst.name}.")
    if kind in ("LLMDEndpoint",) and getattr(args, "min_replicas", None) == 0:
        secs = cold_start_seconds(vram.weights_gb, bool(getattr(args, "stream_from_cache", False)))
        if secs > COLD_START_MAX_S:
            out.append(f"From zero it takes ~{math.ceil(secs / 60)} minutes to start; the router holds a request "
                       f"at most {COLD_START_MAX_S} s ({COLD_START_MAX_S // 60} minutes), so the one that wakes it "
                       f"fails. --min-replicas 1 keeps it warm.")
    out += [w for w in model.warnings if "multi-modal" not in w]
    return out


def routing_shortfall(o: Option, args, kind: str, scaling) -> str:
    """The llm-d tiers size their most replicas for fewer than a round-robin
    fleet needs (render.ROUTING_EFFICIENCY, an assumption): say so when the
    speed at that count falls under the target."""
    if not scaling or not args.target_users or kind == "VLLMEndpoint":
        return ""
    floor = getattr(args, "speed_floor", 0.0) or 0.0
    n, what = serving_replicas(kind, args, scaling)
    speed = fleet_speed(o, args, kind, scaling)
    if floor <= 0 or speed >= floor or scaling[0].slo_unmet:
        return ""
    return (f"{n} {what} assume llm-d's routing saves replicas: at {n} the estimate is ~{speed:.0f} tok/s each, "
            f"under {floor:.0f}; {scaling[0].replicas} would hold it without that saving.")


def weights_warnings(model, vram, args) -> list[str]:
    if getattr(args, "gated", False) or getattr(model, "gated", False):
        gated = [f"{model.model_id} is gated: the pod needs the hf-token Secret in the inference namespace "
                 f"(--deploy creates it from $HF_TOKEN / --hf-token)."]
    else:
        gated = []
    if getattr(args, "stream_from_cache", False):
        return gated
    if getattr(args, "cache_note", ""):
        return gated + [args.cache_note]
    if vram.weights_gb >= STREAM_ADVICE_MIN_GIB and not cache_bucket():
        return gated + [f"{vram.weights_gb:,.0f} GiB are downloaded on every start: ./platformctl cache-model "
                        f"{model.model_id} streams them from S3 instead."]
    return gated


def recipe_warnings(model, o: Option, args) -> list[str]:
    recipe = recipe_for(model.architecture or "", model.model_id)
    if recipe is None:
        from .vllm_recipes import lookup_note
        return [lookup_note(model.model_id)]
    out = [getattr(args, "gpu_note", "")]
    if recipe.layouts and o.layout.recipe_layout is None and not getattr(args, "gpu_note", ""):
        out.append(f"{sp.recipe_words(recipe, model.model_id)} has no documented layout for "
                   f"{o.total_gpus}× {o.instance.gpu}: {o.layout.label} is untested for this model.")
    return out


# --------------------------------------------------------------------------- #
# Also fits, Cheaper                                                          #
# --------------------------------------------------------------------------- #

def also_fits(opts: list[Option], best: Option, args, C: type) -> list[str]:
    rows = [(o, over) for o, over in table_options(opts, best, args, verbose=False) if o is not best]
    if not rows:
        return []
    users = max(1, args.users)
    speed_head = "tok/s, 1 user" if users == 1 else f"tok/s each, {users:,} users"
    body = [(o.instance.name, sp.gpus_text(o.instance, o.total_gpus), o.layout.label if o.total_gpus > 1 else "1 GPU",
             f"{_speed(o, users):,.0f}", f"${o.price_usd_h:,.2f}", _row_note(o, over, args)) for o, over in rows]
    return sp.table(("Also fits", "GPUs", "Layout", speed_head, "$/hr", ""), body, {3, 4}, C)


def _row_note(o: Option, over: bool, args) -> str:
    notes = []
    if o.over_price_ceiling:
        notes.append("over --max-price")
    if o.quant_warning:
        notes.append("⚠ no native kernels for this precision")
    if o.shared_eligible and o.total_gpus == 1:
        notes.append("can share its GPU")
    floor = getattr(args, "speed_floor", 0.0) or 0.0
    if floor and _speed(o, args.users) < floor:
        notes.append(f"under {floor:.0f} tok/s")
    return " · ".join(notes + ([_place_note(o, args)] if _place_note(o, args) else []))


def _place_note(o: Option, args) -> str:
    """Whether the type can be had: priced in the region, launched by the
    NodePools, often only through a Capacity Block."""
    notes = []
    if o.no_regional_price:
        notes.append(_no_price_flag(args.region))
    if not o.in_cluster:
        notes.append("this cluster's NodePools cannot launch it")
    if o.instance.needs_capacity_block:
        notes.append("often Capacity Block only")
    return " · ".join(notes)


def fleet_view(s: ScalingRecommendation, args) -> tuple[int, float, float]:
    """(most replicas, tok/s each at the users asked, $/hr at the most) of a
    fleet as its manifest would run it (the llm-d tier sizes its peak with
    the routing efficiency): the pick and the other fleets alike."""
    kind = resolve_kind(pick_tier(args, s.option, [s]), args, [s])
    _low, high = replicas_of(kind, args, [s])
    return high, _speed(s.option, math.ceil(args.target_users / high)), high * s.option.price_usd_h


def other_fleets(scaling: list[ScalingRecommendation], args, C: type) -> list[str]:
    best = scaling[0]
    seen = {(best.option.instance.gpu, best.option.total_gpus, best.option.layout.label)}
    rows = []
    for s in scaling[1:]:
        k = (s.option.instance.gpu, s.option.total_gpus, s.option.layout.label)
        if k in seen or s.slo_unmet:
            continue
        seen.add(k)
        o = s.option
        high, speed, cost = fleet_view(s, args)
        rows.append((o.instance.name, sp.gpus_text(o.instance, o.total_gpus), o.layout.label if o.total_gpus > 1
                     else "1 GPU", str(high), f"{speed:,.0f}", f"${cost:,.2f}", _place_note(o, args)))
        if len(rows) == 3:
            break
    if not rows:
        return []
    return sp.table(("Other fleets", "GPUs", "Layout", "Replicas", "tok/s each", "$/hr", ""), rows, {3, 4, 5}, C)


def cheaper_line(model, best: Option, args, prices, scaling, C: type) -> str:
    if scaling and args.target_users is not None:
        from .render import _compute_alt_fleet_cost
        if args.quant not in ("bf16", "fp16", "fp32") or model.checkpoint_quant_method:
            return ""
        alt = _compute_alt_fleet_cost(model=model, weight_q="int4", kv_q=args.kv_quant, seq_len=args.seq,
                                      avg_context=args.avg_context or min(1024, args.seq),
                                      target_users=args.target_users, target_tok_s=args.target_tok_s,
                                      utilization=args.utilization, safety_margin=args.safety_margin,
                                      prices=prices or {}, max_price=1e12, num_heads=model.num_heads)
        base = scaling[0].fleet_cost_usd_h
        if alt is None or alt.fleet_cost_usd_h >= base - 1e-6:
            return ""
        what, price, cost = f"{alt.replicas}× {alt.option.instance.name}", alt.fleet_cost_usd_h, base
    else:
        alt = int4_alternative(model, best, args, prices)
        if alt is None:
            return ""
        what, price, cost = alt.instance.name, alt.price_usd_h, best.price_usd_h
    return (f"{C.BOLD}Cheaper:{C.RESET} an int4 checkpoint of this model (AWQ/GPTQ) fits {what} at "
            f"{sp.money(price)} ({100 * (1 - price / cost):.0f}% less); run new-model on that checkpoint.")


# --------------------------------------------------------------------------- #
# The whole                                                                   #
# --------------------------------------------------------------------------- #

def print_summary(model, vram, opts: list[Option], best: Option | None, args: argparse.Namespace, price_src: str,
                  scaling: list[ScalingRecommendation] | None = None, prices=None) -> None:
    C = _palette(_should_use_colour(args))
    out = ["", sp.headline(model, args.quant)]
    if getattr(args, "_preset_applied", None):
        out.append(f"{C.DIM}--workload {args.workload}: {', '.join(args._preset_applied)}{C.RESET}")
    out.append("")
    if best is None:
        sp.print_lines(out + no_fit_lines(model, args, prices, C))
        return
    fleet = scaling if scaling and args.target_users is not None else None
    o = fleet[0].option if fleet else best
    kind = resolve_kind(pick_tier(args, best, scaling), args, scaling)
    name, path, body, _ = build_endpoint_yaml(kind, model, vram, best, args, scaling)
    shared = "\n  shared: true" in body
    out.append(pick_line(o, kind, args, fleet, price_src, C))
    if replicas_of(kind, args, fleet)[1] > 1:
        out += sp.detail("Cost", cost_text(o, kind, args, fleet, price_src), C)
    out += sp.detail("Speed", speed_text(o, vram, args, kind, fleet), C)
    out += sp.detail("Context", context_text(model, vram, o, args), C)
    out += sp.detail("Serving", serving_text(kind, model, o, args, fleet, shared), C)
    out += sp.detail("Weights", weights_text(vram, o, args, kind, shared, model), C)
    out += sp.warning_lines(warnings(model, vram, best, o, args, price_src, kind, fleet), C)
    table = other_fleets(fleet, args, C) if fleet else also_fits(opts, best, args, C)
    if table:
        out += [""] + table
    cheaper = cheaper_line(model, best, args, prices, fleet, C)
    if cheaper:
        out += [""] + [cheaper]
    out += [""] + sp.manifest_lines(path, body, C)
    out += ["", sp.deploy_line(_deploy_command(args, model.model_id), C)]
    sp.print_lines(out)


def no_fit_lines(model, args, prices, C: type) -> list[str]:
    """What is short, and the concrete ways to fit, briefly."""
    from .catalog import INSTANCES, region_offers
    from .multinode import MAX_NODES
    from .render import single_node_alternatives
    from .vram import estimate_vram
    need = estimate_vram(model, args.quant, args.kv_quant, args.seq, args.batch, 1,
                         avg_context_len=args.avg_context).total_gb
    offered = [i for i in INSTANCES if region_offers(i)]
    if not offered:
        return [f"{C.RED}✗{C.RESET} {args.region} offers none of the catalog's GPU instance types: "
                f"pick another region (--region)."]
    largest = max(offered, key=lambda i: i.total_vram_gb)
    out = [f"{C.RED}✗ Fits no node or group of up to {MAX_NODES} nodes{C.RESET}: it needs ~{need:,.0f} GiB of GPU "
           f"memory; the largest node, {largest.name}, has {largest.total_vram_gb:,} GiB."]
    shown = single_node_alternatives(model, args, prices)
    if not shown:
        out.append("  Point new-model at a smaller or an already-quantized checkpoint.")
        return out
    rows = [(flags, f"{o.instance.name} ({sp.gpus_text(o.instance, o.total_gpus)})", f"${o.price_usd_h:,.2f}",
             "" if ok else "needs an int4 checkpoint (AWQ/GPTQ)") for flags, o, _gb, ok in shown]
    out += sp.table(("Fits with", "on", "$/hr", ""), rows, {2}, C)
    deployable = next((flags for flags, _o, _gb, ok in shown if ok), None)
    if deployable:
        out += ["", f"{C.BOLD}Re-run:{C.RESET} {C.CYAN}./platformctl new-model {model.model_id} {deployable}{C.RESET}"]
    return out

