"""Model recipes: what a model family needs to be served by vLLM.

A recipe is keyed by the `architectures` entry of a model's config.json and
records what the model's own serving guide says: the image (when no vLLM
release supports the architecture yet), the parsers, the flags it needs, and
the serving layout per GPU type. new-model applies it to the manifest.

Every recipe names its source and the date it was checked. Recipes follow the
vLLM version they were written for: when the platform's vLLM image moves,
re-check them (an image that ships the architecture makes `image` obsolete;
flags get renamed). Only add what a source states; a GPU type without a
documented layout is served with the recommender's own layout and a note.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class Layout:
    """Parallelism on one node: tensor parallel x data parallel = GPUs."""

    tp: int
    dp: int = 1


@dataclass(frozen=True)
class Recipe:
    architecture:     str
    source:           str
    checked:          str                        # YYYY-MM-DD
    image:            str = ""                   # "" = the platform's vLLM image
    expert_parallel:  bool = False
    tool_call_parser: str = ""
    reasoning_parser: str = ""
    extra_args:       tuple[str, ...] = ()
    layouts:          Mapping[str, Layout] = field(default_factory=dict)   # by catalog GPU label
    notes:            tuple[str, ...] = ()


_ERGO = Recipe(
    architecture="ErgoForCausalLM",
    source="https://recipes.vllm.ai/Amazon-FMR/Ergo",
    checked="2026-12-03",
    # "Use the dedicated Ergo image vllm/vllm-openai:amazon-fmr-ergo until Ergo
    # support is in a vLLM release." Multi-arch: x86_64 (B300, H200).
    image="vllm/vllm-openai:amazon-fmr-ergo",
    expert_parallel=True,
    tool_call_parser="ergo",
    reasoning_parser="ergo",
    extra_args=("--tool-strict-level", "function"),
    layouts=MappingProxyType({
        "H200 141GB": Layout(tp=4, dp=2),    # "attention TP4 and DP2, routed experts EP8 on Marlin"
        "B300 288GB": Layout(tp=8),          # "attention TP8 and the routed experts EP8"
    }),
    notes=(
        "On H200 the guide runs one API server per data-parallel rank behind vllm-router; "
        "here vLLM balances its data-parallel ranks itself behind one endpoint.",
        "The guide's DSpark speculative decoding (a separate draft model) is not enabled.",
    ),
)

RECIPES: Mapping[str, Recipe] = MappingProxyType({r.architecture: r for r in (_ERGO,)})


def recipe_for(architecture: str) -> Recipe | None:
    return RECIPES.get(architecture)


def layout_for(recipe: Recipe, gpu: str, total_gpus: int) -> Layout | None:
    """The recipe's layout for `gpu`, when it fills exactly `total_gpus`."""
    layout = recipe.layouts.get(gpu)
    if layout is None or layout.tp * layout.dp != total_gpus:
        return None
    return layout
