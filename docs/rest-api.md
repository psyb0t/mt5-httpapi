---
title: "REST API"
description: "URL routing per broker and account, bearer auth, health checks, terminal control, account info, broker time and the full endpoint index."
sidebar_position: 5
---

# REST API: MT5 without the clicky bullshit

One HTTP surface for routing, auth, health, terminal control, account state, and MT5's cursed broker-time timestamps.

## Contents

- [Routing and authentication](#api)
- [All endpoints](#all-endpoints)
- [Errors](#errors)
- [Health](#health)
- [Terminal](#terminal)
- [Account](#account)
- [Broker time vs real UTC](#broker-time-vs-real-utc)
- [Market data](market-data.md)
- [Trading and history](trading-and-history.md)
- [Backtesting](backtesting.md)
- [Compiling MQL5](compiling.md)
- [Chart Deployments](chart-deployments.md)
- [File API](files.md)

## API

nginx puts every terminal behind one loopback-only host port, `http://localhost:8888`. The path tells it which broker/account process gets the request:

```
http://localhost:8888/<broker>/<account>/...
```

When you configure explicit terminal instances, route to them like this:

```
http://localhost:8888/<broker>/<account>/<instance>/...
```

Example: with a `roboforex/main` terminal in `config.yaml`'s `terminals:` list, hit `http://localhost:8888/roboforex/main/ping`. The `/<broker>/<account>/` prefix is stripped by nginx and the rest is proxied to that terminal's API process inside the VM. The `default` instance answers on both `/<broker>/<account>/...` and `/<broker>/<account>/default/...`. A path that matches no configured terminal gets nginx's plain-text `404 no route`.

If `api_token` is set in `config.yaml`, include the token on every request:

```bash
export MT5_API_TOKEN=$(python3 scripts/config_helper.py api_token)
curl -H "Authorization: Bearer $MT5_API_TOKEN" http://localhost:8888/roboforex/main/ping
```

A missing or wrong token gets `401 {"error": "unauthorized", "code": "UNAUTHORIZED"}`. `POST /compile` also takes the compile-only `compile_api_token` and answers its 401 as `{"ok": false, "log": "unauthorized"}`; see [Compiling MQL5](compiling.md).

### All endpoints

Every path below goes after `/<broker>/<account>[/<instance>]`.

| Endpoints | Page |
| --- | --- |
| `/ping`, `/error`, `/busy`, `/terminal`, `/terminal/init`, `/terminal/shutdown`, `/terminal/restart`, `/account` | This page |
| `/symbols`, `/symbols/import`, `/symbols/:symbol`, `/symbols/:symbol/tick`, `/symbols/:symbol/rates`, `/symbols/:symbol/rates/ta`, `/symbols/:symbol/ticks` | [Market data](market-data.md) |
| `/calendar` (only with `chartctl.enabled`, live mode) | [Economic calendar](market-data.md#calendar-api) |
| `/calendar/updates` (Chart Deployments, live watcher enabled) | [Live calendar updates](market-data.md#live-calendar-updates) |
| `/positions`, `/positions/:ticket`, `/orders`, `/orders/:ticket`, `/history/orders`, `/history/deals` | [Trading and history](trading-and-history.md) |
| `/backtest`, `/backtest/build-ini`, `/backtest/build-set`, `/backtest/:job_id`, `/backtest/:job_id/report`, `/backtest/:job_id/log`, `/backtest/:job_id/tail`, `/backtest/:job_id/cancel` | [Backtesting](backtesting.md) |
| `/compile` | [Compiling MQL5](compiling.md) |
| `/files`, `/files/:path`, `/compile/files`, `/compile/files/:path` (only with `files.enabled`) | [File API](files.md) |
| `/experts`, `/sets`, `/deployments`, `/charts`, `/loader`, `/webrequest` and their subpaths (only with `chartctl.enabled`, live mode) | [Chart Deployments](chart-deployments.md) |
| `/mcp` (per-terminal MCP server, same bearer check) | [MCP and agents](mcp-and-agents.md) |

Routes of a feature that is off don't exist, so they answer 404.

### Errors

The API's own errors are JSON with an `error` string. The common ones any route can throw at you (the 503/504 MT5 ones only on routes that call the SDK):

| Status | When |
| --- | --- |
| 401 | Missing or wrong bearer token |
| 413 | Body over `max_request_body_bytes` (4 MiB) or, for uploads, `max_upload_body_bytes` (25 MiB); see [Installation and configuration](installation-and-configuration.md). `POST /compile` skips this check and caps its body itself ([Compiling MQL5](compiling.md)), and `POST /symbols/import` has a tighter cap of its own |
| 503 | `MT5 not initialized`, queue full, or `mt5 call is wedged` (with `Retry-After`); see [Concurrency and backpressure](operations.md#concurrency-and-backpressure) |
| 503 | `MT5 not initialized` on a `mode: backtest` terminal, every time, from every route that reads or trades through the SDK (account, terminal info, symbol details, ticks, rates, orders, positions, history); retrying never helps, and `/ping` shows the `mode`. There `GET /symbols` answers 409 instead and `POST /terminal/init` answers 500 |
| 503 | `REBOOT_PENDING` on a write right before a scheduled reboot (with `Retry-After: 120`) |
| 504 | `mt5 call timed out` |

Some errors come from Flask or nginx instead and are HTML or plain text, not JSON: an unknown path or method on a terminal (Flask's 404 or 405 page, which includes the routes of a feature that is off), a `POST /orders`, `PUT /orders/:ticket` or `PUT /positions/:ticket` body sent without `Content-Type: application/json` (415) or with broken JSON (400), an unhandled exception (500), and nginx's own 404 `no route`, 413, 502 and 504. Check the `Content-Type` before parsing an error body.

### Health

| Method | Endpoint | Description       |
| ------ | -------- | ----------------- |
| GET    | `/ping`  | Is this thing on? |
| GET    | `/error` | Last MT5 error    |
| GET    | `/busy`  | Whether a VM reboot now would break work here |

**GET `/ping`** (`mode` is `live` or `backtest`):

```json
{ "status": "ok", "mode": "live", "sdk_threads_alive": 0, "sdk_oldest_alive_s": null }
```

`/ping` takes no MT5 lock, so it answers even while an SDK call is stuck. `sdk_threads_alive` is the number of SDK calls running right now, and `sdk_oldest_alive_s` is the age of the oldest in seconds, or `null` when there are none. See [Concurrency and backpressure](operations.md#concurrency-and-backpressure).

**GET `/error`**:

```json
{ "code": 1, "message": "Success" }
```

**GET `/busy`**: what this terminal's API is doing that a scheduled VM reboot would break. The reboot waits while any API on the VM says `busy`; see [Scheduled reboots](operations.md#scheduled-reboots).

```json
{
  "busy": true,
  "reasons": ["write_in_flight POST /orders (0.4s)"],
  "backtests": [],
  "writes_in_flight": [{ "method": "POST", "path": "/orders", "seconds": 0.4 }],
  "draining": false
}
```

`backtests` lists this terminal's queued and running backtests, and cancelled ones whose worker is still stopping, as `job_id` and `status`. `writes_in_flight` lists requests other than `GET`, `HEAD` and `OPTIONS` that have not finished. `draining` is true in the seconds before a reboot, when every write answers 503 `REBOOT_PENDING` with `Retry-After: 120`.

### Terminal

| Method | Endpoint             | Description               |
| ------ | -------------------- | ------------------------- |
| GET    | `/terminal`          | Terminal info             |
| POST   | `/terminal/init`     | Initialize MT5 connection |
| POST   | `/terminal/shutdown` | Disconnect this API process from the MT5 SDK |
| POST   | `/terminal/restart`  | Kill and relaunch this terminal process      |

**GET `/terminal`**:

```json
{
  "build": 5602,
  "codepage": 0,
  "commondata_path": "C:\\Users\\Docker\\AppData\\Roaming\\MetaQuotes\\Terminal\\Common",
  "community_account": false,
  "community_balance": 0.0,
  "community_connection": false,
  "company": "Your Broker Inc.",
  "connected": true,
  "data_path": "C:\\Users\\Docker\\Desktop\\Shared\\mybroker",
  "dlls_allowed": true,
  "email_enabled": false,
  "ftp_enabled": false,
  "language": "English",
  "maxbars": 100000,
  "mqid": false,
  "name": "MyBroker MetaTrader 5",
  "notifications_enabled": false,
  "path": "C:\\Users\\Docker\\Desktop\\Shared\\mybroker",
  "ping_last": 0,
  "retransmission": 0.003,
  "trade_allowed": true,
  "tradeapi_disabled": false,
  "broker_utc_offset_hours": 3.0,
  "broker_utc_offset_seconds": 10800,
  "broker_utc_offset_mode": "auto",
  "broker_utc_offset_status": "measured",
  "broker_utc_offset_measured_at": 1764171000.5,
  "broker_utc_offset_clock": "vm",
  "broker_utc_offset_error": null
}
```

**POST `/terminal/init`**, **POST `/terminal/shutdown`**, and **POST `/terminal/restart`**:

```json
{ "success": true }
```

On failure `init` answers 500 `{"success": false, "error": "<MT5 last_error>"}` and `restart` answers 500 `{"success": false, "error": "Terminal restart failed"}`.

The API initializes itself on the first real request. You almost never need to poke these endpoints by hand unless the terminal is being a dick.

`shutdown` leaves `terminal64.exe` running; a later MT5-backed request can initialize the SDK connection again. `restart` kills and relaunches only the terminal selected by this API process and may take several minutes.

### Account

| Method | Endpoint   | Description          |
| ------ | ---------- | -------------------- |
| GET    | `/account` | Current account info |

**GET `/account`**:

```json
{
  "login": 12345678,
  "name": "Your Name",
  "server": "MyBroker-Server",
  "company": "Your Broker Inc.",
  "currency": "USD",
  "currency_digits": 2,
  "balance": 10000.0,
  "credit": 0.0,
  "profit": 0.0,
  "equity": 10000.0,
  "margin": 0.0,
  "margin_free": 10000.0,
  "margin_level": 0.0,
  "margin_initial": 0.0,
  "margin_maintenance": 0.0,
  "margin_so_call": 70.0,
  "margin_so_so": 20.0,
  "margin_so_mode": 0,
  "margin_mode": 2,
  "assets": 0.0,
  "liabilities": 0.0,
  "commission_blocked": 0.0,
  "leverage": 500,
  "limit_orders": 0,
  "trade_allowed": true,
  "trade_expert": true,
  "trade_mode": 0,
  "fifo_close": false
}
```

No account logged in: 404 `{"error": "No account logged in"}`.

### Broker time vs real UTC

MT5 returns timestamps as integer seconds or milliseconds. On feeds that encode broker wall time, the same event at 12:00 UTC appears as 14:00 on a UTC+2 server. Check historical offsets separately because archived data can follow a different clock.

Set `utc_offset` per terminal in `config.yaml`. `auto` is the recommended value for live terminals:

```yaml
terminals:
  - broker: roboforex
    account: main
    port: 6542
    utc_offset: auto
```

Most brokers move their server clock twice a year, so a fixed number is an hour wrong for half the year. With `auto`, the terminal's API works the offset out itself:

- It reads the latest tick of up to five busy, near-24h symbols the broker lists (EURUSD, GBPUSD, USDJPY, BTCUSD, XAUUSD, with any suffix) and compares each tick's broker time with the VM's clock, which is [synced with internet time servers](operations.md#the-guest-clock). `broker_utc_offset_clock` is `vm` once a value was measured; before v4.44.2 it could also be `host`.
- It measures only while the terminal is connected to its trade server (`terminal_info().connected`). A terminal that is still starting or reconnecting can answer with cached quotes, which say nothing about the current time.
- It rounds to 30 minutes. Only fresh ticks count: a tick must have moved since the previous measurement and land within 5 minutes of a whole step. The first test matters because a closed market's last tick that happens to be a whole number of half hours old also lands on a step: two hours after the Friday close, a UTC+2 broker's closing ticks read as UTC+0. Stale ticks are dropped before anything is compared, so on a weekend the closed forex and metal symbols cannot outvote a live crypto symbol. With no fresh tick nothing changes (`broker_utc_offset_error` is `stale ticks (market closed?)`).
- Two or more fresh ticks must agree. A single fresh tick (a weekend with only crypto open) is still used, because that is all there is and a wrong saved value has to be able to recover, but it never counts as a first measurement on its own: it goes through the confirmation rule below even when nothing is saved yet. The value must be within plus or minus 14 hours.
- A change from a known value needs two readings in a row when it is exactly one hour (a daylight saving step) and three readings in a row for any other jump, so one odd reading never shifts every timestamp, and a wrong saved value gives way after three.
- It measures every 5 minutes, and every minute until the first good reading, so a broker's clock change is picked up within minutes of the weekly open.
- Only an accepted measurement is saved next to the terminal (`broker_utc_offset.json`), and it is used from the next start, so a restart while the market is closed keeps the right value. Every save is logged with the readings behind it. With nothing saved yet the offset is `0` until the first measurement.

`auto` needs a live-mode terminal; a `mode: backtest` terminal has no SDK session to measure with and keeps `0`.

A fixed offset such as `"3h"` or `"-2h"` still works for brokers with a constant clock. See [terminal settings](installation-and-configuration.md#configconfigyaml).

#### Historical timestamps

Rates, ticks, technical analysis and order/deal history use the broker's clock at each requested instant. The API splits UTC ranges at offset changes before calling MT5, then converts the returned timestamps back to UTC. The response fields still use Unix seconds for `time` and Unix milliseconds for `time_msc`. Daily bars still open at the broker's session boundary, expressed in UTC. Each [OHLCV candle](market-data.md#ohlcv-rates) also carries the original MT5 value in `broker_time`.

With `utc_offset: auto`, the API fits a clock rule to up to 52 weekends of hourly FX bars and checks it against the live measured offset. It needs at least 30 usable weekends. Only a few weekends a year tell the US and European clock rules apart, so when two rules tie on the last year, the API compares them again over up to 208 weekends of history. Auto covers history from the first weekend of the last year used by the fit. Set `broker_clock` to an independently verified rule, or provide verified `offset_periods` for older history or an account that changed its clock. A period overrides the rule inside its UTC bounds.

When a broker's clock goes back, one hour of its wall time repeats. A request may start or end inside that hour. If the clock is unknown for the requested period, or a returned tick, candle or trade falls in the repeated hour and could mean two different times, the API returns HTTP 409 with `BROKER_CLOCK_UNAVAILABLE`. If MT5 fails one part of a split range, the API returns HTTP 502.

`GET /terminal` reports the live measurement in `broker_utc_offset_seconds`, `broker_utc_offset_status`, `broker_utc_offset_measured_at` and `broker_utc_offset_error`. The fitted or configured historical rule appears in `broker_clock_rule` as its standard offset and DST region. `broker_clock_verified_from` is the earliest supported instant for an automatic fit. Live trading operations use the current offset.

A terminal with no historical clock settings and a fixed `utc_offset` of zero passes raw broker timestamps through unchanged.
