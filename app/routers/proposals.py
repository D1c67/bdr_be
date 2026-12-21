"""Send Out (step 10): BOQ → LLM scope lines → reviewed/approved → per-GC
proposal .docx → individually emailed to the GCs the user chooses. Skipping a
GC (never sending to them) is how "decided not to bid to them" is recorded;
the stage ends only via the explicit complete-send-out call ("Done sending").

Replaces the old one-email-no-attachment send-out stub. Writes are any writer
role; reads are any internal role (incl. the read-only accountant). The
estimator never reaches these routes (_internal) and never sees 'proposal' files
(files.py whitelists)."""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status

from app.core.config import get_settings
from app.core.deps import CurrentUser, get_current_user, require_verifier, require_writer
from app.core.ratelimit import (
    ai_rate_limit,
    gc_pricing_request_rate_limit,
    outbound_email_rate_limit,
)
from app.core.revision_context import require_revision_context
from app.core.roles import INTERNAL_ROLES
from app.core.supabase_client import get_supabase
from app.models.schemas import (
    ProposalAmountsIn,
    ProposalAmountsRejectIn,
    ProposalAmountsRequestIn,
    ProposalGenerateIn,
    ProposalLinesIn,
    ProposalManualIn,
    ProposalMarkSubmittedIn,
    ProposalResendIn,
    ProposalSendIn,
)
from app.services import (
    estimator_rounds,
    llm_queue,
    office_preview,
    proposal_revisions,
    proposal_scope,
    proposal_send,
)
from app.services.notifications import audit, dismiss_notifications
from app.services.proposal_send import ProposalSendError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects/{project_id}", tags=["proposals"])
# Send Out logistics and the per-GC bid numbers (GC Pricing step) are both open
# to any writer role now — kept as named aliases so the call sites read clearly.
_PA_PM = require_writer
_PM_EXEC = require_writer


def _internal(user: CurrentUser) -> None:
    if user.role not in INTERNAL_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not permitted")


def _draft_or_404(project_id: str, draft_id: str) -> dict:
    row = (
        get_supabase()
        .table("proposal_drafts")
        .select("*")
        .eq("id", draft_id)
        .eq("project_id", project_id)
        .execute()
    ).data
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Draft not found")
    return row[0]


def _wire_shape(draft: dict | None) -> dict | None:
    """lines = the editable value (seeded from the LLM result at completion);
    result_json stays the immutable audit record of what the model said."""
    if draft is None:
        return None
    return {**draft, "lines": draft.get("lines_json") or []}


# ── scope lines (LLM job, boq_analyses pattern) ───────────────────────────


@router.post(
    "/proposal-lines",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_revision_context), Depends(ai_rate_limit)],
)
def start_lines_generation(
    project_id: str,
    body: ProposalGenerateIn,
    background: BackgroundTasks,
    user: CurrentUser = Depends(_PA_PM),
):
    sb = get_supabase()
    _assert_not_abandoned(sb, project_id)
    # One paid generation at a time per project (each fires a paid OpenAI call).
    # fail_if_stale is queue-aware: it keeps rows with a live queue job (even
    # ones waiting out a retry backoff) and releases genuinely stranded ones,
    # so a stale row can never block new starts forever.
    active = (
        sb.table("proposal_drafts")
        .select("*")
        .eq("project_id", project_id)
        .in_("status", ["pending", "running"])
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data or []
    if active and proposal_scope.fail_if_stale(active[0])["status"] in ("pending", "running"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Proposal-line generation is already in progress for this project.",
        )
    # Explicit or latest, the chosen BOQ must be one the estimator actually
    # sent (or an internal upload) — never an unsent draft of the open round.
    boq_file_id = estimator_rounds.resolve_boq_file_id(project_id, body.boq_file_id)
    # Insert + dispatch + audit are shared with the auto send hook's system
    # start (services/auto_send_hooks).
    row = proposal_scope.start_generation(project_id, boq_file_id, user.id, background)
    return _wire_shape(row)


def _assert_not_abandoned(sb, project_id: str) -> None:
    """Scope lines close with the bid: the same abandoned rule as
    proposal_send.send_window_head, applied to the line routes (which have no
    stage gate, so the Auto send panel can edit them at any head)."""
    rows = (
        sb.table("projects").select("abandoned_at").eq("id", project_id).limit(1).execute()
    ).data or []
    if rows and rows[0].get("abandoned_at"):
        raise HTTPException(status.HTTP_409_CONFLICT, proposal_send.ABANDONED_MESSAGE)


def _assert_lines_unlocked(sb, project_id: str) -> None:
    """Any send at all freezes the scope lines: the documents the GCs hold
    were built from them. An open revised proposal (docs/PROPOSAL_REVISIONS.md)
    reopens them; only a send in flight still refuses then, and save_lines
    forks a draft a sent document was built from instead of editing it."""
    if proposal_revisions.revision_open(project_id, sb):
        if proposal_revisions._any_sending(sb, project_id):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A proposal send is in progress: lines are locked until it finishes.",
            )
        return
    blocked = (
        sb.table("proposal_sends")
        .select("id")
        .eq("project_id", project_id)
        .in_("status", ["sent", "sending"])
        .limit(1)
        .execute()
    ).data
    if blocked:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Proposals have already been sent (or a send is in progress): lines are locked.",
        )


