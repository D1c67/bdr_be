"""Unified LLM routing — every AI feature calls its model through here.

Two provider pools, selected by FULL_SELF_HOSTED_LLMS_ENABLED:

- false → 3rd-party SDKs. Which vendor a feature uses is fixed in _FEATURES
  (Anthropic for the document-heavy extractions, OpenAI for the rest); the
  model within that vendor is picked per feature via env (see .env.example).
- true → the self-hosted OpenAI-compatible endpoint (vLLM / Ollama /
  llama.cpp / TGI / LM Studio, behind an EC2 load balancer or on a local
  server). STRICT: while the flag is on, no prompt is ever sent to a
  3rd-party provider. A self-hosted outage or an unset per-feature model
  degrades exactly like a missing API key does today (each caller keeps its
  own graceful fallback) — it never re-routes. The one exception is the
  openai_only features (AI Estimating), which are pinned to OpenAI in BOTH
  modes: a bid set is never sent to a small self-hosted model, so the
  switch leaves them where they are instead of turning them off.

Call sites keep their own gating, retries and domain validation; this module
only resolves the route, speaks the three wire protocols, and normalizes the
result to text or a parsed JSON dict:

- JSON: OpenAI uses strict structured outputs; the self-hosted path requests
  response_format json_schema and retries once without it when the server
  rejects the parameter (older llama.cpp/Ollama builds), with the schema also
  embedded in the system prompt so schema-less servers still comply;
  Anthropic returns JSON-in-text which is tolerantly parsed (fences stripped).
- PDFs: Anthropic document block / OpenAI input_file. The self-hosted path
  extracts text locally with pypdf so the raw file never leaves the server;
  image-only scans yield no text and raise (the caller's manual-entry
  fallback covers it).

Microsoft Foundry (2026-12-21): the `foundry` target of the model-server
switch (services/llm_target) is OpenAI's models hosted by Microsoft, not one
of our boxes and not self-hosted, so it routes as its own provider, "foundry": the Responses API (native
PDFs, images, strict structured outputs, reasoning effort) through an OpenAI
client pointed at the resource's /openai/v1 URL. While it is live it serves
every feature, AI Estimating included when FOUNDRY_PLANS_MODEL names a
deployment (owner decision: GPT-6.3 Astra there, GPT-6.2 Sol everywhere
else). The per-feature SELF_HOSTED_<FEATURE>_MODEL pins name box models and
are ignored on Foundry ("off" still switches a feature off).

Rate limits (services/llm_ratelimit): Foundry calls are paced under the
deployment's tokens-per-minute quota, and on every provider a 429 waits and
resends inside _guarded instead of failing. A call that runs out of patience
raises LlmRateLimited (an LlmBusy), which the queue and the pipelines retry
without spending an attempt.

Security posture: endpoint URLs and keys come only from env (validated at
boot in core/config — https enforced in production, TLS verification on by
default with a private-CA override); nothing here logs prompts, keys, or the
endpoint URL; every self-hosted call carries a bounded timeout.

Usage and cost (0152): every transport reports the provider's token usage
into a per-call box that _guarded reads, so each llm_call_log row carries
input / cached / output / reasoning tokens and the cost from
services/llm_pricing. The complete_* functions keep their return types; a
caller that needs the numbers reads last_usage() / last_cost_usd() right
after the call, in the same thread (they ride a contextvar, so a call made
inside asyncio.to_thread is visible inside that thread only).

AI Estimating (docs/PLANS_READER.md): complete_parts() is the OpenAI
Responses transport with mixed content parts (text, images with a detail
level, PDF files), reasoning effort, tools and tool-call continuation. Its
features (plans_*) are openai_only: plan sets are never sent to a small
self-hosted model, so FULL_SELF_HOSTED_LLMS_ENABLED does not move them; they
keep running on OpenAI with the 3rd-party key (owner decision 2026-10-18,
reversing the earlier "off in self-hosted mode" rule). The only thing that
switches them off by design is their own PLANS_READER_ENABLED flag
(unavailable_reason).
"""

from __future__ import annotations

import contextvars
import io
import json
import logging
import ssl
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable

import httpx
import openai

from app.core.config import HOSTED_LLM_TARGETS, Settings, get_settings
from app.services import llm_target
from app.services import llm_gate
from app.services import llm_pricing
from app.services import llm_ratelimit

logger = logging.getLogger(__name__)

# Self-hosted PDF ingestion caps (text is extracted locally with pypdf).
# The char budget and deadline are enforced DURING extraction (visitor_text),
# not after it — a crafted page packed with millions of tiny text operators
# must not be able to peg a worker for minutes before an after-the-fact cap.
_PDF_MAX_PAGES = 50
_PDF_TEXT_MAX_CHARS = 200_000
_PDF_EXTRACT_MAX_SECONDS = 20.0

# Anthropic requires max_tokens; used when a caller doesn't pass one.
_DEFAULT_MAX_TOKENS = 8192


class LlmNotConfigured(RuntimeError):
    """The resolved provider for a feature is missing its key/URL/model."""


class SelfHostedUnreachable(RuntimeError):
    """The self-hosted endpoint did not respond (connection failed / timed out)."""


class LlmBadOutput(ValueError):
    """The model answered, but unusably (cut off, invalid JSON, wrong shape).

    Distinct from plain ValueError so failure handling can tell "this input
    can never work" (permanent) from "regenerate and it will probably work"
    (transient, retried by the job queue)."""


class LlmBadOutputPermanent(LlmBadOutput):
    """An unusable answer that regenerating the same request will not fix:
    the output token limit cut it off, the content filter stopped it, or the
    model refused. Declared bad_input (llm_errors honors llm_error_kind), so
    the queue fails fast instead of resending a 240k-token AI Estimating
    group up to four times at full input cost. The message is app-authored
    and says what to change."""

    llm_error_kind = "bad_input"


class LlmLeaseLost(RuntimeError):
    """complete_parts refused to send because the queue job running it lost
    its lease (the attempt is stale; another worker may own the job). Declared
    infrastructure: its message is app-authored, and the queue's own fenced
    writes already ignore a stale attempt."""

    llm_error_kind = "infrastructure"


