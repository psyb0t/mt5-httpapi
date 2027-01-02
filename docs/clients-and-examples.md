---
title: "Clients and examples"
description: "Copy-paste curl calls, the typed Go client in clients/go, and technical analysis request examples for the REST API."
sidebar_position: 16
---

# Clients, examples, and copy-pasteable shit

Working REST calls, the typed Go client, and TA examples. Copy the bit you need and get on with your life.

## Contents

- [Examples](#examples)
- [Go client](#go-client)
- [Technical analysis](#technical-analysis)
- [Chart Deployments script](#chart-deployments-script)
- [REST API overview](rest-api.md)
- [Market data API](market-data.md)
- [Trading and history API](trading-and-history.md)
- [Backtesting](backtesting.md)

## Examples

```bash
export MT5_API_URL=http://localhost:8888/roboforex/main
export MT5_API_TOKEN=$(python3 scripts/config_helper.py api_token)  # empty when no auth is configured

# Check your balance
curl -H "Authorization: Bearer $MT5_API_TOKEN" $MT5_API_URL/account

# Grab some EURUSD H4 candles
curl -H "Authorization: Bearer $MT5_API_TOKEN" "$MT5_API_URL/symbols/EURUSD/rates?timeframe=H4&count=100"

# YOLO 1000 ADAUSD with SL and TP
curl -X POST -H "Authorization: Bearer $MT5_API_TOKEN" $MT5_API_URL/orders \
  -H "Content-Type: application/json" \
  -d '{"symbol": "ADAUSD", "type": "BUY", "volume": 1000, "sl": 0.25, "tp": 0.35}'

# Place a pending buy limit
curl -X POST -H "Authorization: Bearer $MT5_API_TOKEN" $MT5_API_URL/orders \
  -H "Content-Type: application/json" \
  -d '{"symbol": "ADAUSD", "type": "BUY_LIMIT", "volume": 1000, "price": 0.28, "sl": 0.25, "tp": 0.35}'

# Move your SL and TP
curl -X PUT -H "Authorization: Bearer $MT5_API_TOKEN" $MT5_API_URL/positions/12345 \
  -H "Content-Type: application/json" \
  -d '{"sl": 0.27, "tp": 0.36}'

# Close half
curl -X DELETE -H "Authorization: Bearer $MT5_API_TOKEN" $MT5_API_URL/positions/12345 \
  -H "Content-Type: application/json" \
  -d '{"volume": 500}'

# Close the whole position
curl -X DELETE -H "Authorization: Bearer $MT5_API_TOKEN" $MT5_API_URL/positions/12345

# Hit different terminals when running multi-terminal
curl -H "Authorization: Bearer $MT5_API_TOKEN" http://localhost:8888/roboforex/main/account
curl -H "Authorization: Bearer $MT5_API_TOKEN" http://localhost:8888/ftmo/challenge1/account

# Get deal history for the last 24h
curl -H "Authorization: Bearer $MT5_API_TOKEN" "$MT5_API_URL/history/deals?from=$(date -d '1 day ago' +%s)&to=$(date +%s)"
```

## Go client

The typed Go client in [`clients/go/`](https://github.com/psyb0t/mt5-httpapi/tree/master/clients/go) covers the live terminal,
market data, orders, positions, and history. Backtest, Chart Deployments, file
API, compile and WebRequest endpoints are not wrapped yet. The module needs Go
1.26.1 or later. Errors map to sentinels you can actually check, and the structs were tested
against real responses instead of invented from documentation fairy dust.

```bash
go get github.com/psyb0t/mt5-httpapi/clients/go
```

```go
package main

import (
	"context"
	"errors"
	"log"
	"os"
	"time"

	mt5 "github.com/psyb0t/mt5-httpapi/clients/go"
	"github.com/psyb0t/aichteeteapee"
)

func main() {
	c, err := mt5.New(mt5.Config{
		BaseURL: os.Getenv("MT5_API_URL"),
		Token:   os.Getenv("MT5_API_TOKEN"), // empty string if server has no auth
		Timeout: 30 * time.Second,
	})
	if err != nil {
		log.Fatal(err)
	}

	ctx := context.Background()

	acc, err := c.GetAccount(ctx)
	if errors.Is(err, mt5.ErrNotInitialized) {
		log.Fatal("MT5 still booting, retry in a sec")
	}
	if errors.Is(err, aichteeteapee.ErrUnauthorized) {
		log.Fatal("bad token")
	}
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("balance=%.2f %s leverage=1:%d", acc.Balance, acc.Currency, acc.Leverage)

	// Place a market buy
	res, err := c.CreateOrder(ctx, &mt5.CreateOrderRequest{
		Symbol: "EURUSD",
		Type:   "BUY",
		Volume: 0.1,
		SL:     1.08,
		TP:     1.10,
	})
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("retcode=%d order=%d deal=%d price=%.5f", res.Retcode, res.Order, res.Deal, res.Price)

	// Pull H4 candles
	rates, err := c.GetRates(ctx, "EURUSD", mt5.RatesQuery{Timeframe: "H4", Count: 100})
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("got %d candles, last close=%.5f", len(rates), rates[len(rates)-1].Close)
}
```

### Available methods

| Method | Endpoint |
| --- | --- |
| `Ping` | `GET /ping` |
| `LastError` | `GET /error` |
| `GetTerminal` / `InitTerminal` / `ShutdownTerminal` / `RestartTerminal` | `/terminal[/...]` |
| `GetAccount` | `GET /account` |
| `ListSymbols` / `GetSymbol` / `GetTick` / `GetRates` / `GetRatesTA` / `GetTicks` | `/symbols[/...]` |
| `ListOrders` / `CreateOrder` / `GetOrder` / `UpdateOrder` / `CancelOrder` | `/orders[/...]` |
| `ListPositions` / `GetPosition` / `UpdatePosition` / `ClosePosition` | `/positions[/...]` |
| `HistoryOrders` / `HistoryDeals` | `/history/...` |

### Error mapping

HTTP status maps to typed errors you can `errors.Is()` against:

| Status | Error |
| --- | --- |
| 400 | `aichteeteapee.ErrBadRequest` |
| 401 | `aichteeteapee.ErrUnauthorized` |
| 403 | `aichteeteapee.ErrForbidden` |
| 404 | `aichteeteapee.ErrNotFound` |
| 405 | `aichteeteapee.ErrMethodNotAllowed` |
| 409 | `aichteeteapee.ErrConflict` |
| 422 | `aichteeteapee.ErrUnprocessableEntity` |
| 429 | `aichteeteapee.ErrTooManyRequests` |
| 500 | `aichteeteapee.ErrInternalServer` |
| 502 | `aichteeteapee.ErrBadGateway` |
| 503 | `mt5.ErrNotInitialized` (MT5 not initialized yet, the SDK queue full or wedged, a reboot pending, or a `mode: backtest` terminal) |
| 504 | `aichteeteapee.ErrGatewayTimeout` |
| any other non-2xx | `aichteeteapee.ErrUnexpectedResponseStatus` |

`mt5.New` returns `mt5.ErrEmptyBaseURL` without a `BaseURL`, and the methods that
take a request struct return `mt5.ErrNilRequest` when it is nil.

With the import alias used above, `mt5.IsNotInitialized(err)` matches every
503. Most of them pass if you retry later, but on a `mode: backtest` terminal
the routes that read or trade through the SDK answer 503 every time.

## Technical analysis

Pick your poison:

**Server-side via the TA sidecar (`POST /symbols/:symbol/rates/ta`)**: bars come out already enriched with indicators (RSI, MACD, Bollinger Bands, ADX, VWAP, Ichimoku, Order Blocks, FVGs, BOS, CHoCH, swing structure, S/R levels, dozens more). Primitives only: the sidecar emits raw indicator series and SMC structural facts; interpretive signals (divergences, crossover events, etc.) belong in your consumer. `make up` runs the sidecar picked by `ta.engine` in `config.yaml` (blood-wicks, or the deprecated wickworks), locked to the VM's network namespace, with no external traffic and no separate deploy. See the [endpoint docs](market-data.md#rates-with-technical-analysis) and the full indicator catalog with params and output shapes at [github.com/psyb0t/blood-wicks](https://github.com/psyb0t/blood-wicks).

**Client-side**: grab raw candles with `GET /symbols/<symbol>/rates` and crunch the shit yourself. [`examples/python/`](https://github.com/psyb0t/mt5-httpapi/tree/master/examples/python) has a working [pandas-ta](https://github.com/twopirllc/pandas-ta) example with ATR, RSI, MACD, Bollinger Bands, MFI, Stochastic, ADX, VWAP, and moving averages.

The Python examples read `MT5_API_URL` and `MT5_API_TOKEN` from the environment and send the token as an `Authorization: Bearer` header when it is set, so they work against a terminal with auth on or off.

```bash
cd examples/python
pip install -r requirements.txt

# Default: EURUSD H4 200 candles
python ta.py

# Custom symbol/timeframe/count
python ta.py BTCUSD H1 100
python ta.py ADAUSD D1 200

# Custom API URL
MT5_API_URL=http://10.0.0.5:8888/roboforex/main python ta.py EURUSD D1

# Candlestick chart with TA overlays (1920x1080 PNG)
python chart.py ADAUSD
python chart.py BTCUSD H1 100
python chart.py EURUSD D1 200 -o eurusd.png
```

Check out `indicators.py` for the individual indicator functions and `signals.py` for signal detection. Use them as building blocks for your own shit.

## Chart Deployments script

[`examples/chartctl/deploy.sh`](https://github.com/psyb0t/mt5-httpapi/blob/master/examples/chartctl/deploy.sh) stages an expert and a set file, deploys them to a chart, polls the deployment every 5 seconds for up to 60 seconds, prints the first lines of `/charts`, and prints the `DELETE` command that removes the deployment. It leaves the deployment running, so run that command when you are done. It reads `MT5_API_URL` and `MT5_API_TOKEN`. Two things in it do not work yet: its screenshot step looks for an `id` field that `/charts` entries do not have (they carry `chart_id`), so it never saves a screenshot, and its last line says the deployment is running whatever status the poll ended on. Check the status it printed, and take a screenshot yourself with [`POST /charts/<chart_id>/screenshot`](chart-deployments.md#post-chartschart_idscreenshot). See [Chart Deployments](chart-deployments.md).

```bash
./examples/chartctl/deploy.sh <expert.ex5> <file.set> <symbol> <timeframe>
```
