# indmoney-portfolio-fetcher

Reads the INDmoney portfolio — mutual funds, Indian stocks, US stocks,
and whatever else the account aggregates — and saves it into the same
SQLite file the Transactions widget already reads, beside the bank rows
the four statement fetchers write.

## Why MCP and not an API

INDmoney's free developer API (`api-docs.indstocks.com`) is
trading-shaped. `GET /portfolio/holdings` returns equity only, with
`total_qty` and `avg_price` but no live price and no P&L; `/portfolio/positions`
is intraday and F&O; `/order-book` and `/trade-book` cover the current
trading day and nothing before it. No mutual funds, no net worth, no
history. It cannot answer "what do I own".

INDmoney's MCP server can. It is official, read-only (it cannot trade,
transfer, redeem or change a setting), free for INDmoney customers, and
it covers the whole aggregated net worth. MCP is normally how an AI
assistant reaches a service, but nothing about it requires one: it is
JSON-RPC over HTTPS with an OAuth story attached, and this project is an
ordinary client of it. No model, no agent, no browser automation, no
scraping — one `bin/indmoney-fetch` that runs like the bank fetchers do.

## Signing in, once

```bash
uv venv .venv && uv pip install -r requirements.txt --python .venv/bin/python
bin/indmoney-login
```

A browser opens on INDmoney's own sign-in page. Mobile number, OTP and
MPIN are typed there, on their domain; this project never sees them and
has nothing to store. What comes back is an OAuth refresh token, saved to
`secrets/oauth.json` (mode 0600, git-ignored) along with the client
registration — both, because without the registration the next run would
register a second client, and the one after that a third.

There is no `.env` to fill in. `.env.example` lists overrides only.

The server advertises exactly what makes this unattended: dynamic client
registration, PKCE (S256) and the `refresh_token` grant, with scopes
`portfolio:read` and `market:read`.

```
$ curl -s https://mcp.indmoney.com/.well-known/oauth-authorization-server
{"issuer":"https://mcp.indmoney.com/","authorization_endpoint":...,"registration_endpoint":...}
```

Sessions do expire. When one does the fetch stops with exit code 2 and
the message "Sign in once: bin/indmoney-login" — an `ActionNeeded`, the
error type the shared `guard.py` never retries, because a retry loop
against someone's bank login is how accounts get locked.

## Fetching

```bash
bin/indmoney-fetch            # the widget's reload chip runs this
bin/indmoney-probe            # what tools the server actually offers
bin/indmoney-probe networth_holdings   # and what one of them returns
```

A run calls three tools — `networth_snapshot`,
`networth_allocation_breakdown`, `networth_holdings` — then, unless
`INDMONEY_ENRICH=0`, tops up fund categories and live prices in batches
of ten (the server's documented cap) from `get_mf_funds_details`,
`get_indian_stocks_details` and `get_us_stocks_details`. Enrichment is
best effort: a rate limit there costs a category, never the fetch.

## What it saves

Everything lands in `../../omarchy-plugins/home.transactions/data/transactions.db`
through `txdb.portfolio` (`src/store.py` is the same bridge every bank
fetcher uses, with `TXDB_HOME` pointing at the widget repo):

- `instruments` — one row per fund, stock or asset, keyed on ISIN where
  there is one, because a fund keeps its ISIN when it changes its name.
- `holdings` — what is held right now, one row per instrument per broker.
  INDmoney aggregates external brokers, so the same fund in two places is
  two holdings and is not added into one.
- `holding_history` — the same row kept per day. This is the table that
  makes everything with a time axis possible.
- `portfolio_totals`, `allocation_history` — net worth and the split.
- `portfolio_activity` — see below.
- `indmoney_raw` — every response as it arrived, so a later idea can mine
  a field without another round trip.

Money is INTEGER paise, as everywhere else in the database. Units, prices
and rates are INTEGER at 1e-4: a NAV is quoted to four decimals and a
fund holds fractional units, and paise would round both away.

## Portfolio "transactions" are worked out, not read

The server reports holdings, not a statement. There is no transaction
history to fetch — so there is none here either, and pretending otherwise
would be the easy lie. Instead every fetch stores a dated snapshot, and
`txdb.portfolio.derive_activity` diffs consecutive snapshots:

- units up with money in → a **buy**, priced at what was actually paid a
  unit (money in ÷ units gained), not at the NAV on the day the snapshot
  happened to be taken
- units up with nothing invested → **corporate**, a bonus or a split.
  Calling that a buy would invent money that was never paid
- units down → a **sell**, or an **exit** at zero
- value moving while units stand still → nothing at all. That is the
  market, not a trade
- a buy that repeats within 2% about a month apart → a **sip**

Every such row is flagged `inferred`, and the widget says so on the row,
the same way a running balance worked back by arithmetic rather than read
off a statement is flagged `balance_derived` on the bank side.

The consequence worth knowing: **the first fetch shows holdings and
almost no activity.** There is nothing yet to diff against. The second
day's fetch is when the activity list starts being worth reading.

Re-running on the same day replaces that day's rows rather than adding a
second set, and `derive_activity` is a full rebuild with deterministic
ids, so both are safe to repeat. A snapshot that corrects a bad one
removes the activity the bad one invented.

## Checking

The database checks the arithmetic it is given rather than trusting it:
units × price must equal the holding's value, and the holdings must add
up to the total. `txdb check` prints the verdict, and every fetch runs it
on the way out and appends any mismatch to its own done message.

```bash
cd ~/Work/omarchy-transactions
python3 bin/txdb check
python3 bin/txdb portfolio-check          # the detail, as JSON
python3 bin/txdb portfolio-derive         # redo the diff
python3 bin/txdb snapshot | jq .portfolio
```

## Field names

The server's field names are not published anywhere this project can
cite, and they will drift. So `src/normalize.py` indexes nothing
directly: every value goes through `pick()`, which tries the names seen
or plausible, ignoring case and underscores, and `rows()` copes with a
bare list, a wrapper object, or buckets grouped by asset class.

What it will not do is shrug. A response it cannot read raises, naming
`bin/indmoney-probe` — because a net worth that silently drops to zero is
worse than a fetch that admits it failed.

## Tests

```bash
.venv/bin/python -m unittest discover -s tests
```

Offline and synthetic: no token, no network. They cover the number
parsing, the shape-finding, and the refusal to produce an empty
portfolio. The store side — the snapshot diff, the SIP rule, the
bonus-versus-buy distinction — is tested in the widget repo
(`tests/test_portfolio.py`).

## Files

- `src/main.py` — the fetch run; ends in `guard.run_main`
- `src/login.py` — the one-time browser sign-in
- `src/probe.py` — list the live tools, dump one tool's response
- `src/auth.py` — OAuth token storage and the loopback callback
- `src/mcp_client.py` — connect, list, call, unwrap
- `src/normalize.py` — MCP JSON → the rows `txdb.portfolio` takes
- `src/store.py` — byte-identical copy of the bank fetchers' bridge
- `src/guard.py` — the shared `guard.py` minus its browser half
- `src/config.py` — URL, scopes, paths, the enrichment switch
