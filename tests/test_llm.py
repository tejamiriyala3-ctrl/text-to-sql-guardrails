"""Step 4 tests: the shared LLM layer. No network: a fake OpenAI client stands in."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import openai
import pytest
from pydantic import BaseModel, ConfigDict

from text2sql.llm import (
    FakeLLM,
    FreeModel,
    LLMAuthError,
    LLMError,
    OpenRouterLLM,
    QuotaExhausted,
    RateLimitedEverywhere,
    ResponseCache,
    discover_free_models,
    get_openrouter_key,
    parse_json_reply,
    select_free_models,
)
import text2sql.llm.openrouter as openrouter_mod


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int


# ------------------------------------------------------------------ JSON parsing
@pytest.mark.parametrize("text", [
    '{"value": 3}',
    '```json\n{"value": 3}\n```',
    'Sure! Here is the JSON: {"value": 3} Hope that helps.',
])
def test_parse_json_reply_tolerates_fences_and_prose(text):
    assert parse_json_reply(text, Answer).value == 3


@pytest.mark.parametrize("text, msg", [
    ("", "empty"), ("no json here", "no JSON"), ('{"value": }', "invalid JSON"),
    ('{"value": "x"}', "does not match"), ('{"value": 1, "extra": 2}', "does not match"),
])
def test_parse_json_reply_rejects_bad_replies(text, msg):
    with pytest.raises(ValueError, match=msg):
        parse_json_reply(text, Answer)


# ------------------------------------------------------------------ model discovery
def _entry(mid, params, prompt="0", completion="0", ctx=1000, **extra):
    return {"id": mid, "pricing": {"prompt": prompt, "completion": completion},
            "supported_parameters": params, "context_length": ctx, **extra}


def test_select_free_models_filters_and_orders():
    entries = [
        _entry("a/paid", ["structured_outputs", "response_format"]),               # not :free
        _entry("b/sneaky:free", ["response_format"], prompt="0.000001"),            # priced
        _entry("~c/alias:free", ["response_format"]),                               # alias id
        _entry("d/alias2:free", ["response_format"], alias_target="d/real:free"),   # alias
        _entry("e/old:free", ["response_format"], expiration_date="2020-01-01"),    # expired
        _entry("f/none:free", ["temperature"]),                                     # no JSON route
        _entry("g/tool:free", ["tools"], ctx=9000),
        _entry("h/obj:free", ["response_format"], ctx=10),
        _entry("i/schema-small:free", ["structured_outputs", "response_format"], ctx=5),
        _entry("j/schema-big:free", ["structured_outputs", "response_format"], ctx=500),
    ]
    got = select_free_models(entries)
    assert [(m.id, m.mode) for m in got] == [
        ("j/schema-big:free", "json_schema"), ("i/schema-small:free", "json_schema"),
        ("h/obj:free", "json_object"), ("g/tool:free", "tool"),
    ]


def test_discovery_is_cached(tmp_path):
    calls = []

    def fetch():
        calls.append(1)
        return [_entry("x/y:free", ["tools"])]

    path = tmp_path / "models.json"
    assert discover_free_models(path, fetch=fetch)[0].id == "x/y:free"
    assert discover_free_models(path, fetch=fetch)[0].id == "x/y:free"
    assert len(calls) == 1


# ------------------------------------------------------------------ the key policy
def test_only_one_account_key_is_ever_used(monkeypatch):
    monkeypatch.setattr(openrouter_mod, "load_dotenv", lambda: None)
    for var in ("OPENROUTER_API_KEY", "OPENROUTER_API_KEY_1", "OPENROUTER_API_KEY_2"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY_2", "second-account")
    with pytest.raises(LLMAuthError):  # the second account's key is never a fallback
        get_openrouter_key()
    monkeypatch.setenv("OPENROUTER_API_KEY_1", "first")
    assert get_openrouter_key() == "first"
    monkeypatch.setenv("OPENROUTER_API_KEY", "primary")
    assert get_openrouter_key() == "primary"


# ------------------------------------------------------------------ fallback chain
def _status_error(cls, code):
    req = httpx.Request("POST", "https://openrouter.ai/api/v1/chat/completions")
    return cls(f"HTTP {code}", response=httpx.Response(code, request=req), body=None)


def _reply(content=None, model="served/model", tool_args=None):
    tool_calls = None
    if tool_args is not None:
        tool_calls = [SimpleNamespace(function=SimpleNamespace(arguments=tool_args))]
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(model=model, choices=[SimpleNamespace(message=msg)])


class FakeOpenAI:
    """Mimics client.chat.completions.create; `script` maps model id -> reply or exception."""

    def __init__(self, script):
        self.script = script
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        out = self.script[kwargs["model"]]
        if isinstance(out, Exception):
            raise out
        return out


CHAIN = [FreeModel("m1:free", "json_schema", 10), FreeModel("m2:free", "json_object", 10),
         FreeModel("m3:free", "tool", 10), FreeModel("m4:free", "json_object", 10)]


def make(script, tmp_path):
    fake = FakeOpenAI(script)
    llm = OpenRouterLLM(CHAIN, cache=ResponseCache(tmp_path), client=fake, min_interval_s=0)
    return llm, fake


def test_falls_back_through_failures_and_records_attempts(tmp_path):
    llm, fake = make({
        "m1:free": _status_error(openai.RateLimitError, 429),
        "m2:free": _reply("not json at all"),
        "m3:free": _reply(tool_args='{"value": 7}', model="m3-served"),
        "m4:free": _reply('{"value": 99}'),
    }, tmp_path)
    r = llm.complete(purpose="t", system="s", user="u", schema=Answer)
    assert r.value.value == 7 and r.model == "m3-served" and not r.cached
    assert [a.outcome for a in r.attempts] == ["rate_limited", "invalid_json", "ok"]
    assert len(fake.requests) == 3  # m4 never called

    again = llm.complete(purpose="t", system="s", user="u", schema=Answer)
    assert again.cached and again.value.value == 7 and again.model == "m3-served"
    assert len(fake.requests) == 3  # served from the disk cache: no quota spent


def test_request_shape_per_mode(tmp_path):
    llm, fake = make({m.id: _status_error(openai.APIStatusError, 503) for m in CHAIN}, tmp_path)
    with pytest.raises(LLMError, match="All 4 free models failed"):
        llm.complete(purpose="t", system="s", user="u", schema=Answer)
    by_model = {r["model"]: r for r in fake.requests}
    assert by_model["m1:free"]["response_format"]["type"] == "json_schema"
    assert by_model["m1:free"]["extra_body"] == {"provider": {"require_parameters": True}}
    assert by_model["m2:free"]["response_format"] == {"type": "json_object"}
    assert by_model["m3:free"]["tool_choice"]["function"]["name"] == "submit"
    assert all(r["temperature"] == 0 for r in fake.requests)
    assert all('"value"' in r["messages"][0]["content"] for r in fake.requests)  # schema in prompt


def test_auth_error_stops_immediately(tmp_path):
    llm, fake = make({"m1:free": _status_error(openai.AuthenticationError, 401)}, tmp_path)
    with pytest.raises(LLMAuthError):
        llm.complete(purpose="t", system="s", user="u", schema=Answer)
    assert len(fake.requests) == 1


def test_payment_required_stops_immediately(tmp_path):
    llm, fake = make({"m1:free": _status_error(openai.APIStatusError, 402)}, tmp_path)
    with pytest.raises(QuotaExhausted):
        llm.complete(purpose="t", system="s", user="u", schema=Answer)
    assert len(fake.requests) == 1


def test_empty_content_moves_on(tmp_path):
    llm, _ = make({"m1:free": _reply(""), "m2:free": _reply('{"value": 1}')}, tmp_path)
    r = llm.complete(purpose="t", system="s", user="u", schema=Answer)
    assert [a.outcome for a in r.attempts] == ["empty", "ok"]


def test_fake_llm_validates_like_the_real_one():
    fake = FakeLLM(lambda p, s, u: {"value": "not-an-int"})
    with pytest.raises(LLMError):
        fake.complete(purpose="t", system="s", user="u", schema=Answer)
    ok = FakeLLM(lambda p, s, u: '```json\n{"value": 5}\n```')
    assert ok.complete(purpose="t", system="s", user="u", schema=Answer).value.value == 5
    assert ok.calls[0]["purpose"] == "t"


def test_daily_cap_stops_after_consecutive_rate_limits(tmp_path):
    """Account-wide daily cap: every model 429s. Stop after 3, don't sleep through all."""
    llm, fake = make({m.id: _status_error(openai.RateLimitError, 429) for m in CHAIN}, tmp_path)
    with pytest.raises(RateLimitedEverywhere, match="daily free limit"):
        llm.complete(purpose="t", system="s", user="u", schema=Answer)
    assert len(fake.requests) == 3  # m4 never tried


