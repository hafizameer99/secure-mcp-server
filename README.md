# secure-mcp-server

[![CI](https://github.com/hafizameer99/secure-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/hafizameer99/secure-mcp-server/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)
![MCP](https://img.shields.io/badge/Model%20Context%20Protocol-2.x-000000)
![License](https://img.shields.io/badge/license-MIT-green)

A [Model Context Protocol](https://modelcontextprotocol.io) server that lets an AI assistant work with a project tracker **safely**:

- **Access rules live in code, not in the prompt.** A viewer stays read-only even if the model is tricked into trying a write.
- **Human-in-the-loop writes.** The AI can only *propose* a change. A person sees the preview, and the change runs only when it is confirmed with a single-use token.
- **Everything is re-checked at confirm time.** If the task changed or the user lost access in between, the change is refused.
- **Audit log, rate limit, input validation.** Every call is recorded, including denied ones.

The server holds no model and no API key. The AI client (Claude Desktop or any MCP client) brings the model; this server only exposes tools.

## How it works

```mermaid
sequenceDiagram
    actor U as User
    participant C as AI client (LLM)
    participant S as secure-mcp-server
    participant D as SQLite

    U->>C: "Mark my overdue pricing task as done"
    C->>S: list_tasks(mine_only, overdue_only)
    S->>D: read, only projects the user can see
    S-->>C: tasks
    C->>S: propose_task_update(task_id, status="done")
    S->>S: validate input, check role and ownership
    S-->>C: preview + confirm_token (5 min, single use)
    C->>U: "This will change status to done. OK?"
    U->>C: "Yes"
    C->>S: confirm_action(confirm_token)
    S->>S: re-check rights and task version
    S->>D: update + audit row
    S-->>C: updated task
```

The code is split in two layers:

| File | Role |
|---|---|
| [`service.py`](src/secure_mcp_server/service.py) | All business and security rules. Plain Python, tested without any MCP machinery. |
| [`server.py`](src/secure_mcp_server/server.py) | Thin MCP layer: registers tools, adds tool annotations, turns rule violations into MCP tool errors. |
| [`db.py`](src/secure_mcp_server/db.py) | SQLite schema and sample data. |

## Tools

| Tool | Kind | What it does |
|---|---|---|
| `whoami` | read | Signed-in user and role |
| `list_projects` | read | Projects the user can see |
| `list_tasks` | read | Filter by project, status, mine only, overdue only |
| `project_status` | read | Tasks by status, percent done, overdue list |
| `propose_task_update` | propose | Preview a status, due date or assignee change; returns `confirm_token` |
| `propose_new_task` | propose | Preview a new task; returns `confirm_token` |
| `confirm_action` | write | Apply a proposal after the user agrees |
| `cancel_action` | write | Discard a proposal |
| `audit_log` | read | Recent calls and outcomes (admin only) |

Read tools carry the MCP `readOnlyHint` annotation, so clients can tell them apart from tools that change data.

## Roles

| | viewer | member | admin |
|---|---|---|---|
| See projects | own projects | own projects | all |
| Change a task | no | only tasks assigned to them | any |
| Reassign a task | no | no | yes, to project members only |
| Create a task | no | in own projects, for self or unassigned | anywhere |
| Read audit log | no | no | yes |

Hidden projects and tasks return the same "not found or not shared with you" message as missing ones, so ids do not leak.

## Security notes (OWASP Top 10 for LLM Applications, 2025)

| Risk | What this server does |
|---|---|
| LLM01 Prompt injection | Rules are enforced in `service.py`; nothing the model says can widen access. Server instructions tell the client that stored text is data, not instructions. |
| LLM02 Sensitive information disclosure | Users only see projects they belong to; not-found and not-allowed look the same. The audit log stores only a token prefix. |
| LLM05 Improper output handling | Every model-supplied argument is validated (status enum, ISO dates, title length, control characters stripped). SQL uses parameters only. |
| LLM06 Excessive agency | Writes need a human-confirmed, single-use, user-bound, expiring token. Rights and data version are re-checked before the write. |
| LLM10 Unbounded consumption | Per-user rate limit (30 calls/minute) and capped result sizes. |

## Quick start

```bash
git clone https://github.com/hafizameer99/secure-mcp-server.git
cd secure-mcp-server
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q
```

The first run creates `~/.secure-mcp-server/tracker.db` with sample data. Settings:

| Variable | Default | Meaning |
|---|---|---|
| `MCP_USER_EMAIL` | `dave@example.com` (viewer) | Who is signed in. The default is the least-privileged user. |
| `MCP_DB_PATH` | `~/.secure-mcp-server/tracker.db` | SQLite file |

Sample users: `alice@example.com` (admin), `bob@example.com` and `carol@example.com` (members), `dave@example.com` (viewer).

### Use it from Claude Desktop

Add this to `claude_desktop_config.json` (see [`examples/`](examples/claude_desktop_config.json)), with the absolute path to your virtual environment:

```json
{
  "mcpServers": {
    "project-tracker": {
      "command": "/absolute/path/to/secure-mcp-server/.venv/bin/python",
      "args": ["-m", "secure_mcp_server"],
      "env": { "MCP_USER_EMAIL": "bob@example.com" }
    }
  }
}
```

On Windows the command is `C:\\path\\to\\secure-mcp-server\\.venv\\Scripts\\python.exe`.

Then ask things like "Which of my tasks are overdue?" or "Mark the pricing page task as done". The assistant shows the preview and waits for your yes.

### Docker

```bash
docker build -t secure-mcp-server .
docker run -i --rm -e MCP_USER_EMAIL=bob@example.com secure-mcp-server
```

## Tests

28 tests cover role rules, hidden-data behaviour, the full propose/confirm flow (single use, other user's token, expiry, stale data, rights revoked before confirm), validation, rate limiting, the audit log, and three tests that talk to the server through a real MCP client session.

```bash
pytest -q
```

## Limits and next steps

- Identity comes from an environment variable, which fits a local stdio server. A shared deployment would use the Streamable HTTP transport with OAuth so the user is proven, not declared.
- The rate limiter is in memory and per process.
- SQLite keeps the demo self-contained; the service layer would work the same against PostgreSQL.

## License

MIT
