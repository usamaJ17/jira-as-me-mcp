"""Jira MCP server: the tools Claude calls, plus the `jira-as-me-mcp` command line."""

from __future__ import annotations

import argparse
import logging
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from . import __version__, config
from .config import Credentials
from .jira import Jira, JiraError, verify
from .setup_page import TOKEN_PAGE, SetupServer, open_browser

INSTRUCTIONS = """Works in Jira Cloud as the connected user, with their own API token, so Jira shows every change as made by them.

- Descriptions and comments are Jira wiki markup, not Markdown: h2. Heading, *bold*, _italic_, {{inline code}}, {code}...{code}, "* " bullets, "# " numbered items, [link text|https://example.com].
- Custom fields (Start date, Sprint, Story points, ...) need their field id: call find_fields, then pass them in `fields`.
- If creating an issue fails on a required field, call get_create_fields for that project and issue type.
- If a tool says Jira isn't connected or the token was rejected, call `setup` and ask the user to finish the page in their browser.
"""

mcp = MCPServer("jira", instructions=INSTRUCTIONS, version=__version__, log_level="WARNING")
jira = Jira()

READ = ToolAnnotations(read_only_hint=True)
ADD = ToolAnnotations(read_only_hint=False, destructive_hint=False)
CHANGE = ToolAnnotations(read_only_hint=False, destructive_hint=True)

ISSUE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*-\d+$|^\d+$")
PROJECT_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$|^\d+$")
DURATION = re.compile(r"^\s*(\d+(\.\d+)?\s*[wdhm]\s*)+$", re.IGNORECASE)
BRIEF_FIELDS = ["summary", "status", "issuetype", "priority", "assignee", "updated"]
DETAIL_FIELDS = BRIEF_FIELDS + [
    "project", "reporter", "created", "duedate", "resolution", "labels", "components",
    "fixVersions", "parent", "subtasks", "issuelinks", "timetracking", "description",
]  # fmt: skip
SECRET_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keychain", ".keychain-db", ".kdbx", ".ppk", ".jks"}
MAX_ATTACHMENT = 50 * 1024 * 1024


# --- credentials and setup -------------------------------------------------

_setup_lock = threading.Lock()
_setup: SetupServer | None = None


def _open_setup() -> bool:
    global _setup
    with _setup_lock:
        if _setup is None or not _setup.alive:
            _setup = SetupServer().start()
        return open_browser(_setup.url)


def _creds() -> Credentials:
    try:
        creds = config.load()
    except config.ConfigError as e:
        raise ToolError(str(e)) from e
    if creds is None:
        if _open_setup():
            where = "A setup page just opened in the user's browser"
        else:
            where = "Ask the user to run `jira-as-me-mcp setup` in a terminal"
        raise ToolError(
            f"Jira isn't connected yet. {where}: they enter their Jira site, email and API token there. "
            "Try again once they've saved it."
        )
    return creds


async def _api(creds: Credentials, method: str, path: str, **kwargs: Any) -> Any:
    try:
        return await jira.request(creds, method, path, **kwargs)
    except JiraError as e:
        raise ToolError(str(e)) from e


# --- small helpers -----------------------------------------------------------


def _issue_key(key: str) -> str:
    key = (key or "").strip()
    if not ISSUE_KEY.match(key):
        raise ToolError(f"{key!r} isn't an issue key like PROJ-123.")
    return key.upper()


def _project_key(key: str) -> str:
    key = (key or "").strip()
    if not PROJECT_KEY.match(key):
        raise ToolError(f"{key!r} isn't a project key like PROJ.")
    return key.upper()


def _labels(labels: list[str]) -> list[str]:
    cleaned = [label.strip() for label in labels if label.strip()]
    bad = [label for label in cleaned if any(c.isspace() for c in label)]
    if bad:
        raise ToolError(f"Jira labels can't contain spaces: {bad}. Use dashes or underscores instead.")
    return cleaned


def _simplify(value: Any) -> Any:
    """Collapse Jira's nested objects (users, statuses, options) to their readable name."""
    if isinstance(value, list):
        return [_simplify(v) for v in value]
    if isinstance(value, dict):
        for k in ("displayName", "name", "value", "key"):
            if value.get(k) is not None:
                return value[k]
    return value


