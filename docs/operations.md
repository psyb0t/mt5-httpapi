---
title: "Operations"
description: "Make targets, ports, Tailscale and Cloudflare Tunnel access, request queues, memory per API process, auto-recovery and logs."
sidebar_position: 3
---

# Operations: keeping the bastard alive

The commands, ports, tunnels, locks, queues, and logs you need after the thing boots and eventually does something stupid.

## Contents

- [Make targets](#make-targets), including [testing a running stack](#testing-a-running-stack)
- [Ports](#ports)
- [Tailscale](#tailscale-optional)
- [Cloudflare Tunnel](#cloudflare-tunnel-optional)
- [Project structure](#project-structure)
- [Concurrency and backpressure](#concurrency-and-backpressure)
- [Memory per API process](#memory-per-api-process)
- [Many terminals per VM: the desktop heap](#many-terminals-per-vm-the-desktop-heap)
- [VM recreate and the TA sidecar](#vm-recreate-and-the-ta-sidecar)
- [Auto-recovery](#auto-recovery)
- [The guest clock](#the-guest-clock)
- [Logs](#logs)

## Make targets

```
make             Same as make up (the default target)
make up          Fire up the VM (downloads ISO if needed)
make down        Shut it down
make logs        Tail the logs
make status      Check VM and API status
make compose-migrate  Back up a hand-managed docker-compose.yml and generate one from config.yaml
make lint        Lint every .ps1/.sh script in a throwaway Docker image
make format      Apply shfmt formatting to the .sh files in place
make test        Run the complete automated test suite
make test-unit   Run unit and contract tests in a throwaway Docker image
make test-integration  Container-backed suites: nginx routing, MCP unifier, vm-watchdog, wickworks, blood-wicks
make test-go     Compile and race-test the public Go client
make test-live   Test a running stack end to end (see below)
make telegram-login  Log in to Telegram once for the signal copier (docs/signals.md)
make docs        Build the docs/ site with Docusaurus into website/build and .testing/docs-site
make docs-preview  Build the docs site and serve it on http://127.0.0.1:61328/mt5-httpapi/
make docs-lock   Refresh website/pnpm-lock.yaml from website/package.json
make docs-audit  Check the locked docs dependencies against known advisories
make clean       Nuke the single-VM disk and state (keeps ISO; multi-VM storage paths stay)
make distclean   Nuke everything including ISO
make verify-binaries  Check every tracked executable against assets/binaries.lock.json
make help        List the targets
```

`make test` is the complete automated gate: it runs `make verify-binaries`,
`make test-unit`, `make test-integration`, and `make test-go`. Use a scoped
target directly while iterating.

### Testing a running stack

`make test-live` points the suite in [`tests/live/`](https://github.com/psyb0t/mt5-httpapi/tree/master/tests/live) at a deployed stack and one of its terminals, so you can check what is actually running after an update. Set the target in the environment or in `tests/live/.env` (copy [`tests/live/.env.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/live/.env.example); the file is gitignored and never baked into an image):

```bash
MT5_LIVE_URL=http://127.0.0.1:8888 MT5_LIVE_TOKEN=... \
MT5_LIVE_BROKER=yourbroker MT5_LIVE_ACCOUNT=demo make test-live
```

It checks the REST API, market data, history, both MCP endpoints, and the route catalog against the routes the terminal really serves, and runs the `/compile` sandbox cases against the real MetaEditor. It places, modifies and closes real orders on `MT5_LIVE_SYMBOL` (`test_market_order`, `test_limit_order`, `test_position_management`, `test_history`), at `MT5_LIVE_VOLUME` or the symbol's minimum, each tagged with `MT5_LIVE_MAGIC` so it only ever closes its own. On a terminal with [Chart Deployments](chart-deployments.md) enabled it also compiles a probe expert that never trades, stages it over MCP, deploys it, reads its chart from screenshots, switches its set file, and deletes it again. The order and deployment tests change state, so they run only on a demo account unless `MT5_LIVE_ALLOW_REAL=1`, and everything they create is removed before and after the run. `MT5_LIVE_WEBREQUEST=1` adds a round trip through the WebRequest allowlist that drives the terminal's GUI. `MT5_LIVE_RESTART=1` restarts the target terminal through `POST /terminal/restart` and checks that the deployment comes back on exactly one chart, that the API re-applies the WebRequest allowlist (the probe calls `WebRequest()` on `MT5_LIVE_WEBREQUEST_URL`, `https://example.com/` by default, so the VM needs to reach it), and that a file the expert holds open answers `FILE_LOCKED`. It needs the file API on the target too.

To run part of it, name the modules in `LIVE_TESTS`. This skips the order tests:

```bash
make test-live LIVE_TESTS="tests/live/test_rest.py tests/live/test_mcp.py tests/live/test_chartctl.py"
```

`LIVE_ARGS` passes extra pytest arguments, for example `LIVE_ARGS="-k chartctl"`.

To check the [economic calendar API](market-data.md#calendar-api), point the live suite at a demo terminal with Chart Deployments enabled and run:

```bash
make test-live LIVE_TESTS=tests/live/test_calendar.py
```

The test checks a direct calendar query with event ID, date, country, currency and importance filters. It verifies that the API closes its temporary charts and leaves the original charts open. It places no orders.

Other target settings: `MT5_LIVE_INSTANCE` picks a terminal clone (default `default`), `MT5_LIVE_TIMEFRAME` sets the timeframe of the Chart Deployments test deployment (default `M15`), `MT5_LIVE_COMPILE_WORK_DEPTH` / `MT5_LIVE_COMPILE_INCLUDE_DEPTH` are read by [`tests/live/test_compile_reach.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/live/test_compile_reach.py), and `MT5_LIVE_MAX_BARS` is the `max_bars` that `config.yaml` sets for the target: [`tests/live/test_history_depth.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/live/test_history_depth.py) then checks that `GET /terminal` reports it as `maxbars`, and skips that check when it is empty.

For a read-only regression check after deploying, run the health module on the Docker host with access to the deployment's logs:

```bash
make test-live LIVE_TESTS=tests/live/test_health_regressions.py \
  MT5_LIVE_LOG_DIR="$PWD/data/shared/logs" LIVE_ARGS="-s"
```

Use the same `MT5_LIVE_URL`, token, broker and account settings as above. This module sends five concurrent `/ping` probes per configured terminal, requires each to finish inside the healthcheck's three-second deadline, checks missing and incorrect bearer tokens, and verifies that `/ping` leaves no request log lines while `/busy` still logs both directions. Docker mounts `MT5_LIVE_LOG_DIR` read-only. Pass it to `make` or export it in the shell; putting this mount setting only in `tests/live/.env` does not configure Docker. Without log access, the two log-dependent tests explicitly skip. Authentication checks skip only when the target intentionally disables auth. These tests place no orders and do not restart terminals or hold the production log lock.

The same module reads the latest process's `BLAS_RUNTIME` startup record for every configured worker. It checks both the three environment limits and OpenBLAS's native thread-count getter. An absent, failed or stale record fails the test; it does not treat an environment variable as proof of the native limit. Deploy and restart API workers before testing this record on an older installation.

`make test-unit` is the offline suite: it runs inside a throwaway image with
the MT5 SDK stubbed, so it needs nothing but docker and finishes in seconds.

`make test-integration` is everything that needs real containers, driven by
pytest + testcontainers in [`tests/integration/`](https://github.com/psyb0t/mt5-httpapi/tree/master/tests/integration):

- **nginx routing** renders the config `config_helper.py` generates and boots
  real nginx against it with one VM deliberately absent, proving a single dead
  VM cannot stop nginx starting and taking every healthy terminal with it.
- **MCP unifier** builds the unifier image, stands it up next to a stub
  terminal, and checks that it routes to the right terminal, that a terminal
  which is down fails only the calls naming it, and that a broker/account pair
  you never configured is refused rather than routed somewhere plausible.
- **vm-watchdog** drives a real recovery through the built watchdog sidecar on
  a disposable Compose project.
- **wickworks lifecycle** recreates and restarts a VM with and without its
  sidecar and checks which of those strand the sidecar's network namespace.
- **blood-wicks lifecycle** runs the pinned blood-wicks image as the sidecar
  and checks that its healthcheck fails once the VM is recreated alone and
  passes again after the VM and the sidecar are recreated together.
- **override example** layers `docker-compose.override.yml.example`, with every
  block turned on and as copied, over a generated compose file and checks with
  `docker compose config` that compose accepts both and that noVNC ends up on
  loopback only.

It runs on the host because it starts sibling containers through the docker
socket. Its dependencies live in a reusable, gitignored `.venv-test/`; the
testcontainers fixtures remove the containers and networks they create after
the run, including on ordinary test failures.

`make test-go` runs the public client with the race detector in a pinned Go
container. The source mount is read-only and module/build caches are ephemeral.

`make status` is separate from the automated suite: it runs
[`scripts/status.sh`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/status.sh) against an already-running MT5 deployment and reports the
live terminals and read-only API checks. Each request may take 15 seconds (`STATUS_CURL_TIMEOUT` sets another limit); one that times out or cannot connect counts as a failed check and the remaining checks still run. The exit code is the number of failed checks.

`make lint` covers the scripts that run inside the VM as well as the host-side
shell: `.ps1`, `.bat` and `.cmd` get a pure-ASCII check; `.ps1` also gets a
parse check and PSScriptAnalyzer; `.sh` gets shellcheck and shfmt. The ASCII
rule is not cosmetic: Windows PowerShell 5.1 reads `.ps1` as ANSI unless the
file has a UTF-8 BOM, and `cmd.exe` reads batch files in the console code page, so a
multi-byte character inside a string literal gets mangled into a parse error you
won't see until the VM boots. `make format` fixes whatever shfmt flags.

## Ports

| Port  | Service                 | Override                          |
| ----- | ----------------------- | --------------------------------- |
| 8006  | noVNC (VM desktop)      | `NOVNC_PORT=9006 make up`         |
| 8888  | HTTP API (nginx, all terminals) | `API_HOST_PORT=9999 make up` |

`run.sh` writes an override you pass to `.env`, so a later `docker compose` command, including the vm-watchdog's recreate, publishes the same port. A later `make up` without the override keeps the port already in `.env`, so a second stack on other ports stays on them; pass the default (`NOVNC_PORT=8006 make up`) to go back.

In single-VM mode, only these two ports leave the docker network. A [multi-VM deployment](multi-vm-setup.md) publishes one distinct noVNC port per VM while keeping the single nginx API port. Per-terminal ports from `config.yaml` stay container-internal: nginx routes each terminal path to the owning VM over docker DNS, then that container's iptables DNAT forwards it into Windows. The API binds to loopback (`127.0.0.1:8888`) by default; use a private access option below for LAN or remote access.

noVNC is not bound to loopback. The generated compose file publishes it as `"${NOVNC_PORT:-8006}:8006"`, or `"<novnc_port>:8006"` for a VM that sets `novnc_port`, on every host interface, and it serves the VM desktop with the logged-in terminals; the `dockurr/windows` image asks for no password. Anyone on your network can click through it. `make up` rewrites `docker-compose.yml`, so a hand edit there is lost on the next run. Rebind it in `docker-compose.override.yml` instead; [`docker-compose.override.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.override.yml.example) has this block. `!override` replaces the generated list rather than adding to it:

```yaml
services:
  mt5:
    ports: !override
      - "127.0.0.1:${NOVNC_PORT:-8006}:8006"
```

Or firewall the port.

## Tailscale (optional)

Shove the API through your tailnet at `http://mt5-httpapi/<broker>/<account>/...`. This works with stock Tailscale or self-hosted Headscale. It deliberately uses plain HTTP inside WireGuard because bare MagicDNS names do not have matching certs and the tunnel already encrypts the traffic.

How it works: a `tailscale` sidecar joins the tailnet in its **own netns** (bridge mode, not host net) so it gets its own tailnet identity: ACLs scope to the sidecar's node only, and the host's tailscale (if any) stays out of the sidecar's inbound path. Tailscale Serve listens on port 80 inside that netns and proxies to the always-on `nginx` sidecar (`http://nginx:80`) over docker's internal network. nginx then strips `/<broker>/<account>/` and proxies to the right terminal via docker DNS. `nginx.conf` is auto-generated from `config.yaml`'s `terminals:` list on every `make up`; the Tailscale Serve config is wired in via the `tailscale serve` CLI from inside the sidecar (it needs the live FQDN, which only the CLI knows) and persisted in tailscaled state.

The sidecar runs in TUN mode (`TS_USERSPACE=false`) so a real `tailscale0` interface exists inside its netns. That means any outbound to `100.64.0.0/10` from the sidecar is routed via the sidecar's own tunnel under its tailnet identity, not via the host's `tailscale0` (if the host has one on a different account). Note the scope: this only applies to traffic originating in the sidecar's netns. The other containers (`nginx`, `mt5`) are on the docker bridge, not in the sidecar's netns, so any tailnet-bound traffic from them would still fall through to the host's tunnel. The default setup starts no tailnet traffic from those containers, so it doesn't bite, but if you add a service that does, put it on `network_mode: service:tailscale`.

**Setup**:

1. Set your auth key in `config/config.yaml`:
   ```yaml
   tailscale:
     auth_key: "tskey-auth-..."
     login_server: ""   # for Headscale, set "https://headscale.your.domain"
   ```

2. Add the `tailscale` service to `docker-compose.override.yml`, next to the generated `docker-compose.yml`. If you do not have that file yet, start from the example, then remove the `# ` in front of `services:` and in front of every line of the Tailscale block:

   ```bash
   cp docker-compose.override.yml.example docker-compose.override.yml
   ```

   Do not add it to `docker-compose.yml` itself: `make up` rewrites that file on every run. (nginx is always on; there is nothing to add for it.) The block is in [`docker-compose.override.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.override.yml.example).

3. `make up`. `run.sh` reads `config.yaml`, writes `TS_AUTHKEY` (and `TS_EXTRA_ARGS=--accept-dns=false --login-server=...` if Headscale) to `.env`, brings the stack up, waits for tailscaled to authenticate, and runs `tailscale serve reset` then `tailscale serve --bg --http=80 http://nginx:80` inside the sidecar to wire the tailnet :80 listener to nginx. It does that on every `make up` while `auth_key` is set and the sidecar is running; the Serve config also persists in `.data/tailscale/state`, so plain container restarts keep it.

**State persistence**: tailnet identity lives in `.data/tailscale/state/`. `make down`/`make up` reuses the existing login: `TS_AUTHKEY` is consumed only on first auth (or after `rm -rf .data/tailscale/state`). Use a reusable auth key if you expect to wipe state.

**Hostname**: the tailnet name comes from `TS_HOSTNAME` (default `mt5-httpapi`) on the `tailscale` service in `docker-compose.override.yml`.

**Multi-terminal URL scheme**:
```
http://mt5-httpapi/roboforex/main/account
http://mt5-httpapi/roboforex/main/symbols/EURUSD/rates?count=100
http://mt5-httpapi/ftmo/challenge1/positions
```

The API token (if set in `config.yaml`) still applies. Tailscale handles network-level access, the token handles application-level auth.

## Cloudflare Tunnel (optional)

If you absolutely need this shit on the public internet, cloudflared can dial out without opening firewall ports. One tunnel and hostname reach every terminal through `/<broker>/<account>/`.

**Setup**:

1. Install cloudflared on the host (one-off, only needed to create the tunnel):
   ```bash
   curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o /tmp/cloudflared
   sudo install /tmp/cloudflared /usr/local/bin/cloudflared
   ```

2. Authenticate, create a tunnel, and route a single hostname to it (must be a zone you control on Cloudflare):
   ```bash
   cloudflared tunnel login
   cloudflared tunnel create mt5-httpapi
   cloudflared tunnel route dns mt5-httpapi mt5-api.yourdomain.com
   ```

3. Drop the credentials and config into `.data/cloudflared/`:
   ```bash
   mkdir -p .data/cloudflared
   cp ~/.cloudflared/<tunnel-id>.json .data/cloudflared/creds.json
   ```

   Create `.data/cloudflared/config.yml`:
   ```yaml
   tunnel: <tunnel-id>
   credentials-file: /etc/cloudflared/creds.json

   ingress:
     - hostname: mt5-api.yourdomain.com
       service: http://nginx:80
     - service: http_status:404
   ```

4. Turn on the Cloudflare Tunnel block in `docker-compose.override.yml` (copy [`docker-compose.override.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.override.yml.example) to it first if you have none, then remove the `# ` in front of `services:` and the `cloudflared` lines), and `make up`. Editing `docker-compose.yml` itself does not last: `make up` rewrites it.

**Public URL scheme**:
```
https://mt5-api.yourdomain.com/roboforex/main/account
https://mt5-api.yourdomain.com/ftmo/challenge1/positions
```

Cloudflare terminates TLS at the edge, so you get HTTPS for free without managing certs. The connection from cloudflared to `nginx:80` is plain HTTP over the docker bridge, but it never leaves the host.

**Subdomain depth**: Cloudflare's free Universal SSL covers `*.yourdomain.com` but not deeper levels like `*.mt5.yourdomain.com`. Use a single subdomain directly under the root domain.

The API token still applies on top. Cloudflare gates the public reachability, the bearer token gates the application. Treat the public hostname as hostile and **always set `api_token` in `config.yaml`** when using this.

## Project structure

The repository layout is in the [README](https://github.com/psyb0t/mt5-httpapi#project-layout). What `make up` generates at run time, all of it gitignored:

```
data/                        Generated and volatile data
  win.iso                    Windows ISO
  storage/                   Single-VM disk (a multi-VM setup uses each VM's storage path)
  shared/                    Shared directory the VM mounts
    scripts/                 Windows scripts synced from scripts/
    config/                  Config synced from config/
    terminals/               MT5 installs per broker/account/instance
    logs/                    All log files
    mt5api/                  Python API package
  oem/                       First-boot scripts
  vm-group-<name>.txt        Terminals each VM owns (written by make up)
.data/                       Generated host-side state
  nginx/nginx.conf           nginx routes, written by make up
  tailscale/state/           Tailscale identity and Serve config
  cloudflared/               Tunnel credentials and config (yours)
.env                         Ports, token and sidecar settings, rewritten by make up
docker-compose.yml           Generated from config.yaml by every make up (unless hand-managed, see deprecations.md)
docker-compose.override.yml  Your additions to it (Tailscale, Cloudflare Tunnel, port binds); never touched
run.log                      Output of the last make up
```

## Concurrency and backpressure

The MT5 Python SDK is single-connection-per-process and not remotely fucking threadsafe. Concurrent `mt5.*` calls corrupt shared state, especially `last_error`, so the API holds one process-wide mutex for the **entire** request handler.

Knock-on effects you'll observe:

- **`/ping`** is the only SDK route that doesn't take the lock. The Chart Deployments, file API and `/compile` handlers never call the SDK and never take it either. Use it for liveness probes. It answers even when the SDK is stuck, and reports `sdk_threads_alive` and `sdk_oldest_alive_s`, so a stuck call shows up there first.
- On a `live` terminal the SDK runs in its own process (`python -m mt5api.sdk_worker`), started by the API process. A stuck SDK call freezes every thread of the process it runs in, so inside the API process it used to take `/ping` and the timeout itself down with it.
- Every `mt5.*` call has a hard 30s timeout, 50s for `order_send`. Both are fixed constants in the code (`MT5_CALL_TIMEOUT` and `CALL_TIMEOUTS` in `mt5api/mt5client.py`), not settings. A call that runs past it returns **`504 mt5 call timed out`**. MT5 keeps working on it, and its late answer is dropped. For history the terminal had to download, the same request usually answers once that is done.
- A 504 doesn't tell you whether the call did anything. An order can still fill after its caller got a 504, and the API never sends it again. See [Safe retries](trading-and-history.md#safe-retries-with-client_order_id).
- **`503 mt5 call is wedged`** with `Retry-After: 30` means the call was not sent. Either an earlier call that timed out is still running (a new call waits up to 15s for it first), or the SDK process is still starting, which can take minutes while the VM boots.
- If the terminal stops answering for good, the live health monitor restarts it after five failed checks. A check blocked by an SDK call that has run for less than 5 minutes doesn't count, because a terminal downloading history can be that slow. So a terminal stuck inside one call gets restarted after about 10 minutes.
- When too many requests pile up on the lock, new ones get **`503 queue depth N exceeds max M`** instead of waiting. Default cap is 20. The API process reads `MT5_MAX_QUEUE_DEPTH` from its environment; there is no `config.yaml` key and nothing passes it into the VM, so changing it means setting it in [`scripts/api_runner.bat`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/api_runner.bat).
- The health monitor is not subject to that cap, so client backpressure can't stop its check. It still waits for the lock like everyone else. If the lock stays held past 60s and no SDK call younger than 5 minutes is running, that check counts as a dead terminal (logged as `!!! MT5 LOCK HELD FOR OVER 60s !!!`). After five in a row it kills the terminal without making an SDK call, which releases whatever was stuck holding the lock, and the next check restarts the terminal.
- Every SDK call logs its timing (`<req_id> mt5.<fn> dur_ms=...`). A timeout or a refused call logs one error line with `TIMEOUT` or `WEDGED (<why the SDK process was not ready>)`, plus the process mode, request path, and how many SDK calls are still running. A call that finishes after its timeout logs `Dropped the late answer of mt5.<fn>` with its age, and a health check that doesn't count logs `Health check skipped reason=terminal_busy`. A replaced SDK process logs `Replacing the SDK process reason=<why>`.

If you see persistent 503/504 from a single terminal, check `data/shared/logs/api-<broker>-<account>-<instance>.log` for `TIMEOUT` and `WEDGED` lines. `TIMEOUT` names the call that got stuck; `WEDGED` lines are requests refused because that call was still running or the SDK process was not up yet.

## Memory per API process

Every API process imports numpy (the MetaTrader5 SDK needs it), and numpy's OpenBLAS starts a worker and sets aside a buffer for every CPU it sees. On a VM with many CPUs and many terminals that adds up before anything runs: ~780 MB committed per idle API process on a 40-vCPU VM, 41 GB for 53 terminals. Commit is what Windows can back with RAM plus pagefile, and tester agents need it too: when it runs out, tests fail with `no memory for ticks generating` and Windows can kill system processes. The API never does heavy linear algebra, so `api_runner.bat` runs it with `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS` and `MKL_NUM_THREADS` set to 1, which brought those 53 processes to 3.2 GB.

A `live` terminal's API has a second Python process for the SDK, which imports numpy with the same settings, so count two processes per live terminal and one per backtest terminal.

Each worker logs one `BLAS_RUNTIME` JSON record at startup with its PID, those three environment values and the thread count queried from every loaded OpenBLAS library. It observes the runtime without changing its limits. Inspection failure logs a warning and leaves the trading API running; the live regression test treats that warning as a failed verification.

## Many terminals per VM: the desktop heap

Every window, console and terminal in the VM's logged-on session takes memory from that session's desktop heap. Windows sizes it with the second field of `SharedSection=1024,20480,768` (KB) in `HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\SubSystems\Windows`: 20 MB by default. Each API process runs in its own console and each terminal and tester agent opens windows of its own, so a VM running 20 or more terminals runs out. Windows logs `Win32k` event 243, `A desktop heap allocation failed` (in `windows-events.log`), and every terminal launched after that exits about a second after `started for` with code 10053, before it signs in to the broker or starts the tester. Backtests fail with `terminal64.exe exited with code 10053` in bursts that last as long as the VM stays that full.

Raising it is opt-in: set `desktop_heap_kb` in `config.yaml` (see [installation-and-configuration.md](installation-and-configuration.md)). With it set, `start.bat` runs `scripts/desktop_heap.py --kb <value>` at every boot:

- It raises only the second field, and only when it is below the value; the rest of the registry value, its spacing and its registry type are kept. It never lowers the heap.
- A value it cannot parse (no `SharedSection`, a field that is not an unsigned integer such as `20480oops`, a missing field) is refused and nothing is written. Whitespace after a comma, as in `SharedSection=1024, 20480,768`, is accepted.
- Before its first write it saves the whole original value and its type to `%ProgramData%\mt5-httpapi\desktop-heap-original.json` on the VM, and never overwrites that copy. Before any later raise it checks that the existing JSON backup contains a string value and an integer registry type; an unreadable, malformed or incomplete backup blocks the write and remains untouched. `desktop_heap_kb: restore` writes it back. A registry export (Microsoft's [backup instructions](https://support.microsoft.com/en-us/windows/how-to-back-up-and-restore-the-registry-in-windows) cover Windows 11) is a second way back.
- A change only applies from the next boot, so `start.bat` reboots once through `reboot.bat`; `start.log` shows `desktop heap raised to 65536 KB (original saved to ...); reboot to apply` and, on the next boot, `desktop heap ok (>= 65536 KB)`. A marker in `%ProgramData%` stops a second reboot if the value does not survive the first.

Microsoft's [desktop heap article (KB 947246)](https://learn.microsoft.com/en-us/troubleshoot/windows-server/performance/desktop-heap-limitation-out-of-memory) advises against a second field above 20480 KB; it is written for Windows Server and interactive multi-user sessions. Tested with 65536 on Windows 11 Pro 22H2, build 22621.2283 (the dockur `VERSION: "11"` image), on a VM running about 50 terminals: `desktop_heap.py` raised the stock `SharedSection=1024,20480,768` to 65536 after saving it, left an already raised value alone, refused malformed `--kb` values and a restore with no saved original, and `--restore` wrote the stock value back. Booted from that stock value with `desktop_heap_kb: 65536`, `start.bat` raised it and saved the original, rebooted once, and the next boot logged `desktop heap ok (>= 65536 KB)`. An earlier version of the same 65536 KB change, applied unconditionally and without the backup, has run on two such VMs for about 6,000 backtests with no further 243 events and no 10053 launch aborts. Other Windows builds and values are untested.

## VM recreate and the TA sidecar

The TA sidecar (`mt5-ta` for the default VM, `<service>-ta` for the others) shares a VM's network namespace via compose
`network_mode: service:<vm>`. Docker resolves that binding once, at container
start, into an immutable `NetworkMode=container:<owner-id>`.

**Recreating the VM alone orphans the sidecar.** `docker compose up -d
--force-recreate <vm>` gives the VM a new ID and a fresh netns, but leaves the
sidecar pointed at the deleted owner. Its healthcheck detects the orphan and
reports unhealthy, but cannot repair the binding itself. Restarting the VM is
not a reliable alternative either: the owner ID survives a restart, but the
sidecar's netns does not.

The correct recreate operation names the VM together with its sidecar:

```bash
docker compose up -d --force-recreate mt5 mt5-ta
```

or, with the sidecar list discovered from the generated compose file:

```bash
./scripts/recreate-vm.sh mt5            # recreate mt5 + its sidecars
./scripts/recreate-vm.sh mt5 mt5-bulk   # both VMs + their sidecars
./scripts/recreate-vm.sh --dry-run mt5  # show what would be recreated
```

The script reads the compose files `make up` uses, `docker-compose.override.yml` included. This is covered by the real Compose lifecycle regression in
[`tests/integration/test_wickworks_lifecycle.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/integration/test_wickworks_lifecycle.py).

With `ta.engine: blood-wicks` the sidecar runs blood-wicks. Its image holds only the `wicks` binary, so instead of the Python script its healthcheck runs `wicks healthcheck` with `HEALTHCHECK_REQUIRE_TCP` set to the gateway services the script probes. It fails the same way when stranded, and everything above applies to it unchanged ([`tests/integration/test_blood_wicks_lifecycle.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/integration/test_blood_wicks_lifecycle.py)).

## Auto-recovery

The Windows VM(s) run inside `dockurr/windows` containers with a Docker healthcheck
([`scripts/healthcheck.sh`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/healthcheck.sh)) that probes every terminal port this VM owns. A crash
inside the guest (an unexpected shutdown such as Event 6008, a wedged terminal, an
OOM) leaves the **container** up while the **API** is dead, so
`restart: unless-stopped` never fires and nothing recovers it on its own.

### VM crash watchdog

`vm-watchdog` is a Compose-managed sidecar for exactly that case. It is part of
the project (`docker compose up -d` brings it up with everything else), with no
host cron, no systemd unit, no machine-specific checkout path. It polls Docker
health through the mounted unix socket and uses Docker's own
`State.Health.FailingStreak` as the source of truth.

Behavior:

- Scopes itself to this Compose project (`com.docker.compose.project`,
  discovered from its own container labels) and to the `dockurr/windows` VM
  image, so the VM sweep only ever recovers the VM containers, never nginx,
  the log rotator, or other containers. The netns sidecars get a second,
  narrower sweep of their own (below).
- **Recovers by recreating the VM together with its netns sidecars**, by
  running `scripts/recreate-vm.sh <service>`, the same helper documented above
  and covered by `tests/integration/test_wickworks_lifecycle.py`. It does not
  use `docker restart`: that keeps the container ID but gives the VM a fresh
  netns on start, which strands the TA sidecar exactly as recreating the
  VM alone does.
- Acts **only** after its Docker health has stayed `unhealthy`
  for `WATCHDOG_RETRIES` consecutive healthcheck failures (default `10`),
  one every `WATCHDOG_RETRY_INTERVAL` seconds (default `30`), so about 5 minutes
  by default. See [Watchdog retries](#watchdog-retries). A container that is
  healthy or still starting is never touched, so running backtests on a working
  VM are never interrupted: the healthcheck stays green the whole time a
  terminal is serving.
- Leaves a VM alone until it has been healthy once. The first `make up`
  installs Windows, Python and MetaTrader, and the API the healthcheck probes
  does not answer until that is done, which takes longer than the failing
  streak; recreating the VM then would only restart the install. A VM that has
  never been healthy is recovered only after `WATCHDOG_FIRST_BOOT_GRACE_SECONDS`
  (default `10800`, 3 hours) from when the watchdog first saw it, so an
  install that is truly stuck still gets a recovery.
- Waits while the VM is still busy with its disk. When a recovery is due, the watchdog asks Docker how many bytes the VM container read and wrote. If that adds up to `WATCHDOG_BUSY_IO_BYTES` or more (default `268435456`, 256 MiB) over the last `WATCHDOG_BUSY_WINDOW_SECONDS` (default `300`), it logs `recreate postponed` once and waits. On a host whose disk is saturated by something else, a boot can take more than 20 minutes and keeps reading the whole time; recreating it only starts the boot over on the same slow disk. A crashed or hung guest goes quiet, so it is recovered as before. The wait ends `WATCHDOG_BUSY_MAX_SECONDS` (default `7200`, 2 hours) after the VM turned unhealthy, so a guest that stays busy and never comes up is still recovered. `WATCHDOG_BUSY_IO_BYTES=0` turns the check off. If Docker cannot report the counters, the watchdog logs `cannot read block I/O` and recovers the VM as if the check were off.
- Keeps a tiny state record per VM on a named volume, keyed by compose
  project + service (`/state/<project>.<service>.json`, stable across the
  recreate that recovery performs, unlike a container id): last restart,
  attempt count, when the VM
  was last observed healthy, and whether it has ever been healthy.
- Enforces exponential backoff between recovery attempts
  (`WATCHDOG_BACKOFF_ATTEMPTS`, default `300,900,3600`: 5m, 15m, then 1h), so a
  VM that crashes again immediately after recovery is not restarted into a
  loop.
- Stops after `WATCHDOG_MAX_ATTEMPTS` consecutive failed recoveries (default
  `3`) and logs loudly, instead of threshing forever.
- Resets the attempt budget only after the VM has stayed **continuously**
  healthy for `WATCHDOG_RESET_SECONDS` (default `1800`), so a VM that recovered
  then crashed later gets a fresh budget. Any non-healthy observation (a
  `starting` container after a restart, or an `unhealthy` poll below the streak
  threshold) restarts that clock; it does not carry over from an earlier
  healthy run.
- Never selects itself, whatever `WATCHDOG_IMAGE_FILTER` is set to. It resolves
  its own full container id at startup and excludes it by equality (falling
  back to Docker's short-id hostname only if that inspect fails), and matches
  the image **repository exactly** (`dockurr/windows`, `dockurr/windows:5.14`,
  `dockurr/windows@sha256:…`, not `dockurr/windows-something`).
- `--dry-run` on its command line prints what it would do without touching
  any container. There is no environment switch for it: the watchdog does not
  read `WATCHDOG_DRY_RUN`.

#### Watchdog retries

Set how often a VM is checked and how many failed checks in a row it is allowed when you start the stack:

```bash
WATCHDOG_RETRY_INTERVAL=60 WATCHDOG_RETRIES=20 make up
```

`WATCHDOG_RETRY_INTERVAL` is in seconds. Both must be whole numbers of 1 or more. This example gives a VM about 20 minutes. `run.sh` writes them to `.env`, and a later `make up` without them keeps them; pass the defaults (`30` and `10`) to go back.

A scheduled reboot counts too: the APIs do not answer while Windows restarts and the terminals start. If that takes longer than the retries allow, the watchdog recreates the VM in the middle of its boot and the boot starts over. Time a reboot of your VM and set the two values so that interval times retries is well above it. The price is that a VM that really crashed also waits that long.

`docker-compose.yml` is yours after the first run, so one created before these settings existed ignores them. In the VM service's `healthcheck`, set `interval: "${WATCHDOG_RETRY_INTERVAL:-30}s"` and `retries: ${WATCHDOG_RETRIES:-10}`, and under `environment` of `vm-watchdog` add `WATCHDOG_MIN_FAILING_STREAK: "${WATCHDOG_RETRIES:-10}"`.

#### The stranded sidecar, which no VM ever reports

A sidecar joins its VM with `network_mode: service:<vm>`. Docker resolves that
**once**, at the sidecar's own start, into an immutable
`NetworkMode=container:<owner-id>`, and it builds a **fresh namespace every
time the owner starts**. So restarting the owner strands the sidecar: the
container id is unchanged, so nothing about the binding looks wrong, but the
namespace it points at is gone. The VM comes back perfectly healthy and the VM
sweep has nothing to act on.

That is not hypothetical here. On 2026-09-07 the `mt5` container exited cleanly
and `restart: unless-stopped` brought it back; its `wickworks` sidecar sat in
the dead namespace for **two days** (`FailingStreak` 13,700, only `lo` left,
every `/rates/ta` call 502-ing) with the VM green throughout.

The failing streak is the point. The sidecar's own healthcheck saw the fault
the whole time. There was simply no supervisor for it. So a second sweep
follows the VM sweep and applies the **same rule** (Docker health, past the
same `WATCHDOG_MIN_FAILING_STREAK`, the same backoff and attempt cap) to the
netns sidecars:

- It recreates **that sidecar alone** (`recreate-vm.sh <sidecar>` →
  `up -d --force-recreate --no-deps`). Nothing declares
  `network_mode: service:<sidecar>`, so the helper's own discovery returns
  nothing for it and exactly one container is touched. That is the documented
  repair, it is what an operator does by hand, and it leaves the VM and its
  terminals alone.
- It acts **only while the owner is a running, healthy VM of this project**. An
  unhealthy owner belongs to the VM sweep, which recreates owner and sidecars
  together. An owner that is not running is left alone too, and that one is
  load-bearing rather than a default: `/containers/json` lists running
  containers only, so a **stopped** owner is indistinguishable from a destroyed
  one. Recreating a sidecar under a stopped owner cannot work: the helper
  stops it first, then `up --no-deps` has no namespace to join, so the sidecar
  would end up stopped, invisible to both sweeps, and never retried. A
  `docker compose stop mt5` for maintenance must not cost you the sidecar.
- `container:<name>` and `container:<short-id>` are legal to write by hand and
  are not normalised anywhere, so the owner reference is matched by full id, by
  a 12-character-or-longer prefix, and by container name.

**This makes an orphan-aware sidecar healthcheck a requirement, not a nicety.**
A check that only probes loopback stays green inside a dead namespace, and
Docker health is this daemon's only source of truth, so nothing here will ever
fire for it. [`scripts/wickworks-healthcheck.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/wickworks-healthcheck.py) is the worked example: it
probes the owner's gateway services, which disappear the moment the namespace
does.

Set `WATCHDOG_WATCH_SIDECARS=0` to restore the VM-only scope.

Environment of the watchdog container: `WATCHDOG_INTERVAL_SECONDS`, `WATCHDOG_MIN_FAILING_STREAK` (set from `WATCHDOG_RETRIES`),
`WATCHDOG_IMAGE_FILTER`, `WATCHDOG_WATCH_SIDECARS`, `WATCHDOG_BACKOFF_ATTEMPTS`,
`WATCHDOG_MAX_ATTEMPTS`, `WATCHDOG_RESET_SECONDS`, `WATCHDOG_FIRST_BOOT_GRACE_SECONDS`, `WATCHDOG_BUSY_IO_BYTES`,
`WATCHDOG_BUSY_WINDOW_SECONDS`, `WATCHDOG_BUSY_MAX_SECONDS`, `WATCHDOG_COMPOSE_PROJECT`,
`WATCHDOG_STATE_DIR`, `WATCHDOG_DOCKER_SOCKET`, `WATCHDOG_SELF_ID`,
`WATCHDOG_PROJECT_DIR`, `WATCHDOG_RECREATE_SCRIPT`, `WATCHDOG_RECREATE_TIMEOUT`.

`WATCHDOG_PROJECT_DIR` is the **host** path of this project, and the compose
service mounts the project through at that same absolute path. Compose resolves
the relative bind mounts in `docker-compose.yml` client-side, so a
container-local path would rewrite every mount to something that does not exist
on the host. If it is missing the watchdog reports it at startup and refuses to
act, rather than falling back to a restart that looks like recovery and is not.

That path reaches compose as `MT5_PROJECT_DIR`, and compose interpolates it on
**every** command against `docker-compose.yml`, not only the first `up`:

- `run.sh` exports it for its own run **and writes it to `.env`**, so `make
  down`, `make logs` and a manual `docker compose …` keep working after `run.sh`
  has exited. Starting the stack some other way? Put
  `MT5_PROJECT_DIR=<absolute host path of this directory>` in `.env` yourself.
- The watchdog sets it explicitly in the environment of the `recreate-vm.sh` it
  runs (from its own `WATCHDOG_PROJECT_DIR`), because the container is not
  handed the host's shell variables. [`tests/test_vm_watchdog.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/test_vm_watchdog.py) runs the real
  helper under exactly that environment, and
  [`tests/integration/test_vm_watchdog_lifecycle.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/tests/integration/test_vm_watchdog_lifecycle.py) drives a real recovery
  through the built sidecar on a disposable Compose project.

### Busy is not dead, and hung is not busy

`healthcheck.sh` reports a port **healthy** when the TCP handshake completes but
no HTTP answer arrives inside the probe window: something is listening, the
guest is just saturated (a compile, a Strategy Tester run). Restarting a VM for
being busy would turn a slow batch into an outage.

That tolerance is **bounded**. A port that accepts TCP but stays silent for
`HEALTHCHECK_SLOW_GRACE` consecutive checks (default `10`, ≈5 minutes at the 30s
interval) is reported as `hung` and the check fails. From there the watchdog's
own streak gate (`WATCHDOG_MIN_FAILING_STREAK`, another ≈5 minutes) applies, so
a wedged API is recovered in roughly ten minutes rather than never. The
per-port counters live in `HEALTHCHECK_STATE_DIR` (default `/tmp/healthcheck-slow`
inside the VM container); an HTTP answer or a refused connection resets a port's
count, and a recreate starts every count from zero. A refused connection
(nothing listening) is `DOWN` immediately, as before. If the counters cannot be
written (a full disk), the bound is off for that check and the verdict says so:
`ok (slow but listening: …) [slow-state unwritable: hung detection off]`.

**Blast radius.** One hung terminal API is enough to mark the whole VM `DOWN`,
and the watchdog's recovery is the whole VM: every other terminal on it, and
whatever they were running, goes with it. That is the same rule the check has
always applied to a dead port; it is just now applied to a hung one after the
grace. When you catch a single wedged terminal before the watchdog does,
`POST /terminal/restart` on that terminal (see [REST API](rest-api.md)) is the
cheaper first response.

This complements the in-VM `MT5AutoReboot` scheduled task (see [Scheduled reboots](#scheduled-reboots)); operators who disable that
task still get crash recovery from the watchdog.

`/ping` writes no request log lines, so a probe never waits on `full.log`. The healthcheck probes every port of the VM at the same moment, and every log line takes that file's cross-process lock on the Shared folder: logging the probes queued about 90 writes on one lock per check, an idle `/ping` took 1.1 s on a 45-terminal VM and 5-10 s under load, and ports that were only busy crossed the hung bound. Every other request still logs its `->` and `<-` lines.

### Scheduled reboots

The `MT5AutoReboot` task in the VM runs `scripts/reboot.bat scheduled` on the schedule the `reboot:` block in `config.yaml` sets (see [Installation and configuration](installation-and-configuration.md#configconfigyaml)): every `interval` minutes (default 30), or once a day at `at` in `timezone` when `at` is set. `start.bat` writes the task on every boot from `config_helper.py reboot_schedule`, which prints `off`, `interval <minutes>` or `daily <HH:MM>` (the VM's UTC time of the next occurrence), and logs what it did to `start.log`: `MT5AutoReboot task ensured (every 30 min).`, `MT5AutoReboot task ensured (daily at 22:00 UTC).` or `Auto-reboot off in config.yaml, MT5AutoReboot task deleted.`, after any `WARN: reboot config:` lines about deprecated keys or invalid values.

A daily reboot follows DST because the UTC time is computed again on every boot for the next occurrence only, and the daily reboot is a boot. It can land an hour off only when no boot runs `start.bat` as far as the reboot step between a DST change and the next occurrence, for example when `start.bat` stopped earlier in that boot; the next boot that gets there corrects it.

Before rebooting, [`scripts/reboot_guard.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/reboot_guard.py) asks every API on the VM through `GET /busy` whether it is doing something a reboot would break:

- a backtest of that terminal is queued or running;
- a request that changes something is in flight: placing, modifying or closing an order or position (a new stop loss included), a deployment change, a file write, a compile, a terminal restart.

Reads (`GET`, `HEAD`, `OPTIONS`) never hold a reboot. While any API is busy the reboot waits and the guard checks again every 30 seconds. Each wait goes to `full.log` with the terminal and the reason, again whenever the reasons change and every 5 minutes while they do not:

```
[2026-10-09 22:10:01] [reboot-guard] reboot postponed (reason=busy, waited 0 min): teletrade/demo/default: backtest 3f2a... running
[2026-10-09 22:41:31] [reboot-guard] all 8 API(s) idle, rebooting (reason=idle)
```

When every API is idle the guard creates `reboot.draining` in the shared folder and checks once more. While that flag is fresh (under 2 minutes old) the APIs answer any new write with 503 `REBOOT_PENDING` and `Retry-After: 120`, so nothing starts in the seconds before the reboot. `start.bat` deletes the flag on the next boot.

`reboot.max_postpone` (minutes, default 360; the deprecated top-level `reboot_max_postpone` when there is no `reboot:` block) caps the wait, so a job that never ends cannot keep a wedged VM from its reboot. The guard then reboots anyway and logs `reason=max_postpone` with what was still busy. `0` turns the guard off. An API that does not answer counts as idle, and a guard that fails logs `reason=guard_error` and lets the reboot go ahead: the guard decides when, never whether. Reboots made during boot (`pip-changed`, `install-requested`, `desktop-heap`) happen before any API is up and skip the guard; they also happen with `reboot.enabled: false`, which only turns off the scheduled task.

### Startup after a reboot

`start.bat` runs at every logon through the `MT5Start` scheduled task, which `install.bat` creates on the first boot. On every boot after the install, `start.bat` runs [`scripts/ensure_start_task.ps1`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/ensure_start_task.ps1), which keeps three things true about that task: its logon trigger has no start boundary, it starts and keeps running on battery power, and it has no time limit. The start boundary matters most. `schtasks` sets it to the guest's local time when it creates the task, and a logon trigger never fires before its boundary. If the guest clock ran ahead during the first install and was corrected later, the boundary is in the future: every reboot logs on without starting MetaTrader or the API, and the watchdog recreates the VM into the same state. The script writes `MT5Start ok`, or `MT5Start re-registered (<what was wrong>)`, to `start.log`.

An install made before v4.34.3 is fixed the first time `start.bat` runs on the new scripts. If its trigger is already stuck, run `make up` to copy the new scripts, then start the task once by hand in the VM (noVNC): open a command prompt and run `schtasks /run /tn MT5Start`.

### The probe budget: why the ports are probed concurrently

The check's wall clock used to be the **product** of the probe timeout and the
terminal count. `PROBE_TIMEOUT_SECONDS` is 3, so a 24-terminal VM whose ports
are all silent took 72s against the compose `timeout: 30s`. Docker killed the
check before it reached a verdict and recorded `Health check exceeded timeout
(30s)` instead of naming the ports that were down.

That failure is worse than useless, because a supervisor cannot tell it apart
from a dead VM. It is also most likely exactly when it hurts most: every port
is slow while the VM is still booting its terminals, so a VM that was merely
starting looked identical to one that had crashed.

The probes therefore run **concurrently**, one background job per port. The
worst case is now one port's **host walk**, not one probe: each job still tries
the leased VM IP and then the two fallback hosts in turn, so the bound is
`PROBE_TIMEOUT_SECONDS × 3` = 9s, independent of terminal count. Keep three
times `PROBE_TIMEOUT_SECONDS` comfortably under the compose `timeout:`; at 10s
it would be 30s and the original bug is back.

**The verdicts travel in exit statuses, not in files, and that is the whole
point.** The obvious implementation gives each job a verdict file under a
`mktemp -d`. It is fine until the disk is full: the write fails, the parent
finds no verdict, and its fail-closed rule reports *every* terminal on the VM
as down. Ten of those in a row and the watchdog recreates a perfectly healthy
VM, destroying two dozen running backtests, because `/tmp` filled up. The
sequential loop this replaced needed no disk, and neither does this: each job
returns `0` up, `1` busy, `2` hung, `3` dead, `4` busy-but-the-counter-could-
not-be-written, and the parent reads them back with `wait` in port order.
Anything else, such as a job killed by a signal, is unknown and fails closed as down.

The only thing here that touches the disk is the slow/hung counter, and it is
deliberately off the path that decides up or down: if the counters cannot be
written the bound is off for that check and the verdict says
`[slow-state unwritable: hung detection off]`, while every port's liveness is
still whatever its probe actually found.

A port configured twice is probed once. Two terminals on one port is a
misconfiguration rather than a topology, and acting on it twice meant two jobs
writing one counter and, before the fan-out, a hung bound that fired at half
the configured grace. `config_helper.py` is where a duplicated port should be
reported; a healthcheck's job is liveness.

## The guest clock

Windows' own internet time sync cannot resolve `time.windows.com` from the VM (Time-Service event 134 on every boot), so nothing used to correct the guest clock when it drifted, and every timestamp the API and the Windows event log wrote drifted with it. The guest now asks other time servers, so the VM needs outgoing UDP port 123:

- On every boot, right after `install.bat` and before any terminal or API starts, `start.bat` runs [`scripts/sync_clock.py`](https://github.com/psyb0t/mt5-httpapi/blob/master/scripts/sync_clock.py). It gives the Windows time service `time.cloudflare.com` and three `pool.ntp.org` servers and tells it to sync, with up to 6 tries in case the network is not up yet.
- `start.bat`'s status loop runs it again every 10 minutes, so the clock stays right without a reboot.
- A boot logs `clock sync: ok` to `start.log` and `full.log`. A correction of more than 2 seconds is logged as `clock sync: guest clock moved by <n>s`. When no server answers, the clock is left alone and `WARN: clock sync: no time server answered` is logged. A clock problem never stops a boot.

The VM clock runs on UTC, so daylight saving never moves it. What moves is the broker's clock, and `utc_offset: auto` follows that while the API runs, using the guest clock for its measurements (see [Broker time vs real UTC](rest-api.md#broker-time-vs-real-utc)).

## Logs

Inside the VM's shared folder (`data/shared/logs/`):

- `install.log` - MT5 installation progress (install.bat)
- `start.log` - Boot sequence log (start.bat). Each boot logs `lock: ACQUIRED boot=<boot time> uptime=<n>s` near its start, where `uptime` is how long Windows had been running when `start.bat` took its lock. A normal boot shows about a minute; a much larger value means the guest was slow to log on, usually because the host disk or CPU was saturated.
- `pip.log` - Python package installation
- `api-<broker>-<account>-<instance>.log` - Per-terminal API logs (`default` when `instance` is unset)
- `windows-events.log` - Tailed Windows System + Application event logs (Warning/Error/Critical level only). Catches OOM kills (`Microsoft-Windows-Resource-Exhaustion-Detector`), terminal64.exe crashes (`Application Error`), BSODs (`BugCheck`), service failures, etc. The tailer remembers the time of the last event it wrote in `event-log-tailer.cursor` beside the log and resumes from there after a reboot, up to 24 hours back, so events from a slow boot and from boots that never reached `start.bat` are still written.
- `full.log` - Single narrative of all of the above with `[start]` / `[install]` / `[api:<broker>/<account>/<instance>]` / `[winevt]` / `[reboot]` / `[reboot-guard]` tags. `tail -f full.log` is the one-stop diagnostic view.

### Rotation

A small alpine sidecar (`log-rotator`) rotates every `*.log` in each VM's log directory daily and prunes archives older than 7 days. It also deletes dated journals older than the same retention period from each installed terminal's `logs/`, `Tester/logs/`, and `Tester/Agent-*/logs/` directories. It does not touch MQL5 expert logs, MetaEditor logs, reports, or backtest jobs. Naming: `full.log` → `full.log.YYYYMMDD.gz` (yesterday's date) at the next post-midnight wakeup. Idempotent, hourly check loop, no cron daemon needed.

Which log directories it walks:

- The generated compose file mounts one directory per distinct VM `log_dir` and lists them all in `LOG_DIRS`, separated by colons. A VM that sets no `log_dir` writes to `data/shared/logs/` (`/data/mt5-shared/logs` for a VM from the deprecated `vms.yaml`), so that directory is mounted and rotated too.
- A hand-managed `docker-compose.yml` copied from the old `docker-compose.yml.example` mounts `data/shared/logs/` and passes it as `LOG_DIR`.
- A listed directory that is not mounted is logged as `skipping <dir>: not mounted`, and the rotator still rotates the others.

Override defaults on the `log-rotator` service in `docker-compose.override.yml` ([`docker-compose.override.yml.example`](https://github.com/psyb0t/mt5-httpapi/blob/master/docker-compose.override.yml.example) has the block with every default):

- `RETAIN_DAYS` (default `7`) - how many days of rotated shared logs and dated MT5 journals to keep
- `INTERVAL` (default `3600`) - how often to check for the day boundary, in seconds

Truncation is in-place (the rotator gzips the live file into the archive, then `:>`-truncates the original) so the Python API's open log handle keeps writing without reopening.

The archives are gzipped because the live logs are sparse. Truncating the host file does not reset the Windows guest's write offset, so the guest keeps writing at its old position and the file comes back as a large hole with the real text at the end. Its apparent size keeps growing while its disk usage stays small. A plain copy would write the whole hole out as zeros, and gzip shrinks it to almost nothing. On its next pass the rotator gzips any archive an older version left uncompressed, and retention covers both `*.log.YYYYMMDD` and `*.log.YYYYMMDD.gz`.

#### Size cap on terminal journals

Retention alone does not bound the terminal journals, because it will not consider a journal until it is `RETAIN_DAYS` old. A high-frequency grid strategy logs every order placement, modification and cancellation, so a single backtest can write tens of gigabytes into *today's* journal, and the disk fills a week before that file is even eligible for the age pass.

So a journal still inside the retention window is reclaimed by size instead, once it goes quiet:

- `MAX_LOG_BYTES` (default `2147483648`, 2 GiB) - truncate any single journal larger than this
- `IDLE_MINUTES` (default `30`) - never touch a journal written more recently

Both are set on the `log-rotator` service in `docker-compose.yml` alongside `RETAIN_DAYS`. All three are validated at startup: a non-positive or non-numeric value exits non-zero rather than silently falling back to a default and quietly pruning on the wrong terms.

**What this does not do:** `IDLE_MINUTES` deliberately exempts a journal a backtest is actively writing, because truncating it destroys the diagnostics for the run producing it. So the cap reclaims the space *after* the run goes quiet; it will not stop a single runaway backtest filling the disk while it is still going. If that is your failure mode, the lever is the strategy's own logging, or a larger volume; the rotator only guarantees the space comes back afterwards instead of never. A journal over the cap and still active is logged as `over cap but still active, left alone` on each pass, so it is visible in `docker compose logs log-rotator` rather than silently skipped.

Oversized journals are truncated in place rather than deleted: the terminal holds them open, so unlinking the inode would leave `terminal64.exe` writing to a deleted file and the space would not come back until it exited. The same exclusions as the age pass apply: MQL5 expert logs, MetaEditor logs, reports and backtest jobs are never touched.

When shit breaks, check these first.
