"""Speculative decoding from a model's recipe: when to use it, what it costs.

A recipe can document a draft model (`--speculative-config`): the draft
proposes several tokens, the model checks them in one step and keeps the ones
it would have produced, so the output does not change. It pays most while the
GPUs have compute to spare, with few requests running. Measured on Ergo with
its DSpark draft, 8 x H200, 12 cores, no other traffic, per user (Stockholm,
2026-12-06):

    users        1      8     32     64
    without   56.6   49.4   35.9   28.6
    with     122.7   75.9   45.4   31.7

A gain at every load measured, shrinking as the batch fills the GPUs. So it
is used up to SPECULATIVE_MAX_USERS, the measured range, unless --speculative
says otherwise; the draft's weights count in the GPU memory. The speed it
gives comes from the model's own step (throughput.with_speculative): each step
checks the drafted tokens, which costs experts and compute that grow with the
batch, and yields 1 + the tokens accepted. Only the acceptance is the draft's
own, and it is a recipe's measured value or ACCEPTED_DEFAULT.
"""
from __future__ import annotations

import dataclasses
import json
import re

SPECULATIVE_FLAG = "--speculative-config"
# The measured range (still +11% at 64 users); beyond it, not measured.
SPECULATIVE_MAX_USERS = 64
# Tokens accepted per step when a recipe states none: Ergo's DSpark accepted
# 1.95 of its 8 drafted tokens on generic prompts (2026-12-06). Capped at the
# drafted tokens. An assumption for other drafts until measured.
ACCEPTED_DEFAULT = 1.95
MODES = ("auto", "on", "off")
_HF_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
_WORD = re.compile(r"\A[A-Za-z0-9_.-]+\Z")


def drafted_tokens(args: tuple[str, ...]) -> int:
    """Tokens the draft proposes per step (num_speculative_tokens; 1 if unset)."""
    conf = json.loads(args[args.index(SPECULATIVE_FLAG) + 1])
    n = conf.get("num_speculative_tokens", 1)
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 1


def accepted(recipe) -> float:
    """Tokens accepted per step: the recipe's measured value, else the default,
    never more than are drafted."""
    drafted = drafted_tokens(recipe.speculative)
    return min(drafted, getattr(recipe, "spec_accepted", 0.0) or ACCEPTED_DEFAULT)


def enabled(recipe, mode: str, users: int) -> bool:
    """Whether the manifest gets the recipe's speculative decoding."""
    if recipe is None or not getattr(recipe, "speculative", ()) or mode == "off":
        return False
    return mode == "on" or max(1, users) <= SPECULATIVE_MAX_USERS


def draft_model(args: tuple[str, ...]) -> str:
    """The draft model's Hugging Face id in a checked speculative config; ""
    for a method without one (MTP: the model's own extra layers, already in its
    checkpoint and its sizing)."""
    return json.loads(args[args.index(SPECULATIVE_FLAG) + 1]).get("model", "")


def checked(args: tuple[str, ...]) -> tuple[str, ...]:
    """A recipe's speculative flags, refused (ValueError) unless the config is
    a JSON object with a method, a Hugging Face id if it names a model, and
    plain words, numbers or booleans: the site is external data."""
    if SPECULATIVE_FLAG not in args or args.index(SPECULATIVE_FLAG) + 1 >= len(args):
        raise ValueError("speculative decoding without a config")
    try:
        conf = json.loads(args[args.index(SPECULATIVE_FLAG) + 1])
    except json.JSONDecodeError as e:
        raise ValueError(f"speculative config is not JSON: {e}") from None
    if not isinstance(conf, dict) or not isinstance(conf.get("method"), str):
        raise ValueError("speculative config has no method")
    if "model" in conf and not (isinstance(conf["model"], str) and _HF_ID.match(conf["model"])):
        raise ValueError(f"speculative config: not a Hugging Face model id: {conf.get('model')!r}")
    for k, v in conf.items():
        if not _WORD.match(str(k)) or not (isinstance(v, (int, float, bool))
                                           or isinstance(v, str) and (_WORD.match(v) or _HF_ID.match(v))):
            raise ValueError(f"speculative config: unexpected value for {k!r}")
    return args


def with_draft(vram, draft_gib: float):
    """The GPU memory estimate with the draft's weights (GiB) added."""
    return dataclasses.replace(vram, overhead_gb=vram.overhead_gb + max(0.0, draft_gib))


def note(mode: str, users: int, on: bool, recipe=None) -> str:
    """What new-model says about the recipe's speculative decoding."""
    if on:
        drafted, acc = drafted_tokens(recipe.speculative), accepted(recipe)
        source = "measured" if getattr(recipe, "spec_accepted", 0.0) else "assumed, as measured on Ergo's draft"
        return (f"speculative decoding from the recipe: {drafted} drafted tokens per step, ~{acc:.2f} accepted "
                f"({source}); the speed above includes it, and the output does not change. A separate draft "
                f"model is downloaded from Hugging Face when the model starts.")
    if mode == "off":
        return "speculative decoding from the recipe: off (--speculative off)."
    return (f"speculative decoding from the recipe: off at {users:,} users, beyond the "
            f"{SPECULATIVE_MAX_USERS} it was measured up to; --speculative on to use it.")