def test_isolated_rate_limits_do_not_trigger_the_daily_cap_stop(tmp_path):
    llm, _ = make({
        "m1:free": _status_error(openai.RateLimitError, 429),
        "m2:free": _status_error(openai.RateLimitError, 429),
        "m3:free": _reply("garbage"),                       # resets the 429 streak
        "m4:free": _reply('{"value": 4}'),
    }, tmp_path)
    assert llm.complete(purpose="t", system="s", user="u", schema=Answer).value.value == 4


def test_hung_model_is_abandoned_after_the_hard_deadline(tmp_path):
    """A server that keeps the connection alive defeats the per-read timeout; the hard
    wall-clock deadline must still move on to the next model."""
    import threading

    release = threading.Event()

    class Hanging(FakeOpenAI):
        def _create(self, **kwargs):
            self.requests.append(kwargs)
            if kwargs["model"] == "m1:free":
                release.wait(5)  # simulates a stalled call
                return _reply('{"value": 1}')
            return _reply('{"value": 2}')

    fake = Hanging({})
    llm = OpenRouterLLM(CHAIN, cache=ResponseCache(tmp_path), client=fake, min_interval_s=0,
                        call_deadline_s=0.3)
    try:
        r = llm.complete(purpose="t", system="s", user="u", schema=Answer)
    finally:
        release.set()
    assert r.value.value == 2
    assert r.attempts[0].outcome == "error" and "hard deadline" in r.attempts[0].detail