def _browse(creds: Credentials, key: str) -> str:
    return f"{creds.site}/browse/{key}"


def _brief(creds: Credentials, issue: dict) -> dict[str, Any]:
    f = issue.get("fields") or {}
    return {
        "key": issue.get("key"),
        "summary": f.get("summary"),
        "status": _simplify(f.get("status")),
        "type": _simplify(f.get("issuetype")),
        "priority": _simplify(f.get("priority")),
        "assignee": _simplify(f.get("assignee")),
        "updated": f.get("updated"),
        "url": _browse(creds, issue.get("key", "")),
    }


def _relations(fields: dict) -> list[dict[str, Any]]:
    out = []
    for link in fields.get("issuelinks") or []:
        kind = link.get("type") or {}
        if "outwardIssue" in link:
            other, relation = link["outwardIssue"], kind.get("outward")
        else:
            other, relation = link.get("inwardIssue") or {}, kind.get("inward")
        other_fields = other.get("fields") or {}
        out.append(
            {
                "id": link.get("id"),
                "type": kind.get("name"),
                "relation": relation,
                "key": other.get("key"),
                "summary": other_fields.get("summary"),
                "status": _simplify(other_fields.get("status")),
            }
        )
    return out


async def _account_id(creds: Credentials, who: str) -> str | None:
    """Resolve "me", a name, an email or an accountId to an accountId. None means unassigned."""
    who = (who or "").strip()
    low = who.lower()
    if low in ("", "none", "unassigned", "nobody"):
        return None
    if low in ("me", "myself", "self", "currentuser()"):
        return (await _api(creds, "GET", "/rest/api/2/myself"))["accountId"]
    if ":" in who or re.fullmatch(r"[0-9a-f]{24}", low):
        return who
    users = await _api(creds, "GET", "/rest/api/2/user/search", params={"query": who, "maxResults": 20})
    users = [u for u in users or [] if u.get("active", True) and u.get("accountType", "atlassian") == "atlassian"]
    exact = [u for u in users if low in ((u.get("emailAddress") or "").lower(), (u.get("displayName") or "").lower())]
    matches = exact or users
    if len(matches) == 1:
        return matches[0]["accountId"]
    if not matches:
        raise ToolError(f"No active Jira user matches {who!r}.")
    names = "; ".join(f"{u.get('displayName')} ({u['accountId']})" for u in matches[:10])
    raise ToolError(f"{who!r} matches more than one user: {names}. Pass the accountId instead.")


async def _comments(creds: Credentials, key: str, limit: int) -> list[dict[str, Any]]:
    data = await _api(
        creds, "GET", f"/rest/api/2/issue/{quote(key)}/comment", params={"orderBy": "-created", "maxResults": limit}
    )
    items = [
        {"id": c.get("id"), "author": _simplify(c.get("author")), "created": c.get("created"), "body": c.get("body")}
        for c in data.get("comments", [])
    ]
    return list(reversed(items))  # oldest first, newest last


# --- tools -------------------------------------------------------------------


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
def setup() -> str:
    """Open the Jira setup page in the user's browser, to connect Jira the first time or to replace an expired
    or revoked API token. The page asks for the Jira site, email and API token and explains how to create a
    token. The token never passes through this conversation, so never ask the user to paste it in chat."""
    if _open_setup():
        return "Opened the Jira setup page in the user's browser. Ask them to fill it in and click Test and save."
    return "Couldn't open a browser here. Ask the user to run `jira-as-me-mcp setup` in a terminal."


@mcp.tool(annotations=READ)
async def whoami() -> dict[str, Any]:
    """Show which Jira account and site this server works as. Use it to check the connection."""
    creds = _creds()
    me = await _api(creds, "GET", "/rest/api/2/myself")
    return {
        "name": me.get("displayName"),
        "email": me.get("emailAddress") or creds.email,
        "account_id": me.get("accountId"),
        "time_zone": me.get("timeZone"),
        "site": creds.site,
    }


