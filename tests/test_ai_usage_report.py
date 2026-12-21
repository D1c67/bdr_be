"""Daily AI usage report (services/ai_usage_report): covered days, the send
window, the card text, and poll_once against a fake Supabase client with the
Teams send stubbed; nothing here touches the network."""

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from app.services import ai_usage_report as ar
from app.services import notification_routing, teams_alerts

SETTINGS = SimpleNamespace(
    ai_usage_report_enabled=True,
    ai_usage_report_poll_interval_seconds=60,
    ai_usage_report_send_hour=5,
    ai_usage_report_send_minute=50,
    ai_usage_report_catchup_hours=4,
    frontend_url="https://bdr.example.com/",
)


def _local(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=ar.REPORT_TZ)


# ── covered_days ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 12, 21), [date(2026, 12, 18), date(2026, 12, 19), date(2026, 12, 20)]),  # Mon
        (date(2026, 12, 22), [date(2026, 12, 21)]),  # Tue
        (date(2026, 12, 23), [date(2026, 12, 22)]),  # Wed
        (date(2026, 12, 24), [date(2026, 12, 23)]),  # Thu
        (date(2026, 12, 25), [date(2026, 12, 24)]),  # Fri
    ],
)
def test_covered_days(today, expected):
    assert ar.covered_days(today) == expected


def test_covered_days_across_month_and_year():
    assert ar.covered_days(date(2027, 1, 4)) == [  # Monday
        date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3),
    ]
    assert ar.covered_days(date(2026, 12, 1)) == [date(2026, 11, 30)]  # Tuesday


# ── in_send_window ────────────────────────────────────────────────────────


def test_send_window_weekday_bounds():
    tue = (2026, 12, 22)
    assert not ar.in_send_window(_local(*tue, 5, 49), SETTINGS)  # before 5:50
    assert ar.in_send_window(_local(*tue, 5, 50), SETTINGS)      # start inclusive
    assert ar.in_send_window(_local(*tue, 9, 49), SETTINGS)      # catch-up
    assert not ar.in_send_window(_local(*tue, 9, 50), SETTINGS)  # horizon exclusive
    assert not ar.in_send_window(_local(*tue, 18, 0), SETTINGS)  # evening


def test_send_window_skips_weekends():
    assert not ar.in_send_window(_local(2026, 12, 19, 6, 0), SETTINGS)  # Saturday
    assert not ar.in_send_window(_local(2026, 12, 20, 6, 0), SETTINGS)  # Sunday
    assert ar.in_send_window(_local(2026, 12, 21, 6, 0), SETTINGS)      # Monday


# ── formatting ────────────────────────────────────────────────────────────


def test_format_tokens():
    assert ar.format_tokens(0) == "0"
    assert ar.format_tokens(950) == "950"
    assert ar.format_tokens(12_345) == "12.3K"
    assert ar.format_tokens(12_345_678) == "12.3M"
    assert ar.format_tokens(2_000_000) == "2M"
    assert ar.format_tokens(1_500_000_000) == "1.5B"
    assert ar.format_tokens(None) == "0"


def test_format_usd_and_duration():
    assert ar.format_usd(1234.5) == "$1,234.50"
    assert ar.format_usd(0) == "$0.00"
    assert ar.format_duration(42_000) == "42s"
    assert ar.format_duration(370_000) == "6m 10s"
    assert ar.format_duration(3_900_000) == "1h 5m"


# ── the card ──────────────────────────────────────────────────────────────


def _row(day="2026-12-18", provider="foundry", model="gpt-6.2-sol", **over):
    row = {
        "day": day,
        "provider": provider,
        "model": model,
        "calls": 1234,
        "failed": 0,
        "input_tokens": 12_345_678,
        "cached_tokens": 4_100_000,
        "output_tokens": 1_200_000,
        "reasoning_tokens": 0,
        "cost_usd": 45.67,
        "priced_calls": 1234,
        "usage_calls": 1234,
        "rate_limited_calls": 0,
        "rate_limit_wait_ms": 0,
    }
    row.update(over)
    return row


def _text(rows, days):
    card, summary = ar.build_report_card(rows, days, "https://bdr.example.com/")
    return ar.card_text(card), summary, card


def test_card_single_day():
    lines, summary, card = _text([_row(day="2026-12-21")], [date(2026, 12, 21)])
    assert lines == [
        "AI usage: Mon, Dec 21",
        "Total: $45.67, 12.3M in (4.1M cached), 1.2M out, 1,234 calls",
        "Microsoft Foundry gpt-6.2-sol: 1,234 calls, 12.3M in (4.1M cached), 1.2M out, $45.67",
        "[Open Settings] https://bdr.example.com/settings",
    ]
    assert summary == "AI usage: Mon, Dec 21 · $45.67"
    assert card["type"] == "AdaptiveCard"


