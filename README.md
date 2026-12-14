# Polymarket → Kalshi copy trader

Watches the most consistent sports bettors on Polymarket and copies the bets they agree on onto Kalshi.

> **Retired on 2026-12-14.** Every test said copying these wallets onto Kalshi doesn't pay, so the scheduled
> runs are off. The code and results stay here as a record. To restart: GitHub → Actions → copy5 → Enable
> workflow (and re-enable the cron-job.org job that triggers it).
>
> **Findings** (all paper, Polymarket prices standing in for Kalshi's where needed):
> - **Copying top wallets loses money.** Sharp Filter's 30-day walk-forward lost about $18–20 after Kalshi fees
>   in three separate tests (sharp_state/walkforward_30d*.json).
> - **The leaders' edge is real but tiny.** Over 1,455 bets in 60 days, their own fills beat the closing price
>   by only +0.6¢ per contract; 15 minutes later it's +0.2¢, and our slippage plus Kalshi's taker fee cost
>   about 2.7¢ (sharp.py clvdecay, sharp_state/clv_decay_60d.json).
> - **Faster or cheaper execution doesn't fix it.** Copying after 5 minutes instead of 15 gains under 0.4¢;
>   resting limit orders fill only 32% of the time and the fills lose 1.5¢ against the close.
> - **No gap between the venues.** On 461 NBA/NHL/NFL games, Polymarket and Kalshi priced the same games
>   within 0.3¢ on average, inside Kalshi's 1¢ spread, and Kalshi didn't lag Polymarket
>   (venues.py, sharp_state/venues_30d.json).

**Paper mode is the default**: no keys, no orders, just a simulated bankroll. Live mode places real orders
on Kalshi and only turns on when you explicitly enable it.

## The rules

| Rule | Setting |
| --- | --- |
| Vetted wallets | Top 100 on Polymarket's sports leaderboard this month **and** top 200 all-time |
| Signal | 3+ vetted wallets on the same side, or 2 with $5k+ between them: one point per wallet, one more at $5k, 3 points needed (`MIN_POINTS`, `BIG_MONEY_USD`, `MIN_WALLETS`) |
| Time-out | A wallet that lost our last 3 copied trades, won under 40% of 5+, or trades a market hundreds of times is benched: it counts neither for nor against a trade. Its $500+ pre-game picks (latest side before the start, biggest pick per game) are tracked, and it's released once 5+ games settle with 60%+ won, beating its average price by 5 points. `python3 copysim.py timeout NAME [reason]` / `release NAME` by hand |
| Opposition | Vetted money on the other side must be under 10% of theirs (`OPP_MAX`) |
| Hedges | A wallet holding both sides (smaller side > 20%) doesn't count |
| Timing | The hourly run enters games starting 5 to 65 minutes out (`--window 5-65`, inside `LOCK_WINDOW_MIN`) |
| Last-minute check | Every 15 minutes, open trades starting within 20 minutes must still pass the signal rule and have opposition under 10%, or they're sold (`verify`) |
| Price | Kalshi must be within 3¢ of the leaders' average entry (`MAX_SLIP`), same line only |
| Size | One trade per game, flat $10 (`COPYSIM_STAKE`) |
| Exits | If the leaders sell or flip before the start, sell; otherwise hold to settlement |

Markets: moneylines, spreads, totals, and soccer win/draw for NBA, NFL, NHL, college football and
basketball, and major soccer leagues.

## Files

- `copysim.py`: the strategy, matching, paper/live execution, reports
- `kalshi_client.py`: signed Kalshi API calls for live mode (Create Order V2)
- `REPORT.md` / `dashboard.html`: written after every run, with a per-game timeline of how the vetted money moved.
  Open trades show the live score (ESPN, or Polymarket's game feed for leagues ESPN doesn't cover) and what they'd sell for on Kalshi now; while a game
  is on, `verify` refreshes just that every 15 minutes.
  The dashboard's layout lives in `dashboard_template.html`; `copysim.py` only fills in the data.
- `pregame_plan.json`: games worth a pre-game check, and when (`check_at`, 15 minutes before start)
- `copysim.db`: trade history, hourly snapshots and change notes (SQLite). `COPYSIM_DB=copysim_live.db` keeps a
  separate history and writes `REPORT_live.md`, `dashboard_live.html` and `pregame_plan_live.json`.

## Run the simulation

```bash
pip install -r requirements.txt
python3 copysim.py hourly     # snapshot every game in the next 24h, note changes, write the plan; never trades
python3 copysim.py pregame    # decide games starting in 5-25 min (--window 15-45 to widen); the only mode that trades
python3 copysim.py            # laptop: hourly snapshot + pre-game check every 5 minutes; keep the computer awake
python3 copysim.py --once     # one snapshot + pre-game check
python3 copysim.py report     # print the bankroll and trades
```

Start somewhere other than $100 with `COPYSIM_START=137.54`. For scheduled cloud runs, see `CLAUDE_CODE_SETUP.md`.

### Run it in the cloud, managed from your phone (Claude Code scheduled task)

1. At claude.ai/code/routines, create a scheduled task on this repo, hourly, a few minutes past the hour.
2. In the task's environment, set network access to Custom and allow:
   `data-api.polymarket.com`, `gamma-api.polymarket.com`, `api.elections.kalshi.com`, `external-api.kalshi.com`,
   `site.api.espn.com` (live scores)
3. Prompt: *Run `pip install -r requirements.txt && python3 copysim.py --once`. Then commit copysim.db,
   REPORT.md and dashboard.html and push to main. Don't change any code.*
4. Read `REPORT.md` in the GitHub app.

GitHub Actions also works: see `.github/workflows/copysim.yml` (off until you uncomment the schedule).

## Copy-5: five single-wallet paper accounts (`copy5.py`)

Five $100 paper accounts, each mirroring **one** Polymarket wallet's exact buys and sells, chosen from
rivo.markets (see `copy5_accounts.json` for who, why, and their rivo stats). Each copied buy risks 3% of the
account, scaled 0.25x–2x by how big the leader's bet is versus their usual bet. When the leader sells part of a
position, the account sells the same fraction. Entries use the market price **at the time of our run** (+1¢),
not the leader's price, and are skipped if the price ran more than 10¢ away or the game is already decided.
P&L is shown gross and after a Kalshi-style taker fee.

```bash
python copy5.py run                          # one cycle (GitHub Actions runs this every 15 min)
python copy5.py backtest --days 30 --delay 15  # replay the last 30 days, copying 15 min after each leader trade
python copy5.py backtest --days 30 --delay 0   # same at the leader's own price (upper bound, not achievable)
```

Runs free on GitHub Actions (`.github/workflows/copy5.yml`); the dashboard is `docs/index.html` on GitHub Pages.
To swap a leader, edit `copy5_accounts.json`; that account restarts at $100.

## Sharp Filter: one account that copies only bets with a measured edge (`sharp.py`)

One $100 paper account. Instead of trusting win rate or profit, it scores each wallet by how much its
copyable bets beat **the price we'd actually have paid** (15 min after the leader, plus 1¢ slippage and the
Kalshi fee), then copies a wallet only in the sports where that edge holds up.

