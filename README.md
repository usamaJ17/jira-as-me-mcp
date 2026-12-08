# jira-as-me-mcp

[![PyPI version](https://img.shields.io/pypi/v/jira-as-me-mcp.svg)](https://pypi.org/project/jira-as-me-mcp/)
[![Python versions](https://img.shields.io/pypi/pyversions/jira-as-me-mcp.svg)](https://pypi.org/project/jira-as-me-mcp/)
[![CI](https://github.com/usamaJ17/jira-as-me-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/usamaJ17/jira-as-me-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

A Jira Cloud MCP server for Claude that works **as you**, with your own Atlassian API token.

When Claude uses the Atlassian connector, Jira records every change as "Claude with *your name*". This server
calls the Jira REST API with your personal token instead, so Jira shows the change as made by you, the same as
if you'd clicked it yourself.

> ⚠️ **Important: don't use this alongside the Atlassian (Rovo) MCP connector.** If both are on, Claude can pick either one
> for a Jira task, and anything done through the Atlassian connector still shows as "Claude with *your name*".
> Turn the Atlassian connector off (or remove it) before using this server.

## Set it up

You need [uv](https://docs.astral.sh/uv/getting-started/installation/).

**1. Add it to Claude Code** (once per computer):

```bash
claude mcp add jira --scope user -- uvx jira-as-me-mcp
```

To run the latest unreleased code from `main` instead:

```bash
claude mcp add jira --scope user -- uvx --from git+https://github.com/usamaJ17/jira-as-me-mcp jira-as-me-mcp
```

**2. Connect your Jira account.** Run:

```bash
uvx jira-as-me-mcp setup
```

or just ask Claude to do something in Jira; the first time, it opens the same page. Your browser shows a small
setup page that asks for:

- **Jira site**: for example `your-company.atlassian.net`
- **Atlassian email**: the one you log in to Jira with
- **API token**: the page explains how to create one at
  [id.atlassian.com → Security → API tokens](https://id.atlassian.com/manage-profile/security/api-tokens).
  Use **Create API token**, not the "with scopes" option.

Click **Test and save**. The page checks the token with Jira before saving it.

**3. Turn off the Atlassian connector.** In Claude, open Settings → Connectors and disconnect Atlassian. In
Claude Code, also check `claude mcp list` and remove any Atlassian server with `claude mcp remove <name>`.
Otherwise Claude may still use it for some Jira tasks.

### Claude Desktop (chat app)

Add this to `claude_desktop_config.json` (Settings → Developer → Edit Config), then restart Claude:

```json
{
  "mcpServers": {
    "jira": {
      "command": "/Users/YOU/.local/bin/uvx",
      "args": ["jira-as-me-mcp"]
    }
  }
}
```

Use the full path to `uvx` (`which uvx` prints it), since the app doesn't use your shell's PATH.

## What Claude can do with it

| Tool | What it does |
| --- | --- |
| `search_issues` | Find issues with JQL |
| `get_issue` | Read an issue, optionally with comments and all custom fields |
| `create_issue` | Create an issue, sub-task or issue under an epic |
| `update_issue` | Change summary, description, labels, priority, assignee, dates or any field |
| `list_transitions` / `transition_issue` | See and change status |
| `add_comment` / `get_comments` | Comment and read comments |
| `log_work` | Log time and set the remaining estimate |
| `assign_issue` / `find_users` | Assign by "me", name, email or account ID |
| `link_issues` | Link issues ("blocks", "relates to", ...) |
| `add_attachment` | Attach a local file |
| `list_projects`, `get_create_fields`, `find_fields` | Discover projects, required fields and custom field IDs |
| `api_request` | Any other Jira REST call (GET, POST or PUT), including boards and sprints |
| `whoami` | Check which account it's connected as |
| `setup` | Reopen the setup page, for example after the token expires |

Descriptions and comments use Jira wiki markup, which Claude is told about.

## Commands

```bash
uvx jira-as-me-mcp setup    # connect Jira or replace your token
uvx jira-as-me-mcp status   # show the connected account and test it
uvx jira-as-me-mcp logout   # remove your saved token from this computer
```

`uvx` caches the package. To pick up a new release, run `uvx jira-as-me-mcp@latest --version` once, or
`uv cache clean jira-as-me-mcp`.

## Security

- **Your token stays on your computer.** It's stored in the macOS Keychain, Windows Credential Manager or the
  Linux Secret Service. Only if none exists does it fall back to `~/.config/jira-as-me-mcp/config.json`, readable only
  by your user. It's never written to Claude's settings, your project, or a log, and never shown to Claude.
- **It's only sent to your Jira site, over HTTPS.** Plain `http://` sites are refused, and redirects aren't
  followed, so the token can't be forwarded somewhere else.
- **The setup page is local and one-time.** It listens only on `127.0.0.1`, on a random port. It needs a random
  key that's only in the link it opens, checks the `Host` and `Origin` headers, runs no JavaScript, and shuts
  down after saving or after 15 minutes.
- **Limits on what Claude can do.** `api_request` only reaches `/rest/...` paths on your site and can't DELETE.
  `add_attachment` refuses files in hidden folders (like `~/.ssh`) and key or certificate files.
- **Each person uses their own token.** Don't share tokens. To revoke one, delete it on the Atlassian API tokens
  page and run `jira-as-me-mcp logout`.

For CI or scripts, you can skip the setup page by setting `JIRA_BASE_URL`, `JIRA_EMAIL` and `JIRA_API_TOKEN` in
the environment. These take priority over saved credentials.

## Development

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check .
```

### Releasing

The version comes from the git tag. Pushing a `v*` tag runs CI and, if it passes, publishes to PyPI through
trusted publishing (no API token stored anywhere):

```bash
git tag v0.2.0
git push origin v0.2.0
```

## License

[MIT](LICENSE). Not affiliated with or endorsed by Atlassian. Jira is a trademark of Atlassian.