@dataclass(frozen=True)
class LlmUsage:
    """Provider-reported token usage for one call.

    input_tokens INCLUDES cached_tokens and output_tokens INCLUDES
    reasoning_tokens (OpenAI's convention; the Anthropic and self-hosted
    readers normalize to it)."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0

    # Read-only aliases with the field names docs/PLANS_READER.md section 6
    # uses (LlmUsage(input, cached, output, reasoning)), so modules written to
    # the contract and modules written to this class read the same numbers.
    @property
    def input(self) -> int:
        """Alias of input_tokens (includes cached)."""
        return self.input_tokens

    @property
    def cached(self) -> int:
        """Alias of cached_tokens."""
        return self.cached_tokens

    @property
    def output(self) -> int:
        """Alias of output_tokens (includes reasoning)."""
        return self.output_tokens

    @property
    def reasoning(self) -> int:
        """Alias of reasoning_tokens."""
        return self.reasoning_tokens


@dataclass(frozen=True)
class LlmResult:
    """What complete_parts returns.

    parsed: the JSON object when a schema was given and the model answered
    with text (None when it answered with tool calls instead, or no schema).
    tool_calls: [{"call_id", "name", "arguments": dict}] from the response's
    function_call items, in order. usage is zeros when the provider reported
    none. model and cost_usd (llm_pricing.cost_for; None without a price
    row) are extras so callers can record the call without recomputing."""

    parsed: Any
    text: str
    usage: LlmUsage
    response_id: str
    tool_calls: list[dict] = field(default_factory=list)
    model: str = ""
    cost_usd: Decimal | None = None


# Sentinel for SELF_HOSTED_<FEATURE>_MODEL: switch that feature off in
# self-hosted mode even though the live target names a model.
SELF_HOSTED_MODEL_OFF = "off"

PLANS_READER_OFF_MESSAGE = (
    "AI Estimating is switched off on this server (PLANS_READER_ENABLED is false)."
)


@dataclass(frozen=True)
class _Feature:
    # "anthropic" | "openai", or a Settings-reader returning one of those for
    # the features whose vendor is env-selectable (bid_split).
    third_party: str | Callable[[Settings], str]
    tp_model: Callable[[Settings], str]
    sh_model: Callable[[Settings], str]
    # True = pinned to OpenAI: never served by the self-hosted pool, and
    # FULL_SELF_HOSTED_LLMS_ENABLED=true leaves the feature on OpenAI instead
    # of moving it to the box or switching it off.
    openai_only: bool = False
    # The feature's own on/off switch, when it has one. Off = the feature is
    # unavailable by design (unavailable_reason) whatever the providers say,
    # so the health snapshot leaves it out instead of grading it forever.
    switch: Callable[[Settings], bool] | None = None


def _plans_feature() -> _Feature:
    """AI Estimating features: OpenAI only, one model for all four, behind
    the page's own PLANS_READER_ENABLED switch."""
    return _Feature(
        "openai",
        lambda s: s.openai_plans_model,
        lambda s: SELF_HOSTED_MODEL_OFF,
        openai_only=True,
        switch=lambda s: bool(getattr(s, "plans_reader_enabled", False)),
    )


_FEATURES: dict[str, _Feature] = {
    "boq": _Feature(
        "anthropic", lambda s: s.claude_boq_model, lambda s: s.self_hosted_boq_model
    ),
    "estimate": _Feature(
        "anthropic", lambda s: s.claude_estimate_model, lambda s: s.self_hosted_estimate_model
    ),
    "translate": _Feature(
        "anthropic", lambda s: s.claude_translate_model, lambda s: s.self_hosted_translate_model
    ),
    "proposal": _Feature(
        "openai", lambda s: s.openai_proposal_model, lambda s: s.self_hosted_proposal_model
    ),
    "quote_pdf": _Feature(
        "openai", lambda s: s.openai_quote_model, lambda s: s.self_hosted_quote_pdf_model
    ),
    "email_vary": _Feature(
        "openai", lambda s: s.openai_email_model, lambda s: s.self_hosted_email_vary_model
    ),
    "aliases": _Feature(
        "openai", lambda s: s.openai_alias_model, lambda s: s.self_hosted_aliases_model
    ),
    "email_match": _Feature(
        "openai",
        lambda s: s.openai_email_match_model,
        lambda s: s.self_hosted_email_match_model,
    ),
    # Bid File Splitter page classification. The vendor is env-selectable
    # (BID_SPLIT_LLM_PROVIDER: anthropic | openai | self_hosted) rather than
    # fixed: the tool exists to compare models against each other. Vision-only
    # — see complete_images_json.
    "bid_split": _Feature(
        lambda s: s.bid_split_llm_provider,
        lambda s: (
            s.claude_bid_split_model
            if s.bid_split_llm_provider == "anthropic"
            else s.openai_bid_split_model
        ),
        lambda s: s.self_hosted_bid_split_model,
    ),
    # RFP email intake: is this message inviting us to bid? Small JSON answer
    # (yes/no/undetermined + confidence). Waits, never falls back, while the
    # self-hosted box is off (see services/rfp_email_ingest).
    "rfp_classify": _Feature(
        "openai",
        lambda s: s.openai_rfp_classify_model,
        lambda s: s.self_hosted_rfp_classify_model,
    ),
    # RFP field extraction and project matching (services/rfp_match): the two
    # steps after classify, same vendor and the same wait-never-fall-back
    # behavior while the box is off. An empty model setting falls back to the
    # classify model so no new env is required to run them.
    "rfp_extract": _Feature(
        "openai",
        lambda s: s.openai_rfp_extract_model or s.openai_rfp_classify_model,
        lambda s: s.self_hosted_rfp_extract_model or s.self_hosted_rfp_classify_model,
    ),
    "rfp_match": _Feature(
        "openai",
        lambda s: s.openai_rfp_match_model or s.openai_rfp_classify_model,
        lambda s: s.self_hosted_rfp_match_model or s.self_hosted_rfp_classify_model,
    ),
    # AI Estimating (docs/PLANS_READER.md): sub agent group calls, the main
    # consolidation, deliverable modifications and the chat. GPT-6 Astra by
    # default (OPENAI_PLANS_MODEL) in both modes (openai_only).
    "plans_sub": _plans_feature(),
    "plans_main": _plans_feature(),
    "plans_modify": _plans_feature(),
    "plans_chat": _plans_feature(),
}


@dataclass(frozen=True)
class Route:
    provider: str  # "anthropic" | "openai" | "self_hosted" | "foundry"
    model: str
    api_key: str
    base_url: str = ""


def _self_hosted_model(spec: _Feature, s: Settings) -> str:
    """The model a feature uses on the live self-hosted target.

    Per-feature SELF_HOSTED_<FEATURE>_MODEL wins when set (an override, or the
    literal "off" to disable the feature); otherwise the target's own
    SELF_HOSTED_LLM_<TARGET>_MODEL, so flipping SELF_HOSTED_LLM_TARGET moves
    every feature to the new box's model in one line. Empty on both = off.
    """
    explicit = (spec.sh_model(s) or "").strip()
    if explicit.lower() == SELF_HOSTED_MODEL_OFF:
        return ""
    return explicit or s.self_hosted_llm_target_model


def foundry_live(settings: Settings | None = None) -> bool:
    """True when the live model server (env target or the Settings override)
    is Microsoft Foundry and the self-hosted switch is on."""
    s = llm_target.apply(settings or get_settings())
    return bool(s.full_self_hosted_llms_enabled and s.self_hosted_llm_target in HOSTED_LLM_TARGETS)


def _foundry_model(spec: _Feature, s: Settings) -> str:
    """The Foundry deployment a feature uses: the target's own model. The
    per-feature pins name box models and are ignored here; "off" still
    switches the feature off."""
    explicit = (spec.sh_model(s) or "").strip()
    if explicit.lower() == SELF_HOSTED_MODEL_OFF:
        return ""
    return s.self_hosted_llm_target_model


def _pool_route(spec: _Feature, s: Settings) -> Route:
    """The route into the switchable pool: Foundry when it is the live target,
    else the live self-hosted box."""
    if s.self_hosted_llm_target in HOSTED_LLM_TARGETS:
        return Route(
            provider="foundry",
            model=_foundry_model(spec, s),
            api_key=s.self_hosted_llm_api_key,
            base_url=s.self_hosted_llm_base_url,
        )
    return Route(
        provider="self_hosted",
        model=_self_hosted_model(spec, s),
        api_key=s.self_hosted_llm_api_key,
        base_url=s.self_hosted_llm_base_url,
    )