def test_card_multi_day_monday_report():
    days = ar.covered_days(date(2026, 12, 21))
    rows = [
        _row(day="2026-12-18"),
        _row(
            day="2026-12-18", provider="openai", model="gpt-5", calls=10,
            input_tokens=950, cached_tokens=0, output_tokens=12_345, cost_usd=1.5,
            priced_calls=10, usage_calls=10,
        ),
        _row(day="2026-12-20", calls=1, input_tokens=100, cached_tokens=0,
             output_tokens=50, cost_usd=0.01, priced_calls=1, usage_calls=1),
    ]
    lines, summary, card = _text(rows, days)
    assert lines == [
        "AI usage: Fri Dec 18 to Sun Dec 20",
        "Total: $47.18, 12.3M in (4.1M cached), 1.2M out, 1,245 calls",
        "Fri, Dec 18: $47.17, 12.3M in (4.1M cached), 1.2M out, 1,244 calls",
        "Microsoft Foundry gpt-6.2-sol: 1,234 calls, 12.3M in (4.1M cached), 1.2M out, $45.67",
        "OpenAI gpt-5: 10 calls, 950 in, 12.3K out, $1.50",
        "Sat, Dec 19: No AI calls",
        "Sun, Dec 20: $0.01, 100 in, 50 out, 1 call",
        "Microsoft Foundry gpt-6.2-sol: 1 call, 100 in, 50 out, $0.01",
        "[Open Settings] https://bdr.example.com/settings",
    ]
    assert summary == "AI usage: Fri Dec 18 to Sun Dec 20 · $47.18"
    # Day headings are bold.
    headings = [
        b for b in card["body"][2:]
        if b["inlines"][0].get("weight") == "Bolder"
    ]
    assert [b["inlines"][0]["text"][:11] for b in headings] == [
        "Fri, Dec 18", "Sat, Dec 19", "Sun, Dec 20",
    ]


def test_card_zero_usage_still_says_so():
    lines, summary, _ = _text([], [date(2026, 12, 21)])
    assert lines[:2] == ["AI usage: Mon, Dec 21", "No AI calls that day."]
    assert summary == "AI usage: Mon, Dec 21 · No AI calls"
    lines, _, _ = _text([], ar.covered_days(date(2026, 12, 21)))
    assert lines[1] == "No AI calls on any of these days."


def test_card_self_hosted_has_no_token_cost():
    row = _row(provider="self_hosted", model="qwen3-4b", cost_usd=None, priced_calls=0)
    lines, summary, _ = _text([row], [date(2026, 12, 18)])
    assert lines[1] == "Total: $0.00, 12.3M in (4.1M cached), 1.2M out, 1,234 calls"
    assert lines[2].startswith("Self-hosted qwen3-4b: 1,234 calls")
    assert lines[2].endswith(", no per-token cost")


def test_card_partial_and_missing_prices():
    partial = _row(priced_calls=1000)
    missing = _row(provider="anthropic", model="claude-x", cost_usd=None, priced_calls=0)
    lines, _, _ = _text([partial, missing], [date(2026, 12, 18)])
    assert lines[1].startswith("Total: $45.67 (price not set for some calls),")
    assert "Microsoft Foundry gpt-6.2-sol: 1,234 calls, 12.3M in (4.1M cached), 1.2M out, " \
        "$45.67 (price not set for some calls)" in lines
    assert any(line.startswith("Anthropic claude-x:") and line.endswith(", price not set")
               for line in lines)


def test_card_failed_only_calls_cost_nothing():
    row = _row(provider="openai", model="gpt-5", calls=3, failed=3, input_tokens=0,
               cached_tokens=0, output_tokens=0, cost_usd=None, priced_calls=0, usage_calls=0)
    lines, _, _ = _text([row], [date(2026, 12, 18)])
    assert lines[2] == "3 calls failed"
    assert lines[3] == "OpenAI gpt-5: 3 calls, 0 in, 0 out, $0.00, 3 failed"


def test_card_rate_limit_and_failure_line():
    rows = [
        _row(rate_limited_calls=40, rate_limit_wait_ms=300_000, failed=2),
        _row(provider="openai", model="gpt-5", rate_limited_calls=2,
             rate_limit_wait_ms=70_000, failed=1),
    ]
    lines, _, _ = _text(rows, [date(2026, 12, 18)])
    assert lines[2] == "Rate limited: 42 calls waited 6m 10s in total; 3 calls failed"
    assert lines[3].endswith(", 2 failed")


def test_card_reasoning_tokens_shown():
    lines, _, _ = _text([_row(reasoning_tokens=800_000)], [date(2026, 12, 18)])
    assert "1.2M out (800K reasoning)" in lines[2]


