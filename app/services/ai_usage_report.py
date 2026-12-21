"""Daily "AI usage and cost" report for the IT Admins, in Microsoft Teams.

Every weekday morning (5:50 AM America/Los_Angeles by default) the poller
sends each active IT Admin a BDR Alerts card (services/teams_alerts) with the
AI tokens and cost of the calendar days since the previous weekday report:
Tuesday to Friday cover yesterday, Monday covers Friday, Saturday and Sunday.
The card has a grand total, then one block per day (only when the report
covers more than one day) with a line per provider and model: calls, input
tokens (with the cached share), output tokens and cost. Teams only, no email.

The numbers come from llm_call_log through the llm_usage_summary() RPC (0230),
which rolls the rows up per office-calendar day, provider and model in SQL.
input_tokens includes cached_tokens and output_tokens includes
reasoning_tokens, exactly as the RPC returns them. Cost rules: self-hosted
calls have no per-token cost; a provider row with no priced call says "price
not set"; a row where only some calls were priced shows the partial sum and
says so. Rate-limit waits (HTTP 429 back-off) and failed calls get their own
line when there were any. A day with no AI calls still sends the card ("No
AI calls"), so the IT Admin can tell the report ran.

Recipients: active profiles with role it_admin and an email whose role is
routed to Teams for the "digest.ai_usage" event (Settings > Notification
routing). The person's own Teams switch still wins.

Idempotency and multi-worker safety: ai_usage_report_log rows are upserted
with ignore-duplicates against the (report_date, user_id) unique index; a
recipient gets the card only when their row was genuinely inserted, so two
uvicorn workers cannot double-send. Unlike the due digest's fire-and-forget
Teams copy, the card is sent synchronously (teams_alerts.send_report_now), so
a failed send deletes its claim row and the next tick retries that recipient.
If the app is down at send time, the report still goes out on the first tick
inside the catch-up window (default 4 hours), after which the day is skipped.
When Teams alerts are not configured on this server the poller claims
nothing.
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.core.roles import Role
from app.core.supabase_client import get_supabase
from app.services import notification_routing, teams_alerts

logger = logging.getLogger(__name__)

REPORT_TZ_NAME = "America/Los_Angeles"
REPORT_TZ = ZoneInfo(REPORT_TZ_NAME)

# The routing event (services/notification_routing) of this report.
ROUTING_EVENT = "digest.ai_usage"

LEDGER = "ai_usage_report_log"

PROVIDER_NAMES = {
    "foundry": "Microsoft Foundry",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "self_hosted": "Self-hosted",
}
# Providers that run on our own hardware: no per-token cost to report.
NO_TOKEN_COST = frozenset({"self_hosted"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Schedule ─────────────────────────────────────────────────────────────────


def covered_days(local_date: date) -> list[date]:
    """The calendar days a report sent on `local_date` covers, oldest first.

    Monday covers Friday, Saturday and Sunday; every other day covers
    yesterday. (Reports go out on weekdays only, see in_send_window.)
    """
    back = 3 if local_date.weekday() == 0 else 1
    return [local_date - timedelta(days=n) for n in range(back, 0, -1)]


def in_send_window(local: datetime, settings) -> bool:
    """Whether a tick at `local` (office time) should attempt today's report.

    Weekdays only, from the configured send time until the catch-up horizon.
    The ledger makes repeat ticks inside the window no-ops once sent.
    """
    if local.weekday() >= 5:
        return False
    start = local.replace(
        hour=settings.ai_usage_report_send_hour,
        minute=settings.ai_usage_report_send_minute,
        second=0,
        microsecond=0,
    )
    return start <= local < start + timedelta(hours=settings.ai_usage_report_catchup_hours)


def _day_start_utc(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=REPORT_TZ).astimezone(timezone.utc)


# ── Formatting ───────────────────────────────────────────────────────────────


def format_tokens(n: int | float | None) -> str:
    """950 -> "950", 12_345 -> "12.3K", 12_345_678 -> "12.3M"."""
    n = int(n or 0)
    for size, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(n) >= size:
            value = round(n / size, 1)
            text = f"{value:.1f}".removesuffix(".0")
            return f"{text}{suffix}"
    return f"{n:,}"


def format_usd(amount: float) -> str:
    """Two decimals with thousands separators: 1234.5 -> "$1,234.50"."""
    return f"${amount:,.2f}"


def format_duration(ms: int | float | None) -> str:
    """Milliseconds as "42s", "6m 10s" or "1h 5m"."""
    seconds = int(round((ms or 0) / 1000))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s" if seconds else f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _day_label(d: date, comma: bool = True) -> str:
    """"Mon, Dec 21" (or "Mon Dec 21" inside a range)."""
    sep = ", " if comma else " "
    return f"{d.strftime('%a')}{sep}{d.strftime('%b')} {d.day}"


def report_title(days: list[date]) -> str:
    if len(days) == 1:
        return f"AI usage: {_day_label(days[0])}"
    return f"AI usage: {_day_label(days[0], comma=False)} to {_day_label(days[-1], comma=False)}"


def _num(row: dict, key: str) -> int:
    return int(row.get(key) or 0)


def _cost(row: dict) -> float | None:
    value = row.get("cost_usd")
    return None if value is None else float(value)


def _cost_text(row: dict) -> str:
    """The cost part of a provider+model line."""
    if row.get("provider") in NO_TOKEN_COST:
        return "no per-token cost"
    cost = _cost(row)
    usage_calls = _num(row, "usage_calls")
    if cost is None:
        # Calls that never reported usage (all failed) cost nothing.
        return format_usd(0) if usage_calls == 0 else "price not set"
    if _num(row, "priced_calls") < usage_calls:
        return f"{format_usd(cost)} (price not set for some calls)"
    return format_usd(cost)


def _priced_fully(row: dict) -> bool:
    """False when a paid provider row has calls with usage but no price."""
    if row.get("provider") in NO_TOKEN_COST:
        return True
    return _num(row, "priced_calls") >= _num(row, "usage_calls")


def _tokens_text(row: dict) -> str:
    cached = _num(row, "cached_tokens")
    reasoning = _num(row, "reasoning_tokens")
    text = f"{format_tokens(_num(row, 'input_tokens'))} in"
    if cached:
        text += f" ({format_tokens(cached)} cached)"
    text += f", {format_tokens(_num(row, 'output_tokens'))} out"
    if reasoning:
        text += f" ({format_tokens(reasoning)} reasoning)"
    return text


def model_line(row: dict) -> str:
    """'Microsoft Foundry gpt-6.2-sol: 1,234 calls, 12.3M in (4.1M cached),
    1.2M out, $45.67' (plus ', 3 failed' when any call failed)."""
    provider = row.get("provider") or ""
    name = PROVIDER_NAMES.get(provider, provider or "Unknown provider")
    model = row.get("model") or "unknown model"
    line = (
        f"{name} {model}: {_plural(_num(row, 'calls'), 'call')}, "
        f"{_tokens_text(row)}, {_cost_text(row)}"
    )
    failed = _num(row, "failed")
    if failed:
        line += f", {failed:,} failed"
    return line


