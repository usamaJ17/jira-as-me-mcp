"""Jira MCP server that acts as you, with your own Atlassian API token."""

try:
    from ._version import version as __version__
except ImportError:  # running from a source checkout that was never built
    __version__ = "0.0.0.dev0"