# ── poll_once against a fake Supabase ─────────────────────────────────────


class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, sb, table, op="select", payload=None):
        self._sb = sb
        self._table = table
        self._op = op
        self._payload = payload
        self.filters = []

    def select(self, *a, **k):
        return self

    def eq(self, *a):
        self.filters.append(a)
        return self

    def upsert(self, payload, **kwargs):
        self._op = "upsert"
        self._payload = payload
        self.kwargs = kwargs
        return self

    def delete(self):
        self._op = "delete"
        return self

    def execute(self):
        self._sb.calls.append(
            SimpleNamespace(
                table=self._table, op=self._op, payload=self._payload, filters=self.filters
            )
        )
        responder = self._sb.responses.get((self._table, self._op), [])
        data = responder(self._payload) if callable(responder) else responder
        return _FakeResult(data)


class _FakeSupabase:
    def __init__(self, responses):
        self.calls = []
        self.responses = responses

    def table(self, name):
        return _FakeQuery(self, name)

    def rpc(self, name, params):
        return _FakeQuery(self, name, op="rpc", payload=params)


def _calls(fake, table, op):
    return [c for c in fake.calls if c.table == table and c.op == op]


def _echo_claims(payload):
    return [{"id": f"L{i}", "user_id": row["user_id"]} for i, row in enumerate(payload)]


# Monday 2026-12-21 05:55 PST == 13:55 UTC: inside the send window.
NOW = datetime(2026, 12, 21, 13, 55, tzinfo=timezone.utc)

PROFILES = [
    {"id": "u-it", "full_name": "Ivy Tech", "email": "ivy@g3.com", "role": "it_admin"},
    {"id": "u-it2", "full_name": "Ian Tech", "email": "ian@g3.com", "role": "it_admin"},
    {"id": "u-noemail", "full_name": "No Email", "email": None, "role": "it_admin"},
]


def _responses(over=None):
    responses = {
        ("profiles", "select"): PROFILES,
        (ar.LEDGER, "select"): [],
        ("llm_usage_summary", "rpc"): [_row(day="2026-12-18")],
        (ar.LEDGER, "upsert"): _echo_claims,
    }
    responses.update(over or {})
    return responses


@pytest.fixture
def setup(monkeypatch):
    def _setup(responses, now=NOW, configured=True, deliver=None):
        fake = _FakeSupabase(responses)
        monkeypatch.setattr(ar, "get_supabase", lambda: fake)
        monkeypatch.setattr(ar, "_now", lambda: now)
        monkeypatch.setattr(ar, "get_settings", lambda: SETTINGS)
        monkeypatch.setattr(notification_routing, "_overrides", lambda: {})
        monkeypatch.setattr(teams_alerts, "is_configured", lambda: configured)
        sent = []

        def _send(recipient, card, summary):
            sent.append((recipient["id"], card, summary))
            return deliver(recipient) if deliver else True

        monkeypatch.setattr(teams_alerts, "send_report_now", _send)
        return fake, sent

    return _setup


def test_poll_once_sends_to_it_admins(setup):
    fake, sent = setup(_responses())
    ar.poll_once()

    [rpc] = _calls(fake, "llm_usage_summary", "rpc")
    # Monday: from Friday 00:00 PST to Monday 00:00 PST, in UTC.
    assert rpc.payload == {
        "p_from": "2026-12-18T08:00:00+00:00",
        "p_to": "2026-12-21T08:00:00+00:00",
        "p_tz": "America/Los_Angeles",
    }
    [up] = _calls(fake, ar.LEDGER, "upsert")
    assert up.payload == [
        {"report_date": "2026-12-21", "user_id": "u-it"},
        {"report_date": "2026-12-21", "user_id": "u-it2"},
    ]
    assert [s[0] for s in sent] == ["u-it", "u-it2"]
    _, card, summary = sent[0]
    assert summary.startswith("AI usage: Fri Dec 18 to Sun Dec 20")
    assert not _calls(fake, ar.LEDGER, "delete")
    # Only IT Admins were asked for.
    [prof] = _calls(fake, "profiles", "select")
    assert ("role", "it_admin") in prof.filters and ("is_active", True) in prof.filters


def test_poll_once_tuesday_covers_yesterday(setup):
    fake, _ = setup(_responses(), now=datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc))
    ar.poll_once()
    [rpc] = _calls(fake, "llm_usage_summary", "rpc")
    assert rpc.payload["p_from"] == "2026-12-21T08:00:00+00:00"
    assert rpc.payload["p_to"] == "2026-12-22T08:00:00+00:00"


def test_poll_once_sends_on_zero_usage(setup):
    fake, sent = setup(_responses({("llm_usage_summary", "rpc"): []}))
    ar.poll_once()
    assert len(sent) == 2
    assert "No AI calls" in sent[0][2]


