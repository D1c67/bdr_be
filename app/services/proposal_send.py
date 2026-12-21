"""Per-GC proposal generation and dispatch (Send Out, step 10).

Cross-GC isolation is the design driver: a proposal reaching the wrong GC
would be commercially damaging, so every layer re-proves the mapping —
generation stamps gc_id on the file and a content hash on the send row, and
`assert_send_isolation` re-verifies the exact bytes against the live GC row
immediately before each email. Sends are per-GC with independent failure.

Every GC on the project is a bid candidate; deciding NOT to bid to one is
done by simply never sending them a proposal. The stage ends only by the
PA's explicit "Done sending" (`complete_send_out`) — never automatically —
and the never-sent GCs recorded at that moment are the durable "did not bid
to them" evidence (there is no flag; the absence of a sent row IS the data).

Recipients: each GC has gc_contacts (0028); the PA picks contacts per send in
the confirm dialog (default all with an email). proposal_sends.gc_email holds
the recipient list a send actually used — written when the row is claimed for
sending so crash recovery can match it against email_log.to_addrs exactly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
from postgrest.exceptions import APIError

from app.core.config import get_settings
from app.core.roles import VERIFY_ROLES, Role
from app.core.supabase_client import get_supabase
from app.services import email_branding, graph_email, office_preview, project_gc_methods, storage
from app.services.notifications import audit, dismiss_notifications, notify_role, notify_user
from app.services.proposal_docx import (
    DOCX_MIME,
    ProposalContext,
    ProposalRenderError,
    REVISED_DATE_MARKER,
    build_filename,
    load_template_bytes,
    render_proposal,
    revision_label,
    validate_output,
    validate_pdf_isolation,
)

logger = logging.getLogger(__name__)

# Read-side claim staleness: a row stuck at 'sending' longer than this is
# presumed crashed and may be reclaimed (after the email_log duplicate check).
SENDING_STALE_MINUTES = 10

OUTCOME_UNKNOWN_PREFIX = "outcome unknown"
# Exceptions where Graph may have accepted the message even though we never
# read the response — retrying blindly could double-send.
_OUTCOME_UNKNOWN_EXC = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.RemoteProtocolError,
)

LABOR_TIME_TEXT = {"day_work": "DAY", "night_work": "NIGHT"}
WAGE_TEXT = {"prevailing_wage": "Prevailing Wage", "non_prevailing_wage": "Non-prevailing wage"}


class ProposalSendError(Exception):
    """User-actionable failure; the router surfaces .args[0] as the detail.
    `code` is an optional machine-readable error code (app/core/error_codes)
    for the refusals a frontend branches on; None for the rest."""

    def __init__(self, message: str, status_code: int = 409, code: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


# The X-Error-Code a DELETE on a GC the RFP matcher added carries: the only
# detach path for such a link is Unmerge (docs/RFP_MATCHING.md 3.7).
RFP_MATCH_UNMERGE_REQUIRED = "rfp_match_unmerge_required"


# ── amounts ────────────────────────────────────────────────────────────────


# Wire keys of the per-GC bid figures, in display order. 'material' is the
# residual materials bucket; the three breakouts are None while their section
# is not on the project.
AMOUNT_KEYS = ("material", "gear", "underground", "low_voltage", "labor")
_SECTION_AMOUNT_KEYS = ("gear", "underground", "low_voltage")



def _is_verifier(role: Role | str | None, verifier: bool | None) -> bool:
    """The caller's Verify standing: the router passes `verifier`
    (CurrentUser.is_verifier, which honours a per-person grant, 0231); a
    caller that does not falls back to the role alone."""
    if verifier is not None:
        return verifier
    try:
        return Role(role) in VERIFY_ROLES if role else False
    except ValueError:
        return False

def resolved_verify_numbers(originals: dict, verification: dict) -> dict[str, Decimal | None]:
    """Pure: the ten pricing figures (labor/residual-materials/section costs +
    the five markups) after the verify step. A COMMITTED snapshot is read as-is
    (the commit stored every resolved number): a NULL legacy figure is 0 and a
    NULL section figure is None, meaning the section was not part of the
    committed decomposition, which keeps legacy pre-sections snapshots (where
    materials_amount carries the full figure) computing exactly as before.
    Uncommitted: the draft override wins per key, else the live upstream
    figure; missing legacy figures resolve to 0, absent sections to None."""
    from app.routers.pricing import VERIFY_NUMBERS, VERIFY_SECTION_NUMBERS, _num

    committed = bool(verification and verification.get("committed_at"))
    final: dict[str, Decimal | None] = {}
    for key in VERIFY_NUMBERS:
        v = _num(verification, key)
        if v is None and not committed:
            v = originals.get(key)
        if v is None and key not in VERIFY_SECTION_NUMBERS:
            v = Decimal(0)
        final[key] = v
    return final


def amounts_from_final(final: dict[str, Decimal | None]) -> dict[str, Decimal | None]:
    """Pure: the default per-GC bid figures, each section's cost plus its
    project-wide markup. An absent section (cost None) stays None; a present
    section with no markup entered carries its cost as-is. The total sums the
    present figures only."""
    material = final["materials_amount"] + final["materials_markup_amount"]
    labor = final["labor_amount"] + final["labor_markup_amount"]
    out: dict[str, Decimal | None] = {"material": material}
    total = material + labor
    for key in _SECTION_AMOUNT_KEYS:
        amount = final[f"{key}_amount"]
        if amount is None:
            out[key] = None
        else:
            out[key] = amount + (final[f"{key}_markup_amount"] or Decimal(0))
            total += out[key]
    out["labor"] = labor
    out["total"] = total
    return out


def proposal_amounts(originals: dict, verification: dict) -> dict[str, Decimal | None]:
    """The green table's figures (material, present sections, labor, TOTAL).
    Committed snapshots are read as-is; uncommitted figures fall back to the
    upstream values (same semantics the verify step and pricing summary use)."""
    return amounts_from_final(resolved_verify_numbers(originals, verification))


def omit_zero_sections(amounts: dict[str, Decimal | None]) -> dict[str, Decimal | None]:
    """Pure: a breakout section whose figure resolves to $0 is dropped from the
    outbound document (a "$0.00" pricing-box row is not a bid), exactly as if
    the section were not on the project: its row is removed and its stamp is
    NULL. Applied ONLY on the document pipeline, at generation and at the
    send/mark staleness compare, so the two always agree; the internal editors
    (pricing summary, GC Pricing) keep showing the zero. Material and labor are
    never dropped (the template requires their rows), and the total is
    untouched (a zero contributed nothing to it)."""
    out = dict(amounts)
    for key in _SECTION_AMOUNT_KEYS:
        if out.get(key) == 0:
            out[key] = None
    return out


def pricing_basis(final: dict[str, Decimal | None]) -> dict[str, Decimal | None]:
    """Pure: the shared cost basis and default markups every per-GC price
    decomposes against. The costs are the project's: a per-GC price change
    never moves them; it lands entirely in that GC's markup. A section not on
    the project has a None cost and a None markup."""
    return {
        "material_cost": final["materials_amount"],
        "gear_cost": final["gear_amount"],
        "underground_cost": final["underground_amount"],
        "low_voltage_cost": final["low_voltage_amount"],
        "labor_cost": final["labor_amount"],
        "material_markup": final["materials_markup_amount"],
        "gear_markup": final["gear_markup_amount"],
        "underground_markup": final["underground_markup_amount"],
        "low_voltage_markup": final["low_voltage_markup_amount"],
        "labor_markup": final["labor_markup_amount"],
    }


def gc_markups(
    basis: dict[str, Decimal | None], resolved: dict[str, Decimal | None]
) -> dict[str, Decimal | None]:
    """Pure: one GC's effective markups: its resolved price minus the shared
    cost basis, per section. Changing a GC's figure for one section moves only
    that section's markup. A below-cost price yields a negative markup, carried
    as-is: never clamped and never rebalanced into the cost side. Absent
    sections produce None."""
    out: dict[str, Decimal | None] = {}
    for key in AMOUNT_KEYS:
        cost = basis[f"{key}_cost"]
        price = resolved[key]
        out[f"{key}_markup"] = price - cost if cost is not None and price is not None else None
    return out


def resolve_gc_amounts(
    defaults: dict[str, Decimal | None], gc: dict
) -> dict[str, Decimal | None]:
    """One GC's bid figures: G3 sometimes bids different numbers to different
    GCs, so a per-GC override (project_gcs) wins per figure over the
    committed-pricing default. Sections not on the project stay None. The total
    always re-sums over the present figures, never stored."""
    out: dict[str, Decimal | None] = {}
    for key in AMOUNT_KEYS:
        override = gc.get(f"{key}_override")
        out[key] = override if override is not None else defaults.get(key)
    out["total"] = sum((v for v in out.values() if v is not None), Decimal(0))
    return out


# proposal_sends stamp columns, keyed by their wire/amount name.
_STAMP_COLUMNS = {
    "material": "material_amount",
    "gear": "gear_amount",
    "underground": "underground_amount",
    "low_voltage": "low_voltage_amount",
    "labor": "labor_amount",
}


def stamped_amounts(row: dict) -> dict[str, Decimal | None] | None:
    """The five figures rendered into this row's document at generation time
    (None per key = that section was not on the project); None for rows
    generated before per-GC amounts existed (nothing to check)."""
    if row.get("material_amount") is None and row.get("labor_amount") is None:
        return None
    return {key: _dec(row.get(col)) for key, col in _STAMP_COLUMNS.items()}


def stamp_figures(stamped: dict[str, Decimal | None]) -> tuple[str, ...]:
    """The formatted figures a stamped document must carry: material, each
    stamped section, labor, then the re-summed total (same ordering the box
    renders)."""
    values = [stamped.get(key) for key in AMOUNT_KEYS]
    present = [v for v in values if v is not None]
    total = sum(present, Decimal(0))
    return tuple(format_money(v) for v in present) + (format_money(total),)


def section_validation_kwargs(
    stamped: dict[str, Decimal | None] | None, includes_generator: bool
) -> dict:
    """Pure: the section-aware kwargs validate_output / validate_pdf_isolation
    take, derived from a row's stamps. A NULL section stamp means that row was
    removed from the document, so its label must be absent; the generator
    caption exists only when the gear row itself was rendered. Pre-feature rows
    (no stamps) skip the section checks entirely, keeping their behavior."""
    if stamped is None:
        return {"includes_generator": False, "removed_sections": ()}
    return {
        "includes_generator": includes_generator and stamped.get("gear") is not None,
        "removed_sections": tuple(
            key for key in _SECTION_AMOUNT_KEYS if stamped.get(key) is None
        ),
    }


def format_money(d: Decimal) -> str:
    if d == d.to_integral_value():
        return f"${d:,.0f}"
    return f"${d:,.2f}"


def lines_hash(lines: list[str]) -> str:
    return hashlib.sha256(json.dumps(lines, separators=(",", ":")).encode()).hexdigest()


# ── cover email ────────────────────────────────────────────────────────────

GC_NAME_TOKEN = "<GC Name>"


def build_cover_email(project: dict) -> tuple[str, str]:
    """Subject + plain-text cover note. Plain text is the editable/stored form;
    the G3-branded HTML shell (logo + signature) is applied at send time via
    `email_branding.render_proposal_email`. The closing identity lives in the
    signature block, so the body must NOT re-sign "G3 Electrical"."""
    subject = f"[G3 Electrical] Proposal — {project['name']} ({project['number']})"
    body = (
        f"Dear {GC_NAME_TOKEN},\n\n"
        f"G3 Electrical is pleased to submit our proposal for "
        f"{project['name']} ({project['number']}). Please find our proposal attached.\n\n"
        f"We appreciate the opportunity to bid and look forward to working with you.\n\n"
        f"Thank you,"
    )
    return subject, body


def revised_cover_subject(project: dict) -> str:
    """The Send Out subject for a GC that already received an auto send
    (docs/AUTO_SEND.md 6.4): the GC holds a proposal, so this one is the
    revision. It differs from the auto send subject too, so the crash reclaim
    can never take an auto send email as proof of a Send Out email."""
    return f"[G3 Electrical] Revised Proposal: {project['name']} ({project['number']})"


def build_revised_cover_email(
    project: dict, revision_number: int | None = None
) -> tuple[str, str]:
    """Default subject + plain-text body for a revised proposal
    (docs/PROPOSAL_REVISIONS.md). Same tone and signature rule as
    build_cover_email; the body says this is a revision and that it supersedes
    the proposal sent earlier. Revise proposal names Revision N; a Send Out to a
    GC that already got an auto send has no number. The sender may edit both."""
    subject = revised_cover_subject(project)
    attached = (
        f"Please find Revision {revision_number} of our proposal attached."
        if revision_number
        else "Please find our revised proposal attached."
    )
    body = (
        f"Dear {GC_NAME_TOKEN},\n\n"
        f"G3 Electrical is pleased to submit our revised proposal for "
        f"{project['name']} ({project['number']}). {attached} It supersedes the proposal we "
        f"sent earlier for this project.\n\n"
        f"We appreciate the opportunity to bid and look forward to working with you.\n\n"
        f"Thank you,"
    )
    return subject, body


def auto_sent_gc_ids(project_id: str) -> set[str]:
    """GC ids that already got an auto send email for this project. Best
    effort: any failure (the 0159 tables not there yet, a read hiccup) answers
    the empty set, so the normal subject goes out."""
    try:
        from app.services import auto_send

        return {str(g) for g in auto_send.auto_sent_gc_ids(project_id)}
    except Exception:  # noqa: BLE001 - a subject choice must never block a send
        logger.exception("auto sent GC lookup failed for %s", project_id)
        return set()


def auto_sent_gc_ids_required(project_id: str) -> set[str]:
    """auto_sent_gc_ids for the paths that decide whether a document must say
    it is revised. Unlike the subject lookup above this one fails closed: a read
    hiccup must not send a GC an unmarked second proposal."""
    from app.services import auto_send

    try:
        return {str(g) for g in auto_send.auto_sent_gc_ids(project_id)}
    except Exception as exc:  # noqa: BLE001 - reported to the user as a retry
        logger.exception("auto sent GC lookup failed for %s", project_id)
        raise ProposalSendError(
            "Could not check which GCs already received a proposal. Nothing was changed. Retry."
        ) from exc


UNMARKED_DOCUMENT_MESSAGE = (
    "This GC already received a proposal, so this one must be marked as revised. "
    "Regenerate its document."
)


def holds_revised_document(row: dict, file_row: dict, project: dict) -> bool:
    """The document is the unnumbered revised form (a Send Out to a GC that
    already got an auto send). The filename is that record: it is checked
    against the row's GC and the markers are proven in the bytes."""
    return file_row.get("filename") == build_filename(
        project["number"], row["gc_name"], revised=True
    )


def cover_subject_for(project: dict, gc_id: str | None, auto_sent: set[str]) -> str:
    """The Send Out (and re-send) subject for one GC: the revised subject when
    `gc_id` is in `auto_sent`, otherwise the normal cover subject unchanged.
    It feeds send_mail; the stuck-send reclaim accepts either Send Out
    subject (send_out_subjects), because the auto sent set a crashed request
    saw may differ from the one the reclaiming request sees."""
    if gc_id and str(gc_id) in auto_sent:
        return revised_cover_subject(project)
    return build_cover_email(project)[0]


def send_out_subjects(project: dict) -> list[str]:
    """Both subjects a Send Out (or re-send) email can carry: the proof set
    for the crash reclaim. Never the auto send subject, so an auto send email
    can never count as proof of a Send Out email."""
    return [build_cover_email(project)[0], revised_cover_subject(project)]