def _drop_active_generation(sb, project_id: str) -> None:
    """Best-effort: a queued model job for this project is canceled when the
    team switches to manual entry (the queue marks its draft failed). A job
    already running keeps going and finishes on its own row, which the
    manual draft outranks by created_at."""
    if not get_settings().llm_queue_enabled:
        return
    active = (
        sb.table("proposal_drafts")
        .select("id")
        .eq("project_id", project_id)
        .in_("status", ["pending", "running"])
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data or []
    if not active:
        return
    try:
        job = llm_queue.active_job(llm_queue.JOB_PROPOSAL, active[0]["id"])
        if job:
            llm_queue.cancel(job["id"])
    except Exception:  # noqa: BLE001 - a queue hiccup must not block manual entry
        logger.exception("Proposal manual entry: could not cancel the queued job")


@router.post("/proposal-lines/manual", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_revision_context)])
def start_manual_lines(
    project_id: str,
    body: ProposalManualIn,
    user: CurrentUser = Depends(_PA_PM),
):
    """Open the scope-lines editor without a BOQ or a model run: a `done`
    draft with model='manual' and whatever lines the caller seeded (usually
    none). The team types, saves and approves exactly as after a generation.
    The escape hatch for a downed model instance, or a project whose scope
    the team writes itself; Generate stays available beside it.

    Never starts over existing lines: a latest draft that is `done` is a 409
    (the caller edits it instead), and a queued or running generation is a
    409 unless body.replace_generation confirms dropping it. The check is
    best effort (no unique constraint), enough for a double click or a stale
    tab."""
    sb = get_supabase()
    _assert_not_abandoned(sb, project_id)
    _assert_lines_unlocked(sb, project_id)
    latest = (
        sb.table("proposal_drafts")
        .select("*")
        .eq("project_id", project_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data or []
    # fail_if_stale releases a row stranded by a restart, so a dead job can
    # never block manual entry.
    current = proposal_scope.fail_if_stale(latest[0]) if latest else None
    if current and current.get("status") == "done":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This project already has scope lines. Edit them instead of starting over.",
        )
    if (
        current
        and current.get("status") in ("pending", "running")
        and not body.replace_generation
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Proposal-line generation is in progress for this project. "
            "Confirm dropping it to enter the lines by hand.",
        )
    _drop_active_generation(sb, project_id)
    row = (
        sb.table("proposal_drafts")
        .insert(
            {
                "project_id": project_id,
                "boq_file_id": None,
                "status": "done",
                "model": "manual",
                "result_json": {"source": "manual", "notes": None},
                "lines_json": body.lines,
                "created_by": user.id,
            }
        )
        .execute()
    ).data[0]
    audit(user.id, "proposal.lines_manual", "proposal_draft", row["id"],
          {"line_count": len(body.lines)})
    return _wire_shape(row)


@router.get("/proposal-lines/latest")
def latest_draft(project_id: str, user: CurrentUser = Depends(get_current_user)):
    _internal(user)
    rows = (
        get_supabase()
        .table("proposal_drafts")
        .select("*")
        .eq("project_id", project_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data
    if not rows:
        return None
    # A server restart mid-generation strands rows at pending/running; release
    # them here so the UI's generate button comes back (queue-aware: rows with
    # a live job are kept, the queue requeues interrupted runs itself).
    draft = proposal_scope.fail_if_stale(rows[0])
    if draft.get("status") in ("pending", "running"):
        # Queue detail (position, attempt count, retry state) for the panel.
        try:
            draft["queue"] = llm_queue.poll_info(llm_queue.JOB_PROPOSAL, draft["id"])
        except Exception:  # noqa: BLE001 - detail is optional, polling must not break
            logger.exception("Proposal queue poll_info failed")
    return _wire_shape(draft)


@router.put("/proposal-lines/{draft_id}/lines", dependencies=[Depends(require_revision_context)])
def save_lines(
    project_id: str,
    draft_id: str,
    body: ProposalLinesIn,
    user: CurrentUser = Depends(_PA_PM),
):
    sb = get_supabase()
    draft = _draft_or_404(project_id, draft_id)
    _assert_not_abandoned(sb, project_id)
    _assert_lines_unlocked(sb, project_id)
    if _draft_backs_a_sent_document(sb, project_id, draft_id):
        # Only reachable during an open revision: a document a GC holds was
        # built from this draft (a re-send re-validates against its lines),
        # so the edit lands on a new draft, which becomes the latest.
        forked = (
            sb.table("proposal_drafts")
            .insert(
                {
                    "project_id": project_id,
                    "boq_file_id": draft.get("boq_file_id"),
                    "status": "done",
                    "model": draft.get("model"),
                    "result_json": draft.get("result_json"),
                    "lines_json": body.lines,
                    "created_by": user.id,
                }
            )
            .execute()
        ).data[0]
        audit(user.id, "proposal.lines_save", "proposal_draft", forked["id"],
              {"line_count": len(body.lines), "forked_from": draft_id})
        return _wire_shape(forked)
    updated = (
        sb.table("proposal_drafts")
        .update({"lines_json": body.lines, "approved_at": None, "approved_by": None})
        .eq("id", draft_id)
        .execute()
    ).data[0]
    audit(user.id, "proposal.lines_save", "proposal_draft", draft_id,
          {"line_count": len(body.lines)})
    return _wire_shape(updated)


def _draft_backs_a_sent_document(sb, project_id: str, draft_id: str) -> bool:
    """A sent proposal (or a sent revised proposal) was rendered from this
    draft, so editing it in place would rewrite the record of what a GC
    holds."""
    for table in ("proposal_sends", "proposal_revision_sends"):
        if (
            sb.table(table).select("id").eq("project_id", project_id)
            .eq("draft_id", draft_id).eq("status", "sent").limit(1).execute()
        ).data:
            return True
    return False


@router.post("/proposal-lines/{draft_id}/approve", dependencies=[Depends(require_revision_context)])
def approve_lines(
    project_id: str, draft_id: str, user: CurrentUser = Depends(_PA_PM)
):
    from datetime import datetime, timezone

    draft = _draft_or_404(project_id, draft_id)
    _assert_not_abandoned(get_supabase(), project_id)
    if draft["status"] != "done" or not draft.get("lines_json"):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Lines are not ready to approve — generate them first."
        )
    updated = (
        get_supabase()
        .table("proposal_drafts")
        .update(
            {
                "approved_at": datetime.now(timezone.utc).isoformat(),
                "approved_by": user.id,
            }
        )
        .eq("id", draft_id)
        .execute()
    ).data[0]
    audit(user.id, "proposal.approve", "proposal_draft", draft_id,
          {"line_count": len(draft["lines_json"])})
    # The auto send review prompt (docs/AUTO_SEND.md 6.2) is answered.
    try:
        dismiss_notifications(project_id=project_id, types=[proposal_scope.LINES_REVIEW_TYPE])
    except Exception:  # noqa: BLE001 - a bell cleanup must never fail the approval
        logger.exception("approve_lines: lines-review dismiss failed for %s", project_id)
    return _wire_shape(updated)


# GET /projects/{id}/gcs (membership read + writes) lives in routers/projects.py.


def _sorted_contacts(gc_row: dict) -> list[dict]:
    return sorted(gc_row.get("gc_contacts") or [], key=lambda c: (c.get("name") or "").lower())


# ── proposals (per-GC docx) ────────────────────────────────────────────────


def _proposal_rows(project_id: str) -> list[dict]:
    rows = (
        get_supabase()
        .table("proposal_sends")
        .select(
            "*, project_files(id, filename, preview_status),"
            " general_contractors(id, name, gc_contacts(id, name, email, phone))"
        )
        .eq("project_id", project_id)
        .neq("status", "superseded")
        .order("gc_name")
        .execute()
    ).data or []
    events = proposal_send.send_events_by_proposal(project_id)
    selected = proposal_send.selected_contacts_by_gc(project_id)
    out = []
    for r in rows:
        file = r.pop("project_files", None) or {}
        gc = r.pop("general_contractors", None) or None
        if gc:
            contacts = _sorted_contacts(gc)
            live_ids = {c["id"] for c in contacts}
            gc = {
                "id": gc["id"],
                "name": gc["name"],
                "contacts": contacts,
                # The project's preferred bid contacts at this GC — the confirm
                # dialog seeds and highlights them (stale ids filtered out).
                "selected_contact_ids": [
                    cid for cid in selected.get(gc["id"], []) if cid in live_ids
                ],
            }
        # Every transmission of this GC's bid, oldest first. proposal_sends
        # records the submission; these record the deliveries, so a re-send is
        # visible without disturbing the row the outcome grid reads.
        history = [
            {
                "id": e["id"],
                "kind": e["kind"],
                "via": e["via"],
                "status": e["status"],
                "recipients": e.get("recipients"),
                "cc_recipients": e.get("cc_recipients"),
                "sent_at": e.get("sent_at"),
                "error": e.get("error"),
            }
            for e in events.get(r["id"], [])
        ]
        resends = [e for e in history if e["kind"] == "resend" and e["status"] == "sent"]
        out.append(
            {
                **r,
                "gc": gc,
                "filename": file.get("filename"),
                "preview_status": file.get("preview_status"),
                # Generation is all-or-nothing and validated before storing, so a
                # row with a file is a reviewed-and-ready document; a null file_id
                # means the file row was deleted out from under us.
                "validated": r.get("file_id") is not None,
                "send_status": {
                    "generated": "unsent",
                    "sending": "sending",
                    "sent": "sent",
                    "failed": "failed",
                }[r["status"]],
                "history": history,
                "resend_count": len(resends),
                "last_sent_at": (resends[-1]["sent_at"] if resends else r.get("sent_at")),
                "resending": any(e["status"] == "sending" for e in history),
                # A re-send needs the exact document that went out; without a
                # file row there is nothing to re-attach.
                "can_resend": r["status"] == "sent" and r.get("file_id") is not None,
            }
        )
    return out


@router.get("/proposals")
def list_proposals(project_id: str, user: CurrentUser = Depends(get_current_user)):
    _internal(user)
    return _proposal_rows(project_id)


# ── per-GC amounts (set on GC Pricing; changeable through Send Out) ───────


@router.get("/proposals/amounts")
def get_proposal_amounts(
    project_id: str, user: CurrentUser = Depends(get_current_user)
):
    _internal(user)
    return proposal_send.amounts_overview(project_id)


def _amounts(body: ProposalAmountsIn) -> dict:
    return {
        "material": body.material_amount,
        "gear": body.gear_amount,
        "underground": body.underground_amount,
        "low_voltage": body.low_voltage_amount,
        "labor": body.labor_amount,
    }


@router.put("/proposals/amounts/{gc_id}", dependencies=[Depends(require_revision_context)])
def set_proposal_amounts(
    project_id: str,
    gc_id: str,
    body: ProposalAmountsIn,
    user: CurrentUser = Depends(_PM_EXEC),
):
    try:
        return proposal_send.set_gc_amounts(
            project_id, gc_id, _amounts(body), user.id, role=user.role,
            verifier=user.is_verifier,
        )
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


# ── per-GC price change with Executive approval (GCs added after send-out) ──
# The side-menu GC list's "Send proposal" flow (0118). Every call returns the
# GC list wire (the same rows as GET /projects/{id}/gcs) so the panel swaps its
# list for the response.


@router.post(
    "/proposals/amounts/{gc_id}/request",
    dependencies=[Depends(require_revision_context), Depends(gc_pricing_request_rate_limit)],
)
def request_proposal_amounts_change(
    project_id: str,
    gc_id: str,
    body: ProposalAmountsRequestIn,
    user: CurrentUser = Depends(require_writer),
):
    """A price change for a GC added after the bid went out. Locks the GC at
    'pending' and notifies the Executives; an Executive's own change is
    auto-approved."""
    try:
        return proposal_send.request_gc_pricing_change(
            project_id, gc_id, _amounts(body), body.note, user.id, user.role,
            verifier=user.is_verifier,
        )
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/proposals/amounts/{gc_id}/approve")
def approve_proposal_amounts_change(
    project_id: str,
    gc_id: str,
    body: ProposalAmountsRequestIn,
    user: CurrentUser = Depends(require_verifier),
):
    """Executive approval; the posted figures replace the requested ones."""
    try:
        return proposal_send.approve_gc_pricing_change(
            project_id, gc_id, _amounts(body), body.note, user.id
        )
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/proposals/amounts/{gc_id}/reject")
def reject_proposal_amounts_change(
    project_id: str,
    gc_id: str,
    body: ProposalAmountsRejectIn,
    user: CurrentUser = Depends(require_verifier),
):
    """Executive rejection; the GC goes back to the project figures."""
    try:
        return proposal_send.reject_gc_pricing_change(project_id, gc_id, body.note, user.id)
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/proposals/generate", dependencies=[Depends(require_revision_context)])
def generate_proposals(
    project_id: str,
    background: BackgroundTasks,
    body: ProposalGenerateIn | None = None,
    user: CurrentUser = Depends(_PA_PM),
):
    sb = get_supabase()
    drafts = (
        sb.table("proposal_drafts")
        .select("id, approved_at")
        .eq("project_id", project_id)
        .order("created_at", desc=True)
        .limit(1)
        .execute()
    ).data
    if not drafts or not drafts[0].get("approved_at"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Proposal lines must be approved first")
    try:
        created = proposal_send.generate_documents(
            project_id, drafts[0]["id"], user.id, gc_ids=body.gc_ids if body else None
        )
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    for row in created:
        file = row.pop("_file", None)
        if file and office_preview.is_convertible(file["filename"], "proposal"):
            background.add_task(office_preview.generate_preview, file["id"])
    return _proposal_rows(project_id)


@router.get("/proposals/email-preview")
def email_preview(project_id: str, user: CurrentUser = Depends(get_current_user)):
    _internal(user)
    project = (
        get_supabase().table("projects").select("name, number").eq("id", project_id)
        .single().execute()
    ).data
    if not project:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
    subject, body = proposal_send.build_cover_email(project)
    return {
        "subject": subject,
        # GCs that already got an auto send are emailed the revised subject and
        # cover note instead (docs/AUTO_SEND.md 6.4), exactly as send picks them.
        "revised_subject": proposal_send.revised_cover_subject(project),
        "revised_gc_ids": sorted(proposal_send.auto_sent_gc_ids(project_id)),
        "body": body,
        "revised_body": proposal_send.build_revised_cover_email(project)[1],
        "gc_name_token": proposal_send.GC_NAME_TOKEN,
        # Per-GC To lines are not known until send time; this is the standing
        # internal CC so the confirm dialog can show who else is copied.
        "cc": proposal_send.cc_recipients([]),
    }


@router.post("/proposals/send", dependencies=[Depends(require_revision_context), Depends(outbound_email_rate_limit)])
def send_proposals(
    project_id: str,
    body: ProposalSendIn,
    user: CurrentUser = Depends(_PA_PM),
):
    try:
        return proposal_send.send_proposals(
            project_id,
            user.id,
            body.proposal_ids,
            body.email_body,
            body.force,
            body.contacts,
            body.extra_attachment_file_ids,
            body.cc,
        )
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/proposals/resend", dependencies=[Depends(require_revision_context), Depends(outbound_email_rate_limit)])
def resend_proposals(
    project_id: str,
    body: ProposalResendIn,
    user: CurrentUser = Depends(_PA_PM),
):
    """Email an already-sent proposal to its GC again. Re-attaches the exact
    document that went out (nothing is regenerated), leaves the submission
    record on proposal_sends untouched, and logs the delivery to
    proposal_send_events. Available from Send Out through Bid Outcome."""
    try:
        return proposal_send.resend_proposals(
            project_id,
            user.id,
            body.proposal_ids,
            body.email_body,
            body.contacts,
            body.extra_attachment_file_ids,
            body.cc,
        )
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/proposals/mark-submitted", dependencies=[Depends(require_revision_context)])
def mark_proposals_submitted(
    project_id: str,
    body: ProposalMarkSubmittedIn,
    user: CurrentUser = Depends(_PA_PM),
):
    """Record proposals as submitted WITHOUT emailing — the bid went out
    through a third-party application (GC portal etc.). Same terminal state as
    a send, but sent_via='external' and no email_log row."""
    try:
        return proposal_send.mark_submitted(project_id, user.id, body.proposal_ids)
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc


@router.post("/proposals/complete-send-out", dependencies=[Depends(require_revision_context)])
def complete_send_out(project_id: str, user: CurrentUser = Depends(_PA_PM)):
    """The PA's explicit "Done sending": flips the project to Submitted.
    Requires at least one sent proposal; GCs never sent are recorded in the
    stage-event note as skipped (= decided not to bid to them)."""
    try:
        return proposal_send.complete_send_out(project_id, user.id)
    except ProposalSendError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
