"""Inbox sorting on wegter-pc's LM Studio (inbox_local_ai.py), with LM Studio faked."""
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import jwt
import pytest
import requests
from flask import Flask

import inbox_local_ai as lai

SECRET = "test-secret-with-at-least-thirty-two-bytes"


class FakeLMStudio:
    """Answers POST /chat/completions like LM Studio would, and records what it was asked."""

    def __init__(self):
        self.requests = []
        self.mode = "ok"
        self.release = threading.Event()   # mode "hold": answers wait for this
        self.in_flight = 0
        self.most_at_once = 0
        self._count = threading.Lock()

    def post(self, url, json=None, timeout=None, headers=None):
        self.requests.append({"url": url, "json": json, "timeout": timeout})
        if self.mode == "hold":
            with self._count:
                self.in_flight += 1
                self.most_at_once = max(self.most_at_once, self.in_flight)
            self.release.wait(5)
            with self._count:
                self.in_flight -= 1
        if self.mode == "down":
            raise requests.ConnectionError("refused")
        if self.mode in ERRORS:
            return _Raw(*ERRORS[self.mode])
        if self.mode == "slow":
            raise requests.Timeout("slow")
        schema = json["response_format"]["json_schema"]["schema"]
        if json["response_format"]["json_schema"]["name"] == "inbox_summary":
            content = '{"summary": "Mom needs an answer about Sunday."}'
        elif self.mode == "thinking":
            return _Resp({"choices": [{"message": {"content": "<think>hmm"}, "finish_reason": "length"}]})
        else:
            ids = schema["properties"]["actions"]["items"]["properties"]["id"]["enum"]
            acts = [{"id": i, "labels": ["A. Read"], "importance": "high" if i == "t1" else "low",
                     "personal": i == "t1", "archive_ok": i != "t1"} for i in ids]
            acts.append({"id": "invented", "labels": [], "importance": "low", "personal": False,
                         "archive_ok": True})
            content = "```json\n" + __import__("json").dumps({"actions": acts}) + "\n```"
        return _Resp({"model": "google/gemma-4-12b-qat",
                      "choices": [{"message": {"content": content}, "finish_reason": "stop"}]})


class _Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.text = data, status, json.dumps(data)

    def json(self):
        return self._data


class _Raw(_Resp):
    def __init__(self, status, text):
        self.status_code, self.text = status, text

    def json(self):
        return json.loads(self.text)


# What LM Studio answered on 2026-11-22 (from wegter-pc's log), and its message for one prompt too long.
ERRORS = {
    "context_full": (400, '{"error":"Engine protocol predict stream returned an error: {\\"code\\":500,'
                          '\\"message\\":\\"Context size has been exceeded.\\",\\"type\\":\\"server_error\\"}"}'),
    "context_small": (400, '{"error":"Trying to keep the first 5210 tokens when context the overflows. However, the '
                           'model is loaded with context length of only 4096 tokens, which is not enough."}'),
    "html_500": (500, '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Error</title>\n'
                      '</head>\n<body>\n<pre>Internal Server Error</pre>\n</body>\n</html>\n'),
}


def lm_models(context=32768, parallel=4, key="google/gemma-4-12b-qat", loaded=True):
    """LM Studio's GET /api/v1/models, as documented for 0.4."""
    inst = [{"id": key, "config": {"context_length": context, "eval_batch_size": 512, "parallel": parallel,
                                   "flash_attention": True}}] if loaded else []
    return {"models": [
        {"type": "embedding", "key": "text-embedding-nomic", "loaded_instances": []},
        {"type": "llm", "key": key, "loaded_instances": inst, "max_context_length": 131072},
    ]}

@pytest.fixture
def client(data_dir, monkeypatch):
    (data_dir / ".secret_key").write_text(SECRET)
    users = sqlite3.connect(str(data_dir / "mw.db"))
    users.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT, display_name TEXT)")
    users.executemany("INSERT INTO users VALUES (?,?,?,?)", [(1, "zweetztuph@gmail.com", "x", "Michael"),
                                                             (2, "ashley@example.com", "x", "Ashley")])
    users.commit()
    users.close()
    monkeypatch.setenv("JOBS_ALLOWED_EMAILS", "zweetztuph@gmail.com,ashley@example.com")
    fake = FakeLMStudio()
    fake.models = (200, lm_models())

    def get(url, timeout=None, headers=None):
        assert url == "http://localhost:1234/api/v1/models", url
        status, body = fake.models
        return _Resp(body, status)

    monkeypatch.setattr(lai.requests, "post", fake.post)
    monkeypatch.setattr(lai.requests, "get", get)
    monkeypatch.setattr(lai.jobs_config, "ai_api_base", lambda: "http://localhost:1234/v1")
    monkeypatch.setattr(lai, "_load_cache", {"at": None, "value": None})
    monkeypatch.setattr(lai.jobs_ai, "health", lambda: (True, ["google/gemma-4-12b-qat"]))
    app = Flask(__name__)
    app.register_blueprint(lai.local_ai_bp)
    c = app.test_client()
    c.fake = fake
    return c