def _subject_list(subject: str | list[str] | tuple[str, ...]) -> list[str]:
    return [subject] if isinstance(subject, str) else list(subject)


# ── shared queries ─────────────────────────────────────────────────────────


def _dec(v) -> Decimal | None:
    return Decimal(str(v)) if v is not None else None


def _project_gcs(project_id: str) -> list[dict]:
    rows = (
        get_supabase()
        .table("project_gcs")
        .select(
            "proposal_material_amount, proposal_gear_amount,"
            " proposal_underground_amount, proposal_low_voltage_amount,"
            " proposal_labor_amount, pricing_approval_status,"
            " general_contractors(id, name, gc_contacts(id, name, email))"
        )
        .eq("project_id", project_id)
        .execute()
    ).data or []
    out = []
    for r in rows:
        gc = r.get("general_contractors") or {}
        if gc.get("id"):
            out.append(
                {
                    "id": gc["id"],
                    "name": gc["name"],
                    "contacts": gc.get("gc_contacts") or [],
                    # 'pending' locks this GC out of generate / send / amount
                    # edits until an Executive decides (0118).
                    "pricing_approval_status": r.get("pricing_approval_status"),
                    "material_override": _dec(r.get("proposal_material_amount")),
                    "gear_override": _dec(r.get("proposal_gear_amount")),
                    "underground_override": _dec(r.get("proposal_underground_amount")),
                    "low_voltage_override": _dec(r.get("proposal_low_voltage_amount")),
                    "labor_override": _dec(r.get("proposal_labor_amount")),
                }
            )
    return out


def join_recipients(recipients: list[str]) -> str:
    """Single source of the recipient-list string format. MUST match
    graph_email.send_mail's email_log.to_addrs join (', ') — crash recovery
    proves a send happened by exact string equality between the two."""
    return ", ".join(recipients)


def resolve_recipients(live_gc: dict, chosen_ids: list[str] | None) -> list[str]:
    """Emails for a send: the chosen contacts', or every contact with an email
    when no explicit choice was posted. Raises if a chosen contact vanished or
    lost its email — the PA confirmed a list that no longer exists, so fail
    closed and make them reopen the dialog. Sorted for determinism."""
    contacts = {c["id"]: c for c in (live_gc.get("contacts") or [])}
    if chosen_ids is None:
        picked = [c for c in contacts.values() if c.get("email")]
    else:
        picked = []
        for cid in dict.fromkeys(chosen_ids):  # de-dupe, keep order
            contact = contacts.get(cid)
            if not contact or not contact.get("email"):
                raise ProposalSendError(
                    f"A selected contact for {live_gc.get('name', 'this GC')} is no longer "
                    "on file (or has no email) — reopen the send dialog and review recipients."
                )
            picked.append(contact)
    return sorted({c["email"] for c in picked})


def cc_recipients(recipients: list[str]) -> list[str]:
    """The internal bids desk, copied on every proposal that goes out to a GC.
    Deliberately NOT merged into `recipients`: the To line is the isolation
    contract (assert_send_isolation requires every To address to be a live
    contact of this one GC, and gc_email to equal join_recipients exactly), so
    the CC rides alongside it instead. Configured via PROPOSAL_CC; empty
    disables it. Dropped when the address is already on the To line so nobody
    is addressed twice."""
    addr = (get_settings().proposal_cc or "").strip()
    if not addr:
        return []
    lowered = {r.lower() for r in recipients}
    return [] if addr.lower() in lowered else [addr]


def resolve_cc(
    live_gc: dict, cc_ids: list[str] | None, to_emails: list[str]
) -> tuple[list[str], list[dict] | None]:
    """Same-GC contacts the sender chose to CC on this GC's one email.

    Returns (cc email addresses, jsonb snapshot for proposal_send_events).
    Company scoping is structural: ids resolve against THIS GC's contacts only,
    so a contact from another company can never ride along. Raises when a
    chosen contact vanished or has no email (the sender confirmed a list that
    no longer exists; fail closed, same contract as resolve_recipients).
    Anyone already on the To line is dropped, not doubled. The CC stays out of
    gc_email / email_log.to_addrs: the To line is the isolation contract."""
    if not cc_ids:
        return [], None
    contacts = {c["id"]: c for c in (live_gc.get("contacts") or [])}
    lowered_to = {e.lower() for e in to_emails}
    seen: set[str] = set()
    picked: list[dict] = []
    for cid in dict.fromkeys(cc_ids):  # de-dupe, keep order
        contact = contacts.get(cid)
        if not contact or not contact.get("email"):
            raise ProposalSendError(
                f"A CC contact for {live_gc.get('name', 'this GC')} is no longer on "
                "file (or has no email) — reopen the send dialog and review recipients."
            )
        email = contact["email"]
        if email.lower() in lowered_to or email.lower() in seen:
            continue
        seen.add(email.lower())
        picked.append(contact)
    if not picked:
        return [], None
    snapshot = [
        {"gc_contact_id": c["id"], "name": c.get("name"), "email": c["email"]}
        for c in picked
    ]
    return [c["email"] for c in picked], snapshot


def selected_contacts_by_gc(project_id: str) -> dict[str, list[str]]:
    """gc_id → the project's preferred bid contact ids (project_gc_contacts).
    Advisory: the Send Out dialog seeds and highlights these; the send path
    itself only honors what the confirm dialog actually posts."""
    rows = (
        get_supabase()
        .table("project_gcs")
        .select("gc_id, project_gc_contacts(gc_contact_id)")
        .eq("project_id", project_id)
        .execute()
    ).data or []
    return {
        r["gc_id"]: sorted(
            s["gc_contact_id"] for s in (r.get("project_gc_contacts") or [])
        )
        for r in rows
    }


def align_sections_to_basis(sections: dict[str, dict], basis: dict) -> dict[str, dict]:
    """A snapshot committed before the sections release has no breakout
    decomposition: its basis cost is null even when the category is live on the
    project, and set_gc_amounts 409s any override for it. The editors key off
    `present`, so it must mirror the basis, not the live partition, or the UI
    would offer a column every save rejects."""
    out = dict(sections)
    for key in ("gear", "underground", "low_voltage"):
        if basis.get(f"{key}_cost") is None and out.get(key, {}).get("present"):
            out[key] = {**out[key], "present": False}
    return out


def amounts_overview(project_id: str) -> dict:
    """The GC Pricing numbers editor's data: the pricing-base default plus each
    GC's overrides and resolved per-section figures. Absent sections are null
    everywhere (default, override, resolved, markup). Decimals go over the wire
    as strings (pricing_summary convention)."""
    from app.routers.pricing import (
        _get_one,
        _materials_rows,
        _sections_wire,
        _verify_originals,
        section_summary,
    )

    verification = _get_one("verifications", project_id)
    committed = bool(verification and verification.get("committed_at"))
    # The per-GC base: committed overrides win per key, else the upstream Markup
    # figure. Computed even before the Verify commit so the GC Pricing step (which
    # runs *before* Verify) always has a base for each GC to override against; the
    # `committed` flag below still tells the UI whether pricing is locked.
    final = resolved_verify_numbers(_verify_originals(project_id), verification or {})
    basis = pricing_basis(final)
    defaults = amounts_from_final(final)
    sections = align_sections_to_basis(
        _sections_wire(section_summary(_materials_rows(project_id))), basis
    )

    locked = {
        r["gc_id"]
        for r in (
            get_supabase()
            .table("proposal_sends")
            .select("gc_id, status")
            .eq("project_id", project_id)
            .in_("status", ["sent", "sending"])
            .execute()
        ).data
        or []
    }
    # An open revised proposal reopens the GCs it will re-bid
    # (docs/PROPOSAL_REVISIONS.md); a live row mid-send stays locked.
    from app.services import proposal_revisions

    locked -= proposal_revisions.unlocked_gc_ids(project_id, sb=get_supabase())

    def _s(v: Decimal | None) -> str | None:
        return str(v) if v is not None else None

    gcs = []
    for gc in sorted(_project_gcs(project_id), key=lambda g: g["name"].lower()):
        resolved = resolve_gc_amounts(defaults, gc)
        markups = gc_markups(basis, resolved)
        entry = {"gc_id": gc["id"], "gc_name": gc["name"]}
        for key in AMOUNT_KEYS:
            entry[f"{key}_override"] = _s(gc[f"{key}_override"])
        for key in AMOUNT_KEYS:
            entry[key] = _s(resolved[key])
        entry["total"] = _s(resolved["total"])
        # This GC's effective markups (price minus shared cost, per section):
        # the ONLY thing a per-GC price change moves. Negative when the GC is
        # being bid below cost.
        for key in AMOUNT_KEYS:
            entry[f"{key}_markup"] = _s(markups[f"{key}_markup"])
        entry["locked"] = gc["id"] in locked
        gcs.append(entry)
    return {
        "committed": committed,
        "default": {
            "material": _s(defaults["material"]),
            "gear": _s(defaults["gear"]),
            "underground": _s(defaults["underground"]),
            "low_voltage": _s(defaults["low_voltage"]),
            "labor": _s(defaults["labor"]),
            "total": _s(defaults["total"]),
        },
        # The shared decomposition the per-GC figures read against: section
        # costs (never moved by a per-GC edit) plus the project-default markups.
        "basis": {k: _s(v) for k, v in basis.items()},
        # Which sections are on the project, with the category names behind
        # each (raw DB strings); drives which editors/rows the UI renders.
        "sections": sections,
        "gcs": gcs,
    }


# Send-out lane heads at which per-GC proposal work is still allowed: from GC
# Pricing (where the numbers are first set) through Bid Outcome. The stage head
# stopped being the lock here once GCs could be added late — a GC joining the
# project after "Done sending" still needs a document generated and sent, and a
# GC that already has the bid may need it emailed again.
#
# What protects an already-submitted bid is the PER-GC lock, not the stage: a
# row at 'sent'/'sending' refuses amount edits (set_gc_amounts), is excluded
# from generation targets, and is skipped by send_proposals. Those rules hold
# at every head, so widening the window cannot disturb a bid already out.
GC_AMOUNTS_EDITABLE_HEADS = frozenset(
    {"gc_pricing", "verify", "send_out", "submitted", "bid_outcome"}
)

# Heads at which documents may be generated and proposals sent / re-sent.
# Same set, named separately because they answer different questions.
SEND_WINDOW_HEADS = GC_AMOUNTS_EDITABLE_HEADS


def assert_gc_amounts_editable(current_task: str | None) -> None:
    if current_task not in GC_AMOUNTS_EDITABLE_HEADS:
        raise ProposalSendError(
            "GC pricing cannot be changed before the bid reaches GC Pricing."
        )


# Shared with the scope-line routes (routers/proposals._assert_not_abandoned).
ABANDONED_MESSAGE = "This bid has been abandoned, so proposal work is closed."


def send_window_head(project_id: str) -> str:
    """The send_out lane head, asserting proposal work is allowed at it.

    Replaces the old `current_task != "send_out"` guard on generate/send/mark.
    Send Out is still where the bid normally goes out; Submitted and Bid Outcome
    stay open so a late-added GC can be bid and any GC can be sent its document
    again. Only `complete_send_out` still demands the head be exactly 'send_out'
    — it is the transition itself, and it may only happen once."""
    from app.services import workflow

    head = workflow.load_category_state(project_id).get("send_out", {}).get("current_task")
    if head not in SEND_WINDOW_HEADS:
        raise ProposalSendError("Project has not reached the Send Out stage.")
    # An abandoned bid keeps its lane head, so the window would otherwise stay
    # open forever: no late GC, pricing request, document or email for it.
    rows = (
        get_supabase().table("projects").select("abandoned_at").eq("id", project_id)
        .limit(1).execute()
    ).data or []
    if rows and rows[0].get("abandoned_at"):
        raise ProposalSendError(ABANDONED_MESSAGE)
    return head


# Heads at which a per-GC price change goes through Executive approval (0118).
# The bid already went out, so a GC joining now is bid from the GC list in the
# project side menu, and any price the sender wants for it is checked by an
# Executive before a document is generated or sent. The project stays on its
# stage throughout: this is a per-GC lock, never a re-verify bounce.
PRICING_APPROVAL_HEADS = frozenset({"submitted", "bid_outcome"})
PENDING_APPROVAL_MESSAGE = "This GC's pricing change is awaiting executive approval."


def _not_pending(query):
    """PostgREST filter for "this link is not awaiting an Executive". A plain
    neq drops NULL rows (NULL <> 'pending' is not true), so both arms are
    spelled out. Applied to the UPDATE itself, it is the compare-and-set that
    makes request / direct-edit transitions atomic across workers."""
    return query.or_("pricing_approval_status.is.null,pricing_approval_status.neq.pending")


def gone_out_rule(head: str | None, reverify_return_stage: str | None) -> bool:
    """Pure: the bid has gone out when the send_out head is past the send, or
    is parked at 'verify' by a post-submission re-verify bounce that will
    return to such a head. `bid_has_gone_out` delegates here; callers that
    already hold the project row (the list-route counts) evaluate it inline."""
    if head in PRICING_APPROVAL_HEADS:
        return True
    return head == "verify" and reverify_return_stage in PRICING_APPROVAL_HEADS


def bid_has_gone_out(sb, project_id: str, head: str | None) -> bool:
    """Whether the bid already went out to GCs, independent of a re-verify
    bounce. A post-submission pricing edit parks the send_out head at 'verify'
    (workflow.reopen_verify) and records where to return; the post-send-out
    rules (0118) must keep holding through that window, otherwise a writer
    could price a late GC with no approval and the figures would ship on the
    re-commit."""
    if head in PRICING_APPROVAL_HEADS:
        return True
    if head != "verify":
        return False
    rows = (
        sb.table("projects").select("reverify_return_stage").eq("id", project_id)
        .limit(1).execute()
    ).data or []
    return bool(rows) and gone_out_rule(head, rows[0].get("reverify_return_stage"))


def block_if_sending(project_id: str, gc_id: str, *, include_sent: bool = False) -> None:
    """Refuse (409) while a proposal send to this GC is in flight, or, with
    `include_sent`, once one has gone out. Dropping a GC mid-send would trip
    the isolation assertions and mark the send failed; a sent proposal makes
    an unmerge impossible. A pre-check only: `mark_submitted` writes 'sent'
    with no 'sending' phase, so the guard that counts on removal is the
    conditional delete in `remove_gc_link`."""
    statuses = ["sending", "sent"] if include_sent else ["sending"]
    rows = (
        get_supabase()
        .table("proposal_sends")
        .select("id, status")
        .eq("project_id", project_id)
        .eq("gc_id", gc_id)
        .in_("status", statuses)
        .limit(1)
        .execute()
    ).data or []
    if not rows:
        return
    if rows[0].get("status") == "sent":
        raise ProposalSendError("This GC's proposal has already been sent.")
    raise ProposalSendError(
        "A proposal send to this GC is in progress or unresolved: wait or retry it first."
    )


def _open_system_link(sb, project_id: str, gc_id: str) -> dict | None:
    """The open rfp_project_matches merge for this pair (regardless of
    gc_added, so a crash-resume row is covered). None when the RFP feature is
    off: the table may not exist on that deployment."""
    if not get_settings().rfp_ingest_enabled:
        return None
    rows = (
        sb.table("rfp_project_matches")
        .select("id, gc_added, project_gc_id")
        .eq("project_id", project_id)
        .eq("gc_id", gc_id)
        .eq("kind", "merged")
        .is_("unmerged_at", "null")
        .limit(1)
        .execute()
    ).data or []
    return rows[0] if rows else None


