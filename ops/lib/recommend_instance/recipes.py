"""Model recipes: what a model family needs to be served by vLLM.

A built-in recipe is keyed by the `architectures` entry of a model's
config.json and records what the model's own serving guide says: the image (when no vLLM
release supports the architecture yet), the parsers, the flags it needs, and
the serving layout per GPU type. new-model applies it to the manifest.

Every recipe names its source and the date it was checked. Recipes follow the
vLLM version they were written for: when the platform's vLLM image moves,
re-check them (an image that ships the architecture makes `image` obsolete;
flags get renamed). Only add what a source states; a GPU type without a
documented layout is served with the recommender's own layout and a note.

The built-in recipes are the ones proven live on this platform (they carry the
fixes found there). Any other model gets its recipe from recipes.vllm.ai, read
when new-model runs (vllm_recipes.py); a model in neither has no recipe.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


# A model's own vLLM image is built for a newer CUDA than the GPU nodes' NVIDIA
# driver (Bottlerocket 1.70 ships 580.178, CUDA 13.0; the model-day images
# CUDA 13.2). Their kernels' PTX then cannot be compiled: "the provided PTX was
# compiled with an unsupported toolchain" (Ergo on B200, live 2026-12-03). Such
# images ship NVIDIA's forward compatibility libraries in /usr/local/cuda/compat
# (user-mode driver 595, CUDA 13.2); this path puts them first. Remove once the
# nodes' driver is 595 or newer: forward compatibility needs these libraries at
# least as new as the driver.
CUDA_COMPAT_LD_LIBRARY_PATH = "/usr/local/cuda/compat:/usr/local/nvidia/lib64:/usr/local/cuda/lib64:/usr/local/nvidia/lib"

_HF_MODEL_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z")


@dataclass(frozen=True)
class Layout:
    """Parallelism on one node (tensor parallel x data parallel = GPUs), with
    the flags and environment the recipe gives this GPU type."""

    tp: int
    dp: int = 1
    extra_args: tuple[str, ...] = ()
    env:        tuple[tuple[str, str], ...] = ()

    @property
    def gpus(self) -> int:
        return self.tp * self.dp

    @property
    def label(self) -> str:
        """TP4 × DP2, TP8, or 1 GPU."""
        parts = [f"TP{self.tp}"] if self.tp > 1 else []
        if self.dp > 1:
            parts.append(f"DP{self.dp}")
        return " × ".join(parts) or "1 GPU"


@dataclass(frozen=True)
class Disaggregated:
    """The recipe's prefill/decode pools for one GPU type (its pd_cluster
    rendering): the site gives each role its own vLLM arguments, environment
    and parallelism."""

    prefill: Layout
    decode: Layout
    prefill_expert_parallel: bool = False
    decode_expert_parallel: bool = False
    source: str = ""

    @property
    def expert_parallel(self) -> bool:
        return self.prefill_expert_parallel or self.decode_expert_parallel


@dataclass(frozen=True)
class MultiNodeRecipe:
    """A recipes.vllm.ai multi-node rendering the platform can run: TP within
    a node, pipeline parallel across nodes (multi_node_tp_pp)."""

    strategy:      str
    tp:            int = 0
    pp:            int = 0
    extra_args:    tuple[str, ...] = ()
    env:           tuple[tuple[str, str], ...] = ()
    expert_parallel: bool = False
    source:        str = ""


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
    # Flags for a GPU type the recipe documents no layout for (a layout's own
    # flags replace them).
    fallback_args:    tuple[str, ...] = ()
    layouts:          Mapping[str, Layout] = field(default_factory=dict)   # by catalog GPU label
    # Flags and environment for one GPU type (by catalog GPU label), on top of
    # the above and of its layout: recipes.vllm.ai's hardware_overrides.
    gpu_args:         Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    gpu_env:          Mapping[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    unsupported_gpus: tuple[str, ...] = ()       # Karpenter GPU names the recipe marks unsupported
    notes:            tuple[str, ...] = ()
    # The recipe's speculative decoding (a draft model): the flags, used only
    # where it pays (speculative.enabled), and the draft's weights (GiB) for
    # the GPU memory; 0: looked up on Hugging Face.
    speculative:      tuple[str, ...] = ()
    draft_gib:        float = 0.0
    spec_accepted:    float = 0.0     # tokens accepted per step, measured; 0: speculative.ACCEPTED_DEFAULT
    # The site's hardware of its recommended_command: its PD rendering is at
    # /strategies/pd_cluster.json (other hardware: /hw/<id>/strategies/...).
    default_hardware: str = ""
    # Disaggregated prefill/decode recipes, by catalog GPU label.
    disaggregated:    Mapping[str, Disaggregated] = field(default_factory=dict)
    # Multi-node strategies the site offers for this model (its
    # recommended_command.alternatives and presets). multi_node_tp_pp is the
    # one MultiNodeEndpoint runs (TP inside a node, PP across nodes).
    multi_node_strategies: tuple[str, ...] = ()
    # True for a platform-curated recipe (recipes.RECIPES) rather than one read
    # from the site; its multi-node coverage is only what the platform supports.
    platform_recipe: bool = False
    # The site's hardware ids the recipe documents (meta.hardware, not
    # "unsupported"), to say where a multi-node rendering exists.
    documented_hardware: tuple[str, ...] = ()
    # The hardware ids the site renders this recipe for (recommended_command.
    # by_hardware); each has /hw/<id>.json listing its strategies.
    rendered_hardware: tuple[str, ...] = ()


_ERGO = Recipe(
    architecture="ErgoForCausalLM",
    platform_recipe=True,
    source="https://recipes.vllm.ai/Amazon-FMR/Ergo",
    checked="2026-12-03",
    # "Use the dedicated Ergo image vllm/vllm-openai:amazon-fmr-ergo until Ergo
    # support is in a vLLM release." Multi-arch: x86_64 (B300, H200).
    image="vllm/vllm-openai:amazon-fmr-ergo",
    expert_parallel=True,
    tool_call_parser="ergo",
    reasoning_parser="ergo",
    extra_args=("--tool-strict-level", "function"),
    # On a GPU the guide does not cover, the MoE kernel must still be one Ergo's
    # routing accepts (DeepGEMM, Marlin or Triton experts; vLLM's own choice on
    # H200 was rejected, 2026-12-03). vLLM's MXFP4 Marlin runs from compute
    # capability 7.5 (is_fp4_marlin_supported), so on L4, L40S, A10G and newer.
    fallback_args=("--moe-backend", "marlin"),
    # The image's kernels are built with CUDA 13.2: on B200 (driver 580) the MXFP4
    # Marlin repack failed at the end of the weight load until the image's
    # forward compatibility libraries came first (see CUDA_COMPAT_LD_LIBRARY_PATH).
    extra_env=(("LD_LIBRARY_PATH", CUDA_COMPAT_LD_LIBRARY_PATH),),
    # The presets h200_dep2_tp4 and b300_tp8, as the recipe page lists them
    # (args, env; checked 2026-12-03). Not taken: the H200 preset's
    # --data-parallel-size-local / --data-parallel-multi-port-external-lb, which
    # serve one API server per DP rank behind vllm-router (see notes).
    layouts=MappingProxyType({
        # "attention TP4 and DP2, routed experts EP8 on Marlin". Without
        # --moe-backend marlin vLLM picks an MXFP4 MoE kernel Ergo's routing
        # rejects ("needs DeepGEMM, Marlin or Triton experts", live 2026-12-03).
        "H200 141GB": Layout(
            tp=4, dp=2,
            extra_args=("--moe-backend", "marlin", "--all2all-backend", "allgather_reducescatter",
                        "--attention-backend", "FLASHINFER", "--max-num-seqs", "32"),
            env=(("VLLM_USE_RUST_FRONTEND", "1"), ("VLLM_ENGINE_READY_TIMEOUT_S", "1800"),
                 ("NCCL_CUMEM_ENABLE", "1"), ("VLLM_ALLREDUCE_USE_SYMM_MEM", "0"))),
        # "attention TP8 and the routed experts EP8" on DeepGEMM MegaMoE.
        "B300 288GB": Layout(
            tp=8,
            extra_args=("--moe-backend", "deep_gemm_mega_moe", "--attention-backend", "FLASHINFER",
                        "--kv-cache-dtype", "fp8", "--kv-cache-dtype-skip-layers", "sliding_window",
                        "--enable-batch-sharded-sampling", "--max-num-seqs", "64",
                        "--max-num-batched-tokens", "8192"),
            env=(("VLLM_USE_RUST_FRONTEND", "1"), ("VLLM_ENGINE_READY_TIMEOUT_S", "1800"),
                 ("VLLM_ERGO_SP_FUSED_ALL_GATHER_MIN_ROWS", "2048"), ("VLLM_ENABLE_GEMM_RS", "1"),
                 ("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True"))),
    }),
    notes=(
        "On H200 the guide runs one API server per data-parallel rank behind vllm-router; "
        "here vLLM balances its data-parallel ranks itself behind one endpoint.",
    ),
    # "DSpark speculative decoding with the released draft Amazon-FMR/Ergo-dspark:
    # 8 draft tokens per step ... The draft's sliding-window KV gets its own
    # block pool (--draft-kv-pool)." In every preset, H200 included. Measured on
    # 8 x H200, no other traffic: 122.7 tok/s for one user against 56.6 (2026-12-06). The draft:
    # 3.24B parameters, one 6.5 GB safetensors file.
    speculative=("--speculative-config",
                 '{"method":"dspark","model":"Amazon-FMR/Ergo-dspark","num_speculative_tokens":8,'
                 '"attention_backend":"FLASH_ATTN","draft_sample_method":"probabilistic",'
                 '"rejection_sample_method":"block"}',
                 "--draft-kv-pool"),
    draft_gib=6.5e9 / 2**30,
    spec_accepted=1.93,      # of 8 drafted, 8 x H200 and 8 x B300, generic prompts (vLLM's spec_decode counters)
)

# The vLLM flags the recipe's endpoint fields turn into.
EXPERT_PARALLEL_FLAG = "--enable-expert-parallel"
REASONING_PARSER_FLAG = "--reasoning-parser"

RECIPES: Mapping[str, Recipe] = MappingProxyType({r.architecture: r for r in (_ERGO,)})


def recipe_for(architecture: str, model_id: str = "") -> Recipe | None:
    """The built-in recipe for the architecture, else the model's recipe on
    recipes.vllm.ai (read once per model; None when it has none or the site
    cannot be reached, see vllm_recipes.lookup_note)."""
    built_in = RECIPES.get(architecture)
    if built_in is not None or not _HF_MODEL_ID.match(model_id or ""):
        return built_in
    from . import vllm_recipes
    return vllm_recipes.lookup(model_id, architecture)


def layout_for(recipe: Recipe, gpu: str, total_gpus: int, tp_pin: int | None = None) -> Layout | None:
    """The recipe's layout for `gpu` on `total_gpus` of them, when it agrees
    with an explicit --tp (an explicit flag wins over the recipe). The
    recipe's engine (TP x DP) fills the node with as many data-parallel copies
    as fit exactly: the site renders TP2 for a 70B model on H100, and EC2 sells
    H100s by 8 (TP2 x DP4)."""
    from dataclasses import replace
    layout = recipe.layouts.get(gpu)
    if layout is None or total_gpus % layout.gpus:
        return None
    if tp_pin is not None and layout.tp != tp_pin:
        return None
    return layout if layout.gpus == total_gpus else replace(layout, dp=layout.dp * (total_gpus // layout.gpus))


def gpu_name(catalog_gpu: str) -> str:
    """Karpenter's karpenter.k8s.aws/instance-gpu-name for a catalog GPU label:
    EC2's GPU name, lower case ("H200 141GB" -> "h200", "B300 288GB" -> "b300")."""
    return catalog_gpu.split()[0].lower()


