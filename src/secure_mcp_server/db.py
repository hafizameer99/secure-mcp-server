"""SQLite storage: schema and sample data for a small project tracker."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id    INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    name  TEXT NOT NULL,
    role  TEXT NOT NULL CHECK (role IN ('viewer', 'member', 'admin'))
);
CREATE TABLE IF NOT EXISTS projects (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS project_members (
    project_id INTEGER NOT NULL REFERENCES projects(id),
    user_id    INTEGER NOT NULL REFERENCES users(id),
    PRIMARY KEY (project_id, user_id)
);
CREATE TABLE IF NOT EXISTS tasks (
    id          INTEGER PRIMARY KEY,
    project_id  INTEGER NOT NULL REFERENCES projects(id),
    title       TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('todo', 'in_progress', 'done')),
    assignee_id INTEGER REFERENCES users(id),
    due_date    TEXT,
    version     INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS pending_actions (
    token        TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id),
    action       TEXT NOT NULL,
    payload      TEXT NOT NULL,
    task_version INTEGER,
    expires_at   REAL NOT NULL,
    used         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL,
    user_id INTEGER,
    tool    TEXT NOT NULL,
    args    TEXT NOT NULL,
    outcome TEXT NOT NULL
);
"""

USERS = [
    (1, "alice@example.com", "Alice (admin)", "admin"),
    (2, "bob@example.com", "Bob (member)", "member"),
    (3, "carol@example.com", "Carol (member)", "member"),
    (4, "dave@example.com", "Dave (viewer)", "viewer"),
]
PROJECTS = [(1, "Website Redesign"), (2, "Mobile App"), (3, "Data Migration")]
MEMBERS = [(1, 2), (1, 3), (1, 4), (2, 3), (3, 2)]
# (project, title, status, assignee, due in days from today)
TASKS = [
    (1, "Design new landing page", "done", 3, -10),
    (1, "Build pricing page", "in_progress", 2, -2),
    (1, "Write accessibility audit", "todo", 3, 5),
    (1, "Set up analytics events", "todo", 2, 12),
    (2, "Login screen", "done", 3, -20),
    (2, "Push notifications", "in_progress", 3, -1),
    (2, "Offline mode", "todo", None, 30),
    (3, "Map legacy tables", "done", 2, -15),
    (3, "Write migration scripts", "in_progress", 2, 3),
    (3, "Dry run on staging", "todo", None, 9),
]


def connect(path: str | Path = ":memory:", *, today: date | None = None) -> sqlite3.Connection:
    """Open the database, creating and seeding it on first use."""
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        seed(conn, today or date.today())
    return conn


def seed(conn: sqlite3.Connection, today: date) -> None:
    conn.executemany("INSERT INTO users VALUES (?, ?, ?, ?)", USERS)
    conn.executemany("INSERT INTO projects VALUES (?, ?)", PROJECTS)
    conn.executemany("INSERT INTO project_members VALUES (?, ?)", MEMBERS)
    conn.executemany(
        "INSERT INTO tasks (project_id, title, status, assignee_id, due_date) VALUES (?, ?, ?, ?, ?)",
        [(p, t, s, a, (today + timedelta(days=d)).isoformat()) for p, t, s, a, d in TASKS],
    )
    conn.commit()