def remove_gc_link(
    project_id: str,
    gc_id: str,
    *,
    link_id: str | None = None,
    refuse_if_sent: bool = False,
    via_unmerge: bool = False,
) -> bool:
    """Detach one GC from a project (the body of DELETE /projects/{id}/gcs/{gc_id},
    shared with the RFP unmerge; docs/RFP_MATCHING.md 3.7). Returns True when
    a link was deleted, False when there was nothing left to delete.

    a. `retire_unsent_proposals` FIRST: the claim. Its conditional update on
       status in (generated, failed) touches the same rows, under the same
       condition, that a send (claim to 'sending') or mark-submitted (claim
       to 'sent') updates, so the row lock makes exactly one side win.
    b. The SQL function remove_project_gc_unless_sent deletes the link in one
       statement unless a proposal_sends row for the pair is 'sending' (or,
       with `refuse_if_sent`, 'sent' too). By `link_id` when given, so a GC a
       person removed and re-added after a merge (a new id) is never deleted.
       A null return is disambiguated by re-selecting the link, never by
       reading proposal_sends: a link still present means the function
       refused because of a send (409); no link means already removed (False).
    c. The GC's pending pricing-approval notifications are dismissed.

    A GC the RFP matcher added (an open merged rfp_project_matches row) is
    refused unless `via_unmerge`: Unmerge is its only detach path.
    """
    sb = get_supabase()
    if not via_unmerge and _open_system_link(sb, project_id, gc_id):
        raise ProposalSendError(
            "This GC was added by RFP ingestion. Use Unmerge in the Merged by System "
            "modal to detach it.",
            code=RFP_MATCH_UNMERGE_REQUIRED,
        )
    retire_unsent_proposals(project_id, gc_id)
    deleted = (
        sb.rpc(
            "remove_project_gc_unless_sent",
            {
                "p_link_id": link_id,
                "p_project_id": project_id,
                "p_gc_id": gc_id,
                "p_refuse_if_sent": bool(refuse_if_sent),
            },
        ).execute()
    ).data
    if not deleted:
        query = sb.table("project_gcs").select("id").eq("project_id", project_id)
        query = query.eq("id", link_id) if link_id else query.eq("gc_id", gc_id)
        if (query.limit(1).execute()).data:
            if refuse_if_sent:
                raise ProposalSendError(
                    "A proposal to this GC has been sent or is sending, so it cannot be "
                    "removed now."
                )
            raise ProposalSendError(
                "A proposal send to this GC is in progress or unresolved: wait or retry "
                "it first."
            )
        return False
    # A removed GC leaves no dangling Executive task: its pending price-change
    # request (if any) is gone with the row, so its notifications go too.
    dismiss_notifications(
        project_id=project_id, types=["gc_pricing.approval_requested"], gc_id=gc_id
    )
    return True


def _gc_pending_now(sb, project_id: str, gc_id: str) -> bool:
    """Live read of one link's approval state (the per-row re-check a send or
    mark-submitted runs right after claiming that GC's row)."""
    rows = (
        sb.table("project_gcs").select("pricing_approval_status")
        .eq("project_id", project_id).eq("gc_id", gc_id).limit(1).execute()
    ).data or []
    return bool(rows) and rows[0].get("pricing_approval_status") == "pending"


def _gc_on_project(sb, project_id: str, gc_id: str) -> bool:
    rows = (
        sb.table("project_gcs").select("id").eq("project_id", project_id)
        .eq("gc_id", gc_id).limit(1).execute()
    ).data or []
    return bool(rows)
_OVERRIDE_COLUMNS = (
    ("material", "proposal_material_amount"),
    ("gear", "proposal_gear_amount"),
    ("underground", "proposal_underground_amount"),
    ("low_voltage", "proposal_low_voltage_amount"),
    ("labor", "proposal_labor_amount"),
)
_AMOUNT_LABELS = {
    "material": "Material",
    "gear": "Gear",
    "underground": "Underground",
    "low_voltage": "Low voltage",
    "labor": "Labor",
}


def _override_columns(amounts: dict[str, Decimal | None]) -> dict[str, str | None]:
    """The five project_gcs override columns for a full-replace write."""
    return {
        col: str(amounts[key]) if amounts.get(key) is not None else None
        for key, col in _OVERRIDE_COLUMNS
    }


def _amounts_summary(amounts: dict[str, Decimal | None]) -> str:
    """Short human line for a notification: the figures that were set, or a
    note that the GC goes back to the project figures when none were."""
    parts = [
        f"{_AMOUNT_LABELS[key]} {format_money(amounts[key])}"
        for key in AMOUNT_KEYS
        if amounts.get(key) is not None
    ]
    return ", ".join(parts) if parts else "back to the project figures"


def _display_name(sb, user_id: str | None) -> str:
    if not user_id:
        return "Someone"
    rows = (
        sb.table("profiles").select("id, full_name").eq("id", user_id).limit(1).execute()
    ).data or []
    return (rows[0].get("full_name") if rows else None) or "A teammate"


def _project_tag(project: dict) -> str:
    number, name = project.get("number"), project.get("name")
    if number and name:
        return f"#{number} {name}"
    return name or (f"#{number}" if number else "the project")


def _assert_gc_not_sent(sb, project_id: str, gc_id: str) -> None:
    """The per-GC lock: a delivered (or in-flight) proposal is never re-priced."""
    locked = (
        sb.table("proposal_sends").select("id").eq("project_id", project_id)
        .eq("gc_id", gc_id).in_("status", ["sent", "sending"]).limit(1).execute()
    ).data
    if locked:
        raise ProposalSendError(
            "This GC's proposal has been sent (or a send is in progress), so its amounts are locked."
        )


def _gc_link(sb, project_id: str, gc_id: str) -> dict:
    """The project_gcs row for one GC (with the GC's name), or 404."""
    rows = (
        sb.table("project_gcs")
        .select(
            "id, pricing_approval_status, pricing_requested_by, pricing_requested_at,"
            " pricing_request_note, pricing_decided_by, pricing_decided_at,"
            " pricing_decision_note, proposal_material_amount, proposal_gear_amount,"
            " proposal_underground_amount, proposal_low_voltage_amount,"
            " proposal_labor_amount, general_contractors(id, name)"
        )
        .eq("project_id", project_id)
        .eq("gc_id", gc_id)
        .limit(1)
        .execute()
    ).data
    if not rows:
        raise ProposalSendError("GC is not on this project", status_code=404)
    link = rows[0]
    link["gc_name"] = (link.get("general_contractors") or {}).get("name") or "GC"
    return link


def _link_overrides(link: dict) -> dict[str, str | None]:
    return {key: link.get(col) for key, col in _OVERRIDE_COLUMNS}


def _pricing_basis_for(project_id: str) -> dict:
    from app.routers.pricing import _get_one, _verify_originals

    verification = _get_one("verifications", project_id)
    return pricing_basis(
        resolved_verify_numbers(_verify_originals(project_id), verification or {})
    )


def project_gc_rows(project_id: str) -> list[dict]:
    """The GC list wire shape (GET /projects/{id}/gcs and every membership or
    pricing-approval write; the panel swaps its whole list for the response).

    selected_contact_ids is the project's preferred bid contacts at that GC:
    advisory, seeds and highlights the Send Out recipient picker. The
    proposal_status / sent_* fields and the pricing_* fields (0118) drive the
    side-menu GC list once the bid has gone out: the status chip per GC, the
    "Send proposal" button, and the Executive's "Review pricing" entry."""
    sb = get_supabase()
    rows = (
        sb.table("project_gcs")
        .select(
            "needs_by, pricing_approval_status, pricing_requested_by,"
            " pricing_requested_at, pricing_request_note, pricing_decided_by,"
            " pricing_decided_at, pricing_decision_note, invitation_method,"
            " project_gc_contacts(gc_contact_id),"
            " general_contractors(id, name, created_at, gc_contacts(id, name, email, phone))"
        )
        .eq("project_id", project_id)
        .execute()
    ).data or []
    sends = (
        sb.table("proposal_sends")
        .select("gc_id, status, sent_at, sent_via")
        .eq("project_id", project_id)
        .execute()
    ).data or []
    # proposal_sends is unique per (project, gc); a superseded row reads as
    # "not sent" (the GC was removed and re-added, or never got a document).
    send_by_gc = {
        r["gc_id"]: r for r in sends if r.get("status") in ("generated", "sending", "sent", "failed")
    }
    user_ids = sorted(
        {
            r[k]
            for r in rows
            for k in ("pricing_requested_by", "pricing_decided_by")
            if r.get(k)
        }
    )
    names: dict[str, str | None] = {}
    if user_ids:
        profiles = (
            sb.table("profiles").select("id, full_name").in_("id", user_ids).execute()
        ).data or []
        names = {p["id"]: p.get("full_name") for p in profiles}
    # A GC the RFP matcher added carries its open merge row (RFP_MATCHING 3.9):
    # the panel shows the "Merged by System" chip with the provenance and
    # swaps Remove for Unmerge. One read, skipped while the RFP feature is off
    # (the table may not exist on that deployment).
    settings = get_settings()
    system_added: dict[str, dict] = {}
    merges: list[dict] = []
    if settings.rfp_ingest_enabled:
        merges = (
            sb.table("rfp_project_matches")
            .select("id, gc_id, gc_match_kind, sender_address, invitation_method, decided_at")
            .eq("project_id", project_id)
            .eq("kind", "merged")
            .is_("unmerged_at", "null")
            .execute()
        ).data or []
        system_added = {m["gc_id"]: m for m in merges if m.get("gc_id")}
    # Every GC's invitation method(s) (0173): the header pills and the GCs
    # box both read this list, so it is computed once, here.
    methods = project_gc_methods.methods_for_project(
        sb,
        project_id,
        [
            {
                "id": r["general_contractors"]["id"],
                "created_at": r["general_contractors"].get("created_at"),
                "invitation_method": r.get("invitation_method"),
            }
            for r in rows
            if r.get("general_contractors")
        ],
        merges,
        settings,
    )
    out = []
    for r in rows:
        gc = r.get("general_contractors")
        if not gc:
            continue
        merge = system_added.get(gc["id"])
        contacts = sorted(gc.get("gc_contacts") or [], key=lambda c: (c.get("name") or "").lower())
        live_ids = {c["id"] for c in contacts}
        selected = [
            s["gc_contact_id"]
            for s in (r.get("project_gc_contacts") or [])
            # A selection whose contact was deleted is stale, not a recipient.
            if s.get("gc_contact_id") in live_ids
        ]
        send = send_by_gc.get(gc["id"])
        status = send["status"] if send else None
        out.append(
            {
                "id": gc["id"],
                "name": gc["name"],
                "needs_by": r.get("needs_by"),
                "contacts": contacts,
                "selected_contact_ids": sorted(selected),
                "proposal_status": status or "not_sent",
                "sent_at": send.get("sent_at") if status == "sent" else None,
                "sent_via": (send.get("sent_via") or "email") if status == "sent" else None,
                "pricing_approval_status": r.get("pricing_approval_status"),
                "pricing_requested_by_name": names.get(r.get("pricing_requested_by")),
                "pricing_requested_at": r.get("pricing_requested_at"),
                "pricing_request_note": r.get("pricing_request_note"),
                "pricing_decided_by_name": names.get(r.get("pricing_decided_by")),
                "pricing_decided_at": r.get("pricing_decided_at"),
                "pricing_decision_note": r.get("pricing_decision_note"),
                "rfp_match_id": merge["id"] if merge else None,
                "rfp_system_added": (
                    {
                        "gc_match_kind": merge.get("gc_match_kind"),
                        "sender_address": merge.get("sender_address"),
                        "invitation_method": merge.get("invitation_method"),
                    }
                    if merge
                    else None
                ),
                # The method a person set on the GCs box (null = not set),
                # and the full list to show: derived RFP methods plus that
                # one, or `by_hand` when there are none.
                "invitation_method": r.get("invitation_method"),
                "methods": methods.get(gc["id"]) or [],
            }
        )
    return sorted(out, key=lambda g: g["name"].lower())


# Post-submission proposal work is recorded in audit_log (every call below
# stamps `head`) and in proposal_send_events, NOT as a stage_event. Two reasons:
# analytics derives time-in-stage by diffing consecutive stage_events, so a
# same-stage row would split one "submitted" span into two bogus samples; and
# the "Done sending" note is a timestamped statement about the moment it was
# pressed, which later activity does not falsify. audit_log rows carrying
# entity='project' already surface in the activity feed.


def assert_section_overrides_allowed(
    basis: dict[str, Decimal | None], amounts: dict[str, Decimal | None]
) -> None:
    """Pure: a per-GC figure may only be set for a section that is on the
    project (its shared cost basis exists). Presence is monotonic (RFQs are
    never deleted), so an override can never be orphaned by a later change."""
    for key in _SECTION_AMOUNT_KEYS:
        if amounts.get(key) is not None and basis[f"{key}_cost"] is None:
            raise ProposalSendError("That pricing section is not on this project")


def set_gc_amounts(
    project_id: str,
    gc_id: str,
    amounts: dict[str, Decimal | None],
    user_id: str,
    role: Role | str | None = None,
    *,
    verifier: bool | None = None,
) -> dict:
    """Set (or clear, with None) one GC's proposal amount overrides (keys
    material / gear / underground / low_voltage / labor; full replace). Allowed
    from the GC Pricing step through Send Out, until that GC's proposal is
    sent/sending. An already-generated document goes stale — send fails closed
    on the stamp mismatch until regenerated.

    Once the bid has gone out (head in PRICING_APPROVAL_HEADS) a GC still
    unsent is a late addition: a change to its figures needs Executive
    approval, which runs through request_gc_pricing_change. This direct edit
    then stays open to the Executive (they are the approver) and is refused
    for everyone else and for a GC whose change is pending (0118)."""
    sb = get_supabase()
    project = (
        sb.table("projects").select("id, current_stage").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)
    from app.services import workflow

    head = workflow.load_category_state(project_id).get("send_out", {}).get("current_task")
    assert_gc_amounts_editable(head)
    link = _gc_link(sb, project_id, gc_id)
    # While a revised proposal is open (docs/PROPOSAL_REVISIONS.md) a writer
    # re-prices directly, exactly as at Send Out: a GC in the revision (its
    # revised document not sent yet) and a GC added during it. Every other
    # rule below still holds; the GCs left out of the revision stay locked.
    from app.services import proposal_revisions

    revision = proposal_revisions.open_revision(project_id, sb)
    # GC prices in a revision are set from the figures the Executive
    # approved; while a cost change waits on that approval they would be
    # priced against figures about to move (0179).
    if proposal_revisions.costs_pending(revision):
        raise ProposalSendError(proposal_revisions.APPROVAL_PENDING_MESSAGE)
    if not (revision and gc_id in proposal_revisions.unlocked_gc_ids(project_id, revision, sb)):
        _assert_gc_not_sent(sb, project_id, gc_id)
    # Pending = locked at EVERY head: a re-verify bounce parks the head at
    # 'verify' but must not reopen a change an Executive has yet to decide.
    if link.get("pricing_approval_status") == "pending":
        raise ProposalSendError(PENDING_APPROVAL_MESSAGE)
    if (
        revision is None
        and bid_has_gone_out(sb, project_id, head)
        and not _is_verifier(role, verifier)
    ):
        raise ProposalSendError(
            "Pricing for a GC added after the bid went out needs executive approval. "
            "Use Send proposal in the GC list."
        )
    basis = _pricing_basis_for(project_id)
    assert_section_overrides_allowed(basis, amounts)
    written = (
        _not_pending(
            sb.table("project_gcs").update(_override_columns(amounts))
            .eq("project_id", project_id).eq("gc_id", gc_id)
        ).execute()
    ).data
    if not written:
        # A request landed between our read and this write.
        raise ProposalSendError(PENDING_APPROVAL_MESSAGE)
    # Audit the change as what it is: a markup adjustment. The shared cost
    # basis is untouched by design; what moved is this GC's effective markup
    # per section (negative when the GC is now bid below cost).
    overview = amounts_overview(project_id)
    mine = next((g for g in overview["gcs"] if g["gc_id"] == gc_id), {})
    detail = {"gc_id": gc_id}
    for key in AMOUNT_KEYS:
        detail[f"{key}_amount"] = (
            str(amounts[key]) if amounts.get(key) is not None else None
        )
    for key in AMOUNT_KEYS:
        detail[f"{key}_markup"] = mine.get(f"{key}_markup")
    detail["cost_basis"] = {
        key: overview["basis"][f"{key}_cost"] for key in AMOUNT_KEYS
    }
    audit(user_id, "proposal.amounts_set", "project", project_id, detail)
    return overview