def documented_gpus(recipe: "Recipe | None") -> tuple[str, ...]:
    """The GPU types (Karpenter names) the recipe documents a layout for."""
    return tuple(sorted({gpu_name(g) for g in recipe.layouts})) if recipe else ()


def restrict_to_documented(recipe: "Recipe | None", options: list, gpu_of) -> tuple[list, tuple[str, ...], str]:
    """(options, the recipe's GPU types for the manifest's gpuNames, a note).

    Never a GPU type the recipe marks unsupported (unless every one that fits
    is). A model that needs the recipe's own vLLM image (a model-day build
    the platform's release cannot load) runs only on the GPU types its recipe
    documents: its kernels were built and tested for them. Any other model
    keeps every type that fits, cheapest first: the recipe's layout applies
    where the pick's GPU type has one, and the output says when it has none.
    When no documented type fits or is offered, every fitting type stays and
    the note says so."""
    if recipe is not None and recipe.unsupported_gpus and options:
        supported = [o for o in options if gpu_name(gpu_of(o)) not in recipe.unsupported_gpus]
        if not supported:
            return options, (), (f"the model's recipe marks every GPU type that fits here unsupported "
                                 f"({', '.join(recipe.unsupported_gpus)}): untested for this model.")
        options = supported
    names = documented_gpus(recipe)
    if not names or not options:
        return options, (), ""
    if not recipe.image:
        return options, names, ""
    kept = [o for o in options if gpu_name(gpu_of(o)) in names]
    if kept:
        return kept, names, ""
    return options, (), (f"none of the GPU types the model's recipe documents ({', '.join(names)}) fits here or "
                         f"is offered in this region: any type that fits is used, untested for this model.")


