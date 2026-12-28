---
title: "Market data"
description: "Find symbols, read contract specs, pull ticks and OHLCV bars, and run wickworks technical analysis on the bars in the same request."
sidebar_position: 6
---

# Market data API: get the fucking bars

Find symbols, inspect the contract details that brokers love making weird, pull ticks or OHLCV bars, and bolt on server-side TA in the same request.

## Contents

- [Symbols](#symbols)
- [OHLCV rates](#ohlcv-rates)
- [Rates with technical analysis](#rates-with-technical-analysis)
- [Tick history](#tick-history)
- [Economic calendar export](#economic-calendar-export)
- [REST routing and authentication](rest-api.md#api)
- [Technical-analysis workflows](clients-and-examples.md#technical-analysis)

## Symbols

| Method | Endpoint                 | Description                               |
| ------ | ------------------------ | ----------------------------------------- |
| GET    | `/symbols`               | List symbols (`?group=*USD*`). **Refused with 409 on a `mode: backtest` terminal**, which never attaches the SDK; see below. |
| POST   | `/symbols/import`        | Prime the symbol cache from a JSON body without touching the SDK, the safe path on a `mode: backtest` terminal. |
| GET    | `/symbols/:symbol`       | Symbol details                            |
| GET    | `/symbols/:symbol/tick`  | Latest tick                               |
| GET    | `/symbols/:symbol/rates` | OHLCV candles (`?timeframe=H1&count=100`, `?timeframe=H1&from=<unix>&count=-100`, or `?timeframe=H1&from=<unix>&to=<unix>`) |
| POST   | `/symbols/:symbol/rates/ta` | Same query params as `/rates`; JSON body `{indicators: {...}}`. Returns bars + wickworks TA analysis. |
| GET    | `/symbols/:symbol/ticks` | Tick data (`?count=100`, `?from=<unix>&count=-100`, or `?from=<unix>&to=<unix>`)                                            |

**GET `/symbols`**: array of symbol names:

```json
["EURUSD", "GBPUSD", "ADAUSD", "BTCUSD", "..."]
```

On success (unfiltered, i.e. no `?group=`) this also persists the list to that terminal's symbol cache, which the backtest INI builder reads to decide whether a broker's `symbol_suffix` applies (see [Backtesting](backtesting.md)). `GET /symbols` calls the MT5 SDK, so on a `mode: backtest` terminal, which never attaches the SDK, it is refused with 409 instead of triggering a full `mt5.initialize()` that would spawn `terminal64.exe` and hold the tester's single-instance lock, leaving the next backtest run with an empty report.

**POST `/symbols/import`**: prime a terminal's symbol cache directly, with no MT5 SDK call at all. This is the only supported way to prime a `mode: backtest` terminal: get the list from a live terminal on the same broker/account (`GET /symbols` there) or from the broker's own documentation, then post it here.

```bash
curl -X POST -H "Authorization: Bearer $MT5_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"symbols": ["EURUSD", "GBPUSD", "XAUUSD"]}' \
  "$MT5_API_URL/symbols/import"
```

```json
{"imported": 3, "cached": 3, "complete": false}
```

Each import is merged into the terminal's existing cache (a cache past `symbol_cache_max_age` counts as empty). The INI builder only skips `symbol_suffix` for a symbol when the cache is **complete**, because only the broker's full book can show that `EURUSD.i` does not exist. A partial list such as the one above is stored but never changes a remap. To make the cache complete, send the full book with `"complete": true`, which replaces the cache instead of merging:

```bash
curl -s "$LIVE_MT5_API_URL/symbols" \
  | jq '{symbols: ., complete: true}' \
  | curl -X POST -H "Authorization: Bearer $MT5_API_TOKEN" \
      -H 'Content-Type: application/json' --data-binary @- \
      "$MT5_API_URL/symbols/import"
```

An unfiltered `GET /symbols` on a `mode: live` terminal writes a complete cache itself. `symbol_cache_max_age` (default `7d`) takes seconds as a bare number or a duration with `d`/`h`/`m`/`s` units.

The body is bounded on three axes, each configurable at the top level of `config/config.yaml` or under the same name uppercased in the environment:

| Setting | Default | Enforced |
| ------- | ------- | -------- |
| `symbol_import_max_body_bytes` | `2097152` (2 MiB) | `413` from the declared `Content-Length`, before the body is parsed. A request with no `Content-Length` at all (chunked) is refused with `411`. |
| `symbol_import_max_symbols` | `20000` | `400`: entries in `symbols`, counted before deduplication. |
| `symbol_import_max_symbol_length` | `64` | `400`: characters per symbol, measured on the whitespace-stripped name. |

The defaults sit far above any real broker book (the widest seen in this fleet is 841 symbols, and MT5 itself caps a symbol name at 31 characters), so they only fire on input that was never going to be a usable symbol list. Nothing is written to the cache when a request is refused. Zero, a negative or a non-integer setting falls back to the default with a warning; there is no value that turns a cap off.

Other refusals: `400` when the body is not a JSON object with a `symbols` array of strings, when `complete` is not `true`/`false`, or when every name is empty after trimming whitespace; `500` `failed to write symbol cache` if the cache file can't be written.

**GET `/symbols/:symbol`**: full symbol info:

```json
{
    "name": "EURUSD",
    "description": "Euro vs US Dollar",
    "path": "Markets\\Forex\\Major\\EURUSD",
    "currency_base": "EUR",
    "currency_profit": "USD",
    "currency_margin": "EUR",
    "digits": 5,
    "point": 1e-05,
    "spread": 30,
    "spread_float": true,
    "trade_contract_size": 100000.0,
    "trade_tick_size": 1e-05,
    "trade_tick_value": 1.0,
    "trade_tick_value_profit": 1.0,
    "trade_tick_value_loss": 1.0,
    "volume_min": 0.01,
    "volume_max": 100.0,
    "volume_step": 0.01,
    "volume_limit": 0.0,
    "trade_mode": 4,
    "trade_calc_mode": 0,
    "trade_exemode": 2,
    "trade_stops_level": 1,
    "trade_freeze_level": 0,
    "swap_long": -11.0,
    "swap_short": 1.14064,
    "swap_mode": 1,
    "swap_rollover3days": 3,
    "margin_initial": 0.0,
    "margin_maintenance": 0.0,
    "margin_hedged": 50000.0,
    "filling_mode": 3,
    "expiration_mode": 15,
    "order_gtc_mode": 0,
    "order_mode": 127,
    "bid": 1.18672,
    "ask": 1.18702,
    "bidhigh": 1.18845,
    "bidlow": 1.1847,
    "askhigh": 1.1885,
    "asklow": 1.18475,
    "last": 0.0,
    "time": 1771027139,
    "select": true,
    "visible": true,
    "custom": false,
    "session_deals": 0,
    "session_buy_orders": 0,
    "session_sell_orders": 0,
    "session_open": 1.1869,
    "session_close": 1.18698,
    "price_change": -0.0219,
    "bank": "",
    "basis": "",
    "category": "",
    "exchange": "",
    "isin": "",
    "..."
}
```

There's a shitload of fields; these are the ones you'll actually use:

| Field                                     | What it is                                 |
| ----------------------------------------- | ------------------------------------------ |
| `bid`, `ask`                              | Current prices                             |
| `digits`                                  | Price decimal places                       |
| `point`                                   | Smallest price change                      |
| `trade_tick_size`                         | Minimum price movement                     |
| `trade_tick_value`                        | Profit/loss per tick per 1 lot             |
| `trade_contract_size`                     | Contract size (100000 for forex)           |
| `volume_min`, `volume_max`, `volume_step` | Lot size constraints                       |
| `spread`                                  | Current spread in points                   |
| `swap_long`, `swap_short`                 | Overnight swap rates                       |
| `trade_stops_level`                       | Min distance for SL/TP from price (points) |

**GET `/symbols/:symbol/tick`**:

```json
{
  "time": 1771150549,
  "bid": 0.3001,
  "ask": 0.3004,
  "last": 0.0,
  "volume": 0,
  "time_msc": 1771150549145,
  "flags": 1030,
  "volume_real": 0.0
}
```

### OHLCV rates

**GET `/symbols/:symbol/rates`** returns an array of OHLCV candles:

Timeframes: `M1` `M2` `M3` `M4` `M5` `M6` `M10` `M12` `M15` `M20` `M30` `H1` `H2` `H3` `H4` `H6` `H8` `H12` `D1` `W1` `MN1`

```json
{
  "time": 1771128000,
  "broker_time": 1771135200,
  "open": 0.2962,
  "high": 0.3006,
  "low": 0.2922,
  "close": 0.2979,
  "tick_volume": 4755,
  "spread": 30,
  "real_volume": 0
}
```

Both `/rates` and the `bars` array in `/rates/ta` include two opening times.

- `time` gives the candle open in UTC Unix seconds. Use it for range queries and comparisons across brokers.
- `broker_time` preserves the original integer seconds from MT5. Store it alongside `time` to audit historical conversions. The difference `broker_time - time` gives the offset applied to that candle, 7200 seconds in this example.

Keep using UTC for `from` and `to`. The usual [clock coverage requirements](rest-api.md#historical-timestamps) still apply.

Query params (rates):

| Param | Behavior |
| --- | --- |
| `timeframe` | Defaults `M1` |
| `count` | Signed integer (default `100`). Positive = N forward from `from` (or the last N if no `from`). Negative = `\|N\|` ending at `from` (or the last `\|N\|` if no `from`). Zero = empty result. Mutually exclusive with `to`. |
| `from` | Anchor (real UTC). Omitted = now. Accepts unix seconds, `YYYY_MM_DD_HH_MM_SS`, or `YYYY_MM_DD` (midnight UTC). |
| `to` | Range end (real UTC, same formats as `from`). Requires `from`. Returns only bars whose time is in `[from, to]` (inclusive), and `[]` when there are none, for example a window older than the terminal's history. No count cap beyond `terminal_info().maxbars`. Mutually exclusive with `count`. |

Examples:
- `?timeframe=H1&count=100`: last 100 H1 candles up to current bar
- `?timeframe=H1&from=1700000000&count=100`: 100 candles forward from anchor
- `?timeframe=H1&from=2024_01_15&count=-100`: 100 candles ending at midnight UTC on 2024-01-15
- `?timeframe=H1&from=2024_01_15_09_30_00&to=2024_01_15_16_00_00`: every H1 candle in the window

A `from` far before the data the terminal already holds makes MetaTrader download its history back to that date before it answers. On a fresh install that took minutes for an anchor at the 1970 epoch, and the terminal's API serves nothing else meanwhile, so the request ends in nginx's 504 after 60 seconds. Anchor reads near the data you need.

Use `count` when you want exactly N bars and do not care about the precise end time. Use `to` when you have a real window and want the whole damn thing. `count` adds weekend/holiday padding internally; `to` passes the range straight to `copy_rates_range`.

With `from` and a negative `count`, candles must have increasing UTC open times at or before `from`. The API retries an invalid page once. A repeated single bar beyond the anchor indicates the request predates available history and returns `[]`. Other persistent page failures return HTTP 502 so clients can retry the same cursor.

**MaxBars cap:** `terminal_info().maxbars` (visible at `GET /terminal`, MetaTrader's default 100,000) is the terminal's "Max bars in chart", and it limits two things. Per request, MetaTrader returns at most that many rows, and it answers nothing at all, not a shorter list, when a `count` reaches it, so a `count` whose absolute value is `maxbars` or more is refused with 400 and a body carrying `maxbars` and `max_count` (`maxbars - 1`, the largest `|count|` that works). For long backfills (for example M1 over a year, about 525k bars) chunk the time range client-side and stitch the results. It also sets the history depth: the terminal keeps about `maxbars` bars per symbol and timeframe, so at 100,000 M15 reaches back about 3 years and a window older than that returns `[]` however it is chunked. To keep more history, set [`max_bars`](installation-and-configuration.md#configconfigyaml) in `config.yaml`, which is written into the terminal's startup config on every boot; a change made in the terminal's Options dialog is lost at the next reboot.

Symbols are auto-selected into MarketWatch on first access, so backfilling rarely-traded instruments works without a manual select step.

`count` must be an integer: anything else (`1.5`, `abc`, `1e3`) is a 400 with `{"error": "'count' must be an integer"}`. An empty `count=` counts as not sent, except next to `to`, where it is still a 400 `use either 'count' or 'to', not both`. Errors on `/rates`, `/rates/ta`, `/ticks`, `/tick` and `/symbols/:symbol`:

| Status | When |
| --- | --- |
| 400 | Invalid `timeframe` or `flags`; `count` that is not an integer; `count` and `to` together; `to` without `from`; `from`/`to` not unix seconds or `YYYY_MM_DD[_HH_MM_SS]` |
| 404 | `Symbol X not found`, or `No tick for X` on `/tick` |

### Rates with technical analysis

**POST `/symbols/:symbol/rates/ta`** fetches candles exactly like `GET /symbols/:symbol/rates`, throws them at the [wickworks](https://github.com/psyb0t/docker-wickworks) sidecar, and gives you the bars and calculated TA together:

```json
{
  "symbol": "EURUSD",
  "timeframe": "H1",
  "bars": [ { "time": 1771146000, "open": 1.0832, "high": 1.0840, "low": 1.0828, "close": 1.0835, "tick_volume": 1234, "spread": 1, "real_volume": 0 } ],
  "ta": { "indicators": { "rsi": [ ... ], "macd": { ... } }, "...": "wickworks response" }
}
```

JSON body:

| Field | Required | Meaning |
| --- | --- | --- |
| `indicators` | yes | Non-empty object, the wickworks indicator spec. Each entry maps an output key to either `true` (run with defaults) or a flat params object (e.g. `{"length": 20, "std": 2}`); add `"type": "<name>"` only when the output key differs from the indicator name (e.g. `{"rsi21": {"type": "rsi", "length": 21}}` to run a second RSI under a custom key). See the [wickworks indicator catalog](https://github.com/psyb0t/docker-wickworks#available-indicators) for the full list of types, params, and output shapes. |
| `recentBars` | no | Ignored: the API never reads it. To get fewer bars back, lower `count` on the query string or slice client-side. |

VWAP bands come with the line when you pass `bands` (`true` for 1 and 2 standard deviations, or a list of widths), for example `{"vwap": {"anchor": "D", "bands": [1, 2]}}`.

The structure outputs (`orderBlocks`, `fvg`, `bosChoch`, `swingLevels`) are last-bar snapshots by default: capped, sorted by distance and limited to recent bars. For a backtest or a dataset, pass `{"history": true}` to get every object in confirmation order and use each one only from its `confirmedAt` bar on. Wickworks decides every object from the bars up to that bar, so nothing it reports there depends on later bars.

When the query yields no bars you get 200 with `"bars": []` and `"ta": null`, and wickworks is never called. Errors:

| Status | When |
| --- | --- |
| 400 | Missing or empty `indicators` object |
| 502 | wickworks unreachable or answered non-JSON: `{"error": "wickworks unreachable: ..."}` or `{"error": "wickworks returned non-JSON: ..."}` |
| 502 | wickworks refused the request: `{"error": "wickworks rejected request", "wickworks_status": N, "wickworks_body": {...}}`, plus the deprecated `wickworksStatus` / `wickworksBody` twins |

The sidecar runs inside the mt5 container's net namespace with no published ports, so only the mt5 process (and by extension this API) can reach it. Configure via `wickworks:` in `config.yaml`: `url` (default `http://20.20.20.1:8000/`, the dockurr gateway IP seen from inside the Windows VM) and `timeout` (default `30s`). The env vars `WICKWORKS_URL` and `WICKWORKS_TIMEOUT` win over both. Nothing else uses the sidecar: if you never call this endpoint, you can remove the `wickworks` service from `docker-compose.yml`, and the endpoint then answers 502.

Example:

```bash
curl -X POST -H "Authorization: Bearer $MT5_API_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"indicators":{"rsi":true,"macd":true}}' \
     "$MT5_API_URL/symbols/EURUSD/rates/ta?timeframe=H1&count=200"
```

Historical candle and tick requests follow the broker's clock at the requested instant. See [historical timestamps](rest-api.md#historical-timestamps) for clock detection, manual overrides and HTTP 409 responses.

### Tick history

**GET `/symbols/:symbol/ticks`** returns an array of ticks:

```json
{
  "time": 1771146325,
  "bid": 0.2973,
  "ask": 0.2976,
  "last": 0.0,
  "volume": 0,
  "time_msc": 1771146325123,
  "flags": 6,
  "volume_real": 0.0
}
```

Query params (ticks): same `count` / `from` / `to` model as rates: positive `count` = forward from `from`, negative = backward ending at `from`, `from+to` = range, `count` and `to` mutually exclusive, `to` requires `from`, and a `from+to` range returns only ticks whose time is in `[from, to]` (inclusive). **Without `from` you get the latest ticks**: the last `|count|` ticks up to now, whatever the sign of `count`, and the last 100 when you send no `count`. Ticks always come back oldest first, in every mode. MT5 has no call that reads ticks backward by count, so a backward read (a negative `count`, or no `from`) asks for a window ending at the anchor, starts at 60 seconds (longer for a big `count`) and doubles it until `|count|` ticks fit, 12 times at most, so the last window is 4096 times the first: about 2.8 days from the 60-second start, which crosses a weekend close, and longer for a `|count|` above 600. A symbol with no ticks in that time gives fewer than `|count|` ticks, or an empty array. Plus:

| Param | Values | Default | Meaning |
| --- | --- | --- | --- |
| `flags` | `ALL`, `INFO`, `TRADE` | `ALL` | `INFO` = bid/ask changes only (~10× smaller payload), `TRADE` = trades only, `ALL` = everything |

Examples:
- `?count=100`: the latest 100 ticks up to now (`?count=-100` and no `count` at all do the same)
- `?from=<unix>&count=-100`: the 100 ticks ending at that moment
- `?from=2024_01_15_14_30_00&count=500`: 500 ticks forward from that timestamp
- `?from=1700000000&count=-500`: 500 ticks ending at anchor
- `?from=2024_01_15_09_00_00&to=2024_01_15_10_00_00`: every tick in that 1-hour window

Tick-density warning: a liquid pair can shit out 10 to 100 ticks/sec. A one-hour `from+to` window can become millions of rows, so prefer `count` unless you genuinely need every twitch in the window.

Responses are gzip-compressed when the client sends `Accept-Encoding: gzip`, typically a 5 to 10× bandwidth reduction for large rate/tick fetches. `curl` honors this if you pass `--compressed`.

## Economic calendar export

### Calendar API

Call `GET /<broker>/<account>[/<instance>]/calendar` on a live-mode terminal with [Chart Deployments](chart-deployments.md) enabled. Startup builds the read-only exporter alongside the chart loader. A cold or expired request opens a temporary chart, exports the terminal's full calendar, and closes the chart. The cache uses SQLite on the Windows guest disk and refreshes on demand after ten minutes. Each broker, account and instance has its own cache, so one terminal's data cannot overwrite another's. The File API is only needed for manual CSV downloads.

```bash
curl --fail-with-body --get \
  -H "Authorization: Bearer $MT5_API_TOKEN" \
  --data-urlencode "from=2026-12-14T00:00:00Z" \
  --data-urlencode "to=2026-12-20T23:59:59Z" \
  --data-urlencode "currency=USD" \
  "$MT5_API_URL/calendar"
```

| Query parameter | Meaning |
| --- | --- |
| `from`, `to` | Optional inclusive UTC bounds. Use an ISO 8601 datetime with a timezone, Unix seconds, or the same `YYYY_MM_DD[_HH_MM_SS]` format as rates. A date by itself means midnight. Either bound can be omitted. |
| `currency`, `country` | Optional three-letter currency and two-letter country codes. |
| `importance` | Optional MT5 importance value. Use 0 for none, 1 for low, 2 for moderate or 3 for high. |
| `limit`, `offset` | Page size from 1 to 10,000 (default 1,000) and zero-based offset (default 0). |

The JSON includes `events`, `count`, `total`, `limit`, `offset`, `has_more`, `broker`, `account`, `instance`, `fetched_at` (UTC seconds) and `stale`. Omit both date bounds to page through all available history and scheduled releases. Use `fetched_at` to detect a refresh between pages. Each event includes `time` in UTC, the original `broker_time`, event details and numeric releases (missing fields are JSON null). The top-level `broker_utc_offset` is the offset measured with the snapshot. MT5 applies that offset to calendar rows across the whole archive, regardless of the offset in historical candles. [MetaQuotes calendar timing](https://www.mql5.com/en/book/advanced/calendar/calendar_cache_tester)

Fresh pages read the SQLite index without opening a chart. When a snapshot expires, the route serves the last good export with `stale: true` while it refreshes. If there is no snapshot, the request that starts the export waits up to 40 seconds by default. Change the wait in `config/config.yaml`:

```yaml
calendar:
  cold_wait_timeout: "1m30s"
```

The setting accepts duration strings or nonnegative integer seconds. Use `0s` to start a cold export and return immediately. If the export is still running when the wait ends, the route returns `503 CALENDAR_UNAVAILABLE` with `Retry-After`. Restart the stack with `make up` after changing the setting so the API and its proxy use the same value. The client should use a timeout longer than the configured wait.

### Live calendar updates

Set `calendar.live_updates: true` in `config/config.yaml` and restart the deployment with [Chart Deployments](chart-deployments.md) enabled. Each live terminal runs a separate read-only watcher. It checks MT5 for changes every 10 seconds by default. Change `calendar.live_poll_interval` to a positive duration such as `5s` or to an integer number of seconds. The update can arrive on the first poll after MT5 receives it. MT5 can receive a number after its scheduled release time.

Poll `GET /calendar/updates` for the event types you care about. The request returns changes the watcher has already collected.

```bash
curl --fail-with-body --get \
  --header "Authorization: Bearer $MT5_API_TOKEN" \
  --data-urlencode "event_ids=100,101,102" \
  --data-urlencode "since=30m" \
  "$MT5_API_URL/calendar/updates"
```

| Parameter | Meaning |
| --- | --- |
| `event_ids` | Comma-separated MT5 `event_id` values from the calendar. Each ID selects an event type and all its matching releases. |
| `from` | Inclusive start of the observation window. Uses the same datetime formats as `GET /calendar`, including ISO 8601 with a timezone, Unix seconds, and `YYYY_MM_DD[_HH_MM_SS]`. |
| `since` | A window relative to the request time, such as `30m` or `1h30m`. With `from`, the later bound applies. |
| `after` | Optional cursor from a previous response. The API returns changes strictly after this cursor, subject to the supplied filters. |

`from` and `since` filter when the watcher **saw the change**, so a revision to an older release can appear in the current window. Use `GET /calendar` for scheduled release times. A matching row in a filtered response includes its own `observed_at` and `broker_utc_offset` because a page can contain several batches.

Poll with the same window to look back on each request. Save the cursor after processing the response and send it as `after` on your next poll to continue from that batch. At the end of the feed, the API returns the same cursor and an empty `changes` list. When `has_more` is true, use the returned cursor to fetch the next page immediately. Keep `from` fixed during a page walk if you need a fixed window. A request without arguments returns the current cursor and an empty `changes` list. Use `after=0` to replay the batches on disk from the start.

Changes use the same event fields as the snapshot. A release can appear again when its actual value or another field changes. MT5 can report only the latest state of an event that changes several times between polls. To load historical and scheduled events, get the initial cursor before requesting [the calendar snapshot](#calendar-api), then apply changes by `value_id`.

The top-level `observed_at` and `broker_utc_offset` describe the last batch read by the request. `last_checked_at` is the latest successful poll, even if it found no changes. Timestamps are UTC Unix seconds. `live: false` means the watcher missed three poll intervals. Back off and retry with the last processed cursor. A feed that has yet to start returns HTTP 503 with `Retry-After`. The API returns HTTP 409 if the cursor is ahead of the terminal's feed. If the terminal's stored feed was rebuilt, fetch a new cursor and snapshot.

### Manual CSV

The [MT5 News Calendar Exporter](https://github.com/psyb0t/mt5-httpapi/blob/master/assets/experts/MT5NewsCalendarExporter.mq5) reads the economic calendar from a connected MT5 chart. Compile the standalone source in MetaEditor or through [POST /compile](compiling.md). Attach the compiled expert to an unused chart, or stage and attach it through [Chart Deployments](chart-deployments.md). It places no orders and runs once per attachment or input change.

| Expert input | Meaning |
| --- | --- |
| `InpFrom` | First broker-server date and time to include. Zero starts at the beginning of available history. |
| `InpTo` | Last broker-server date and time to include. Zero includes future releases already scheduled in MT5. |
| `InpExportName` | File name without the extension. Defaults to `calendar`. Use 1 to 64 ASCII letters, digits, underscores or hyphens. |

Leave both dates at zero to export all available countries, currencies and impacts. Either bound can be set independently. A date entered at midnight includes events at that timestamp only on the final day. Use 23:59:59 to include the rest of that day.

The expert writes `MQL5/Files/NewsCalendar/<name>.csv` in the terminal data directory. With the [File API](files.md) enabled, download it through the same terminal's API endpoint after its Experts log shows `news_calendar export_complete`:

```bash
curl --fail --silent --show-error \
  -H "Authorization: Bearer $MT5_API_TOKEN" \
  "$MT5_API_URL/files/MQL5/Files/NewsCalendar/calendar.csv" \
  --output calendar.csv
```

The UTF-8 CSV contains release and event IDs, broker-server timestamps, event names, country, currency, importance, time mode, unit, multiplier, revision, source URL and actual, forecast, previous and revised previous values. Missing values are empty. If MT5 supplies a release without its event or country details, the CSV keeps the release and leaves the unavailable fields empty. The completion log reports how many rows had missing details. `broker_time` and `period_broker_time` are integer seconds on MT5's broker clock. For calendar events, use the broker offset measured when the CSV was exported before comparing against UTC data. The file is a snapshot of the terminal's current calendar, which can include revised values.

Calendar calls can take time on a cold terminal. A failed export preserves any previously completed CSV with that name. Wait for the completion message or choose a fresh name for each run. Run the exporter on a chart to prepare files for backtests, since the Strategy Tester does not provide the live calendar.