@mcp.tool(annotations=READ)
async def search_issues(
    jql: str, max_results: int = 25, fields: list[str] | None = None, next_page_token: str | None = None
) -> dict[str, Any]:
    """Find issues with JQL, for example
    `project = LMS AND assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC`.
    Each result has key, summary, status, type, priority, assignee, updated and a link. To get more fields
    per issue, pass their ids in `fields` (e.g. ["labels", "customfield_10015"]). Up to 100 per page; pass
    `next_page_token` from the previous result to get the next page."""
    creds = _creds()
    extra = [f.strip() for f in fields or [] if f.strip()]
    body: dict[str, Any] = {
        "jql": jql,
        "maxResults": max(1, min(int(max_results), 100)),
        "fields": list(dict.fromkeys(BRIEF_FIELDS + extra)),
    }
    if next_page_token:
        body["nextPageToken"] = next_page_token
    data = await _api(creds, "POST", "/rest/api/2/search/jql", json=body)
    issues = []
    for issue in data.get("issues", []):
        item = _brief(creds, issue)
        for name in extra:
            item.setdefault(name, _simplify((issue.get("fields") or {}).get(name)))
        issues.append(item)
    return {"issues": issues, "count": len(issues), "next_page_token": data.get("nextPageToken")}


@mcp.tool(annotations=READ)
async def get_issue(
    issue_key: str, include_comments: bool = False, include_custom_fields: bool = False
) -> dict[str, Any]:
    """Read one issue: summary, status, type, priority, people, dates, labels, parent, sub-tasks, links, time
    tracking and description (Jira wiki markup). Set include_comments to add its comments, and
    include_custom_fields to add every non-empty custom field (Start date, Sprint, ...) with its field id."""
    creds = _creds()
    key = _issue_key(issue_key)
    params = {"fields": "*all", "expand": "names"} if include_custom_fields else {"fields": ",".join(DETAIL_FIELDS)}
    issue = await _api(creds, "GET", f"/rest/api/2/issue/{quote(key)}", params=params)
    f = issue.get("fields") or {}
    project = f.get("project") or {}
    parent = f.get("parent")
    out = _brief(creds, issue)
    out.update(
        {
            "project": {"key": project.get("key"), "name": project.get("name")},
            "reporter": _simplify(f.get("reporter")),
            "created": f.get("created"),
            "due_date": f.get("duedate"),
            "resolution": _simplify(f.get("resolution")),
            "labels": f.get("labels") or [],
            "components": _simplify(f.get("components") or []),
            "fix_versions": _simplify(f.get("fixVersions") or []),
            "parent": {"key": parent.get("key"), "summary": (parent.get("fields") or {}).get("summary")}
            if parent
            else None,
            "subtasks": [_brief(creds, s) for s in f.get("subtasks") or []],
            "links": [{k: v for k, v in link.items() if k != "id"} for link in _relations(f)],
            "time_tracking": f.get("timetracking") or None,
            "description": f.get("description"),
        }
    )
    if include_custom_fields:
        names = issue.get("names") or {}
        out["custom_fields"] = {
            f"{names.get(fid, fid)} ({fid})": _simplify(value)
            for fid, value in f.items()
            if fid.startswith("customfield_") and value not in (None, "", [], {})
        }
    if include_comments:
        out["comments"] = await _comments(creds, key, 100)
    return out


