from datetime import date

import pytest

from secure_mcp_server import db
from secure_mcp_server.service import (
    CONFIRM_TTL_SECONDS, AccessDenied, InvalidInput, NotFound, RateLimited, RateLimiter, Service,
)

TODAY = date(2026, 1, 15)
ALICE, BOB, CAROL, DAVE = "alice@example.com", "bob@example.com", "carol@example.com", "dave@example.com"


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def conn():
    return db.connect(":memory:", today=TODAY)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def as_user(conn, clock):
    def make(email):
        return Service(conn, email, today=lambda: TODAY, clock=clock)
    return make


def task_id(conn, title):
    return conn.execute("SELECT id FROM tasks WHERE title = ?", (title,)).fetchone()[0]


# ---------- reads and visibility ----------

def test_unknown_user_is_rejected(conn):
    with pytest.raises(AccessDenied):
        Service(conn, "mallory@example.com")


def test_members_only_see_their_projects(as_user):
    assert [p["name"] for p in as_user(DAVE).list_projects()] == ["Website Redesign"]
    assert len(as_user(ALICE).list_projects()) == 3


def test_hidden_project_looks_the_same_as_a_missing_one(as_user):
    with pytest.raises(NotFound) as hidden:
        as_user(DAVE).project_status(2)
    with pytest.raises(NotFound) as missing:
        as_user(DAVE).project_status(999)
    assert str(hidden.value).replace("2", "N") == str(missing.value).replace("999", "N")


def test_overdue_and_project_status(as_user):
    overdue = as_user(ALICE).list_tasks(overdue_only=True)
    assert {t["title"] for t in overdue} == {"Build pricing page", "Push notifications"}
    status = as_user(BOB).project_status(1)
    assert status["by_status"] == {"todo": 2, "in_progress": 1, "done": 1}
    assert status["percent_done"] == 25


def test_list_tasks_filters_and_limit(as_user):
    mine = as_user(BOB).list_tasks(mine_only=True)
    assert mine and all(t["assignee"] == BOB for t in mine)
    assert len(as_user(ALICE).list_tasks(limit=2)) == 2
    with pytest.raises(InvalidInput):
        as_user(ALICE).list_tasks(status="finished")


# ---------- the propose / confirm flow ----------

def test_member_updates_own_task_after_confirm(conn, as_user):
    bob = as_user(BOB)
    tid = task_id(conn, "Build pricing page")
    proposal = bob.propose_task_update(tid, status="done")
    assert conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()[0] == "in_progress"
    result = bob.confirm_action(proposal["confirm_token"])
    assert result["task"]["status"] == "done"


def test_token_is_single_use(conn, as_user):
    bob = as_user(BOB)
    token = bob.propose_task_update(task_id(conn, "Build pricing page"), status="done")["confirm_token"]
    bob.confirm_action(token)
    with pytest.raises(InvalidInput):
        bob.confirm_action(token)


def test_token_cannot_be_used_by_another_user(conn, as_user):
    token = as_user(BOB).propose_task_update(task_id(conn, "Build pricing page"), status="done")["confirm_token"]
    with pytest.raises(InvalidInput):
        as_user(ALICE).confirm_action(token)


def test_token_expires(conn, as_user, clock):
    bob = as_user(BOB)
    token = bob.propose_task_update(task_id(conn, "Build pricing page"), status="done")["confirm_token"]
    clock.now += CONFIRM_TTL_SECONDS + 1
    with pytest.raises(InvalidInput):
        bob.confirm_action(token)


def test_stale_proposal_is_rejected(conn, as_user):
    tid = task_id(conn, "Build pricing page")
    bob, alice = as_user(BOB), as_user(ALICE)
    token = bob.propose_task_update(tid, status="done")["confirm_token"]
    alice.confirm_action(alice.propose_task_update(tid, due_date="2026-02-01")["confirm_token"])
    with pytest.raises(InvalidInput, match="changed"):
        bob.confirm_action(token)


def test_rights_are_rechecked_at_confirm(conn, as_user):
    tid = task_id(conn, "Build pricing page")
    bob, alice = as_user(BOB), as_user(ALICE)
    token = bob.propose_task_update(tid, status="done")["confirm_token"]
    conn.execute("UPDATE tasks SET assignee_id = 3 WHERE id = ?", (tid,))  # reassigned behind Bob's back
    with pytest.raises(AccessDenied):
        bob.confirm_action(token)