def flag_names(argv: list[str]) -> set[str]:
    """The vLLM flags named in raw arguments: `--a=1` and `--a 1` both name --a."""
    return {a.split("=", 1)[0] for a in argv if a.startswith("--")}


def _flag_groups(tokens: tuple[str, ...]) -> list[tuple[str, ...]]:
    """("--a", "1", "--switch", "--b", "x") -> [("--a", "1"), ("--switch",), ("--b", "x")]."""
    groups: list[list[str]] = []
    for tok in tokens:
        if tok.startswith("--") or not groups:
            groups.append([tok])
        else:
            groups[-1].append(tok)
    return [tuple(g) for g in groups]


def layout_extra_args(layout: Layout | None, user_flags: set[str]) -> list[str]:
    """A role's own flags (a disaggregated pool's layout), without the ones
    the user or the platform already sets."""
    if layout is None:
        return []
    return [t for flag, g in {g[0]: g for g in _flag_groups(layout.extra_args)}.items()
            if flag not in user_flags for t in g]


def recipe_extra_args(recipe: Recipe | None, user_flags: set[str], layout: Layout | None = None,
                      gpu: str = "") -> list[str]:
    """The recipe's raw flags, its layout's and its GPU type's, that the user
    does not pass. A flag given again later (the GPU type's) replaces the earlier
    value in place."""
    if recipe is None:
        return []
    tokens = (recipe.extra_args + (layout.extra_args if layout else recipe.fallback_args)
              + tuple(recipe.gpu_args.get(gpu, ())))
    return [t for flag, g in {g[0]: g for g in _flag_groups(tokens)}.items()
            if flag not in user_flags for t in g]


def recipe_env(recipe: Recipe | None, layout: Layout | None = None, gpu: str = "") -> tuple[tuple[str, str], ...]:
    """The recipe's environment, then its layout's, then its GPU type's (the
    later value wins)."""
    if recipe is None:
        return ()
    env = {**dict(recipe.extra_env), **(dict(layout.env) if layout else {}), **dict(recipe.gpu_env.get(gpu, ()))}
    return tuple(env.items())