def retire_unsent_proposals(project_id: str, gc_id: str) -> None:
    """A GC removed from the project keeps its sent history; never-sent rows
    are retired so the Send Out panel stops offering them (the same sweep
    generate_documents runs for GCs it finds removed)."""
    get_supabase().table("proposal_sends").update({"status": "superseded"}).eq(
        "project_id", project_id
    ).eq("gc_id", gc_id).in_("status", ["generated", "failed"]).execute()


# ── per-GC price change with Executive approval (GCs added after send-out) ──


def _pricing_change_audit(amounts: dict[str, Decimal | None]) -> dict[str, str | None]:
    return {
        f"{key}_amount": str(amounts[key]) if amounts.get(key) is not None else None
        for key in AMOUNT_KEYS
    }


def request_gc_pricing_change(
    project_id: str,
    gc_id: str,
    amounts: dict[str, Decimal | None],
    note: str | None,
    user_id: str,
    role: Role | str,
    *,
    verifier: bool | None = None,
) -> list[dict]:
    """The sender's price change for a GC added after the bid went out.

    Writes the five overrides at once (they are the figures the document will
    carry) and, unless the caller is an Executive, parks the GC at 'pending':
    generate / send / mark-submitted / amount edits all refuse it until an
    Executive approves or rejects. An Executive's own change is recorded as
    approved by them on the spot. The project's stage never moves. Returns the
    GC list wire (project_gc_rows)."""
    sb = get_supabase()
    project = (
        sb.table("projects").select("id, name, number, current_stage").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)
    head = send_window_head(project_id)
    if not bid_has_gone_out(sb, project_id, head):
        raise ProposalSendError(
            "Pricing changes with approval are only for GCs added after the bid went out. "
            "Use Change GC pricing on the active step."
        )
    link = _gc_link(sb, project_id, gc_id)
    _assert_gc_not_sent(sb, project_id, gc_id)
    if link.get("pricing_approval_status") == "pending":
        raise ProposalSendError(
            "A pricing change for this GC is already awaiting executive approval."
        )
    assert_section_overrides_allowed(_pricing_basis_for(project_id), amounts)

    auto_approved = _is_verifier(role, verifier)
    now = datetime.now(timezone.utc).isoformat()
    new_columns = {
        **_override_columns(amounts),
        "pricing_approval_status": "approved" if auto_approved else "pending",
        "pricing_requested_by": user_id,
        "pricing_requested_at": now,
        "pricing_request_note": note or None,
        "pricing_decided_by": user_id if auto_approved else None,
        "pricing_decided_at": now if auto_approved else None,
        "pricing_decision_note": None,
    }
    # Compare-and-set: only a link that is not already pending takes the
    # write, so two simultaneous requests cannot both open a round.
    written = (
        _not_pending(
            sb.table("project_gcs").update(new_columns)
            .eq("project_id", project_id).eq("gc_id", gc_id)
        ).execute()
    ).data
    if not written:
        if not _gc_on_project(sb, project_id, gc_id):
            raise ProposalSendError("GC is not on this project", status_code=404)
        raise ProposalSendError(
            "A pricing change for this GC is already awaiting executive approval."
        )
    # Second phase of the send/request handshake: a send that claimed this
    # GC's row in the same instant re-checks the link after its claim, and we
    # re-check the row after our write, so at most one of the two stands.
    try:
        _assert_gc_not_sent(sb, project_id, gc_id)
    except ProposalSendError:
        sb.table("project_gcs").update({k: link.get(k) for k in new_columns}).eq(
            "project_id", project_id
        ).eq("gc_id", gc_id).execute()
        raise
    audit(
        user_id, "proposal.amounts_change_requested", "project", project_id,
        {
            "gc_id": gc_id, "gc_name": link["gc_name"], "head": head,
            **_pricing_change_audit(amounts), "note": note or None,
            "auto_approved": auto_approved,
        },
    )
    if not auto_approved:
        requester = _display_name(sb, user_id)
        message = (
            f"{requester} requested a pricing change for {link['gc_name']} on "
            f"{_project_tag(project)}, a GC added after the bid went out: "
            f"{_amounts_summary(amounts)}. Review it in the GC list and approve or reject."
        )
        if note:
            message += f" Note: {note}"
        notify_role(
            Role.EXECUTIVE, project_id, "gc_pricing.approval_requested", message,
            metadata={"gc_id": gc_id},
        )
        # A removal racing this request dismisses BEFORE our rows landed; make
        # sure no Executive is asked to approve pricing for a GC that is gone.
        if not _gc_on_project(sb, project_id, gc_id):
            dismiss_notifications(
                project_id=project_id, types=["gc_pricing.approval_requested"], gc_id=gc_id
            )
    return project_gc_rows(project_id)


def _pending_link_or_409(sb, project_id: str, gc_id: str) -> dict:
    link = _gc_link(sb, project_id, gc_id)
    if link.get("pricing_approval_status") != "pending":
        raise ProposalSendError("No pricing change is awaiting approval for this GC.")
    return link


def approve_gc_pricing_change(
    project_id: str,
    gc_id: str,
    amounts: dict[str, Decimal | None],
    note: str | None,
    user_id: str,
) -> list[dict]:
    """An Executive accepts a pending per-GC price change. The posted figures
    REPLACE the overrides (the Executive may adjust them while approving), the
    GC unlocks for generate / send, the requester is told, and the Executives'
    request notifications for this one GC are dismissed."""
    sb = get_supabase()
    project = (
        sb.table("projects").select("id, name, number, current_stage").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)
    head = send_window_head(project_id)
    link = _pending_link_or_409(sb, project_id, gc_id)
    _assert_gc_not_sent(sb, project_id, gc_id)
    assert_section_overrides_allowed(_pricing_basis_for(project_id), amounts)
    requested = _link_overrides(link)
    written = _override_columns(amounts)
    changed = any(_dec(requested.get(key)) != amounts.get(key) for key, _col in _OVERRIDE_COLUMNS)
    decided = (
        sb.table("project_gcs").update(
            {
                **written,
                "pricing_approval_status": "approved",
                "pricing_decided_by": user_id,
                "pricing_decided_at": datetime.now(timezone.utc).isoformat(),
                "pricing_decision_note": note or None,
            }
        ).eq("project_id", project_id).eq("gc_id", gc_id)
        # Compare-and-set on 'pending': a decision racing another decision
        # (or a removal) finds nothing to decide and stops here.
        .eq("pricing_approval_status", "pending").execute()
    ).data
    if not decided:
        raise ProposalSendError("No pricing change is awaiting approval for this GC.")
    audit(
        user_id, "proposal.amounts_change_approved", "project", project_id,
        {
            "gc_id": gc_id, "gc_name": link["gc_name"], "head": head,
            **_pricing_change_audit(amounts),
            "requested": {f"{k}_amount": v for k, v in requested.items()},
            "changed_by_executive": changed, "note": note or None,
        },
    )
    requester_id = link.get("pricing_requested_by")
    if requester_id and requester_id != user_id:
        approver = _display_name(sb, user_id)
        message = (
            f"{approver} approved the pricing change for {link['gc_name']} on "
            f"{_project_tag(project)}: {_amounts_summary(amounts)}."
        )
        if changed:
            message += " The figures were adjusted during approval."
        if note:
            message += f" Note: {note}"
        message += " You can now send the proposal from the GC list."
        notify_user(
            requester_id, project_id, "gc_pricing.approved", message,
            metadata={"gc_id": gc_id},
        )
    dismiss_notifications(
        project_id=project_id, types=["gc_pricing.approval_requested"], gc_id=gc_id
    )
    return project_gc_rows(project_id)


def reject_gc_pricing_change(
    project_id: str,
    gc_id: str,
    note: str | None,
    user_id: str,
) -> list[dict]:
    """An Executive declines a pending per-GC price change: the overrides go
    back to the project figures, the GC unlocks (the sender may send at those
    figures or ask again), the requester is told with the note."""
    sb = get_supabase()
    project = (
        sb.table("projects").select("id, name, number, current_stage").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)
    head = send_window_head(project_id)
    link = _pending_link_or_409(sb, project_id, gc_id)
    requested = _link_overrides(link)
    decided = (
        sb.table("project_gcs").update(
            {
                **{col: None for _key, col in _OVERRIDE_COLUMNS},
                "pricing_approval_status": "rejected",
                "pricing_decided_by": user_id,
                "pricing_decided_at": datetime.now(timezone.utc).isoformat(),
                "pricing_decision_note": note or None,
            }
        ).eq("project_id", project_id).eq("gc_id", gc_id)
        .eq("pricing_approval_status", "pending").execute()
    ).data
    if not decided:
        raise ProposalSendError("No pricing change is awaiting approval for this GC.")
    audit(
        user_id, "proposal.amounts_change_rejected", "project", project_id,
        {
            "gc_id": gc_id, "gc_name": link["gc_name"], "head": head,
            "requested": {f"{k}_amount": v for k, v in requested.items()},
            "note": note or None,
        },
    )
    requester_id = link.get("pricing_requested_by")
    if requester_id and requester_id != user_id:
        decider = _display_name(sb, user_id)
        message = (
            f"{decider} rejected the pricing change for {link['gc_name']} on "
            f"{_project_tag(project)}. Pricing is back to the project figures; "
            "you can send at those or request a change again."
        )
        if note:
            message += f" Note: {note}"
        notify_user(
            requester_id, project_id, "gc_pricing.rejected", message,
            metadata={"gc_id": gc_id},
        )
    dismiss_notifications(
        project_id=project_id, types=["gc_pricing.approval_requested"], gc_id=gc_id
    )
    return project_gc_rows(project_id)


def send_out_outcome(
    gcs: list[dict], sent_gc_ids: set[str], external_gc_ids: set[str] = frozenset()
) -> tuple[list[str], list[str], list[str]]:
    """(emailed, external, skipped) GC names for the completion record.
    External = submitted through a third-party application ("Mark as
    submitted", no email from us); skipped = on the project but never sent a
    proposal — the 'decided not to bid to them' signal the stage-event note
    preserves."""
    emailed = sorted(
        g["name"] for g in gcs if g["id"] in sent_gc_ids and g["id"] not in external_gc_ids
    )
    external = sorted(g["name"] for g in gcs if g["id"] in external_gc_ids)
    skipped = sorted(g["name"] for g in gcs if g["id"] not in sent_gc_ids)
    return emailed, external, skipped


def build_done_sending_note(
    emailed: list[str], external: list[str], skipped: list[str]
) -> str:
    """The stage-event note "Done sending" writes — the durable prose record of
    who got the bid and how (emailed vs. third-party) and who we chose not to
    bid to."""
    parts = []
    if emailed:
        parts.append("emailed: " + ", ".join(emailed))
    if external:
        parts.append("submitted via third-party application: " + ", ".join(external))
    if skipped:
        parts.append("skipped (no bid): " + ", ".join(skipped))
    return "Done sending" + (" — " + "; ".join(parts) if parts else "")


def complete_send_out(project_id: str, user_id: str) -> dict:
    """The PA's explicit "Done sending" — the only way Send Out ends. Requires
    at least one sent proposal (a bid was actually submitted to someone,
    whether emailed by us or marked submitted via a third-party application);
    everything else is the PA's judgment, not a count the system enforces."""
    from app.core.roles import Role
    from app.services import workflow

    sb = get_supabase()
    project = (
        sb.table("projects").select("id, name, current_stage").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)
    if workflow.load_category_state(project_id).get("send_out", {}).get("current_task") != "send_out":
        raise ProposalSendError("Project is not at the Send Out stage.")
    rows = (
        sb.table("proposal_sends").select("gc_id, status, sent_via").eq("project_id", project_id)
        .execute()
    ).data or []
    if any(r["status"] == "sending" for r in rows):
        raise ProposalSendError(
            "A proposal send is in progress or unresolved — wait or retry it first."
        )
    sent_gc_ids = {r["gc_id"] for r in rows if r["status"] == "sent"}
    external_gc_ids = {
        r["gc_id"] for r in rows if r["status"] == "sent" and r.get("sent_via") == "external"
    }
    if not sent_gc_ids:
        raise ProposalSendError(
            "No proposal has been sent yet — send at least one (or mark one as "
            "submitted) before marking the bid submitted.",
            status_code=400,
        )

    emailed, external, skipped = send_out_outcome(
        _project_gcs(project_id), sent_gc_ids, external_gc_ids
    )
    sent = sorted(emailed + external)
    note = build_done_sending_note(emailed, external, skipped)
    # Advance the send_out category head send_out → submitted.
    workflow.advance_category(project_id, "send_out", user_id, note)
    # Submission news for the whole bid team: both engineer focuses + Executive
    # (send-out is the Labor engineer's lane, but the Materials engineer's
    # pricing just went out the door too).
    for role in (
        Role.ESTIMATING_ENGINEER_MATERIALS,
        Role.ESTIMATING_ENGINEER_LABOR,
        Role.EXECUTIVE,
    ):
        notify_role(
            role, project_id, "submitted",
            f"Bid submitted — proposals sent for {project['name']}",
        )
    audit(user_id, "project.send_out_complete", "project", project_id,
          {"sent_gcs": sent, "emailed_gcs": emailed, "external_gcs": external,
           "skipped_gcs": skipped})
    return {"stage": "submitted", "sent": sent, "emailed": emailed,
            "external": external, "skipped": skipped}


def _all_project_gc_names(project_id: str) -> list[str]:
    rows = (
        get_supabase()
        .table("project_gcs")
        .select("general_contractors(name)")
        .eq("project_id", project_id)
        .execute()
    ).data or []
    return [r["general_contractors"]["name"] for r in rows if r.get("general_contractors")]


# ── generation ─────────────────────────────────────────────────────────────


def generation_targets(
    gcs: list[dict], by_gc: dict[str, dict], gc_ids: list[str] | None = None
) -> list[dict]:
    """Pure: which project GCs get a document from this generate call.

    Sent rows are never targets: their document is what the GC already holds
    and it must stay byte-for-byte reproducible. This is also what makes
    generating safe after the bid was submitted: a late GC gets a document,
    everyone already bid keeps theirs untouched. A GC whose price change is
    awaiting Executive approval (0118) is left out of a batch and refused when
    asked for by id, so nothing is rendered at figures nobody has approved."""
    member_ids = {gc["id"] for gc in gcs}
    pending_ids = {gc["id"] for gc in gcs if gc.get("pricing_approval_status") == "pending"}
    if gc_ids is not None:
        wanted = set(gc_ids)
        if wanted - member_ids:
            raise ProposalSendError("GC is not on this project", status_code=404)
        if wanted & pending_ids:
            raise ProposalSendError(PENDING_APPROVAL_MESSAGE)
        if any(by_gc.get(gid, {}).get("status") == "sent" for gid in wanted):
            raise ProposalSendError("This GC's proposal has already been sent.")
        targets = [gc for gc in gcs if gc["id"] in wanted]
    else:
        targets = [
            gc
            for gc in gcs
            if by_gc.get(gc["id"], {}).get("status") != "sent" and gc["id"] not in pending_ids
        ]
    if not targets:
        raise ProposalSendError(
            "Every GC's proposal has already been sent"
            + (" or is awaiting executive approval." if pending_ids else ".")
        )
    return targets