def resolve(feature: str, settings: Settings | None = None) -> Route:
    """Resolve a feature to (provider, model, credentials) from the env, with
    the live box override from Settings (services/llm_target) applied."""
    s = llm_target.apply(settings or get_settings())
    spec = _FEATURES[feature]
    if spec.openai_only:
        # The self-hosted boxes never serve AI Estimating. Foundry does, when
        # it is live and FOUNDRY_PLANS_MODEL names its deployment; otherwise
        # AI Estimating stays on OpenAI direct.
        plans_model = (s.foundry_plans_model or "").strip()
        if foundry_live(s) and plans_model:
            return Route(
                provider="foundry",
                model=plans_model,
                api_key=s.self_hosted_llm_api_key,
                base_url=s.self_hosted_llm_base_url,
            )
        return Route(provider="openai", model=spec.tp_model(s), api_key=s.openai_api_key)
    if s.full_self_hosted_llms_enabled:
        return _pool_route(spec, s)
    provider = spec.third_party(s) if callable(spec.third_party) else spec.third_party
    if provider == "self_hosted":
        # Env-selectable features (bid_split) may opt INTO the self-hosted pool
        # for just themselves while the master switch is off. The switch stays
        # one-way: true forces EVERY feature self-hosted, never the reverse.
        return _pool_route(spec, s)
    if provider == "anthropic":
        return Route(provider="anthropic", model=spec.tp_model(s), api_key=s.anthropic_api_key)
    return Route(provider="openai", model=spec.tp_model(s), api_key=s.openai_api_key)


def unavailable_reason(feature: str, settings: Settings | None = None) -> str | None:
    """Why the feature is switched off by design (its own switch is off,
    e.g. PLANS_READER_ENABLED=false for the plans features), or None. A
    missing key or model is NOT reported here; is_configured covers that."""
    s = llm_target.apply(settings or get_settings())
    spec = _FEATURES[feature]
    if spec.switch is not None and not spec.switch(s):
        return PLANS_READER_OFF_MESSAGE if spec.openai_only else f"The '{feature}' feature is switched off."
    return None


def is_configured(feature: str, settings: Settings | None = None) -> bool:
    """True when the ACTIVE pool can serve this feature. Callers gate on this
    exactly as they used to gate on the vendor API key being present. A
    feature whose own switch is off is False, never an exception."""
    if unavailable_reason(feature, settings) is not None:
        return False
    route = resolve(feature, settings)
    if route.provider == "self_hosted":
        return bool(route.base_url and route.model)
    if route.provider == "foundry":
        return bool(route.base_url and route.api_key and route.model)
    return bool(route.api_key and route.model)


def active_model(feature: str, settings: Settings | None = None) -> str:
    """Model label for DB records / user-facing errors, provider-tagged when
    self-hosted so stored rows show where an answer actually came from.

    Never raises for a feature whose own switch is off: it returns the
    3rd-party model name, because the queue labels a failed job with this
    (llm_queue._JobSpec.model_label) and a raise there would bury the real
    reason under the generic handler-failed text. Use is_configured /
    unavailable_reason to ask whether the feature can run."""
    s = llm_target.apply(settings or get_settings())
    if unavailable_reason(feature, s) is not None:
        return _FEATURES[feature].tp_model(s)
    route = resolve(feature, s)
    if route.provider == "self_hosted":
        return f"self-hosted:{route.model or '(no model set)'}"
    if route.provider == "foundry":
        return f"foundry:{route.model or '(no model set)'}"
    return route.model


def plans_model(settings: Settings | None = None) -> str:
    """The model (or Foundry deployment) AI Estimating calls right now, for
    run records and cost previews: FOUNDRY_PLANS_MODEL while Foundry is live
    and names one, else OPENAI_PLANS_MODEL."""
    return resolve("plans_main", settings).model


def _require_route(feature: str, settings: Settings | None) -> tuple[Route, Settings]:
    s = llm_target.apply(settings or get_settings())
    route = resolve(feature, s)
    if route.provider == "foundry":
        if not route.base_url or not route.api_key:
            raise LlmNotConfigured(
                "Microsoft Foundry is the live model server but its endpoint or "
                "API key is not set (FOUNDRY_BASE_URL / FOUNDRY_API_KEY)."
            )
        if not route.model:
            raise LlmNotConfigured(
                "Microsoft Foundry is the live model server but no deployment is "
                f"set for the '{feature}' feature (FOUNDRY_MODEL)."
            )
    elif route.provider == "self_hosted":
        if not route.base_url:
            raise LlmNotConfigured(
                "Self-hosted LLM mode is enabled but no endpoint URL is set "
                f"(SELF_HOSTED_LLM_TARGET={s.self_hosted_llm_target!r} — set the "
                "matching SELF_HOSTED_LLM_*_BASE_URL)."
            )
        if not route.model:
            raise LlmNotConfigured(
                "Self-hosted LLM mode is enabled but no model is configured for "
                f"this feature (set SELF_HOSTED_LLM_{s.self_hosted_llm_target.upper()}"
                f"_MODEL for the whole target, or SELF_HOSTED_{feature.upper()}_MODEL)."
            )
    elif not route.api_key:
        var = "ANTHROPIC_API_KEY" if route.provider == "anthropic" else "OPENAI_API_KEY"
        raise LlmNotConfigured(f"{var} is not configured on the server.")
    elif not route.model:
        raise LlmNotConfigured(f"No model is configured for the '{feature}' feature.")
    return route, s


# ── Clients ──────────────────────────────────────────────────────────────────

_clients: dict[tuple, Any] = {}


def _client_for(route: Route, settings: Settings) -> Any:
    """Cached SDK client for a route. Key includes everything that shapes the
    client so env changes (tests, restarts of the model server) re-create it."""
    if route.provider in ("anthropic", "openai"):
        key: tuple = (
            route.provider,
            route.api_key,
            settings.third_party_llm_timeout_seconds,
            settings.third_party_llm_max_retries,
        )
    elif route.provider == "foundry":
        key = ("foundry", route.base_url, route.api_key, settings.foundry_timeout_seconds)
    else:
        key = (
            "self_hosted",
            route.base_url,
            route.api_key,
            settings.self_hosted_llm_timeout_seconds,
            settings.self_hosted_llm_verify_tls,
            settings.self_hosted_llm_ca_bundle,
        )
    client = _clients.get(key)
    if client is None:
        client = _clients.setdefault(key, _build_client(route, settings))
    return client


