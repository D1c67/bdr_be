"""Rate limits: pace hosted calls under a tokens-per-minute quota, and turn a
provider 429 into a wait instead of a failure.

Microsoft Foundry deployments have a tokens-per-minute (TPM) quota (1M for
G3 as of 2026-12-21). Azure counts a request against it at admission as its
estimated prompt tokens PLUS the requested output limit, and answers HTTP 429
(with Retry-After) once the minute is spent. Owner rule: a rate limit must
never make a task fail. Three layers make that true:

1. Pacing (Foundry only, `admit`). One token bucket per deployment per
   process, refilled at TPM/60 per second up to TPM. A call reserves its
   estimate before it is sent and waits while the bucket is short, so a
   burst of jobs queues here instead of spraying 429s. Background tiers
   (queue jobs, ingest pipelines) may not dip into the last
   FOUNDRY_INTERACTIVE_RESERVE_FRACTION of the bucket, so someone waiting on
   the page is never stuck behind a pile of background work. The bucket is
   re-synced from Azure's own `x-ratelimit-remaining-tokens` header after
   every response (`observe`), so the per-process view also accounts for the
   other uvicorn worker and anything else sharing the deployment.

2. Wait and retry (every provider, `services/llm._guarded`). A 429 that is
   not an out-of-credit answer sleeps for Retry-After (or an exponential
   back-off with jitter when the provider gives none) and the call is sent
   again, for up to LLM_RATE_LIMIT_MAX_WAIT_{INTERACTIVE,BACKGROUND}_SECONDS.
   A 429 also blocks the deployment's bucket until Retry-After passes, so
   the other threads in the process stop sending too. Inside a queue job the
   lease is renewed while waiting, so a long wait is never mistaken for a
   crashed worker.

3. Out of patience (`LlmRateLimited`). When the wait budget runs out the call
   raises LlmRateLimited, which declares kind `rate_limited` and subclasses
   llm_gate.LlmBusy. Every existing "our AI is busy, try later" path
   therefore applies unchanged: the queue puts the job back WITHOUT spending
   an attempt (services/llm_queue), the RFP pipeline waits without spending
   an attempt (rfp_email_ingest.gate_busy), and an interactive request gets
   the "rate limited, try again shortly" message.

Insufficient-quota answers (no credit left) are NOT rate limits: they are
classified out_of_tokens by llm_errors and fail as before.
"""

from __future__ import annotations

import logging
import math
import random
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping

from app.core.config import Settings
from app.services import llm_errors, llm_gate

logger = logging.getLogger(__name__)

# Never sleep longer than this in one go: the lease renewal and the deadline
# check run between chunks.
_SLEEP_CHUNK_SECONDS = 15.0
# Back-off when the provider sends no Retry-After: 2, 4, 8, 16, 30, 30 ... s.
_BACKOFF_BASE_SECONDS = 2.0
_BACKOFF_MAX_SECONDS = 30.0
# Upper bound on one Retry-After we honor (a bogus header must not park a
# thread for an hour).
_RETRY_AFTER_MAX_SECONDS = 120.0

# Token estimates for content we cannot count cheaply. Deliberately rough:
# the bucket is re-synced from the server's own count after every call.
_CHARS_PER_TOKEN = 4
_IMAGE_TOKENS = 1_600
# A PDF's bytes are mostly fonts, images and structure: a text-heavy page is
# roughly 3 KB of file for 500-800 tokens. Over-estimating only slows pacing
# a little (the server count corrects it); this keeps it in the right range.
_FILE_BYTES_PER_TOKEN = 40
_FILE_MAX_TOKENS = 100_000

_RATE_LIMITED_MESSAGE = (
    "The AI service is at its per-minute usage limit right now. This request "
    "waited as long as it could; it will be retried automatically, or you can "
    "try again in a minute."
)


class LlmRateLimited(llm_gate.LlmBusy):
    """The provider kept rate limiting this call past its wait budget.

    Declares kind rate_limited (llm_errors honors llm_error_kind before its
    LlmBusy check), and IS an LlmBusy so every caller that already waits on
    our own busy gate without spending an attempt does the same here."""

    llm_error_kind = llm_errors.KIND_RATE_LIMITED

    def __init__(self, message: str = _RATE_LIMITED_MESSAGE) -> None:
        super().__init__(message)


# ── Recognizing a rate limit ────────────────────────────────────────────────


def is_rate_limited(exc: BaseException) -> bool:
    """True for a provider 429 that means "slow down" (not "out of credit")."""
    if isinstance(exc, LlmRateLimited):
        return False  # already out of patience; never wait on it again
    if not isinstance(exc, Exception):
        return False
    if llm_errors.is_out_of_tokens(exc):
        return False
    return getattr(exc, "status_code", None) == 429


