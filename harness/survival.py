"""Upgrade mode: seed state with the BASE ref's own commands, snapshot it, and
after the upgrade prove it survived (design section 4).

Seeded through the base's interfaces       Must hold after the upgrade
  onboard-team e2e --deploy -y               team + key exist; key authenticates; budget unchanged
  new-model --source bedrock nova-lite       key spend >= before; spend-log count >= before
    + 3 chats with the team key
  new-model Qwen2.5-0.5B-Instruct + 1 chat   both models still listed and answering
  (Langfuse traces from the chats)           trace count >= before
  SSO login of the 3 seed users (Open WebUI) same Open WebUI user ids (a new database issues new ids)
  (Cognito pool)                             same pool id; same user count

Together these cover every PVC-backed store that keeps data: platform-db
(LiteLLM, Langfuse metadata), ClickHouse, Langfuse S3, Open WebUI data.
Langfuse's Valkey holds a queue and a cache only (v2026.12.2 replaces it).

`compare` is a pure function over two snapshots (unit-tested). The team key is
kept in memory only; snapshots never contain a secret.
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.parse

import checks
import sso
from common import NS_PLATFORM, PortForward, http, log, secret_value, wait_for

TEAM = "e2e"
TEAM_NS = f"team-{TEAM}"
TEAM_SECRET = f"{TEAM}-api-key"
TEAM_BUDGET = "25"
SEED_BEDROCK = checks.BEDROCK_SMOKE_MODEL            # default alias of nova-lite
SEED_GPU_MODEL = checks.GPU_SMOKE_MODEL
SEED_BEDROCK_CHATS = 3


class Seed:
    """What seeding produced (names + the team key, kept in memory only)."""

    def __init__(self):
        self.team_key: str | None = None
        self.models: list[str] = []
        self.gpu_skipped: str | None = None    # why no GPU model was seeded (old bases only)


def _team_key() -> str:
    return secret_value(TEAM_NS, TEAM_SECRET, "api-key")


def seed(c: checks.Ctx, gpu_optional: bool = False) -> Seed:
    """Seed the base with state that the upgrade must not lose.

    `gpu_optional`: for a base from before the first release (no release
    manifest). Such a tree leaves parts unpinned, so built today it is not the
    installation its users have, and it may be unable to bring up a self-hosted
    model at all (2026-11-18: on the public repository's September state the
    model was committed and never appeared). The upgrade is what is under test,
    so that does not stop the run: the team, the key, the Bedrock model, the
    traces and the users are seeded, and the reason is kept in `gpu_skipped`."""
    s = Seed()
    rc = c.subject.platformctl("onboard-team", TEAM, "--budget", TEAM_BUDGET, "--deploy", "-y")
    if rc != 0:
        raise RuntimeError(f"onboard-team exited {rc}")
    s.team_key = wait_for(f"secret {TEAM_NS}/{TEAM_SECRET}", _team_key, 900, 15)

    alias, _ = checks.deploy_bedrock(c)
    checks.wait_alias(c, alias, c.timeouts["bedrock"])
    gpu = checks.model_name_from_id(SEED_GPU_MODEL)
    s.models = [alias, gpu]
    try:
        checks.deploy_model(c, gpu, SEED_GPU_MODEL, "--tier", "vllm", "--users", "1", "--seq", "2048")
        checks.wait_endpoint_ready(c, "vllmendpoint", gpu)
        checks.wait_alias(c, gpu, c.timeouts["bedrock"])
    except Exception as e:  # noqa: BLE001 - only swallowed for a base that cannot be expected to do this
        if not gpu_optional:
            raise
        # The cluster is gone when the report is read: keep what was stuck with it.
        s.models, s.gpu_skipped = [alias], f"{type(e).__name__}: {e}"[:300] + f" || stuck: {checks.diagnose()}"

    with PortForward(NS_PLATFORM, "svc/litellm", 4000) as pf:
        for _ in range(SEED_BEDROCK_CHATS):
            code, body = checks.chat(pf, s.team_key, alias)
            if code != 200:
                raise RuntimeError(f"seed chat on {alias} with the team key: HTTP {code}: {body[:120]}")
        if not s.gpu_skipped:
            code, body = checks.chat(pf, s.team_key, gpu)
            if code != 200:
                raise RuntimeError(f"seed chat on {gpu} with the team key: HTTP {code}: {body[:120]}")
    # Sign the seed users in once, so Open WebUI creates their accounts.
    openwebui_ids(c)
    return s


# --------------------------------------------------------------------------- #
# Snapshot
# --------------------------------------------------------------------------- #

def _get(pf: PortForward, path: str, key: str) -> tuple[int, dict | list | None]:
    code, body = http("GET", f"{pf.base}{path}", headers={"Authorization": f"Bearer {key}"})
    try:
        return code, json.loads(body) if code == 200 else None
    except ValueError:
        return code, None


# Open WebUI is one pod with one volume: when its node is replaced (Karpenter
# consolidation, any time) it is away until the volume moves, a few minutes.
OPENWEBUI_AVAILABLE_TIMEOUT = 600
OPENWEBUI_LOGIN_ATTEMPTS = 6
OPENWEBUI_LOGIN_RETRY_SEC = 30


def _openwebui_available() -> bool | None:
    status = checks.kubectl_json("get", "deployment", "-n", NS_PLATFORM, "open-webui").get("status") or {}
    return (status.get("availableReplicas") or 0) >= 1 or None


def _openwebui_id(s, email: str, pw: str, attempts: int) -> str | None:
    """The user's Open WebUI id, or None when it could not be read. Only a
    connection that fails is tried again, each time through new port-forwards
    (one to a pod that left is of no use); an answer from Open WebUI is final."""
    for attempt in range(1, attempts + 1):
        mapping, stop = s.forwards()
        try:
            return sso.login_open_webui(sso.Browser(mapping), email, pw).get("id")
        except sso._TRANSPORT_ERRORS as e:
            log(f"Open WebUI login for {email} (attempt {attempt} of {attempts}): {type(e).__name__}: {e}")
        except Exception as e:  # noqa: BLE001 - recorded as an id that could not be read
            log(f"Open WebUI login for {email}: {type(e).__name__}: {e}")
            return None
        finally:
            stop()
        if attempt < attempts:
            time.sleep(OPENWEBUI_LOGIN_RETRY_SEC)
    return None


def openwebui_ids(c: checks.Ctx) -> dict[str, str | None]:
    """{email: Open WebUI user id}; None for a user whose id could not be read.

    Waits for Open WebUI first. On upgrade / self-managed of run 48758814655 its
    node was replaced a minute before this was read: three sign-ins were
    refused, and the rule reported three changed ids. Once one user's sign-ins
    have all been refused, Open WebUI is down: the next users get one try."""
    s = c.sso()
    try:
        wait_for("Open WebUI available", _openwebui_available, OPENWEBUI_AVAILABLE_TIMEOUT, 10)
    except TimeoutError as e:
        log(f"{e}; signing in anyway")
    ids: dict[str, str | None] = {}
    attempts = OPENWEBUI_LOGIN_ATTEMPTS
    for email, _group, pw in sso._users(s):
        ids[email] = _openwebui_id(s, email, pw, attempts)
        if ids[email] is None:
            attempts = 1
    return ids


def cognito_state(c: checks.Ctx) -> dict:
    pool = c.sso().pool_id()
    out = subprocess.run(["aws", "cognito-idp", "list-users", "--user-pool-id", pool, "--query", "length(Users)"],
                         capture_output=True, text=True, check=True, timeout=120).stdout.strip()
    return {"pool_id": pool, "user_count": int(out)}


def settled_trace_count(expected: int, timeout: int = 300) -> int | None:
    """The Langfuse trace count once it is readable and at least `expected`.

    Langfuse ingests traces asynchronously and its API can answer 5xx while it
    catches up. A single read right after the seed chats returned nothing on
    upgrade/managed of v2026.11.4 (traces None -> 8) and failed the survival
    rule although no trace was lost. Retries for up to `timeout` seconds; if the
    count never reaches `expected`, returns the last value read (None if none),
    so a real loss or an unreachable Langfuse still fails the rule."""
    last: dict = {"n": None}

    def read():
        n = checks.langfuse_trace_count()
        if n is not None:
            last["n"] = n
        return n if n is not None and n >= expected else None
    try:
        return wait_for(f"Langfuse reports >= {expected} traces", read, timeout, 15)
    except TimeoutError:
        return last["n"]


# After a planned trace reset the store starts empty and Langfuse has just
# started: the snapshot's own chats are the only traces, and the first ones take
# minutes to show (seen: 0 after 300 s, then traced a few minutes later).
TRACES_AFTER_RESET_TIMEOUT = 900


def snapshot(c: checks.Ctx, s: Seed, traces_reset: bool = False) -> dict:
    """Read the seeded state. Never contains the key itself. `traces_reset`: the
    upgrade empties the trace store on purpose, so wait for one new trace
    (longer) instead of for as many as were seeded."""
    snap: dict = {}
    master = c.litellm_key()
    team_id = secret_value(TEAM_NS, TEAM_SECRET, "team-id")
    with PortForward(NS_PLATFORM, "svc/litellm", 4000) as pf:
        _, info = _get(pf, f"/team/info?team_id={urllib.parse.quote(team_id)}", master)
        t = (info or {}).get("team_info", info or {}) if isinstance(info, dict) else {}
        snap["team"] = {"id": t.get("team_id"), "alias": t.get("team_alias"), "max_budget": t.get("max_budget")}
        _, kinfo = _get(pf, f"/key/info?key={urllib.parse.quote(s.team_key or '')}", master)
        k = (kinfo or {}).get("info", {}) if isinstance(kinfo, dict) else {}
        snap["key"] = {"alias": k.get("key_alias"), "spend": k.get("spend"), "team_id": k.get("team_id")}
        code, _ = _get(pf, "/v1/models", s.team_key or "")
        snap["key_authenticates"] = code == 200
        _, logs = _get(pf, f"/spend/logs?api_key={urllib.parse.quote(s.team_key or '')}", master)
        snap["spend_log_count"] = len(logs) if isinstance(logs, list) else None
        listed = checks.models(pf, master)
        snap["models"] = {m: {"listed": m in listed, "chat": checks.chat(pf, master, m)[0]} for m in s.models}
    snap["langfuse_traces"] = (settled_trace_count(1, TRACES_AFTER_RESET_TIMEOUT) if traces_reset
                               else settled_trace_count(SEED_BEDROCK_CHATS + 1))
    snap["openwebui_user_ids"] = openwebui_ids(c)
    snap["cognito"] = cognito_state(c)
    return snap


# --------------------------------------------------------------------------- #
# Compare (pure)
# --------------------------------------------------------------------------- #

def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ge(after, before) -> bool:
    a, b = _num(after), _num(before)
    return a is not None and b is not None and a >= b


# Survival rules a release breaks on purpose: (component, major before, major
# after) -> (rule, why). The rule then checks that the store works again after
# the upgrade instead of that its old data is still there.
PLANNED_RESETS: dict[tuple[str, str, str], tuple[str, str]] = {
    ("chart/langfuse", "1", "2"): (
        "langfuse-traces-kept",
        "Langfuse chart 2 (Langfuse 4) starts with empty trace storage; 1.x traces are "
        "not carried over (owner decision 2026-11-16)"),
}


def _major(version: str | None) -> str:
    return (version or "").lstrip("v").split(".", 1)[0]


def planned_resets(base: dict, candidate: dict) -> dict[str, str]:
    """{rule: why} for the resets this base -> candidate upgrade makes on purpose."""
    return {rule: why for (comp, old, new), (rule, why) in PLANNED_RESETS.items()
            if _major(base.get(comp)) == old and _major(candidate.get(comp)) == new}


def compare(before: dict, after: dict, resets: dict[str, str] | None = None) -> list[tuple[str, bool, str]]:
    """Return (check name, ok, detail) per survival rule."""
    resets = resets or {}
    out = []
    bt, at = before.get("team") or {}, after.get("team") or {}
    out.append(("team-survived",
                bool(bt.get("id")) and bt.get("id") == at.get("id") and bt.get("alias") == at.get("alias"),
                f"team {bt.get('alias')} id {'unchanged' if bt.get('id') == at.get('id') else 'CHANGED or missing'}"))
    out.append(("team-budget-unchanged",
                _num(bt.get("max_budget")) is not None and _num(bt.get("max_budget")) == _num(at.get("max_budget")),
                f"max_budget {bt.get('max_budget')} -> {at.get('max_budget')}"))
    bk, ak = before.get("key") or {}, after.get("key") or {}
    out.append(("key-survived-and-authenticates",
                bool(bk.get("alias")) and bk.get("alias") == ak.get("alias") and bool(after.get("key_authenticates")),
                f"key {bk.get('alias')} -> {ak.get('alias')}; authenticates={after.get('key_authenticates')}"))
    out.append(("key-spend-kept", _ge(ak.get("spend"), bk.get("spend")),
                f"spend {bk.get('spend')} -> {ak.get('spend')}"))
    out.append(("spend-logs-kept", _ge(after.get("spend_log_count"), before.get("spend_log_count")),
                f"spend logs {before.get('spend_log_count')} -> {after.get('spend_log_count')}"))
    bm, am = before.get("models") or {}, after.get("models") or {}
    bad = [m for m in bm if not (am.get(m, {}).get("listed") and am.get(m, {}).get("chat") == 200)]
    out.append(("seeded-models-answer", bool(bm) and not bad,
                f"{len(bm) - len(bad)}/{len(bm)} seeded models listed and answering" + (f"; failing: {bad}" if bad else "")))
    bt_n, at_n = before.get("langfuse_traces"), after.get("langfuse_traces")
    if "langfuse-traces-kept" in resets:
        # The snapshot chats on every seeded model, so new traces must show up.
        out.append(("langfuse-traces-kept", _ge(at_n, 1),
                    f"reset by design ({resets['langfuse-traces-kept']}); traces {bt_n} -> {at_n}, "
                    "new chats after the upgrade " + ("traced" if _ge(at_n, 1) else "NOT traced")))
    else:
        out.append(("langfuse-traces-kept", _ge(at_n, bt_n),
                    f"traces {bt_n} -> {at_n}" + ("; could not read the count before the upgrade" if bt_n is None else "")))
    bo, ao = before.get("openwebui_user_ids") or {}, after.get("openwebui_user_ids") or {}
    # An id that could not be read (Open WebUI away) is not an id that changed.
    unread_before = [e for e, i in bo.items() if not i]
    unread_after = [e for e, i in bo.items() if i and not ao.get(e)]
    changed = [e for e, i in bo.items() if i and ao.get(e) and ao[e] != i]
    kept = len(bo) - len(unread_before) - len(unread_after) - len(changed)
    out.append(("openwebui-users-kept", bool(bo) and kept == len(bo),
                f"{kept}/{len(bo)} Open WebUI user ids unchanged"
                + (f"; changed: {', '.join(changed)}" if changed else "")
                + (f"; could not sign in after the upgrade: {', '.join(unread_after)}" if unread_after else "")
                + (f"; could not sign in before the upgrade: {', '.join(unread_before)}" if unread_before else "")))
    bc, ac = before.get("cognito") or {}, after.get("cognito") or {}
    out.append(("cognito-pool-kept",
                bool(bc.get("pool_id")) and bc.get("pool_id") == ac.get("pool_id") and bc.get("user_count") == ac.get("user_count"),
                f"pool {'unchanged' if bc.get('pool_id') == ac.get('pool_id') else 'REPLACED'}; users {bc.get('user_count')} -> {ac.get('user_count')}"))
    return out
