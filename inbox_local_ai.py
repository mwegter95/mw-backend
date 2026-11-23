"""
Inbox sorting on wegter-pc's own AI (LM Studio) — Flask Blueprint at /jobs/local-ai.

Registered by jobscout_server.py, so it runs on wegter-pc beside LM Studio and is published through
wegter-pc's tunnel at https://jobs.michaelwegter.com/jobs/local-ai. The Surface never talks to it:
the inbox dashboard in the browser carries the emails here (from the Surface's /inbox/triage/export),
a few at a time, and posts the answers back to the Surface's /inbox/triage/apply. LM Studio stays
on localhost, exactly as JOBSCOUT_SETUP.md sets it up.

  GET  /jobs/local-ai/health            is LM Studio up, is the configured model there, how many calls at once?
  POST /jobs/local-ai/inbox/sort        {prompt, emails, ids} → {actions, model, seconds, missing}
  POST /jobs/local-ai/inbox/summarize   {lines} → {summary}

Owner only: a valid michaelwegter.com sign-in (checked like Job Scout's, against the Surface's
/auth/me) whose email is INBOX_OWNER_EMAIL. Uses Job Scout's LM Studio settings
(JOBS_AI_API_BASE, JOBS_AI_MODEL, JOBS_AI_API_KEY).

Every call finishes in under ~90 s, inside Cloudflare's 100 s limit — that is why the browser sends
a handful of emails per call. Up to INBOX_AI_PARALLEL calls (default 4, LM Studio's default "Max
Concurrent Predictions") run at once, and LM Studio batches them together on the GPU; /health
reports the number so the browser sends that many. Running calls share one context (LM Studio's
unified KV cache): when their tokens together pass the loaded context length, llama.cpp aborts every
one of them with "Context size has been exceeded." So /health also reports the loaded context
length (from LM Studio's own GET /api/v1/models), the browser sends only as many groups as fit, and
a context error comes back as code context_full or context_small, so the browser can drop to one
group at a time and retry. The model writes no per-email summary — the
dashboard shows each email's own subject and opening text — so each answer is only ids, labels and
flags. Failures answer 424 (never 502/504: Cloudflare swaps those for a page without CORS headers),
or 409 when every slot is taken.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from functools import wraps

import requests
from flask import Blueprint, g, jsonify, request

from jobscout import ai as jobs_ai
from jobscout import config as jobs_config
from jobscout.auth import require_user

log = logging.getLogger(__name__)

local_ai_bp = Blueprint("inbox_local_ai", __name__, url_prefix="/jobs/local-ai")

OWNER_EMAIL = (os.environ.get("INBOX_OWNER_EMAIL") or "zweetztuph@gmail.com").strip().lower()
MAX_EMAILS_PER_CALL = 12
MAX_TEXT = 60000
CALL_TIMEOUT = 85          # seconds; Cloudflare gives up at 100
TOKENS_PER_EMAIL = 100     # id, labels and flags only: no per-email summary
FAILED = 424
IMPORTANCE = ["high", "medium", "low"]


def _parallel_setting() -> int:
    try:
        n = int(os.environ.get("INBOX_AI_PARALLEL") or 4)
    except ValueError:
        n = 4
    return max(1, min(8, n))


PARALLEL = _parallel_setting()


class _Slots:
    """At most `size` inbox calls on the GPU at once; a call that finds them all taken gets 409."""

    def __init__(self, size: int):
        self.size = size
        self.used = 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.used >= self.size:
                return False
            self.used += 1
            return True

    def give(self) -> None:
        with self._lock:
            self.used = max(0, self.used - 1)

    @property
    def full(self) -> bool:
        return self.used >= self.size


_slots = _Slots(PARALLEL)


def require_owner(f):
    """Job Scout's sign-in check, then: only the inbox's owner."""
    @wraps(f)
    def check(*args, **kwargs):
        if (g.jobs_user.get("email") or "").lower() != OWNER_EMAIL:
            return jsonify({"error": "This is private."}), 403
        return f(*args, **kwargs)
    return require_user(check)


def sort_schema(ids: list[str]) -> dict:
    """Strict JSON schema: exactly one action per email, ids limited to the ones sent. No summaries,
    per email or per call: they were most of the tokens generated, and the batch note is written
    once at the end by /inbox/summarize."""
    return {
        "type": "object", "additionalProperties": False, "required": ["actions"],
        "properties": {
            "actions": {
                "type": "array", "minItems": len(ids), "maxItems": len(ids),
                "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["id", "labels", "importance", "personal", "archive_ok"],
                    "properties": {
                        "id": {"type": "string", "enum": ids},
                        "labels": {"type": "array", "minItems": 1, "maxItems": 2,
                                   "items": {"type": "string", "maxLength": 80}},
                        "importance": {"type": "string", "enum": IMPORTANCE},
                        "personal": {"type": "boolean"},
                        "archive_ok": {"type": "boolean"},
                    },
                },
            },
        },
    }


SUMMARY_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["summary"],
    "properties": {"summary": {"type": "string", "maxLength": 600}},
}

SUMMARY_PROMPT = """You write the note at the top of Michael's inbox after his email was sorted.
Given one line per email (sender, subject, importance, then the start of the email), write 2-3 plain
sentences: what needs Michael and by when, then what was routine. No greeting, no lists. Answer with JSON only."""


class LocalAIError(RuntimeError):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


LOAD_CACHE_SECONDS = 10
_load_cache = {"at": None, "value": None}
_load_lock = threading.Lock()


def _native_base() -> str:
    """LM Studio's own REST API sits beside the OpenAI-compatible one: http://localhost:1234/v1 → http://localhost:1234."""
    base = jobs_config.ai_api_base().rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _pos_int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def loaded_instance(fresh: bool = False) -> dict | None:
    """How LM Studio has the configured model loaded, from its GET /api/v1/models (LM Studio 0.4+):
    {"loaded": bool, "context": tokens or None, "parallel": max concurrent predictions or None}.
    `context` is the one KV cache every running call shares. None when LM Studio doesn't say
    (an older version, or not answering)."""
    now = time.monotonic()
    with _load_lock:
        if not fresh and _load_cache["at"] is not None and now - _load_cache["at"] < LOAD_CACHE_SECONDS:
            return _load_cache["value"]
    model = jobs_config.ai_model()
    value = None
    try:
        resp = requests.get(f"{_native_base()}/api/v1/models", timeout=3,
                            headers={"Authorization": f"Bearer {jobs_config.ai_api_key()}"})
        models = resp.json().get("models") if resp.status_code == 200 else None
        if isinstance(models, list):
            value = {"loaded": False, "context": None, "parallel": None}
            for m in models:
                if not isinstance(m, dict):
                    continue
                inst = next((i for i in m.get("loaded_instances") or []
                             if isinstance(i, dict) and model in (i.get("id"), m.get("key"))), None)
                if inst:
                    cfg = inst.get("config") or {}
                    value = {"loaded": True, "context": _pos_int(cfg.get("context_length")),
                             "parallel": _pos_int(cfg.get("parallel"))}
                    break
    except (requests.RequestException, ValueError, AttributeError):
        value = None
    with _load_lock:
        _load_cache.update(at=now, value=value)
    return value