def _fmt_optional(v: Decimal | None) -> str | None:
    return format_money(v) if v is not None else None


def build_base_context(
    project: dict,
    draft: dict,
    amounts: dict[str, Decimal | None],
    includes_generator: bool = False,
) -> ProposalContext:
    missing = [
        label
        for label, value in (
            ("address", project.get("address")),
            ("labor time", project.get("labor_time")),
            ("wage type", project.get("wage_type")),
        )
        if not value
    ]
    if missing:
        raise ProposalSendError(
            "Project is missing required proposal fields: "
            + ", ".join(missing)
            + " — set them in the project details.",
            status_code=400,
        )
    # Angle brackets are placeholder syntax in the template; a field containing
    # one would be indistinguishable from an unreplaced token (the output
    # validator hard-fails on any surviving bracket).
    bracketed = [
        label
        for label, value in (
            ("project name", project.get("name")),
            ("project number", project.get("number")),
            ("address", project.get("address")),
        )
        if value and ("<" in str(value) or ">" in str(value))
    ]
    if bracketed:
        raise ProposalSendError(
            "Remove '<' and '>' characters from: " + ", ".join(bracketed),
            status_code=400,
        )
    tz = ZoneInfo(get_settings().display_timezone)
    return ProposalContext(
        project_number=project["number"],
        project_name=project["name"],
        address=project["address"],
        gc_name="",  # per-GC via dataclasses.replace
        date_str=datetime.now(tz).strftime("%m/%d/%Y"),
        # Presets map to their proposal wording; a custom value prints as typed.
        labor_time=LABOR_TIME_TEXT.get(project["labor_time"], project["labor_time"]),
        wage_text=WAGE_TEXT.get(project["wage_type"], project["wage_type"]),
        material_amount=format_money(amounts["material"]),
        # Section rows: None = not on the project; proposal_docx removes the
        # whole pricing-box row before replacement.
        gear_amount=_fmt_optional(amounts["gear"]),
        underground_amount=_fmt_optional(amounts["underground"]),
        low_voltage_amount=_fmt_optional(amounts["low_voltage"]),
        labor_amount=format_money(amounts["labor"]),
        total_amount=format_money(amounts["total"]),
        # The caption only exists while the gear row itself is rendered.
        includes_generator=includes_generator and amounts["gear"] is not None,
        scope_lines=tuple(draft["lines_json"]),
    )


def generate_documents(
    project_id: str,
    draft_id: str,
    user_id: str,
    gc_ids: list[str] | None = None,
) -> list[dict]:
    """Render + store one proposal per GC on the project. All-or-nothing: any
    render failure aborts the whole batch so the review UI never shows a
    partial GC↔file mapping. Rows already 'sent' are left untouched.

    Runs at any head in SEND_WINDOW_HEADS: after the bid is submitted this is
    how a late-added GC gets its document, and because sent rows are never
    targets, an already-delivered proposal can never be rewritten by it.

    `gc_ids` narrows the batch to those GCs (the side-menu "Send proposal"
    flow generates one late GC's document). A GC whose price change is
    awaiting Executive approval is never a target: silently left out of a
    batch, a 409 when asked for by id (0118)."""
    from app.routers.pricing import (
        _get_one,
        _materials_rows,
        _verify_originals,
        section_summary,
    )

    sb = get_supabase()
    project = sb.table("projects").select("*").eq("id", project_id).single().execute().data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)

    head = send_window_head(project_id)
    # A GC added during an open revision is generated at the approved figures
    # only (0179): refused while the revision's cost change waits.
    _revision_guard(project_id, head)
    verification = _get_one("verifications", project_id)
    if not verification or not verification.get("committed_at"):
        raise ProposalSendError("Executive must verify/commit pricing first")

    draft = (
        sb.table("proposal_drafts").select("*").eq("id", draft_id).eq("project_id", project_id)
        .single().execute()
    ).data
    if not draft:
        raise ProposalSendError("Proposal draft not found", status_code=404)
    if not draft.get("approved_at") or not draft.get("lines_json"):
        raise ProposalSendError("Proposal lines must be approved first")
    latest = (
        sb.table("proposal_drafts").select("id").eq("project_id", project_id)
        .order("created_at", desc=True).limit(1).execute()
    ).data
    if latest and latest[0]["id"] != draft_id:
        raise ProposalSendError("A newer draft exists — approve and generate from the latest.")

    gcs = _project_gcs(project_id)
    if not gcs:
        raise ProposalSendError("No GC on this project — add one first.", status_code=400)

    existing = (
        sb.table("proposal_sends").select("*").eq("project_id", project_id).execute()
    ).data or []
    by_gc = {r["gc_id"]: r for r in existing}

    if any(r["status"] == "sending" for r in existing):
        raise ProposalSendError(
            "A proposal send is in progress or unresolved — wait or retry it first."
        )

    member_ids = {gc["id"] for gc in gcs}
    targets = generation_targets(gcs, by_gc, gc_ids)

    bad_gc_names = [gc["name"] for gc in gcs if "<" in gc["name"] or ">" in gc["name"]]
    if bad_gc_names:
        raise ProposalSendError(
            "GC names cannot contain '<' or '>' — rename: " + ", ".join(bad_gc_names),
            status_code=400,
        )

    # Filename collision check across the batch (two GCs sanitizing identically).
    names = [build_filename(project["number"], gc["name"]) for gc in gcs]
    if len(names) != len(set(names)):
        raise ProposalSendError(
            "Two GCs on this project produce the same proposal filename — "
            "rename one of the GCs before generating.",
            status_code=400,
        )

    # A GC that already got an auto send is getting its second proposal, so its
    # document says so. A GC new to this bid gets the normal document.
    revised_ids = auto_sent_gc_ids_required(project_id) & {gc["id"] for gc in targets}
    amounts = proposal_amounts(_verify_originals(project_id), verification)
    # The generator caption rides on the live section decomposition; the gear
    # row itself must also be rendered (build_base_context enforces that).
    includes_generator = section_summary(_materials_rows(project_id))["gear"][
        "includes_generator"
    ]
    base_ctx = build_base_context(
        project, draft, omit_zero_sections(amounts), includes_generator
    )
    digest = lines_hash(list(draft["lines_json"]))
    all_names = _all_project_gc_names(project_id)

    # Render + validate EVERYTHING before touching storage or the DB.
    rendered = render_gc_documents(
        project,
        targets,
        base_ctx,
        amounts,
        includes_generator,
        all_names,
        revised_gc_ids=revised_ids,
    )

    created: list[dict] = []
    for gc, filename, docx, gc_amounts in rendered:
        path = storage.build_object_path(project_id, "proposal", filename)
        storage.upload_file(path, docx, DOCX_MIME)
        file_row = (
            sb.table("project_files")
            .insert(
                {
                    "project_id": project_id,
                    "category": "proposal",
                    "storage_path": path,
                    "filename": filename,
                    "gc_id": gc["id"],
                    "uploaded_by": user_id,
                    "mime_type": DOCX_MIME,
                    "size_bytes": len(docx),
                    "preview_status": "pending",
                }
            )
            .execute()
        ).data[0]

        prior = by_gc.get(gc["id"])
        fields = {
            "draft_id": draft_id,
            "gc_name": gc["name"],
            # Recipients are picked at send time (gc_contacts); the claim that
            # starts a send writes the actual list here.
            "gc_email": None,
            "file_id": file_row["id"],
            "lines_hash": digest,
            # The figures this document actually carries — send-time staleness
            # check + the per-GC audit record of what we bid them. Absent
            # sections are stamped NULL (their rows are not in the document).
            "material_amount": str(gc_amounts["material"]),
            "gear_amount": (
                str(gc_amounts["gear"]) if gc_amounts["gear"] is not None else None
            ),
            "underground_amount": (
                str(gc_amounts["underground"])
                if gc_amounts["underground"] is not None
                else None
            ),
            "low_voltage_amount": (
                str(gc_amounts["low_voltage"])
                if gc_amounts["low_voltage"] is not None
                else None
            ),
            "labor_amount": str(gc_amounts["labor"]),
            "status": "generated",
            "error": None,
            "sent_at": None,
            "sent_by": None,
            "email_log_id": None,
        }
        if prior:
            # Compare-and-set on the exact status and document we read. This
            # also reuses a retired row when its GC was added back. A send,
            # retirement or mark that
            # claimed it meanwhile, or another generate that already swapped
            # the file, leaves nothing to update, so the delivered (or newer)
            # document is never reverted or orphaned.
            query = (
                sb.table("proposal_sends").update(fields).eq("id", prior["id"])
                .eq("status", prior["status"])
            )
            query = (
                query.eq("file_id", prior["file_id"])
                if prior.get("file_id")
                else query.is_("file_id", "null")
            )
            replaced = query.execute().data
            if not replaced:
                _delete_file_row(file_row["id"])
                raise ProposalSendError(
                    f"{gc['name']}'s proposal changed while generating (it was sent, or "
                    "regenerated by another request). Refresh and try again."
                )
            row = replaced[0]
            # The replaced (never-sent) document is now unreachable — clean it up.
            if prior.get("file_id") and prior["file_id"] != file_row["id"]:
                _delete_file_row(prior["file_id"])
        else:
            try:
                row = (
                    sb.table("proposal_sends")
                    .insert({"project_id": project_id, "gc_id": gc["id"], **fields})
                    .execute()
                ).data[0]
            except APIError as exc:
                # unique (project_id, gc_id): another generate for this GC won
                # the insert in the same instant.
                if getattr(exc, "code", None) != "23505":
                    raise
                _delete_file_row(file_row["id"])
                raise ProposalSendError(
                    f"{gc['name']}'s proposal was generated by another request at the "
                    "same time. Refresh and try again."
                ) from exc
        audit(user_id, "proposal.generate", "project_file", file_row["id"],
              {"gc_id": gc["id"], "filename": filename, "draft_id": draft_id})
        created.append({**row, "_file": file_row})

    # GCs removed from the project keep their history; never-sent rows are retired.
    for r in existing:
        if r["gc_id"] not in member_ids and r["status"] not in ("sent", "superseded"):
            sb.table("proposal_sends").update({"status": "superseded"}).eq("id", r["id"]).execute()

    audit(user_id, "proposal.generate_docs", "project", project_id,
          {"draft_id": draft_id, "gcs": len(created), "head": head,
           "gc_ids": sorted(gc_ids) if gc_ids is not None else None})
    return created


def render_gc_documents(
    project: dict,
    targets: list[dict],
    base_ctx: ProposalContext,
    amounts: dict[str, Decimal | None],
    includes_generator: bool,
    all_names: list[str],
    revision_number: int | None = None,
    revised_gc_ids: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[dict, str, bytes, dict[str, Decimal | None]]]:
    """Render and validate one document per target GC, nothing stored yet:
    (gc, filename, docx bytes, the figures stamped into it). Shared by Send
    Out generation and revised-proposal generation (`revision_number` set:
    the document is retitled, carries "(Revision N)" on its date line and
    "Rev N" in its filename, and validation demands both markers). A GC in
    `revised_gc_ids` gets the same treatment with "(Revised)" and "Revised"."""
    template = load_template_bytes()
    rendered: list[tuple[dict, str, bytes, dict[str, Decimal | None]]] = []
    for gc in targets:
        # A per-GC override can re-add a defaulted-away section or zero one
        # out, so the zero-omission runs on the RESOLVED figures.
        gc_amounts = omit_zero_sections(resolve_gc_amounts(amounts, gc))
        overrides = {
            "gc_name": gc["name"],
            "material_amount": format_money(gc_amounts["material"]),
            "gear_amount": _fmt_optional(gc_amounts["gear"]),
            "underground_amount": _fmt_optional(gc_amounts["underground"]),
            "low_voltage_amount": _fmt_optional(gc_amounts["low_voltage"]),
            "labor_amount": format_money(gc_amounts["labor"]),
            "total_amount": format_money(gc_amounts["total"]),
            # The caption only exists while this GC's gear row is rendered.
            "includes_generator": includes_generator and gc_amounts["gear"] is not None,
        }
        revision_kwargs: dict = {}
        revised = not revision_number and gc["id"] in revised_gc_ids
        if revision_number:
            overrides["revision_number"] = revision_number
            overrides["date_str"] = f"{base_ctx.date_str} ({revision_label(revision_number)})"
            revision_kwargs["revision_number"] = revision_number
        elif revised:
            overrides["revised"] = True
            overrides["date_str"] = f"{base_ctx.date_str} {REVISED_DATE_MARKER}"
            revision_kwargs["revised"] = True
        ctx = replace(base_ctx, **overrides)
        try:
            docx = render_proposal(template, ctx)
            validate_output(
                docx,
                gc_name=gc["name"],
                scope_lines=ctx.scope_lines,
                other_gc_names=tuple(n for n in all_names if n != gc["name"]),
                amounts=stamp_figures(gc_amounts),
                # Freshly rendered bytes must carry the caption iff the context
                # did, and no trace of the section rows that were removed.
                includes_generator=ctx.includes_generator,
                removed_sections=tuple(
                    key for key in _SECTION_AMOUNT_KEYS if gc_amounts[key] is None
                ),
                **revision_kwargs,
            )
            filename = build_filename(
                project["number"], gc["name"], revision_number, revised=revised
            )
        except ProposalRenderError as exc:
            raise ProposalSendError(f"Generation failed for {gc['name']}: {exc}", 422) from exc
        rendered.append((gc, filename, docx, gc_amounts))
    return rendered