def test_cancel_spends_the_token(conn, as_user):
    bob = as_user(BOB)
    token = bob.propose_task_update(task_id(conn, "Build pricing page"), status="done")["confirm_token"]
    bob.cancel_action(token)
    with pytest.raises(InvalidInput):
        bob.confirm_action(token)


# ---------- role rules ----------

def test_viewer_cannot_propose(conn, as_user):
    with pytest.raises(AccessDenied):
        as_user(DAVE).propose_task_update(task_id(conn, "Build pricing page"), status="done")
    with pytest.raises(AccessDenied):
        as_user(DAVE).propose_new_task(1, "Sneaky task")


def test_member_cannot_touch_others_tasks_or_reassign(conn, as_user):
    with pytest.raises(AccessDenied):
        as_user(BOB).propose_task_update(task_id(conn, "Write accessibility audit"), status="done")
    with pytest.raises(AccessDenied):
        as_user(BOB).propose_task_update(task_id(conn, "Build pricing page"), assignee_email=CAROL)
    with pytest.raises(AccessDenied):
        as_user(BOB).propose_new_task(1, "For Carol", assignee_email=CAROL)


def test_admin_can_reassign_but_only_to_project_members(conn, as_user):
    alice = as_user(ALICE)
    tid = task_id(conn, "Build pricing page")
    done = alice.confirm_action(alice.propose_task_update(tid, assignee_email=CAROL)["confirm_token"])
    assert done["task"]["assignee"] == CAROL
    with pytest.raises(InvalidInput):
        alice.propose_task_update(task_id(conn, "Login screen"), assignee_email=BOB)  # Bob is not in Mobile App


def test_member_creates_task_in_own_project(as_user):
    bob = as_user(BOB)
    proposal = bob.propose_new_task(1, "  Add\x00 FAQ section  ", due_date="2026-02-10", assignee_email=BOB)
    assert proposal["preview"]["title"] == "Add  FAQ section"
    task = bob.confirm_action(proposal["confirm_token"])["task"]
    assert (task["status"], task["assignee"], task["due_date"]) == ("todo", BOB, "2026-02-10")
    with pytest.raises(NotFound):
        bob.propose_new_task(2, "Not my project")


# ---------- validation, rate limit, audit ----------

@pytest.mark.parametrize("kwargs", [{"status": "finished"}, {"due_date": "15/01/2026"}, {}])
def test_bad_update_input(conn, as_user, kwargs):
    with pytest.raises(InvalidInput):
        as_user(BOB).propose_task_update(task_id(conn, "Build pricing page"), **kwargs)


@pytest.mark.parametrize("title", ["", "   ", "x" * 201])
def test_bad_title(as_user, title):
    with pytest.raises(InvalidInput):
        as_user(BOB).propose_new_task(1, title)


def test_rate_limit(conn, clock):
    svc = Service(conn, BOB, clock=clock, limiter=RateLimiter(limit=3, window=60, clock=clock))
    for _ in range(3):
        svc.whoami()
    with pytest.raises(RateLimited):
        svc.whoami()
    clock.now += 61
    svc.whoami()


def test_audit_records_denials_and_is_admin_only(conn, as_user):
    with pytest.raises(AccessDenied):
        as_user(DAVE).propose_new_task(1, "Sneaky task")
    with pytest.raises(AccessDenied):
        as_user(BOB).audit_log()
    log = as_user(ALICE).audit_log()
    denied = [e for e in log if e["email"] == DAVE and e["tool"] == "propose_new_task"]
    assert denied and denied[0]["outcome"].startswith("AccessDenied")


def test_audit_does_not_store_full_tokens(conn, as_user):
    bob = as_user(BOB)
    token = bob.propose_task_update(task_id(conn, "Build pricing page"), status="done")["confirm_token"]
    bob.confirm_action(token)
    args = [r[0] for r in conn.execute("SELECT args FROM audit_log WHERE tool = 'confirm_action'")]
    assert args and all(token not in a for a in args)