def test_poll_once_failed_delivery_releases_claim(setup):
    fake, sent = setup(_responses(), deliver=lambda r: r["id"] != "u-it2")
    ar.poll_once()
    assert len(sent) == 2
    [delete] = _calls(fake, ar.LEDGER, "delete")
    assert ("id", "L1") in delete.filters


def test_poll_once_send_exception_releases_claim(monkeypatch, setup):
    def _boom(recipient):
        raise RuntimeError("teams down")

    fake, _ = setup(_responses(), deliver=_boom)
    ar.poll_once()
    assert len(_calls(fake, ar.LEDGER, "delete")) == 2


def test_poll_once_no_double_send_when_claim_inserts_nothing(setup):
    fake, sent = setup(_responses({(ar.LEDGER, "upsert"): []}))
    ar.poll_once()
    assert _calls(fake, ar.LEDGER, "upsert")
    assert not sent


def test_poll_once_skips_rpc_when_everyone_already_has_it(setup):
    fake, sent = setup(
        _responses({(ar.LEDGER, "select"): [{"user_id": "u-it"}, {"user_id": "u-it2"}]})
    )
    ar.poll_once()
    assert not _calls(fake, "llm_usage_summary", "rpc")
    assert not _calls(fake, ar.LEDGER, "upsert")
    assert not sent


def test_poll_once_only_claims_the_remaining_recipients(setup):
    fake, sent = setup(_responses({(ar.LEDGER, "select"): [{"user_id": "u-it"}]}))
    ar.poll_once()
    [up] = _calls(fake, ar.LEDGER, "upsert")
    assert [r["user_id"] for r in up.payload] == ["u-it2"]
    assert [s[0] for s in sent] == ["u-it2"]


def test_poll_once_teams_not_configured_claims_nothing(setup):
    fake, sent = setup(_responses(), configured=False)
    ar.poll_once()
    assert not fake.calls and not sent


def test_poll_once_routing_off_claims_nothing(monkeypatch, setup):
    fake, sent = setup(_responses())
    monkeypatch.setattr(
        notification_routing, "_overrides",
        lambda: {("it_admin", "digest.ai_usage"): {"email": None, "teams": False}},
    )
    ar.poll_once()
    assert not _calls(fake, ar.LEDGER, "upsert") and not sent


def test_poll_once_outside_window_touches_nothing(setup):
    fake, sent = setup(_responses(), now=datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc))
    ar.poll_once()  # 5:00 AM PST
    assert not fake.calls and not sent


def test_poll_once_weekend_touches_nothing(setup):
    fake, sent = setup(_responses(), now=datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc))
    ar.poll_once()  # Saturday
    assert not fake.calls and not sent


# ── teams_alerts.send_report_now ──────────────────────────────────────────


RECIPIENT = {"id": "u-it", "email": "ivy@g3.com", "role": "it_admin"}


@pytest.fixture
def real_send(monkeypatch):
    monkeypatch.setattr(teams_alerts, "is_configured", lambda: True)
    monkeypatch.setattr(teams_alerts, "get_supabase", lambda: object())
    monkeypatch.setattr(teams_alerts.graph_email, "_active_test_session", lambda sb=None: False)
    monkeypatch.setattr(teams_alerts, "get_state", lambda uid: {"conversation_id": "c1"})
    delivered = []
    monkeypatch.setattr(
        teams_alerts, "_deliver",
        lambda uid, email, card, summary, state: delivered.append(uid) or state,
    )
    return delivered


def test_send_report_now_delivers(real_send):
    assert teams_alerts.send_report_now(RECIPIENT, {}, "s") is True
    assert real_send == ["u-it"]


def test_send_report_now_failure_returns_false(monkeypatch, real_send):
    def _fail(*a):
        raise teams_alerts.TeamsAlertError("nope")

    monkeypatch.setattr(teams_alerts, "_deliver", _fail)
    assert teams_alerts.send_report_now(RECIPIENT, {}, "s") is False


def test_send_report_now_switch_off_is_not_retried(monkeypatch, real_send):
    monkeypatch.setattr(teams_alerts, "get_state", lambda uid: {"enabled": False})
    assert teams_alerts.send_report_now(RECIPIENT, {}, "s") is True
    assert not real_send


def test_send_report_now_test_session_hold(monkeypatch, real_send):
    monkeypatch.setattr(teams_alerts.graph_email, "_active_test_session", lambda sb=None: True)
    assert teams_alerts.send_report_now(RECIPIENT, {}, "s") is True
    assert not real_send


def test_send_report_now_not_configured(monkeypatch, real_send):
    monkeypatch.setattr(teams_alerts, "is_configured", lambda: False)
    assert teams_alerts.send_report_now(RECIPIENT, {}, "s") is False
    assert not real_send
