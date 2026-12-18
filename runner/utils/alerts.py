"""Alert lines for failed runs, used by the cloud failure notifications.

On cloud VMs, everything the runner prints goes to Cloud Logging, where a
campaign's alert policy (see `infrastructure/main.tf`) emails its recipients
whenever a line contains `ALERT_MARKER` and the campaign's run ID. If the
campaign notifies Discord, the VM's startup script also sets
`DISCORD_WEBHOOK_URL` (and optionally `DISCORD_THREAD_ID`). An alert is then also
posted to that webhook. Locally, the line is just part of the output.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any

DISCORD_WEBHOOK_ENV = "DISCORD_WEBHOOK_URL"
DISCORD_THREAD_ENV = "DISCORD_THREAD_ID"

# Discord rejects messages of more than 2000 characters
_DISCORD_MAX_LENGTH = 2000

ALERT_MARKER = "BENCHMARK_ALERT"

# Solver run statuses that trigger an alert: a timeout is an expected outcome,
# but an error or running out of memory usually means a bug or a misconfigured
# run worth looking into.
ALERT_STATUSES = {"ER", "OOM"}


def print_alert(status: str, **details: Any) -> None:
    """Print one alert line, e.g. `BENCHMARK_ALERT status=ER problem=... ...`.

    Parameters
    ----------
    status : str
        The failed run's status, e.g. ``"ER"`` or ``"OOM"``.
    **details : Any
        Context to include as ``key=value`` pairs, e.g. the problem, solver
        configuration, run ID and hostname.
    """
    fields = " ".join(f"{key}={value}" for key, value in details.items())
    line = f"{ALERT_MARKER} status={status} {fields}".rstrip()
    print(line, flush=True)
    post_to_discord(line)


def post_to_discord(message: str) -> bool:
    """Post a message to the Discord webhook in the environment, if there is one.

    Parameters
    ----------
    message : str
        The text to post, cut to Discord's limit of 2000 characters.

    Returns
    -------
    bool
        Whether the message was posted. ``False`` if no webhook is set or the
        request failed.

    Notes
    -----
    Failures are reported without the webhook URL, which is a secret, and never
    raised: a Discord outage must not stop the benchmarks. Discord refuses
    Python's default user agent, and the mentions of the message are disabled.
    """
    url = os.environ.get(DISCORD_WEBHOOK_ENV, "").strip()
    if not url:
        return False
    thread_id = os.environ.get(DISCORD_THREAD_ENV, "").strip()
    if thread_id:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(
            {"thread_id": thread_id}
        )
    payload = {
        "content": message[:_DISCORD_MAX_LENGTH],
        "allowed_mentions": {"parse": []},
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "open-energy-benchmark-runner",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10):
            return True
    except Exception as e:
        print(f"Could not post the alert to Discord: {type(e).__name__}", flush=True)
        return False
