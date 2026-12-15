"""Unified configuration system for kutop.

Two layers of structure live here:

* :class:`Profile` — workload-specific knowledge (pod ordering, timezone,
  alertmanager, health probes). Shipped as ``profiles/<name>.yaml``. This is the
  ONLY place workload-specific literals (namespaces, pod prefixes, tz, …) live.

* :class:`Config` — the full user-customisable runtime config: which namespaces
  to watch, refresh interval, app theme, alert thresholds, which panels are
  visible, and which table COLUMNS are shown / in what order. Every option here
  is editable at runtime (the Options modal, key ``o``), persisted to
  ``~/.config/kutop/config.yaml``, and dumpable as an annotated skeleton via
  ``kutop --dump-config``.

Resolution order for a :class:`Config` (later wins):

  1. built-in defaults (this module — :func:`_default_config_dict`)
  2. profile file (``--profile NAME`` -> ``profiles/NAME.yaml``)
  3. user config file (``~/.config/kutop/config.yaml`` or ``--config PATH``)
  4. CLI overrides (namespaces, interval, tz, …)

The core runs fully without any profile or user file — defaults give an
alphabetical, workload-agnostic view. PyYAML is a runtime dependency so the
published CLI can read YAML profiles and ``~/.config/kutop/config.yaml`` when
launched via installers such as ``uvx kutop@latest``.

NO module here imports textual — keep it light so the CLI ``--dump-config`` and
``--self-test`` paths stay cheap and cluster-free.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import yaml

__all__ = [
    "Profile", "HealthProbe", "Config", "ColumnSpec",
    "load_profile", "list_profiles", "load_config", "save_config",
    "dump_config_yaml", "build_column_registry", "default_visible_columns",
    "apply_detail_preset", "snapshot_detail_size", "clamp_name_width",
    "CONFIG_DIR", "CONFIG_PATH", "REFRESH_INTERVAL_SECS",
    "METRICS_RESOLUTION_SECS", "SNAPSHOT_DETAIL_LEVELS", "SORTABLE_KEYS",
    "SUMMARY_STYLES", "SORT_KEY_TO_COLUMN", "COLUMN_TO_SORT_KEY",
    "NAME_WIDTH_MIN", "NAME_WIDTH_MAX", "NAME_WIDTH_DEFAULT",
]

_BUILTIN_PROFILE_DIR = os.path.join(os.path.dirname(__file__), "profiles")
_USER_PROFILE_DIR = os.path.expanduser("~/.config/kutop/profiles")

# User config location.
CONFIG_DIR = os.path.expanduser("~/.config/kutop")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.yaml")


# ─────────────────────────────── Profile ────────────────────────────────────


@dataclass
class HealthProbe:
    """Optional workload health row scraped from an HTTP/metrics endpoint."""
    name: str
    url: str
    # regex -> label; each capturing group 1 becomes the displayed value
    fields: dict = field(default_factory=dict)

    @classmethod
    def from_any(cls, p: Any) -> "HealthProbe":
        """Coerce a probe spec into a HealthProbe.

        Accepts a plain ``{name, url, fields}`` dict (how the unified Config
        carries probes), an existing HealthProbe, or any object exposing those
        attributes. The single normaliser reused by the app and the health
        plugin so the dict->dataclass translation lives in exactly one place.
        """
        if isinstance(p, cls):
            return p
        get = (p.get if isinstance(p, dict) else lambda k, d=None: getattr(p, k, d))
        return cls(
            name=str(get("name", "") or ""),
            url=str(get("url", "") or ""),
            fields=dict(get("fields", {}) or {}),
        )


@dataclass
class Profile:
    name: str = "generic"
    # ordered (prefix, weight); lowest weight sorts first. Empty -> name sort.
    ordering: list = field(default_factory=list)
    namespaces: list = field(default_factory=list)        # default ns when CLI omits
    context: str = ""                                      # kube context to switch to ("" = keep current)
    timezone: str = ""                                     # "" -> local tz
    # threshold percentages for OK/Warn/Crit coloring
    cpu_warn: int = 75
    cpu_crit: int = 90
    mem_warn: int = 80
    mem_crit: int = 92
    pvc_warn: int = 75
    pvc_crit: int = 90
    alertmanager_url: str = ""                             # "" -> alert panel hidden
    health_probes: list = field(default_factory=list)

    def weight_for(self, pod_name: str) -> int:
        for prefix, w in self.ordering:
            if pod_name.startswith(prefix):
                return w
        return 900


def _profile_path(name_or_path: str) -> Optional[str]:
    if os.path.sep in name_or_path or name_or_path.endswith((".yaml", ".yml")):
        return name_or_path if os.path.exists(name_or_path) else None
    for d in (_USER_PROFILE_DIR, _BUILTIN_PROFILE_DIR):
        p = os.path.join(d, f"{name_or_path}.yaml")
        if os.path.exists(p):
            return p
    return None


def load_profile(name_or_path: Optional[str]) -> Profile:
    """Load a profile by name (user then built-in dir) or explicit path.

    Returns the generic default Profile when name_or_path is falsy or
    unresolved. Raises ``FileNotFoundError`` for an unknown name and
    ``ValueError`` (with the offending path) for a malformed file, so the CLI
    can print a clean one-line error instead of a traceback.
    """
    if not name_or_path:
        return Profile()
    path = _profile_path(name_or_path)
    if not path:
        raise FileNotFoundError(f"profile not found: {name_or_path}")
    with open(path, encoding="utf-8") as fh:
        try:
            raw = yaml.safe_load(fh) or {}
        except yaml.YAMLError as exc:
            raise ValueError(f"invalid profile YAML {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"invalid profile {path}: top level must be a mapping")

    # A hand-written profile routinely carries a key with no value (``thresholds:``)
    # or the wrong shape (``namespaces: prod`` instead of a list). Coerce those
    # here so the CLI's one-line "cannot load profile" ValueError is the ONLY
    # failure mode — never a raw AttributeError/TypeError traceback.
    try:
        ordering = [(o["prefix"], int(o["weight"]))
                    for o in raw.get("ordering") or []]
        probes = [
            HealthProbe(name=p["name"], url=p["url"], fields=p.get("fields", {}))
            for p in raw.get("health_probes") or []
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid profile {path}: {exc}") from exc

    th = raw.get("thresholds") or {}
    if not isinstance(th, dict):
        raise ValueError(f"invalid profile {path}: thresholds must be a mapping")

    def _th(key: str, default: int) -> int:
        val = th.get(key, default)
        if val is None:
            return default
        try:
            return int(val)
        except (TypeError, ValueError):
            raise ValueError(
                f"invalid profile {path}: thresholds.{key} must be a number, "
                f"got {val!r}") from None

    namespaces = raw.get("namespaces") or []
    if isinstance(namespaces, str):
        namespaces = [namespaces]          # ``namespaces: prod`` -> ["prod"]
    if not isinstance(namespaces, (list, tuple)):
        raise ValueError(f"invalid profile {path}: namespaces must be a list")
    namespaces = [str(n) for n in namespaces if str(n).strip()]

    return Profile(
        name=str(raw.get("name")
                 or os.path.splitext(os.path.basename(path))[0]),
        ordering=ordering,
        namespaces=namespaces,
        context=str(raw.get("context") or ""),
        timezone=str(raw.get("timezone") or ""),
        cpu_warn=_th("cpu_warn", 75), cpu_crit=_th("cpu_crit", 90),
        mem_warn=_th("mem_warn", 80), mem_crit=_th("mem_crit", 92),
        pvc_warn=_th("pvc_warn", 75), pvc_crit=_th("pvc_crit", 90),
        alertmanager_url=str(raw.get("alertmanager_url") or ""),
        health_probes=probes,
    )


def list_profiles() -> "list[str]":
    """Discover selectable profile names from the user and built-in dirs.

    Returns de-duplicated profile stems (a user profile shadows a built-in of the
    same name). Import-light (``os.listdir`` only) so it is cheap enough to call
    for the sidebar dropdown. Profiles given by an explicit ``--profile <path>``
    are not enumerable and so are not listed. The generic (no-profile) default is
    NOT included here — callers prepend it.
    """
    seen: set = set()
    names: list = []
    for d in (_USER_PROFILE_DIR, _BUILTIN_PROFILE_DIR):
        try:
            entries = sorted(os.listdir(d))
        except OSError:
            continue  # dir missing/unreadable -> skip
        for fn in entries:
            stem, ext = os.path.splitext(fn)
            if ext in (".yaml", ".yml") and stem and stem not in seen:
                seen.add(stem)
                names.append(stem)
    return names


# ─────────────────────────── column registry ────────────────────────────────
#
# Each column knows how to render a single cell for a Pod (and, where it makes
# sense, a Node). The renderer builds the live table purely from the ordered
# list of *visible* columns in the Config — show / hide / reorder is data, not
# code. Accessors receive (obj, ctx) where ctx carries threshold + formatting
# helpers so this module needs no import of model/rich at module load.


@dataclass(frozen=True)
class ColumnSpec:
    key: str                       # stable id used in config + registry lookup
    label: str                     # header text
    # pod_accessor(pod, ctx) -> Rich Text or str ; ctx is a RenderCtx
    pod_accessor: Callable[[Any, Any], Any]
    # node_accessor(node, ctx) -> cell ; falls back to a dim "·" when absent
    node_accessor: Optional[Callable[[Any, Any], Any]] = None
    default_visible: bool = False
    width: Optional[int] = None    # fixed width; None -> auto / flex
    align: str = "left"            # left | center | right (for header hinting)
    help: str = ""                 # one-line description for --dump-config


# Default ordered set of columns (key, default_visible). Order here defines the
# default table column order; users can reorder/hide via config.
_DEFAULT_COLUMN_ORDER = [
    "name", "cpu", "cpu_pct", "cpu_gauge",
    "mem", "mem_pct", "mem_gauge",
    # per-pod PVC-backed storage (default-visible USE/CAP + gauge, sits right
    # after the mem columns so it reads like another resource lane):
    "storage", "storage_gauge",
    "restarts",
    # opt-in extras (default hidden):
    "storage_pct",
    "node", "namespace", "ready", "phase",
    "cpu_req", "mem_req", "age", "last_reason",
    "owner", "owner_name",
]

SNAPSHOT_DETAIL_LEVELS = ("normal", "wide", "full")
_SNAPSHOT_WIDE_COLUMNS = [
    "name", "namespace", "ready", "phase", "restarts",
    "last_reason", "owner", "owner_name", "node",
    "cpu", "cpu_pct", "mem", "mem_pct", "storage", "storage_pct", "age",
]


# Sort keys. "priority" is the profile-weight default; the rest map to a Pod
# attribute (resolved in the renderer). Any key here is a valid ``sort_key`` and
# is offered in the Options modal + the ``s`` cycle. Keeping this list adjacent
# to the column registry lets the renderer show a ▲/▼ indicator on the matching
# column header.
SORTABLE_KEYS = (
    "priority", "name", "cpu", "mem", "cpu_pct", "mem_pct",
    "restarts", "phase", "node", "namespace", "age", "storage", "owner",
)

# Map a sort_key to the column key whose header should carry the ▲/▼ indicator.
# (cpu/mem usage live under the "cpu"/"mem" columns; *_pct under *_pct, etc.)
SORT_KEY_TO_COLUMN = {
    "name": "name", "cpu": "cpu", "mem": "mem",
    "cpu_pct": "cpu_pct", "mem_pct": "mem_pct", "restarts": "restarts",
    "phase": "phase", "node": "node", "namespace": "namespace", "age": "age",
    "storage": "storage", "owner": "owner",
}

# Map any clickable column key -> the sort_key it should trigger (header-click
# sorting). Gauge/pct variants fold onto their metric; non-sortable columns are
# simply absent (clicking them is a no-op).
COLUMN_TO_SORT_KEY = {
    "name": "name", "cpu": "cpu", "cpu_pct": "cpu_pct", "cpu_gauge": "cpu_pct",
    "mem": "mem", "mem_pct": "mem_pct", "mem_gauge": "mem_pct",
    "storage": "storage", "storage_pct": "storage", "storage_gauge": "storage",
    "restarts": "restarts", "age": "age", "phase": "phase",
    "node": "node", "namespace": "namespace",
    "owner": "owner", "owner_name": "owner",
}


_COLUMN_REGISTRY: "Optional[dict[str, ColumnSpec]]" = None


def _column_registry() -> "dict[str, ColumnSpec]":
    """The shared, build-once column registry (read-only: do not mutate).

    The registry is pure (no config/state goes into it), and callers such as
    ``Config.visible_columns`` run once per pod per refresh, so rebuilding its
    ~40 closures every call was a measurable share of the main-table render.
    """
    global _COLUMN_REGISTRY
    if _COLUMN_REGISTRY is None:
        _COLUMN_REGISTRY = _build_column_registry()
    return _COLUMN_REGISTRY


def build_column_registry() -> "dict[str, ColumnSpec]":
    """Return the column registry (a fresh dict over the shared specs)."""
    return dict(_column_registry())


def _build_column_registry() -> "dict[str, ColumnSpec]":
    """Construct the column registry.

    Accessors import :mod:`model` and rich locally so importing this module
    stays light (CLI ``--dump-config`` does not need rich/textual). ``ctx`` is a
    small render context (see :class:`RenderCtx`) carrying thresholds + helpers.
    """
    from rich.text import Text
    from . import model

    def _dim_dash():
        return Text("-", style="dim")

    # name -------------------------------------------------------------------
    def c_name_pod(pod, ctx):
        return ctx.pod_name_cell(pod)

    def c_name_node(node, ctx):
        return ctx.node_name_cell(node)

    # cpu usage --------------------------------------------------------------
    def c_cpu_pod(pod, ctx):
        if pod.cpu_cap_mcpu:
            return f"{model.fmt_cpu(pod.cpu_mcpu)}/{model.fmt_cpu(pod.cpu_cap_mcpu)}"
        return model.fmt_cpu(pod.cpu_mcpu)

    def c_cpu_node(node, ctx):
        return f"{model.fmt_cpu(node.cpu_mcpu)}/{model.fmt_cpu(node.cpu_cap_mcpu)}"

    def c_cpu_pct_pod(pod, ctx):
        if not pod.cpu_cap_mcpu:
            return Text("-", style="dim")
        return Text(f"{pod.cpu_pct}%", style=ctx.color(pod.cpu_pct, "cpu"))

    def c_cpu_pct_node(node, ctx):
        return Text(f"{node.cpu_pct}%", style=ctx.color(node.cpu_pct, "cpu"))

    def c_cpu_gauge_pod(pod, ctx):
        return ctx.gauge(pod.cpu_pct if pod.cpu_cap_mcpu else None, "cpu")

    def c_cpu_gauge_node(node, ctx):
        return ctx.gauge(node.cpu_pct, "cpu")

    # mem usage --------------------------------------------------------------
    def c_mem_pod(pod, ctx):
        if pod.mem_cap_mi:
            return f"{model.fmt_mem(pod.mem_mi)}/{model.fmt_mem(pod.mem_cap_mi)}"
        return model.fmt_mem(pod.mem_mi)

    def c_mem_node(node, ctx):
        return f"{model.fmt_mem(node.mem_mi)}/{model.fmt_mem(node.mem_cap_mi)}"

    def c_mem_pct_pod(pod, ctx):
        if not pod.mem_cap_mi:
            return Text("-", style="dim")
        return Text(f"{pod.mem_pct}%", style=ctx.color(pod.mem_pct, "mem"))

    def c_mem_pct_node(node, ctx):
        return Text(f"{node.mem_pct}%", style=ctx.color(node.mem_pct, "mem"))

    def c_mem_gauge_pod(pod, ctx):
        return ctx.gauge(pod.mem_pct if pod.mem_cap_mi else None, "mem")

    def c_mem_gauge_node(node, ctx):
        return ctx.gauge(node.mem_pct, "mem")

    # per-pod PVC-backed storage --------------------------------------------
    # USE/CAP like the cpu/mem columns; '-' when the pod mounts no PVC (so a
    # stateless pod is visually distinct from a 0%-used stateful one). Coloring
    # of the gauge/% uses the PVC thresholds (the same ones that drive the
    # standalone PVC panel) so power users keep one storage threshold to tune.
    def c_storage_pod(pod, ctx):
        # bare '-' only when the pod mounts no PVC at all; a stateful pod whose
        # usage is momentarily unknown still shows '-/CAP'.
        if pod.storage_used_mi is None and not pod.storage_cap_mi:
            return _dim_dash()
        cap = model.fmt_mem(pod.storage_cap_mi) if pod.storage_cap_mi else "-"
        used = (model.fmt_mem(pod.storage_used_mi)
                if pod.storage_used_mi is not None else "-")
        return f"{used}/{cap}"

    def c_storage_pct_pod(pod, ctx):
        sp = pod.storage_pct
        if sp is None:
            return _dim_dash()
        return Text(f"{sp}%", style=ctx.color(sp, "pvc"))

    def c_storage_gauge_pod(pod, ctx):
        return ctx.gauge(pod.storage_pct, "pvc")

    # restarts ---------------------------------------------------------------
    def c_rst_pod(pod, ctx):
        return Text(str(pod.restarts), style="bold red" if pod.restarts else "dim")

    def c_rst_node(node, ctx):
        return Text("NODE", style="dim")

    # opt-in extras ----------------------------------------------------------
    def c_node_pod(pod, ctx):
        return Text(pod.node or "-", style="dim" if not pod.node else "")

    def c_ns_pod(pod, ctx):
        return Text(pod.namespace, style="dim")

    def c_ready_pod(pod, ctx):
        ok = False
        parts = (pod.ready or "").split("/")
        if len(parts) == 2 and parts[0] == parts[1] and parts[0] not in ("", "0"):
            ok = True
        return Text(pod.ready or "-", style="green" if ok else "yellow")

    def c_phase_pod(pod, ctx):
        style = {
            "Running": "green", "Pending": "yellow",
            "Failed": "bold red", "Succeeded": "dim",
        }.get(pod.phase, "")
        return Text(pod.phase or "-", style=style)

    def c_phase_node(node, ctx):
        return Text("Ready" if node.ready else "NotReady",
                    style="green" if node.ready else "bold red")

    def c_cpu_req_pod(pod, ctx):
        return model.fmt_cpu(pod.cpu_req_mcpu) if pod.cpu_req_mcpu else _dim_dash()

    def c_mem_req_pod(pod, ctx):
        return model.fmt_mem(pod.mem_req_mi) if pod.mem_req_mi else _dim_dash()

    def c_age_pod(pod, ctx):
        return ctx.age_cell(pod)

    def c_reason_pod(pod, ctx):
        r = pod.last_terminated_reason
        if pod.oomkilled and not r:
            r = "OOMKilled"
        if pod.crashloop and not r:
            r = "CrashLoop"
        if r and pod.last_exit_code is not None:
            # OOMKilled(137) — the exit code disambiguates crash causes
            r = f"{r}({pod.last_exit_code})"
        return Text(r, style="bold red") if r else _dim_dash()

    # owner / controller -----------------------------------------------------
    _OWNER_ABBR = {
        "Deployment": "Deploy", "StatefulSet": "STS", "DaemonSet": "DS",
        "ReplicaSet": "RS", "Job": "Job",
    }

    def c_owner_pod(pod, ctx):
        kind = pod.owner_kind
        if not kind:
            return _dim_dash()
        return Text(_OWNER_ABBR.get(kind, kind), style="cyan")

    def c_owner_name_pod(pod, ctx):
        return Text(pod.owner_name, style="dim") if pod.owner_name else _dim_dash()

    specs = [
        ColumnSpec("name", "NODE / POD", c_name_pod, c_name_node,
                   default_visible=True, align="left",
                   help="pod/node name with status glyph + highlights"),
        ColumnSpec("cpu", "CPU", c_cpu_pod, c_cpu_node,
                   default_visible=True, width=11, align="right",
                   help="CPU usage / limit (millicores)"),
        ColumnSpec("cpu_pct", "CPU%", c_cpu_pct_pod, c_cpu_pct_node,
                   default_visible=True, width=6, align="right",
                   help="CPU percent of limit, threshold-colored"),
        ColumnSpec("cpu_gauge", "CPU GAUGE", c_cpu_gauge_pod, c_cpu_gauge_node,
                   default_visible=True, width=12, align="left",
                   help="proportional CPU bar (eighth-block glyphs)"),
        ColumnSpec("mem", "MEM", c_mem_pod, c_mem_node,
                   default_visible=True, width=14, align="right",
                   help="memory usage / limit"),
        ColumnSpec("mem_pct", "MEM%", c_mem_pct_pod, c_mem_pct_node,
                   default_visible=True, width=6, align="right",
                   help="memory percent of limit, threshold-colored"),
        ColumnSpec("mem_gauge", "MEM GAUGE", c_mem_gauge_pod, c_mem_gauge_node,
                   default_visible=True, width=12, align="left",
                   help="proportional memory bar (eighth-block glyphs)"),
        ColumnSpec("storage", "STORAGE", c_storage_pod, None,
                   default_visible=True, width=15, align="right",
                   help="per-pod PVC storage use/cap (- when no PVC)"),
        ColumnSpec("storage_gauge", "STORE GAUGE", c_storage_gauge_pod, None,
                   default_visible=True, width=12, align="left",
                   help="proportional PVC storage bar (PVC thresholds)"),
        ColumnSpec("restarts", "RST", c_rst_pod, c_rst_node,
                   default_visible=True, width=4, align="right",
                   help="container restart count"),
        # opt-in
        ColumnSpec("storage_pct", "STORE%", c_storage_pct_pod, None,
                   default_visible=False, width=7, align="right",
                   help="(opt-in) PVC storage percent of capacity, threshold-colored"),
        ColumnSpec("node", "NODE", c_node_pod, None,
                   default_visible=False, width=18, align="left",
                   help="(opt-in) scheduling node name"),
        ColumnSpec("namespace", "NS", c_ns_pod, None,
                   default_visible=False, width=14, align="left",
                   help="(opt-in) pod namespace"),
        ColumnSpec("ready", "READY", c_ready_pod, None,
                   default_visible=False, width=6, align="right",
                   help="(opt-in) ready containers a/b"),
        ColumnSpec("phase", "PHASE", c_phase_pod, c_phase_node,
                   default_visible=False, width=10, align="left",
                   help="(opt-in) lifecycle phase"),
        ColumnSpec("cpu_req", "CPU REQ", c_cpu_req_pod, None,
                   default_visible=False, width=8, align="right",
                   help="(opt-in) CPU request"),
        ColumnSpec("mem_req", "MEM REQ", c_mem_req_pod, None,
                   default_visible=False, width=9, align="right",
                   help="(opt-in) memory request"),
        ColumnSpec("age", "AGE", c_age_pod, None,
                   default_visible=False, width=6, align="right",
                   help="(opt-in) pod age (requires start time)"),
        ColumnSpec("last_reason", "LAST REASON", c_reason_pod, None,
                   default_visible=False, width=12, align="left",
                   help="(opt-in) last termination reason (OOMKilled/CrashLoop)"),
        ColumnSpec("owner", "OWNER", c_owner_pod, None,
                   default_visible=True, width=8, align="left",
                   help="controller kind (Deploy/STS/DS/RS/Job/…)"),
        ColumnSpec("owner_name", "OWNER NAME", c_owner_name_pod, None,
                   default_visible=False, width=20, align="left",
                   help="(opt-in) controller name (owning workload)"),
    ]
    return {c.key: c for c in specs}


# ─────────────────────────────── Config ─────────────────────────────────────


_VALID_SORT = ("priority", "cpu", "mem", "name")   # legacy sort_mode values
SUMMARY_STYLES = ("tiles", "compact")

# NODE/POD name-column width bounds (cells). The column is mouse-resizable; the
# value is clamped to this range on load and on every drag so the column stays
# usable (never collapses to nothing, never crowds out the metric columns).
NAME_WIDTH_MIN = 12
NAME_WIDTH_MAX = 120
NAME_WIDTH_DEFAULT = 30


def clamp_name_width(v) -> int:
    """Coerce ``v`` to an int and clamp it into the NAME_WIDTH bounds."""
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        n = NAME_WIDTH_DEFAULT
    return max(NAME_WIDTH_MIN, min(NAME_WIDTH_MAX, n))


# Refresh cadence is FIXED and no longer user-tunable. The dashboard re-polls
# kubectl every REFRESH_INTERVAL_SECS for problem-first signals (pod phase,
# restarts, OOM, warning events, alerts). CPU/MEM metrics come from `kubectl top`
# -> metrics-server, which only refreshes as fast as it scrapes — its
# `--metric-resolution` default is METRICS_RESOLUTION_SECS — so polling faster
# than that would just re-show identical metric values. These two constants are
# the single source of truth for both numbers (the app timer, the header
# metrics-freshness readout, and the snapshot harness).
REFRESH_INTERVAL_SECS = 5.0
METRICS_RESOLUTION_SECS = 15

# Heavy panels (events / PVC list / alert + health probes) refresh once every
# HEAVY_REFRESH_EVERY core cycles instead of every cycle, to cut per-refresh
# kubectl/API fan-out (issue #12). 3 -> the fast pod/problem signals stay at
# REFRESH_INTERVAL_SECS (5s) while events/PVC re-list every ~15s; the per-pod
# storage column still tracks every cycle via the TTL-cached node summaries.
# A scope switch or manual refresh forces a heavy cycle immediately.
HEAVY_REFRESH_EVERY = 3


def default_visible_columns() -> list:
    """Return the built-in visible table columns in default display order."""
    reg = _column_registry()
    return [k for k in _DEFAULT_COLUMN_ORDER if reg[k].default_visible]


def snapshot_detail_size(detail: Optional[str]) -> "tuple[int, int]":
    """Default terminal size for screenshot detail presets."""
    return {
        "wide": (160, 44),
        "full": (220, 54),
    }.get(detail or "normal", (140, 40))


def apply_detail_preset(cfg: "Config", detail: Optional[str]) -> "Config":
    """Apply a one-shot detail preset to a runtime config.

    ``normal`` restores the built-in visible columns. ``wide`` and ``full`` are
    intended for screenshots/reviews: they expose diagnostic columns without
    requiring a user config file.
    """
    if not detail:
        return cfg
    if detail not in SNAPSHOT_DETAIL_LEVELS:
        return cfg
    if detail == "normal":
        cfg.columns = default_visible_columns()
        cfg.name_width = NAME_WIDTH_DEFAULT
        return cfg
    if detail == "wide":
        cfg.columns = list(_SNAPSHOT_WIDE_COLUMNS)
        cfg.summary_style = "compact"
        cfg.name_width = 20
        return cfg
    cfg.columns = list(_DEFAULT_COLUMN_ORDER)
    cfg.summary_style = "compact"
    cfg.name_width = 20
    cfg.show_pvc = True
    return cfg


@dataclass
class Config:
    """Full user-customisable runtime config (the visible 'skeleton')."""

    # View
    interval: float = REFRESH_INTERVAL_SECS  # fixed cadence; not user-tunable
    timezone: str = ""                  # "" -> host local
    sort_mode: str = "priority"         # legacy: priority|cpu|mem|name (mirrors sort_key)
    theme: str = "textual-dark"          # Textual app theme name
    panel_backgrounds: bool = True       # fill dashboard panels/search with surface color
    summary_style: str = "compact"      # tiles | compact
    # Width (in cells) of the NODE/POD name column. The cell content (glyph +
    # name + bracketed annotations) is fit to this width and ellipsised only
    # when it overflows — so a wider column shows more of the name. The user
    # drags the column's right edge to resize it live (persisted here).
    name_width: int = 30               # clamp NAME_WIDTH_MIN..NAME_WIDTH_MAX

    # Sorting (M-iter2): sort by ANY column. sort_key is the active column/key,
    # sort_desc reverses it. priority = profile-weight default.
    sort_key: str = "priority"
    sort_desc: bool = False

    # Filtering / search (M-iter2): adjust which cluster pods are shown.
    # Runtime-only initial search term (CLI --filter); saved configs scrub it.
    name_filter: str = ""               # case-insensitive substring on pod name
    hide_completed: bool = True         # drop Succeeded/Completed pods
    only_problems: bool = False         # show only non-Running / restarts>0 / oom

    # Grouping (M-iter2): cluster topology view.
    group_by_node: bool = False         # group pods under their node header rows

    # Cluster
    namespaces: list = field(default_factory=lambda: ["default"])
    context: str = ""

    # Thresholds (percent)
    cpu_warn: int = 75
    cpu_crit: int = 90
    mem_warn: int = 80
    mem_crit: int = 92
    pvc_warn: int = 75
    pvc_crit: int = 90

    # Panels (visibility)
    show_summary: bool = True
    show_trends: bool = True
    show_podtable: bool = True
    show_events: bool = True
    # Storage is also shown PER POD (storage / storage_gauge columns), but the
    # standalone cluster-wide PVC panel is ON by default so a fresh launch shows
    # every panel. Toggle it off with key 'v' / Options > Panels / the sidebar.
    show_pvc: bool = True
    show_alerts: bool = True            # AlertManager alerts panel
    show_health: bool = True            # workload health row
    show_keys: bool = True              # context-sensitive sidebar key hints

    # Cluster-linked HTTP probes. Sourced from the profile by default,
    # overridable in the user config. Empty -> the corresponding panel hides.
    alertmanager_url: str = ""          # AlertManager /api/v2/alerts URL
    # health_probes: list of {name, url, fields:{label: regex}} dicts.
    health_probes: list = field(default_factory=list)

    # Columns: ordered list of visible column keys (the rest are hidden).
    columns: list = field(default_factory=list)

    # Profile name that contributed (read-only display).
    profile_name: str = "generic"

    # Opt-in profile recall, keyed by kube context. When
    # ``remember_profile_per_context`` is on, switching the sidebar PROFILE
    # records ``{context: profile_name}`` here; on launch (no --profile) the
    # entry for the active context is auto-loaded. Stored in kutop's own config —
    # never written to the user's kubeconfig.
    remember_profile_per_context: bool = False
    profiles_by_context: dict = field(default_factory=dict)

    # Watched namespaces remembered per kube context: ``{context: [ns, ...]}``.
    # A cluster's namespaces are meaningless in another cluster, so switching
    # context restores that cluster's own last selection instead of carrying the
    # previous one over (which left namespaces on screen that do not exist
    # here). Always kutop-owned and per-machine — never profile-owned, so it
    # persists even while a profile owns ``cluster.namespaces``.
    namespaces_by_context: dict = field(default_factory=dict)

    # Runtime-only: problems collected while loading (e.g. an unparseable user
    # file) for the app to surface as toasts. Like name_filter's transient
    # search state this never persists — to_dict()/dump_config_yaml() skip it,
    # and compare=False keeps it out of equality-based persistence checks.
    load_warnings: list = field(default_factory=list, compare=False, repr=False)

    # ── derived helpers ──────────────────────────────────────────────────
    def threshold(self, kind: str) -> "tuple[int, int]":
        """Return (warn, crit) for kind in {cpu, mem, pvc}."""
        if kind == "mem":
            return (self.mem_warn, self.mem_crit)
        if kind == "pvc":
            return (self.pvc_warn, self.pvc_crit)
        return (self.cpu_warn, self.cpu_crit)

    def visible_columns(self) -> list:
        """Return the ordered list of visible column keys (validated)."""
        reg = _column_registry()
        out = [k for k in self.columns if k in reg]
        return out or [k for k in _DEFAULT_COLUMN_ORDER
                       if reg[k].default_visible]

    def filters_active(self) -> bool:
        """True if any config-driven filter would drop rows."""
        return bool(self.name_filter) or self.hide_completed or self.only_problems

    # ── (de)serialisation ────────────────────────────────────────────────
    def to_dict(self) -> dict:
        return {
            "view": {
                "timezone": self.timezone,
                "sort_key": self.sort_key,
                "sort_desc": self.sort_desc,
                "theme": self.theme,
                "panel_backgrounds": self.panel_backgrounds,
                "summary_style": self.summary_style,
                "group_by_node": self.group_by_node,
                "name_width": self.name_width,
                "remember_profile_per_context": self.remember_profile_per_context,
            },
            "cluster": {
                "namespaces": list(self.namespaces),
                "context": self.context,
            },
            "filters": {
                "name_filter": self.name_filter,
                "hide_completed": self.hide_completed,
                "only_problems": self.only_problems,
            },
            "thresholds": {
                "cpu_warn": self.cpu_warn, "cpu_crit": self.cpu_crit,
                "mem_warn": self.mem_warn, "mem_crit": self.mem_crit,
                "pvc_warn": self.pvc_warn, "pvc_crit": self.pvc_crit,
            },
            "panels": {
                "summary": self.show_summary,
                "trends": self.show_trends,
                "podtable": self.show_podtable,
                "events": self.show_events,
                "pvc": self.show_pvc,
                "alerts": self.show_alerts,
                "health": self.show_health,
                "keys": self.show_keys,
            },
            "probes": {
                "alertmanager_url": self.alertmanager_url,
                "health_probes": [dict(p) for p in self.health_probes],
            },
            "columns": list(self.columns),
            "profile": self.profile_name,
            "profiles_by_context": dict(self.profiles_by_context),
            "namespaces_by_context": {
                k: list(v) for k, v in self.namespaces_by_context.items()
            },
        }


def _default_config_dict() -> dict:
    """Built-in defaults as a nested dict (layer 1)."""
    return Config(columns=default_visible_columns()).to_dict()


def _coerce_bool(v, default: bool) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return default


def _deep_merge(base: dict, over: dict) -> dict:
    """Recursively merge ``over`` onto ``base`` (over wins). Returns a new dict."""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _config_from_dict(d: dict) -> Config:
    """Build a validated :class:`Config` from a fully-merged nested dict."""
    reg = _column_registry()
    view = d.get("view", {}) or {}
    cluster = d.get("cluster", {}) or {}
    th = d.get("thresholds", {}) or {}
    panels = d.get("panels", {}) or {}
    filters = d.get("filters", {}) or {}
    probes = d.get("probes", {}) or {}

    # sort_key supersedes the legacy sort_mode. The built-in defaults layer
    # always carries sort_key=priority, so a *legacy* user file that only set
    # sort_mode would otherwise be shadowed. Resolution: take sort_key, but if
    # it is still the default 'priority' while a non-default sort_mode is set,
    # honour the legacy sort_mode. Both are kept in sync downstream.
    # NOTE: every scalar below reads ``x.get(k) or default`` rather than
    # ``x.get(k, default)`` — a YAML key written with no value (``context:``)
    # yields None, and ``str(None)`` would persist the literal string "None" as
    # the user's context/theme/filter.
    sort_key = str(view.get("sort_key") or "priority")
    legacy_mode = str(view.get("sort_mode") or "priority")
    if sort_key == "priority" and legacy_mode != "priority":
        sort_key = legacy_mode
    if sort_key not in SORTABLE_KEYS:
        sort_key = "priority"
    # legacy sort_mode mirrors sort_key when the latter is one of its values,
    # else falls back to priority (so an exotic sort_key never breaks old code).
    sort_mode = sort_key if sort_key in _VALID_SORT else "priority"
    sort_desc = _coerce_bool(view.get("sort_desc"), False)

    theme = str(view.get("theme", "textual-dark") or "textual-dark")
    panel_backgrounds = _coerce_bool(view.get("panel_backgrounds"), True)
    summary_style = str(view.get("summary_style") or "compact")
    if summary_style not in SUMMARY_STYLES:
        summary_style = "compact"
    group_by_node = _coerce_bool(view.get("group_by_node"), False)
    name_width = clamp_name_width(view.get("name_width", NAME_WIDTH_DEFAULT))

    # Refresh interval is fixed (REFRESH_INTERVAL_SECS); any legacy view.interval
    # in an old config file or CLI layer is intentionally ignored.
    cols_in = d.get("columns", []) or []
    columns = [c for c in cols_in if c in reg]
    if not columns:
        columns = [k for k in _DEFAULT_COLUMN_ORDER if reg[k].default_visible]

    ns = cluster.get("namespaces", []) or []
    if isinstance(ns, str):
        ns = [n.strip() for n in ns.split(",") if n.strip()]

    # health_probes: normalise to a list of plain dicts {name, url, fields}.
    health_probes: list = []
    for p in probes.get("health_probes", []) or []:
        if isinstance(p, dict) and p.get("name") and p.get("url"):
            health_probes.append({
                "name": str(p["name"]),
                "url": str(p["url"]),
                "fields": dict(p.get("fields", {}) or {}),
            })

    # profiles_by_context: a {context: profile_name} map, coerced to clean str->str
    # (drop blank keys/values) so a hand-edited or partial file can't crash load.
    pbc_in = d.get("profiles_by_context", {}) or {}
    profiles_by_context: dict = {}
    if isinstance(pbc_in, dict):
        for ctx_name, prof in pbc_in.items():
            ks, vs = str(ctx_name).strip(), str(prof).strip()
            if ks and vs:
                profiles_by_context[ks] = vs

    # namespaces_by_context: a {context: [ns]} map, coerced to clean str->list
    # (drop blank keys and empty selections) so a hand-edited file can't crash
    # load or restore an empty scope.
    nbc_in = d.get("namespaces_by_context", {}) or {}
    namespaces_by_context: dict = {}
    if isinstance(nbc_in, dict):
        for ctx_name, ns_list in nbc_in.items():
            key = str(ctx_name).strip()
            if not key:
                continue
            if isinstance(ns_list, str):
                values = [n.strip() for n in ns_list.split(",") if n.strip()]
            elif isinstance(ns_list, (list, tuple)):
                values = [str(n).strip() for n in ns_list if str(n).strip()]
            else:
                continue
            if values:
                namespaces_by_context[key] = values

    def _int(src, key, default):
        try:
            return int(src.get(key, default))
        except (TypeError, ValueError):
            return default

    return Config(
        timezone=str(view.get("timezone") or ""),
        sort_mode=sort_mode,
        sort_key=sort_key,
        sort_desc=sort_desc,
        theme=theme,
        panel_backgrounds=panel_backgrounds,
        summary_style=summary_style,
        group_by_node=group_by_node,
        name_width=name_width,
        name_filter=str(filters.get("name_filter") or ""),
        hide_completed=_coerce_bool(filters.get("hide_completed"), True),
        only_problems=_coerce_bool(filters.get("only_problems"), False),
        namespaces=list(ns) or ["default"],
        context=str(cluster.get("context") or ""),
        cpu_warn=_int(th, "cpu_warn", 75), cpu_crit=_int(th, "cpu_crit", 90),
        mem_warn=_int(th, "mem_warn", 80), mem_crit=_int(th, "mem_crit", 92),
        pvc_warn=_int(th, "pvc_warn", 75), pvc_crit=_int(th, "pvc_crit", 90),
        show_summary=_coerce_bool(panels.get("summary"), True),
        show_trends=_coerce_bool(panels.get("trends"), True),
        show_podtable=_coerce_bool(panels.get("podtable"), True),
        show_events=_coerce_bool(panels.get("events"), True),
        show_pvc=_coerce_bool(panels.get("pvc"), True),
        show_alerts=_coerce_bool(panels.get("alerts"), True),
        show_health=_coerce_bool(panels.get("health"), True),
        show_keys=_coerce_bool(panels.get("keys"), True),
        alertmanager_url=str(probes.get("alertmanager_url", "") or ""),
        health_probes=health_probes,
        columns=columns,
        profile_name=str(d.get("profile") or "generic"),
        remember_profile_per_context=_coerce_bool(
            view.get("remember_profile_per_context"), False),
        profiles_by_context=profiles_by_context,
        namespaces_by_context=namespaces_by_context,
    )


def _profile_layer(profile: Optional[Profile]) -> dict:
    """Express a Profile as a config-dict layer (layer 2)."""
    if profile is None:
        return {}
    cluster: dict = {}
    if profile.namespaces:
        cluster["namespaces"] = list(profile.namespaces)
    if profile.context:
        cluster["context"] = profile.context
    layer: dict = {
        "view": {"timezone": profile.timezone},
        "cluster": cluster,
        "thresholds": {
            "cpu_warn": profile.cpu_warn, "cpu_crit": profile.cpu_crit,
            "mem_warn": profile.mem_warn, "mem_crit": profile.mem_crit,
            "pvc_warn": profile.pvc_warn, "pvc_crit": profile.pvc_crit,
        },
        "profile": profile.name,
    }
    # cluster-linked probes: pass the profile's alertmanager URL + health probes
    # into the config layer so the unified Config carries them (the user file may
    # still override). Empty values are dropped so they never clobber a user one.
    probes: dict = {}
    if profile.alertmanager_url:
        probes["alertmanager_url"] = profile.alertmanager_url
    if profile.health_probes:
        probes["health_probes"] = [
            {"name": hp.name, "url": hp.url, "fields": dict(hp.fields or {})}
            for hp in profile.health_probes
        ]
    if probes:
        layer["probes"] = probes
    # drop empty timezone so it doesn't clobber a user setting with ""
    if not profile.timezone:
        layer["view"].pop("timezone", None)
        if not layer["view"]:
            layer.pop("view", None)
    if not layer.get("cluster"):
        layer.pop("cluster", None)
    return layer


def _parse_failure_warning(path: str, exc: Exception) -> str:
    """User-facing warning for an unreadable config file, after backing it up.

    The broken file is copied to ``<path>.invalid`` (best-effort, overwrite ok)
    BEFORE the app's next save_config can clobber it — the user's hand edits
    are broken but recoverable, and silently replacing them with defaults
    looks like data loss.
    """
    backup = f"{path}.invalid"
    try:
        # copy2 preserves the source mode: a chmod-600 config (probe URLs can
        # embed tokens) must not get a world-readable .invalid copy beside it.
        shutil.copy2(path, backup)
    except OSError:
        backup = ""
    reason = " ".join(str(exc).split()) or exc.__class__.__name__
    if len(reason) > 120:
        reason = reason[:117] + "..."
    msg = f"{path} could not be parsed ({reason}); using defaults"
    if backup:
        msg += f" — backup saved to {backup}"
    return msg


def _read_user_file(path: str) -> "tuple[dict, list]":
    """Read a user config YAML file; returns ``(data, warnings)``.

    A missing file is normal -> ``({}, [])``. A present-but-unreadable file
    means every saved preference would silently reset, so it yields ``{}``
    plus a warning for the app to surface (and a ``.invalid`` backup, see
    :func:`_parse_failure_warning`).
    """
    if not path or not os.path.exists(path):
        return {}, []
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh.read()) or {}
        if not isinstance(data, dict):
            raise ValueError("top level must be a mapping")
    except Exception as exc:
        return {}, [_parse_failure_warning(path, exc)]
    # An empty alertmanager_url / health_probes in the user file is the
    # auto-persisted default ("not set by the user"), not an intentional
    # override — drop it so it doesn't clobber a value the profile provides.
    # A non-empty user value still wins (it survives this strip).
    probes = data.get("probes")
    if isinstance(probes, dict):
        if not probes.get("alertmanager_url"):
            probes.pop("alertmanager_url", None)
        if not probes.get("health_probes"):
            probes.pop("health_probes", None)
        if not probes:
            data.pop("probes", None)
    return data, []


def _drop_transient_filter_state(layer: dict) -> dict:
    """Remove live-search state from persisted user config layers.

    ``filters.name_filter`` is a transient table search term. Older versions
    could persist it, so loading a saved config must scrub it before merging.
    CLI ``--filter`` overrides still merge after this and remain effective.
    """
    if not isinstance(layer, dict):
        return {}
    out = dict(layer)
    filters = out.get("filters")
    if isinstance(filters, dict) and "name_filter" in filters:
        kept = dict(filters)
        kept.pop("name_filter", None)
        if kept:
            out["filters"] = kept
        else:
            out.pop("filters", None)
    return out


# ── the profile-owned field contract ─────────────────────────────────────────
# While a profile is active it OWNS a set of Config fields: _profile_layer()
# emits them, _strip_profile_owned() removes them from the user-file layer so
# the file can't shadow the profile, and _config_for_persist() resets them so
# one context's profile never leaks into the shared file. The three functions
# below all derive from _profile_owned_sections() so the key set can never
# drift between them. Thresholds (and the profile name) are ALWAYS owned —
# a Profile always carries threshold values; the other fields are owned only
# when the profile actually supplies them, mirroring _profile_layer's
# empty-values-are-dropped rule (a profile without a timezone must not erase
# the user's saved timezone).


def _profile_owned_sections(profile: "Optional[Profile]") -> "dict[str, tuple]":
    """Map config section -> keys this profile actually supplies."""
    owned: "dict[str, tuple]" = {"thresholds": ("*",)}
    if profile is None:
        return owned
    if profile.timezone:
        owned["view"] = ("timezone",)
    cluster = tuple(
        key for key, has in (("namespaces", profile.namespaces),
                             ("context", profile.context)) if has
    )
    if cluster:
        owned["cluster"] = cluster
    probes = tuple(
        key for key, has in (("alertmanager_url", profile.alertmanager_url),
                             ("health_probes", profile.health_probes)) if has
    )
    if probes:
        owned["probes"] = probes
    return owned


def _strip_profile_owned(layer: dict, profile: "Optional[Profile]" = None) -> dict:
    """Drop the keys the active profile supplies from a user-file layer.

    When a profile is active (``--profile`` or per-context recall) it is
    authoritative for the fields it carries: those must NOT be shadowed by the
    persisted user file. Everything else — per-machine UI prefs (theme, sort,
    columns, panels, name_width, the recall map/flag) AND any owned-able field
    the profile does NOT supply — is kept. See the contract note above.
    """
    if not isinstance(layer, dict):
        return {}
    out = {k: v for k, v in layer.items() if k != "profile"}
    for section, owned_keys in _profile_owned_sections(profile).items():
        if owned_keys == ("*",):
            out.pop(section, None)
            continue
        sub = out.get(section)
        if isinstance(sub, dict):
            kept = {k: v for k, v in sub.items() if k not in owned_keys}
            if kept:
                out[section] = kept
            else:
                out.pop(section, None)
    return out


def load_config(
    profile: Optional[Profile] = None,
    user_path: Optional[str] = None,
    cli_overrides: Optional[dict] = None,
    base_overrides: Optional[dict] = None,
    profile_authoritative: bool = False,
) -> Config:
    """Layer defaults -> profile -> base -> user file -> CLI flag overrides.

    ``base_overrides`` are seed defaults applied BELOW the saved user file —
    used for positional args (namespaces / interval) so e.g. ``make top``'s
    ``TOP_NS`` seeds the first run but the user's saved choices win afterwards.
    ``cli_overrides`` are explicit flags applied ABOVE the user file (a flag the
    user typed should win). Both are nested config dicts shaped like the file.

    ``profile_authoritative`` (set when a profile is loaded via ``--profile`` or
    per-context recall) strips the profile-owned keys from the user-file layer so
    the profile's namespaces/thresholds/timezone/probes win over the persisted
    config — without it the saved file would shadow the very profile just loaded.
    Explicit CLI flags / positional args still win (they layer last).
    """
    merged = _default_config_dict()
    merged = _deep_merge(merged, _profile_layer(profile))
    if base_overrides:
        merged = _deep_merge(merged, base_overrides)
    path = user_path or CONFIG_PATH
    user_raw, load_warnings = _read_user_file(path)
    user_layer = _drop_transient_filter_state(user_raw)
    if profile_authoritative:
        user_layer = _strip_profile_owned(user_layer, profile)
    merged = _deep_merge(merged, user_layer)
    if cli_overrides:
        merged = _deep_merge(merged, cli_overrides)
    cfg = _config_from_dict(merged)
    cfg.load_warnings.extend(load_warnings)
    return cfg


def _config_for_persist(cfg: Config, profile: "Optional[Profile]" = None) -> Config:
    """The view of ``cfg`` that should be written to disk.

    When a profile is active, the profile-owned VALUES come from the profile
    layer on the next load — persisting them would shadow the profile and leak
    one context's profile into others, so they are reset to the generic
    baseline. The ``profile_name`` itself IS retained, so a relaunch without
    ``--profile`` can reload the last active profile (which re-supplies those
    VALUES via the profile layer).

    Which fields are owned follows :func:`_profile_owned_sections`: with the
    live ``profile`` given, only the fields it actually supplies are reset (a
    profile without namespaces must not erase the user's saved namespaces —
    the matching load-side rule lives in :func:`_strip_profile_owned`). Without
    a ``profile`` (legacy callers) every owned-able field is reset, the
    conservative pre-0.4.1 behaviour. A generic (no-profile) session persists
    everything as the user's own prefs.
    """
    if (cfg.profile_name or "generic") == "generic":
        return cfg
    import copy

    base = Config()
    out = copy.deepcopy(cfg)
    owned = (_profile_owned_sections(profile) if profile is not None
             else {"thresholds": ("*",), "view": ("timezone",),
                   "cluster": ("namespaces", "context"),
                   "probes": ("alertmanager_url", "health_probes")})
    out.cpu_warn, out.cpu_crit = base.cpu_warn, base.cpu_crit
    out.mem_warn, out.mem_crit = base.mem_warn, base.mem_crit
    out.pvc_warn, out.pvc_crit = base.pvc_warn, base.pvc_crit
    if "timezone" in owned.get("view", ()):
        out.timezone = base.timezone
    if "namespaces" in owned.get("cluster", ()):
        out.namespaces = list(base.namespaces)
    if "context" in owned.get("cluster", ()):
        out.context = base.context
    if "alertmanager_url" in owned.get("probes", ()):
        out.alertmanager_url = ""
    if "health_probes" in owned.get("probes", ()):
        out.health_probes = []
    return out


def save_config(cfg: Config, path: Optional[str] = None,
                profile: "Optional[Profile]" = None) -> str:
    """Persist a Config to ``~/.config/kutop/config.yaml`` (or ``path``).

    Returns the path written. Creates the directory tree as needed. The write
    is atomic (temp file + ``os.replace``) so a crash mid-write can never leave
    a truncated config that silently resets every preference on the next load.
    Profile-owned fields are not persisted while a profile is active — pass the
    live ``profile`` so only the fields it really supplies are reset (see
    :func:`_config_for_persist`).

    The temp file is created 0600 (the config can carry an alertmanager URL and
    context names, and ``os.replace`` would otherwise hand the target whatever
    the umask allowed). When the target already exists its current mode is
    copied onto the temp file first, so an operator's deliberate ``chmod`` on
    ``config.yaml`` survives every save.
    """
    target = path or CONFIG_PATH
    os.makedirs(os.path.dirname(target), exist_ok=True)
    text = dump_config_yaml(_config_for_persist(cfg, profile))
    tmp = f"{target}.{os.getpid()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        try:
            os.chmod(tmp, stat.S_IMODE(os.stat(target).st_mode))
        except OSError:
            pass  # no existing target (fresh save) -> keep the 0600 above
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return target


# ─────────────────────── annotated YAML skeleton dump ───────────────────────


def dump_config_yaml(cfg: Optional[Config] = None) -> str:
    """Render the COMPLETE config skeleton as annotated YAML.

    Every option appears with its current (or default) value and a short inline
    comment. Hand-editable; this is what ``kutop --dump-config`` prints. Emits
    plain text (no PyYAML serialization), though the module requires PyYAML to
    import. :func:`save_config` writes this for a generic session; while a
    profile is active it persists a profile-owned-reset view (the profile layer
    re-supplies those fields on load).
    """
    if cfg is None:
        cfg = _config_from_dict(_default_config_dict())
    reg = _column_registry()

    def b(v: bool) -> str:
        return "true" if v else "false"

    def q(v) -> str:
        # JSON string literals are valid YAML and escape ':', '#', quotes and
        # backslashes — so a regex/URL/context value can never break the parse
        # of the whole file (which would silently reset every preference).
        return json.dumps(str(v))

    lines: list = []
    lines.append("# kutop configuration skeleton — every option, with defaults.")
    lines.append("# Location: ~/.config/kutop/config.yaml  (edit by hand or via the")
    lines.append("# Options modal, key 'o', in the running app). Layering order:")
    lines.append("#   built-in defaults -> --profile -> this file -> CLI flags.")
    lines.append(f"profile: {q(cfg.profile_name)}        # active profile name (read-only)")
    lines.append("")
    lines.append("# profiles remembered per kube context (managed by the sidebar")
    lines.append("# 'Remember for this context' toggle; auto-loaded on launch when")
    lines.append("# --profile is omitted). Kutop-owned — never written to kubeconfig.")
    if cfg.profiles_by_context:
        lines.append("profiles_by_context:")
        for ctx_name, prof in cfg.profiles_by_context.items():
            # JSON string literals are valid YAML and escape ':' '/' '"' '\\' so
            # EKS-ARN-style context names can never break the whole-file parse.
            lines.append(f"  {json.dumps(str(ctx_name))}: {json.dumps(str(prof))}")
    else:
        lines.append("profiles_by_context: {}")
    lines.append("")
    lines.append("# namespaces remembered per kube context (updated whenever you")
    lines.append("# switch context or tick a namespace); a cluster's selection is")
    lines.append("# restored when you come back to it.")
    if cfg.namespaces_by_context:
        lines.append("namespaces_by_context:")
        for ctx_name, ns_list in cfg.namespaces_by_context.items():
            values = ", ".join(json.dumps(str(n)) for n in ns_list)
            lines.append(f"  {json.dumps(str(ctx_name))}: [{values}]")
    else:
        lines.append("namespaces_by_context: {}")
    lines.append("")
    lines.append("view:")
    lines.append(
        f"  # refresh interval is fixed at {cfg.interval:g}s and metrics-server "
        f"freshness at {METRICS_RESOLUTION_SECS}s (not configurable)"
    )
    lines.append(f"  timezone: {q(cfg.timezone)}          # IANA tz for timestamps; \"\" = host local")
    lines.append(f"  sort_key: {cfg.sort_key}      # sort column: {' | '.join(SORTABLE_KEYS)}")
    lines.append(f"  sort_desc: {b(cfg.sort_desc)}        # reverse sort direction (▼)")
    lines.append(f"  theme: {q(cfg.theme)}    # app theme; choose from Options (o)")
    lines.append(f"  panel_backgrounds: {b(cfg.panel_backgrounds)} # fill panel/search backgrounds with the theme surface color")
    lines.append(f"  summary_style: {cfg.summary_style}    # {' | '.join(SUMMARY_STYLES)} (top header layout)")
    lines.append(f"  group_by_node: {b(cfg.group_by_node)}   # group pods under their node header rows")
    lines.append(f"  name_width: {cfg.name_width}           # NODE/POD column width in cells (drag its right edge to resize; {NAME_WIDTH_MIN}..{NAME_WIDTH_MAX})")
    lines.append(f"  remember_profile_per_context: {b(cfg.remember_profile_per_context)}  # persist the sidebar PROFILE pick, keyed by kube context")
    lines.append("")
    lines.append("cluster:")
    ns = ", ".join(q(n) for n in cfg.namespaces) if cfg.namespaces else ""
    lines.append(f"  namespaces: [{ns}]   # namespaces to watch (CSV / list)")
    lines.append(f"  context: {q(cfg.context)}             # kubeconfig context; \"\" = current")
    lines.append("")
    lines.append("filters:                  # adjust which pods the table shows")
    lines.append('  name_filter: ""        # transient live search is not persisted')
    lines.append(f"  hide_completed: {b(cfg.hide_completed)}   # drop Succeeded/Completed pods")
    lines.append(f"  only_problems: {b(cfg.only_problems)}    # only non-Running / restarts>0 / oom")
    lines.append("")
    lines.append("thresholds:               # OK/Warn/Crit coloring (percent)")
    lines.append(f"  cpu_warn: {cfg.cpu_warn}            # CPU warn %")
    lines.append(f"  cpu_crit: {cfg.cpu_crit}            # CPU crit %")
    lines.append(f"  mem_warn: {cfg.mem_warn}            # MEM warn %")
    lines.append(f"  mem_crit: {cfg.mem_crit}            # MEM crit %")
    lines.append(f"  pvc_warn: {cfg.pvc_warn}            # PVC warn %")
    lines.append(f"  pvc_crit: {cfg.pvc_crit}            # PVC crit %")
    lines.append("")
    lines.append("panels:                   # show/hide each dashboard panel")
    lines.append(f"  summary: {b(cfg.show_summary)}         # top aggregate counter bar")
    lines.append(f"  trends: {b(cfg.show_trends)}          # CPU/MEM trend meters")
    lines.append(f"  podtable: {b(cfg.show_podtable)}        # main node/pod table")
    lines.append(f"  events: {b(cfg.show_events)}          # warning events panel")
    lines.append(f"  pvc: {b(cfg.show_pvc)}             # cluster-wide PVC list panel (storage is also shown per-pod)")
    lines.append(f"  alerts: {b(cfg.show_alerts)}          # AlertManager alerts panel (needs probes.alertmanager_url)")
    lines.append(f"  health: {b(cfg.show_health)}          # workload health row (needs probes.health_probes)")
    lines.append(f"  keys: {b(cfg.show_keys)}            # context-sensitive key hints in the sidebar")
    lines.append("")
    lines.append("probes:                   # cluster-linked HTTP probes (opt-in; stdlib urllib)")
    lines.append(f"  alertmanager_url: {q(cfg.alertmanager_url)}   # AlertManager /api/v2/alerts URL; \"\" = alerts panel hidden")
    if cfg.health_probes:
        lines.append("  health_probes:          # each scrapes a URL, extracts fields via regex (group 1)")
        for hp in cfg.health_probes:
            lines.append(f"    - name: {q(hp.get('name', ''))}")
            lines.append(f"      url: {q(hp.get('url', ''))}")
            flds = hp.get("fields", {}) or {}
            if flds:
                lines.append("      fields:")
                for label, pat in flds.items():
                    # q() escapes quotes/backslashes inside the regex — a
                    # pattern containing a quote used to corrupt the whole file
                    lines.append(f"        {q(label)}: {q(pat)}")
            else:
                lines.append("      fields: {}")
    else:
        lines.append("  health_probes: []       # list of {name, url, fields:{label: regex}}; [] = health row hidden")
    lines.append("")
    lines.append("# columns: ordered list of VISIBLE table columns. Reorder/remove")
    lines.append("# to customise; available keys (default-visible marked '*'):")
    for key in _DEFAULT_COLUMN_ORDER:
        spec = reg[key]
        star = "*" if spec.default_visible else " "
        lines.append(f"#   {star} {key:<12} {spec.help}")
    lines.append("columns:")
    for key in cfg.visible_columns():
        lines.append(f"  - {key}")
    lines.append("")
    return "\n".join(lines) + "\n"