def regenerate_after_commit(project_id: str, user_id: str) -> list[dict]:
    """Re-render the never-sent proposal documents after a pricing (re)commit,
    so a generated preview can never keep showing figures the commit just
    changed. Runs only when a document already exists for a GC still on the
    project: the FIRST generation stays an explicit Send Out action. Returns
    generate_documents' created rows ([] when there was nothing to do); raises
    ProposalSendError like generate_documents does. Callers treat a failure as
    advisory: the send path fails closed on the stale stamps regardless."""
    sb = get_supabase()
    rows = (
        sb.table("proposal_sends")
        .select("gc_id, status")
        .eq("project_id", project_id)
        .in_("status", ["generated", "failed"])
        .execute()
    ).data or []
    members = {gc["id"] for gc in _project_gcs(project_id)}
    if not any(r["gc_id"] in members for r in rows):
        return []
    latest = (
        sb.table("proposal_drafts")
        .select("id, approved_at")
        .eq("project_id", project_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data
    if not latest or not latest[0].get("approved_at"):
        raise ProposalSendError("Proposal lines must be approved first")
    return generate_documents(project_id, latest[0]["id"], user_id)


def _delete_file_row(file_id: str) -> None:
    sb = get_supabase()
    rec = (
        sb.table("project_files").select("storage_path, preview_path").eq("id", file_id)
        .single().execute()
    ).data
    if not rec:
        return
    for path in (rec.get("storage_path"), rec.get("preview_path")):
        if not path:
            continue
        try:
            storage.delete_file(path)
        except Exception:  # noqa: BLE001 — orphaned object is acceptable, broken row is not
            logger.warning("could not delete storage object %s for replaced proposal", path)
    sb.table("project_files").delete().eq("id", file_id).execute()


# ── transmission history ───────────────────────────────────────────────────


def record_send_event(
    row: dict,
    *,
    kind: str,
    via: str,
    recipients: list[str] | None,
    email_log_id: str | None,
    user_id: str,
    event_id: str | None = None,
    cc_snapshot: list[dict] | None = None,
    revision_id: str | None = None,
) -> dict | None:
    """Append (or complete) one transmission of this GC's bid.

    proposal_sends holds ONE row per GC — whether they were bid and with which
    document — so it has nowhere to put a second delivery. This is where each
    actual transmission lands: the first one alongside the send/mark that
    stamped the row, and every re-send after it. `event_id` completes a row
    previously claimed at 'sending' (the re-send lock); without it a finished
    row is inserted outright. Never raises: history must not fail a send that
    already left the building."""
    sb = get_supabase()
    fields = {
        "kind": kind,
        "via": via,
        "file_id": row.get("file_id"),
        "recipients": join_recipients(recipients) if recipients else None,
        "cc_recipients": cc_snapshot,
        "status": "sent",
        "error": None,
        "email_log_id": email_log_id,
        "sent_at": datetime.now(timezone.utc).isoformat(),
        "sent_by": user_id,
    }
    # A GC added and bid while a revised proposal was open: its initial
    # transmission is listed under that revision's history (0178).
    if revision_id:
        fields["proposal_revision_id"] = revision_id
    try:
        if event_id:
            return (
                sb.table("proposal_send_events").update(fields).eq("id", event_id)
                .execute()
            ).data[0]
        return (
            sb.table("proposal_send_events")
            .insert(
                {
                    "proposal_send_id": row["id"],
                    "project_id": row["project_id"],
                    "gc_id": row["gc_id"],
                    **fields,
                }
            )
            .execute()
        ).data[0]
    except Exception:  # noqa: BLE001 — the mail is already sent; log and move on
        logger.exception("could not record proposal send event for %s", row.get("id"))
        return None


def send_events_by_proposal(project_id: str) -> dict[str, list[dict]]:
    """Every transmission on the project, grouped by proposal_sends id and
    ordered oldest first — the per-GC delivery history the Send Out panel
    renders under each row."""
    rows = (
        get_supabase()
        .table("proposal_send_events")
        .select("*")
        .eq("project_id", project_id)
        .order("created_at")
        .execute()
    ).data or []
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(r["proposal_send_id"], []).append(r)
    return out


# ── send ───────────────────────────────────────────────────────────────────


def assert_send_isolation(
    *,
    row: dict,
    file_row: dict,
    docx_bytes: bytes,
    recipients: list[str],
    live_gc: dict,
    project: dict,
    draft: dict | None,
    other_gc_names: tuple[str, ...],
    expected_amounts: dict[str, Decimal] | None = None,
    includes_generator: bool = False,
    revision_number: int | None = None,
    revised: bool = False,
) -> None:
    """Defense-in-depth before the ONE network call that can leak a document.
    Pure: raises ProposalSendError with the reason; callers pass live rows
    (`row` is the freshly claimed proposal_sends row, so its gc_email is the
    recipient list this very send wrote). `includes_generator` is the live
    project-level flag; the gear stamp gates whether the caption row can exist
    in these bytes at all (section_validation_kwargs).

    A revised proposal (docs/PROPOSAL_REVISIONS.md) passes its claimed
    proposal_revision_sends row (same columns) and `revision_number`: the
    filename must then carry "Rev N" and the bytes the revision markers.
    `revised` is the Send Out form for a GC that already got an auto send: the
    filename must carry "Revised" and the bytes the revised markers, so a
    document generated before that auto send cannot go out unmarked."""
    gc_id = row["gc_id"]
    if not live_gc or live_gc.get("id") != gc_id:
        raise ProposalSendError("GC is no longer on this project — regenerate.")
    if file_row.get("gc_id") != gc_id:
        raise ProposalSendError("ISOLATION: file does not belong to this GC — regenerate.")
    if file_row.get("project_id") != row["project_id"]:
        raise ProposalSendError("ISOLATION: file belongs to a different project.")
    if file_row.get("category") != "proposal":
        raise ProposalSendError("ISOLATION: file is not a generated proposal.")

    if not recipients:
        raise ProposalSendError(
            f"{row['gc_name']} has no contact with an email on file (or none was selected).",
            status_code=400,
        )
    live_emails = {c["email"] for c in (live_gc.get("contacts") or []) if c.get("email")}
    if not set(recipients) <= live_emails:
        raise ProposalSendError(
            f"{row['gc_name']}'s recipients are no longer on file — reopen the send dialog."
        )
    if row.get("gc_email") != join_recipients(recipients):
        raise ProposalSendError(
            "ISOLATION: recipient list does not match the claimed send row — retry."
        )

    expected = build_filename(
        project["number"], row["gc_name"], revision_number, revised=revised
    )
    if file_row.get("filename") != expected:
        if revised and file_row.get("filename") == build_filename(
            project["number"], row["gc_name"]
        ):
            raise ProposalSendError(UNMARKED_DOCUMENT_MESSAGE)
        raise ProposalSendError("ISOLATION: filename does not match this GC — regenerate.")

    if draft is None or draft.get("id") != row.get("draft_id"):
        raise ProposalSendError("Proposal draft changed — regenerate documents.")
    if not draft.get("approved_at"):
        raise ProposalSendError("Proposal lines are no longer approved — regenerate.")
    if lines_hash(list(draft.get("lines_json") or [])) != row.get("lines_hash"):
        raise ProposalSendError(
            "Proposal lines changed since documents were generated — regenerate."
        )

    # Per-GC amounts: the document must still say what the live settings say
    # (override edited after generation → stale doc), and the bytes must carry
    # the stamped figures. All five pairs are compared NULL-safe, so a section
    # appearing (or a stamp missing one, e.g. a pre-sections document on a
    # sectioned project) fails closed exactly like a moved number. Rows stamped
    # before per-GC amounts existed have no stamp to prove; they keep the
    # pre-feature behavior.
    stamped = stamped_amounts(row)
    if stamped is not None and expected_amounts is not None:
        if any(stamped.get(k) != expected_amounts.get(k) for k in AMOUNT_KEYS):
            raise ProposalSendError(
                "Amounts changed since this document was generated — regenerate documents."
            )

    validate_output(
        docx_bytes,
        gc_name=row["gc_name"],
        scope_lines=tuple(draft["lines_json"]),
        other_gc_names=other_gc_names,
        amounts=stamp_figures(stamped) if stamped is not None else (),
        **section_validation_kwargs(stamped, includes_generator),
        **({"revision_number": revision_number} if revision_number else {}),
        **({"revised": True} if revised else {}),
    )


def _reclaim_stuck_sending(row: dict, subject: str | list[str]) -> dict:
    """A row stuck at 'sending' means we crashed mid-send. If email_log proves
    the mail went out, mark it sent; otherwise release it as failed so the PA
    can retry. Never resend on guesswork."""
    sb = get_supabase()
    updated_at = row.get("updated_at") or ""
    try:
        stamp = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        stamp = datetime.now(timezone.utc)
    if datetime.now(timezone.utc) - stamp < timedelta(minutes=SENDING_STALE_MINUTES):
        return row  # genuinely in flight — leave it alone

    logs = (
        sb.table("email_log")
        .select("id, status, to_addrs, subject, created_at")
        .eq("project_id", row["project_id"])
        .in_("subject", _subject_list(subject))
        .eq("status", "sent")
        .order("created_at", desc=True)
        .limit(20)
        .execute()
    ).data or []
    # gc_email is the exact recipient-list string the claim wrote; send_mail
    # logs to_addrs with the same join, so equality (not substring) is the proof.
    proof = next(
        (log for log in logs if row.get("gc_email") and log["to_addrs"] == row["gc_email"]), None
    )
    if proof:
        fields = {"status": "sent", "sent_at": proof["created_at"], "email_log_id": proof["id"],
                  "error": None}
    else:
        fields = {"status": "failed",
                  "error": f"{OUTCOME_UNKNOWN_PREFIX} — send interrupted; verify in Sent Items "
                           "before retrying."}
    return sb.table("proposal_sends").update(fields).eq("id", row["id"]).execute().data[0]


def _prepare_extra_attachments(
    sb, project_id: str, file_ids: list[str] | None
) -> list[tuple[str, bytes]]:
    """Download the PA's Modify Files picks as (filename, bytes) send_mail
    tuples, shared by every email in the dispatch.

    Guards, in order: every id must be a project file here (unsent estimator
    drafts excluded, same rule as RFQ attachments); generated proposal
    documents are refused outright (attaching GC A's proposal to GC B's email
    is exactly the cross-GC leak this module exists to prevent); editable
    Office files are converted to immutable PDFs like the proposal itself.
    All failures raise ProposalSendError BEFORE any claim is taken, so a bad
    pick never strands a row at 'sending'.

    These are shared project documents (specs, addenda, bond forms) attached
    identically for every GC, so the per-GC isolation scans deliberately do
    not run over them.
    """
    ids = list(dict.fromkeys(file_ids or []))
    if not ids:
        return []
    from app.services.estimator_rounds import exclude_unsent

    q = (
        sb.table("project_files")
        .select("id, filename, storage_path, category")
        .eq("project_id", project_id)
        .in_("id", ids)
    )
    rows = exclude_unsent(q).execute().data or []
    found = {r["id"]: r for r in rows}
    missing = [i for i in ids if i not in found]
    if missing:
        raise ProposalSendError(
            "Extra attachment not available in this project (an estimator file "
            f"must be sent to the team before it can be attached): {missing[0]}",
            status_code=400,
        )
    out: list[tuple[str, bytes]] = []
    for i in ids:
        r = found[i]
        if r["category"] == "proposal":
            raise ProposalSendError(
                "A generated proposal document cannot be added as an extra "
                "attachment. Remove it from the Modify Files list.",
                status_code=400,
            )
        content = storage.download_file(r["storage_path"])
        filename = r["filename"]
        if office_preview.is_office_file(filename):
            try:
                content = office_preview.convert_for_send(content, filename)
            except office_preview.ConversionError as exc:
                raise ProposalSendError(
                    f"Could not convert {filename} to PDF. Retry, or remove it "
                    f"from the Modify Files list. ({exc})"
                ) from exc
            filename = office_preview.pdf_filename(filename)
        out.append((filename, content))
    return out


def send_proposals(
    project_id: str,
    user_id: str,
    proposal_ids: list[str],
    email_body: str | None = None,
    force: bool = False,
    contacts: dict[str, list[str]] | None = None,
    extra_file_ids: list[str] | None = None,
    cc: dict[str, list[str]] | None = None,
) -> dict:
    sb = get_supabase()
    project = sb.table("projects").select("*").eq("id", project_id).single().execute().data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)

    head = send_window_head(project_id)
    revision_id = _revision_guard(project_id, head)

    rows = (
        sb.table("proposal_sends").select("*").eq("project_id", project_id)
        .in_("id", proposal_ids).execute()
    ).data or []
    if len(rows) != len(set(proposal_ids)):
        raise ProposalSendError(
            "Proposals were regenerated since you opened the confirm dialog — review again.",
            status_code=404,
        )

    _, default_body = build_cover_email(project)
    body_template = email_body or default_body
    # Per-GC subject, cover note and document: a GC that already got an auto
    # send gets the revised form, and its reclaim matches on that same subject.
    auto_sent = auto_sent_gc_ids_required(project_id)
    revised_body = email_body or build_revised_cover_email(project)[1]
    # Validated/downloaded once, before any row is claimed: a bad pick fails
    # the whole request cleanly instead of stranding rows at 'sending'.
    extra_attachments = _prepare_extra_attachments(sb, project_id, extra_file_ids)
    extras_bytes = sum(len(b) for _, b in extra_attachments)
    live_gcs = {gc["id"]: gc for gc in _project_gcs(project_id)}
    # A GC whose price change is awaiting an Executive is locked: its row is
    # never claimed, so nothing can go out at figures nobody has approved.
    pending_ids = {
        gid for gid, gc in live_gcs.items() if gc.get("pricing_approval_status") == "pending"
    }
    all_names = _all_project_gc_names(project_id)
    # Live default amounts for the staleness check — pricing is committed by
    # the time send_out is reachable, but stay defensive (None = skip check).
    from app.routers.pricing import (
        _get_one,
        _materials_rows,
        _verify_originals,
        section_summary,
    )

    # The live generator flag (presence is monotonic, so it can only have grown
    # since generation; a caption the document now lacks fails closed below).
    includes_generator = section_summary(_materials_rows(project_id))["gear"][
        "includes_generator"
    ]
    verification = _get_one("verifications", project_id)
    default_amounts = (
        proposal_amounts(_verify_originals(project_id), verification)
        if verification and verification.get("committed_at")
        else None
    )
    drafts = {
        d["id"]: d
        for d in (
            sb.table("proposal_drafts").select("*").eq("project_id", project_id).execute()
        ).data
        or []
    }
    latest_draft = max(drafts.values(), key=lambda d: d["created_at"], default=None)

    results = []
    for row in rows:
        if row["status"] == "sent":
            results.append(_result(row, "skipped", None))
            continue
        if row["status"] == "superseded":
            results.append(_result(row, "skipped", "GC is no longer on this project"))
            continue
        if row["gc_id"] in pending_ids:
            results.append(_result(row, "skipped", PENDING_APPROVAL_MESSAGE))
            continue
        subject = cover_subject_for(project, row["gc_id"], auto_sent)
        if row["status"] == "sending":
            row = _reclaim_stuck_sending(row, send_out_subjects(project))
            if row["status"] in ("sent", "sending"):
                results.append(_result(row, row["status"], row.get("error")))
                continue
        if (
            row["status"] == "failed"
            and (row.get("error") or "").startswith(OUTCOME_UNKNOWN_PREFIX)
            and not force
        ):
            results.append(_result(row, "failed", row["error"]))
            continue

        live_gc = live_gcs.get(row["gc_id"]) or {}
        recipients: list[str] = []
        gc_cc_addrs: list[str] = []
        cc_snapshot: list[dict] | None = None
        resolve_error: ProposalSendError | None = None
        try:
            recipients = resolve_recipients(live_gc, (contacts or {}).get(row["id"]))
            gc_cc_addrs, cc_snapshot = resolve_cc(
                live_gc, (cc or {}).get(row["id"]), recipients
            )
        except ProposalSendError as exc:
            resolve_error = exc

        # The claim stamps the exact recipient list onto the row BEFORE the
        # network call — if we crash mid-send, _reclaim_stuck_sending can match
        # it against email_log.to_addrs to prove (or disprove) delivery.
        claimed = (
            sb.table("proposal_sends")
            .update({"status": "sending", "gc_email": join_recipients(recipients) or None})
            .eq("id", row["id"])
            .in_("status", ["generated", "failed"])
            .execute()
        ).data
        if not claimed:
            results.append(_result(row, "skipped", "claimed by another request"))
            continue
        before_claim = row
        row = claimed[0]
        # The pending set above is a batch-level snapshot; a request can land
        # while earlier rows are being emailed. Re-check THIS GC now that its
        # row is claimed (a request that sees 'sending' backs itself out).
        if _gc_pending_now(sb, project_id, row["gc_id"]):
            sb.table("proposal_sends").update(
                {"status": before_claim["status"], "gc_email": before_claim.get("gc_email")}
            ).eq("id", row["id"]).eq("status", "sending").execute()
            results.append(_result(before_claim, "skipped", PENDING_APPROVAL_MESSAGE))
            continue

        try:
            if resolve_error is not None:
                raise resolve_error
            if revision_id:
                # Re-checked per GC while a revision is open: a cost edit made
                # while earlier GCs were being emailed parks the bid at Verify.
                _revision_guard(project_id, send_window_head(project_id))
            file_row = None
            if row.get("file_id"):
                file_row = (
                    sb.table("project_files").select("*").eq("id", row["file_id"])
                    .single().execute()
                ).data
            if not file_row:
                raise ProposalSendError("Generated document is missing — regenerate.")
            docx_bytes = storage.download_file(file_row["storage_path"])

            draft = drafts.get(row.get("draft_id"))
            if latest_draft is not None and draft is not None and draft["id"] != latest_draft["id"]:
                raise ProposalSendError("A newer draft exists — regenerate documents.")
            assert_send_isolation(
                row=row,
                file_row=file_row,
                docx_bytes=docx_bytes,
                recipients=recipients,
                live_gc=live_gc,
                project=project,
                draft=draft,
                other_gc_names=tuple(n for n in all_names if n != row["gc_name"]),
                expected_amounts=(
                    omit_zero_sections(resolve_gc_amounts(default_amounts, live_gc))
                    if default_amounts is not None and live_gc
                    else None
                ),
                includes_generator=includes_generator,
                revised=row["gc_id"] in auto_sent,
            )

            # Convert the EXACT validated docx bytes to an immutable PDF so the
            # GC cannot alter our numbers/scope. Done after isolation passes and
            # BEFORE the network send: a conversion failure means nothing went
            # out, so it is cleanly retryable (never "outcome unknown"). There is
            # deliberately NO fallback to the malleable docx.
            try:
                pdf_bytes = office_preview.convert_for_send(docx_bytes, file_row["filename"])
            except office_preview.ConversionError as exc:
                raise ProposalSendError(
                    f"Could not convert the proposal to PDF — retry. ({exc})"
                ) from exc
            # send_mail inlines attachments (no upload-session path), so the
            # proposal and every extra file must fit the limit together.
            if len(pdf_bytes) + extras_bytes >= graph_email._INLINE_ATTACHMENT_LIMIT:
                raise ProposalSendError(
                    "Proposal PDF plus the extra attachments are too large to "
                    "email. Remove some files in Modify Files."
                    if extra_attachments
                    else "Proposal PDF is too large to email — contact support."
                )
            # Belt-and-suspenders leak re-scan on the rendered PDF itself: the
            # docx isolation scan can't see content that only the PDF renders.
            _pdf_stamp = stamped_amounts(row)
            validate_pdf_isolation(
                office_preview.extract_pdf_text(pdf_bytes),
                gc_name=row["gc_name"],
                scope_lines=draft.get("lines_json") or (),
                other_gc_names=tuple(n for n in all_names if n != row["gc_name"]),
                amounts=stamp_figures(_pdf_stamp) if _pdf_stamp is not None else (),
                **section_validation_kwargs(_pdf_stamp, includes_generator),
            )
            pdf_name = office_preview.pdf_filename(file_row["filename"])

            body = (revised_body if row["gc_id"] in auto_sent else body_template).replace(
                GC_NAME_TOKEN, row["gc_name"]
            )
            # User-chosen same-GC CCs first, then the standing internal desk
            # (dropped when it's already addressed either way).
            cc_addrs = [*gc_cc_addrs, *cc_recipients([*recipients, *gc_cc_addrs])]
            try:
                log = graph_email.send_mail(
                    to=recipients,
                    cc=cc_addrs,
                    subject=subject,
                    body_html=email_branding.render_proposal_email(body),
                    attachments=[(pdf_name, pdf_bytes), *extra_attachments],
                    inline_images=[
                        (
                            email_branding.LOGO_CONTENT_ID,
                            email_branding.LOGO_FILENAME,
                            email_branding.logo_bytes(),
                            "image/jpeg",
                        )
                    ],
                    project_id=project_id,
                    sent_by=user_id,
                )
            except _OUTCOME_UNKNOWN_EXC as exc:
                raise ProposalSendError(
                    f"{OUTCOME_UNKNOWN_PREFIX} ({type(exc).__name__}) — verify in Sent Items "
                    "before retrying."
                ) from exc

            row = (
                sb.table("proposal_sends")
                .update(
                    {
                        "status": "sent",
                        "sent_at": datetime.now(timezone.utc).isoformat(),
                        "sent_by": user_id,
                        "email_log_id": log["id"],
                        "error": None,
                    }
                )
                .eq("id", row["id"])
                .execute()
            ).data[0]
            record_send_event(
                row, kind="initial", via="email", recipients=recipients,
                email_log_id=log["id"], user_id=user_id, cc_snapshot=cc_snapshot,
                revision_id=revision_id,
            )
            # email_log.to_addrs is To-only by contract, so the audit trail is
            # where the CC is recorded per send.
            audit(user_id, "proposal.send", "proposal_send", row["id"],
                  {"gc_id": row["gc_id"], "to": join_recipients(recipients),
                   "cc": join_recipients(cc_addrs) or None,
                   "file_id": row["file_id"],
                   "extra_attachments": [n for n, _ in extra_attachments] or None})
            results.append(_result(row, "sent", None))
        except Exception as exc:  # noqa: BLE001 — isolate failures per GC
            message = str(exc)[:500]
            sb.table("proposal_sends").update({"status": "failed", "error": message}).eq(
                "id", row["id"]
            ).execute()
            audit(user_id, "proposal.send_failed", "proposal_send", row["id"],
                  {"gc_id": row["gc_id"], "error": message})
            logger.exception("proposal send failed for gc %s", row["gc_id"])
            results.append(_result(row, "failed", message))
        time.sleep(1)  # Exchange throttling courtesy (rfq_sending precedent)

    # The stage never flips here — sending is per-GC and open-ended; the PA
    # ends the stage explicitly via complete_send_out ("Done sending").
    # A successful send clears any prior failure notice (dismiss before
    # re-notifying, so a fresh failure for the remaining GCs survives).
    if any(r["status"] == "sent" for r in results):
        dismiss_notifications(project_id=project_id, types=["proposal_send_failed"])
    failed = [r for r in results if r["status"] == "failed"]
    if failed:
        from app.core.roles import Role

        notify_role(Role.ESTIMATING_ADMIN, project_id, "proposal_send_failed",
                    f"{len(failed)} proposal send(s) failed — retry from the Send Out panel")

    audit(user_id, "project.send_out", "project", project_id,
          {"sent": sum(1 for r in results if r["status"] == "sent"),
           "failed": sum(1 for r in results if r["status"] == "failed"),
           "head": head})
    if revision_id and any(r["status"] == "sent" for r in results):
        _revision_maybe_complete(project_id, user_id)
    return {"results": results, "stage": project["current_stage"]}


# ── re-send (same document, again) ─────────────────────────────────────────


def assert_resend_isolation(
    *,
    row: dict,
    file_row: dict,
    docx_bytes: bytes,
    recipients: list[str],
    live_gc: dict,
    project: dict,
    scope_lines: tuple[str, ...],
    other_gc_names: tuple[str, ...],
    includes_generator: bool = False,
) -> None:
    """Isolation gate for re-emailing a document that already went out.

    An accepted auto send row (origin 'auto_send') is checked exactly as auto
    send checked it when it went out (resend_section_kwargs): its scope lines
    may say "Underground", so the removed-section check runs on the pricing
    table only.

    Deliberately NOT assert_send_isolation. That function also enforces
    freshness — the draft must be the latest, the lines hash must match the live
    draft, the stamped figures must equal today's per-GC amounts — because a
    first send must never ship a stale document. A re-send is the opposite case:
    the document is history, drift since it was delivered is expected, and
    re-validating against live pricing would block exactly the recovery this
    exists for. What still holds absolutely is the isolation contract — these
    bytes belong to this GC, name no other GC, and go only to this GC's live
    contacts — so every one of those checks is kept."""
    gc_id = row["gc_id"]
    if not live_gc or live_gc.get("id") != gc_id:
        raise ProposalSendError("GC is no longer on this project.")
    if file_row.get("gc_id") != gc_id:
        raise ProposalSendError("ISOLATION: file does not belong to this GC.")
    if file_row.get("project_id") != row["project_id"]:
        raise ProposalSendError("ISOLATION: file belongs to a different project.")
    if file_row.get("category") != "proposal":
        raise ProposalSendError("ISOLATION: file is not a generated proposal.")

    if not recipients:
        raise ProposalSendError(
            f"{row['gc_name']} has no contact with an email on file (or none was selected).",
            status_code=400,
        )
    live_emails = {c["email"] for c in (live_gc.get("contacts") or []) if c.get("email")}
    if not set(recipients) <= live_emails:
        raise ProposalSendError(
            f"{row['gc_name']}'s recipients are no longer on file — reopen the dialog."
        )

    # A GC holding a revised proposal (revision_number > 0) is re-sent that
    # revised document: its filename carries "Rev N" and its bytes the markers.
    # The unnumbered revised form works the same way with "Revised".
    revision = row.get("revision_number") or None
    revised = not revision and holds_revised_document(row, file_row, project)
    expected = build_filename(project["number"], row["gc_name"], revision, revised=revised)
    if file_row.get("filename") != expected:
        raise ProposalSendError("ISOLATION: filename does not match this GC.")

    stamped = stamped_amounts(row)
    validate_output(
        docx_bytes,
        gc_name=row["gc_name"],
        scope_lines=scope_lines,
        other_gc_names=other_gc_names,
        amounts=stamp_figures(stamped) if stamped is not None else (),
        **resend_section_kwargs(row, stamped, includes_generator),
        **({"revision_number": revision} if revision else {}),
        **({"revised": True} if revised else {}),
    )
    if row.get("origin") == "auto_send" and stamped is not None:
        from app.services import auto_send

        auto_send.assert_pricing_table_clean(docx_bytes, stamp_figures(stamped)[-1])


def resend_section_kwargs(
    row: dict, stamped: dict[str, Decimal | None] | None, includes_generator: bool
) -> dict:
    """The section kwargs for re-validating a sent document. An accepted auto
    send document never carries section rows or the generator caption, and its
    scope lines may legitimately name a section ("Underground conduit..."), so
    the whole-body label check is off for it; assert_resend_isolation checks
    the pricing table instead (auto_send.assert_pricing_table_clean), the
    same rule the auto send applied. Every other row is unchanged."""
    if row.get("origin") == "auto_send":
        return {"includes_generator": False, "removed_sections": ()}
    return section_validation_kwargs(stamped, includes_generator)


def _auto_send_run_lines(sb, rows: list[dict]) -> dict[str, list[str]]:
    """run id -> the frozen scope lines of the auto send runs behind accepted
    auto send rows. Their document was rendered from the run's lines, while the
    draft row they point at stays editable until Accept."""
    run_ids = sorted({
        r["auto_send_run_id"] for r in rows
        if r.get("origin") == "auto_send" and r.get("auto_send_run_id")
    })
    if not run_ids:
        return {}
    runs = (
        sb.table("auto_send_runs").select("id, lines_json").in_("id", run_ids).execute()
    ).data or []
    return {r["id"]: list(r.get("lines_json") or []) for r in runs}


def _reclaim_stuck_event(event: dict, subject: str | list[str]) -> dict:
    """A re-send event stuck at 'sending' means we crashed mid-send. It holds
    the partial-unique lock, so it must be resolved or no re-send to that GC
    could ever run again. Same proof rule as _reclaim_stuck_sending: email_log
    equality on the exact recipient string, never a guess."""
    sb = get_supabase()
    stamp_text = event.get("updated_at") or event.get("created_at") or ""
    try:
        stamp = datetime.fromisoformat(stamp_text.replace("Z", "+00:00"))
    except ValueError:
        stamp = datetime.now(timezone.utc)
    if datetime.now(timezone.utc) - stamp < timedelta(minutes=SENDING_STALE_MINUTES):
        return event  # genuinely in flight

    logs = (
        sb.table("email_log")
        .select("id, status, to_addrs, subject, created_at")
        .eq("project_id", event["project_id"])
        .in_("subject", _subject_list(subject))
        .eq("status", "sent")
        .order("created_at", desc=True)
        .limit(20)
        .execute()
    ).data or []
    proof = next(
        (log for log in logs if event.get("recipients") and log["to_addrs"] == event["recipients"]),
        None,
    )
    if proof:
        fields = {"status": "sent", "sent_at": proof["created_at"],
                  "email_log_id": proof["id"], "error": None}
    else:
        fields = {"status": "failed",
                  "error": f"{OUTCOME_UNKNOWN_PREFIX} — re-send interrupted; verify in Sent "
                           "Items before retrying."}
    return sb.table("proposal_send_events").update(fields).eq("id", event["id"]).execute().data[0]


def resend_proposals(
    project_id: str,
    user_id: str,
    proposal_ids: list[str],
    email_body: str | None = None,
    contacts: dict[str, list[str]] | None = None,
    extra_file_ids: list[str] | None = None,
    cc: dict[str, list[str]] | None = None,
) -> dict:
    """Email an already-sent proposal to its GC again — the bounced-address /
    "the GC never got it" recovery path.

    The attachment is the document already on file, converted to PDF exactly as
    the original send did. Nothing is regenerated and nothing on proposal_sends
    moves: sent_at / sent_by / email_log_id keep pointing at the submission,
    because a re-send is another copy of the same bid, not a new one. The
    delivery lands in proposal_send_events, whose 'sending' row is also the
    per-GC lock that stops two re-sends racing."""
    sb = get_supabase()
    project = sb.table("projects").select("*").eq("id", project_id).single().execute().data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)

    head = send_window_head(project_id)

    rows = (
        sb.table("proposal_sends").select("*").eq("project_id", project_id)
        .in_("id", proposal_ids).execute()
    ).data or []
    if len(rows) != len(set(proposal_ids)):
        raise ProposalSendError(
            "Proposals changed since you opened the dialog — review again.", status_code=404
        )

    _, default_body = build_cover_email(project)
    body_template = email_body or default_body
    auto_sent = auto_sent_gc_ids(project_id)
    # Same pre-claim validation as a first send; the extras a re-send carries
    # are today's picks, not a replay of the original send's extras.
    extra_attachments = _prepare_extra_attachments(sb, project_id, extra_file_ids)
    extras_bytes = sum(len(b) for _, b in extra_attachments)
    live_gcs = {gc["id"]: gc for gc in _project_gcs(project_id)}
    all_names = _all_project_gc_names(project_id)
    drafts = {
        d["id"]: d
        for d in (
            sb.table("proposal_drafts").select("*").eq("project_id", project_id).execute()
        ).data
        or []
    }
    from app.routers.pricing import _materials_rows, section_summary

    includes_generator = section_summary(_materials_rows(project_id))["gear"][
        "includes_generator"
    ]
    events = send_events_by_proposal(project_id)
    run_lines = _auto_send_run_lines(sb, rows)
    revising = _revision_pending_gc_ids(project_id)

    results = []
    for row in rows:
        if row["status"] != "sent":
            results.append(
                _result(row, "skipped", "This proposal has not been sent yet — send it first.")
            )
            continue
        if row["gc_id"] in revising:
            # The GC is about to get (or may just have got) the revised
            # document: re-sending the one it holds now could land after it.
            from app.services import proposal_revisions

            results.append(_result(row, "skipped", proposal_revisions.RESEND_BLOCKED_MESSAGE))
            continue

        # A revised document (docs/PROPOSAL_REVISIONS.md) goes out again under
        # the exact subject it was sent with; proposal_sends.subject is null
        # for every document sent before 0178, which keeps the derived subject.
        subject = row.get("subject") or cover_subject_for(project, row["gc_id"], auto_sent)
        row_template = body_template
        if email_body is None and row.get("revision_number"):
            row_template = build_revised_cover_email(project, row["revision_number"])[1]
        inflight = next(
            (e for e in events.get(row["id"], []) if e["status"] == "sending"), None
        )
        if inflight is not None:
            proof_subjects = send_out_subjects(project)
            if row.get("subject") and row["subject"] not in proof_subjects:
                proof_subjects.append(row["subject"])
            inflight = _reclaim_stuck_event(inflight, proof_subjects)
            if inflight["status"] == "sending":
                results.append(_result(row, "skipped", "a re-send is already in progress"))
                continue

        live_gc = live_gcs.get(row["gc_id"]) or {}
        try:
            recipients = resolve_recipients(live_gc, (contacts or {}).get(row["id"]))
            gc_cc_addrs, cc_snapshot = resolve_cc(
                live_gc, (cc or {}).get(row["id"]), recipients
            )
        except ProposalSendError as exc:
            results.append(_result(row, "failed", str(exc)))
            continue
        if not recipients:
            results.append(
                _result(row, "failed",
                        f"{row['gc_name']} has no contact with an email on file.")
            )
            continue

        # Claim: the 'sending' event row IS the lock (partial unique index).
        try:
            event = (
                sb.table("proposal_send_events")
                .insert(
                    {
                        "proposal_send_id": row["id"],
                        "project_id": project_id,
                        "gc_id": row["gc_id"],
                        "kind": "resend",
                        "via": "email",
                        "file_id": row.get("file_id"),
                        "recipients": join_recipients(recipients),
                        "cc_recipients": cc_snapshot,
                        "status": "sending",
                        "sent_by": user_id,
                    }
                )
                .execute()
            ).data[0]
        except Exception:  # noqa: BLE001 — the unique index rejecting a racer
            logger.exception("could not claim re-send for proposal %s", row["id"])
            results.append(_result(row, "skipped", "a re-send is already in progress"))
            continue

        try:
            file_row = None
            if row.get("file_id"):
                file_row = (
                    sb.table("project_files").select("*").eq("id", row["file_id"])
                    .single().execute()
                ).data
            if not file_row:
                raise ProposalSendError(
                    "The document that was sent is no longer on file — it cannot be re-sent."
                )
            docx_bytes = storage.download_file(file_row["storage_path"])
            # The email matches the document being re-attached, whatever the
            # auto sent lookup answered.
            if holds_revised_document(row, file_row, project):
                subject = row.get("subject") or revised_cover_subject(project)
                if email_body is None:
                    row_template = build_revised_cover_email(project)[1]
            draft = drafts.get(row.get("draft_id")) or {}
            if row.get("origin") == "auto_send" and row.get("auto_send_run_id"):
                if row["auto_send_run_id"] not in run_lines:
                    raise ProposalSendError(
                        "The auto send this proposal came from is no longer on file, so "
                        "it cannot be re-sent."
                    )
                # The run's frozen lines: the draft may have been edited
                # between the auto send and Accept.
                built_from = run_lines[row["auto_send_run_id"]]
            else:
                built_from = draft.get("lines_json") or ()
            assert_resend_isolation(
                row=row,
                file_row=file_row,
                docx_bytes=docx_bytes,
                recipients=recipients,
                live_gc=live_gc,
                project=project,
                # The lines this document was built from, not today's draft.
                scope_lines=tuple(built_from),
                other_gc_names=tuple(n for n in all_names if n != row["gc_name"]),
                includes_generator=includes_generator,
            )

            try:
                pdf_bytes = office_preview.convert_for_send(docx_bytes, file_row["filename"])
            except office_preview.ConversionError as exc:
                raise ProposalSendError(
                    f"Could not convert the proposal to PDF — retry. ({exc})"
                ) from exc
            if len(pdf_bytes) + extras_bytes >= graph_email._INLINE_ATTACHMENT_LIMIT:
                raise ProposalSendError(
                    "Proposal PDF plus the extra attachments are too large to "
                    "email. Remove some files in Modify Files."
                    if extra_attachments
                    else "Proposal PDF is too large to email — contact support."
                )
            _pdf_stamp = stamped_amounts(row)
            validate_pdf_isolation(
                office_preview.extract_pdf_text(pdf_bytes),
                gc_name=row["gc_name"],
                scope_lines=built_from,
                other_gc_names=tuple(n for n in all_names if n != row["gc_name"]),
                amounts=stamp_figures(_pdf_stamp) if _pdf_stamp is not None else (),
                **resend_section_kwargs(row, _pdf_stamp, includes_generator),
            )

            body = row_template.replace(GC_NAME_TOKEN, row["gc_name"])
            cc_addrs = [*gc_cc_addrs, *cc_recipients([*recipients, *gc_cc_addrs])]
            try:
                log = graph_email.send_mail(
                    to=recipients,
                    cc=cc_addrs,
                    subject=subject,
                    body_html=email_branding.render_proposal_email(body),
                    attachments=[
                        (office_preview.pdf_filename(file_row["filename"]), pdf_bytes),
                        *extra_attachments,
                    ],
                    inline_images=[
                        (
                            email_branding.LOGO_CONTENT_ID,
                            email_branding.LOGO_FILENAME,
                            email_branding.logo_bytes(),
                            "image/jpeg",
                        )
                    ],
                    project_id=project_id,
                    sent_by=user_id,
                )
            except _OUTCOME_UNKNOWN_EXC as exc:
                raise ProposalSendError(
                    f"{OUTCOME_UNKNOWN_PREFIX} ({type(exc).__name__}) — verify in Sent Items "
                    "before re-sending again."
                ) from exc

            record_send_event(
                row, kind="resend", via="email", recipients=recipients,
                email_log_id=log["id"], user_id=user_id, event_id=event["id"],
                cc_snapshot=cc_snapshot,
            )
            audit(user_id, "proposal.resend", "proposal_send", row["id"],
                  {"gc_id": row["gc_id"], "to": join_recipients(recipients),
                   "cc": join_recipients(cc_addrs) or None, "file_id": row["file_id"],
                   "event_id": event["id"],
                   "extra_attachments": [n for n, _ in extra_attachments] or None})
            results.append(_result(row, "sent", None))
        except Exception as exc:  # noqa: BLE001 — isolate failures per GC
            message = str(exc)[:500]
            # Only the event fails. proposal_sends stays 'sent': the bid was
            # submitted and a failed second copy does not undo that.
            sb.table("proposal_send_events").update(
                {"status": "failed", "error": message}
            ).eq("id", event["id"]).execute()
            audit(user_id, "proposal.resend_failed", "proposal_send", row["id"],
                  {"gc_id": row["gc_id"], "error": message})
            logger.exception("proposal re-send failed for gc %s", row["gc_id"])
            results.append(_result(row, "failed", message))
        time.sleep(1)  # Exchange throttling courtesy

    # Names, not just a count: this audit row is the activity-feed entry that
    # tells someone reading the project later who was sent the bid a second time.
    resent = sorted(r["gc_name"] for r in results if r["status"] == "sent")
    audit(user_id, "project.proposal_resend", "project", project_id,
          {"resent_gcs": resent, "resent": len(resent),
           "failed": sum(1 for r in results if r["status"] == "failed"),
           "head": head})
    return {"results": results, "stage": project["current_stage"]}