def _headers_of(exc: BaseException) -> Mapping[str, str]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    return headers if headers is not None else {}


def _header(headers: Mapping[str, str], name: str) -> str | None:
    try:
        value = headers.get(name)
    except Exception:  # noqa: BLE001 - odd header containers in tests
        return None
    return str(value).strip() if value is not None else None


_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_DURATION_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def _seconds(value: str | None) -> float | None:
    """A Retry-After style value in seconds: a bare number ('12', '1.5') or a
    Go-style duration as OpenAI sends in x-ratelimit-reset-* ('6s', '250ms',
    '6m0s', '1h2m3.5s'). None when absent or unparseable (HTTP-date values
    are ignored)."""
    if not value:
        return None
    v = value.strip().lower()
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    parts = _DURATION_PART.findall(v)
    if not parts or "".join(n + u for n, u in parts) != v:
        return None
    return sum(float(n) * _DURATION_UNITS[u] for n, u in parts)


def retry_after_seconds(exc: BaseException) -> float | None:
    """The provider's own wait hint on a 429, capped. Azure sends
    retry-after-ms and retry-after; OpenAI also sends x-ratelimit-reset-*."""
    headers = _headers_of(exc)
    ms = _header(headers, "retry-after-ms")
    if ms:
        try:
            return min(_RETRY_AFTER_MAX_SECONDS, max(0.0, float(ms) / 1000.0))
        except ValueError:
            pass
    for name in ("retry-after", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
        sec = _seconds(_header(headers, name))
        if sec is not None:
            return min(_RETRY_AFTER_MAX_SECONDS, sec)
    return None


def retry_delay(exc: BaseException, attempt: int) -> float:
    """Seconds to wait before resending after the `attempt`-th 429 (1-based):
    the provider's hint plus a little jitter, else exponential back-off."""
    hinted = retry_after_seconds(exc)
    jitter = random.uniform(0.1, 1.0)
    if hinted is not None:
        return hinted + jitter
    backoff = min(_BACKOFF_MAX_SECONDS, _BACKOFF_BASE_SECONDS * (2 ** max(0, attempt - 1)))
    return backoff + jitter


def max_wait_seconds(tier: str, s: Settings) -> float:
    if tier == llm_gate.TIER_INTERACTIVE:
        return float(s.llm_rate_limit_max_wait_interactive_seconds)
    if tier == llm_gate.TIER_PIPELINE:
        return float(s.llm_rate_limit_max_wait_pipeline_seconds)
    return float(s.llm_rate_limit_max_wait_background_seconds)


# ── Sleeping (lease-aware) ──────────────────────────────────────────────────


def sleep(seconds: float) -> None:
    """Sleep in chunks, renewing the current queue job's lease between them
    (llm_queue.renew_lease is a no-op outside a job), so a long rate-limit
    wait is never mistaken for a crashed worker by the lease sweep."""
    from app.services import llm_queue

    end = time.monotonic() + max(0.0, seconds)
    while True:
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, _SLEEP_CHUNK_SECONDS))
        if time.monotonic() < end:
            llm_queue.renew_lease()


# ── Token estimates ─────────────────────────────────────────────────────────


def _walk_tokens(value: Any, depth: int = 0) -> int:
    if depth > 12:
        return 0
    if isinstance(value, str):
        if value.startswith("data:"):
            return 0  # an inline image/file payload; counted by its part type
        return math.ceil(len(value) / _CHARS_PER_TOKEN)
    if isinstance(value, Mapping):
        kind = value.get("type")
        if kind in ("input_image", "image_url", "image"):
            return _IMAGE_TOKENS
        if kind in ("input_file", "document"):
            data = value.get("file_data") or (value.get("source") or {}).get("data") or ""
            return file_tokens(int(len(data) * 3 / 4) if isinstance(data, str) else 0)
        return sum(_walk_tokens(v, depth + 1) for v in value.values())
    if isinstance(value, (list, tuple)):
        return sum(_walk_tokens(v, depth + 1) for v in value)
    return 0


