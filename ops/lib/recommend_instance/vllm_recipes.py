"""A model's recipe from recipes.vllm.ai, for a model with no built-in recipe.

recipes.vllm.ai publishes every recipe it renders as JSON at
https://recipes.vllm.ai/<org>/<repo>.json (format: the site's SCHEMA.md and
https://recipes.vllm.ai/recipe.schema.json). From it new-model takes what the
model's guide states and the platform can apply:

- the image (`model.docker_image`, the NVIDIA one) when vLLM releases do not
  serve the model yet;
- the tool-call and reasoning parsers (`features.tool_calling`, `.reasoning`);
- the flags and environment always needed (`model.base_args`, `.base_env`, the
  Rust front end when it is the recipe's default);
- per EC2 GPU type: a single-node layout from `presets` (TP x DP, its flags and
  environment) and the flags of `hardware_overrides` (by GPU, else by GPU
  generation);
- the GPU types the recipe marks unsupported.

- speculative decoding (a draft model), kept apart: new-model uses it only
  where it pays, and counts the draft in the GPU memory (speculative.py).

Left out, with a note: opt-in features, multi-node presets, and the flags the
platform sets itself (model length, parallelism, parsers, ports).

The site is read once per model and new-model run, with a short timeout. A
model without a recipe there, or a site that cannot be reached, simply has no
recipe: new-model goes on as before and says so.

The site is external data. Every value that reaches the manifest is checked
here (an image reference, parser names, flag names, environment names, no
control characters); a recipe with anything else is not used at all. A
recipe's image replaces the platform's tested image only when the platform's
vLLM release cannot load the model (vllm_support).
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import replace
from types import MappingProxyType

from .catalog import INSTANCES
from .model import _SSL_CONTEXT   # the CA bundle that works for Hugging Face here
from . import speculative
from .paths import is_valid_image_ref
from .recipes import CUDA_COMPAT_LD_LIBRARY_PATH, Layout, Recipe, _flag_groups, gpu_name

SITE = "https://recipes.vllm.ai"
TIMEOUT_S = 10
MAX_BYTES = 4 * 1024 * 1024

# recipes.vllm.ai hardware ids of GPUs that EC2 offers -> catalog GPU labels.
HARDWARE_GPU = MappingProxyType({
    "h100": "H100 80GB", "h200": "H200 141GB", "b200": "B200 180GB", "b300": "B300 288GB",
    "l40s": "L40S", "rtx_pro_6000": "RTX PRO 6000",
})
# A catalog GPU label -> its generation, the recipe format's generation keys
# (hopper, blackwell, ada, ampere): the catalog's arch_family.
GPU_GENERATION = MappingProxyType({i.gpu: (i.arch_family or "").lower() for i in INSTANCES})

# Flags the platform sets from its own fields: a recipe's value would clash.
PLATFORM_FLAGS = frozenset({
    "--max-model-len", "--tensor-parallel-size", "-tp", "--pipeline-parallel-size", "-pp",
    "--data-parallel-size", "-dp", "--enable-expert-parallel", "--gpu-memory-utilization",
    "--tool-call-parser", "--enable-auto-tool-choice", "--reasoning-parser",
    "--served-model-name", "--host", "--port", "--model", "--download-dir", "--load-format",
    "--model-loader-extra-config",
})
# The data-parallel deployment flags (one API server per rank behind a router):
# the platform runs one endpoint that balances its ranks itself.
_DP_DEPLOYMENT_PREFIX = "--data-parallel-"
_EXPERT_PARALLEL_STRATEGIES = ("_tep", "_dep")
_SPECULATIVE = "--speculative-config"
# vLLM's short forms, written out so the platform's flags are recognised.
_SHORT_FLAGS = MappingProxyType({"-tp": "--tensor-parallel-size", "-dp": "--data-parallel-size",
                                 "-pp": "--pipeline-parallel-size"})
_FLAG_NAME = re.compile(r"\A--[a-z0-9][a-z0-9_.-]*\Z")
_PARSER_NAME = re.compile(r"\A[A-Za-z0-9_.-]+\Z")
_ENV_NAME = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_MOVING_TAGS = ("nightly", "latest")


class RecipeUnavailable(Exception):
    """recipes.vllm.ai could not be read (network, timeout, a bad response)."""


_CACHE: dict[str, tuple[Recipe | None, str]] = {}


def clear_cache() -> None:
    _CACHE.clear()


def _fetch(url: str) -> dict | None:
    """The JSON at `url`; None when the site has no such recipe (404)."""
    req = urllib.request.Request(url, headers={"User-Agent": "ai-platform-new-model", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=_SSL_CONTEXT) as resp:
            body = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RecipeUnavailable(f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise RecipeUnavailable(str(getattr(e, "reason", e))) from e
    if len(body) > MAX_BYTES:
        raise RecipeUnavailable("response too large")
    try:
        doc = json.loads(body)
    except ValueError:
        return None          # an HTML page: the site serves no recipe under that path
    return doc if isinstance(doc, dict) else None


def lookup(model_id: str, architecture: str = "") -> Recipe | None:
    """The model's recipe on recipes.vllm.ai, read once per model."""
    if model_id not in _CACHE:
        _CACHE[model_id] = _read(model_id, architecture)
    return _CACHE[model_id][0]


