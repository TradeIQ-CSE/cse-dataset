# TradeIQ EOD platform delivery

The weekday recovery workflow can push a fully accepted current-day OHLCV batch
to `market-trading`. Delivery is off by default while the platform has no
hosted HTTPS endpoint.

## Safety boundary

`daily_update.py --result-manifest PATH` records the outcome of that exact
invocation. `publish_eod.py` accepts only a non-empty result whose processed and
accepted counts match, rejected count is zero, and failure list is empty. It
does not search an accepted-data directory, so a failed collection cannot send
yesterday's file.

The publisher also requires:

- capture after the configured 14:30 Asia/Colombo market close;
- trading date equal to the latest closed session in the calendar unless an operator
  supplies `--expected-trade-date` explicitly;
- one source-attributed, verified trading-day entry in an operator calendar;
- matching artifact dates, row counts and security metadata;
- no repeated market digest from the platform's latest accepted receipt. The
  digest covers canonical symbol and OHLCV content but excludes the trading
  date, so an unchanged snapshot cannot be relabelled as a later session.

The daily workflow pins price and index collection to the same latest closed
session. A run delayed past midnight can deliver the preceding session without
relabelling it. Both families are collected before delivery, and either delivery
can proceed if the other fails; failures still make the job fail. The calendar
must cover the current date, so an expired calendar cannot silently select old data.

The CSE `tradeSummary` response serves the latest session whatever date is
asked for: on a holiday it is still the previous session, and scheduled runs
start hours late, sometimes after midnight. The adapter therefore dates the
snapshot by its rows' `lastTradedTime` and records `last_traded_time` as the
source-date method, and an undated run files the snapshot under that session.
The capture-date and current-date checks above then keep the publisher from
sending a snapshot captured on a later day. It must never be replayed as a
fetch for an earlier date.

## Calendar file

Supply a CSV with these columns:

```csv
date,is_trading_day,source,verified_at
2026-09-04,true,CSE trading calendar 2026,2026-09-01T00:00:00Z
```

The production calendar must be reviewed and source-attributed. A weekday-only
generated calendar is not acceptable because it misses exchange holidays.

`config/trading_calendar.csv` is that calendar: every 2026 weekday (`CSE circular 07-10-2025`)
and 2027 weekday (`CSE Holiday Calendar 2027 (cse.lk)`), with official CSE
holidays marked closed. Add the following year's weekdays once CSE publishes its
holiday calendar and before year-end, so delayed Dec 31 runs starting after
midnight do not fail on Jan 1.

## Local delivery

```sh
uv run python scripts/daily_update.py \
  --result-manifest data/run/daily_result.json

TRADEIQ_INGESTION_API_URL=http://localhost:3001 \
TRADEIQ_INGESTION_TOKEN=local-secret \
uv run python scripts/publish_eod.py \
  --result-manifest data/run/daily_result.json \
  --calendar-path config/trading_calendar.csv \
  --out-dir data/run/delivery
```

The output directory contains the exact request and durable platform receipt.
If a client loses the response, replay the retained request without contacting
CSE again. Replay first looks up the batch receipt and sends the retained
request only when the platform does not already have it:

```sh
uv run python scripts/publish_eod.py \
  --replay-request data/run/delivery/eod_ingestion_request.json \
  --api-url http://localhost:3001 \
  --token local-secret \
  --out-dir data/run/replay
```

Only timeouts, connection errors, rate limits and server errors are retried.
Authentication, validation and conflict failures require operator review.

## GitHub Actions configuration

After the platform is deployed, configure:

- repository variable `TRADEIQ_INGESTION_ENABLED=true`;
- secret `TRADEIQ_INGESTION_API_URL` with the HTTPS market API origin;
- secret `TRADEIQ_INGESTION_TOKEN` matching `MARKET_INGESTION_TOKEN`.

Run one manual workflow delivery and verify its saved receipt and platform
quote before leaving scheduled delivery enabled.
