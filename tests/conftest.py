from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(autouse=True)
def _ensure_main_thread_event_loop() -> None:
    """Keep synchronous Textual widget construction portable on Python 3.9.

    Textual 8 still constructs a few asyncio primitives from synchronous widget
    constructors. After an ``asyncio.run(...)`` test, Python 3.9 leaves the main
    thread without a current event loop, so later sync widget tests can fail
    before the app runner starts.
    """

    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


@pytest.fixture(autouse=True)
def _isolate_user_config(tmp_path_factory, monkeypatch) -> None:
    """Never let a test read or write the developer's real ~/.config/kutop.

    Paths are resolved from these module globals at call time, so pointing them
    at a per-test temp dir covers every save/load path (``TopApp._persist_state``
    included). Tests that need a specific location still monkeypatch over this.
    """
    from kutop import config as kconfig

    home = tmp_path_factory.mktemp("kutop-home")
    cfg_dir = home / ".config" / "kutop"
    monkeypatch.setattr(kconfig, "CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(kconfig, "CONFIG_PATH", str(cfg_dir / "config.yaml"))
    monkeypatch.setattr(kconfig, "_USER_PROFILE_DIR", str(cfg_dir / "profiles"))
