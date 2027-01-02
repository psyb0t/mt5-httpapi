---
title: "Installation and configuration"
description: "Host requirements, memory sizing, and every config.yaml setting for the Windows VM, MT5 terminals, accounts, instances and sidecars."
sidebar_position: 2
---

# Installation and configuration without mystery bullshit

Everything that makes the Windows VM, MT5 terminals, accounts, and sidecars boot without turning the setup into an archaeological dig.

## Contents

- [Requirements](#requirements)
- [Configuration](#configuration)
- [Multi-VM deployments](multi-vm-setup.md)
- [Runtime operations](operations.md)

## Requirements

- Linux host with KVM enabled (`/dev/kvm`)
- Docker + Docker Compose
- `python3` with `pip` on the host: `run.sh` runs `scripts/config_helper.py` and pip-installs PyYAML when it is missing (and Jinja2 for a multi-VM setup)
- `aria2c` to download the Windows ISO. `run.sh` installs it with `sudo apt-get` when it is missing, which only works on Debian or Ubuntu; install it yourself anywhere else
- `openssl`, or any other tool that prints a random string, for the API token
- ~20 GB disk (4 GB ISO + 11 GB VM + MT5 installs). `DISK_SIZE` in `docker-compose.yml` lets the VM disk grow to 32 GB, so leave room above that estimate
- 4 GB RAM for the Windows guest (`RAM_SIZE` in `docker-compose.yml`), backed by 512M RAM plus 5G mem+swap on the container

The container ships with a `512M` memory limit and `5G` memswap limit, so the VM runs mostly on host swap. tiny11 + the debloat script idles at ~1.4 GB, MT5 + the Python API add a bit on top. For low-volume use (placing trades, polling positions, pulling small recent candle windows) this is fine: it's not latency-sensitive enough for swap to matter. noVNC is there so you can watch the installation progress; after that, forget the UI exists and just hit the REST API.

### When 512M is NOT enough

MT5 terminals cache every loaded chart in process RAM and never release it. The moment you start backfilling deep history (e.g. scraping all symbols × multiple timeframes × years of data) each terminal balloons to multi-GB. With a 512M container limit that all gets paged to host swap, Windows guest memory manager doesn't know the pages are on disk, processes appear unresponsive, and Windows starts trimming/killing them silently. The cmd.exe wrappers stay open but blank, the Python API processes are dead, and you get a hung tunnel.

If you're doing **heavy historical data scraping**, do at least one of:

- Bump the container memory limit to match real demand (4 to 8 GB for multi-terminal heavy scraping).
- Scrape one broker at a time (stop the others) so only one terminal accumulates cache.
- Restart the terminal between batches via `POST /terminal/restart` to flush the chart cache.
- Chunk time ranges instead of pulling 10 years of M1 in one shot.

Or just run MT5 on a dedicated box if you're hammering it.

### Real-world usage: 4 terminals on 2 vCPUs + 512M RAM (light load only)

![4 terminals running](https://raw.githubusercontent.com/psyb0t/mt5-httpapi/master/assets/usage.png)

4 MT5 terminals (RoboForex, 2x TeleTrade, FTMO) running simultaneously on 2 vCPUs with only 512M real RAM. CPU spikes to 100% during startup, drops to ~15% idle. Total memory usage: 2.1 GB, comfortably on swap. This works **as long as you're not stress-loading it with deep history scrapes**: at idle / light polling, you can pack 10+ terminals in here.

## Configuration

### `config/config.yaml`

This gitignored file controls the whole contraption. Copy [`config/config.yaml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/config/config.yaml.example), edit it, and do not commit your fucking broker password.

```yaml
# Bearer token for API auth. Empty = no auth.
api_token: "paste-the-output-of-openssl-rand-hex-32-here"

# Scheduled VM reboots (flush DWM/VirtIO-GPU state).
reboot:
  enabled: true
  interval: 30            # minutes; used only when `at` is not set
  # at: "00:00"           # one reboot a day at this wall-clock time
  # timezone: Europe/Bucharest   # IANA zone for `at`, default UTC
  max_postpone: 360
disable_terminal_mcp: false

# Terminal "Max bars in chart", which also limits history depth. Unset = MT5's 100000.
# max_bars: 500000

# Push notifications to the MetaTrader mobile app. Off unless set.
# notifications:
#   push:
#     metaquotes_ids: ["ABCD1234"]
#     terminal: true
#     trade_server: true

# Default Strategy Tester timeout. POST /backtest can override per job.
backtest_timeout: "6h"

# Technical-analysis sidecar reached from inside the Windows VM.
ta:
  engine: blood-wicks   # or off
  url: "http://20.20.20.1:8000/"
  timeout: "30s"

tailscale:
  auth_key: ""       # tskey-auth-...; the sidecar also needs its service in docker-compose.override.yml
  login_server: ""   # Headscale URL; empty = Tailscale cloud

# Signal copier, off by default (docs/signals.md). Its rules live in config/signals.yml.
signals:
  enabled: false

# Telegram account the signal copier reads channels with. session comes from make telegram-login.
telegram:
  api_id: ""
  api_hash: ""
  session: ""
  auth_key: ""

# Extra pip packages for the VM. The base packages pinned in requirements-api.txt are always installed.
requirements: []

# Broker credentials, organized by broker → account_name.
accounts:
  roboforex:
    main:
      login: 12345678
      server: "RoboForex-Pro"
      password: "your_password"
    demo:
      login: 87654321
      server: "RoboForex-Demo"
      password: "demo_password"

# Terminal instances: one MT5 process + one API process per entry.
terminals:
  - broker: roboforex
    account: main
    port: 6542
    utc_offset: "3h"
    symbol_suffix: ""
  - broker: roboforex
    account: demo
    port: 6543
    utc_offset: "3h"
    symbol_suffix: ""
  - broker: roboforex
    account: tester
    port: 6544
    utc_offset: "3h"
    mode: backtest    # don't auto-launch terminal64.exe; reserved for /backtest jobs
    symbol_suffix: ".r"  # optional explicit suffix for tester symbol remap
```

Per-field notes:

- **`api_token`**: if set, every endpoint requires `Authorization: Bearer <token>`. Empty = open. Generate with `openssl rand -hex 32`.
- **`reboot`**: when the VM reboots itself. See [operations](operations.md#scheduled-reboots) for what a scheduled reboot does.
  - **`enabled`**: `false` turns scheduled reboots off and `start.bat` deletes the `MT5AutoReboot` task on the next boot. Default `true`. `reboot: false` is shorthand for `{enabled: false}`.
  - **`interval`**: minutes between reboots, from `1` to `1439` (the most `schtasks /sc minute` takes). Default `30`; `0` also turns reboots off. Used only when `at` is not set.
  - **`at`**: one reboot a day at this wall-clock time, `"HH:MM"` from `00:00` to `23:59`. When set it takes over from `interval`, and if `interval` is set too `start.bat` logs a warning saying so. Quote it: YAML 1.1 reads an unquoted `12:30` as the number 750, which is still understood as 12:30, while `00:00` stays text.
  - **`timezone`**: the IANA zone `at` is meant in, such as `Europe/Bucharest`. Default `UTC`, the VM's own clock. On every boot `start.bat` converts the next occurrence of `at` in this zone to the VM's UTC time and registers a daily task at that time (`schtasks /sc daily /st HH:MM`), so midnight in `Europe/Bucharest` is `22:00` UTC in winter and `21:00` UTC in summer. The daily reboot is itself a boot, so every registration covers exactly one occurrence and DST changes are followed without an off day.
  - **`max_postpone`**: the longest a scheduled reboot waits, in minutes (default `360`), while any API on the VM is running a backtest or a request that changes something. Reads never hold it. `0` reboots on schedule without waiting.

  An invalid value never stops the boot: an `interval` outside `0` to `1439` falls back to `30`, an `at` that is not a valid time falls back to `interval`, and a `timezone` that cannot be loaded falls back to UTC, each with a `WARN: reboot config:` line in `start.log` and `full.log`. Without a `reboot:` block, the deprecated top-level **`reboot_interval`** and **`reboot_max_postpone`** still work as before (same meaning as `interval` and `max_postpone`) and every boot logs a deprecation warning; they will be removed in v5. When the block and the old keys are both present, the block wins and the old keys are ignored with a warning.
- **`disable_terminal_mcp`**: `true` turns off MetaTrader's own MCP servers (terminal build 6090+, the transport behind its built-in AI assistant; not this API's `/mcp`). Every such terminal tries to listen on `127.0.0.1:22346`, so with several terminals in a VM all but the first log `MCP bind error on 127.0.0.1:22346 (10048)` on every launch, and backtest terminals have aborted with exit code 10053 after the same subsystem failed to sign in to MQL5.community. With `true`, `Enable=0` goes into `[MCP.MetaTrader]` and `[MCP.MetaEditor]` of each terminal's `Config/assistant.ini` before every launch: at boot, on a restart the API makes, and before each backtest. MT5 rewrites the file on exit, which is why it happens every time. A terminal entry's own `disable_terminal_mcp: false` keeps that terminal's servers on. Default `false` leaves the terminals as MetaQuotes ships them.
- **`desktop_heap_kb`**: opt-in size of each VM's interactive desktop heap, in KB. Unset (or `0`) leaves Windows' own value, 20480. A number from 20481 to 131072 raises it at boot (`65536` is what the runs below used); `restore` puts back the value Windows had. Needed when a VM runs more than ~20 terminals: see [operations.md](operations.md#many-terminals-per-vm-the-desktop-heap).
- **`max_bars`**: opt-in "Max bars in chart" for every terminal, a whole number from `5000` to `2147483647`. Unset keeps MetaTrader's own default, `100000`. The value limits more than charts: it caps how much history the terminal keeps per symbol and timeframe, and how many bars one `GET /symbols/<symbol>/rates` can return (`maxbars` in `GET /terminal`). At `100000`, M15 history reaches back about 3 years, and a date window older than that returns `[]`. MetaTrader keeps the value set in Tools > Options > Charts in `Config/common.ini`, which `start.bat` deletes on every boot, so a change made there is gone after the next reboot. With `max_bars` set, `config_helper.py write_ini` writes `[Charts]` `MaxBars=<n>` into the terminal's `mt5start.ini` on every boot, and the terminal starts with it. The 5000 floor is the smallest value MetaTrader's Options dialog accepts; the ceiling is the largest `int`, the type of `TERMINAL_MAXBARS`. A bigger value makes the terminal download and keep more history, which costs disk, memory and time on the first request for a symbol. A terminal entry's own `max_bars` overrides the top-level one. An invalid value never stops the boot: it is ignored with a `WARN:` line in `start.log` (an invalid terminal value falls back to the top-level one). `mt5start.ini` is written only at boot, so a change takes effect at the next VM boot after `make up` copies the new `config.yaml` into the VM. `GET /terminal` then reports it as `maxbars`.
- **`notifications.push`**: opt-in push notifications to the MetaTrader mobile app. `metaquotes_ids` lists up to 4 MetaQuotes IDs, shown in the app under Settings > Messages, as a list or one comma-separated string. `terminal` (default `true`) delivers what EAs and alerts send with `SendNotification`; `trade_server` (default `true`) has the broker push the account's deals, orders and balance changes, also while the terminal is down. These settings live in Tools > Options > Notifications, which MetaTrader forgets on every restart and the startup config cannot set. So each live API process sets them in its terminal's Options dialog through window messages, the same way as the WebRequest allowlist: after the API starts, after every terminal restart it performs, and when it sees a new terminal process. Each try logs a `Push notifications (<reason>): OK` or `failed` line, and it gives up after 3 failed attempts until the next start. A terminal entry's `notifications` overrides the top-level block: `notifications: false` or `notifications: {push: false}` turns push off for that terminal, and a `push` mapping replaces only the keys it names. An ID that is not 4 to 32 letters and digits is ignored with a warning in the API log, and push stays off without a valid ID. Turning push off in `config.yaml` leaves a running terminal as it is until its next restart.
- **`backtest_timeout`**: default Strategy Tester timeout for `POST /backtest`. Accepts the same duration grammar as `utc_offset`: `"6h"`, `"30m"`, `"3h30m"`, `"90m"`, or a bare number interpreted as hours. Per-request form field `timeout` overrides it.
- **`ta.engine`**: the technical analysis sidecar behind `POST /symbols/<symbol>/rates/ta`. `blood-wicks`, `off` (no sidecar; the route answers 503 `TA_DISABLED`) or `wickworks` (deprecated). Without `engine` an install keeps running wickworks, with a deprecation warning. `make up` refuses an unknown value; the API falls back to wickworks with a warning. See [Market data](market-data.md#rates-with-technical-analysis).
- **`ta.url`**: sidecar URL as seen from inside the Windows VM. The default reaches the sidecar sharing the VM container's network namespace; override it only when changing that network topology. A `TA_URL` environment variable in the API process wins over the file; nothing passes one into the VM, so setting it means editing [`scripts/api_runner.bat`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/api_runner.bat).
- **`ta.timeout`**: sidecar request timeout as a duration. Defaults to `"30s"`; a `TA_TIMEOUT` environment variable in the API process wins, the same way as `TA_URL`. The old `wickworks:` block and `WICKWORKS_URL` / `WICKWORKS_TIMEOUT` still work and are deprecated ([deprecations.md](deprecations.md)).
- **`tailscale.auth_key`** / **`tailscale.login_server`**: see [Tailscale](operations.md#tailscale-optional). The sidecar runs only when its service is in `docker-compose.override.yml`. `auth_key` is what `run.sh` writes to `.env` as `TS_AUTHKEY`, and an empty one skips the Serve setup; it does not stop a sidecar in the override file from starting unauthenticated.
- **`requirements`**: additional pip packages installed in the VM on every boot.
- **`max_request_body_bytes`** and **`max_upload_body_bytes`**: request body caps applied to every route, refused with 413 from the declared `Content-Length` before the body is parsed. `max_request_body_bytes` (default `4194304`, 4 MiB) covers everything that is not an upload; `max_upload_body_bytes` (default `26214400`, 25 MiB, the same as nginx's `client_max_body_size`) covers multipart and file API uploads. The upper-case environment variable of the same name wins, but only in the API process inside the VM, which gets none unless you add it to `scripts/api_runner.bat`. Zero, a negative or a non-integer falls back to the default with a warning. A route with a tighter cap of its own, such as `/symbols/import`, still reports that one.
- **`compile_api_token`**, **`compile_local_cache`**, **`compile_timeout`** and the other `compile_*` keys: the compile-only token and the `POST /compile` settings. See [Compiling MQL5](compiling.md#configuration).
- **`calendar.cold_wait_timeout`** bounds each on-demand terminal calendar query. The default is `40s`. It accepts a duration or integer seconds. Zero uses the default. See [Economic calendar](market-data.md#calendar-api).
- **`chartctl`**: Chart Deployments, off unless `chartctl.enabled: true`. See [Chart Deployments](chart-deployments.md).
- **`files`**: the file API, off unless `files.enabled: true`. See [File API](files.md#enabling-it).
- **`symbol_cache_max_age`** and **`symbol_import_max_body_bytes`** / **`symbol_import_max_symbols`** / **`symbol_import_max_symbol_length`**: the persisted symbol list and the caps on `POST /symbols/import`. See [Market data](market-data.md#symbols).
- **`accounts.<broker>.<account>`**: `broker` must match the installer name (`mt5setup-<broker>.exe`) and the `broker` field in `terminals[]`. `account` must match the `account` field in `terminals[]`.
- **`terminals[].port`**: container-internal port for this terminal's HTTP API. Only nginx and the mt5 container talk to it; not exposed to the host.
- **`terminals[].instance`**: optional terminal clone name. Use this when the same `broker` / `account` appears more than once. There is no `queue` field in `config.yaml`; callers select a specific clone by routing requests to `/<broker>/<account>/<instance>/...`. Missing/empty = `default`, and that default instance also keeps the legacy `/<broker>/<account>/...` alias.
- **`terminals[].utc_offset`** controls the live offset. Use `auto` for a live terminal to measure the offset from fresh ticks and fit a historical clock from hourly FX bars. Use a fixed duration such as `"3h"` or `"-2h"` for a constant clock. The default is zero.
- **`terminals[].broker_clock`** sets the historical clock explicitly. Choose `ny7` for UTC+2/+3 on US switch dates, `eu_dst` for UTC+2/+3 on European dates, `uk`, `us_eastern`, `sydney`, or `utc`. Set it only after confirming the broker's convention. With `utc_offset: auto` the live offset still comes from fresh ticks.
- **`terminals[].offset_periods`** overrides the historical clock for verified periods. Each entry has `from` and `to` as whole-second RFC 3339 UTC timestamps and an integer `offset_seconds`. Quote the timestamps in YAML. Periods must be sorted and disjoint. The start is included and the end is excluded. Without a fitted or explicit `broker_clock`, history outside configured periods returns HTTP 409. See [historical timestamps](rest-api.md#historical-timestamps).
- **`terminals[].mode`**: `live` (default) or `backtest`. `live` keeps `terminal64.exe` running so the MT5 SDK stays initialized for live trading endpoints. `backtest` prepares the same portable directory but does **not** launch `terminal64.exe`, leaving the data dir free for the Strategy Tester subprocess to grab. See [Backtest](backtesting.md#backtest-api). On a `backtest` terminal every route that needs the MT5 SDK (account, orders, positions, history, market data, terminal info) answers 503 instead of starting `terminal64.exe`. MT5 is single-instance per portable data dir, so a backtest cannot run against a `live` terminal.
- **`terminals[].symbol_suffix`**: optional explicit symbol suffix for Strategy Tester remaps. If set, mt5-httpapi appends it when `[Tester].Symbol` does not already end with that suffix. Examples: `"p"`, `".p"`, `"-mini"`. Use `""` for no suffix.
- **`terminals[].vm`**: optional VM name that this terminal runs on. Maps to a VM in the `vms:` list. Absent means `default`, which without a `vms:` list is the single `mt5` VM. Once you list VMs, give every terminal a `vm`: see [Multi-VM setup](multi-vm-setup.md#backward-compatibility).
- **`vms`**: optional list of Windows VMs, for splitting terminals across several of them. Leave it out for one VM named `default` (service `mt5`, 4G RAM, 2 cores, a 32G disk in `./data/storage`). See the next section.
- **`terminals[].chartctl`**, **`terminals[].files`**, **`terminals[].disable_terminal_mcp`**, **`terminals[].max_bars`** and **`terminals[].notifications`**: per-terminal overrides. `chartctl: false` or `files: false` keeps that terminal out of a feature that is on globally (see [Chart Deployments](chart-deployments.md) and [File API](files.md#enabling-it)); `disable_terminal_mcp: false`, `max_bars` and `notifications` are described above.

- **`signals`** and **`telegram`**: the signal copier, which turns trade signals from Telegram channels and websocket feeds into orders on these terminals. Off unless `signals.enabled: true`; the rules are in `config/signals.yml` (template [`config/signals.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/config/signals.yml.example)), and `telegram.session` holds full access to a Telegram account. See [Signal copier](signals.md).

Each terminal installs to `<broker>/base/` and gets copied to `<broker>/<account>/<instance>/` (`default` when `instance` is unset) at startup so multiple accounts and clones of the same broker don't step on each other.

### `vms:` in `config.yaml` (optional, multi-VM deployments)

When one Windows VM can no longer carry all your terminal bullshit, list the VMs under `vms:` in `config.yaml`. It is **optional**: leave it out and the normal single-VM setup keeps working.

Each VM entry names its Compose service and can set its CPU, memory, disk, storage, log and noVNC settings, and `ta: false` to run no TA sidecar beside it. Each terminal then selects a VM with `terminals[].vm`. The old separate `vms.yaml` file still works and is deprecated ([deprecations.md](deprecations.md)).

See the [multi-VM setup guide](multi-vm-setup.md) for an example, the complete field table, NUMA pinning and hot-tier bind mounts.

### The generated `docker-compose.yml`

`make up` writes `docker-compose.yml` from `config.yaml` on every run; its first line says so. Do not edit it: put extra services (Tailscale, Cloudflare Tunnel), mounts or port changes in `docker-compose.override.yml`, which `make up` and the vm-watchdog layer on top of it. Copy [`docker-compose.override.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.override.yml.example) to start; every block in it is commented out until you turn it on. A `docker-compose.yml` from before v5.1.0, copied from the example or written by hand, is used as it is with a deprecation warning until you run `make compose-migrate`, which keeps the old file as `docker-compose.yml.bak-<UTC time>` and writes a generated one.

### `config/setup.bat`

Optional. `make up` copies this file into the VM's shared config directory if it exists, and `start.bat` runs it on every VM boot, after the prerequisites and pip packages are done and before any terminal launches. It is called, not started in the background, so it has finished when the terminals start. Its output goes to `start.log` in the shared logs directory, between a `Running config\setup.bat...` line and a `config\setup.bat finished.` line. It runs on every boot, so keep its commands safe to repeat. Without the file nothing runs.

A failing script does not stop the boot: when it ends with a non-zero errorlevel, `start.bat` logs `WARN: config\setup.bat exited with errorlevel N, continuing boot.` and goes on to launch the terminals. End the script with `exit /b`, not `exit`, which would close the console `start.bat` runs in and end the boot there. Edit the copy in `config/` on the host and run `make up` again to copy it into the VM. `start.bat` runs with delayed expansion on, and the script inherits it, so a literal `!` in its commands is eaten; write `^^!` or turn it off with `setlocal DisableDelayedExpansion` at the top of the script.

### `config/hosts`

Optional extra entries for the VM's Windows hosts file. `make up` copies it into the shared config directory and `install.bat` appends it to `C:\Windows\System32\drivers\etc\hosts` once, under a `# MT5-CUSTOM-HOSTS` marker. Once that marker is in the hosts file, later edits to `config/hosts` are not appended again.

### `mt5installers/`

Dump your broker MT5 installers here. Name them `mt5setup-<broker>.exe` and each one gets its own portable install automatically.

`POST /compile` uses the MetaEditor in `terminals/metaquotes/base` unless you set `compile_terminal_dir`, and that directory only exists when you supply the MetaQuotes installer as `mt5setup-metaquotes.exe`. Without it, or another terminal named in `compile_terminal_dir`, `POST /compile` answers 500 because MetaEditor is missing. See [Compiling MQL5](compiling.md#which-terminal-compiles).

### `run.sh` options

`make up` runs `./run.sh` with no arguments. Run the script directly for these:

- `./run.sh --debloat` drops `debloat.flag` in the shared directory, so the next VM boot runs the Windows debloat script again.
- `SKIP_KVM_CHECK=1 ./run.sh` skips the check that `/dev/kvm` exists.