def _build_client(route: Route, settings: Settings) -> Any:
    if route.provider == "anthropic":
        from anthropic import Anthropic

        # Explicit bounds: the SDK defaults (600s read, 2 retries) could
        # outlive the RFP sweep lease; config.py sizes the lease from these.
        return Anthropic(
            api_key=route.api_key,
            timeout=float(settings.third_party_llm_timeout_seconds),
            max_retries=settings.third_party_llm_max_retries,
        )
    if route.provider == "openai":
        return openai.OpenAI(
            api_key=route.api_key,
            timeout=float(settings.third_party_llm_timeout_seconds),
            max_retries=settings.third_party_llm_max_retries,
        )
    if route.provider == "foundry":
        # The Foundry v1 endpoint speaks the plain OpenAI protocol (no
        # api-version, the key as a bearer token). SDK retries are off: a 429
        # is waited out in _guarded (services/llm_ratelimit) where it is
        # paced, logged and bounded, instead of inside the SDK.
        return openai.OpenAI(
            api_key=route.api_key,
            base_url=route.base_url,
            timeout=float(settings.foundry_timeout_seconds),
            max_retries=0,
        )

    # Self-hosted: OpenAI-compatible endpoint. TLS verification stays on unless
    # explicitly disabled; a private CA (internal ALB certs) is the right way
    # to keep verification while using your own PKI.
    verify: ssl.SSLContext | bool
    if settings.self_hosted_llm_ca_bundle:
        verify = ssl.create_default_context(cafile=settings.self_hosted_llm_ca_bundle)
    else:
        verify = settings.self_hosted_llm_verify_tls
    return openai.OpenAI(
        # Many self-hosted servers ignore auth entirely; the SDK still requires
        # a non-empty bearer value.
        api_key=route.api_key or "self-hosted-no-key",
        base_url=route.base_url,
        timeout=float(settings.self_hosted_llm_timeout_seconds),
        http_client=httpx.Client(verify=verify),
    )


def _with_timeout(client: Any, timeout: float | None) -> Any:
    return client.with_options(timeout=timeout) if timeout is not None else client


# ── JSON helpers ─────────────────────────────────────────────────────────────


def parse_json_loose(text: str) -> Any:
    """Tolerantly parse model JSON: strip ``` fences (multi-line or the whole
    reply on one line), accept raw control chars inside strings (strict=False).
    Raises ValueError on non-JSON."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = t[3:]
        stripped = t.lstrip()
        if stripped[:4].lower() == "json":
            t = stripped[4:]
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    try:
        return json.loads(t, strict=False)
    except json.JSONDecodeError as exc:
        raise LlmBadOutput("Model response was not valid JSON. Retry the generation.") from exc


def _schema_hint(system: str, schema: dict | None) -> str:
    """Self-hosted servers may ignore/reject response_format — embed the output
    contract in the system prompt so the model complies regardless."""
    if schema is None:
        return (
            system
            + "\n\nReturn ONLY a single JSON object — no markdown fences, no commentary."
        )
    return (
        system
        + "\n\nReturn ONLY a single JSON object matching this JSON Schema — "
        "no markdown fences, no commentary:\n"
        + json.dumps(schema)
    )


# ── Usage capture ────────────────────────────────────────────────────────────


class _UsageBox:
    """Per-call slot a transport fills with the provider's usage, read back by
    _guarded. A box (not a return value) so the transports keep returning
    plain text and every existing call path stays unchanged."""

    __slots__ = ("usage",)

    def __init__(self) -> None:
        self.usage: LlmUsage | None = None


_usage_box: contextvars.ContextVar[_UsageBox | None] = contextvars.ContextVar(
    "llm_usage_box", default=None
)
_last_usage: contextvars.ContextVar[LlmUsage | None] = contextvars.ContextVar(
    "llm_last_usage", default=None
)
_last_cost: contextvars.ContextVar[Decimal | None] = contextvars.ContextVar(
    "llm_last_cost", default=None
)


def last_usage() -> LlmUsage | None:
    """Token usage of the most recent LLM call made in this context (thread or
    task), success or failure; None when the provider reported none or the
    call failed before reaching the provider (every complete_* clears it
    first, so it never shows an earlier call's numbers). Read it
    right after a complete_* call to record tokens without changing that
    function's return type."""
    return _last_usage.get()


def last_cost_usd() -> Decimal | None:
    """Cost of the most recent call in this context (llm_pricing.cost_for),
    None when there was no usage or the model has no price row."""
    return _last_cost.get()


def _reset_last() -> None:
    """Clear last_usage() / last_cost_usd() at the start of every public
    complete_* call, before anything can raise. Otherwise a call that fails
    before reaching _guarded (not configured, bad arguments) would leave the
    PREVIOUS call's numbers readable, and a caller recording spend in its
    except path would bill that call twice. Queue threads are pooled, so a
    stale value could also leak from one job into the next."""
    _last_usage.set(None)
    _last_cost.set(None)


def _record_usage(usage: LlmUsage | None) -> None:
    """Hand a transport's usage to the _UsageBox of the call in flight (no-op
    outside _guarded, e.g. a transport called directly from a test)."""
    box = _usage_box.get()
    if box is not None:
        box.usage = usage


def _get(obj: Any, name: str) -> Any:
    """Attribute or key `name` of an SDK object or a plain dict (tests and
    some SDK versions hand back dicts), None when absent."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _int(value: Any) -> int:
    """A non-negative token count; anything that is not a number reads as 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _openai_usage(resp: Any) -> LlmUsage | None:
    """Responses API usage: input_tokens (incl. cached), output_tokens (incl.
    reasoning) and the two detail counts. Never raises."""
    try:
        u = _get(resp, "usage")
        if u is None:
            return None
        return LlmUsage(
            input_tokens=_int(_get(u, "input_tokens")),
            cached_tokens=_int(_get(_get(u, "input_tokens_details"), "cached_tokens")),
            output_tokens=_int(_get(u, "output_tokens")),
            reasoning_tokens=_int(_get(_get(u, "output_tokens_details"), "reasoning_tokens")),
        )
    except Exception:  # noqa: BLE001 - accounting must never break the call
        return None


def _anthropic_usage(resp: Any) -> LlmUsage | None:
    """Messages API usage. Anthropic's input_tokens EXCLUDES cache reads and
    cache writes, so they are added back to match the OpenAI convention
    (input includes cached). Never raises."""
    try:
        u = _get(resp, "usage")
        if u is None:
            return None
        cache_read = _int(_get(u, "cache_read_input_tokens"))
        cache_write = _int(_get(u, "cache_creation_input_tokens"))
        return LlmUsage(
            input_tokens=_int(_get(u, "input_tokens")) + cache_read + cache_write,
            cached_tokens=cache_read,
            output_tokens=_int(_get(u, "output_tokens")),
            reasoning_tokens=0,
        )
    except Exception:  # noqa: BLE001
        return None


def _chat_usage(resp: Any) -> LlmUsage | None:
    """Chat Completions usage (the self-hosted wire): prompt_tokens and
    completion_tokens, plus the detail counts when the server sends them.
    Never raises."""
    try:
        u = _get(resp, "usage")
        if u is None:
            return None
        return LlmUsage(
            input_tokens=_int(_get(u, "prompt_tokens")),
            cached_tokens=_int(_get(_get(u, "prompt_tokens_details"), "cached_tokens")),
            output_tokens=_int(_get(u, "completion_tokens")),
            reasoning_tokens=_int(
                _get(_get(u, "completion_tokens_details"), "reasoning_tokens")
            ),
        )
    except Exception:  # noqa: BLE001
        return None


# ── Transports ───────────────────────────────────────────────────────────────


def _anthropic_call(
    client: Any, model: str, system: str, messages: list[dict], max_tokens: int | None
) -> str:
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens or _DEFAULT_MAX_TOKENS,
        # Cache the (often large, reused) system prompt across re-runs.
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
    )
    _record_usage(_anthropic_usage(resp))
    return "".join(b.text for b in resp.content if b.type == "text")


