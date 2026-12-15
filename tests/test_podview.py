"""Pure pod-view functions: no Textual app needed."""

from __future__ import annotations

from kutop.model import Pod
from kutop.render import podview


def _pod(name: str, **kw) -> Pod:
    kw.setdefault("namespace", "default")
    kw.setdefault("phase", "Running")
    kw.setdefault("ready", "1/1")
    return Pod(name=name, **kw)


def test_fully_ready() -> None:
    assert _pod("a", ready="2/2").fully_ready
    assert not _pod("a", ready="1/2").fully_ready
    assert not _pod("a", ready="0/0").fully_ready
    assert not _pod("a", ready="").fully_ready


def test_is_problem_and_is_completed() -> None:
    assert not podview.is_problem(_pod("ok"))
    assert podview.is_problem(_pod("r", restarts=1))
    assert podview.is_problem(_pod("nr", ready="0/1"))
    assert podview.is_problem(_pod("p", phase="Pending", ready="0/1"))
    assert not podview.is_problem(_pod("done", phase="Succeeded", ready="0/1"))
    assert podview.is_completed(_pod("done", phase="Succeeded"))
    assert podview.is_completed(_pod("bye", terminating=True))
    assert not podview.is_completed(_pod("ok"))


def test_name_matcher_regex_and_substring() -> None:
    rx, is_rx = podview.make_name_matcher("web-[0-9]+")
    assert is_rx and rx("WEB-12") and not rx("web-x")
    sub, is_rx = podview.make_name_matcher("Web")
    assert not is_rx and sub("my-web-1")
    unsafe, is_rx = podview.make_name_matcher("(a+)+b")  # catastrophic -> substring
    assert not is_rx and not unsafe("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")


def test_visible_pods_applies_every_filter() -> None:
    pods = [
        _pod("web-0"), _pod("web-1", namespace="other"),
        _pod("web-2", phase="Succeeded"), _pod("api-0", restarts=3),
    ]
    names = lambda ps: [p.name for p in ps]  # noqa: E731
    assert names(podview.visible_pods(pods, namespaces=["default"])) == \
        ["web-0", "web-2", "api-0"]
    assert names(podview.visible_pods(
        pods, namespaces=["default"], hide_completed=True)) == ["web-0", "api-0"]
    assert names(podview.visible_pods(pods, only_problems=True)) == ["api-0"]
    m, _ = podview.make_name_matcher("web")
    assert names(podview.visible_pods(pods, matcher=m, hide_completed=True)) == \
        ["web-0", "web-1"]


def test_sort_pods_by_key_with_name_tiebreak_and_priority_default() -> None:
    pods = [_pod("b", cpu_mcpu=10), _pod("a", cpu_mcpu=10), _pod("c", cpu_mcpu=50)]
    weight = {"a": 3, "b": 1, "c": 2}.get
    assert [p.name for p in podview.sort_pods(pods, "cpu", False, weight)] == \
        ["a", "b", "c"]
    assert [p.name for p in podview.sort_pods(pods, "cpu", True, weight)] == \
        ["c", "b", "a"]
    assert [p.name for p in podview.sort_pods(pods, "priority", False, weight)] == \
        ["b", "c", "a"]
    unknown = _pod("u", storage_used_mi=None)
    zero = _pod("z", storage_used_mi=0)
    assert podview.sort_value(unknown, "storage", weight) < \
        podview.sort_value(zero, "storage", weight)