def _totals(rows: list[dict]) -> dict:
    keys = (
        "calls", "failed", "input_tokens", "cached_tokens", "output_tokens",
        "reasoning_tokens", "rate_limited_calls", "rate_limit_wait_ms",
    )
    totals: dict = {k: sum(_num(r, k) for r in rows) for k in keys}
    totals["cost"] = sum(_cost(r) or 0.0 for r in rows if r.get("provider") not in NO_TOKEN_COST)
    totals["fully_priced"] = all(_priced_fully(r) for r in rows)
    return totals


def _summary_text(totals: dict, prefix: str) -> str:
    """'<prefix>$45.67, 12.3M in (4.1M cached), 1.2M out, 1,234 calls'."""
    cost = format_usd(totals["cost"])
    if not totals["fully_priced"]:
        cost += " (price not set for some calls)"
    tokens = f"{format_tokens(totals['input_tokens'])} in"
    if totals["cached_tokens"]:
        tokens += f" ({format_tokens(totals['cached_tokens'])} cached)"
    tokens += f", {format_tokens(totals['output_tokens'])} out"
    return f"{prefix}{cost}, {tokens}, {_plural(totals['calls'], 'call')}"


def problems_line(totals: dict) -> str | None:
    """'Rate limited: 42 calls waited 6m 10s in total; 3 calls failed', or
    None when nothing was rate limited or failed."""
    parts = []
    limited = totals["rate_limited_calls"]
    if limited:
        part = f"Rate limited: {_plural(limited, 'call')}"
        if totals["rate_limit_wait_ms"]:
            part += f" waited {format_duration(totals['rate_limit_wait_ms'])} in total"
        parts.append(part)
    if totals["failed"]:
        parts.append(f"{_plural(totals['failed'], 'call')} failed")
    return "; ".join(parts) if parts else None


def _sort_key(row: dict):
    return (-(_cost(row) or 0.0), -_num(row, "calls"), row.get("provider") or "", row.get("model") or "")


def report_lines(rows: list[dict], days: list[date]) -> tuple[str, list[str], list[int]]:
    """The card's message line, its extra lines, and which of those lines
    are day headings (bold). `rows` are llm_usage_summary() rows."""
    totals = _totals(rows)
    if not totals["calls"]:
        span = "that day" if len(days) == 1 else "on any of these days"
        return f"No AI calls {span}.", [], []

    message = _summary_text(totals, "Total: ")
    lines: list[str] = []
    headings: list[int] = []
    problems = problems_line(totals)
    if problems:
        lines.append(problems)

    by_day: dict[date, list[dict]] = {d: [] for d in days}
    for row in rows:
        day = row.get("day")
        d = date.fromisoformat(day) if isinstance(day, str) else day
        by_day.setdefault(d, []).append(row)

    multi = len(days) > 1
    for d in sorted(by_day):
        day_rows = sorted(by_day[d], key=_sort_key)
        if multi:
            headings.append(len(lines))
            if day_rows:
                lines.append(_summary_text(_totals(day_rows), f"{_day_label(d)}: "))
            else:
                lines.append(f"{_day_label(d)}: No AI calls")
        lines.extend(model_line(r) for r in day_rows)
    return message, lines, headings