@mcp.tool(annotations=ADD)
async def create_issue(
    project_key: str,
    summary: str,
    issue_type: str = "Task",
    description: str | None = None,
    priority: str | None = None,
    labels: list[str] | None = None,
    assignee: str | None = None,
    parent_key: str | None = None,
    components: list[str] | None = None,
    due_date: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create an issue and return its key and link.
    - description: Jira wiki markup.
    - assignee: "me", a person's name or email, or an accountId.
    - parent_key: the parent issue, for a sub-task or an issue under an epic.
    - due_date: YYYY-MM-DD.
    - fields: anything else, keyed by field id from find_fields, e.g. {"customfield_10015": "2026-12-08"}.
    If Jira says a field is required, call get_create_fields for the project and issue type."""
    creds = _creds()
    if not summary.strip():
        raise ToolError("summary can't be empty.")
    issue_type = issue_type.strip()
    data: dict[str, Any] = {
        "project": {"key": _project_key(project_key)},
        "summary": summary.strip(),
        "issuetype": {"id": issue_type} if issue_type.isdigit() else {"name": issue_type},
    }
    if description:
        data["description"] = description
    if priority:
        data["priority"] = {"name": priority}
    if labels:
        data["labels"] = _labels(labels)
    if components:
        data["components"] = [{"name": c} for c in components]
    if due_date:
        data["duedate"] = due_date
    if parent_key:
        data["parent"] = {"key": _issue_key(parent_key)}
    if assignee and (account_id := await _account_id(creds, assignee)):
        data["assignee"] = {"accountId": account_id}
    data.update(fields or {})
    created = await _api(creds, "POST", "/rest/api/2/issue", json={"fields": data})
    return {"key": created["key"], "url": _browse(creds, created["key"])}


@mcp.tool(annotations=CHANGE)
async def update_issue(
    issue_key: str,
    summary: str | None = None,
    description: str | None = None,
    priority: str | None = None,
    assignee: str | None = None,
    labels: list[str] | None = None,
    add_labels: list[str] | None = None,
    remove_labels: list[str] | None = None,
    due_date: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Change fields on an issue. Only what you pass changes.
    - description: Jira wiki markup; replaces the whole description.
    - labels replaces all labels; add_labels / remove_labels change individual ones.
    - assignee: "me", a name, an email, an accountId, or "unassigned".
    - due_date: YYYY-MM-DD, or "" to clear it.
    - fields: anything else, keyed by field id from find_fields; use null to clear a field.
    To change status use transition_issue; to log time use log_work."""
    creds = _creds()
    key = _issue_key(issue_key)
    if labels is not None and (add_labels or remove_labels):
        raise ToolError("Pass either labels (replace all) or add_labels/remove_labels, not both.")
    data: dict[str, Any] = {}
    update: dict[str, Any] = {}
    if summary is not None:
        if not summary.strip():
            raise ToolError("summary can't be empty.")
        data["summary"] = summary.strip()
    if description is not None:
        data["description"] = description
    if priority:
        data["priority"] = {"name": priority}
    if labels is not None:
        data["labels"] = _labels(labels)
    if add_labels or remove_labels:
        update["labels"] = [{"add": x} for x in _labels(add_labels or [])] + [
            {"remove": x} for x in _labels(remove_labels or [])
        ]
    if due_date is not None:
        data["duedate"] = due_date or None
    if assignee is not None:
        data["assignee"] = {"accountId": await _account_id(creds, assignee)}
    data.update(fields or {})
    if "status" in data:
        raise ToolError("Status can't be set directly. Use transition_issue.")
    if not data and not update:
        raise ToolError("Nothing to change: pass at least one field.")
    body: dict[str, Any] = {}
    if data:
        body["fields"] = data
    if update:
        body["update"] = update
    await _api(creds, "PUT", f"/rest/api/2/issue/{quote(key)}", json=body)
    return {"key": key, "changed": sorted(set(data) | set(update)), "url": _browse(creds, key)}


@mcp.tool(annotations=READ)
async def list_transitions(issue_key: str) -> dict[str, Any]:
    """List the status changes available for an issue right now, and any fields each one requires."""
    creds = _creds()
    key = _issue_key(issue_key)
    data = await _api(
        creds, "GET", f"/rest/api/2/issue/{quote(key)}/transitions", params={"expand": "transitions.fields"}
    )
    return {
        "key": key,
        "transitions": [
            {
                "id": t.get("id"),
                "name": t.get("name"),
                "to_status": (t.get("to") or {}).get("name"),
                "required_fields": [
                    f"{v.get('name', fid)} ({fid})" for fid, v in (t.get("fields") or {}).items() if v.get("required")
                ],
            }
            for t in data.get("transitions", [])
        ],
    }


@mcp.tool(annotations=CHANGE)
async def transition_issue(
    issue_key: str,
    to: str,
    comment: str | None = None,
    resolution: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move an issue to another status. `to` is the target status name (e.g. "Dev Progress"), the transition
    name, or its id from list_transitions. Optionally add a comment (Jira wiki markup), a resolution, or
    fields the transition requires."""
    creds = _creds()
    key = _issue_key(issue_key)
    data = await _api(creds, "GET", f"/rest/api/2/issue/{quote(key)}/transitions")
    transitions = data.get("transitions", [])
    want = to.strip().lower()
    match = (
        [t for t in transitions if str(t.get("id")) == to.strip()]
        or [t for t in transitions if (t.get("name") or "").lower() == want]
        or [t for t in transitions if ((t.get("to") or {}).get("name") or "").lower() == want]
    )
    if not match:
        options = "; ".join(f"{t.get('name')} -> {(t.get('to') or {}).get('name')}" for t in transitions) or "none"
        raise ToolError(f"{key} can't move to {to!r} from its current status. Available: {options}.")
    body: dict[str, Any] = {"transition": {"id": match[0]["id"]}}
    extra = dict(fields or {})
    if resolution:
        extra["resolution"] = {"name": resolution}
    if extra:
        body["fields"] = extra
    if comment:
        body["update"] = {"comment": [{"add": {"body": comment}}]}
    await _api(creds, "POST", f"/rest/api/2/issue/{quote(key)}/transitions", json=body)
    now = await _api(creds, "GET", f"/rest/api/2/issue/{quote(key)}", params={"fields": "status"})
    return {"key": key, "status": _simplify((now.get("fields") or {}).get("status")), "url": _browse(creds, key)}


@mcp.tool(annotations=ADD)
async def add_comment(issue_key: str, body: str) -> dict[str, Any]:
    """Add a comment to an issue. `body` is Jira wiki markup."""
    creds = _creds()
    key = _issue_key(issue_key)
    if not body.strip():
        raise ToolError("The comment is empty.")
    comment = await _api(creds, "POST", f"/rest/api/2/issue/{quote(key)}/comment", json={"body": body})
    cid = comment.get("id")
    return {"key": key, "comment_id": cid, "url": f"{_browse(creds, key)}?focusedCommentId={cid}"}


@mcp.tool(annotations=READ)
async def get_comments(issue_key: str, max_results: int = 20) -> dict[str, Any]:
    """Read the most recent comments on an issue, oldest first."""
    creds = _creds()
    key = _issue_key(issue_key)
    return {"key": key, "comments": await _comments(creds, key, max(1, min(int(max_results), 100)))}


@mcp.tool(annotations=ADD)
async def log_work(
    issue_key: str,
    time_spent: str,
    comment: str | None = None,
    started: str | None = None,
    remaining_estimate: str | None = None,
) -> dict[str, Any]:
    """Log time on an issue.
    - time_spent: like "2h", "30m", "1d 4h" or "1.5h".
    - started: when the work started, ISO format like "2026-12-08T10:00"; defaults to now, in local time.
    - remaining_estimate: set the remaining estimate to this (e.g. "0m"); otherwise Jira reduces it automatically."""
    creds = _creds()
    key = _issue_key(issue_key)
    if not DURATION.match(time_spent or ""):
        raise ToolError("time_spent must look like 2h, 30m, 1d 4h or 1.5h.")
    if remaining_estimate and not DURATION.match(remaining_estimate):
        raise ToolError("remaining_estimate must look like 0m, 2h or 1d 4h.")
    try:
        when = datetime.fromisoformat(started.strip().replace("Z", "+00:00")) if started else datetime.now()
    except ValueError as e:
        raise ToolError("started must be an ISO date and time, like 2026-12-08T10:00.") from e
    if when.tzinfo is None:
        when = when.astimezone()
    body: dict[str, Any] = {"timeSpent": time_spent.strip(), "started": when.strftime("%Y-%m-%dT%H:%M:%S.000%z")}
    if comment:
        body["comment"] = comment
    params = (
        {"adjustEstimate": "new", "newEstimate": remaining_estimate.strip()}
        if remaining_estimate
        else {"adjustEstimate": "auto"}
    )
    worklog = await _api(creds, "POST", f"/rest/api/2/issue/{quote(key)}/worklog", params=params, json=body)
    return {
        "key": key,
        "worklog_id": worklog.get("id"),
        "time_spent": worklog.get("timeSpent"),
        "started": worklog.get("started"),
    }


@mcp.tool(annotations=CHANGE)
async def assign_issue(issue_key: str, assignee: str) -> dict[str, Any]:
    """Assign an issue. `assignee` is "me", a person's name or email, an accountId, or "unassigned"."""
    creds = _creds()
    key = _issue_key(issue_key)
    account_id = await _account_id(creds, assignee)
    await _api(creds, "PUT", f"/rest/api/2/issue/{quote(key)}/assignee", json={"accountId": account_id})
    now = await _api(creds, "GET", f"/rest/api/2/issue/{quote(key)}", params={"fields": "assignee"})
    return {"key": key, "assignee": _simplify((now.get("fields") or {}).get("assignee")), "url": _browse(creds, key)}


@mcp.tool(annotations=READ)
async def find_users(query: str, max_results: int = 10) -> dict[str, Any]:
    """Find Jira users by name or email, to get their accountId."""
    creds = _creds()
    users = await _api(
        creds,
        "GET",
        "/rest/api/2/user/search",
        params={"query": query, "maxResults": max(1, min(int(max_results), 50))},
    )
    return {
        "users": [
            {
                "account_id": u.get("accountId"),
                "name": u.get("displayName"),
                "email": u.get("emailAddress"),
                "active": u.get("active"),
            }
            for u in users or []
            if u.get("accountType", "atlassian") == "atlassian"
        ]
    }


@mcp.tool(annotations=ADD)
async def link_issues(issue_key: str, link_type: str, other_issue_key: str) -> dict[str, Any]:
    """Link two issues so that "<issue_key> <link_type> <other_issue_key>" is true, for example
    ("LMS-1", "blocks", "LMS-2") or ("LMS-1", "is blocked by", "LMS-2") or ("LMS-1", "relates to", "LMS-2").
    `link_type` can be a link type name (Blocks, Relates, Duplicate, ...) or its wording either way round.
    Returns the link as Jira shows it on issue_key."""
    creds = _creds()
    key, other = _issue_key(issue_key), _issue_key(other_issue_key)
    if key == other:
        raise ToolError("An issue can't be linked to itself.")
    types = (await _api(creds, "GET", "/rest/api/2/issueLinkType")).get("issueLinkTypes", [])
    want = link_type.strip().lower()
    chosen = next((t for t in types if want in ((t.get("name") or "").lower(), (t.get("outward") or "").lower())), None)
    intended = chosen.get("outward") if chosen else None
    if chosen is None:
        chosen = next((t for t in types if (t.get("inward") or "").lower() == want), None)
        intended = chosen.get("inward") if chosen else None
    if chosen is None:
        options = "; ".join(f"{t.get('name')} ({t.get('outward')} / {t.get('inward')})" for t in types)
        raise ToolError(f"Unknown link type {link_type!r}. Available: {options}.")

    async def links_on_issue() -> list[dict[str, Any]]:
        issue = await _api(creds, "GET", f"/rest/api/2/issue/{quote(key)}", params={"fields": "issuelinks"})
        return [r for r in _relations(issue.get("fields") or {}) if r["key"] == other and r["type"] == chosen["name"]]

    def wanted(r: dict[str, Any]) -> bool:
        return (r["relation"] or "").lower() == (intended or "").lower()

    before = await links_on_issue()
    if any(wanted(r) for r in before):
        return {"link": f"{key} {intended} {other}", "already_existed": True, "url": _browse(creds, key)}

    async def create(inward: str, outward: str) -> list[dict[str, Any]]:
        await _api(
            creds,
            "POST",
            "/rest/api/2/issueLink",
            json={"type": {"name": chosen["name"]}, "inwardIssue": {"key": inward}, "outwardIssue": {"key": outward}},
        )
        known = {r["id"] for r in before}
        return [r for r in await links_on_issue() if r["id"] not in known]

    # Jira's naming of inward/outward in this request is easy to get backwards, so check the result and
    # flip it if it came out the wrong way round.
    new = await create(key, other)
    if new and not wanted(new[0]):
        await _api(creds, "DELETE", f"/rest/api/2/issueLink/{quote(str(new[0]['id']))}")
        new = await create(other, key)
    relation = new[0]["relation"] if new else intended
    return {"link": f"{key} {relation} {other}", "url": _browse(creds, key)}


@mcp.tool(annotations=ADD)
async def add_attachment(issue_key: str, file_path: str) -> dict[str, Any]:
    """Attach a local file (screenshot, log, report) to an issue. For safety, files in hidden folders
    (like ~/.ssh) and key or certificate files can't be attached. Maximum 50 MB."""
    creds = _creds()
    key = _issue_key(issue_key)
    try:
        path = Path(file_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as e:
        raise ToolError(f"File not found: {file_path}") from e
    if not path.is_file():
        raise ToolError(f"Not a file: {path}")
    name = path.name.lower()
    if (
        any(part.startswith(".") for part in path.parts[1:])
        or path.suffix.lower() in SECRET_SUFFIXES
        or name.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
    ):
        raise ToolError(
            "For safety, files in hidden folders and key or certificate files can't be attached. "
            "Copy the file to a normal folder first if you really mean to share it."
        )
    size = path.stat().st_size
    if size > MAX_ATTACHMENT:
        raise ToolError(f"{path.name} is {size // (1024 * 1024)} MB; the limit here is 50 MB.")
    result = await _api(
        creds,
        "POST",
        f"/rest/api/2/issue/{quote(key)}/attachments",
        files={"file": (path.name, path.read_bytes())},
        headers={"X-Atlassian-Token": "no-check"},
    )
    return {
        "key": key,
        "attached": [{"id": a.get("id"), "filename": a.get("filename"), "size": a.get("size")} for a in result or []],
        "url": _browse(creds, key),
    }


@mcp.tool(annotations=READ)
async def list_projects(query: str | None = None, max_results: int = 50) -> dict[str, Any]:
    """List Jira projects you can see, optionally filtered by name or key."""
    creds = _creds()
    params: dict[str, Any] = {"maxResults": max(1, min(int(max_results), 100))}
    if query:
        params["query"] = query
    data = await _api(creds, "GET", "/rest/api/2/project/search", params=params)
    return {
        "projects": [
            {"key": p.get("key"), "name": p.get("name"), "type": p.get("projectTypeKey")}
            for p in data.get("values", [])
        ]
    }


@mcp.tool(annotations=READ)
async def get_create_fields(project_key: str, issue_type: str | None = None) -> dict[str, Any]:
    """Without issue_type: list the issue types you can create in a project. With issue_type: list the fields
    that type takes when creating an issue, required ones first, with field ids and allowed values."""
    creds = _creds()
    project = _project_key(project_key)
    base = f"/rest/api/2/issue/createmeta/{quote(project)}/issuetypes"
    types_data = await _api(creds, "GET", base, params={"maxResults": 100})
    types = types_data.get("issueTypes") or types_data.get("values") or []
    if not issue_type:
        return {
            "project": project,
            "issue_types": [{"id": t.get("id"), "name": t.get("name"), "subtask": t.get("subtask")} for t in types],
        }
    want = issue_type.strip().lower()
    chosen = next((t for t in types if str(t.get("id")) == want or (t.get("name") or "").lower() == want), None)
    if chosen is None:
        raise ToolError(f"{project} has no issue type {issue_type!r}. Available: {[t.get('name') for t in types]}.")
    fields_data = await _api(creds, "GET", f"{base}/{quote(str(chosen['id']))}", params={"maxResults": 200})
    out = []
    for field in fields_data.get("fields") or fields_data.get("values") or []:
        entry: dict[str, Any] = {
            "id": field.get("fieldId") or field.get("key"),
            "name": field.get("name"),
            "required": bool(field.get("required")),
            "type": (field.get("schema") or {}).get("type"),
        }
        if field.get("allowedValues"):
            entry["allowed_values"] = [_simplify(v) for v in field["allowedValues"][:50]]
        out.append(entry)
    out.sort(key=lambda e: (not e["required"], e["name"] or ""))
    return {"project": project, "issue_type": chosen.get("name"), "fields": out}


@mcp.tool(annotations=READ)
async def find_fields(query: str) -> dict[str, Any]:
    """Find Jira field ids by name, e.g. "start date", "sprint", "story points". Use the id in `fields`."""
    creds = _creds()
    want = query.strip().lower()
    fields = await _api(creds, "GET", "/rest/api/2/field")
    return {
        "fields": [
            {
                "id": f.get("id"),
                "name": f.get("name"),
                "custom": f.get("custom"),
                "type": (f.get("schema") or {}).get("type"),
            }
            for f in fields or []
            if want in (f.get("name") or "").lower() or want == (f.get("id") or "").lower()
        ]
    }


@mcp.tool(annotations=CHANGE)
async def api_request(
    method: Literal["GET", "POST", "PUT"],
    path: str,
    query: dict[str, Any] | None = None,
    body: Any = None,
) -> dict[str, Any]:
    """Call any Jira Cloud REST endpoint the other tools don't cover, as the connected user. `path` starts with
    /rest/, e.g. /rest/api/2/issue/LMS-1/watchers or /rest/agile/1.0/board?projectKeyOrId=LMS (boards and
    sprints). Rich text in API v2 is Jira wiki markup. DELETE is not allowed; delete things in Jira itself."""
    creds = _creds()
    path = (path or "").strip()
    if (
        not path.startswith("/rest/")
        or "://" in path
        or ".." in path
        or "\\" in path
        or "#" in path
        or any(c.isspace() for c in path)
    ):
        raise ToolError("path must be a Jira REST path that starts with /rest/, like /rest/api/2/myself.")
    return {"result": await _api(creds, method, path, params=query, json=body)}


# --- command line ------------------------------------------------------------

HELP_EPILOG = """commands:
  setup    open the setup page to connect Jira or replace your token
  status   show which Jira account is connected and test it
  logout   remove your saved Jira token from this computer
  serve    run the MCP server over stdio (what Claude runs; the default)
"""


def _where(creds: Credentials) -> str:
    if creds.source == "environment":
        return "environment variables"
    if creds.source == "file":
        return str(config.config_dir() / "config.json")
    return config.keychain_name() or "the system keychain"


def _cmd_setup() -> int:
    server = SetupServer().start()
    print("Opening the Jira setup page in your browser. If it doesn't open, paste this link into your browser:")
    print(f"  {server.url}")
    print("The link works for 15 minutes. Press Ctrl+C to cancel.")
    open_browser(server.url)
    try:
        saved = server.wait()
    except KeyboardInterrupt:
        server.stop()
        print("\nCancelled. Nothing was saved.")
        return 1
    if not saved:
        print("The setup page expired before anything was saved. Run `jira-as-me-mcp setup` again.")
        return 1
    r = server.result
    print(f"Connected as {r['name']} ({r['email']}) on {r['site']}. Token saved in {r['where']}.")
    return 0


def _cmd_status() -> int:
    try:
        creds = config.load()
    except config.ConfigError as e:
        print(e)
        return 1
    if creds is None:
        print("Jira isn't connected yet. Run `jira-as-me-mcp setup`.")
        return 1
    print(f"Site:   {creds.site}")
    print(f"Email:  {creds.email}")
    print(f"Token:  stored in {_where(creds)}")
    try:
        _, me = verify(creds.site, creds.email, creds.token)
    except JiraError as e:
        print(f"Connection test failed: {e}")
        return 1
    print(f"Connection OK: Jira knows you as {me.get('displayName')}.")
    return 0


def _cmd_logout() -> int:
    if config.clear():
        print("Removed your saved Jira credentials from this computer.")
    else:
        print("No saved Jira credentials were found.")
    print(f"To revoke the token itself, delete it at {TOKEN_PAGE}")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="jira-as-me-mcp",
        description="Jira MCP server that works as you, with your own Atlassian API token.",
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"jira-as-me-mcp {__version__}")
    parser.add_argument("command", nargs="?", choices=["serve", "setup", "status", "logout"], help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.command == "setup":
        sys.exit(_cmd_setup())
    if args.command == "status":
        sys.exit(_cmd_status())
    if args.command == "logout":
        sys.exit(_cmd_logout())
    if args.command is None and sys.stdin.isatty():
        parser.print_help(sys.stderr)
        print("\nStarting the MCP server on stdio. This is what Claude runs; press Ctrl+C to stop.", file=sys.stderr)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    mcp.run()


if __name__ == "__main__":
    main()