def lookup_note(model_id: str) -> str:
    """Why lookup() found no recipe, when that is worth saying ("" otherwise)."""
    return _CACHE.get(model_id, (None, ""))[1]


def _read(model_id: str, architecture: str) -> tuple[Recipe | None, str]:
    try:
        doc = _fetch(f"{SITE}/{model_id}.json")
    except RecipeUnavailable as e:
        return None, f"could not reach recipes.vllm.ai ({e}): no recipe applied"
    if doc is None:
        return None, ""
    try:
        recipe = from_json(doc, model_id, architecture)
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        return None, f"could not read the recipe for {model_id} on recipes.vllm.ai ({e}): no recipe applied"
    return _image_only_if_needed(recipe, architecture), ""


def _image_only_if_needed(recipe: Recipe, architecture: str) -> Recipe:
    """The recipe's image only for a model the platform's vLLM release cannot
    load: a model it serves keeps the platform's tested image."""
    if not recipe.image:
        return recipe
    from . import vllm_support
    tag = vllm_support.platform_vllm_tag()
    served = vllm_support.supported_architectures(tag) if tag else None
    notes = list(recipe.notes)
    if served is not None and architecture in served:
        env = tuple((k, v) for k, v in recipe.extra_env
                    if not (k == "LD_LIBRARY_PATH" and v == CUDA_COMPAT_LD_LIBRARY_PATH))
        notes.append(f"The recipe's image {recipe.image} is not needed: vLLM {tag} serves {architecture}, "
                     "so the platform's image is used.")
        return replace(recipe, image="", extra_env=env, notes=tuple(notes))
    if served is None:
        notes.append(f"The recipe's image {recipe.image} is used: whether vLLM {tag or '(unknown)'} serves "
                     f"{architecture} could not be checked.")
    tag_part = recipe.image.split("@", 1)[0].rsplit("/", 1)[-1]
    image_tag = tag_part.split(":", 1)[1] if ":" in tag_part else "latest"
    if "@sha256:" not in recipe.image and (image_tag in _MOVING_TAGS or image_tag.endswith("-nightly")):
        notes.append(f"{recipe.image} is a moving tag: each restart may pull another build. Pin a digest with "
                     "--vllm-image to keep one.")
    return replace(recipe, notes=tuple(notes))


# --------------------------------------------------------------------------- #

def _strs(value, what: str) -> tuple[str, ...]:
    """Raw vLLM arguments, checked and normalised: `--a=1` -> `--a 1`, `-tp` ->
    `--tensor-parallel-size`."""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{what} is not a list of strings")
    out: list[str] = []
    for tok in value:
        if _CONTROL.search(tok):
            raise ValueError(f"{what}: a control character in {tok!r}")
        if tok.startswith("--") and "=" in tok:
            name, val = tok.split("=", 1)
            out += [name, val]
        else:
            out.append(_SHORT_FLAGS.get(tok, tok))
    for g in _flag_groups(tuple(out)):
        if g[0].startswith("-") and not _FLAG_NAME.match(g[0]):
            raise ValueError(f"{what}: not a vLLM flag name: {g[0]!r}")
    return tuple(out)