- **Pool:** Polymarket's all-time top 100 sports wallets plus the Copy-5 leaders, minus wallets rivo.markets
  badges as market makers (`MARKET_MAKERS`).
- **Scoring:** pre-game buys only, at least half the wallet's median bet, not hedged with the other side.
  Scores are shrunk toward zero for small samples (`K_WALLET`, `K_SPORT`); a wallet needs 8+ scored bets and
  5+ in a sport, and a shrunk edge of 2¢+ (`MIN_EDGE`) there. Rescored weekly (`RESCORE_SEC`), or right away
  when `SCORE_V` is bumped.
- **Per bet:** skipped if the game started, the price didn't move at least ½¢ since the leader, ran more
  than 10¢ away, another eligible wallet is on the other side, or we already have a bet on that game.
  Agreement from another eligible wallet raises the stake 1.5x.
- **Size:** quarter Kelly on the estimated edge, max 5% of equity per bet and 20% per day.
- **Exits:** the leader sells half or more before the game → we sell; otherwise hold to settlement.
  Wallets whose copies lose 15%+ over 12+ settled bets are benched.

```bash
python sharp.py run                       # one cycle (runs inside the copy5 workflow)
python sharp.py walkforward --days 30     # score on days 60-30 ago, trade the last 30 with those scores
python sharp.py report
```

Results: `REPORT_sharp.md`, `docs/sharp.json`, state in `sharp_state/`. To re-run the walk-forward from your
phone: GitHub → Actions → copy5 → Run workflow, set `sharp_walkforward_days` to 30 (about 10 minutes).

## Going live (when the sim says it's worth it)

Suggested bar first: 50+ settled paper trades with positive profit after fees.

1. **Test on Kalshi's demo exchange.** Make a demo account at demo.kalshi.co, create an API key there, then:
   ```bash
   export KALSHI_ENV=demo KALSHI_API_KEY_ID=... KALSHI_PRIVATE_KEY_PATH=~/kalshi-demo.key
   python3 copysim.py check-keys
   ```
2. **Create a production key** at kalshi.com → Account & security → API Keys. Keep the private key file
   outside this folder. It must never be committed (`.gitignore` blocks `*.key` and `*.pem`).
3. **Start small:**
   ```bash
   export COPYSIM_MODE=live COPYSIM_LIVE_ACK=yes
   export KALSHI_API_KEY_ID=... KALSHI_PRIVATE_KEY_PATH=~/kalshi.key
   export COPYSIM_START=50 LIVE_MAX_PER_TRADE=5 LIVE_MAX_DAILY=20 LIVE_MAX_OPEN=5 COPYSIM_STAKE=5
   python3 copysim.py check-keys && python3 copysim.py
   ```
   Use a fresh folder (or delete `copysim.db`) so live trades don't mix with paper history.
4. For GitHub Actions, store `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY` (the PEM text) as repository
   **secrets**, and `COPYSIM_MODE=live` and `COPYSIM_LIVE_ACK=yes` as repository variables.

### Live safety rails

- Live mode refuses to start without `COPYSIM_LIVE_ACK=yes`.
- Orders are immediate-or-cancel limit orders, capped at the leaders' entry + 3¢, so the script never chases price or leaves orders resting.
- Caps: `LIVE_MAX_PER_TRADE` ($ per order), `LIVE_MAX_DAILY` ($ of new buys per day), `LIVE_MAX_OPEN` (positions).
  It also checks your real Kalshi balance before each buy.
- **Kill switch:** create a file named `STOP` next to the script (or in the repo) and no new trades are entered.
- Every live order response is logged to `orders.log`.
- Every order carries our own id. If a request errors or times out, the script looks that id up on Kalshi; if it
  can't tell whether the order went through, it halts new entries. Each run also compares Kalshi's open positions
  with our open trades, and a mismatch seen twice in a row halts entries too. After checking Kalshi, run
  `python3 copysim.py resume`. Use a Kalshi account (or subaccount) only this script trades in, or your own
  positions will look like a mismatch.

Kalshi's API changes over time (prices moved to dollar strings and orders to `/portfolio/events/orders` in 2026).
If orders start failing, check https://docs.kalshi.com. Nothing here is financial advice.
