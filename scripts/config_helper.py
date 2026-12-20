#!/usr/bin/env python3
"""
Query helper for config/config.yaml.
Called from run.sh (Linux) and bat scripts (Windows).
Resolves config path relative to this script: ../config/config.yaml
"""
import datetime
import os
import re
import sys
from typing import NamedTuple

try:
    import yaml
except ImportError:
    import subprocess
    try:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "install", "--quiet", "pyyaml"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        print(
            "ERROR: pip install pyyaml failed; run 'pip install pyyaml' manually",
            file=sys.stderr,
        )
        sys.exit(1)
    import yaml

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_DIR = os.path.dirname(_SCRIPTS_DIR)
CONFIG_PATH = os.path.join(_SHARED_DIR, "config", "config.yaml")
VMS_PATH = os.path.join(_SHARED_DIR, "vms.yaml")
COMPOSE_TEMPLATE_PATH = os.path.join(_SHARED_DIR, "docker-compose.yml.j2")
COMPOSE_OUTPUT_PATH = os.path.join(_SHARED_DIR, "docker-compose.yml")
SIGNALS_PATH = os.path.join(_SHARED_DIR, "config", "signals.yml")
DEFAULT_INSTANCE = "default"
DEFAULT_VM = "default"

MCP_ROUTE_PREFIX = "/mcp/"
MCP_UNIFIER_SERVICE = "mcpunifier"
MCP_UNIFIER_PORT = 6600
# Docker's embedded DNS. nginx needs an explicit resolver to look a hostname up
# at request time instead of at config-parse time.
DOCKER_EMBEDDED_DNS = "127.0.0.11"


def _render_compose_template(template_source, vms):
    try:
        from jinja2 import Template
    except ImportError:
        import subprocess

        try:
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "--quiet", "jinja2"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            print(
                "ERROR: pip install jinja2 failed; run 'pip install jinja2' manually",
                file=sys.stderr,
            )
            sys.exit(1)
        from jinja2 import Template

    return Template(template_source).render(vms=vms, enable_mcpunifier=True)


def _load():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _default_vms():
    """The single-VM topology: the one `mt5` service docker-compose.yml.example
    seeds."""
    return {DEFAULT_VM: {"service": "mt5", "container_name": "mt5"}}


