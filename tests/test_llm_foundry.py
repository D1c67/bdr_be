"""Microsoft Foundry routing and rate-limit handling (2026-12-21).

Invariants pinned here:

  routing     the `foundry` target routes every feature to provider
              "foundry" on the target's deployment; box pins are ignored but
              "off" still disables a feature; AI Estimating moves to
              FOUNDRY_PLANS_MODEL only while Foundry is live and that is set,
              else stays on OpenAI; is_configured needs URL + key + model.
  transport   Responses API; max_output_tokens = limit + reasoning headroom;
              reasoning effort from FOUNDRY_REASONING_EFFORT; strict schema,
              and a 400 on the schema retries once as plain JSON with the
              schema in the instructions; a PDF the deployment refuses is
              re-sent as locally extracted text.
  rate limit  a 429 waits (Retry-After) and resends, logging the waits; past
              the tier's budget it raises LlmRateLimited, which classifies as
              rate_limited and IS an LlmBusy; an out-of-credit 429 is never
              waited on; the Foundry bucket paces admissions, keeps the
              interactive reserve away from background tiers, and re-syncs
              from x-ratelimit-remaining-tokens.
  queue       a rate-limited job is requeued without spending an attempt.
  pricing     gpt-6.2-sol / gpt-6.3-astra rows; LLM_PRICES_JSON overrides.
  config      Foundry settings are validated at boot.
"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.core.config import Settings
from app.services import llm, llm_errors, llm_gate, llm_pricing, llm_ratelimit, llm_target

FOUNDRY_URL = "https://g3-ai.openai.azure.com/openai/v1"


def _s(**over) -> Settings:
    base = dict(
        _env_file=None,
        openai_api_key="o-key",
        anthropic_api_key="a-key",
        full_self_hosted_llms_enabled=True,
        self_hosted_llm_target="foundry",
        self_hosted_llm_foundry_base_url=FOUNDRY_URL,
        self_hosted_llm_foundry_api_key="f-key",
        self_hosted_llm_foundry_model="gpt-6.2-sol",
        plans_reader_enabled=True,
    )
    base.update(over)
    return Settings(**base)


def _resp(text="", *, usage=None, status="completed", reason=None):
    return SimpleNamespace(
        id="resp_1",
        status=status,
        incomplete_details=SimpleNamespace(reason=reason) if reason else None,
        output_text=text,
        output=[],
        usage=usage,
    )


def _http_error(cls, status, *, headers=None, body=None, message="err"):
    request = httpx.Request("POST", FOUNDRY_URL + "/responses")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return cls(message, response=response, body=body)


def _rate_limited(retry_after="1"):
    return _http_error(openai.RateLimitError, 429, headers={"retry-after": retry_after})


class FakeFoundry:
    """responses.create plus with_raw_response.create (headers + parse)."""

    def __init__(self, *items, headers=None):
        self.queue = list(items)
        self.calls: list[dict] = []
        self.headers = headers or {}
        raw = SimpleNamespace(create=self._raw_create)
        self.responses = SimpleNamespace(create=self._create, with_raw_response=raw)

    def _next(self, kwargs):
        self.calls.append(kwargs)
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def _create(self, **kwargs):
        return self._next(kwargs)

    def _raw_create(self, **kwargs):
        resp = self._next(kwargs)
        return SimpleNamespace(headers=self.headers, parse=lambda: resp)

    def with_options(self, **kw):
        return self


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


@pytest.fixture
def env(monkeypatch):
    """Fake clock (no real sleeping), captured call-log rows, fresh buckets."""
    llm_gate.reset_gates()
    llm_ratelimit.reset()
    llm_target.reset()
    clock = Clock()
    monkeypatch.setattr(llm_ratelimit.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(llm_ratelimit.time, "sleep", clock.sleep)
    monkeypatch.setattr(llm_ratelimit.random, "uniform", lambda a, b: 0.0)
    rows: list[dict] = []
    monkeypatch.setattr(llm_gate, "log_call", lambda **kw: rows.append(kw))
    yield SimpleNamespace(clock=clock, rows=rows)
    llm_gate.reset_gates()
    llm_ratelimit.reset()


def _install(monkeypatch, client):
    monkeypatch.setattr(llm, "_client_for", lambda route, settings: client)
    return client


# ── Routing ──────────────────────────────────────────────────────────────────


def test_foundry_target_routes_every_pool_feature_to_foundry():
    s = _s(self_hosted_boq_model="qwen-3.5-4b", self_hosted_translate_model="off")
    route = llm.resolve("boq", s)
    assert route.provider == "foundry"
    assert route.model == "gpt-6.2-sol"  # the box pin is ignored on Foundry
    assert route.base_url == FOUNDRY_URL and route.api_key == "f-key"
    assert llm.resolve("translate", s).model == ""  # "off" still switches it off
    assert not llm.is_configured("translate", s)
    assert llm.is_configured("proposal", s)
    assert llm.active_model("proposal", s) == "foundry:gpt-6.2-sol"


def test_foundry_needs_a_key():
    s = _s(self_hosted_llm_foundry_api_key="")
    assert not llm.is_configured("proposal", s)
    with pytest.raises(llm.LlmNotConfigured, match="API key"):
        llm._require_route("proposal", s)


def test_ai_estimating_moves_to_foundry_only_with_a_plans_deployment():
    s = _s()
    assert llm.resolve("plans_main", s).provider == "openai"
    assert llm.plans_model(s) == "gpt-6-astra"
    s = _s(foundry_plans_model="gpt-6.3-astra")
    route = llm.resolve("plans_sub", s)
    assert (route.provider, route.model) == ("foundry", "gpt-6.3-astra")
    assert llm.plans_model(s) == "gpt-6.3-astra"
    # A box target never takes AI Estimating, plans deployment or not.
    box = _s(
        foundry_plans_model="gpt-6.3-astra",
        self_hosted_llm_target="ec2",
        self_hosted_llm_ec2_base_url="https://llm.example.com/v1",
        self_hosted_llm_ec2_model="qwen",
    )
    assert llm.resolve("plans_main", box).provider == "openai"


def test_settings_override_to_foundry_moves_features(monkeypatch):
    s = _s(
        self_hosted_llm_target="ec2",
        self_hosted_llm_ec2_base_url="https://llm.example.com/v1",
        self_hosted_llm_ec2_model="qwen",
        self_hosted_proposal_model="qwen",
        foundry_plans_model="gpt-6.3-astra",
    )
    assert llm.resolve("proposal", s).provider == "self_hosted"
    llm_target._set_memory("foundry")
    try:
        assert llm.resolve("proposal", s).provider == "foundry"
        assert llm.resolve("proposal", s).model == "gpt-6.2-sol"
        assert llm.resolve("plans_chat", s).model == "gpt-6.3-astra"
    finally:
        llm_target.reset()


def test_target_problem_and_options():
    s = _s()
    assert llm_target.target_problem("foundry", s) is None
    assert "key" in llm_target.target_problem("foundry", _s(self_hosted_llm_foundry_api_key=""))
    assert "deployment" in llm_target.target_problem("foundry", _s(self_hosted_llm_foundry_model=""))
    assert llm_target.TARGET_INFO["foundry"]["label"] == "Microsoft Foundry"


# ── Transport ────────────────────────────────────────────────────────────────


SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "string"}},
    "required": ["a"],
    "additionalProperties": False,
}


def test_json_call_shape(monkeypatch, env):
    client = _install(monkeypatch, FakeFoundry(_resp('{"a": "x"}')))
    out = llm.complete_json(
        "proposal",
        system="sys",
        messages=[{"role": "user", "content": "hi"}],
        schema=SCHEMA,
        schema_name="thing",
        max_tokens=1000,
        settings=_s(),
    )
    assert out == {"a": "x"}
    [call] = client.calls
    assert call["model"] == "gpt-6.2-sol"
    assert call["max_output_tokens"] == 1000 + 8000
    assert call["reasoning"] == {"effort": "low"}
    assert call["text"]["format"]["strict"] is True
    assert call["instructions"] == "sys"
    [row] = env.rows
    assert row["provider"] == "foundry" and row["ok"] is True
    assert row["rate_limit_waits"] is None and row["rate_limit_wait_ms"] is None


def test_strict_schema_rejection_retries_as_plain_json(monkeypatch, env):
    bad = _http_error(openai.BadRequestError, 400, message="Invalid schema")
    client = _install(monkeypatch, FakeFoundry(bad, _resp('{"a": "y"}')))
    out = llm.complete_json(
        "proposal", system="sys", messages=[{"role": "user", "content": "hi"}],
        schema=SCHEMA, settings=_s(),
    )
    assert out == {"a": "y"}
    first, second = client.calls
    assert "text" in first and "text" not in second
    assert "JSON Schema" in second["instructions"]


def test_default_output_limit_is_always_explicit(monkeypatch, env):
    client = _install(monkeypatch, FakeFoundry(_resp("hello")))
    llm.complete_text("translate", system="s", messages=[{"role": "user", "content": "x"}], settings=_s())
    assert client.calls[0]["max_output_tokens"] == llm._DEFAULT_MAX_TOKENS + 8000


def test_pdf_refused_by_deployment_falls_back_to_text(monkeypatch, env):
    bad = _http_error(openai.BadRequestError, 400, message="file input not supported")
    client = _install(monkeypatch, FakeFoundry(bad, bad, _resp('{"a": "z"}')))
    monkeypatch.setattr(llm, "_pdf_to_text", lambda b: "TOTAL $5")
    out = llm.complete_pdf_json(
        "quote_pdf", prompt="price?", pdf_bytes=b"%PDF", filename="q.pdf",
        schema=SCHEMA, schema_name="q", settings=_s(),
    )
    assert out == {"a": "z"}
    assert client.calls[0]["input"][0]["content"][0]["type"] == "input_file"
    assert "TOTAL $5" in client.calls[-1]["input"]


def test_parts_route_through_foundry_with_plans_deployment(monkeypatch, env):
    client = _install(monkeypatch, FakeFoundry(_resp('{"a": "p"}')))
    result = llm.complete_parts(
        "plans_sub",
        system="s",
        parts=[{"type": "input_text", "text": "ledger"}],
        schema=SCHEMA,
        settings=_s(foundry_plans_model="gpt-6.3-astra"),
    )
    assert result.parsed == {"a": "p"} and result.model == "gpt-6.3-astra"
    call = client.calls[0]
    assert call["model"] == "gpt-6.3-astra"
    assert call["reasoning"] == {"effort": "medium"}  # PLANS_READER_REASONING_EFFORT
    assert call["max_output_tokens"] == llm._DEFAULT_MAX_TOKENS + 8000


# ── Rate limits ──────────────────────────────────────────────────────────────


def test_429_waits_and_resends(monkeypatch, env):
    client = _install(monkeypatch, FakeFoundry(_rate_limited("3"), _rate_limited("2"), _resp("ok")))
    out = llm.complete_text("translate", system="s", messages=[{"role": "user", "content": "x"}], settings=_s())
    assert out == "ok"
    assert len(client.calls) == 3
    [row] = env.rows
    assert row["ok"] is True
    assert row["rate_limit_waits"] == 2
    assert row["rate_limit_wait_ms"] >= 5000


def test_429_past_budget_raises_rate_limited_busy(monkeypatch, env):
    errors = [_rate_limited("50") for _ in range(10)]
    _install(monkeypatch, FakeFoundry(*errors))
    s = _s(llm_rate_limit_max_wait_interactive_seconds=120)
    with pytest.raises(llm_ratelimit.LlmRateLimited) as info:
        llm.complete_text("translate", system="s", messages=[{"role": "user", "content": "x"}], settings=s)
    exc = info.value
    assert isinstance(exc, llm_gate.LlmBusy)
    assert llm_errors.classify(exc) == llm_errors.KIND_RATE_LIMITED
    assert llm_errors.is_transient(exc)
    assert "Microsoft Foundry" in llm_errors.user_message(exc, "foundry:gpt-6.2-sol")
    [row] = env.rows
    assert row["ok"] is False and row["rate_limit_waits"] == 3


def test_background_tier_waits_longer(monkeypatch, env):
    errors = [_rate_limited("50") for _ in range(10)] + [_resp("late")]
    client = _install(monkeypatch, FakeFoundry(*errors))
    s = _s(llm_rate_limit_max_wait_background_seconds=600)
    with llm_gate.tier(llm_gate.TIER_JOB):
        out = llm.complete_text("translate", system="s", messages=[{"role": "user", "content": "x"}], settings=s)
    assert out == "late" and len(client.calls) == 11


def test_out_of_credit_429_is_not_waited_on(monkeypatch, env):
    quota = _http_error(
        openai.RateLimitError, 429,
        body={"code": "insufficient_quota", "message": "You exceeded your current quota"},
    )
    client = _install(monkeypatch, FakeFoundry(quota))
    with pytest.raises(openai.RateLimitError):
        llm.complete_text("translate", system="s", messages=[{"role": "user", "content": "x"}], settings=_s())
    assert len(client.calls) == 1 and env.clock.slept == []


def test_openai_direct_429_also_waits(monkeypatch, env):
    client = _install(monkeypatch, FakeFoundry(_rate_limited("1"), _resp("fine")))
    s = Settings(_env_file=None, openai_api_key="o-key")
    out = llm.complete_text("proposal", system="s", messages=[{"role": "user", "content": "x"}], settings=s)
    assert out == "fine" and len(client.calls) == 2


def test_retry_after_parsing():
    assert llm_ratelimit.retry_after_seconds(
        _http_error(openai.RateLimitError, 429, headers={"retry-after-ms": "1500"})
    ) == 1.5
    assert llm_ratelimit.retry_after_seconds(_rate_limited("7")) == 7.0
    assert llm_ratelimit.retry_after_seconds(_rate_limited("9999")) == 120.0
    no_hint = _http_error(openai.RateLimitError, 429)
    assert llm_ratelimit.retry_after_seconds(no_hint) is None


def test_bucket_paces_admissions(env):
    s = _s(foundry_tokens_per_minute=60_000, foundry_interactive_reserve_fraction=0.0)
    kw = dict(base_url=FOUNDRY_URL, model="gpt-6.2-sol", tier="interactive", s=s)
    deadline = env.clock.t + 600
    assert llm_ratelimit.admit(estimate=30_000, deadline=deadline, **kw) == 0.0
    assert llm_ratelimit.admit(estimate=30_000, deadline=deadline, **kw) == 0.0
    # Bucket empty: 30k tokens refill at 1k/s, so the next 30k waits ~30 s.
    waited = llm_ratelimit.admit(estimate=30_000, deadline=deadline, **kw)
    assert 29.0 <= waited <= 31.0


def test_oversized_request_reserves_half_the_bucket(env):
    s = _s(foundry_tokens_per_minute=60_000, foundry_interactive_reserve_fraction=0.0)
    kw = dict(base_url=FOUNDRY_URL, model="gpt-6.2-sol", tier="interactive", s=s)
    deadline = env.clock.t + 600
    # Bigger than the whole bucket: admitted against half of it, at once ...
    assert llm_ratelimit.admit(estimate=500_000, deadline=deadline, **kw) == 0.0
    # ... and the other half is still there for the next call.
    assert llm_ratelimit.admit(estimate=30_000, deadline=deadline, **kw) == 0.0


def test_background_cannot_use_interactive_reserve(env):
    s = _s(foundry_tokens_per_minute=100_000, foundry_interactive_reserve_fraction=0.2)
    common = dict(base_url=FOUNDRY_URL, model="gpt-6.2-sol", s=s)
    deadline = env.clock.t + 600
    # 80k usable by background; one call reserves at most half of it.
    assert llm_ratelimit.admit(estimate=40_000, tier="job", deadline=deadline, **common) == 0.0
    assert llm_ratelimit.admit(estimate=40_000, tier="job", deadline=deadline, **common) == 0.0
    # 20k left = exactly the reserve: interactive gets in at once ...
    assert llm_ratelimit.admit(estimate=10_000, tier="interactive", deadline=deadline, **common) == 0.0
    # ... while a background call must wait for the refill.
    assert llm_ratelimit.admit(estimate=10_000, tier="job", deadline=deadline, **common) > 0


def test_pacing_past_deadline_raises(env):
    s = _s(foundry_tokens_per_minute=60_000)
    kw = dict(base_url=FOUNDRY_URL, model="gpt-6.2-sol", tier="interactive", s=s)
    llm_ratelimit.admit(estimate=30_000, deadline=env.clock.t + 600, **kw)
    llm_ratelimit.admit(estimate=30_000, deadline=env.clock.t + 600, **kw)
    with pytest.raises(llm_ratelimit.LlmRateLimited):
        llm_ratelimit.admit(estimate=30_000, deadline=env.clock.t + 5, **kw)


def test_observe_lowers_bucket_from_server_header(env):
    s = _s(foundry_tokens_per_minute=60_000, foundry_interactive_reserve_fraction=0.0)
    kw = dict(base_url=FOUNDRY_URL, model="gpt-6.2-sol", s=s)
    llm_ratelimit.observe(headers={"x-ratelimit-remaining-tokens": "0"}, **kw)
    waited = llm_ratelimit.admit(estimate=6_000, tier="interactive", deadline=env.clock.t + 600, **kw)
    assert 5.0 <= waited <= 7.0


def test_plans_deployment_has_its_own_quota():
    s = _s(foundry_plans_model="gpt-6.3-astra", foundry_plans_tokens_per_minute=2_000_000)
    assert llm_ratelimit.tokens_per_minute("gpt-6.3-astra", s) == 2_000_000
    assert llm_ratelimit.tokens_per_minute("gpt-6.2-sol", s) == 1_000_000


def test_estimate_counts_text_images_files_and_output():
    est = llm_ratelimit.estimate_request_tokens(
        "x" * 400,
        [{"type": "input_image", "image_url": "data:image/png;base64," + "A" * 10_000}],
        max_output_tokens=1000,
    )
    assert est == 100 + 1_600 + 1000


# ── Queue ────────────────────────────────────────────────────────────────────


def test_rate_limited_job_requeues_without_spending_an_attempt(monkeypatch):
    from tests.test_llm_queue import NOW, _queue_env, _raiser, _record_spec, _running_row
    from app.services import llm_queue as lq

    db = _queue_env(monkeypatch)
    monkeypatch.setattr(lq, "_now", lambda: NOW)
    job = _running_row(db, job_id="j9", target="a1", attempts=6)  # past every retry delay
    spec, _, marks = _record_spec(run=_raiser(llm_ratelimit.LlmRateLimited()))
    monkeypatch.setattr(lq, "_spec", lambda jt: spec)
    lq._execute(job)
    row = db.tables["llm_jobs"][0]
    assert row["status"] == "queued"
    assert row["attempts"] == 5
    assert row["error_kind"] == "rate_limited"
    assert row["next_attempt_at"] == (NOW + timedelta(seconds=60)).isoformat()
    assert marks == [("a1", {"status": "pending", "error": None})]


# ── Pricing and config ───────────────────────────────────────────────────────


def test_foundry_price_rows():
    from app.services.llm import LlmUsage

    assert llm_pricing.cost_for("gpt-6.2-sol", LlmUsage(1_000_000, 0, 1_000_000, 0)) == Decimal("12.000000")
    assert llm_pricing.price_for("gpt-6.3-astra").output == Decimal("50")


def test_price_overrides_json(monkeypatch):
    raw = '{"my-sol-deploy": {"input": 1.5, "cached_input": 0.15, "output": 9}}'
    monkeypatch.setattr(
        "app.core.config.get_settings", lambda: Settings(_env_file=None, llm_prices_json=raw)
    )
    price = llm_pricing.price_for("my-sol-deploy")
    assert price is not None and price.input == Decimal("1.5") and price.output == Decimal("9")
    with pytest.raises(ValueError):
        llm_pricing.parse_price_overrides('{"x": {"input": 1}}')  # output missing
    with pytest.raises(ValueError):
        llm_pricing.parse_price_overrides('{"x": {"input": 1, "output": 2, "bogus": 3}}')


@pytest.mark.parametrize(
    "over",
    [
        {"self_hosted_llm_foundry_base_url": "http://plain.example.com/openai/v1"},
        {"foundry_reasoning_effort": "none"},
        {"foundry_tokens_per_minute": 500},
        {"foundry_interactive_reserve_fraction": 0.9},
        {"llm_prices_json": "{not json"},
    ],
)
def test_bad_foundry_config_refuses_to_boot(over):
    with pytest.raises(ValueError):
        _s(**over)


def test_observe_can_raise_the_bucket(env):
    s = _s(foundry_tokens_per_minute=60_000, foundry_interactive_reserve_fraction=0.0)
    kw = dict(base_url=FOUNDRY_URL, model="gpt-6.2-sol", s=s)
    deadline = env.clock.t + 600
    llm_ratelimit.admit(estimate=30_000, tier="interactive", deadline=deadline, **kw)
    llm_ratelimit.admit(estimate=30_000, tier="interactive", deadline=deadline, **kw)
    # Our estimates ran high: the server says most of the minute is unused.
    llm_ratelimit.observe(headers={"x-ratelimit-remaining-tokens": "55000"}, **kw)
    assert llm_ratelimit.admit(estimate=30_000, tier="interactive", deadline=deadline, **kw) == 0.0


def test_go_duration_reset_headers():
    exc = _http_error(
        openai.RateLimitError, 429,
        headers={"x-ratelimit-reset-tokens": "1m30s", "x-ratelimit-reset-requests": "120ms"},
    )
    assert llm_ratelimit.retry_after_seconds(exc) == 90.0
    assert llm_ratelimit._seconds("6m0s") == 360.0
    assert llm_ratelimit._seconds("nonsense") is None


def test_pipeline_tier_has_its_own_short_budget(monkeypatch, env):
    errors = [_rate_limited("20") for _ in range(5)]
    client = _install(monkeypatch, FakeFoundry(*errors))
    s = _s(llm_rate_limit_max_wait_pipeline_seconds=30)
    with llm_gate.tier(llm_gate.TIER_PIPELINE), pytest.raises(llm_ratelimit.LlmRateLimited):
        llm.complete_text("translate", system="s", messages=[{"role": "user", "content": "x"}], settings=s)
    assert len(client.calls) == 2  # 20 s waited, the next 20 s would pass 30 s


def test_rfp_lease_covers_foundry_call_and_pipeline_wait():
    s = _s(
        llm_background_wait_seconds=180,
        foundry_timeout_seconds=400,
        llm_rate_limit_max_wait_pipeline_seconds=30,
    )
    assert s.rfp_email_ingestion_lease_seconds >= 180 + 30 + 400


def test_pasted_foundry_values_are_trimmed():
    s = _s(
        self_hosted_llm_foundry_api_key="f-key \n",
        self_hosted_llm_foundry_model=" gpt-6.2-sol ",
        foundry_plans_model="gpt-6.3-astra\n",
        foundry_reasoning_effort="Low ",
    )
    assert s.self_hosted_llm_foundry_api_key == "f-key"
    assert s.self_hosted_llm_foundry_model == "gpt-6.2-sol"
    assert s.foundry_plans_model == "gpt-6.3-astra"
    assert s.foundry_reasoning_effort == "low"


@pytest.mark.parametrize(
    "given",
    [
        "https://r.openai.azure.com",
        "https://r.openai.azure.com/",
        "https://r.openai.azure.com/openai",
        "https://r.openai.azure.com/openai/v1",
        "https://r.openai.azure.com/openai/v1/",
        "https://r.openai.azure.com/openai/v1/responses",
        "https://r.openai.azure.com/openai/responses?api-version=2025-04-01-preview",
    ],
)
def test_portal_endpoint_gets_the_v1_path(given):
    assert _s(self_hosted_llm_foundry_base_url=given).self_hosted_llm_foundry_base_url == (
        "https://r.openai.azure.com/openai/v1"
    )


def test_project_endpoint_reduces_to_the_resource_v1():
    s = _s(self_hosted_llm_foundry_base_url="https://r.services.ai.azure.com/api/projects/p/openai/v1/responses")
    assert s.self_hosted_llm_foundry_base_url == "https://r.services.ai.azure.com/openai/v1"


def test_gateway_host_keeps_its_path():
    s = _s(self_hosted_llm_foundry_base_url="https://gw.example.com/foundry/openai/v1")
    assert s.self_hosted_llm_foundry_base_url == "https://gw.example.com/foundry/openai/v1"