def _openai_call(
    client: Any,
    model: str,
    system: str,
    input_: Any,
    max_tokens: int | None,
    schema: dict | None,
    schema_name: str,
    json_output: bool,
) -> str:
    kwargs: dict[str, Any] = {"model": model, "instructions": system, "input": input_}
    if max_tokens is not None:
        kwargs["max_output_tokens"] = max_tokens
    if json_output and schema is not None:
        kwargs["text"] = {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "schema": schema,
                "strict": True,
            }
        }
    resp = client.responses.create(**kwargs)
    _raise_if_incomplete(resp)
    return resp.output_text or ""


def _raise_if_incomplete(resp: Any) -> None:
    """Record the usage (an incomplete response still bills) and raise
    LlmBadOutput when the Responses API cut the answer off."""
    _record_usage(_openai_usage(resp))
    if getattr(resp, "status", None) == "incomplete":
        reason = getattr(getattr(resp, "incomplete_details", None), "reason", "unknown")
        raise LlmBadOutput(f"Model response was cut off ({reason}). Retry the generation.")


def _merge_same_role(messages: list[dict]) -> list[dict]:
    """Fold consecutive same-role turns into one. Anthropic accepts them
    (merged server-side), but self-hosted chat templates with strict role
    alternation (Mistral-family under vLLM/TGI) reject them with a 400."""
    merged: list[dict] = []
    for m in messages:
        if (
            merged
            and merged[-1]["role"] == m["role"]
            and isinstance(merged[-1].get("content"), str)
            and isinstance(m.get("content"), str)
        ):
            merged[-1] = {
                "role": m["role"],
                "content": merged[-1]["content"] + "\n\n" + m["content"],
            }
        else:
            merged.append(dict(m))
    return merged


def _self_hosted_call(
    client: Any,
    model: str,
    system: str,
    messages: list[dict],
    max_tokens: int | None,
    schema: dict | None,
    schema_name: str,
    json_output: bool,
) -> str:
    if json_output:
        system = _schema_hint(system, schema)
    chat = [{"role": "system", "content": system}, *_merge_same_role(messages)]
    kwargs: dict[str, Any] = {"model": model, "messages": chat}
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    if json_output:
        if schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": schema, "strict": True},
            }
        else:
            kwargs["response_format"] = {"type": "json_object"}
    try:
        try:
            resp = client.chat.completions.create(**kwargs)
        except openai.BadRequestError:
            # Older Ollama/llama.cpp builds reject response_format — the schema
            # is already embedded in the system prompt, so retry without it.
            if "response_format" not in kwargs:
                raise
            kwargs.pop("response_format")
            resp = client.chat.completions.create(**kwargs)
    except openai.APIConnectionError as exc:  # incl. timeouts
        raise SelfHostedUnreachable(
            "The self-hosted AI service did not respond (connection failed or "
            "timed out). Check that the model server is running, or contact "
            "your IT Director."
        ) from exc
    _record_usage(_chat_usage(resp))
    choice = resp.choices[0]
    if json_output and getattr(choice, "finish_reason", None) == "length":
        raise LlmBadOutput("Model response was cut off (token limit). Retry the generation.")
    return choice.message.content or ""


def _foundry_output_limit(max_tokens: int | None, s: Settings) -> int:
    """The output limit sent to Foundry: the caller's limit (or the default)
    plus the reasoning headroom, because GPT-6 reasoning tokens count against
    max_output_tokens. Always explicit: Azure charges the limit against the
    per-minute quota at admission, so an unset (model-maximum) limit would
    burn quota for nothing."""
    return int(max_tokens or _DEFAULT_MAX_TOKENS) + int(s.foundry_reasoning_headroom_tokens)


def _foundry_create(client: Any, route: Route, s: Settings, kwargs: dict[str, Any]) -> Any:
    """responses.create against Foundry, re-syncing the deployment's
    rate-limit bucket from the response headers (x-ratelimit-remaining-tokens
    counts every client sharing the deployment)."""
    raw_api = getattr(client.responses, "with_raw_response", None)
    if raw_api is None:  # a test double without the raw wrapper
        return client.responses.create(**kwargs)
    raw = raw_api.create(**kwargs)
    llm_ratelimit.observe(base_url=route.base_url, model=route.model, headers=raw.headers, s=s)
    return raw.parse()


def _foundry_call(
    client: Any,
    route: Route,
    s: Settings,
    system: str,
    input_: Any,
    max_tokens: int | None,
    schema: dict | None,
    schema_name: str,
    json_output: bool,
) -> str:
    """One Responses call on Foundry for the non-AI-Estimating features.

    Strict structured outputs when a schema is given; a schema the strict
    mode rejects (HTTP 400: schemas written for Claude or the boxes are not
    always strict-compatible) is retried once as plain JSON with the schema
    in the instructions, the way the self-hosted path degrades."""
    instructions = _schema_hint(system, None) if json_output and schema is None else system
    kwargs: dict[str, Any] = {
        "model": route.model,
        "instructions": instructions,
        "input": input_,
        "max_output_tokens": _foundry_output_limit(max_tokens, s),
        "reasoning": {"effort": s.foundry_reasoning_effort},
    }
    if json_output and schema is not None:
        kwargs["text"] = {
            "format": {"type": "json_schema", "name": schema_name, "schema": schema, "strict": True}
        }
    try:
        resp = _foundry_create(client, route, s, kwargs)
    except openai.BadRequestError:
        if "text" not in kwargs:
            raise
        kwargs.pop("text")
        kwargs["instructions"] = _schema_hint(system, schema)
        resp = _foundry_create(client, route, s, kwargs)
    _raise_if_incomplete(resp)
    return resp.output_text or ""


def _foundry_estimate(route: Route, s: Settings, *payload: Any, max_tokens: int | None) -> int:
    """Tokens Azure will count for a Foundry call (prompt + output limit);
    0 for every other provider (only Foundry is paced)."""
    if route.provider != "foundry":
        return 0
    return llm_ratelimit.estimate_request_tokens(
        *payload, max_output_tokens=_foundry_output_limit(max_tokens, s)
    )


# ── Public operations ────────────────────────────────────────────────────────


