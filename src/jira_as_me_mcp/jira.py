"""Thin Jira Cloud REST client (API v2, so rich text is plain Jira wiki markup)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from . import __version__
from .config import Credentials

USER_AGENT = f"jira-as-me-mcp/{__version__}"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
GATEWAY = "https://api.atlassian.com/ex/jira"
RETRY_STATUSES = {429, 502, 503, 504}

_HINTS = {
    401: " Atlassian rejected your API token (wrong, expired or revoked). Use the `setup` tool to enter a new one.",
    403: " Your Jira account doesn't have permission to do this.",
    404: " It doesn't exist, or your Jira account can't see it.",
}


class JiraError(Exception):
    """A Jira request failed. The message is safe to show to the user and never contains the token."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def describe_error(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        body = None
    messages: list[str] = []
    if isinstance(body, dict):
        messages += [str(m) for m in body.get("errorMessages") or []]
        errors = body.get("errors")
        if isinstance(errors, dict):
            messages += [f"{field}: {msg}" for field, msg in errors.items()]
        if body.get("message"):
            messages.append(str(body["message"]))
    detail = "; ".join(messages) or response.reason_phrase or "no details"
    return f"Jira returned HTTP {response.status_code}: {detail}.{_HINTS.get(response.status_code, '')}"


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    try:
        return min(max(float(response.headers.get("Retry-After", "")), 0.5), 30.0)
    except ValueError:
        return min(2.0**attempt, 30.0)


class Jira:
    def __init__(self) -> None:
        self._http: httpx.AsyncClient | None = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            # Redirects are never followed, so the token can't be forwarded to another host.
            self._http = httpx.AsyncClient(
                timeout=TIMEOUT,
                follow_redirects=False,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
        return self._http

    async def request(
        self,
        creds: Credentials,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        url = creds.api_base + path
        response: httpx.Response | None = None
        for attempt in range(4):
            try:
                response = await self._client().request(
                    method,
                    url,
                    params=params,
                    json=json,
                    files=files,
                    headers=headers,
                    auth=(creds.email, creds.token),
                )
            except httpx.TimeoutException as e:
                raise JiraError(f"Jira at {creds.site} didn't respond in time. Try again.") from e
            except httpx.HTTPError as e:
                raise JiraError(f"Couldn't reach Jira at {creds.site} ({type(e).__name__}).") from e
            if response.status_code in RETRY_STATUSES and attempt < 3:
                await asyncio.sleep(_retry_delay(response, attempt))
                continue
            break
        assert response is not None
        if response.is_redirect:
            raise JiraError(
                f"Jira answered with a redirect to {response.headers.get('Location', 'another address')}. "
                "Check the site URL in setup.",
                response.status_code,
            )
        if not response.is_success:
            raise JiraError(describe_error(response), response.status_code)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as e:
            raise JiraError(f"Jira sent a response that isn't JSON (HTTP {response.status_code}).") from e


def verify(site: str, email: str, token: str) -> tuple[str, dict]:
    """Check credentials against Jira. Returns (api_base, the /myself profile).

    Plain API tokens work against the site itself. Tokens created "with scopes"
    only work through Atlassian's API gateway, so on a 401 we look up the site's
    cloud ID and try the gateway before giving up.
    """
    with httpx.Client(
        timeout=TIMEOUT, follow_redirects=False, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    ) as http:

        def myself(api_base: str) -> httpx.Response:
            return http.get(f"{api_base}/rest/api/2/myself", auth=(email, token))

        try:
            response = myself(site)
        except httpx.HTTPError as e:
            raise JiraError(f"Couldn't reach {site}. Check the site address. ({type(e).__name__})") from e

        api_base = site
        if response.status_code == 401:
            try:
                info = http.get(f"{site}/_edge/tenant_info")
                cloud_id = info.json().get("cloudId") if info.is_success else None
                if cloud_id:
                    gateway_response = myself(f"{GATEWAY}/{cloud_id}")
                    if gateway_response.is_success:
                        response, api_base = gateway_response, f"{GATEWAY}/{cloud_id}"
            except (httpx.HTTPError, ValueError):
                pass

        if response.status_code == 401:
            raise JiraError(
                "Atlassian didn't accept that email and token. Check the email is the one you log in to Jira with, "
                "and that you copied the whole token.",
                401,
            )
        if response.is_redirect or not response.is_success:
            raise JiraError(
                f"{site} answered HTTP {response.status_code}. Check this is your Jira site address.",
                response.status_code,
            )
        try:
            profile = response.json()
        except ValueError:
            profile = None
        if not isinstance(profile, dict) or "accountId" not in profile:
            raise JiraError(f"{site} doesn't look like a Jira Cloud site.")
        return api_base, profile
