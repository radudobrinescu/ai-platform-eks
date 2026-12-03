"""new-model --tier neuron: a NeuronEndpoint for a model vLLM serves on Trainium.

On GPUs vLLM loads almost any Hugging Face model, so new-model sizes it. On
Trainium the vLLM Neuron plugin (github.com/vllm-project/vllm-neuron) serves
only the architectures it implements, so new-model does not size: it looks the
checkpoint up in RECIPES, the plugin's validated checkpoints with the
single-instance layout its tutorials document, and refuses any other.

Where Karpenter can launch it:
- trn2.48xlarge: yes. In the US sold through Capacity Blocks.
- trn3.48xlarge: not yet. Karpenter (up to v1.15.3) counts a node's
  aws.amazon.com/neuron from EC2's NeuronInfo, and EC2 describes trn3 under
  GpuInfo (manufacturer Annapurna), so a NeuronEndpoint pod would stay Pending.
  A Trn3-only checkpoint is refused with that reason.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass

PLUGIN = "vLLM Neuron 0.32.0.1.3.0 (Neuron SDK 2.34)"
CHECKED = "2026-12-03"
RECIPES_URL = "https://github.com/vllm-project/vllm-neuron/blob/main/docs/model-recipes/index.md"
TUTORIALS = "https://github.com/vllm-project/vllm-neuron/blob/main/docs/tutorials/"

# Mirrors terraform/30.eks/30.cluster/karpenter.tf (neuron_family_list).
NEURON_FAMILIES = ("trn2", "trn3")


@dataclass(frozen=True)
class NeuronInstance:
    name:        str
    chips:       int
    hbm_gib:     int              # per chip
    launchable:  bool             # by Karpenter, for a pod requesting aws.amazon.com/neuron
    buying:      str


INSTANCES = {
    "trn2.48xlarge": NeuronInstance("trn2.48xlarge", 16, 96, True,
                                    "Capacity Blocks in the US (no public on-demand price there)"),
    "trn3.48xlarge": NeuronInstance("trn3.48xlarge", 16, 144, False,
                                    "on demand, $171.93/h in us-east-2"),
}
TRN3_BLOCKED = ("Karpenter cannot launch trn3.48xlarge for a Neuron pod yet: it counts a node's "
                "aws.amazon.com/neuron from EC2's NeuronInfo, and EC2 describes trn3 under GpuInfo "
                "(Annapurna), so the pod would stay Pending.")


def _additional_config(lnc: int, tokens: int = 0, seqs: int = 0, kv_segment: bool = True) -> str:
    """--additional-config: the logical NeuronCore degree and the shape buckets.

    The LNC is pinned because Kubernetes and the tutorials differ: the Neuron
    device plugin sets NEURON_LOGICAL_NC_CONFIG=2 in every pod, while vLLM
    Neuron 0.32 defaults to LNC 1, which tutorials that set none ran at. The
    same --tensor-parallel-size at another LNC uses twice (or half) the
    physical cores and compiles other graphs. A per-server logical_nc_config
    is allowed for a pod that holds whole devices (features guide, "LNC on
    Kubernetes")."""
    cfg: dict = {"logical_nc_config": lnc}
    if tokens:
        buckets = {"num_batched_tokens_buckets": [tokens], "num_seqs_buckets": [seqs]}
        if kv_segment:
            buckets = {"kv_segment_size_buckets": [tokens], **buckets}
        cfg["neuron_config"] = buckets
    return json.dumps(cfg, separators=(",", ":"))


@dataclass(frozen=True)
class Recipe:
    model:              str
    instances:          tuple[str, ...]     # validated on (RECIPES_URL)
    tp:                 int                 # logical NeuronCores, at the LNC in additional_config
    max_model_len:      int
    max_num_seqs:       int
    max_num_batched_tokens: int = 0
    additional_config:  str = ""
    hf_overrides:       str = ""
    tool_call_parser:   str = ""
    reasoning_parser:   str = ""
    extra_args:         tuple[str, ...] = ()
    extra_env:          tuple[tuple[str, str], ...] = ()
    source:             str = ""


_LLAMA_70B = dict(tp=16, max_model_len=16384, max_num_seqs=8, max_num_batched_tokens=8192,
                  additional_config=_additional_config(1, 8192, 8), extra_args=("--block-size", "128"),
                  tool_call_parser="llama3_json", source=TUTORIALS + "tutorial-llama3-70b.md")

RECIPES = {r.model: r for r in (
    Recipe("meta-llama/Llama-3.1-8B-Instruct", ("trn2.48xlarge",), tp=8, max_model_len=2048, max_num_seqs=2,
           additional_config=_additional_config(1), tool_call_parser="llama3_json",
           source=TUTORIALS + "tutorial-eagle3-speculative-decoding-llama-3-1.md"),
    # BF16: validated on trn2; served with the FP8 tutorial's layout (no BF16
    # tutorial): the Llama 3 recipe says the serving path is the same.
    Recipe("meta-llama/Llama-3.3-70B-Instruct", ("trn2.48xlarge",), **_LLAMA_70B),
    Recipe("nvidia/Llama-3.3-70B-Instruct-FP8", ("trn2.48xlarge", "trn3.48xlarge"), **_LLAMA_70B),
    Recipe("openai/gpt-oss-20b", ("trn2.48xlarge", "trn3.48xlarge"), tp=8, max_model_len=4096, max_num_seqs=4,
           max_num_batched_tokens=2048, hf_overrides='{"quantization_config":{}}',
           additional_config=_additional_config(1), tool_call_parser="openai", reasoning_parser="openai_gptoss",
           source="https://github.com/vllm-project/vllm-neuron/blob/main/docs/getting-started/"
                  "quickstart-online-serving.md"),
    Recipe("openai/gpt-oss-120b", ("trn3.48xlarge",), tp=8, max_model_len=16384, max_num_seqs=4,
           max_num_batched_tokens=8192, hf_overrides='{"quantization_config":{}}',
           additional_config=_additional_config(1, 8192, 4, kv_segment=False),
           tool_call_parser="openai", reasoning_parser="openai_gptoss",
           extra_args=("--enable-prefix-caching", "--no-disable-hybrid-kv-cache-manager"),
           source=TUTORIALS + "tutorial-gpt-oss.md"),
    Recipe("Qwen/Qwen3-32B", ("trn2.48xlarge",), tp=8, max_model_len=10240, max_num_seqs=4,
           max_num_batched_tokens=8192, additional_config=_additional_config(2, 8192, 4),
           extra_args=("--dtype", "bfloat16"), extra_env=(("VLLM_NEURON_BACKEND", "neuron_native"),),
           tool_call_parser="hermes", reasoning_parser="qwen3",
           source=TUTORIALS + "tutorial-qwen3-32b.md"),
)}
# Validated by the plugin but without a documented single-instance layout, or
# not a chat model: named in the refusal so the user knows why.
VALIDATED_WITHOUT_RECIPE = {
    "meta-llama/Llama-3.2-1B-Instruct": "no documented single-instance layout yet",
    "Qwen/Qwen3-VL-8B-Instruct": "multimodal: needs an encoder configuration not in this table yet",
    "Qwen/Qwen3-VL-8B-Thinking": "multimodal: needs an encoder configuration not in this table yet",
    "Qwen/Qwen3-VL-32B-Instruct": "multimodal: needs an encoder configuration not in this table yet",
    "Qwen/Qwen3-VL-32B-Thinking": "multimodal: needs an encoder configuration not in this table yet",
    "Qwen/Qwen3-Embedding-8B": "an embedding model, not a chat model",
    "Qwen/Qwen3-ASR-1.7B": "a speech-recognition model, not a chat model",
}


def check_request(args: argparse.Namespace) -> str | None:
    """Why --tier neuron cannot be honoured as asked; None when it can."""
    for flag, attr, default in (("--nodes", "nodes", None), ("--min-replicas", "min_replicas", None),
                                ("--quant", "quant", None), ("--kv-quant", "kv_quant", "fp16"),
                                ("--tp", "tp", None), ("--worker-memory", "worker_memory", None)):
        if getattr(args, attr, default) != default:
            return (f"{flag} does not apply to --tier neuron: the layout and precision come from the model's "
                    f"Neuron recipe ({RECIPES_URL}).")
    if getattr(args, "users", 1) > 1:
        return ("--users does not apply to --tier neuron: a NeuronEndpoint runs a fixed number of replicas, "
                "one Trainium node each (set replicas in the manifest).")
    return None


def refusal(model_id: str) -> str:
    why = VALIDATED_WITHOUT_RECIPE.get(model_id)
    head = (f"{model_id} is validated by {PLUGIN} but has no recipe here: {why}." if why else
            f"{model_id} is not one of the checkpoints {PLUGIN} validates; on Trainium vLLM serves only the "
            f"architectures the plugin implements.")
    return (f"{head} Models with a recipe: {', '.join(sorted(RECIPES))}. Validated checkpoints: {RECIPES_URL}. "
            f"Serve it on GPUs without --tier neuron.")


def neuron_offered(region: str, client=None) -> frozenset[str] | None:
    """The Neuron instance types `region` offers (EC2); None when unknown."""
    try:
        if client is None:
            import boto3
            client = boto3.client("ec2", region_name=region)
        resp = client.describe_instance_type_offerings(
            LocationType="region", Filters=[{"Name": "instance-type", "Values": sorted(INSTANCES)}])
        return frozenset(o["InstanceType"] for o in resp.get("InstanceTypeOfferings") or [])
    except Exception as e:  # noqa: BLE001 — unknown is safe: nothing is left out, and the user is told
        print(f"  ! could not read which Trainium types {region} offers ({type(e).__name__}); "
              f"needs ec2:DescribeInstanceTypeOfferings.", file=sys.stderr)
        return None


def choose_instance(recipe: Recipe, region: str, offered: frozenset[str] | None,
                    pinned: str | None) -> NeuronInstance:
    """The instance the manifest pins. Raises ValueError with the reason."""
    if pinned:
        if pinned not in INSTANCES:
            raise ValueError(f"--instance-type {pinned} is not a Trainium type a NeuronEndpoint runs on "
                             f"({', '.join(INSTANCES)}).")
        if pinned not in recipe.instances:
            raise ValueError(f"{recipe.model} is validated on {', '.join(recipe.instances)}, not {pinned}.")
        candidates = [pinned]
    else:
        candidates = list(recipe.instances)
    if offered is not None:
        missing = [c for c in candidates if c not in offered]
        candidates = [c for c in candidates if c in offered]
        if not candidates:
            raise ValueError(f"{region} offers none of {', '.join(missing)}, which {recipe.model} is validated on. "
                             f"Trainium2 is offered in us-east-2 and us-west-2, Trainium3 in us-east-2 "
                             f"(EC2, {CHECKED}); no European region offers either.")
    launchable = [c for c in candidates if INSTANCES[c].launchable]
    if not launchable:
        raise ValueError(f"{recipe.model} is validated only on {', '.join(candidates)}. {TRN3_BLOCKED}")
    return INSTANCES[launchable[0]]


def build_yaml(recipe: Recipe, inst: NeuronInstance, args: argparse.Namespace) -> tuple[str, str, str, str]:
    """(name, path, body, commit message) of the NeuronEndpoint."""
    from .paths import KIND_DIR, is_valid_hf_model_id, is_valid_image_ref, is_valid_model_name
    from .render import _expand_extra_args, _valid_parser_name, _yaml_scalar, model_name_from_id

    name = model_name_from_id(recipe.model)
    if not is_valid_hf_model_id(recipe.model) or not is_valid_model_name(name):
        sys.exit(f"error: refusing to emit a manifest for {recipe.model!r} (not a safe model id / name).")
    lines = [
        "apiVersion: kro.run/v1alpha1",
        "kind: NeuronEndpoint",
        "metadata:",
        f"  name: {name}",
        "  namespace: inference",
        "spec:",
        f'  model: "{recipe.model}"',
        f"  instanceType: {inst.name}   # a whole node per replica",
        f"  neuronDevices: {inst.chips}         # all of the node's Trainium chips",
        f"  tensorParallelSize: {recipe.tp}     # logical NeuronCores (LNC in additionalConfig)",
        f"  maxModelLen: {recipe.max_model_len}",
        f"  maxNumSeqs: {recipe.max_num_seqs}",
    ]
    if recipe.max_num_batched_tokens:
        lines.append(f"  maxNumBatchedTokens: {recipe.max_num_batched_tokens}")
    if recipe.additional_config:
        lines.append(f"  additionalConfig: {_yaml_scalar(recipe.additional_config)}   # LNC and Neuron shape buckets")
    if recipe.hf_overrides:
        lines.append(f"  hfOverrides: {_yaml_scalar(recipe.hf_overrides)}")
    image = getattr(args, "vllm_image", None)
    if image:
        if not is_valid_image_ref(image):
            sys.exit(f"error: --vllm-image {image!r} is not a valid container image reference.")
        lines.append(f'  image: "{image}"   # set via --vllm-image')
    override = getattr(args, "tool_call_parser", None)
    if override is not None:
        parser = "" if override.strip().lower() in ("", "none") else _valid_parser_name(override.strip(),
                                                                                       "--tool-call-parser")
    else:
        parser = recipe.tool_call_parser
    if parser:
        lines.append(f"  toolCallParser: {parser}")
    if recipe.reasoning_parser:
        lines.append(f"  reasoningParser: {recipe.reasoning_parser}")
    user = _expand_extra_args(list(getattr(args, "extra_arg", None) or []))
    user_flags = {a.split("=", 1)[0] for a in user if a.startswith("--")}
    extra = [*user]
    for i, a in enumerate(recipe.extra_args):
        # A recipe flag is a "--flag value" pair or a lone "--switch"; the user's own wins.
        if not a.startswith("--") or a in user_flags:
            continue
        nxt = recipe.extra_args[i + 1] if i + 1 < len(recipe.extra_args) else None
        extra += [a] + ([nxt] if nxt is not None and not nxt.startswith("--") else [])
    if extra:
        lines.append("  extraArgs:   # raw vLLM flags appended to `vllm serve`")
        lines += [f"    - {_yaml_scalar(a)}" for a in extra]
    if recipe.extra_env:
        lines.append("  extraEnv:")
        lines += [f"    {k}: {_yaml_scalar(v)}" for k, v in recipe.extra_env]
    path = f"{KIND_DIR['NeuronEndpoint']}/{name}.yaml"
    return name, path, "\n".join(lines) + "\n", f"feat: deploy {name} (NeuronEndpoint, {inst.name})"


def serve(args: argparse.Namespace) -> int:
    """Recommend (and with --deploy, commit) a NeuronEndpoint."""
    problem = check_request(args)
    if problem:
        sys.exit(f"error: {problem}")
    recipe = RECIPES.get(args.model)
    if recipe is None:
        sys.exit(f"error: {refusal(args.model)}")
    offered = neuron_offered(args.region)
    try:
        inst = choose_instance(recipe, args.region, offered, args.instance_type)
    except ValueError as e:
        sys.exit(f"error: {e}")
    name, path, body, msg = build_yaml(recipe, inst, args)
    if args.json:
        print(json.dumps({"model": recipe.model,
                          "serving": {"tier": "neuron", "kind": "NeuronEndpoint", "min_replicas": None},
                          "neuron": {"instance_type": inst.name, "chips": inst.chips, "hbm_gib_per_chip": inst.hbm_gib,
                                     "tensor_parallel_size": recipe.tp, "max_model_len": recipe.max_model_len,
                                     "max_num_seqs": recipe.max_num_seqs, "buying": inst.buying,
                                     "recipe": recipe.source, "plugin": PLUGIN}}, indent=2))
    else:
        _print(recipe, inst, args, path, body, name, offered)
    if args.deploy:
        from .gitops import deploy_model
        return deploy_model(name, path, body, msg, args)
    return 0


def _print(recipe: Recipe, inst: NeuronInstance, args: argparse.Namespace, path: str, body: str,
           name: str, offered: frozenset[str] | None) -> None:
    from .render import _deploy_command
    from .ux import _palette, _should_use_colour
    C = _palette(_should_use_colour(args))
    print(f"\n  {C.BOLD}✓ TRAINIUM{C.RESET}: {C.BOLD}{inst.name}{C.RESET} — {inst.chips}× chips, "
          f"{inst.chips * inst.hbm_gib:,} GiB HBM, TP{recipe.tp} at LNC {json.loads(recipe.additional_config)['logical_nc_config']}")
    print(f"    {recipe.model} with {PLUGIN}; layout from {recipe.source}")
    print(f"    Buying: {inst.buying}. ./platformctl capacity {inst.name} lists Capacity Blocks.")
    print(f"    {C.YELLOW}First start compiles the model's graphs (minutes to tens of minutes) before it "
          f"answers; a restart of the container reuses them.{C.RESET}")
    if offered is None:
        print(f"    {C.YELLOW}Could not check that {args.region} offers {inst.name}.{C.RESET}")
    blocked = [i for i in recipe.instances if not INSTANCES[i].launchable]
    if blocked:
        print(f"    {C.DIM}Also validated on {', '.join(blocked)}, not used: {TRN3_BLOCKED}{C.RESET}")
    print(f"\n{C.BOLD}You'll deploy this{C.RESET} {C.DIM}→ {path}{C.RESET}")
    for ln in body.rstrip().splitlines():
        print(f"  {C.DIM}│{C.RESET} {ln}")
    print(f"\n{C.BOLD}Deploy it:{C.RESET}  "
          f"{C.CYAN}./platformctl new-model {_deploy_command(args, recipe.model)} --deploy{C.RESET}")
    print(f"  {C.DIM}Remove it later:  ./platformctl new-model --undeploy {name}{C.RESET}")