def _env(value, what: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{what} is not a mapping")
    env = {}
    for k, v in value.items():
        if not isinstance(k, str) or not _ENV_NAME.match(k):
            raise ValueError(f"{what}: not an environment variable name: {k!r}")
        if not isinstance(v, (str, int, float, bool)) or _CONTROL.search(str(v)):
            raise ValueError(f"{what}.{k}: not a plain value")
        env[k] = str(v)
    return env


def _parser(name: str, what: str) -> str:
    if name and not _PARSER_NAME.match(name):
        raise ValueError(f"{what}: not a parser name: {name!r}")
    return name


def _keep(args: tuple[str, ...]) -> tuple[str, ...]:
    """Raw flags without the ones the platform sets itself."""
    return tuple(t for g in _flag_groups(args)
                 if g[0] not in PLATFORM_FLAGS and not g[0].startswith(_DP_DEPLOYMENT_PREFIX) for t in g)


def _json_args(value) -> tuple[str, ...]:
    if not value:
        return ()
    if not isinstance(value, dict):
        raise ValueError("json_args is not a mapping")
    flags = tuple(str(f) for f in value)
    _strs(list(flags), "json_args")                      # flag names only
    return tuple(t for flag, obj in value.items() for t in (str(flag), json.dumps(obj, separators=(",", ":"))))


def _flag_value(args: tuple[str, ...], *flags: str) -> str:
    for g in _flag_groups(args):
        if g[0] in flags and len(g) > 1:
            return g[1]
    return ""


def _image(model: dict) -> str:
    img = model.get("docker_image")
    ref = img if isinstance(img, str) else str(img.get("nvidia") or "") if isinstance(img, dict) else ""
    if ref and not is_valid_image_ref(ref):
        raise ValueError(f"docker_image is not a valid image reference: {ref!r}")
    return ref


def _features(doc: dict) -> tuple[str, str, tuple[str, ...], list[str], tuple[str, ...]]:
    """(tool-call parser, reasoning parser, other default-on flags, notes,
    speculative decoding flags)."""
    features = doc.get("features") or {}
    opt_in = set(doc.get("opt_in_features") or ())
    tool = reasoning = ""
    extra: tuple[str, ...] = ()
    spec: tuple[str, ...] = ()
    notes: list[str] = []
    for name, feat in features.items():
        args = _strs((feat or {}).get("args"), f"features.{name}.args")
        if name == "tool_calling":
            tool = _parser(_flag_value(args, "--tool-call-parser"), "tool-call parser")
            extra += _keep(args)
        elif name == "reasoning":
            reasoning = _parser(_flag_value(args, "--reasoning-parser"), "reasoning parser")
            extra += _keep(args)
        elif _SPECULATIVE in args:
            spec = speculative.checked(args)
        elif name not in opt_in:
            extra += _keep(args)
    return tool, reasoning, extra, notes, spec


def _variant(doc: dict, model_id: str, page_id: str) -> dict:
    for v in (doc.get("variants") or {}).values():
        if isinstance(v, dict) and (v.get("model_id") or page_id) == model_id:
            return v
    return {}


def _layouts(doc: dict) -> dict[str, Layout]:
    """One single-node layout per EC2 GPU type: its default preset, else its first."""
    chosen: dict[str, dict] = {}
    for preset in (doc.get("presets") or {}).values():
        gpu = HARDWARE_GPU.get(str((preset or {}).get("hardware", "")))
        if gpu is None or str(preset.get("strategy", "")).startswith("multi_node"):
            continue
        if gpu not in chosen or (preset.get("default") and not chosen[gpu].get("default")):
            chosen[gpu] = preset
    layouts = {}
    for gpu, preset in chosen.items():
        args = _strs(preset.get("args"), "preset args")
        tp = _flag_value(args, "--tensor-parallel-size")
        if not tp.isdigit():
            continue
        dp = _flag_value(args, "--data-parallel-size")
        layouts[gpu] = Layout(tp=int(tp), dp=int(dp) if dp.isdigit() else 1,
                              extra_args=_keep(args) + _json_args(preset.get("json_args")),
                              env=tuple(_env(preset.get("env"), "preset env").items()))
    return layouts


def _overrides(doc: dict) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[tuple[str, str], ...]]]:
    """hardware_overrides per catalog GPU label: nvidia < generation < the GPU's own id."""
    overrides = doc.get("hardware_overrides") or {}
    by_gpu = {v: k for k, v in HARDWARE_GPU.items()}
    args_out: dict[str, tuple[str, ...]] = {}
    env_out: dict[str, tuple[tuple[str, str], ...]] = {}
    for gpu, generation in GPU_GENERATION.items():
        merged: dict[str, tuple[str, ...]] = {}
        env: dict[str, str] = {}
        for key in ("nvidia", generation, by_gpu.get(gpu, "")):
            o = overrides.get(key) if key else None
            if not isinstance(o, dict):
                continue
            for g in _flag_groups(_keep(_strs(o.get("extra_args"), f"hardware_overrides.{key}"))):
                merged[g[0]] = g
            env.update(_env(o.get("extra_env"), f"hardware_overrides.{key}.extra_env"))
        if merged:
            args_out[gpu] = tuple(t for g in merged.values() for t in g)
        if env:
            env_out[gpu] = tuple(env.items())
    return args_out, env_out


