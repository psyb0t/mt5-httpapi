import argparse
import logging
import os
import re
from datetime import datetime

import MetaTrader5 as mt5

from runtime_durations import (
    calendar_wait_seconds,
    parse_duration_to_seconds,
)

from mt5api import terminal_mcp
from mt5api.clock_rules import (
    HOUR,
    MAX_OFFSET_HOURS,
    MIN_OFFSET_HOURS,
    OffsetSpan,
    parse_rule,
)

HOST = "0.0.0.0"

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(PACKAGE_DIR)
CONFIG_YAML = os.path.join(BASE_DIR, "config", "config.yaml")
BROKERS_DIR = os.path.join(BASE_DIR, "terminals")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
DEFAULT_BACKTEST_TIMEOUT = "6h"
DEFAULT_INSTANCE = "default"


def load_yaml_config():
    """Read config.yaml. Returns {} if missing or unparseable.

    yaml import is deferred so module import doesn't blow up in
    environments where pyyaml isn't installed yet (start.bat installs
    it before launching the API process).
    """
    try:
        import yaml
    except ImportError:
        return {}
    if not os.path.exists(CONFIG_YAML):
        return {}
    try:
        with open(CONFIG_YAML, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def _parse_args():
    parser = argparse.ArgumentParser(description="MT5 HTTP API")
    parser.add_argument("--broker", default=None)
    parser.add_argument("--account", default=None)
    parser.add_argument("--instance", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument(
        "--utc-offset",
        default=None,
        dest="utc_offset",
        help="Broker's UTC offset as a duration string ('3h', '3h30m', "
             "'-2h', '0', '90m'), or 'auto' to measure it from live ticks. "
             "MT5 returns timestamps in broker wall-clock time disguised as "
             "unix UTC; this offset normalizes them to real UTC on the wire. "
             "Negative values are allowed for west-of-UTC brokers.",
    )
    parser.add_argument(
        "--mode",
        default=None,
        choices=["live", "backtest"],
        help="Terminal role. 'live' (default) initializes the MT5 SDK and "
             "runs the monitor; 'backtest' skips both so this process can "
             "spawn terminal64.exe /portable subprocesses against the same "
             "data dir without hitting MT5's single-instance lock.",
    )
    args, _ = parser.parse_known_args()
    return args


def normalize_instance(value):
    if value in (None, ""):
        return DEFAULT_INSTANCE
    return str(value).strip() or DEFAULT_INSTANCE


def match_terminal_config(terms, broker=None, account=None, instance=None):
    wanted_instance = normalize_instance(instance) if instance is not None else None
    for terminal in terms:
        # str() on both sides: an unquoted MT5 login in config.yaml is an int,
        # while start.bat passes it on the command line as a string.
        if broker is not None and str(terminal.get("broker")) != str(broker):
            continue
        if account is not None and str(terminal.get("account", "")) != str(account):
            continue
        terminal_instance = normalize_instance(terminal.get("instance"))
        if wanted_instance is not None and terminal_instance != wanted_instance:
            continue
        return {
            "broker": terminal.get("broker", "default"),
            "account": terminal.get("account", ""),
            "instance": terminal_instance,
            "port": terminal.get("port"),
            "utc_offset": terminal.get("utc_offset", "0"),
            "broker_clock": terminal.get("broker_clock"),
            "offset_periods": terminal.get("offset_periods", []),
            "mode": (terminal.get("mode") or "live"),
            "symbol_suffix": terminal.get("symbol_suffix"),
            "chartctl": terminal.get("chartctl"),
            "files": terminal.get("files"),
            MAX_BARS_KEY: terminal.get(MAX_BARS_KEY),
        }
    return None


MODE_LIVE = "live"
MODE_BACKTEST = "backtest"


def normalize_mode(raw) -> str:
    """The process mode: backtest, or live for anything else, including a
    missing value."""
    mode = str(raw or "").strip().lower()
    return mode if mode == MODE_BACKTEST else MODE_LIVE


def feature_block(raw) -> dict:
    """An opt-in feature block from config.yaml as a mapping.

    ``chartctl: true`` and ``files: true`` are accepted as shorthand for
    ``{enabled: true}``. Anything that is neither a bool nor a mapping counts
    as disabled: this module is imported by the whole API, so a malformed
    optional block must not stop trading.
    """
    if isinstance(raw, bool):
        return {"enabled": raw}
    if isinstance(raw, dict):
        return raw
    return {}


def chartctl_enabled(mode: str, chartctl_block, terminal_override) -> bool:
    """Whether a terminal serves Chart Deployments: a live-mode process, the
    global ``chartctl.enabled`` flag, and no per-terminal ``chartctl: false``.
    mcpunifier/config.py applies the same rule to the same config.yaml."""
    return (
        mode == MODE_LIVE
        and bool(feature_block(chartctl_block).get("enabled", False))
        and terminal_override is not False
    )


def files_enabled(files_block, terminal_override) -> bool:
    """Whether a terminal serves the file API (/files, /compile/files): the
    global ``files.enabled`` flag and no per-terminal ``files: false``. Any
    process mode. mcpunifier/config.py applies the same rule."""
    return (
        bool(feature_block(files_block).get("enabled", False))
        and terminal_override is not False
    )


#: config.yaml key, top level and per terminal, for the terminal's "Max bars in
#: chart", which scripts/config_helper.py write_ini writes as [Charts] MaxBars.
MAX_BARS_KEY = "max_bars"
#: The MT5 manual (Tools > Options > Charts) says the field's minimum is 5000.
MAX_BARS_MIN = 5000
#: TERMINAL_MAXBARS is an MQL5 int (CTerminalInfo::MaxBars returns int), so a
#: larger value cannot be represented by the terminal.
MAX_BARS_MAX = 2**31 - 1


def _max_bars_value(raw):
    """A max_bars value as an int, or None when it is not a whole number
    between MAX_BARS_MIN and MAX_BARS_MAX. bool is refused even though it is
    an int subclass: `max_bars: true` is a typo, not 1."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and re.fullmatch(r"\s*\d+\s*", raw):
        value = int(raw)
    else:
        return None
    if value < MAX_BARS_MIN or value > MAX_BARS_MAX:
        return None
    return value


def max_bars_setting(global_raw, terminal_entry):
    """This terminal's max_bars as (value, warnings). value is None when
    neither the terminal nor the top level sets a valid one, and then the
    terminal keeps MT5's own default. A terminal's own value wins over the top
    level; an invalid one is reported and falls back to the top level, and an
    invalid top level falls back to unset, so a typo never stops a boot.
    Same rule as scripts/config_helper.py max_bars_setting, which writes the
    value into mt5start.ini; that script cannot import this module."""
    warnings = []
    candidates = []
    if isinstance(terminal_entry, dict) and terminal_entry.get(MAX_BARS_KEY) is not None:
        candidates.append(("terminal " + MAX_BARS_KEY, terminal_entry.get(MAX_BARS_KEY)))
    if global_raw is not None:
        candidates.append((MAX_BARS_KEY, global_raw))
    for label, raw in candidates:
        value = _max_bars_value(raw)
        if value is not None:
            return value, warnings
        warnings.append(
            f"{label}={raw!r} is not a whole number from {MAX_BARS_MIN} to "
            f"{MAX_BARS_MAX}; ignored"
        )
    return None, warnings


#: config.yaml key, top level and per terminal, for the terminal's notification
#: settings. Each channel is a key under it; push is the only one so far.
NOTIFICATIONS_KEY = "notifications"
PUSH_KEY = "push"
PUSH_IDS_FIELD = "metaquotes_ids"
#: "Notifications from the local terminal": what EAs and alerts send with
#: SendNotification.
PUSH_TERMINAL_FIELD = "terminal"
#: "Notifications from the trade server": the broker pushes deals, orders and
#: balance changes of the account itself, also while the terminal is down.
PUSH_TRADE_SERVER_FIELD = "trade_server"
#: The MT5 manual (Tools > Options > Notifications) allows up to four
#: MetaQuotes IDs, separated by commas.
PUSH_MAX_IDS = 4
_PUSH_ID_RE = re.compile(r"[A-Za-z0-9]{4,32}")


def _push_ids(raw) -> tuple[list[str], list[str]]:
    """The MetaQuotes IDs of a push block as (ids, warnings). A list or one
    comma-separated string; an ID that is not 4 to 32 letters and digits is
    dropped, and so is any past the fourth."""
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return [], [f"{NOTIFICATIONS_KEY}.{PUSH_KEY}.{PUSH_IDS_FIELD} is not a list; ignored"]
    ids: list[str] = []
    warnings: list[str] = []
    for item in raw:
        text = str(item).strip() if isinstance(item, (str, int)) else ""
        if not _PUSH_ID_RE.fullmatch(text):
            warnings.append(f"MetaQuotes ID {item!r} is not 4 to 32 letters and digits; ignored")
            continue
        if text in ids:
            continue
        ids.append(text)
    if len(ids) > PUSH_MAX_IDS:
        warnings.append(
            f"MT5 takes at most {PUSH_MAX_IDS} MetaQuotes IDs; "
            f"only the first {PUSH_MAX_IDS} are used"
        )
        ids = ids[:PUSH_MAX_IDS]
    return ids, warnings


def _push_block(notifications_raw):
    """The push block of a notifications block: a mapping, False when push is
    turned off, or None when it is not set."""
    if notifications_raw is False:
        return False
    if not isinstance(notifications_raw, dict):
        return None
    push = notifications_raw.get(PUSH_KEY)
    if push is False:
        return False
    if isinstance(push, dict):
        return push
    return None


def push_notifications_setting(global_raw, terminal_entry):
    """This terminal's push notification settings as (setting, warnings).

    setting is None when push is off for this terminal, else
    {"metaquotes_ids": [...], "terminal": bool, "trade_server": bool}.
    The top-level ``notifications.push`` block applies to every terminal. A
    terminal's own ``notifications: false`` or ``notifications.push: false``
    turns it off there, and a terminal's ``notifications.push`` mapping
    overrides the top-level keys it names. Push needs at least one valid ID;
    both sources default to on. A malformed block is reported and treated as
    unset, so a typo never stops a boot."""
    warnings: list[str] = []
    top = _push_block(global_raw)
    own = None
    if isinstance(terminal_entry, dict):
        own = _push_block(terminal_entry.get(NOTIFICATIONS_KEY))
    if own is False:
        return None, warnings
    merged = dict(top) if isinstance(top, dict) else {}
    if isinstance(own, dict):
        merged.update(own)
    if not merged:
        return None, warnings
    ids, id_warnings = _push_ids(merged.get(PUSH_IDS_FIELD))
    warnings.extend(id_warnings)
    if not ids:
        warnings.append(
            f"{NOTIFICATIONS_KEY}.{PUSH_KEY} has no valid MetaQuotes ID; push stays off"
        )
        return None, warnings
    setting = {PUSH_IDS_FIELD: ids}
    for field in (PUSH_TERMINAL_FIELD, PUSH_TRADE_SERVER_FIELD):
        value = merged.get(field, True)
        if not isinstance(value, bool):
            warnings.append(
                f"{NOTIFICATIONS_KEY}.{PUSH_KEY}.{field}={value!r} is not true or false; "
                "using true"
            )
            value = True
        setting[field] = value
    return setting, warnings


def terminal_dir_candidates(brokers_dir, broker, account="", instance=DEFAULT_INSTANCE):
    candidates = []
    normalized_instance = normalize_instance(instance)
    if account:
        candidates.append(
            os.path.join(brokers_dir, broker, account, normalized_instance, "terminal64.exe")
        )
        candidates.append(os.path.join(brokers_dir, broker, account, "terminal64.exe"))
    candidates.append(os.path.join(brokers_dir, broker, "base", "terminal64.exe"))
    return candidates


def make_identity(broker, account="", instance=DEFAULT_INSTANCE):
    normalized_instance = normalize_instance(instance)
    if account:
        return f"{broker}/{account}/{normalized_instance}"
    return broker


def load_terminal_config():
    """Find this terminal's settings, or the first entry for a direct launch."""
    cfg = load_yaml_config()
    terms = cfg.get("terminals") or []
    if _args.broker or _args.account or _args.instance:
        match = match_terminal_config(
            terms,
            broker=_args.broker,
            account=_args.account,
            instance=_args.instance,
        )
        if match:
            return match
        # A partial match must not borrow a different account's clock.
        return {"mode": "live"}
    if terms:
        return match_terminal_config(terms) or {
            "broker": "default",
            "account": "",
            "instance": DEFAULT_INSTANCE,
            "mode": "live",
        }
    return {
        "broker": "default",
        "account": "",
        "instance": DEFAULT_INSTANCE,
        "mode": "live",
    }


_args = _parse_args()
_terminal_config = load_terminal_config()

BROKER = _args.broker or _terminal_config.get("broker", "default")
ACCOUNT = _args.account or _terminal_config.get("account", "")
INSTANCE = normalize_instance(_args.instance or _terminal_config.get("instance"))
PORT = _args.port or _terminal_config.get("port") or 6542
API_TOKEN = _args.token or os.environ.get("API_TOKEN", "")

# ── Compile endpoint (POST /compile) ─────────────────────────────
# A SECOND credential that opens /compile and nothing else. The existing
# API_TOKEN unlocks order placement, position management and terminal restart;
# a caller that only compiles must not hold that. server.py
# enforces the split: API_TOKEN works everywhere, COMPILE_API_TOKEN works only
# on /compile.
_compile_cfg = load_yaml_config()


def _compile_setting(env_name, yaml_name, default=""):
    """Env wins, then config.yaml, then the default -- the same precedence the
    rest of this file uses for tokens and timeouts."""
    value = os.environ.get(env_name)
    if value not in (None, ""):
        return value
    value = _compile_cfg.get(yaml_name)
    if value not in (None, ""):
        return str(value)
    return default


COMPILE_API_TOKEN = _compile_setting("COMPILE_API_TOKEN", "compile_api_token")

# Compiles run in a DEDICATED terminal directory, never a broker terminal.
# MetaEditor is independent of terminal64.exe, so this is not about the
# compiler colliding with a running terminal - it is about not putting write
# traffic and a temp tree inside a directory a live terminal or a running
# tester owns. metaquotes/base is the natural pick: it ships MetaEditor64.exe
# and no instance runs a terminal out of it.
COMPILE_TERMINAL_DIR = _compile_setting(
    "COMPILE_TERMINAL_DIR", "compile_terminal_dir"
) or os.path.join(BROKERS_DIR, "metaquotes", "base")
COMPILE_METAEDITOR = os.path.join(COMPILE_TERMINAL_DIR, "MetaEditor64.exe")

# Passed to MetaEditor as /inc:. This is the MQL5 directory (the PARENT of
# Include), because that is what /inc: expects - `#include <Foo.mqh>` resolves
# to <inc>/Include/Foo.mqh.
COMPILE_INCLUDE_DIR = _compile_setting(
    "COMPILE_INCLUDE_DIR", "compile_include_dir"
) or os.path.join(COMPILE_TERMINAL_DIR, "MQL5")

# Per-request temp directories live here, not in the Windows user temp, so a
# crashed process leaves its debris somewhere visible and prunable.
COMPILE_WORK_DIR = _compile_setting(
    "COMPILE_WORK_DIR", "compile_work_dir"
) or os.path.join(BASE_DIR, "logs", "compile-work")

# Optional local mirror of the compile toolchain.
#
# When the terminal directory sits on a network or host-shared mount, the cost
# of a compile is dominated by dragging MetaEditor across it, not by compiling:
# measured on a docker-hosted Windows VM with the terminals on a 9p share, a
# compile MetaEditor itself timed at 4.1s took 29s wall-clock, every time --
# the page cache does not save you.
#
# Point this at a path on the VM's own disk and the toolchain (MetaEditor, its
# Config, and the include tree) is mirrored there once per process, then
# compiled from local disk. Empty = disabled, which is the right default for
# any install whose terminals are already local.
COMPILE_LOCAL_CACHE = _compile_setting("COMPILE_LOCAL_CACHE", "compile_local_cache")

# Comma-separated globs naming headers whose INDIVIDUAL digests are reported
# alongside the whole-tree include_hash, matched against paths relative to the
# include root (e.g. "MyLib*.mqh, Trade/Trade.mqh").
#
# The tree hash alone tells a caller that SOMETHING under /inc: moved, which is
# all that is needed to detect drift. It cannot say what: an upgrade of the
# stock MQL5 library looks identical to an edit of the caller's own shared
# header, and those have opposite correct responses - the first needs no
# rebuild at all, the second needs every dependent artifact rebuilt. Naming the
# few headers a caller actually owns lets them tell those apart.
#
# Empty = omit the field entirely. Deliberately not defaulted to the whole
# tree: ~260 digests per response is a payload, not an answer.
COMPILE_INCLUDE_DIGESTS = _compile_setting(
    "COMPILE_INCLUDE_DIGESTS", "compile_include_digests"
)

UTC_OFFSET_RAW = (
    _args.utc_offset if _args.utc_offset is not None
    else os.environ.get("UTC_OFFSET", _terminal_config.get("utc_offset", ""))
)
# `utc_offset: auto` makes mt5api.broker_clock measure the offset from live
# ticks; UTC_OFFSET_SECONDS is then only the starting value (0) until a saved
# or measured value replaces it. Read the live value through
# broker_clock.offset_seconds(), never these constants.
UTC_OFFSET_AUTO_VALUE = "auto"
UTC_OFFSET_AUTO = str(UTC_OFFSET_RAW).strip().lower() == UTC_OFFSET_AUTO_VALUE
UTC_OFFSET_SECONDS = 0 if UTC_OFFSET_AUTO else parse_duration_to_seconds(UTC_OFFSET_RAW)
UTC_OFFSET_HOURS = UTC_OFFSET_SECONDS / 3600.0


def parse_clock_config(terminal):
    """Parse explicit broker clocks and disjoint half-open UTC overrides."""
    name = terminal.get("broker_clock")
    rule = None if name is None else parse_rule(name)
    periods = []
    for period in terminal.get("offset_periods", []):
        bounds = [datetime.fromisoformat(period[key]) for key in ("from", "to")]
        if any(value.utcoffset() is None or value.utcoffset().total_seconds() or value.microsecond
               for value in bounds):
            raise ValueError("offset periods require whole-second UTC bounds")
        start, end = (int(value.timestamp()) for value in bounds)
        offset = period["offset_seconds"]
        if type(offset) is not int or not MIN_OFFSET_HOURS * HOUR <= offset <= MAX_OFFSET_HOURS * HOUR:
            raise ValueError("invalid broker UTC offset")
        if end <= start or (periods and start <= periods[-1].end):
            raise ValueError("offset periods must be sorted and disjoint")
        periods.append(OffsetSpan(start, end - 1, offset))
    return rule, tuple(periods)


try:
    BROKER_CLOCK_RULE, BROKER_OFFSET_PERIODS = parse_clock_config(_terminal_config)
except (KeyError, TypeError, ValueError, OverflowError, OSError):
    logging.getLogger("mt5api").warning("Invalid broker_clock or offset_periods configuration")
    BROKER_CLOCK_RULE, BROKER_OFFSET_PERIODS = None, ()
    BROKER_CLOCK_CONFIG_VALID = False
else:
    BROKER_CLOCK_CONFIG_VALID = True
_BACKTEST_TIMEOUT_ENV = os.environ.get("BACKTEST_TIMEOUT")
_BACKTEST_TIMEOUT_CONFIG = load_yaml_config().get("backtest_timeout")
BACKTEST_TIMEOUT_RAW = next(
    (
        value
        for value in (_BACKTEST_TIMEOUT_ENV, _BACKTEST_TIMEOUT_CONFIG)
        if value not in (None, "")
    ),
    DEFAULT_BACKTEST_TIMEOUT,
)
BACKTEST_TIMEOUT = BACKTEST_TIMEOUT_RAW
BACKTEST_TIMEOUT_SECONDS = parse_duration_to_seconds(BACKTEST_TIMEOUT)

# Upper bound on the per-request 'timeout' form field. Without a cap, a
# caller-supplied timeout (e.g. a typo like '999999h') holds RUN_LOCK for
# that entire duration, blocking every other backtest against this terminal.
_BACKTEST_MAX_TIMEOUT_ENV = os.environ.get("BACKTEST_MAX_TIMEOUT")
BACKTEST_MAX_TIMEOUT_SECONDS = parse_duration_to_seconds(
    _BACKTEST_MAX_TIMEOUT_ENV if _BACKTEST_MAX_TIMEOUT_ENV not in (None, "") else "48h"
)

# Startup backtest-cleanup windows. sweep_orphans() only inspects state files
# touched within the lookback: a live job rewrites its file on every state
# transition and a run is bounded by its timeout, so anything older than the
# window is dead history and needs no sweep. prune_old_jobs() retires terminal
# (completed/failed) jobs older than the retention window so the shared
# backtest-jobs dir — every backtest API on a VM points at it — cannot grow
# without bound and make every boot's directory scan slower.
_SWEEP_LOOKBACK_ENV = os.environ.get("BACKTEST_SWEEP_LOOKBACK")
BACKTEST_SWEEP_LOOKBACK_SECONDS = parse_duration_to_seconds(
    _SWEEP_LOOKBACK_ENV if _SWEEP_LOOKBACK_ENV not in (None, "") else "24h"
)
_JOB_RETENTION_ENV = os.environ.get("BACKTEST_JOB_RETENTION")
BACKTEST_JOB_RETENTION_SECONDS = parse_duration_to_seconds(
    _JOB_RETENTION_ENV if _JOB_RETENTION_ENV not in (None, "") else "30d"
)
_MODE_RAW = (_args.mode or _terminal_config.get("mode") or os.environ.get("MT5_MODE") or "live")
MODE = normalize_mode(_MODE_RAW)
def _setting_warning(msg, *args):
    # mt5api.logger imports this module, so it cannot be used here yet.
    # Nothing has configured logging this early, so logging's last-resort
    # handler prints the warning to stderr, which is the API's own log.
    logging.getLogger("mt5api.config").warning(msg, *args)


def _symbol_cache_max_age():
    """Finite trust window for the persisted broker symbol list, in seconds.

    A bare number is seconds (604800 = one week); a string may carry units
    ("7d", "12h", "90m"). Zero, a negative or an unparseable value falls back
    to the default with a warning instead of stopping startup, since config.py
    is imported by the whole API.
    """
    raw = os.environ.get("SYMBOL_CACHE_MAX_AGE") or load_yaml_config().get(
        "symbol_cache_max_age"
    )
    default = 7 * 24 * 3600
    if raw in (None, ""):
        return default
    text = str(raw).strip()
    try:
        # parse_duration_to_seconds reads a bare number as hours, which suits
        # broker offsets but not a cache lifetime, so bare numbers stop here.
        parsed = int(text) if re.fullmatch(r"[+-]?\d+", text) else parse_duration_to_seconds(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or parsed <= 0:
        _setting_warning(
            "symbol_cache_max_age=%r is not a positive duration "
            "(seconds, or e.g. '7d'); using the default %ds", raw, default,
        )
        return default
    return parsed


SYMBOL_CACHE_MAX_AGE_SECONDS = _symbol_cache_max_age()


def _positive_int_setting(env_name, yaml_key, default):
    """A positive integer setting; anything else falls back to the default.

    Zero, a negative or a non-integer is logged and replaced by the default
    rather than clamped: clamping 0 to 1 turned a byte cap into a one-byte
    limit that refused every request. Nor does it stop startup, since
    config.py is imported by the whole API.

    Environment overrides the top-level config.yaml key, matching
    _symbol_cache_max_age above.
    """
    raw = os.environ.get(env_name) or load_yaml_config().get(yaml_key)
    if raw in (None, ""):
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        value = None
    if value is None or value < 1:
        _setting_warning(
            "%s=%r is not a positive integer; using the default %d",
            env_name, raw, default,
        )
        return default
    return value


# ── POST /compile limits ─────────────────────────────────────────
# Like the settings above, a bad value is logged and replaced by the default;
# it never stops the API, since trading imports this module too.

COMPILE_TIMEOUT_DEFAULT_SECONDS = 30

# MetaEditor compiles are seconds; anything approaching the ceiling means
# something is wrong, and holding the connection longer does not help the
# caller.
COMPILE_TIMEOUT_CEILING_SECONDS = 60


def _compile_timeout():
    """Per-compile deadline in seconds: a bare number is seconds, or e.g. "45s".

    Zero, a negative or an unparseable value falls back to the default with a
    warning; a value above the ceiling is lowered to it, also with a warning.
    """
    raw = _compile_setting("COMPILE_TIMEOUT", "compile_timeout")
    default = COMPILE_TIMEOUT_DEFAULT_SECONDS
    if raw in (None, ""):
        return default
    text = str(raw).strip()
    try:
        # parse_duration_to_seconds reads a bare number as hours (it was
        # written for broker offsets), so COMPILE_TIMEOUT=10 would mean ten
        # hours. Bare numbers are seconds here.
        parsed = int(text) if re.fullmatch(r"[+-]?\d+", text) else parse_duration_to_seconds(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or parsed <= 0:
        _setting_warning(
            "compile_timeout=%r is not a positive duration (seconds, or e.g. "
            "'45s'); using the default %ds", raw, default,
        )
        return default
    if parsed > COMPILE_TIMEOUT_CEILING_SECONDS:
        _setting_warning(
            "compile_timeout=%r is above the %ds ceiling; using %ds",
            raw, COMPILE_TIMEOUT_CEILING_SECONDS, COMPILE_TIMEOUT_CEILING_SECONDS,
        )
        return COMPILE_TIMEOUT_CEILING_SECONDS
    return int(parsed)


COMPILE_TIMEOUT_SECONDS = _compile_timeout()

# Per-request caps for /compile, so one authenticated request cannot consume
# unbounded disk (the source is written to a temp dir), memory (the .ex5 is
# read back whole), or response bandwidth (it is base64-encoded into the JSON
# body). Checked before the write and before the read respectively - see
# handlers/compile.py. Documented in docs/compiling.md.
COMPILE_MAX_SOURCE_BYTES = _positive_int_setting(
    "COMPILE_MAX_SOURCE_BYTES", "compile_max_source_bytes", 2 * 1024 * 1024
)
COMPILE_MAX_EX5_BYTES = _positive_int_setting(
    "COMPILE_MAX_EX5_BYTES", "compile_max_ex5_bytes", 16 * 1024 * 1024
)


# Per-request caps for POST /symbols/import. Without them one authenticated
# request could hand the JSON parser an unbounded body, then persist the result
# into <terminal>/mt5api-symbols.json — a file the backtest INI builder reads
# and parses on every run, inside a Windows VM with a fixed disk. All three are
# checked in handlers/symbols.py BEFORE the resource they bound is spent.
#
# SYMBOL_IMPORT_MAX_BODY_BYTES (2 MiB): refused from the declared
#   Content-Length, before request.get_json() pulls the body into memory. Sized
#   to comfortably admit the largest legitimate payload — the count cap times
#   the length cap plus JSON quoting is ~1.4 MB — while keeping a single
#   request inside what the VM can buffer without paging.
# SYMBOL_IMPORT_MAX_SYMBOLS (20000): no MT5 broker publishes anything close.
#   The widest books seen in this fleet are low thousands (Eightcap Global:
#   841), so this is ~20x the real maximum: generous enough that no broker's
#   full book is ever refused, small enough to bound the dedupe/sort and the
#   cache file.
# SYMBOL_IMPORT_MAX_SYMBOL_LENGTH (64): MT5 itself caps a symbol name at 31
#   characters (CustomSymbolCreate), and real broker names run to ~15
#   ("USDCNH.raw_ecn"). Double the platform's own limit leaves room for any
#   suffix convention while rejecting the megabyte "symbol" that motivated
#   this cap. Applied to the NORMALIZED (stripped) name, which is what
#   actually reaches the cache.
SYMBOL_IMPORT_MAX_BODY_BYTES = _positive_int_setting(
    "SYMBOL_IMPORT_MAX_BODY_BYTES", "symbol_import_max_body_bytes", 2 * 1024 * 1024
)
SYMBOL_IMPORT_MAX_SYMBOLS = _positive_int_setting(
    "SYMBOL_IMPORT_MAX_SYMBOLS", "symbol_import_max_symbols", 20000
)
SYMBOL_IMPORT_MAX_SYMBOL_LENGTH = _positive_int_setting(
    "SYMBOL_IMPORT_MAX_SYMBOL_LENGTH", "symbol_import_max_symbol_length", 64
)

SYMBOL_SUFFIX_CONFIGURED = "symbol_suffix" in _terminal_config
_SYMBOL_SUFFIX_RAW = _terminal_config.get("symbol_suffix")
SYMBOL_SUFFIX = "" if _SYMBOL_SUFFIX_RAW is None else str(_SYMBOL_SUFFIX_RAW)

# Technical analysis (TA) sidecar. It shares the VM container's network
# namespace with no published port; from inside the Windows VM the dockurr
# gateway address 20.20.20.1 reaches the sidecar bound to 0.0.0.0:8000.
TA_KEY = "ta"
#: Deprecated config.yaml block, read when `ta:` does not set the value.
TA_LEGACY_KEY = "wickworks"
TA_ENGINE_BLOOD_WICKS = "blood-wicks"
#: Deprecated engine. Also the engine of a config that names none, so an
#: upgrade never swaps the sidecar an install was set up with.
TA_ENGINE_WICKWORKS = "wickworks"
TA_ENGINE_OFF = "off"
TA_ENGINES = (TA_ENGINE_BLOOD_WICKS, TA_ENGINE_WICKWORKS, TA_ENGINE_OFF)
TA_DEFAULT_URL = "http://20.20.20.1:8000/"
TA_DEFAULT_TIMEOUT = "30s"
TA_DEFAULT_TIMEOUT_SECONDS = 30
#: Environment overrides, the current name first, then the deprecated one.
TA_URL_ENV = ("TA_URL", "WICKWORKS_URL")
TA_TIMEOUT_ENV = ("TA_TIMEOUT", "WICKWORKS_TIMEOUT")


def ta_settings(cfg, environ):
    """The TA sidecar settings as (engine, url, timeout_seconds, warnings).

    `ta:` in config.yaml wins over the deprecated `wickworks:` block, and
    TA_URL / TA_TIMEOUT win over the deprecated WICKWORKS_URL /
    WICKWORKS_TIMEOUT. Every deprecated source that supplies a value, and the
    deprecated wickworks engine, adds a warning. An unknown engine falls back
    to wickworks with a warning, so a typo never stops trading. Same engine
    rule as ta_engine_setting in scripts/config_helper.py, which picks the
    sidecar image; that script cannot import this module."""
    warnings = []
    ta_block = cfg.get(TA_KEY) if isinstance(cfg.get(TA_KEY), dict) else {}
    legacy = cfg.get(TA_LEGACY_KEY) if isinstance(cfg.get(TA_LEGACY_KEY), dict) else {}

    def pick(field, env_names, default):
        for index, name in enumerate(env_names):
            value = environ.get(name)
            if not value:
                continue
            if index > 0:
                warnings.append(f"{name} is deprecated; use {env_names[0]}")
            return value
        if ta_block.get(field):
            return ta_block[field]
        if legacy.get(field):
            warnings.append(
                f"config.yaml {TA_LEGACY_KEY}.{field} is deprecated; use {TA_KEY}.{field}"
            )
            return legacy[field]
        return default

    url = pick("url", TA_URL_ENV, TA_DEFAULT_URL)
    timeout_raw = pick("timeout", TA_TIMEOUT_ENV, TA_DEFAULT_TIMEOUT)
    timeout = parse_duration_to_seconds(timeout_raw) or TA_DEFAULT_TIMEOUT_SECONDS

    engine = str(ta_block.get("engine") or TA_ENGINE_WICKWORKS).strip().lower()
    if engine not in TA_ENGINES:
        warnings.append(
            f"{TA_KEY}.engine={engine!r} is not one of {', '.join(TA_ENGINES)}; "
            f"using {TA_ENGINE_WICKWORKS}"
        )
        engine = TA_ENGINE_WICKWORKS
    if engine == TA_ENGINE_WICKWORKS:
        warnings.append(
            f"the {TA_ENGINE_WICKWORKS} TA engine is deprecated; "
            f"set {TA_KEY}.engine: {TA_ENGINE_BLOOD_WICKS}"
        )
    return engine, url, timeout, warnings


TA_ENGINE, TA_URL, TA_TIMEOUT_SECONDS, _ta_warnings = ta_settings(
    load_yaml_config(), os.environ
)
for _ta_warning in _ta_warnings:
    _setting_warning("%s", _ta_warning)
TA_ENABLED = TA_ENGINE != TA_ENGINE_OFF

# Resolve TERMINAL_PATH: account-specific copy first, then base install
_candidates = terminal_dir_candidates(BROKERS_DIR, BROKER, ACCOUNT, INSTANCE)

TERMINAL_PATH = _candidates[0]
for _c in _candidates:
    if os.path.exists(_c):
        TERMINAL_PATH = _c
        break

TERMINAL_DIR = os.path.dirname(TERMINAL_PATH)
INI_FILE = os.path.join(TERMINAL_DIR, "mt5start.ini")
CALENDAR_COLD_WAIT_SECONDS = calendar_wait_seconds(load_yaml_config())


# Chart Deployments (chartctl) — live-mode only feature. Global default from
# config.yaml `chartctl:` block; per-terminal `chartctl: false` in terminals[]
# overrides it. Backtest-mode terminals never enable it: there is no running
# terminal64.exe to manage charts on.
_chartctl_cfg = feature_block(load_yaml_config().get("chartctl"))
# Opt-IN. Defaulting this on would auto-attach the loader EA to every live
# terminal of any install that upgraded without asking for it - a fleet-wide
# behaviour change nobody opted into. Absent chartctl block = unchanged API.
CHARTCTL_ENABLED = chartctl_enabled(
    MODE,
    _chartctl_cfg,
    _terminal_config.get("chartctl"),
)
def _chartctl_seconds(raw, default_text: str, floor: int) -> int:
    """A duration from the chartctl block, never below `floor`.

    `or <default>` already covers absent and zero, but NOT negative:
    parse_duration_to_seconds accepts "-5s" on purpose, because west-of-UTC
    broker offsets need the sign. Without the floor a negative is taken
    literally - a stale window that calls every observation stale, or a hint
    interval that is permanently due. Both present as a broken loader rather
    than as a bad setting.

    Clamped rather than refused, deliberately. This module is imported by the
    whole API, so raising on an optional feature's tuning value would stop
    trading and backtesting too. vm-watchdog makes the opposite call for the
    opposite reason: it holds the Docker socket, so it refuses to start rather
    than run on values nobody chose.
    """
    parsed = parse_duration_to_seconds(str(raw or default_text))
    return max(floor, parsed or parse_duration_to_seconds(default_text))


def _chartctl_bytes(raw, default: int, floor: int) -> int:
    """A byte cap from the chartctl block, never below `floor`.

    A negative cap makes read(cap + 1) return nothing and every upload fail the
    length check, reporting a limit of -1 bytes.
    """
    return max(floor, int(raw or default))


CHARTCTL_RECONCILE_HINT_SECONDS = _chartctl_seconds(
    _chartctl_cfg.get("reconcile_hint_interval"), "5s", 1
)
CHARTCTL_OBSERVED_STALE_SECONDS = _chartctl_seconds(
    _chartctl_cfg.get("observed_stale_after"), "60s", 1
)
CHARTCTL_COMMAND_TIMEOUT_SECONDS = _chartctl_seconds(
    _chartctl_cfg.get("command_timeout"), "30s", 1
)
# Floor of 1 KiB: a cap below that rejects every real .ex5 and .set.
CHARTCTL_MAX_UPLOAD_BYTES = _chartctl_bytes(
    _chartctl_cfg.get("max_upload_bytes"), 16 * 1024 * 1024, 1024
)


def navigator_labels(raw) -> dict[str, list[str]]:
    """chartctl.navigator_labels: translations of the Navigator's "Expert
    Advisors" node and its "Refresh" item, for a terminal not running in
    English. The English labels are always tried after these (winnavigator).
    Anything malformed is dropped with a warning: the Navigator refresh then
    works in English only, and trading is never stopped by this block."""
    out: dict[str, list[str]] = {"expert_advisors": [], "refresh": []}
    if raw in (None, {}):
        return out
    if not isinstance(raw, dict):
        _setting_warning("chartctl.navigator_labels is not a mapping; using English labels only")
        return out
    for key in out:
        value = raw.get(key, [])
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            _setting_warning("chartctl.navigator_labels.%s is not a list of strings; ignored", key)
            continue
        out[key] = [v.strip() for v in value if v.strip()]
    return out


CHARTCTL_NAVIGATOR_LABELS = navigator_labels(_chartctl_cfg.get("navigator_labels"))
# File API: read, write and delete files under this terminal's install
# directory (/files) and the compile tree (/compile/files). Opt-in, like
# chartctl: it reaches everything an expert can, including DLLs in
# MQL5/Libraries. See docs/files.md.
_files_cfg = feature_block(load_yaml_config().get("files"))
FILES_ENABLED = files_enabled(_files_cfg, _terminal_config.get("files"))
# Caps on one PUT ?extract: total unpacked bytes and number of files. Floors
# keep a typo from refusing every archive.
FILES_MAX_EXTRACT_BYTES = _chartctl_bytes(
    _files_cfg.get("max_extract_bytes"), 200 * 1024 * 1024, 1024 * 1024
)
FILES_MAX_EXTRACT_FILES = _chartctl_bytes(
    _files_cfg.get("max_extract_files"), 10000, 1
)

# Turn off MT5's own MCP servers before this terminal launches (see
# mt5api/terminal_mcp.py). Opt-in: an install that never sets it keeps the
# terminals exactly as MetaQuotes ships them.
DISABLE_TERMINAL_MCP = terminal_mcp.wanted(
    load_yaml_config().get(terminal_mcp.CONFIG_KEY),
    _terminal_config,
)

# The "Max bars in chart" this terminal was started with, as config.yaml sets
# it (None: MT5's own default). The terminal itself reports the value it runs
# with as terminal_info().maxbars; GET /symbols/<symbol>/rates names both when
# it refuses a count the terminal cannot serve.
MAX_BARS, _max_bars_warnings = max_bars_setting(
    load_yaml_config().get(MAX_BARS_KEY),
    _terminal_config,
)
for _warning in _max_bars_warnings:
    _setting_warning("%s", _warning)

# Push notification settings for this terminal (None: off). MT5 keeps them only
# until the terminal restarts, so mt5api.chartctl.notifications_apply sets them
# in the Options dialog after every start.
PUSH_NOTIFICATIONS, _push_warnings = push_notifications_setting(
    load_yaml_config().get(NOTIFICATIONS_KEY),
    _terminal_config,
)
for _warning in _push_warnings:
    _setting_warning("%s", _warning)

IDENTITY = make_identity(BROKER, ACCOUNT, INSTANCE)
LOG_DIR = os.path.join(BASE_DIR, "logs")
FULL_LOG = os.path.join(LOG_DIR, "full.log")
BACKTEST_JOB_DIR = os.path.join(LOG_DIR, "backtest-jobs")

TIMEFRAME_MAP = {
    "M1": mt5.TIMEFRAME_M1,
    "M2": mt5.TIMEFRAME_M2,
    "M3": mt5.TIMEFRAME_M3,
    "M4": mt5.TIMEFRAME_M4,
    "M5": mt5.TIMEFRAME_M5,
    "M6": mt5.TIMEFRAME_M6,
    "M10": mt5.TIMEFRAME_M10,
    "M12": mt5.TIMEFRAME_M12,
    "M15": mt5.TIMEFRAME_M15,
    "M20": mt5.TIMEFRAME_M20,
    "M30": mt5.TIMEFRAME_M30,
    "H1": mt5.TIMEFRAME_H1,
    "H2": mt5.TIMEFRAME_H2,
    "H3": mt5.TIMEFRAME_H3,
    "H4": mt5.TIMEFRAME_H4,
    "H6": mt5.TIMEFRAME_H6,
    "H8": mt5.TIMEFRAME_H8,
    "H12": mt5.TIMEFRAME_H12,
    "D1": mt5.TIMEFRAME_D1,
    "W1": mt5.TIMEFRAME_W1,
    "MN1": mt5.TIMEFRAME_MN1,
}

TIMEFRAME_SECONDS = {
    "M1": 60, "M2": 120, "M3": 180, "M4": 240, "M5": 300,
    "M6": 360, "M10": 600, "M12": 720, "M15": 900, "M20": 1200,
    "M30": 1800, "H1": 3600, "H2": 7200, "H3": 10800, "H4": 14400,
    "H6": 21600, "H8": 28800, "H12": 43200, "D1": 86400,
    "W1": 604800, "MN1": 2592000,
}

ORDER_TYPE_MAP = {
    "BUY": mt5.ORDER_TYPE_BUY,
    "SELL": mt5.ORDER_TYPE_SELL,
    "BUY_LIMIT": mt5.ORDER_TYPE_BUY_LIMIT,
    "SELL_LIMIT": mt5.ORDER_TYPE_SELL_LIMIT,
    "BUY_STOP": mt5.ORDER_TYPE_BUY_STOP,
    "SELL_STOP": mt5.ORDER_TYPE_SELL_STOP,
    "BUY_STOP_LIMIT": mt5.ORDER_TYPE_BUY_STOP_LIMIT,
    "SELL_STOP_LIMIT": mt5.ORDER_TYPE_SELL_STOP_LIMIT,
}

FILLING_MAP = {
    "FOK": mt5.ORDER_FILLING_FOK,
    "IOC": mt5.ORDER_FILLING_IOC,
    "RETURN": mt5.ORDER_FILLING_RETURN,
}

TIME_MAP = {
    "GTC": mt5.ORDER_TIME_GTC,
    "DAY": mt5.ORDER_TIME_DAY,
    "SPECIFIED": mt5.ORDER_TIME_SPECIFIED,
    "SPECIFIED_DAY": mt5.ORDER_TIME_SPECIFIED_DAY,
}

# Order types that need a second price: `price` is the stop trigger and
# `stoplimit` the limit order it places. order_send cannot place them without it.
STOP_LIMIT_ORDER_TYPES = (
    mt5.ORDER_TYPE_BUY_STOP_LIMIT,
    mt5.ORDER_TYPE_SELL_STOP_LIMIT,
)

# The type_time values for which the broker reads `expiration`. With GTC or DAY
# it is ignored, so an order that should expire would stay open until cancelled.
SPECIFIED_TIME_TYPES = (
    mt5.ORDER_TIME_SPECIFIED,
    mt5.ORDER_TIME_SPECIFIED_DAY,
)


# Global per-request body caps, enforced once in server.py's before_request
# hook rather than per handler.
#
# Every JSON endpoint used to hand request.get_json() whatever arrived:
# POST /orders, PUT /orders/<id>, PUT|DELETE /positions/<id>,
# POST /symbols/<symbol>/rates/ta, POST /backtest/build-ini and
# /backtest/build-set all parsed an unbounded body. POST /symbols/import was
# fixed with its own cap, but a per-endpoint check has to be remembered on
# every route added afterwards, and the one that gets forgotten is the hole.
# This is the backstop that cannot be forgotten; endpoints keep their own
# tighter caps where the payload shape justifies one, and those fire first.
#
# MAX_REQUEST_BODY_BYTES (4 MiB) covers everything that is not a file upload.
#   Comfortably above the largest legitimate JSON this API takes — the
#   /symbols/import cap is 2 MiB and every other body is a handful of KB — so
#   it bounds the parser without second-guessing any endpoint.
# MAX_UPLOAD_BODY_BYTES (25 MiB) covers multipart, i.e. POST /backtest, which
#   carries a compiled .ex5 plus its .set and .ini. Matched to the
#   client_max_body_size nginx already enforces in front of this API, so a
#   caller reaching the port directly gets the same answer as one coming
#   through the proxy instead of a larger one.
MAX_REQUEST_BODY_BYTES = _positive_int_setting(
    "MAX_REQUEST_BODY_BYTES", "max_request_body_bytes", 4 * 1024 * 1024
)
MAX_UPLOAD_BODY_BYTES = _positive_int_setting(
    "MAX_UPLOAD_BODY_BYTES", "max_upload_body_bytes", 25 * 1024 * 1024
)