# ── mark as submitted (third-party application, no email) ──────────────────


def assert_mark_ready(
    *,
    row: dict,
    draft: dict | None,
    latest_draft_id: str | None,
    expected_amounts: dict[str, Decimal] | None,
) -> None:
    """Staleness gate before recording an external submission. Nothing is
    emailed here, so no byte-level isolation — but a row whose document no
    longer matches the live draft/amounts would make the 'what we bid them'
    record a lie, so it fails closed exactly like a send would."""
    if not row.get("file_id"):
        raise ProposalSendError("Generated document is missing — regenerate.")
    if draft is None or draft.get("id") != row.get("draft_id"):
        raise ProposalSendError("Proposal draft changed — regenerate documents.")
    if latest_draft_id is not None and draft["id"] != latest_draft_id:
        raise ProposalSendError("A newer draft exists — regenerate documents.")
    if not draft.get("approved_at"):
        raise ProposalSendError("Proposal lines are no longer approved — regenerate.")
    if lines_hash(list(draft.get("lines_json") or [])) != row.get("lines_hash"):
        raise ProposalSendError(
            "Proposal lines changed since documents were generated — regenerate."
        )
    stamped = stamped_amounts(row)
    if stamped is not None and expected_amounts is not None:
        if any(stamped.get(k) != expected_amounts.get(k) for k in AMOUNT_KEYS):
            raise ProposalSendError(
                "Amounts changed since this document was generated — regenerate documents."
            )