def _guarded(
    feature: str,
    route: Route,
    s: Settings,
    fn: Callable[[], Any],
    *,
    estimate: int = 0,
) -> Any:
    """Run one provider call inside the concurrency gate and account for it.

    The gate caps in-flight calls per provider (LlmBusy on admission
    timeout); every outcome lands in llm_call_log for the AI monitor, with
    the token usage the transport reported and its cost. The same numbers
    are exposed through last_usage() / last_cost_usd().

    Rate limits (services/llm_ratelimit): a Foundry call first reserves its
    `estimate` against the deployment's per-minute quota (waiting if the
    minute is spent), and on every provider a 429 is waited out and the call
    resent, outside the gate slot so a sleeping call never holds capacity.
    Past the tier's wait budget the call raises LlmRateLimited (an LlmBusy:
    the queue and the pipelines retry it without spending an attempt). The
    waiting is recorded on the call's llm_call_log row."""
    tier = llm_gate.current_tier()
    started = time.monotonic()
    deadline = started + llm_ratelimit.max_wait_seconds(tier, s)
    box = _UsageBox()
    box_token = _usage_box.set(box)
    waits = 0
    waited = 0.0
    try:
        while True:
            if route.provider == "foundry":
                waited += llm_ratelimit.admit(
                    base_url=route.base_url,
                    model=route.model,
                    estimate=estimate,
                    tier=tier,
                    deadline=deadline,
                    s=s,
                )
            try:
                with llm_gate.slot(route.provider, tier, s):
                    result = fn()
                break
            except Exception as exc:
                if not llm_ratelimit.is_rate_limited(exc):
                    raise
                waits += 1
                delay = llm_ratelimit.retry_delay(exc, waits)
                if route.provider == "foundry":
                    llm_ratelimit.note_rate_limited(
                        base_url=route.base_url, model=route.model, delay=delay, s=s
                    )
                if time.monotonic() + delay > deadline:
                    logger.warning(
                        "llm %s (%s %s): still rate limited after %d wait(s), %.0fs; giving up for now",
                        feature, route.provider, route.model, waits, waited,
                    )
                    raise llm_ratelimit.LlmRateLimited() from exc
                logger.info(
                    "llm %s (%s %s): rate limited, waiting %.1fs (wait %d)",
                    feature, route.provider, route.model, delay, waits,
                )
                llm_ratelimit.sleep(delay)
                waited += delay
    except Exception as exc:
        _log(feature, route, tier, started, box.usage, exc, waits, waited)
        raise
    finally:
        _usage_box.reset(box_token)
    _log(feature, route, tier, started, box.usage, None, waits, waited)
    return result


def _log(
    feature: str,
    route: Route,
    tier: str,
    started: float,
    usage: LlmUsage | None,
    error: Exception | None,
    rate_limit_waits: int = 0,
    rate_limit_waited: float = 0.0,
) -> None:
    """Publish the call's usage and cost to last_usage() / last_cost_usd()
    and write its llm_call_log row (log_call never raises)."""
    cost = llm_pricing.cost_for(route.model, usage) if usage is not None else None
    _last_usage.set(usage)
    _last_cost.set(cost)
    waited_ms = int(rate_limit_waited * 1000)
    llm_gate.log_call(
        feature=feature,
        provider=route.provider,
        model=route.model,
        tier_name=tier,
        ok=error is None,
        error=error,
        duration_ms=int((time.monotonic() - started) * 1000),
        input_tokens=usage.input_tokens if usage else None,
        cached_tokens=usage.cached_tokens if usage else None,
        output_tokens=usage.output_tokens if usage else None,
        reasoning_tokens=usage.reasoning_tokens if usage else None,
        cost_usd=cost,
        rate_limit_waits=rate_limit_waits or None,
        rate_limit_wait_ms=waited_ms or None,
    )


def complete_text(
    feature: str,
    *,
    system: str,
    messages: list[dict],
    max_tokens: int | None = None,
    timeout: float | None = None,
    settings: Settings | None = None,
) -> str:
    """Plain-text completion. `messages` are neutral {role, content} turns."""
    _reset_last()
    route, s = _require_route(feature, settings)
    client = _with_timeout(_client_for(route, s), timeout)

    def call() -> str:
        if route.provider == "anthropic":
            return _anthropic_call(client, route.model, system, messages, max_tokens)
        if route.provider == "openai":
            input_ = messages if len(messages) > 1 else messages[0]["content"]
            return _openai_call(
                client, route.model, system, input_, max_tokens, None, "response", False
            )
        if route.provider == "foundry":
            input_ = messages if len(messages) > 1 else messages[0]["content"]
            return _foundry_call(
                client, route, s, system, input_, max_tokens, None, "response", False
            )
        return _self_hosted_call(
            client, route.model, system, messages, max_tokens, None, "response", False
        )

    return _guarded(feature, route, s, call, estimate=_foundry_estimate(route, s, system, messages, max_tokens=max_tokens))


def complete_json(
    feature: str,
    *,
    system: str,
    messages: list[dict],
    schema: dict | None = None,
    schema_name: str = "response",
    max_tokens: int | None = None,
    timeout: float | None = None,
    settings: Settings | None = None,
) -> Any:
    """JSON completion → parsed object. With `schema`, OpenAI/self-hosted use
    structured outputs; without one (the Claude extractions, whose prompts
    define the shape), the reply is tolerantly parsed. Domain validation stays
    with the caller."""
    _reset_last()
    route, s = _require_route(feature, settings)
    client = _with_timeout(_client_for(route, s), timeout)

    def call() -> Any:
        if route.provider == "anthropic":
            # Claude has no response_format: with a schema, the output
            # contract goes into the system prompt (as the image and PDF
            # variants already do), or the model answers in prose and the
            # parse below fails every time.
            text = _anthropic_call(
                client,
                route.model,
                _schema_hint(system, schema) if schema is not None else system,
                messages,
                max_tokens,
            )
        elif route.provider == "openai":
            input_ = messages if len(messages) > 1 else messages[0]["content"]
            text = _openai_call(
                client, route.model, system, input_, max_tokens, schema, schema_name, True
            )
        elif route.provider == "foundry":
            input_ = messages if len(messages) > 1 else messages[0]["content"]
            text = _foundry_call(
                client, route, s, system, input_, max_tokens, schema, schema_name, True
            )
        else:
            text = _self_hosted_call(
                client, route.model, system, messages, max_tokens, schema, schema_name, True
            )
        return parse_json_loose(text)

    return _guarded(
        feature, route, s, call,
        estimate=_foundry_estimate(route, s, system, messages, schema, max_tokens=max_tokens),
    )


def complete_pdf_json(
    feature: str,
    *,
    prompt: str,
    pdf_bytes: bytes,
    filename: str,
    schema: dict,
    schema_name: str,
    max_tokens: int | None = None,
    timeout: float | None = None,
    settings: Settings | None = None,
) -> Any:
    """Ask a question about a PDF, returning parsed JSON. 3rd-party models read
    the PDF natively; the self-hosted path extracts text locally (pypdf) so the
    file itself never leaves the server."""
    _reset_last()
    route, s = _require_route(feature, settings)
    client = _with_timeout(_client_for(route, s), timeout)

    def call() -> Any:
        if route.provider == "anthropic":
            import base64

            content = [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": base64.b64encode(pdf_bytes).decode(),
                    },
                },
                {"type": "text", "text": prompt},
            ]
            text = _anthropic_call(
                client, route.model, _schema_hint("", schema), [{"role": "user", "content": content}], max_tokens
            )
        elif route.provider == "openai":
            import base64

            input_ = [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_file",
                            "filename": filename,
                            "file_data": "data:application/pdf;base64,"
                            + base64.b64encode(pdf_bytes).decode(),
                        },
                        {"type": "input_text", "text": prompt},
                    ],
                }
            ]
            text = _openai_call(
                client, route.model, "", input_, max_tokens, schema, schema_name, True
            )
        elif route.provider == "foundry":
            import base64

            file_input = [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_file",
                            "filename": filename,
                            "file_data": "data:application/pdf;base64,"
                            + base64.b64encode(pdf_bytes).decode(),
                        },
                        {"type": "input_text", "text": prompt},
                    ],
                }
            ]
            try:
                text = _foundry_call(
                    client, route, s, "", file_input, max_tokens, schema, schema_name, True
                )
            except openai.BadRequestError:
                # The deployment refused the PDF itself (file input is not
                # enabled everywhere on Azure): read its text locally instead,
                # the way the self-hosted path does.
                doc_text = _pdf_to_text(pdf_bytes)
                if not doc_text.strip():
                    raise ValueError(
                        "The PDF contains no extractable text (likely a scanned image) "
                        "and the AI deployment would not read the file directly."
                    ) from None
                user = (
                    f"{prompt}\n\nExtracted text of {filename}:\n<document>\n{doc_text}\n</document>"
                )
                text = _foundry_call(
                    client, route, s, "", user, max_tokens, schema, schema_name, True
                )
        else:
            doc_text = _pdf_to_text(pdf_bytes)
            if not doc_text.strip():
                raise ValueError(
                    "The PDF contains no extractable text (likely a scanned image) — "
                    "a self-hosted text model cannot read it."
                )
            user = (
                f"{prompt}\n\nExtracted text of {filename}:\n<document>\n{doc_text}\n</document>"
            )
            text = _self_hosted_call(
                client,
                route.model,
                "",
                [{"role": "user", "content": user}],
                max_tokens,
                schema,
                schema_name,
                True,
            )
        return parse_json_loose(text)

    estimate = _foundry_estimate(route, s, prompt, schema, max_tokens=max_tokens)
    if estimate:
        estimate += llm_ratelimit.file_tokens(len(pdf_bytes))
    return _guarded(feature, route, s, call, estimate=estimate)