def auth(user_id=1, email="zweetztuph@gmail.com"):
    token = jwt.encode({"sub": str(user_id), "email": email, "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
                       SECRET, algorithm="HS256")
    return {"Authorization": f"Bearer {token}"}


BODY = {"prompt": "You sort Michael's Gmail.", "emails": "---EMAIL-1---\nID: t1\n\n---EMAIL-2---\nID: t2\n",
        "ids": ["t1", "t2"]}


def test_only_the_inbox_owner_can_use_it(client):
    assert client.get("/jobs/local-ai/health").status_code == 401
    assert client.get("/jobs/local-ai/health", headers=auth(2, "ashley@example.com")).status_code == 403
    health = client.get("/jobs/local-ai/health", headers=auth()).get_json()
    assert health["ok"] is True and health["model_ready"] is True
    assert health["parallel"] == lai.PARALLEL and health["running"] == 0 and health["busy"] is False
    assert health["context"] == 32768 and health["loaded"] is True


def test_sort_returns_one_clean_action_per_email(client):
    out = client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth()).get_json()
    assert [a["id"] for a in out["actions"]] == ["t1", "t2"], "invented ids are dropped"
    assert out["actions"][0] == {"id": "t1", "labels": ["A. Read"], "importance": "high",
                                 "personal": True, "archive_ok": False}
    assert out["missing"] == []
    sent = client.fake.requests[0]["json"]
    schema = sent["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["actions"]["minItems"] == 2
    item = schema["properties"]["actions"]["items"]
    assert item["properties"]["id"]["enum"] == ["t1", "t2"]
    assert "summary" not in item["properties"] and "summary" not in schema["properties"], \
        "no summaries: the dashboard shows each email's own text"
    assert sent["max_tokens"] <= 200 + 100 * 2
    assert sent["messages"][0]["content"] == BODY["prompt"]
    assert client.fake.requests[0]["timeout"] < 100, "must finish inside Cloudflare's 100 s"


def test_limits_on_what_one_call_may_carry(client):
    too_many = {**BODY, "ids": [f"t{i}" for i in range(20)]}
    assert client.post("/jobs/local-ai/inbox/sort", json=too_many, headers=auth()).status_code == 413
    assert client.post("/jobs/local-ai/inbox/sort", json={"prompt": "x"}, headers=auth()).status_code == 400


@pytest.mark.parametrize("mode,code,words", [
    ("down", "lmstudio_down", "LM Studio isn't answering"),
    ("slow", "timeout", "took too long"),
    ("thinking", "cut_off", "Reasoning"),
])
def test_failures_say_what_to_do_and_never_502(client, mode, code, words):
    client.fake.mode = mode
    r = client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth())
    assert r.status_code == 424
    assert r.get_json()["code"] == code and words in r.get_json()["error"]


def test_several_calls_run_at_once_and_one_more_waits(client, monkeypatch):
    monkeypatch.setattr(lai, "_slots", lai._Slots(3))
    client.fake.mode = "hold"
    results = []

    def sort():
        results.append(client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth()).status_code)

    threads = [threading.Thread(target=sort) for _ in range(3)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    while client.fake.in_flight < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.fake.in_flight == 3, "three calls reach LM Studio together"
    assert client.get("/jobs/local-ai/health", headers=auth()).get_json()["busy"] is True
    r = client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth())
    assert r.status_code == 409 and r.get_json()["code"] == "busy", "a fourth finds every slot taken"
    client.fake.release.set()
    for t in threads:
        t.join(5)
    assert results == [200, 200, 200] and client.fake.most_at_once == 3
    assert lai._slots.used == 0, "every slot is given back"
    client.fake.mode = "ok"
    assert client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth()).status_code == 200


def test_a_failed_call_gives_its_slot_back(client, monkeypatch):
    monkeypatch.setattr(lai, "_slots", lai._Slots(1))
    client.fake.mode = "down"
    assert client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth()).status_code == 424
    client.fake.mode = "ok"
    assert client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth()).status_code == 200


@pytest.mark.parametrize("value,expected", [(None, 4), ("2", 2), ("0", 1), ("99", 8), ("lots", 4)])
def test_parallel_setting(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("INBOX_AI_PARALLEL", raising=False)
    else:
        monkeypatch.setenv("INBOX_AI_PARALLEL", value)
    assert lai._parallel_setting() == expected


def test_summarize_writes_the_batch_note(client):
    out = client.post("/jobs/local-ai/inbox/summarize", json={"lines": ["Mom: Sunday dinner (high)"]},
                      headers=auth()).get_json()
    assert out == {"summary": "Mom needs an answer about Sunday."}


def test_health_reports_how_lm_studio_has_the_model_loaded(client, monkeypatch):
    monkeypatch.setattr(lai, "_slots", lai._Slots(4))
    client.fake.models = (200, lm_models(context=8192, parallel=2))
    h = client.get("/jobs/local-ai/health", headers=auth()).get_json()
    assert (h["context"], h["parallel"], h["loaded"]) == (8192, 2, True), "never more calls than LM Studio takes"

    client.fake.models = (200, lm_models(loaded=False))
    h = client.get("/jobs/local-ai/health", headers=auth()).get_json()
    assert (h["context"], h["parallel"], h["loaded"]) == (None, 4, False)

    client.fake.models = (404, {"error": "Unexpected endpoint"})   # LM Studio before 0.4
    h = client.get("/jobs/local-ai/health", headers=auth()).get_json()
    assert (h["context"], h["parallel"], h["loaded"]) == (None, 4, None) and h["ok"] is True


@pytest.mark.parametrize("mode,code,words", [
    ("context_full", "context_full", "ran out of context"),
    ("context_small", "context_small", "(32,768 tokens)"),
    ("html_500", "lmstudio_failed", "HTTP 500: Error Internal Server Error"),
])
def test_lm_studio_errors_come_back_as_codes_the_page_can_act_on(client, mode, code, words):
    client.fake.mode = mode
    r = client.post("/jobs/local-ai/inbox/sort", json=BODY, headers=auth())
    out = r.get_json()
    assert r.status_code == 424 and out["code"] == code
    assert words in out["error"] and "<" not in out["error"] and "\n" not in out["error"]
    assert lai._slots.used == 0