def mark_submitted(project_id: str, user_id: str, proposal_ids: list[str]) -> dict:
    """Record proposals as submitted WITHOUT emailing anyone — the bid went out
    through a third-party application (GC portal etc.). Reaches the same
    terminal state as a send (status 'sent', sent_at/sent_by stamped) so "Done
    sending", amount locks, and the outcome grid all treat it as a submitted
    bid — but sent_via='external' with no email_log row is the durable record
    that we never emailed it."""
    sb = get_supabase()
    project = (
        sb.table("projects").select("id, number, current_stage").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise ProposalSendError("Project not found", status_code=404)

    head = send_window_head(project_id)
    revision_id = _revision_guard(project_id, head)

    rows = (
        sb.table("proposal_sends").select("*").eq("project_id", project_id)
        .in_("id", proposal_ids).execute()
    ).data or []
    if len(rows) != len(set(proposal_ids)):
        raise ProposalSendError(
            "Proposals were regenerated since you opened the confirm dialog — review again.",
            status_code=404,
        )

    auto_sent = auto_sent_gc_ids_required(project_id)
    drafts = {
        d["id"]: d
        for d in (
            sb.table("proposal_drafts").select("*").eq("project_id", project_id).execute()
        ).data
        or []
    }
    latest_draft = max(drafts.values(), key=lambda d: d["created_at"], default=None)
    live_gcs = {gc["id"]: gc for gc in _project_gcs(project_id)}
    pending_ids = {
        gid for gid, gc in live_gcs.items() if gc.get("pricing_approval_status") == "pending"
    }
    from app.routers.pricing import _get_one, _verify_originals

    verification = _get_one("verifications", project_id)
    default_amounts = (
        proposal_amounts(_verify_originals(project_id), verification)
        if verification and verification.get("committed_at")
        else None
    )

    results = []
    for row in rows:
        if row["status"] == "sent":
            results.append(_result(row, "skipped", None))
            continue
        if row["status"] == "superseded":
            results.append(_result(row, "skipped", "GC is no longer on this project"))
            continue
        if row["status"] == "sending":
            results.append(_result(row, "skipped", "an email send is in progress for this GC"))
            continue
        if row["gc_id"] in pending_ids:
            results.append(_result(row, "skipped", PENDING_APPROVAL_MESSAGE))
            continue
        try:
            live_gc = live_gcs.get(row["gc_id"])
            # The document uploaded to the portal is the one on file, so a GC
            # that already got an auto send needs the marked form here too.
            if row["gc_id"] in auto_sent and row.get("file_id"):
                file_row = (
                    sb.table("project_files").select("filename").eq("id", row["file_id"])
                    .single().execute()
                ).data
                if not holds_revised_document(row, file_row or {}, project):
                    raise ProposalSendError(UNMARKED_DOCUMENT_MESSAGE)
            assert_mark_ready(
                row=row,
                draft=drafts.get(row.get("draft_id")),
                latest_draft_id=latest_draft["id"] if latest_draft else None,
                expected_amounts=(
                    omit_zero_sections(resolve_gc_amounts(default_amounts, live_gc))
                    if default_amounts is not None and live_gc
                    else None
                ),
            )
        except ProposalSendError as exc:
            results.append(_result(row, "failed", str(exc)))
            continue
        claimed = (
            sb.table("proposal_sends")
            .update(
                {
                    "status": "sent",
                    "sent_via": "external",
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                    "sent_by": user_id,
                    # No recipients and no email — their absence IS the record.
                    "gc_email": None,
                    "email_log_id": None,
                    "error": None,
                }
            )
            .eq("id", row["id"])
            .in_("status", ["generated", "failed"])
            .execute()
        ).data
        if not claimed:
            results.append(_result(row, "skipped", "claimed by another request"))
            continue
        before_claim = row
        row = claimed[0]
        # Same per-row re-check as send_proposals: the pending snapshot is
        # batch-level, the claim is not.
        if _gc_pending_now(sb, project_id, row["gc_id"]):
            sb.table("proposal_sends").update(
                {
                    "status": before_claim["status"],
                    "sent_via": before_claim.get("sent_via"),
                    "sent_at": None,
                    "sent_by": None,
                    "error": before_claim.get("error"),
                }
            ).eq("id", row["id"]).eq("status", "sent").is_("email_log_id", "null").execute()
            results.append(_result(before_claim, "skipped", PENDING_APPROVAL_MESSAGE))
            continue
        record_send_event(
            row, kind="initial", via="external", recipients=None,
            email_log_id=None, user_id=user_id, revision_id=revision_id,
        )
        audit(user_id, "proposal.mark_submitted", "proposal_send", row["id"],
              {"gc_id": row["gc_id"], "file_id": row["file_id"]})
        results.append(_result(row, "marked", None))

    # A row previously failed-by-email is resolved once it's marked submitted.
    if any(r["status"] == "marked" for r in results):
        dismiss_notifications(project_id=project_id, types=["proposal_send_failed"])

    audit(user_id, "project.mark_submitted", "project", project_id,
          {"marked": sum(1 for r in results if r["status"] == "marked"),
           "failed": sum(1 for r in results if r["status"] == "failed"),
           "head": head})
    if revision_id and any(r["status"] == "marked" for r in results):
        _revision_maybe_complete(project_id, user_id)
    return {"results": results, "stage": project["current_stage"]}


def _revision_pending_gc_ids(project_id: str) -> set[str]:
    """GCs checked in the open revision whose revised document has not been
    recorded as sent (pending, generated, sending, failed): a re-send to them
    is refused until the revision resolves for that GC (0178)."""
    from app.services import proposal_revisions

    sb = get_supabase()
    revision = proposal_revisions.open_revision(project_id, sb)
    if revision is None:
        return set()
    return {
        r["gc_id"]
        for r in proposal_revisions._rows(sb, revision["id"])
        if r.get("included") and r.get("status") != "sent"
    }


def _revision_guard(project_id: str, head: str) -> str | None:
    """The open revised proposal's id (None when there is none), refusing the
    send while its cost changes wait on the Executive's re-verify: nothing in
    a revision, a GC added during it included, goes out at figures nobody has
    verified (docs/PROPOSAL_REVISIONS.md)."""
    from app.services import proposal_revisions

    revision = proposal_revisions.open_revision(project_id, get_supabase())
    if revision is None:
        return None
    if head == "verify":
        raise ProposalSendError(proposal_revisions.WAITING_ON_VERIFY_MESSAGE)
    if proposal_revisions.costs_pending(revision):
        raise ProposalSendError(proposal_revisions.APPROVAL_PENDING_MESSAGE)
    return revision["id"]


def _revision_maybe_complete(project_id: str, user_id: str) -> None:
    """Best effort: an initial send to the last GC a revision waited on
    closes it. Never fails the send that already happened."""
    try:
        from app.services import proposal_revisions

        proposal_revisions.maybe_auto_complete(project_id, user_id)
    except Exception:  # noqa: BLE001 - the send is done; completion is bookkeeping
        logger.exception("revision auto-complete failed for %s", project_id)


def _result(row: dict, status: str, error: str | None) -> dict:
    return {
        "proposal_id": row["id"],
        "gc_id": row["gc_id"],
        "gc_name": row["gc_name"],
        "status": status,
        "error": error,
    }
