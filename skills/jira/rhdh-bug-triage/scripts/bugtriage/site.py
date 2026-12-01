"""Resolve the Jira site used for generated links and delivery.

Production is the default. Set ``RHDH_JIRA_SITE`` (or ``JIRA_SITE``) to a
staging host such as ``stage-redhat.atlassian.net`` and every browse link and
delivery call in this run targets that tenant.
"""

from __future__ import annotations

import os

DEFAULT_SITE = "redhat.atlassian.net"


def jira_site() -> str:
    """Return the configured host name, without a scheme or trailing slash."""
    value = (
        (os.environ.get("RHDH_JIRA_SITE") or os.environ.get("JIRA_SITE") or DEFAULT_SITE)
        .strip()
        .rstrip("/")
    )
    for prefix in ("https://", "http://"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
    return value.split("/", 1)[0] or DEFAULT_SITE


def browse_url() -> str:
    """Return the browse prefix for the configured site, with a trailing slash."""
    return f"https://{jira_site()}/browse/"