def _load_vms():
    """The VMs by name: vms.yaml, or the single default VM when it is absent.

    vms.yaml.example is a template to copy and is never read here. Its two
    example VMs are not in the compose file run.sh seeds without a vms.yaml, so
    treating them as the topology made run.sh write vm-group files and DNAT
    rules for VMs that do not exist.
    """
    try:
        with open(VMS_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        vms = data.get("vms", [])
        if not vms:
            return _default_vms()
        return {vm["name"]: vm for vm in vms}
    except FileNotFoundError:
        return _default_vms()


def _vm_container_name(terminal):
    vms = _load_vms()
    vm_name = terminal.get("vm", DEFAULT_VM)
    vm = vms.get(vm_name)
    if vm:
        return vm.get("container_name", vm.get("service", "mt5"))
    return "mt5"


def _normalize_instance(value):
    if value in (None, ""):
        return DEFAULT_INSTANCE
    return str(value).strip() or DEFAULT_INSTANCE


#: nginx read/send timeout for POST /compile: the handler's worst case at the
#: 60s COMPILE_TIMEOUT ceiling is 60 + 30s waiting plus 60s compiling.
COMPILE_PROXY_TIMEOUT = "180s"

#: nginx read/send timeout for the routes that legitimately run for minutes:
#: PUT /webrequest and /webrequest/apply can wait for a bare-metal terminal
#: restart (in the VM they take seconds), POST
#: /terminal/restart waits for the relaunched terminal's journal, a terminal's
#: own /mcp proxies those same calls, and a /files upload or ?extract writes
#: across the VM's shared folder. Matches the unified /mcp/ route.
LONG_PROXY_TIMEOUT = "300s"

#: Per-terminal path suffixes that get LONG_PROXY_TIMEOUT. Prefix locations, so
#: /webrequest also covers /webrequest/apply and /files every file path. No
#: trailing slash: nginx answers a bare /files with a 301 to /files/ when the
#: location ends in one, and the API serves the root listing at /files.
LONG_RUNNING_ROUTES = ("webrequest", "mcp", "files", "compile/files", "terminal/restart")


def _feature_block(raw):
    """An opt-in feature block as a mapping. `chartctl: true` is shorthand for
    `{enabled: true}`; anything else that is not a mapping counts as off.
    Same rule as mt5api.config.feature_block, which this script cannot import
    when it runs on the host."""
    if isinstance(raw, bool):
        return {"enabled": raw}
    if isinstance(raw, dict):
        return raw
    return {}


#: config.yaml key, top level and per terminal, for the terminal's "Max bars in
#: chart", written as [Charts] MaxBars in mt5start.ini.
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
    Same rule as mt5api.config.max_bars_setting, which this script cannot
    import when it runs on the host."""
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


#: config.yaml block with the MQL5.community account every terminal signs in with.
MQL5_KEY = "mql5"
MQL5_LOGIN_FIELD = "login"
MQL5_PASSWORD_FIELD = "password"
#: A line break in a value would end it and start a new key in mt5start.ini.
_INI_LINE_BREAK = re.compile(r"[\r\n]")


def _mql5_field(block, field):
    """A mql5: field as text, or None when it is missing, empty or not text."""
    value = block.get(field)
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value).strip()
    return text or None


def mql5_login_setting(raw):
    """The MQL5.community account for mt5start.ini as ((login, password),
    warnings), or (None, warnings) when none is set. MT5 reads it from the
    MQL5Login and MQL5Password keys of the startup config's [Common] section
    (terminal manual, "Platform Start"). An incomplete or unsafe block is
    reported and skipped, so a typo never stops a boot. Warnings never carry
    the login or the password."""
    if raw is None:
        return None, []
    if not isinstance(raw, dict):
        return None, [f"{MQL5_KEY} must be a mapping with login and password; ignored"]
    login = _mql5_field(raw, MQL5_LOGIN_FIELD)
    password = _mql5_field(raw, MQL5_PASSWORD_FIELD)
    if login is None or password is None:
        return None, [f"{MQL5_KEY} needs both login and password as text; ignored"]
    if _INI_LINE_BREAK.search(login) or _INI_LINE_BREAK.search(password):
        return None, [f"{MQL5_KEY} login and password must be one line each; ignored"]
    return (login, password), []


#: Compose profiles of the optional signal copier services (docker-compose.yml.j2).
SIGNALS_PROFILE = "signals"
TELEGRAM_PROFILE = "telegram"
TELEGRAM_SOURCE_TYPE = "telegram"
#: config.yaml telegram: keys that run.sh hands to the telethon-plus service.
TELEGRAM_SETTINGS = ("api_id", "api_hash", "session", "auth_key")


def _signals_enabled(cfg):
    return bool(_feature_block(cfg.get("signals")).get("enabled", False))


def _compose_profiles(cfg, signals_path=None):
    """The compose profiles config.yaml turns on: "signals" when the signal
    copier is enabled, plus "telegram" when signals.yml has a telegram
    source. An unreadable signals.yml turns on the copier alone, which then
    refuses to start and says why."""
    if not _signals_enabled(cfg):
        return []
    profiles = [SIGNALS_PROFILE]
    try:
        with open(signals_path or SIGNALS_PATH, encoding="utf-8") as f:
            rules = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return profiles
    sources = rules.get("sources") if isinstance(rules, dict) else None
    if isinstance(sources, dict) and any(
        isinstance(source, dict)
        and str(source.get("type", "")).strip().lower() == TELEGRAM_SOURCE_TYPE
        for source in sources.values()
    ):
        profiles.append(TELEGRAM_PROFILE)
    return profiles


def _terminal_location(match, prefix, container, port, read_timeout=None):
    """One nginx location block proxying `prefix` to a terminal's API."""
    timeouts = (
        f"            proxy_read_timeout {read_timeout};\n"
        f"            proxy_send_timeout {read_timeout};\n"
        if read_timeout else ""
    )
    return (
        f"        {match} {{\n"
        f"            resolver {DOCKER_EMBEDDED_DNS} valid=10s ipv6=off;\n"
        f"            set $vm_upstream http://{container}:{port};\n"
        f"            rewrite ^{prefix}(.*)$ /$1 break;\n"
        f"            proxy_pass $vm_upstream;\n"
        f"            proxy_set_header Host $host;\n"
        f"            proxy_set_header X-Forwarded-For $remote_addr;\n"
        + timeouts +
        "        }"
    )


def _route_prefixes(terminal):
    broker = terminal["broker"]
    account = terminal["account"]
    instance = _normalize_instance(terminal.get("instance"))
    prefixes = [f"/{broker}/{account}/{instance}/"]
    if instance == DEFAULT_INSTANCE:
        prefixes.append(f"/{broker}/{account}/")
    return prefixes


def _vm_group_filter():
    """Return the set of (broker, account, instance) tuples this VM hosts, or
    None when there is nothing to filter by.

    Mirrors the awk port-filter in scripts/healthcheck.sh (the container-side
    healthcheck): reads the per-VM group file docker-compose bind-mounts at
    config/vm-group.txt — generated by `config_helper.py vm_group <vm>` — and
    parses `broker account [instance]` lines. A missing file, or one with no
    valid entries, means "no filter", not "select nothing": that is exactly
    what keeps a single-VM install probing every port, and it matches the
    empty-file fallback the awk program documents. check_health.py imports
    this hook so the host-side start.bat status loop applies the same per-VM
    scope as the container healthcheck.
    """
    group_path = os.path.join(_SHARED_DIR, "config", "vm-group.txt")
    try:
        with open(group_path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    allowed = set()
    for line in lines:
        fields = line.split("#", 1)[0].split()
        if len(fields) >= 2:
            instance = fields[2] if len(fields) >= 3 else DEFAULT_INSTANCE
            allowed.add((fields[0], fields[1], instance))
    return allowed or None


def _in_group(terminal, allowed):
    """True when terminal is in this VM's group, or there is no group at all.

    `allowed` is whatever _vm_group_filter() returned: None means "no group
    file / no valid entries", so every terminal is in scope. Otherwise the
    terminal's broker/account/instance is compared against the parsed group
    keys, with a missing instance normalized to DEFAULT_INSTANCE the same way
    the `vm_group` writer does, so the two sides always agree.
    """
    if allowed is None:
        return True
    instance = _normalize_instance(terminal.get("instance"))
    return (terminal["broker"], terminal["account"], instance) in allowed


#: Defaults of the reboot: block. 30 minutes was the reboot_interval default;
#: 360 minutes is the default backtest timeout, so the guard outwaits a normal
#: backtest before it reboots anyway.
DEFAULT_REBOOT_INTERVAL_MINUTES = 30
DEFAULT_REBOOT_MAX_POSTPONE_MINUTES = 360
#: The Windows guest's clock is UTC (install.bat runs tzutil /s "UTC"), so a
#: daily reboot's local time is converted to UTC before schtasks sees it.
DEFAULT_REBOOT_TIMEZONE = "UTC"
#: schtasks /sc minute accepts /mo 1 to 1439.
MAX_REBOOT_INTERVAL_MINUTES = 1439
MINUTES_PER_HOUR = 60
MINUTES_PER_DAY = 1440
_REBOOT_AT = re.compile(r"^([01]?[0-9]|2[0-3]):([0-5][0-9])$")
#: The top-level keys the reboot: block replaces. Removed in v5.
LEGACY_REBOOT_KEYS = ("reboot_interval", "reboot_max_postpone")
REBOOT_OFF = "off"
REBOOT_INTERVAL = "interval"
REBOOT_DAILY = "daily"
#: start.bat echoes the warnings into its logs from a for /f loop; anything
#: outside this set (quotes, %, !, &, <, >) could be read by cmd.exe.
_BATCH_UNSAFE = re.compile(r"[^A-Za-z0-9 .,:;_/+=()'-]")


class RebootSettings(NamedTuple):
    """What config.yaml asks of the scheduled reboot.

    kind is REBOOT_OFF, REBOOT_INTERVAL or REBOOT_DAILY. interval is the
    minutes between reboots for REBOOT_INTERVAL; daily_utc is the guest's UTC
    "HH:MM" for REBOOT_DAILY. max_postpone is the raw value reboot_guard.py
    parses. warnings are what start.bat logs.
    """

    kind: str
    interval: int
    daily_utc: str
    max_postpone: object
    warnings: list

    @property
    def schedule(self):
        """The one line `config_helper.py reboot_schedule` prints."""
        if self.kind == REBOOT_DAILY:
            return f"{REBOOT_DAILY} {self.daily_utc}"
        if self.kind == REBOOT_INTERVAL:
            return f"{REBOOT_INTERVAL} {self.interval}"
        return REBOOT_OFF


def _reboot_block(cfg, warnings):
    """The reboot: block as a mapping, or None when there is none to use.

    `reboot: true` and `reboot: false` are shorthand for `{enabled: ...}`, as
    for the feature blocks. Any other non-mapping is ignored with a warning,
    so a typo there falls back to the old keys or the defaults instead of
    stopping the boot (PY4).
    """
    raw = cfg.get("reboot")
    if raw is None:
        return None
    if isinstance(raw, bool):
        return {"enabled": raw}
    if isinstance(raw, dict):
        return raw
    warnings.append(f"reboot must be a mapping, got {raw!r}; ignoring it")
    return None


def _reboot_interval(raw, key, warnings):
    """Minutes between reboots, 0 for off. A value schtasks cannot take falls
    back to the default with a warning."""
    if raw is None:
        return DEFAULT_REBOOT_INTERVAL_MINUTES
    if isinstance(raw, str) and raw.strip().isdigit():
        raw = int(raw.strip())
    if (isinstance(raw, bool) or not isinstance(raw, int)
            or not 0 <= raw <= MAX_REBOOT_INTERVAL_MINUTES):
        warnings.append(
            f"{key}={raw!r} is not a whole number of minutes from 0 to "
            f"{MAX_REBOOT_INTERVAL_MINUTES}; using {DEFAULT_REBOOT_INTERVAL_MINUTES}"
        )
        return DEFAULT_REBOOT_INTERVAL_MINUTES
    return raw


def _reboot_at(raw, warnings):
    """(hour, minute) of reboot.at, or None when it is unset or invalid.

    YAML 1.1 reads an unquoted `12:30` as the base-60 integer 750, while
    `00:00` and `08:30` stay strings because of the leading zero. An integer
    is therefore taken as minutes after midnight, which is what that base-60
    reading means.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        if 0 <= raw < MINUTES_PER_DAY:
            return divmod(raw, MINUTES_PER_HOUR)
    elif isinstance(raw, str):
        match = _REBOOT_AT.match(raw.strip())
        if match:
            return int(match.group(1)), int(match.group(2))
    warnings.append(
        f"reboot.at={raw!r} is not a time from 00:00 to 23:59; using the interval instead"
    )
    return None


def _reboot_zone(raw, warnings):
    """The tzinfo of reboot.timezone, UTC when unset or when it cannot be
    loaded. Windows Python has no time zone database of its own; the tzdata
    package from requirements-api.txt provides it, and a host without either
    must not crash here."""
    name = DEFAULT_REBOOT_TIMEZONE if raw is None or raw == "" else raw
    if not isinstance(name, str):
        warnings.append(f"reboot.timezone={raw!r} is not a time zone name; using UTC")
        return datetime.timezone.utc
    name = name.strip()
    if name.upper() == DEFAULT_REBOOT_TIMEZONE:
        return datetime.timezone.utc
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        warnings.append(f"reboot.timezone={name!r} needs Python 3.9 or later; using UTC")
        return datetime.timezone.utc
    try:
        return ZoneInfo(name)
    # ZoneInfoNotFoundError is a KeyError; a malformed key is a ValueError and
    # a directory such as "Europe" can surface as an OSError.
    except (KeyError, ValueError, OSError):
        warnings.append(f"reboot.timezone={name!r} cannot be loaded; using UTC")
        return datetime.timezone.utc


def next_daily_utc(hour, minute, zone, now):
    """The UTC moment of the next time after `now` the wall clock in `zone`
    shows hour:minute.

    start.bat registers the daily task at this UTC time on every boot, and the
    daily reboot itself is a boot, so each registration covers exactly one
    occurrence and the zone's offset on that day, DST included, is the one
    used. A local time skipped by a DST jump resolves to the moment after the
    jump (zoneinfo's fold=0 offset).
    """
    utc = datetime.timezone.utc
    now = now.astimezone(utc)
    day = now.astimezone(zone).date()

    def at_wall_clock(date):
        return datetime.datetime(
            date.year, date.month, date.day, hour, minute, tzinfo=zone,
        ).astimezone(utc)

    today = at_wall_clock(day)
    if today > now:
        return today
    return at_wall_clock(day + datetime.timedelta(days=1))


def reboot_settings(cfg, now=None):
    """The scheduled reboot config.yaml asks for, with the warnings to log.

    Precedence: reboot.enabled false turns reboots off. Otherwise reboot.at
    gives one reboot a day at that wall-clock time in reboot.timezone, and
    reboot.interval (default 30, 0 = off) is used only without it. Without a
    reboot: block the deprecated top-level reboot_interval and
    reboot_max_postpone apply as before; with one, they are ignored.
    """
    warnings = []
    block = _reboot_block(cfg, warnings)
    legacy = [key for key in LEGACY_REBOOT_KEYS if key in cfg]

    if block is None:
        if legacy:
            warnings.append(
                f"{', '.join(legacy)} in config.yaml is deprecated and will be removed "
                "in v5; move it into the reboot: block (interval, max_postpone)"
            )
        interval = _reboot_interval(cfg.get("reboot_interval"), "reboot_interval", warnings)
        max_postpone = cfg.get("reboot_max_postpone", DEFAULT_REBOOT_MAX_POSTPONE_MINUTES)
        kind = REBOOT_INTERVAL if interval else REBOOT_OFF
        return RebootSettings(kind, interval, "", max_postpone, warnings)

    if legacy:
        warnings.append(
            f"both the reboot: block and {', '.join(legacy)} are in config.yaml; "
            "the reboot: block wins, remove the old keys"
        )
    max_postpone = block.get("max_postpone", DEFAULT_REBOOT_MAX_POSTPONE_MINUTES)

    enabled = block.get("enabled", True)
    if not isinstance(enabled, bool):
        warnings.append(f"reboot.enabled={enabled!r} is not true or false; using true")
        enabled = True
    if not enabled:
        return RebootSettings(REBOOT_OFF, 0, "", max_postpone, warnings)

    at = _reboot_at(block.get("at"), warnings)
    if at is not None:
        if block.get("interval") is not None:
            warnings.append("reboot.at is set, so it takes over from reboot.interval")
        zone = _reboot_zone(block.get("timezone"), warnings)
        if now is None:
            now = datetime.datetime.now(datetime.timezone.utc)
        moment = next_daily_utc(at[0], at[1], zone, now)
        return RebootSettings(REBOOT_DAILY, 0, moment.strftime("%H:%M"), max_postpone, warnings)

    interval = _reboot_interval(block.get("interval"), "reboot.interval", warnings)
    kind = REBOOT_INTERVAL if interval else REBOOT_OFF
    return RebootSettings(kind, interval, "", max_postpone, warnings)


def reboot_max_postpone(cfg):
    """The raw max_postpone reboot_guard.py parses, from the reboot: block or
    the deprecated reboot_max_postpone."""
    return reboot_settings(cfg).max_postpone


def batch_safe(text):
    """`text` with every character cmd.exe could act on replaced by '?'."""
    return _BATCH_UNSAFE.sub("?", text)


def main():
    if len(sys.argv) < 2:
        print("Usage: config_helper.py <cmd> [args...]", file=sys.stderr)
        sys.exit(1)

    cmd = sys.argv[1]

    try:
        cfg = _load()
    except FileNotFoundError:
        print(f"ERROR: config.yaml not found at {CONFIG_PATH}", file=sys.stderr)
        sys.exit(1)

    if cmd == "terminals":
        # Scope to this VM's group. start.bat launches a terminal and starts an
        # API process for every line this prints, so without the filter each VM
        # in a multi-VM install prepares and serves ALL terminals — including
        # another VM's live-mode terminal, whose data dir is on the same shared
        # mount, so the two fight over MT5's single-instance lock.
        # check_health.py already applies exactly this filter; the two must
        # agree or the status loop probes ports this VM never started.
        allowed = _vm_group_filter()
        for t in cfg.get("terminals") or []:
            if not _in_group(t, allowed):
                continue
            utc = t.get("utc_offset")
            utc = "0" if utc is None else str(utc).replace(" ", "")
            mode = (t.get("mode") or "live").strip().lower() or "live"
            instance = _normalize_instance(t.get("instance"))
            if mode not in ("live", "backtest"):
                mode = "live"
            print(t["broker"], t["account"], instance, t["port"], utc, mode)

    elif cmd == "ports":
        ports = [t["port"] for t in (cfg.get("terminals") or [])]
        if not ports:
            print("6542")
        elif min(ports) == max(ports):
            print(str(min(ports)))
        else:
            print(f"{min(ports)}-{max(ports)}")

    elif cmd == "port_list":
        vm_filter = None
        if len(sys.argv) >= 4 and sys.argv[2] == "--vm":
            vm_filter = sys.argv[3]
        ports = [t["port"] for t in (cfg.get("terminals") or [])
                 if not vm_filter or t.get("vm", DEFAULT_VM) == vm_filter]
        print(" ".join(str(p) for p in ports) if ports else "6542")

    elif cmd == "api_token":
        print(cfg.get("api_token") or "")

    elif cmd == "ts_auth_key":
        print((cfg.get("tailscale") or {}).get("auth_key") or "")

    elif cmd == "ts_login_server":
        print((cfg.get("tailscale") or {}).get("login_server") or "")

    elif cmd == "compose_profiles":
        print(",".join(_compose_profiles(cfg)))

    elif cmd == "signals_enabled":
        print("true" if _signals_enabled(cfg) else "false")

    elif cmd == "telegram_setting":
        if len(sys.argv) < 3 or sys.argv[2] not in TELEGRAM_SETTINGS:
            print(
                "Usage: config_helper.py telegram_setting " + "|".join(TELEGRAM_SETTINGS),
                file=sys.stderr,
            )
            sys.exit(1)
        telegram = cfg.get("telegram") if isinstance(cfg.get("telegram"), dict) else {}
        value = telegram.get(sys.argv[2])
        print("" if value is None else str(value).strip())

    elif cmd == "reboot_schedule":
        # One line on stdout for start.bat: "off", "interval <minutes>" or
        # "daily <HH:MM>" in the guest's UTC. Warnings go to stderr, which
        # start.bat copies into start.log and full.log.
        settings = reboot_settings(cfg)
        for warning in settings.warnings:
            print(f"WARN: reboot config: {batch_safe(warning)}", file=sys.stderr)
        print(settings.schedule)

    elif cmd == "desktop_heap_kb":
        # Opt-in desktop heap size for start.bat (see scripts/desktop_heap.py):
        # empty when unset, so Windows keeps its own value; "restore" or a KB
        # number otherwise. desktop_heap.py validates the number.
        val = cfg.get("desktop_heap_kb")
        if val is None or val is False or val == "" or val == 0:
            print("")
        else:
            print(str(val).strip())

    elif cmd == "requirements":
        for r in cfg.get("requirements") or []:
            print(r)

    elif cmd == "write_ini":
        if len(sys.argv) < 5:
            print(
                "Usage: config_helper.py write_ini <broker> <account> <outpath> [instance] [mode]",
                file=sys.stderr,
            )
            sys.exit(1)
        broker, account, outpath = sys.argv[2], sys.argv[3], sys.argv[4]
        instance = sys.argv[5] if len(sys.argv) > 5 else "default"
        mode = (sys.argv[6] if len(sys.argv) > 6 else "live").lower()
        accounts = cfg.get("accounts", {})
        b = accounts.get(broker, {})
        creds = b.get(account) if account else next(iter(b.values()), None) if b else None
        ini = "[Common]\n"
        if creds:
            ini += f"Login={creds['login']}\n"
            ini += f"Server={creds['server']}\n"
            ini += f"Password={creds['password']}\n"
        # mt5start.ini is hidden from the file API (SEC2), so the community
        # password is as private here as the broker password above it.
        community, community_warnings = mql5_login_setting(cfg.get(MQL5_KEY))
        for warning in community_warnings:
            print(f"WARN: {batch_safe(warning)}", file=sys.stderr)
        if community is not None:
            ini += f"MQL5Login={community[0]}\nMQL5Password={community[1]}\n"
        ini += "KeepPrivate=0\nAutoTrading=1\nNewsEnable=0\n"
        ini += "[Experts]\nAllowLiveTrading=1\nAllowDllImport=1\nEnabled=1\n"
        ini += "[Email]\nEnable=0\n"

        # Chart Deployments loader bootstrap: auto-attach MT5ChartLoader at
        # terminal launch via [StartUp]. Gated exactly like the API's
        # CHARTCTL_ENABLED: live mode + global chartctl.enabled (opt-in,
        # default FALSE) + no per-terminal `chartctl: false` override. The loader's
        # GlobalVariable mutex makes the re-fire on every launch idempotent
        # (a duplicate closes its own chart and exits).
        chartctl_cfg = _feature_block(cfg.get("chartctl"))
        # Opt-IN: see mt5api/config.py. A [StartUp] expert on every live terminal
        # must never arrive by upgrade.
        chartctl_on = bool(chartctl_cfg.get("enabled", False))
        term_entry = None
        term_override = None
        term_suffix = ""
        for t in cfg.get("terminals", []):
            if (t.get("broker") == broker and str(t.get("account")) == str(account)
                    and (t.get("instance") or "default") == instance):
                term_entry = t
                term_override = t.get("chartctl")
                term_suffix = t.get("symbol_suffix") or ""
                break
        # "Max bars in chart" also bounds how much history the terminal keeps
        # per symbol and timeframe. MT5 stores it in Config/common.ini, which
        # start.bat deletes on every boot, so a value set in the terminal's
        # Options dialog is lost at the next reboot; it is written here on
        # every boot instead. Unset keeps MT5's own default.
        max_bars, max_bars_warnings = max_bars_setting(cfg.get(MAX_BARS_KEY), term_entry)
        for warning in max_bars_warnings:
            print(f"WARN: {batch_safe(warning)}", file=sys.stderr)
        if max_bars is not None:
            ini += f"[Charts]\nMaxBars={max_bars}\n"

        if mode == "live" and chartctl_on and term_override is not False:
            ini += "[StartUp]\n"
            ini += "Expert=Advisors\\MT5ChartLoader\n"
            ini += f"Symbol=EURUSD{term_suffix}\n"
            ini += "Period=H1\n"

        with open(outpath, "w", encoding="utf-8") as f:
            f.write(ini)

        # WebRequest allowlist boot-seed: start.bat deletes Config/common.ini
        # every boot, so re-emit it here (after the delete, before launch) from
        # the persistent per-terminal desired file. No-op when this terminal has
        # no allowlist set. Gated exactly like the loader [StartUp] block above.
        if mode == "live" and chartctl_on and term_override is not False:
            try:
                sys.path.insert(0, _SHARED_DIR)
                from mt5api.chartctl import webrequest as wr
                cfg_dir = os.path.join(os.path.dirname(os.path.abspath(outpath)), "Config")
                urls = wr.load_desired(cfg_dir)
                if urls is not None:
                    wr.write_common_ini(cfg_dir, urls)
            except Exception as exc:  # non-fatal: never block terminal launch
                print(f"WARN: WebRequest allowlist seed failed: {exc}", file=sys.stderr)

        # MT5's own MCP servers (mt5api/terminal_mcp.py): MT5 rewrites
        # assistant.ini on exit, so it is turned off again before every launch.
        try:
            sys.path.insert(0, _SHARED_DIR)
            from mt5api import terminal_mcp
            if terminal_mcp.wanted(cfg.get(terminal_mcp.CONFIG_KEY), term_entry):
                terminal_dir = os.path.dirname(os.path.abspath(outpath))
                print(f"terminal MCP servers disabled ({terminal_mcp.disable(terminal_dir)})")
        except Exception as exc:  # non-fatal: never block terminal launch
            print(f"WARN: disabling terminal MCP servers failed: {exc}", file=sys.stderr)

    elif cmd == "chartctl_enabled":
        chartctl_cfg = _feature_block(cfg.get("chartctl"))
        print("1" if bool(chartctl_cfg.get("enabled", False)) else "0")

    elif cmd == "nginx_conf":
        if len(sys.argv) < 3:
            print("Usage: config_helper.py nginx_conf <outpath>", file=sys.stderr)
            sys.exit(1)
        outpath = sys.argv[2]
        terms = cfg.get("terminals", [])
        locs = []
        for t in terms:
            # A broker literally named "mcp" would produce /mcp/<account>/,
            # which nginx resolves before the unifier's /mcp/ prefix and would
            # silently shadow it. Refuse rather than ship a confusing route.
            if str(t.get("broker", "")).strip().lower() == MCP_ROUTE_PREFIX.strip("/"):
                print(
                    f"ERROR: broker name '{MCP_ROUTE_PREFIX.strip('/')}' collides with "
                    f"the unified MCP route {MCP_ROUTE_PREFIX}; rename the broker",
                    file=sys.stderr,
                )
                sys.exit(1)
            container = _vm_container_name(t)
            for p in _route_prefixes(t):
                locs.append(_terminal_location(f"location {p}", p, container, t["port"]))
                # POST /compile is synchronous and waits its turn behind other
                # compiles (the handler bounds that at COMPILE_TIMEOUT + 30s of
                # waiting plus the compile itself), which can outlive nginx's
                # 60s default. The caller would then get nginx's HTML error
                # page instead of the JSON the endpoint documents. Only this
                # exact path gets the longer timeout; every other route keeps
                # nginx's default.
                locs.append(
                    _terminal_location(
                        f"location = {p}compile", p, container, t["port"],
                        read_timeout=COMPILE_PROXY_TIMEOUT,
                    )
                )
                # nginx's 60s default would cut these off mid-call and hand the
                # caller an HTML 504 while the work carries on in the VM.
                for route in LONG_RUNNING_ROUTES:
                    locs.append(
                        _terminal_location(
                            f"location {p}{route}", p, container, t["port"],
                            read_timeout=LONG_PROXY_TIMEOUT,
                        )
                    )

        # The unified MCP endpoint: one session that reaches every terminal,
        # selecting which via broker/account tool params. The per-terminal
        # /<broker>/<account>/mcp routes above are unaffected — this is an
        # additional surface, not a replacement.
        # The upstream is reached through a VARIABLE on purpose. nginx resolves a
        # literal proxy_pass hostname while PARSING the config, so if the
        # container is absent nginx refuses to start at all — one missing
        # optional service takes every terminal route down with it. Routing
        # through a variable defers the lookup to request time: nginx starts
        # regardless, every terminal keeps serving, and only this location fails
        # until the unifier is up.
        #
        # That matters because the service genuinely is optional here:
        # docker-compose.yml is gitignored, so pulling this generator does not
        # add the container to a running deployment.
        locs.append(
            f"        location {MCP_ROUTE_PREFIX} {{\n"
            f"            resolver {DOCKER_EMBEDDED_DNS} valid=10s ipv6=off;\n"
            f"            set $mcp_upstream http://{MCP_UNIFIER_SERVICE}:{MCP_UNIFIER_PORT};\n"
            f"            proxy_pass $mcp_upstream;\n"
            f"            proxy_set_header Host $host;\n"
            f"            proxy_set_header X-Forwarded-For $remote_addr;\n"
            f"            proxy_http_version 1.1;\n"
            f"            proxy_buffering off;\n"
            f"            proxy_read_timeout 300s;\n"
            f"        }}"
        )
        nginx_conf = (
            "events {}\n"
            "http {\n"
            "    server {\n"
            "        listen 80;\n"
            "        client_max_body_size 25m;\n"
            "        client_body_timeout 120s;\n"
            + "\n".join(locs) + "\n"
            "        location / { return 404 \"no route\\n\"; }\n"
            "    }\n"
            "}\n"
        )
        with open(outpath, "w", encoding="utf-8") as f:
            f.write(nginx_conf)

    elif cmd == "vm_group":
        if len(sys.argv) < 3:
            print("Usage: config_helper.py vm_group <vm_name>", file=sys.stderr)
            sys.exit(1)
        vm_name = sys.argv[2]
        for t in cfg.get("terminals", []):
            if t.get("vm", DEFAULT_VM) == vm_name:
                broker = t["broker"]
                account = t["account"]
                instance = _normalize_instance(t.get("instance"))
                if instance == DEFAULT_INSTANCE:
                    print(f"{broker} {account}")
                else:
                    print(f"{broker} {account} {instance}")

    elif cmd == "vms":
        vms = _load_vms()
        for name in vms:
            print(name)

    elif cmd == "vm_info":
        if len(sys.argv) < 3:
            print("Usage: config_helper.py vm_info <vm_name> [field]", file=sys.stderr)
            sys.exit(1)
        vm_name = sys.argv[2]
        field = sys.argv[3] if len(sys.argv) >= 4 else None
        vms = _load_vms()
        vm = vms.get(vm_name)
        if not vm:
            print(f"ERROR: unknown VM '{vm_name}'", file=sys.stderr)
            sys.exit(1)
        if field:
            print(vm.get(field, ""))
        else:
            print(yaml.dump(vm, default_flow_style=False).strip())

    elif cmd == "generate_compose":
        if not os.path.exists(COMPOSE_TEMPLATE_PATH):
            print(f"ERROR: template not found at {COMPOSE_TEMPLATE_PATH}", file=sys.stderr)
            sys.exit(1)
        if not os.path.exists(VMS_PATH):
            # The default VM has no ram, cpu_cores or disk_size, which the
            # template renders as empty values, and this command overwrites the
            # user's docker-compose.yml. Without vms.yaml the compose file is
            # the one seeded from docker-compose.yml.example.
            print(
                f"ERROR: vms.yaml not found at {VMS_PATH}; copy vms.yaml.example "
                "to vms.yaml and edit it first",
                file=sys.stderr,
            )
            sys.exit(1)
        with open(COMPOSE_TEMPLATE_PATH, encoding="utf-8") as f:
            template_source = f.read()
        vms = _load_vms()
        vm_list = list(vms.values())
        rendered = _render_compose_template(template_source, vm_list)
        with open(COMPOSE_OUTPUT_PATH, "w", encoding="utf-8") as f:
            f.write(rendered)
        print(f"Generated {COMPOSE_OUTPUT_PATH} from template ({len(vm_list)} VM(s))")

    elif cmd == "show_terminals":
        vms = _load_vms()
        for t in cfg.get("terminals", []):
            instance = _normalize_instance(t.get("instance"))
            vm_name = t.get("vm", DEFAULT_VM)
            vm = vms.get(vm_name, {})
            container = vm.get("container_name", vm.get("service", "mt5"))
            print(f"  - /{t['broker']}/{t['account']}/{instance}/ -> {container}")

    else:
        print(f"Unknown command: {cmd}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