def from_json(doc: dict, model_id: str, architecture: str = "") -> Recipe:
    """The platform's Recipe for a recipes.vllm.ai recipe document."""
    meta, model = doc.get("meta") or {}, doc["model"]
    if not isinstance(model, dict) or not isinstance(meta, dict):
        raise ValueError("model/meta is not a mapping")
    page_id = str(doc.get("hf_id") or model.get("model_id") or model_id)
    image = _image(model)
    tool, reasoning, feature_args, notes, spec = _features(doc)
    variant = _variant(doc, model_id, page_id)

    env = _env(model.get("base_env"), "model.base_env")
    if model.get("default_frontend") == "rust" and model.get("rust_frontend") != "unsupported":
        env.setdefault("VLLM_USE_RUST_FRONTEND", "1")
    env.update(_env(variant.get("extra_env"), "variant extra_env"))
    if image:
        env.setdefault("LD_LIBRARY_PATH", CUDA_COMPAT_LD_LIBRARY_PATH)   # a recipe's own path wins

    strategies = [str((doc.get("recommended_command") or {}).get("strategy", ""))]
    strategies += [str(p.get("strategy", "")) for p in (doc.get("presets") or {}).values()
                   if isinstance(p, dict) and p.get("hardware") in HARDWARE_GPU]
    hardware = meta.get("hardware") or {}
    gpu_args, gpu_env = _overrides(doc)
    if any(p.get("hardware") not in HARDWARE_GPU or str(p.get("strategy", "")).startswith("multi_node")
           for p in (doc.get("presets") or {}).values() if isinstance(p, dict)):
        notes.append("Presets for GPUs EC2 does not offer, or for several nodes, are not used.")
    return Recipe(
        architecture=architecture or page_id,
        source=f"{SITE}/{page_id}",
        checked=str(meta.get("date_updated") or meta.get("date_added") or ""),
        image=image,
        expert_parallel=any(s.endswith(_EXPERT_PARALLEL_STRATEGIES) for s in strategies),
        tool_call_parser=tool,
        reasoning_parser=reasoning,
        speculative=spec,
        extra_args=_keep(_strs(model.get("base_args"), "model.base_args")) + feature_args
                   + _keep(_strs(variant.get("extra_args"), "variant extra_args")),
        extra_env=tuple(env.items()),
        layouts=MappingProxyType(_layouts(doc)),
        gpu_args=MappingProxyType(gpu_args),
        gpu_env=MappingProxyType(gpu_env),
        unsupported_gpus=tuple(sorted(gpu_name(HARDWARE_GPU[h]) for h, s in hardware.items()
                                      if s == "unsupported" and h in HARDWARE_GPU)),
        notes=tuple(notes),
    )

