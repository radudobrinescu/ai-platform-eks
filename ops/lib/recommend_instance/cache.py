"""The S3 model cache's streaming layout, and whether a model is in it.

`s3://<bucket>/weights/<org>/<model>/` holds the files of a Hugging Face repo
as they are, which is what vLLM's Run:ai Model Streamer reads. The copy is
complete only when `weights/.complete/<org>/<model>.json` exists: platformctl
cache-model writes it last, after every file is uploaded and verified.

The bucket is the cluster's (platform-config ConfigMap, key modelCacheBucket);
platformctl passes it in BUCKET_ENV. The check runs with the operator's own AWS
credentials and only reads.
"""

from __future__ import annotations

import os

BUCKET_ENV = "PLATFORM_MODEL_CACHE_BUCKET"
WEIGHTS_ROOT = "weights"
# A model this large (GiB of weights) is worth streaming; new-model says how to
# cache it when it is not.
STREAM_ADVICE_MIN_GIB = 100
# vLLM's front end waits VLLM_ENGINE_READY_TIMEOUT_S (default 600) for its
# engine processes, which load the weights first. A model this large can take
# longer, and then the container restarts and loads again, forever (Ergo,
# 626 GB, live on 2026-12-03). new-model gives it an hour.
ENGINE_READY_TIMEOUT_ENV = "VLLM_ENGINE_READY_TIMEOUT_S"
ENGINE_READY_TIMEOUT_S = 3600


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def extra_env_lines(weights_gb: float, recipe_env: tuple[tuple[str, str], ...] = ()) -> list[str]:
    """The manifest's extraEnv block: the model recipe's variables, and an hour
    to start for a model of 100 GiB or more of weights. None when empty."""
    from .render import _yaml_scalar
    env = dict(recipe_env)
    # A large model gets at least an hour to start, also when its recipe gives
    # less: the recipe's value suits a fast load, the hour a slow one.
    raise_timeout = weights_gb >= STREAM_ADVICE_MIN_GIB and _int(env.get(ENGINE_READY_TIMEOUT_ENV)) < ENGINE_READY_TIMEOUT_S
    lines = [f"    {k}: {_yaml_scalar(v)}   # from the model's recipe" for k, v in recipe_env
             if not (raise_timeout and k == ENGINE_READY_TIMEOUT_ENV)]
    if raise_timeout:
        lines.append(f'    {ENGINE_READY_TIMEOUT_ENV}: "{ENGINE_READY_TIMEOUT_S}"   '
                     f"# large weights: allow an hour to load (vLLM's default is 600 s)")
    return ["  extraEnv:   # environment of the vLLM container", *lines] if lines else []


def weights_prefix(model_id: str) -> str:
    return f"{WEIGHTS_ROOT}/{model_id}/"


def complete_marker_key(model_id: str) -> str:
    return f"{WEIGHTS_ROOT}/.complete/{model_id}.json"


def cache_bucket() -> str:
    return os.environ.get(BUCKET_ENV, "").strip()


def weights_cached(bucket: str, model_id: str, client=None) -> bool | None:
    """True when the model's complete copy is in `bucket`, False when it is not,
    None when that cannot be told (no credentials, no access, no network)."""
    try:
        if client is None:
            import boto3  # only needed when a bucket is known
            client = boto3.client("s3")
        client.head_object(Bucket=bucket, Key=complete_marker_key(model_id))
        return True
    except Exception as e:  # noqa: BLE001 — every failure is either "absent" or "unknown"
        code = str(((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", ""))
        return False if code in ("404", "NoSuchKey", "NotFound") else None
