"""The one place that builds a kubectl argv.

Every kubectl invocation (refresh fetches, the metrics preflight, the pod
action modals and runners) goes through :func:`kubectl_argv`, so the
``--context`` plumbing is identical everywhere. Import-light on purpose: no
textual, no rich.
"""

from __future__ import annotations

from typing import Optional


def kubectl_argv(context: Optional[str], *args: str) -> "list[str]":
    """``["kubectl", ("--context", context)?, *args]``."""
    cmd = ["kubectl"]
    if context:
        cmd += ["--context", context]
    cmd.extend(args)
    return cmd
