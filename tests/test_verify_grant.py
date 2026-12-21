"""Per-person Verify grant (profiles.can_verify, migration 0231).

An admin can grant Verify to one writer (for example an Estimating Admin)
without a new role: they may edit and commit Verify, approve GC price changes
and revised costs, and they get the Executive's Verify alerts, routed on the
Executive's channels. The grant never reaches the accountant or the estimator,
and nobody can change their own.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core.deps import CurrentUser, require_verifier
from app.core.roles import VERIFY_GRANTABLE_ROLES, VERIFY_ROLES, WRITER_ROLES, Role, is_verifier
from app.models.schemas import AdminUpdateUserIn, ProfileOut
from app.routers import users
from app.services import notification_routing as nr
from app.services import notifications as n
from app.services import proposal_send
from tests.test_user_admin_management import _ADMIN, _profile, _setup

# ── who verifies ─────────────────────────────────────────────────────────────


def test_grantable_roles_are_the_writers_that_do_not_already_verify():
    assert VERIFY_GRANTABLE_ROLES == WRITER_ROLES - VERIFY_ROLES
    assert Role.ESTIMATING_ADMIN in VERIFY_GRANTABLE_ROLES
    assert Role.ACCOUNTANT not in VERIFY_GRANTABLE_ROLES
    assert Role.ESTIMATOR not in VERIFY_GRANTABLE_ROLES


@pytest.mark.parametrize(
    ("role", "granted", "expected"),
    [
        (Role.EXECUTIVE, False, True),
        (Role.IT_ADMIN, False, True),
        (Role.ESTIMATING_ADMIN, False, False),
        (Role.ESTIMATING_ADMIN, True, True),
        (Role.ESTIMATING_ENGINEER_LABOR, True, True),
        (Role.ESTIMATING_ENGINEER_MATERIALS, True, True),
        (Role.ACCOUNTANT, True, False),
        (Role.ESTIMATOR, True, False),
        (None, True, False),
        ("not_a_role", True, False),
    ],
)
def test_is_verifier(role, granted, expected):
    assert is_verifier(role, granted) is expected


def _user(role, can_verify=False):
    return CurrentUser(
        id="u", email="u@g3.com", role=role, is_active=True, can_verify=can_verify
    )


def test_require_verifier_admits_a_granted_estimating_admin():
    user = _user(Role.ESTIMATING_ADMIN, can_verify=True)
    assert asyncio.run(require_verifier(user)) is user


@pytest.mark.parametrize(
    "user",
    [
        _user(Role.ESTIMATING_ADMIN),
        _user(Role.ACCOUNTANT, can_verify=True),
        _user(Role.ESTIMATOR, can_verify=True),
    ],
    ids=["ea-not-granted", "accountant-flag", "estimator-flag"],
)
def test_require_verifier_refuses_everyone_else(user):
    with pytest.raises(HTTPException) as ei:
        asyncio.run(require_verifier(user))
    assert ei.value.status_code == 403


def test_require_verifier_still_admits_the_verify_roles():
    for role in VERIFY_ROLES:
        assert asyncio.run(require_verifier(_user(role))).role == role


def test_verify_routes_use_require_verifier():
    """Every route the Executive alone could reach now goes through the grant."""
    from app.main import app

    gated = {
        ("PUT", "/projects/{project_id}/verify"),
        ("POST", "/projects/{project_id}/verify"),
        ("POST", "/projects/{project_id}/proposals/amounts/{gc_id}/approve"),
        ("POST", "/projects/{project_id}/proposals/amounts/{gc_id}/reject"),
        ("POST", "/projects/{project_id}/proposal-revisions/{revision_id}/approve-costs"),
    }
    found = set()
    for route in app.routes:
        deps = [d.call for d in getattr(route, "dependant", SimpleNamespace(dependencies=[])).dependencies]
        for method in getattr(route, "methods", ()) or ():
            if (method, route.path) in gated and require_verifier in deps:
                found.add((method, route.path))
    assert found == gated


def test_profile_out_carries_the_flag_and_defaults_false():
    base = {"id": "u", "full_name": "V", "email": "v@g3.com", "role": "estimating_admin",
            "is_active": True}
    assert ProfileOut(**base).can_verify is False
    assert ProfileOut(**base, can_verify=True).can_verify is True


# ── GC price approval after the bid went out ────────────────────────────────


def test_proposal_send_honours_the_router_verifier_flag():
    assert proposal_send._is_verifier(Role.ESTIMATING_ADMIN, True) is True
    assert proposal_send._is_verifier(Role.EXECUTIVE, False) is False  # router decides
    # No flag passed: the role alone decides, as before.
    assert proposal_send._is_verifier(Role.EXECUTIVE, None) is True
    assert proposal_send._is_verifier(Role.ESTIMATING_ADMIN, None) is False
    assert proposal_send._is_verifier(None, None) is False


# ── admin grant / revoke ─────────────────────────────────────────────────────


def _actions(store):
    return [a[1] for a, _ in store["audits"]]


def test_admin_grants_verify_to_an_estimating_admin_with_an_audit_row(monkeypatch):
    store = _setup(monkeypatch, _profile("v1", role="estimating_admin"))
    users.update_user(user_id="v1", body=AdminUpdateUserIn(can_verify=True), admin=_ADMIN)
    assert store["profiles"]["v1"]["can_verify"] is True
    assert "user.verify_granted" in _actions(store)


def test_admin_revokes_verify(monkeypatch):
    store = _setup(monkeypatch, _profile("v1", role="estimating_admin", can_verify=True))
    users.update_user(user_id="v1", body=AdminUpdateUserIn(can_verify=False), admin=_ADMIN)
    assert store["profiles"]["v1"]["can_verify"] is False
    assert "user.verify_revoked" in _actions(store)


@pytest.mark.parametrize("role", ["accountant", "estimator", "executive", "it_admin"])
def test_verify_is_never_granted_outside_the_grantable_roles(monkeypatch, role):
    store = _setup(monkeypatch, _profile("v1", role=role), _profile("a2", role="executive"))
    with pytest.raises(HTTPException) as ei:
        users.update_user(user_id="v1", body=AdminUpdateUserIn(can_verify=True), admin=_ADMIN)
    assert ei.value.status_code == 400
    assert ei.value.headers["X-Error-Code"] == "can_verify_role"
    assert not store["profiles"]["v1"].get("can_verify")


def test_grant_refused_when_the_same_patch_moves_to_accountant(monkeypatch):
    _setup(monkeypatch, _profile("v1", role="estimating_admin"))
    with pytest.raises(HTTPException) as ei:
        users.update_user(
            user_id="v1",
            body=AdminUpdateUserIn(role=Role.ACCOUNTANT, can_verify=True),
            admin=_ADMIN,
        )
    assert ei.value.status_code == 400


def test_moving_a_granted_writer_to_accountant_clears_the_grant(monkeypatch):
    store = _setup(monkeypatch, _profile("v1", role="estimating_admin", can_verify=True))
    users.update_user(user_id="v1", body=AdminUpdateUserIn(role=Role.ACCOUNTANT), admin=_ADMIN)
    assert store["profiles"]["v1"]["can_verify"] is False
    assert "user.verify_revoked" in _actions(store)


def test_moving_between_writer_roles_keeps_the_grant(monkeypatch):
    store = _setup(monkeypatch, _profile("v1", role="estimating_admin", can_verify=True))
    users.update_user(
        user_id="v1",
        body=AdminUpdateUserIn(role=Role.ESTIMATING_ENGINEER_LABOR),
        admin=_ADMIN,
    )
    assert store["profiles"]["v1"]["can_verify"] is True


def test_nobody_grants_themselves_verify(monkeypatch):
    store = _setup(monkeypatch, _profile("admin1", role="estimating_admin"))
    with pytest.raises(HTTPException) as ei:
        users.update_user(
            user_id="admin1", body=AdminUpdateUserIn(can_verify=True), admin=_ADMIN
        )
    assert ei.value.status_code == 403
    assert ei.value.headers["X-Error-Code"] == "self_privilege_change"
    assert not store["profiles"]["admin1"].get("can_verify")


# ── alerts ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("type_", "metadata", "expected"),
    [
        ("stage_handoff", {"stage": "verify"}, True),
        ("stage_handoff", {"stage": "go_no_go"}, False),
        ("stage_handoff", {"stage": "markup"}, False),
        ("reverify_required", None, True),
        ("gc_pricing.approval_requested", {"gc_id": "g"}, True),
        ("proposal_revision.approval_requested", {"revision_id": "r"}, True),
        # Shares the approval_requested event but is not Verify work.
        ("external_submission.requested", None, False),
        ("project_abandoned", None, False),
    ],
)
def test_which_alerts_are_verify_alerts(type_, metadata, expected):
    assert nr.is_verifier_alert(type_, metadata) is expected


def test_a_granted_verifier_is_routed_as_an_executive_for_verify_alerts_only():
    v = {"id": "v1", "role": "estimating_admin", "can_verify": True}
    plain = {"id": "p1", "role": "estimating_admin", "can_verify": False}
    verify_row = {"type": "stage_handoff", "metadata": {"stage": "verify"}}
    other_row = {"type": "proposal_send_failed"}
    assert nr.routing_role(v, verify_row) == "executive"
    assert nr.routing_role(v, other_row) == "estimating_admin"
    assert nr.routing_role(plain, verify_row) == "estimating_admin"
    # A stray flag on a role that cannot hold it changes nothing.
    acc = {"id": "a1", "role": "accountant", "can_verify": True}
    assert nr.routing_role(acc, verify_row) == "accountant"


class _SB:
    """Answers the role broadcast and the granted-verifier lookup separately."""

    def __init__(self, role_users, granted, fail_grant=False):
        self.role_users = role_users
        self.granted = granted
        self.fail_grant = fail_grant
        self.inserted = []
        self._q = None

    def table(self, name):
        self._q = {"filters": []}
        return self

    def select(self, *a, **k):
        return self

    def eq(self, col, val):
        self._q["filters"].append((col, val))
        return self

    def in_(self, col, vals):
        self._q["filters"].append((col, tuple(vals)))
        return self

    def insert(self, rows):
        self.inserted.append(rows)
        self._q["insert"] = rows
        return self

    def execute(self):
        q = self._q
        if "insert" in q:
            rows = q["insert"] if isinstance(q["insert"], list) else [q["insert"]]
            return SimpleNamespace(data=[{**r, "id": f"n{i}"} for i, r in enumerate(rows)])
        if ("can_verify", True) in q["filters"]:
            if self.fail_grant:
                raise RuntimeError("column profiles.can_verify does not exist")
            return SimpleNamespace(data=self.granted)
        return SimpleNamespace(data=self.role_users)


def _wire(monkeypatch, sb):
    monkeypatch.setattr(n, "get_supabase", lambda: sb)
    monkeypatch.setattr(n, "deliver", lambda rows, email=True: None)


_GRANTED = [
    {"id": "victoria", "role": "estimating_admin", "can_verify": True},
    {"id": "stray", "role": "accountant", "can_verify": True},
    {"id": "exec1", "role": "executive", "can_verify": True},
]


def _recipients(sb):
    rows = sb.inserted[-1]
    return sorted(r["user_id"] for r in rows)


def test_verify_handoff_reaches_the_granted_verifier_once(monkeypatch):
    sb = _SB([{"id": "exec1"}, {"id": "it1"}], _GRANTED)
    _wire(monkeypatch, sb)
    n.notify_roles(
        {Role.EXECUTIVE, Role.IT_ADMIN}, "p1", "stage_handoff", "Project advanced to Verify",
        mirror_email=True, metadata={"stage": "verify"},
    )
    # exec1 appears once; the accountant's stray flag does nothing.
    assert _recipients(sb) == ["exec1", "it1", "victoria"]


@pytest.mark.parametrize(
    ("type_", "metadata"),
    [
        ("reverify_required", None),
        ("gc_pricing.approval_requested", {"gc_id": "g1"}),
        ("proposal_revision.approval_requested", {"revision_id": "r1"}),
    ],
)
def test_executive_verify_alerts_reach_the_granted_verifier(monkeypatch, type_, metadata):
    sb = _SB([{"id": "exec1"}], _GRANTED)
    _wire(monkeypatch, sb)
    n.notify_role(Role.EXECUTIVE, "p1", type_, "msg", metadata=metadata)
    assert _recipients(sb) == ["exec1", "victoria"]


def test_non_verify_executive_alerts_do_not_reach_them(monkeypatch):
    sb = _SB([{"id": "exec1"}], _GRANTED)
    _wire(monkeypatch, sb)
    n.notify_role(Role.EXECUTIVE, "p1", "project_abandoned", "msg")
    assert _recipients(sb) == ["exec1"]


def test_a_verify_alert_to_another_role_does_not_add_them(monkeypatch):
    sb = _SB([{"id": "lab1"}], _GRANTED)
    _wire(monkeypatch, sb)
    n.notify_role(Role.ESTIMATING_ENGINEER_LABOR, "p1", "reverify_required", "msg")
    assert _recipients(sb) == ["lab1"]


def test_a_failed_grant_lookup_still_alerts_the_executives(monkeypatch):
    sb = _SB([{"id": "exec1"}], _GRANTED, fail_grant=True)
    _wire(monkeypatch, sb)
    n.notify_role(Role.EXECUTIVE, "p1", "reverify_required", "msg")
    assert _recipients(sb) == ["exec1"]