_CONTEXT_FULL = re.compile(r"context size has been exceeded", re.I)
_CONTEXT_SMALL = re.compile(r"exceeds? the available context|context length|context window|n_ctx", re.I)


def _lmstudio_error(resp) -> LocalAIError:
    """LM Studio's error → a message Michael can act on, with a code the browser can act on."""
    text = resp.text or ""
    if _CONTEXT_FULL.search(text):
        # llama.cpp: the shared KV cache filled up mid-run, and every call running then was aborted.
        return LocalAIError("LM Studio ran out of context: the calls running together needed more tokens than "
                            "the model was loaded with. In LM Studio, reload the model with a context length of "
                            "32768.", "context_full")
    if _CONTEXT_SMALL.search(text):
        inst = loaded_instance()
        size = f" ({inst['context']:,} tokens)" if inst and inst.get("context") else ""
        return LocalAIError(f"One group of emails is longer than the context LM Studio loaded the model with{size}. "
                            "In LM Studio, reload the model with a context length of 32768.", "context_small")
    if "<html" in text.lower():
        # Express's plain error page: LM Studio failed inside, often while (re)loading the model.
        detail = " ".join(re.sub(r"<[^>]+>", " ", text).split())[:120]
        return LocalAIError(f"LM Studio failed inside (HTTP {resp.status_code}: {detail}). It does this while the "
                            "model is loading or after the model has crashed; check LM Studio.", "lmstudio_failed")
    return LocalAIError(f"LM Studio answered HTTP {resp.status_code}: {text[:300].strip()}", "lmstudio_error")


