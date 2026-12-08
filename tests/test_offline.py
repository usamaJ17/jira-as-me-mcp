"""Offline tests: the setup page's security checks, credential storage, and the MCP tool surface.

Nothing here talks to Jira or touches the real keychain.
"""

import asyncio
import os
import stat
import urllib.error
import urllib.parse
import urllib.request

import pytest

from jira_as_me_mcp import config, server, setup_page


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("JIRA_AS_ME_MCP_CONFIG_DIR", str(tmp_path / "cfg"))
    for var in ("JIRA_API_TOKEN", "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_BASE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "keychain_name", lambda: None)  # never write to the real keychain
    monkeypatch.setattr(setup_page, "open_browser", lambda url: False)
    monkeypatch.setattr(server, "open_browser", lambda url: False)
    monkeypatch.setattr(
        setup_page, "verify", lambda site, email, token: (site, {"accountId": "abc", "displayName": "Test User"})
    )


def request(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def post(setup, fields, headers=None):
    body = urllib.parse.urlencode(fields).encode()
    h = {"Content-Type": "application/x-www-form-urlencoded", "Origin": setup.origin, **(headers or {})}
    return request(f"{setup.origin}/save", body, h)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("acme", "https://acme.atlassian.net"),
        ("acme.atlassian.net", "https://acme.atlassian.net"),
        ("https://ACME.atlassian.net/jira/browse/PROJ-1", "https://acme.atlassian.net"),
        ("https://jira.example.com:8443/", "https://jira.example.com:8443"),
    ],
)
def test_normalize_site(raw, expected):
    assert config.normalize_site(raw) == expected


@pytest.mark.parametrize(
    "raw", ["", "http://acme.atlassian.net", "https://user:pw@acme.atlassian.net", "https://localhost"]
)
def test_normalize_site_rejects(raw):
    with pytest.raises(ValueError):
        config.normalize_site(raw)


def test_page_requires_key_and_host():
    setup = setup_page.SetupServer().start()
    try:
        assert request(f"{setup.origin}/")[0] == 403
        assert request(f"{setup.origin}/?k=wrong")[0] == 403
        assert request(setup.url, headers={"Host": f"evil.example:{setup.port}"})[0] == 403
        status, headers, body = request(setup.url)
        assert status == 200
        assert "script-src" not in headers["Content-Security-Policy"]  # default-src 'none' blocks all scripts
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"
        assert headers["Referrer-Policy"] == "same-origin"
        assert "Create API token" in body and 'type="password"' in body
    finally:
        setup.stop()


def test_post_rejects_cross_site_and_bad_key():
    setup = setup_page.SetupServer().start()
    try:
        good = {"k": setup.key, "site": "acme", "email": "a@b.co", "token": "tok"}
        assert post(setup, good, {"Origin": "https://evil.example"})[0] == 403
        assert post(setup, {**good, "k": "nope"})[0] == 403
        assert not setup.saved.is_set()
    finally:
        setup.stop()


def test_post_validation_never_echoes_token():
    setup = setup_page.SetupServer().start()
    try:
        status, _, body = post(
            setup, {"k": setup.key, "site": "http://acme.atlassian.net", "email": "a@b.co", "token": "SECRET123"}
        )
        assert status == 400 and "https://" in body and "SECRET123" not in body
        status, _, body = post(setup, {"k": setup.key, "site": "acme", "email": "not-an-email", "token": "SECRET123"})
        assert status == 400 and "SECRET123" not in body
    finally:
        setup.stop()


def test_successful_setup_saves_privately_and_closes():
    setup = setup_page.SetupServer().start()
    status, _, body = post(setup, {"k": setup.key, "site": "acme", "email": "a@b.co", "token": "SECRET123"})
    assert status == 200 and "Connected as" in body and "SECRET123" not in body
    assert setup.wait() is True
    creds = config.load()
    assert (creds.site, creds.email, creds.token, creds.source) == (
        "https://acme.atlassian.net",
        "a@b.co",
        "SECRET123",
        "file",
    )
    assert "SECRET123" not in repr(creds)
    path = config.config_dir() / "config.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    # One-time: the page shuts down, and the same key can't overwrite the saved credentials.
    try:
        post(setup, {"k": setup.key, "site": "evil", "email": "x@y.co", "token": "OTHER"})
    except OSError:
        pass
    assert config.load().token == "SECRET123"


def test_env_credentials_take_precedence(monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "envtok")
    monkeypatch.setenv("JIRA_BASE_URL", "acme")
    monkeypatch.setenv("JIRA_EMAIL", "a@b.co")
    creds = config.load()
    assert (creds.site, creds.token, creds.source) == ("https://acme.atlassian.net", "envtok", "environment")


def test_tools_listed_and_unconfigured_message():
    async def run():
        from mcp import Client

        async with Client(server.mcp) as client:
            tools = {t.name for t in (await client.list_tools()).tools}
            result = await client.call_tool("whoami", {})
            return tools, result

    tools, result = asyncio.run(run())
    assert {
        "setup",
        "whoami",
        "search_issues",
        "get_issue",
        "create_issue",
        "update_issue",
        "transition_issue",
        "add_comment",
        "log_work",
        "assign_issue",
        "link_issues",
        "add_attachment",
        "api_request",
    } <= tools
    assert result.is_error and "isn't connected" in result.content[0].text


def test_api_request_rejects_foreign_paths(monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "envtok")
    monkeypatch.setenv("JIRA_BASE_URL", "acme")
    monkeypatch.setenv("JIRA_EMAIL", "a@b.co")

    async def run(path, method="GET"):
        from mcp import Client

        async with Client(server.mcp) as client:
            return await client.call_tool("api_request", {"method": method, "path": path})

    for path in ["https://evil.example/rest/api/2/myself", "//evil.example/rest", "/rest/../secure", "/wiki/x"]:
        result = asyncio.run(run(path))
        assert result.is_error and "must be a Jira REST path" in result.content[0].text
    assert asyncio.run(run("/rest/api/2/issue/X-1", "DELETE")).is_error


def test_attachment_blocks_secret_files(tmp_path, monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "envtok")
    monkeypatch.setenv("JIRA_BASE_URL", "acme")
    monkeypatch.setenv("JIRA_EMAIL", "a@b.co")
    hidden = tmp_path / ".ssh"
    hidden.mkdir()
    (hidden / "notes.txt").write_text("x")
    (tmp_path / "server.pem").write_text("x")

    async def run(path):
        from mcp import Client

        async with Client(server.mcp) as client:
            return await client.call_tool("add_attachment", {"issue_key": "LMS-1", "file_path": str(path)})

    for path in [hidden / "notes.txt", tmp_path / "server.pem"]:
        result = asyncio.run(run(path))
        assert result.is_error and "For safety" in result.content[0].text
