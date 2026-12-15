"""Pure pod-table view logic: filtering, problem/completed classification, sorting.

Everything here is a plain function over :class:`~kutop.model.Pod` lists and
explicit settings: no Textual, no app state. ``TopApp`` delegates to it, which
keeps the logic unit-testable without mounting an app and lets it run anywhere
(including off the UI thread).
"""

from __future__ import annotations

import re
from typing import Callable, Iterable, Optional, Tuple

from ..model import Pod
from ..regexsafe import REGEX_MAX_LEN, looks_like_regex, safe_compile

NameMatcher = Callable[[str], bool]

# The regex filter only ever sees this much of a pod name (bounded match cost).
_MATCH_NAME_MAX = 256


def safe_name_regex(term: str, max_len: int = REGEX_MAX_LEN):
    """Compiled case-insensitive regex for ``term``, or ``None`` for substring.

    ``None`` for a plain term, an invalid pattern, an over-long term, or a
    catastrophic-backtracking shape, so the matcher can never raise or hang.
    """
    if not looks_like_regex(term):
        return None
    return safe_compile(term, re.IGNORECASE, max_len=max_len)


def make_name_matcher(term: str) -> Tuple[NameMatcher, bool]:
    """Return ``(matcher, is_regex)`` for a search term.

    A safe regex is matched with ``re.search`` on a length-bounded name; any
    other term falls back to a case-insensitive substring test.
    """
    rx = safe_name_regex(term)
    if rx is not None:
        return (lambda name: bool(rx.search(name[:_MATCH_NAME_MAX]))), True
    sub = term.lower()
    return (lambda name: sub in name.lower()), False


def is_problem(pod: Pod) -> bool:
    """Not cleanly Running/Succeeded, or has restarts / OOMKilled / CrashLoop."""
    if pod.oomkilled or pod.crashloop or pod.restarts > 0:
        return True
    if pod.phase not in ("Running", "Succeeded"):
        return True
    if pod.phase == "Running" and not pod.fully_ready:
        return True
    return False


def is_completed(pod: Pod) -> bool:
    """Finished/dead pods that ``hide_completed`` removes: completed jobs,
    evicted/failed pods, and pods being deleted (Terminating)."""
    return pod.terminating or pod.phase in ("Succeeded", "Completed", "Failed")


def visible_pods(
    pods: Iterable[Pod],
    *,
    matcher: Optional[NameMatcher] = None,
    namespaces: Iterable[str] = (),
    hide_completed: bool = False,
    only_problems: bool = False,
) -> "list[Pod]":
    """Apply the namespace scope, name matcher and hide/only toggles."""
    scope = set(namespaces)
    out = []
    for pd in pods:
        if scope and pd.namespace not in scope:
            continue
        if matcher is not None and not matcher(pd.name):
            continue
        if hide_completed and is_completed(pd):
            continue
        if only_problems and not is_problem(pd):
            continue
        out.append(pd)
    return out


# sort_key -> value getter. Unknown keys (and "priority") use the profile weight.
_SORT_GETTERS: "dict[str, Callable[[Pod], object]]" = {
    "cpu": lambda p: p.cpu_mcpu,
    "mem": lambda p: p.mem_mi,
    "cpu_pct": lambda p: p.cpu_pct,
    "mem_pct": lambda p: p.mem_pct,
    "restarts": lambda p: p.restarts,
    "phase": lambda p: p.phase,
    "node": lambda p: p.node,
    "namespace": lambda p: p.namespace,
    "name": lambda p: p.name,
    # larger age = older; unknown ages sort as 0 (newest)
    "age": lambda p: p.age_secs or 0,
    # unknown storage (None) sorts below a known 0
    "storage": lambda p: p.storage_used_mi if p.storage_used_mi is not None else -1,
    "owner": lambda p: p.owner_kind,
}


def sort_value(pod: Pod, key: str, weight_for: Callable[[str], int]) -> tuple:
    """Comparable key for ``key``; a 1-tuple so callers can append a tiebreak."""
    getter = _SORT_GETTERS.get(key)
    if getter is None:
        return (weight_for(pod.name),)
    return (getter(pod),)


def sort_pods(
    pods: Iterable[Pod], key: str, desc: bool, weight_for: Callable[[str], int]
) -> "list[Pod]":
    """Sort by ``key`` with the pod name as a stable tiebreak; ``desc`` reverses.

    For the profile "priority" sort the natural (ascending weight) order is the
    intended default, so ``desc`` simply reverses whatever it produces.
    """
    getter = _SORT_GETTERS.get(key)
    if getter is None:
        ordered = sorted(pods, key=lambda pd: ((weight_for(pd.name),), pd.name))
    else:
        ordered = sorted(pods, key=lambda pd: ((getter(pd),), pd.name))
    if desc:
        ordered.reverse()
    return ordered
