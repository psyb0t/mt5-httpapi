from flask import jsonify, request

import MetaTrader5 as mt5

from mt5api import broker_clock
from mt5api.mt5client import (
    ensure_initialized,
    m,
    to_dict,
    with_mt5,
)


def _parse_range():
    date_from = request.args.get("from")
    date_to = request.args.get("to")
    if not date_from or not date_to:
        return None, None, (
            jsonify({"error": "'from' and 'to' query params required (unix timestamps)"}),
            400,
        )
    try:
        df = int(date_from)
        dt = int(date_to)
    except (TypeError, ValueError):
        return None, None, (
            jsonify({"error": "'from' and 'to' must be unix timestamps"}),
            400,
        )
    return df, dt, None


def _get_history(fetch):
    if not ensure_initialized():
        return jsonify({"error": "MT5 not initialized"}), 503
    df, dt, err = _parse_range()
    if err is not None:
        return err
    clock = broker_clock.historical_clock()
    rows = clock.fetch_range(df, dt, lambda left, right: m(fetch, left, right))
    return jsonify([to_dict(row, clock) for row in rows] if rows else [])


@with_mt5
def get_orders():
    return _get_history(mt5.history_orders_get)


@with_mt5
def get_deals():
    return _get_history(mt5.history_deals_get)
