"""Hot-path caching and search debounce in the main-table render."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest
from textual.widgets import DataTable, Input

from kutop import config as kconfig
from kutop.model import Pod, Snapshot
from kutop.render import app as appmod
from kutop.render.app import TopApp
from kutop.render.widgets import bar_gauge, shared_bar_gauge


def test_column_registry_is_built_once_and_specs_are_frozen() -> None:
    reg_a = kconfig.build_column_registry()
    reg_b = kconfig.build_column_registry()
    assert reg_a is not reg_b              # callers get their own dict ...
    assert reg_a["name"] is reg_b["name"]  # ... over the shared, built-once specs
    with pytest.raises(dataclasses.FrozenInstanceError):
        reg_a["name"].label = "changed"


def test_threshold_lookup_matches_fields() -> None:
    cfg = kconfig.Config()
    assert cfg.threshold("cpu") == (cfg.cpu_warn, cfg.cpu_crit)
    assert cfg.threshold("mem") == (cfg.mem_warn, cfg.mem_crit)
    assert cfg.threshold("pvc") == (cfg.pvc_warn, cfg.pvc_crit)
    assert cfg.threshold("unknown") == (cfg.cpu_warn, cfg.cpu_crit)


def test_bar_gauge_hands_out_independent_copies() -> None:
    a = bar_gauge(42, 75, 90)
    a.append("mutated")
    b = bar_gauge(42, 75, 90)
    assert "mutated" not in b.plain
    assert b.plain == shared_bar_gauge(42, 75, 90).plain
    assert bar_gauge(150, 75, 90).plain == bar_gauge(100, 75, 90).plain
    assert bar_gauge(None, 75, 90).plain == "·" * 10


def _snapshot(n: int) -> Snapshot:
    snap = Snapshot()
    snap.pods = [
        Pod(name=f"svc{i % 50}-{i:05d}", namespace="default", node="n1",
            phase="Running", ready="1/1")
        for i in range(n)
    ]
    return snap


def _count_renders_for_burst(n_pods: int) -> "tuple[int, int]":
    async def drive() -> "tuple[int, int]":
        app = TopApp(["default"], discover_namespaces=False, auto_refresh=False)
        renders = {"n": 0}
        async with app.run_test(size=(120, 40)) as pilot:
            app._apply_snapshot(_snapshot(n_pods))
            await pilot.pause()
            orig = app._render_main_table

            def counting() -> None:
                renders["n"] += 1
                orig()

            app._render_main_table = counting
            app.action_search()
            await pilot.pause()
            inp = app.query_one("#search_input", Input)
            for value in ("s", "sv", "svc", "svc1"):
                inp.value = value
            await pilot.pause()
            await asyncio.sleep(appmod._SEARCH_DEBOUNCE_SECS * 3)
            await pilot.pause()
            rows = app.query_one("#main_table", DataTable).row_count
        return renders["n"], rows

    return asyncio.run(drive())


def test_search_burst_on_large_table_renders_once() -> None:
    n = appmod._SEARCH_DEBOUNCE_MIN_PODS + 50
    renders, rows = _count_renders_for_burst(n)
    assert renders == 1
    expected = sum(1 for i in range(n) if "svc1" in f"svc{i % 50}-{i:05d}")
    assert rows == expected


def test_search_on_small_table_stays_immediate() -> None:
    renders, rows = _count_renders_for_burst(20)
    assert renders == 4
    assert rows == sum(1 for i in range(20) if "svc1" in f"svc{i % 50}-{i:05d}")