def complete(messages: list[dict], schema: dict, name: str, max_tokens: int, timeout: float = CALL_TIMEOUT):
    """One structured completion from LM Studio → (dict, model id). Raises LocalAIError."""
    base = jobs_config.ai_api_base().rstrip("/")
    model = jobs_config.ai_model()
    body = {
        "model": model, "temperature": 0.2, "max_tokens": max_tokens, "messages": messages,
        "response_format": {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}},
    }
    try:
        resp = requests.post(f"{base}/chat/completions", json=body, timeout=timeout,
                             headers={"Authorization": f"Bearer {jobs_config.ai_api_key()}"})
    except requests.Timeout:
        raise LocalAIError("wegter-pc's model took too long. It may be busy with Job Scout; try again in a minute.",
                           "timeout")
    except requests.ConnectionError:
        raise LocalAIError("LM Studio isn't answering on wegter-pc. Open LM Studio and start its server "
                           "(Developer tab, port 1234).", "lmstudio_down")
    if resp.status_code >= 400:
        raise _lmstudio_error(resp)
    try:
        data = resp.json()
    except ValueError:
        raise LocalAIError("LM Studio's answer wasn't JSON.", "bad_answer")
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    try:
        return jobs_ai.parse_json_content(content), data.get("model") or model
    except ValueError:
        if choice.get("finish_reason") == "length" or not jobs_ai._REASONING.sub("", content).strip():
            raise LocalAIError(f"The model ran out of room before finishing — {jobs_ai.THINKING_HINT}.", "cut_off")
        raise LocalAIError("The model's answer wasn't valid JSON. Try again.", "bad_answer")


def _fail(e: LocalAIError):
    return jsonify({"error": str(e), "code": e.code}), FAILED


@local_ai_bp.get("/health")
@require_owner
def health():
    ok, models = jobs_ai.health()
    model = jobs_config.ai_model()
    inst = (loaded_instance(fresh=True) if ok else None) or {}
    lm_parallel = inst.get("parallel")
    return jsonify({"ok": ok, "model": model, "model_ready": ok and (not models or model in models),
                    "models": models, "busy": _slots.full, "running": _slots.used,
                    # calls to send at once: ours, unless LM Studio takes fewer
                    "parallel": min(_slots.size, lm_parallel) if lm_parallel else _slots.size,
                    # the context every running call shares (None: LM Studio didn't say, or it isn't loaded)
                    "context": inst.get("context"), "loaded": inst.get("loaded")})


@local_ai_bp.post("/inbox/sort")
@require_owner
def inbox_sort():
    body = request.get_json(silent=True) or {}
    prompt = str(body.get("prompt") or "").strip()
    emails = str(body.get("emails") or "").strip()
    ids = []
    for i in body.get("ids") or []:
        i = str(i).strip()
        if i and i not in ids:
            ids.append(i)
    if not prompt or not emails or not ids:
        return jsonify({"error": "Send the prompt, the emails and their ids."}), 400
    if len(ids) > MAX_EMAILS_PER_CALL or len(emails) + len(prompt) > MAX_TEXT:
        return jsonify({"error": f"Send at most {MAX_EMAILS_PER_CALL} emails per call."}), 413
    if not _slots.take():
        return jsonify({"error": "wegter-pc is already sorting. Wait for it to finish.", "code": "busy"}), 409
    started = time.monotonic()
    try:
        messages = [{"role": "system", "content": prompt},
                    {"role": "user", "content": f"EMAILS ({len(ids)})\n\n{emails}"}]
        result, model = complete(messages, sort_schema(ids), "inbox_sort",
                                 max_tokens=min(4096, 200 + TOKENS_PER_EMAIL * len(ids)))
    except LocalAIError as e:
        log.info("[local-ai] inbox sort of %d emails failed (%s, %d running): %s", len(ids), e.code,
                 _slots.used, e)
        return _fail(e)
    finally:
        _slots.give()
    actions, seen = [], set()
    for a in result.get("actions") or []:
        if isinstance(a, dict) and a.get("id") in ids and a["id"] not in seen:
            seen.add(a["id"])
            actions.append({
                "id": a["id"],
                "labels": [str(x).strip()[:80] for x in (a.get("labels") or []) if str(x).strip()][:2],
                "importance": a.get("importance") if a.get("importance") in IMPORTANCE else "low",
                "personal": a.get("personal") is True,
                "archive_ok": a.get("archive_ok") is True,
            })
    return jsonify({"actions": actions, "model": model, "seconds": round(time.monotonic() - started, 1),
                    "missing": [i for i in ids if i not in seen]})


@local_ai_bp.post("/inbox/summarize")
@require_owner
def inbox_summarize():
    body = request.get_json(silent=True) or {}
    lines = [str(x).strip()[:400] for x in (body.get("lines") or []) if str(x).strip()][:100]
    if not lines:
        return jsonify({"error": "Nothing to summarize."}), 400
    if not _slots.take():
        return jsonify({"error": "wegter-pc is busy.", "code": "busy"}), 409
    try:
        result, _ = complete([{"role": "system", "content": SUMMARY_PROMPT},
                              {"role": "user", "content": "\n".join(lines)}],
                             SUMMARY_SCHEMA, "inbox_summary", max_tokens=600, timeout=60)
    except LocalAIError as e:
        return _fail(e)
    finally:
        _slots.give()
    return jsonify({"summary": str(result.get("summary") or "")[:600]})