def complete_images_json(
    feature: str,
    *,
    system: str = "",
    prompt: str,
    images: list[tuple[str, bytes]],
    media_type: str = "image/jpeg",
    schema: dict,
    schema_name: str,
    max_tokens: int | None = None,
    timeout: float | None = None,
    settings: Settings | None = None,
) -> Any:
    """Ask a question about a batch of images, returning parsed JSON.

    `images` is an ordered list of (label, bytes) pairs; each label is placed
    as a text block immediately before its image so the model can reference
    pages by name ("Page 3 of 40"). The first vision path in the codebase
    (bid_split) — unlike complete_pdf_json there is NO local-text fallback for
    the self-hosted pool: page images go to the configured endpoint as-is, so
    in self-hosted mode the served model must be vision-capable (a text-only
    server rejects the request and the error propagates normally).
    """
    _reset_last()
    route, s = _require_route(feature, settings)
    client = _with_timeout(_client_for(route, s), timeout)

    import base64

    def call() -> Any:
        if route.provider == "anthropic":
            content: list[dict] = []
            for label, data in images:
                content.append({"type": "text", "text": label})
                content.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": base64.b64encode(data).decode(),
                        },
                    }
                )
            content.append({"type": "text", "text": prompt})
            text = _anthropic_call(
                client,
                route.model,
                _schema_hint(system, schema),
                [{"role": "user", "content": content}],
                max_tokens,
            )
        elif route.provider in ("openai", "foundry"):
            parts: list[dict] = []
            for label, data in images:
                parts.append({"type": "input_text", "text": label})
                parts.append(
                    {
                        "type": "input_image",
                        "image_url": f"data:{media_type};base64,"
                        + base64.b64encode(data).decode(),
                    }
                )
            parts.append({"type": "input_text", "text": prompt})
            if route.provider == "foundry":
                text = _foundry_call(
                    client,
                    route,
                    s,
                    system,
                    [{"role": "user", "content": parts}],
                    max_tokens,
                    schema,
                    schema_name,
                    True,
                )
            else:
                text = _openai_call(
                    client,
                    route.model,
                    system,
                    [{"role": "user", "content": parts}],
                    max_tokens,
                    schema,
                    schema_name,
                    True,
                )
        else:
            chat_parts: list[dict] = []
            for label, data in images:
                chat_parts.append({"type": "text", "text": label})
                chat_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{media_type};base64,"
                            + base64.b64encode(data).decode()
                        },
                    }
                )
            chat_parts.append({"type": "text", "text": prompt})
            text = _self_hosted_call(
                client,
                route.model,
                system,
                [{"role": "user", "content": chat_parts}],
                max_tokens,
                schema,
                schema_name,
                True,
            )
        return parse_json_loose(text)

    image_parts = [{"type": "input_image"} for _ in images]
    return _guarded(
        feature, route, s, call,
        estimate=_foundry_estimate(
            route, s, system, prompt, schema, [label for label, _ in images], image_parts,
            max_tokens=max_tokens,
        ),
    )


def _tool_output_item(out: dict) -> dict:
    """One function_call_output input item. The API takes a string output;
    dict/list outputs are JSON-encoded so callers can pass tool results as
    data."""
    call_id = str(out.get("call_id") or "").strip()
    if not call_id:
        raise ValueError("Every tool output needs the call_id of the tool call it answers.")
    output = out.get("output", "")
    if not isinstance(output, str):
        output = json.dumps(output, default=str)
    return {"type": "function_call_output", "call_id": call_id, "output": output}


def _parse_tool_calls(resp: Any) -> list[dict]:
    """The function_call items of a Responses result as
    [{call_id, name, arguments: dict}], in output order."""
    calls: list[dict] = []
    for item in _get(resp, "output") or []:
        if _get(item, "type") != "function_call":
            continue
        raw = _get(item, "arguments")
        if isinstance(raw, dict):
            args: Any = raw
        else:
            try:
                args = json.loads(raw or "{}", strict=False)
            except (TypeError, json.JSONDecodeError) as exc:
                raise LlmBadOutput(
                    "Model returned a tool call with invalid arguments. Retry the generation."
                ) from exc
        if not isinstance(args, dict):
            raise LlmBadOutput(
                "Model returned a tool call with invalid arguments. Retry the generation."
            )
        call_id = str(_get(item, "call_id") or "").strip()
        if not call_id:
            # Unanswerable: a tool output must name the call it answers.
            raise LlmBadOutput(
                "Model returned a tool call without a call id. Retry the generation."
            )
        calls.append(
            {
                "call_id": call_id,
                "name": str(_get(item, "name") or ""),
                "arguments": args,
            }
        )
    return calls


# Incomplete reasons a retry of the same request will not fix.
_PERMANENT_INCOMPLETE_REASONS = frozenset({"max_output_tokens", "content_filter"})


def _refusal_text(resp: Any) -> str | None:
    """The model's refusal, when a Responses message carries a refusal
    content item (structured outputs answer a refusal that way, with an
    empty output_text), else None."""
    for item in _get(resp, "output") or []:
        if _get(item, "type") != "message":
            continue
        for content in _get(item, "content") or []:
            if _get(content, "type") == "refusal":
                return str(_get(content, "refusal") or "").strip() or "refused"
    return None


