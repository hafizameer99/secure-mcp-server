"""Business logic. Every access rule lives here, in code, never in the prompt.

The MCP layer (server.py) only translates tool calls into these methods, so the
same rules apply whichever AI client is connected.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from collections import deque
from datetime import date, datetime, timezone
from typing import Any, Callable

STATUSES = ("todo", "in_progress", "done")
CONFIRM_TTL_SECONDS = 300
MAX_TITLE = 200
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


class ServiceError(Exception):
    """An error that is safe to show to the AI client and the user."""


class AccessDenied(ServiceError):
    pass


class NotFound(ServiceError):
    pass


class InvalidInput(ServiceError):
    pass


class RateLimited(ServiceError):
    pass


class RateLimiter:
    """Sliding window: at most `limit` calls per `window` seconds."""

    def __init__(self, limit: int = 30, window: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self.calls: deque[float] = deque()

    def check(self) -> None:
        now = self.clock()
        while self.calls and now - self.calls[0] >= self.window:
            self.calls.popleft()
        if len(self.calls) >= self.limit:
            raise RateLimited(f"Too many requests: limit is {self.limit} per {int(self.window)} seconds.")
        self.calls.append(now)


class Service:
    """All actions one signed-in user can take."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        user_email: str,
        *,
        today: Callable[[], date] = date.today,
        clock: Callable[[], float] = time.time,
        limiter: RateLimiter | None = None,
    ):
        self.conn = conn
        self.today = today
        self.clock = clock
        self.limiter = limiter or RateLimiter()
        row = conn.execute("SELECT * FROM users WHERE email = ?", (user_email.strip().lower(),)).fetchone()
        if row is None:
            raise AccessDenied(f"Unknown user {user_email!r}.")
        self.user = dict(row)

    # ---------- plumbing ----------

    def _run(self, tool: str, args: dict[str, Any], fn: Callable[[], Any]) -> Any:
        """Rate-limit, run, and write one audit row whatever the outcome."""
        outcome = "error"
        try:
            self.limiter.check()
            result = fn()
            outcome = "ok"
            return result
        except ServiceError as e:
            outcome = f"{type(e).__name__}: {e}"
            raise
        finally:
            self.conn.execute(
                "INSERT INTO audit_log (ts, user_id, tool, args, outcome) VALUES (?, ?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), self.user["id"], tool,
                 json.dumps(args, default=str), outcome),
            )
            self.conn.commit()

    @property
    def is_admin(self) -> bool:
        return self.user["role"] == "admin"

    def _visible_project_ids(self) -> set[int]:
        if self.is_admin:
            sql, params = "SELECT id FROM projects", ()
        else:
            sql, params = "SELECT project_id FROM project_members WHERE user_id = ?", (self.user["id"],)
        return {r[0] for r in self.conn.execute(sql, params)}

    def _project(self, project_id: int) -> sqlite3.Row:
        # Same message for "missing" and "not yours", so ids of hidden projects do not leak.
        if project_id not in self._visible_project_ids():
            raise NotFound(f"Project {project_id} not found or not shared with you.")
        return self.conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()

    def _task(self, task_id: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None or row["project_id"] not in self._visible_project_ids():
            raise NotFound(f"Task {task_id} not found or not shared with you.")
        return row

    def _user_by_email(self, email: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
        if row is None:
            raise NotFound(f"No user with email {email!r}.")
        return row

    def _is_member(self, project_id: int, user_id: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM project_members WHERE project_id = ? AND user_id = ?", (project_id, user_id)
        ).fetchone() is not None

    def _task_out(self, row: sqlite3.Row) -> dict[str, Any]:
        assignee = None
        if row["assignee_id"]:
            assignee = self.conn.execute("SELECT email FROM users WHERE id = ?", (row["assignee_id"],)).fetchone()[0]
        overdue = bool(row["due_date"]) and row["status"] != "done" and row["due_date"] < self.today().isoformat()
        return {"id": row["id"], "project_id": row["project_id"], "title": row["title"], "status": row["status"],
                "assignee": assignee, "due_date": row["due_date"], "overdue": overdue}

    # ---------- write rules ----------

    def _check_can_edit_task(self, task: sqlite3.Row, changes: dict[str, Any]) -> None:
        role = self.user["role"]
        if role == "viewer":
            raise AccessDenied("Viewers have read-only access.")
        if role == "member":
            if task["assignee_id"] != self.user["id"]:
                raise AccessDenied("Members can only change tasks assigned to them.")
            if "assignee_id" in changes:
                raise AccessDenied("Only an admin can reassign a task.")

    def _check_can_create(self, project_id: int, assignee_id: int | None) -> None:
        if self.user["role"] == "viewer":
            raise AccessDenied("Viewers have read-only access.")
        if self.user["role"] == "member" and assignee_id not in (None, self.user["id"]):
            raise AccessDenied("Members can only create tasks for themselves or unassigned.")
        self._project(project_id)

    # ---------- validation ----------

    @staticmethod
    def _valid_status(status: str) -> str:
        if status not in STATUSES:
            raise InvalidInput(f"Status must be one of {', '.join(STATUSES)}.")
        return status

    @staticmethod
    def _valid_date(value: str) -> str:
        try:
            return date.fromisoformat(value).isoformat()
        except (TypeError, ValueError):
            raise InvalidInput("Dates must be YYYY-MM-DD.") from None

    @staticmethod
    def _valid_title(title: str) -> str:
        title = _CONTROL_CHARS.sub(" ", title or "").strip()
        if not 1 <= len(title) <= MAX_TITLE:
            raise InvalidInput(f"Title must be 1 to {MAX_TITLE} characters.")
        return title

    # ---------- read tools ----------

    def whoami(self) -> dict[str, Any]:
        return self._run("whoami", {}, lambda: {k: self.user[k] for k in ("email", "name", "role")})

    def list_projects(self) -> list[dict[str, Any]]:
        def go():
            ids = sorted(self._visible_project_ids())
            rows = self.conn.execute(
                f"SELECT * FROM projects WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids
            ).fetchall() if ids else []
            return [{"id": r["id"], "name": r["name"]} for r in rows]
        return self._run("list_projects", {}, go)

    def list_tasks(self, project_id: int | None = None, status: str | None = None,
                   mine_only: bool = False, overdue_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        args = {"project_id": project_id, "status": status, "mine_only": mine_only,
                "overdue_only": overdue_only, "limit": limit}

        def go():
            ids = [self._project(project_id)["id"]] if project_id is not None else sorted(self._visible_project_ids())
            if not ids:
                return []
            sql = f"SELECT * FROM tasks WHERE project_id IN ({','.join('?' * len(ids))})"
            params: list[Any] = list(ids)
            if status is not None:
                sql += " AND status = ?"
                params.append(self._valid_status(status))
            if mine_only:
                sql += " AND assignee_id = ?"
                params.append(self.user["id"])
            tasks = [self._task_out(r) for r in self.conn.execute(sql + " ORDER BY due_date, id", params)]
            if overdue_only:
                tasks = [t for t in tasks if t["overdue"]]
            return tasks[: max(1, min(limit, 100))]
        return self._run("list_tasks", args, go)

    def project_status(self, project_id: int) -> dict[str, Any]:
        def go():
            project = self._project(project_id)
            tasks = [self._task_out(r) for r in self.conn.execute("SELECT * FROM tasks WHERE project_id = ?", (project_id,))]
            counts = {s: sum(t["status"] == s for t in tasks) for s in STATUSES}
            return {"project": project["name"], "total_tasks": len(tasks), "by_status": counts,
                    "percent_done": round(100 * counts["done"] / len(tasks)) if tasks else 0,
                    "overdue": [t["title"] for t in tasks if t["overdue"]]}
        return self._run("project_status", {"project_id": project_id}, go)

    def audit_log(self, limit: int = 20) -> list[dict[str, Any]]:
        def go():
            if not self.is_admin:
                raise AccessDenied("Only an admin can read the audit log.")
            rows = self.conn.execute(
                "SELECT a.ts, u.email, a.tool, a.args, a.outcome FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
                "ORDER BY a.id DESC LIMIT ?", (max(1, min(limit, 200)),))
            return [dict(r) for r in rows]
        return self._run("audit_log", {"limit": limit}, go)

    # ---------- write tools: propose, then confirm ----------

    def _new_pending(self, action: str, payload: dict[str, Any], task_version: int | None) -> str:
        token = secrets.token_urlsafe(16)
        self.conn.execute(
            "INSERT INTO pending_actions (token, user_id, action, payload, task_version, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (token, self.user["id"], action, json.dumps(payload), task_version, self.clock() + CONFIRM_TTL_SECONDS),
        )
        return token

    def propose_task_update(self, task_id: int, status: str | None = None, due_date: str | None = None,
                            assignee_email: str | None = None) -> dict[str, Any]:
        args = {"task_id": task_id, "status": status, "due_date": due_date, "assignee_email": assignee_email}

        def go():
            task = self._task(task_id)
            changes: dict[str, Any] = {}
            if status is not None:
                changes["status"] = self._valid_status(status)
            if due_date is not None:
                changes["due_date"] = self._valid_date(due_date)
            if assignee_email is not None:
                assignee = self._user_by_email(assignee_email)
                if not self._is_member(task["project_id"], assignee["id"]):
                    raise InvalidInput(f"{assignee['email']} is not a member of this project.")
                changes["assignee_id"] = assignee["id"]
            if not changes:
                raise InvalidInput("Nothing to change: give a status, due_date or assignee_email.")
            self._check_can_edit_task(task, changes)
            token = self._new_pending("update_task", {"task_id": task_id, "changes": changes}, task["version"])
            before = self._task_out(task)
            return {"preview": {"task": before["title"], "before": before,
                                "after": {**before, **{k: v for k, v in changes.items() if k != "assignee_id"},
                                          **({"assignee": assignee_email.strip().lower()} if assignee_email else {})}},
                    "confirm_token": token, "expires_in_seconds": CONFIRM_TTL_SECONDS,
                    "next_step": "Show this preview to the user. Call confirm_action only after they agree."}
        return self._run("propose_task_update", args, go)

    def propose_new_task(self, project_id: int, title: str, due_date: str | None = None,
                         assignee_email: str | None = None) -> dict[str, Any]:
        args = {"project_id": project_id, "title": title, "due_date": due_date, "assignee_email": assignee_email}

        def go():
            clean_title = self._valid_title(title)
            assignee_id = None
            if assignee_email is not None:
                assignee = self._user_by_email(assignee_email)
                if not self._is_member(project_id, assignee["id"]):
                    raise InvalidInput(f"{assignee['email']} is not a member of this project.")
                assignee_id = assignee["id"]
            self._check_can_create(project_id, assignee_id)
            payload = {"project_id": project_id, "title": clean_title, "assignee_id": assignee_id,
                       "due_date": self._valid_date(due_date) if due_date is not None else None}
            token = self._new_pending("create_task", payload, None)
            return {"preview": {"project": self._project(project_id)["name"], "title": clean_title,
                                "assignee": assignee_email, "due_date": payload["due_date"], "status": "todo"},
                    "confirm_token": token, "expires_in_seconds": CONFIRM_TTL_SECONDS,
                    "next_step": "Show this preview to the user. Call confirm_action only after they agree."}
        return self._run("propose_new_task", args, go)

    def _take_pending(self, token: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM pending_actions WHERE token = ?", (token,)).fetchone()
        # One message for every failure, so tokens of other users cannot be probed.
        if row is None or row["used"] or row["user_id"] != self.user["id"] or row["expires_at"] < self.clock():
            raise InvalidInput("This confirmation is invalid, expired or already used. Propose the change again.")
        self.conn.execute("UPDATE pending_actions SET used = 1 WHERE token = ?", (token,))
        return row

    def confirm_action(self, confirm_token: str) -> dict[str, Any]:
        def go():
            pending = self._take_pending(confirm_token)
            payload = json.loads(pending["payload"])
            if pending["action"] == "update_task":
                # Re-check everything: the data or the user's rights may have changed since the proposal.
                task = self._task(payload["task_id"])
                if task["version"] != pending["task_version"]:
                    raise InvalidInput("The task changed after this was proposed. Propose the change again.")
                changes = payload["changes"]
                self._check_can_edit_task(task, changes)
                sets = ", ".join(f"{k} = ?" for k in changes)
                self.conn.execute(f"UPDATE tasks SET {sets}, version = version + 1 WHERE id = ? AND version = ?",
                                  [*changes.values(), task["id"], task["version"]])
                result = self._task_out(self._task(task["id"]))
            else:
                self._check_can_create(payload["project_id"], payload["assignee_id"])
                cur = self.conn.execute(
                    "INSERT INTO tasks (project_id, title, status, assignee_id, due_date) VALUES (?, ?, 'todo', ?, ?)",
                    (payload["project_id"], payload["title"], payload["assignee_id"], payload["due_date"]))
                result = self._task_out(self._task(cur.lastrowid))
            return {"done": True, "task": result}
        # _run commits in all cases, so a failed re-check still leaves the token spent.
        return self._run("confirm_action", {"confirm_token": confirm_token[:6] + "…"}, go)

    def cancel_action(self, confirm_token: str) -> dict[str, Any]:
        def go():
            self._take_pending(confirm_token)
            return {"cancelled": True}
        return self._run("cancel_action", {"confirm_token": confirm_token[:6] + "…"}, go)