def build_report_card(rows: list[dict], days: list[date], base_url: str) -> tuple[dict, str]:
    """The Adaptive Card and the one-line Teams summary for one report."""
    title = report_title(days)
    message, lines, headings = report_lines(rows, days)
    card = teams_alerts.build_card(
        heading=title,
        message=message,
        project_label=None,
        cta_label="Open Settings",
        cta_url=f"{base_url.rstrip('/')}/settings",
        lines=lines,
    )
    # build_card lays out: title, message, then one block per line.
    offset = len(card["body"]) - len(lines)
    for i in headings:
        block = card["body"][offset + i]
        block["spacing"] = "Medium"
        block["inlines"][0]["weight"] = "Bolder"
    totals = _totals(rows)
    summary = f"{title} · {format_usd(totals['cost'])}" if totals["calls"] else f"{title} · No AI calls"
    return card, summary


def card_text(card: dict) -> list[str]:
    """The card's visible text, one entry per block (for logs and tests)."""
    out = []
    for block in card.get("body", []):
        out.append("".join(run.get("text", "") for run in block.get("inlines", [])))
    out.extend(f"[{a['title']}] {a['url']}" for a in card.get("actions", []))
    return out


# ── Poller ───────────────────────────────────────────────────────────────────


def fetch_usage(sb, days: list[date], today: date) -> list[dict]:
    """llm_usage_summary() rows for [start of the first covered day, start of
    today), office time."""
    params = {
        "p_from": _day_start_utc(days[0]).isoformat(),
        "p_to": _day_start_utc(today).isoformat(),
        "p_tz": REPORT_TZ_NAME,
    }
    return sb.rpc("llm_usage_summary", params).execute().data or []


def poll_once() -> None:
    settings = get_settings()
    local = _now().astimezone(REPORT_TZ)
    if not in_send_window(local, settings):
        return
    if not teams_alerts.is_configured():
        return  # Teams only: nothing could be delivered, so claim nothing
    sb = get_supabase()

    profiles = (
        sb.table("profiles")
        .select("id, full_name, email, role")
        .eq("role", Role.IT_ADMIN.value)
        .eq("is_active", True)
        .execute()
    ).data or []
    recipients = [
        p for p in profiles
        if p.get("email") and notification_routing.wants(p["role"], ROUTING_EVENT, "teams")
    ]
    if not recipients:
        return

    today = local.date()
    report_date = today.isoformat()
    # Cheap pre-check so the catch-up window's repeat ticks skip the RPC once
    # everyone has today's report. The upsert below is still the real claim.
    done = {
        r["user_id"]
        for r in (
            sb.table(LEDGER).select("user_id").eq("report_date", report_date).execute()
        ).data or []
    }
    recipients = [p for p in recipients if p["id"] not in done]
    if not recipients:
        return

    days = covered_days(today)
    rows = fetch_usage(sb, days, today)
    card, summary = build_report_card(rows, days, settings.frontend_url)

    # Claim before sending: only genuinely inserted ledger rows get the card.
    inserted = (
        sb.table(LEDGER)
        .upsert(
            [{"report_date": report_date, "user_id": p["id"]} for p in recipients],
            on_conflict="report_date,user_id",
            ignore_duplicates=True,
        )
        .execute()
    ).data or []

    by_id = {p["id"]: p for p in recipients}
    for row in inserted:
        profile = by_id.get(row["user_id"])
        if not profile:
            continue
        try:
            delivered = teams_alerts.send_report_now(profile, card, summary)
        except Exception:  # noqa: BLE001 - one bad recipient never stops the rest
            logger.exception(
                "AI usage report send failed (user=%s date=%s)", profile["id"], report_date
            )
            delivered = False
        if delivered:
            continue
        try:
            # Release the claim so the next tick retries this recipient.
            sb.table(LEDGER).delete().eq("id", row["id"]).execute()
        except Exception:  # noqa: BLE001
            logger.exception(
                "AI usage report claim rollback failed (user=%s date=%s); "
                "this recipient will not be retried today",
                profile["id"],
                report_date,
            )


async def polling_loop() -> None:
    interval = get_settings().ai_usage_report_poll_interval_seconds
    while True:
        try:
            await asyncio.to_thread(poll_once)
        except Exception:  # noqa: BLE001 - the loop must survive any tick failure
            logger.exception("AI usage report poll failed")
        await asyncio.sleep(interval)
