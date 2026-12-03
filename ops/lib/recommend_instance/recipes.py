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
    extra_env:        tuple[tuple[str, str], ...] = ()          # the vLLM container's environment (extraEnv)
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
    # The image's vLLM kernels are built with CUDA 13.2. On a node whose NVIDIA
    # driver is older (Bottlerocket 1.70 ships 580.178, CUDA 13.0, for B200),
    # their PTX cannot be compiled: "the provided PTX was compiled with an
    # unsupported toolchain", in the MXFP4 Marlin repack, at the end of the
    # weight load (live on 2026-12-03). The image ships NVIDIA's forward
    # compatibility libraries (user-mode driver 595.58.03, CUDA 13.2, with its
    # PTX JIT compiler) in /usr/local/cuda/compat; cuInit succeeds with them on
    # that node. Put them first. Remove once the nodes' driver is 595 or newer:
    # forward compatibility needs these libraries at least as new as the driver.
    extra_env=(("LD_LIBRARY_PATH", "/usr/local/cuda/compat:/usr/local/nvidia/lib64:/usr/local/cuda/lib64:"
                                   "/usr/local/nvidia/lib"),),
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

# The vLLM flags the recipe's endpoint fields turn into.
EXPERT_PARALLEL_FLAG = "--enable-expert-parallel"
REASONING_PARSER_FLAG = "--reasoning-parser"

RECIPES: Mapping[str, Recipe] = MappingProxyType({r.architecture: r for r in (_ERGO,)})


def recipe_for(architecture: str) -> Recipe | None:
    return RECIPES.get(architecture)


def layout_for(recipe: Recipe, gpu: str, total_gpus: int, tp_pin: int | None = None) -> Layout | None:
    """The recipe's layout for `gpu`, when it fills exactly `total_gpus` and
    agrees with an explicit --tp (an explicit flag wins over the recipe)."""
    layout = recipe.layouts.get(gpu)
    if layout is None or layout.tp * layout.dp != total_gpus:
        return None
    if tp_pin is not None and layout.tp != tp_pin:
        return None
    return layout


def flag_names(argv: list[str]) -> set[str]:
    """The vLLM flags named in raw arguments: `--a=1` and `--a 1` both name --a."""
    return {a.split("=", 1)[0] for a in argv if a.startswith("--")}


def recipe_extra_args(recipe: Recipe | None, user_flags: set[str]) -> list[str]:
    """The recipe's raw flags (flag, value pairs) the user does not pass."""
    if recipe is None:
        return []
    pairs = zip(recipe.extra_args[0::2], recipe.extra_args[1::2])
    return [tok for flag, value in pairs if flag not in user_flags for tok in (flag, value)]