def file_tokens(num_bytes: int) -> int:
    """Rough token count of an attached file (PDF) from its size."""
    return min(_FILE_MAX_TOKENS, max(1_000, int(num_bytes) // _FILE_BYTES_PER_TOKEN))


def estimate_request_tokens(*payload: Any, max_output_tokens: int | None = None) -> int:
    """What Azure will count for a request at admission: its prompt (text by
    length, images and files by type) plus the output limit."""
    prompt = sum(_walk_tokens(p) for p in payload)
    return max(1, prompt + max(0, int(max_output_tokens or 0)))


# ── Pacing (token bucket per deployment) ────────────────────────────────────


@dataclass
class _Bucket:
    capacity: float
    tokens: float
    updated: float
    blocked_until: float = 0.0

    def refill(self, now: float) -> None:
        if now > self.updated:
            self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.capacity / 60.0)
            self.updated = now


_buckets: dict[tuple[str, str], _Bucket] = {}
_lock = threading.Lock()


def _bucket_key(base_url: str, model: str) -> tuple[str, str]:
    return ((base_url or "").rstrip("/").lower(), (model or "").lower())


def _bucket(base_url: str, model: str, tpm: int) -> _Bucket | None:
    """The deployment's bucket (created full), or None when pacing is off.
    A changed TPM setting rebuilds it."""
    if tpm <= 0:
        return None
    key = _bucket_key(base_url, model)
    now = time.monotonic()
    b = _buckets.get(key)
    if b is None or b.capacity != float(tpm):
        b = _Bucket(capacity=float(tpm), tokens=float(tpm), updated=now)
        _buckets[key] = b
    return b


def reset() -> None:
    """Test hook: forget every bucket."""
    with _lock:
        _buckets.clear()


def tokens_per_minute(model: str, s: Settings) -> int:
    """The TPM quota of a Foundry deployment: the AI Estimating deployment
    has its own setting, everything else shares the general one."""
    plans = (s.foundry_plans_model or "").strip().lower()
    if plans and (model or "").strip().lower() == plans:
        return int(s.foundry_plans_tokens_per_minute)
    return int(s.foundry_tokens_per_minute)


def admit(
    *,
    base_url: str,
    model: str,
    estimate: int,
    tier: str,
    deadline: float,
    s: Settings,
) -> float:
    """Reserve `estimate` tokens of the deployment's minute, waiting while the
    bucket is short or blocked by a recent 429. Returns the seconds waited.
    Raises LlmRateLimited when the wait would pass `deadline` (monotonic).

    A request bigger than half the usable bucket reserves half of it (it
    would otherwise wait for a full bucket and starve; Azure decides).
    Background tiers keep FOUNDRY_INTERACTIVE_RESERVE_FRACTION of the bucket
    free."""
    tpm = tokens_per_minute(model, s)
    reserve_fraction = 0.0 if tier == llm_gate.TIER_INTERACTIVE else float(s.foundry_interactive_reserve_fraction)
    waited = 0.0
    while True:
        with _lock:
            b = _bucket(base_url, model, tpm)
            if b is None:
                return waited
            now = time.monotonic()
            b.refill(now)
            floor = b.capacity * reserve_fraction
            # A request bigger than half the bucket is admitted against half
            # of it: otherwise it would need a completely full bucket and
            # starve under steady traffic. Azure has the final say (a 429 is
            # waited out like any other).
            need = min(float(estimate), (b.capacity - floor) / 2.0)
            if now >= b.blocked_until and b.tokens - need >= floor:
                b.tokens -= need
                return waited
            if now < b.blocked_until:
                wait = b.blocked_until - now
            else:
                short = (need + floor) - b.tokens
                wait = short * 60.0 / b.capacity
        wait = max(0.05, wait)
        if time.monotonic() + wait > deadline:
            logger.warning(
                "llm rate limit: %s pacing wait %.1fs would pass the %s deadline", model, wait, tier
            )
            raise LlmRateLimited()
        chunk = min(wait, _SLEEP_CHUNK_SECONDS)
        sleep(chunk)
        waited += chunk


def observe(*, base_url: str, model: str, headers: Mapping[str, str] | None, s: Settings) -> None:
    """Re-sync the bucket from the server's remaining-token count after a
    response. The server's number is the truth: it covers every worker and
    client sharing the deployment, and it already includes every request
    admitted so far (Azure counts at admission), so it may raise the local
    view (our estimates ran high) as well as lower it."""
    if not headers:
        return
    remaining = _header(headers, "x-ratelimit-remaining-tokens")
    if remaining is None:
        return
    try:
        value = float(remaining)
    except ValueError:
        return
    with _lock:
        b = _bucket(base_url, model, tokens_per_minute(model, s))
        if b is None:
            return
        now = time.monotonic()
        if now < b.blocked_until:
            return  # a fresh 429 outranks an older response's count
        b.refill(now)
        b.tokens = max(0.0, min(b.capacity, value))


def note_rate_limited(*, base_url: str, model: str, delay: float, s: Settings) -> None:
    """A 429 was answered: block the deployment's bucket for `delay` seconds
    and empty it, so this process's other threads stop sending too."""
    with _lock:
        b = _bucket(base_url, model, tokens_per_minute(model, s))
        if b is None:
            return
        now = time.monotonic()
        b.refill(now)
        b.blocked_until = max(b.blocked_until, now + max(0.0, delay))
        b.tokens = 0.0
        b.updated = now + max(0.0, delay)