def _raise_if_unusable_parts(resp: Any) -> None:
    """complete_parts' version of _raise_if_incomplete: records usage (an
    incomplete or refused response still bills), then raises
    LlmBadOutputPermanent for a cut-off at the output limit, a content
    filter stop or a refusal, and plain LlmBadOutput (retried) for any
    other incomplete reason."""
    _record_usage(_openai_usage(resp))
    if getattr(resp, "status", None) == "incomplete":
        reason = getattr(getattr(resp, "incomplete_details", None), "reason", None) or "unknown"
        if reason == "max_output_tokens":
            raise LlmBadOutputPermanent(
                "Model response was cut off (max_output_tokens). Retrying the same "
                "request will not help; raise the output token limit and run it again."
            )
        if reason in _PERMANENT_INCOMPLETE_REASONS:
            raise LlmBadOutputPermanent(
                f"Model response was stopped ({reason}). Retrying the same request "
                "will not help; change the request and run it again."
            )
        raise LlmBadOutput(f"Model response was cut off ({reason}). Retry the generation.")
    if _refusal_text(resp) is not None:
        raise LlmBadOutputPermanent(
            "The AI model declined to answer this request. Retrying the same "
            "request will not help; change the request and run it again."
        )


def complete_parts(
    feature: str,
    *,
    system: str,
    parts: list[dict],
    schema: dict | None = None,
    schema_name: str = "response",
    reasoning_effort: str | None = None,
    tools: list[dict] | None = None,
    previous_response_id: str | None = None,
    tool_outputs: list[dict] | None = None,
    max_tokens: int | None = None,
    timeout: float | None = None,
    settings: Settings | None = None,
) -> LlmResult:
    """One OpenAI Responses call with mixed content parts (AI Estimating).

    `parts` are already in Responses shape and go out in order as one user
    message: {"type": "input_text", "text"}, {"type": "input_image",
    "image_url": data URL, "detail": "original" | "high" | "low"},
    {"type": "input_file", "filename", "file_data": data URL}.

    Tool loop: pass `tools` (Responses function tool definitions); the
    result's tool_calls lists what the model asked for. Answer with
    `tool_outputs=[{"call_id", "output"}]` plus `previous_response_id=` the
    earlier result's response_id: the input is then the function_call_output
    items (followed by a user message with `parts` when parts is not empty,
    which is how rendered page images reach the model after a read_pages
    tool call). `previous_response_id` without tool outputs continues a
    conversation with a new user message.

    With `schema` the answer uses strict structured outputs and `parsed`
    holds the JSON object (None when the model answered with tool calls).
    A cut-off answer raises LlmBadOutput like every other transport; a
    cut-off at the output token limit, a content filter stop and a refusal
    raise LlmBadOutputPermanent instead (bad_input, not retried), because
    resending the same large request would fail the same way at full cost.

    reasoning_effort defaults to PLANS_READER_REASONING_EFFORT for the
    plans_* features, so every AI Estimating call carries the owner's
    effort without each caller remembering to pass it.

    Inside a queue job the lease is renewed right before the request (after
    gate admission), so render time spent before the call and the gate wait
    do not eat into the window the call itself needs. A lost lease (the
    attempt is stale and another worker may own the job) refuses to send.

    OpenAI provider only: an anthropic or self-hosted route raises
    LlmNotConfigured. The client timeout defaults to
    PLANS_READER_CALL_TIMEOUT_SECONDS (a 240k-token group can take minutes)
    and the SDK's own retries are off: the job queue retries transient
    failures, and one attempt has to fit inside the queue lease.
    """
    _reset_last()
    base = llm_target.apply(settings or get_settings())
    route = resolve(feature, base)
    if route.provider not in ("openai", "foundry"):
        raise LlmNotConfigured(
            f"The '{feature}' feature needs the OpenAI or Microsoft Foundry provider "
            f"for mixed content calls; it is routed to {route.provider}."
        )
    route, s = _require_route(feature, base)
    if tool_outputs is not None and not previous_response_id:
        raise ValueError("Tool outputs need the previous_response_id of the call that asked for them.")
    if not tool_outputs and not parts:
        raise ValueError("An AI request needs at least one content part.")

    input_: list[dict] = []
    if tool_outputs:
        input_.extend(_tool_output_item(o) for o in tool_outputs)
    if parts:
        input_.append({"role": "user", "content": list(parts)})

    kwargs: dict[str, Any] = {"model": route.model, "instructions": system, "input": input_}
    if previous_response_id:
        kwargs["previous_response_id"] = previous_response_id
    if reasoning_effort is None and _FEATURES[feature].openai_only:
        reasoning_effort = s.plans_reader_reasoning_effort
    if reasoning_effort:
        kwargs["reasoning"] = {"effort": reasoning_effort}
    if tools:
        kwargs["tools"] = list(tools)
    if max_tokens is not None:
        kwargs["max_output_tokens"] = max_tokens
    if schema is not None:
        kwargs["text"] = {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "schema": schema,
                "strict": True,
            }
        }

    if route.provider == "foundry" and max_tokens is None:
        # Azure charges the output limit against the per-minute quota at
        # admission; an unset limit would reserve the model's maximum.
        kwargs["max_output_tokens"] = _foundry_output_limit(None, s)

    effective_timeout = float(
        timeout if timeout is not None else s.plans_reader_call_timeout_seconds
    )
    client = _client_for(route, s).with_options(timeout=effective_timeout, max_retries=0)

    def call() -> LlmResult:
        # Late import keeps the queue (and its Supabase client) out of this
        # module's import graph; renew_lease is a no-op outside a queue job.
        from app.services import llm_queue

        if not llm_queue.renew_lease():
            raise LlmLeaseLost(
                "This AI Estimating attempt lost its queue lease (another worker "
                "may own the job now), so the request was not sent."
            )
        if route.provider == "foundry":
            resp = _foundry_create(client, route, s, kwargs)
        else:
            resp = client.responses.create(**kwargs)
        _raise_if_unusable_parts(resp)
        usage = _openai_usage(resp)
        text = getattr(resp, "output_text", None) or ""
        tool_calls = _parse_tool_calls(resp)
        parsed: Any = None
        if schema is not None and not tool_calls:
            parsed = parse_json_loose(text)
        return LlmResult(
            parsed=parsed,
            text=text,
            usage=usage or LlmUsage(),
            response_id=str(getattr(resp, "id", None) or ""),
            tool_calls=tool_calls,
            model=route.model,
            cost_usd=llm_pricing.cost_for(route.model, usage) if usage is not None else None,
        )

    estimate = 0
    if route.provider == "foundry":
        estimate = llm_ratelimit.estimate_request_tokens(
            system, input_, tools or [], max_output_tokens=kwargs.get("max_output_tokens")
        )
    return _guarded(feature, route, s, call, estimate=estimate)


class _ExtractBudgetReached(Exception):
    """Internal signal: abort pypdf extraction mid-page once a budget is hit."""


def _pdf_to_text(pdf_bytes: bytes) -> str:
    import time

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    parts: list[str] = []
    total = 0
    deadline = time.monotonic() + _PDF_EXTRACT_MAX_SECONDS
    for page in reader.pages[:_PDF_MAX_PAGES]:
        buf: list[str] = []

        def visit(text: str, cm, tm, font_dict, font_size) -> None:  # noqa: ANN001
            nonlocal total
            if total >= _PDF_TEXT_MAX_CHARS or time.monotonic() > deadline:
                raise _ExtractBudgetReached
            buf.append(text)
            total += len(text)

        try:
            page.extract_text(visitor_text=visit)
        except _ExtractBudgetReached:
            parts.append("".join(buf))
            break
        parts.append("".join(buf))
        if total >= _PDF_TEXT_MAX_CHARS or time.monotonic() > deadline:
            break
    return "\n".join(parts)[:_PDF_TEXT_MAX_CHARS]
