#!/usr/bin/env python3
"""venues.py: compare Kalshi and Polymarket prices on the same games (NBA, NHL and NFL moneylines).

Analysis only: no keys, no orders. For every game settled on Kalshi in the last N days that pairs with
Polymarket's moneyline, on a 5-minute grid over the 6 hours before the start:
  1. Gap: Polymarket's price minus Kalshi's mid, Kalshi's bid/ask spread, and how often Polymarket sits outside
     Kalshi's quotes by more than Kalshi's taker fee (Kalshi looks mispriced if Polymarket is right).
  2. Lead/lag: after Polymarket moves 2c+ in 5 minutes, how far does Kalshi follow over the next 15 (and the
     other way round)?
  3. The trade: the first time in each game that Kalshi's ask (or bid, for the other side) is at least EDGE
     cheaper than Polymarket's price after Kalshi's fee, buy that side on Kalshi and hold. Scored against the
     result, Kalshi's own price at the start, and Polymarket's.
No look-ahead: a decision at time t only uses the Polymarket price stamped one 5-minute step earlier.

  python venues.py [--days 30]
"""
import json, math, os, re, sys
from concurrent.futures import ThreadPoolExecutor

from copy5 import get, log, iso, now_ts, parse_ts, save_json, price_history, GAMMA

KAL = "https://api.elections.kalshi.com/trade-api/v2"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sharp_state")
LEAGUES = {"nba": "KXNBAGAME", "nhl": "KXNHLGAME", "nfl": "KXNFLGAME"}
K2PM = {"nfl": {"JAC": "jax", "LAR": "la"},   # Kalshi team code -> Polymarket slug code, where they differ
        "nhl": {"UTA": "utah", "MTL": "mon", "VGK": "las", "CGY": "cal", "LA": "lak"}}
WINDOW = 6 * 3600
STEP = 300
MOVE = 0.02              # a "Polymarket move" for the lead/lag check
EDGES = (0.0, 0.01, 0.02, 0.03)
MONTHS = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
WORKERS = 3


def kfee(p):
    return 0.07 * p * (1 - p)


def mean_t(xs):
    xs = [x for x in xs if x is not None]
    n = len(xs)
    if n < 2:
        return {"n": n, "avg": round(xs[0], 4) if xs else None, "t": None}
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return {"n": n, "avg": round(m, 4), "t": round(m / (sd / math.sqrt(n)), 2) if sd else None}


def corr(pairs):
    n = len(pairs)
    if n < 3:
        return None
    mx = sum(a for a, _ in pairs) / n; my = sum(b for _, b in pairs) / n
    sx = math.sqrt(sum((a - mx) ** 2 for a, _ in pairs)); sy = math.sqrt(sum((b - my) ** 2 for _, b in pairs))
    return round(sum((a - mx) * (b - my) for a, b in pairs) / (sx * sy), 3) if sx and sy else None


def k_events(series, since):
    """Kalshi's settled events in a series, newest first, back to 'since'."""
    out, cur = [], None
    for _ in range(30):
        p = {"series_ticker": series, "status": "settled", "limit": 200, "with_nested_markets": "true"}
        if cur:
            p["cursor"] = cur
        d = get(f"{KAL}/events", **p) or {}
        evs = d.get("events") or []
        out += evs
        cur = d.get("cursor")
        last = evs[-1].get("markets") if evs else None
        if not cur or not evs or (last and (parse_ts(last[0].get("close_time")) or now_ts()) < since):
            break
    return out


def pm_event(slug):
    for extra in ({}, {"closed": "true"}):
        evs = get(f"{GAMMA}/events", slug=slug, **extra) or []
        if evs:
            return evs[0]
    return None


def pair(league, series, ke, since, now):
    """A Kalshi game event -> the same game on Polymarket. Prices are for the AWAY team winning."""
    ms = [m for m in ke.get("markets") or [] if (m.get("yes_sub_title") or "").lower() not in ("tie", "draw")]
    mt = re.match(r"^[A-Z0-9]+-(\d\d)([A-Z]{3})(\d\d)([A-Z]+)$", ke.get("event_ticker", ""))
    if len(ms) != 2 or not mt:
        return None
    yy, mon, dd, codes = mt.groups()
    sfx = {x["ticker"].split("-")[-1]: x for x in ms}
    away = next((c for c in sfx if codes.startswith(c) and codes[len(c):] in sfx), None)
    if not away or mon not in MONTHS:
        return None
    home = codes[len(away):]
    al = K2PM.get(league, {})
    slug = f"{league}-{al.get(away, away.lower())}-{al.get(home, home.lower())}-20{yy}-{MONTHS[mon]:02d}-{dd}"
    ev = pm_event(slug)
    mk = next((x for x in (ev or {}).get("markets") or [] if x.get("slug") == slug), None)
    if not mk:
        return None
    start = parse_ts(mk.get("gameStartTime") or ev.get("startTime"))
    if not start or not since <= start <= now:
        return None
    toks = mk["clobTokenIds"]
    toks = json.loads(toks) if isinstance(toks, str) else toks
    return {"league": league, "series": series, "slug": slug, "event": ke["event_ticker"], "start": start,
            "k_ticker": sfx[away]["ticker"], "pm_tokens": toks, "away_won": sfx[away].get("result") == "yes"}


def k_quotes(series, ticker, t0, t1):
    d = get(f"{KAL}/series/{series}/markets/{ticker}/candlesticks", start_ts=int(t0), end_ts=int(t1),
            period_interval=1) or {}
    out = []
    for c in d.get("candlesticks") or []:
        try:
            out.append((int(c["end_period_ts"]), float(c["yes_bid"]["close_dollars"]), float(c["yes_ask"]["close_dollars"])))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out)


def last_before(rows, t):
    """Latest (ts, ...) row with ts <= t."""
    best = None
    for r in rows:
        if r[0] <= t:
            best = r
        else:
            break
    return best


def load(g):
    t0, t1 = g["start"] - WINDOW - 2 * STEP, g["start"]
    kq = k_quotes(g["series"], g["k_ticker"], t0, t1)
    pms = [price_history(tok, t0, t1, buckets=(300, 60)) for tok in g["pm_tokens"][:2]]
    if not kq or not pms[0]:
        return None
    # which Polymarket token is the away team: the one whose prices sit closest to Kalshi's away market
    def dist(pm):
        ds = []
        for x in pm:
            k = last_before(kq, x["t"] + STEP)
            if k and k[2] > k[1]:
                ds.append(abs(x["p"] - (k[1] + k[2]) / 2))
        return sum(ds) / len(ds) if ds else 9
    pm = min((p for p in pms if p), key=dist)
    if dist(pm) > 0.08:   # not the same game, or a dead book
        return None
    pmd = {x["t"]: x["p"] for x in pm}
    grid = []
    t = (g["start"] - WINDOW) // STEP * STEP
    while t < g["start"]:
        k = last_before(kq, t)
        p = pmd.get(t - STEP)   # the Polymarket price known by t
        if k and p is not None and 0 < k[1] < k[2] < 1 and k[2] - k[1] <= 0.10 and t - k[0] <= 600:
            grid.append({"t": t, "pm": p, "bid": k[1], "ask": k[2]})
        t += STEP
    return grid if len(grid) >= 6 else None


def analyse(games):
    gaps, absgaps, spreads, outside, total = [], [], [], 0, 0
    follow, lead_back, contemp = [], [], []
    trades = {e: [] for e in EDGES}
    per_league = {}
    for g in games:
        grid = g["grid"]
        mid = lambda x: (x["bid"] + x["ask"]) / 2
        k_close = mid(grid[-1])
        pm_close = grid[-1]["pm"]
        for x in grid:
            total += 1
            gaps.append(x["pm"] - mid(x)); absgaps.append(abs(x["pm"] - mid(x))); spreads.append(x["ask"] - x["bid"])
            if x["pm"] - x["ask"] - kfee(x["ask"]) > 0 or x["bid"] - x["pm"] - kfee(1 - x["bid"]) > 0:
                outside += 1
        by_t = {x["t"]: x for x in grid}
        for x in grid:
            prev = by_t.get(x["t"] - STEP)
            later = by_t.get(x["t"] + 3 * STEP)
            if not prev:
                continue
            dpm, dk = x["pm"] - prev["pm"], mid(x) - mid(prev)
            contemp.append((dpm, dk))
            if later:
                if abs(dpm) >= MOVE:
                    follow.append(math.copysign(1, dpm) * (mid(later) - mid(x)))
                if abs(dk) >= MOVE:
                    lead_back.append(math.copysign(1, dk) * (later["pm"] - x["pm"]))
        for e in EDGES:
            for x in grid[:-1]:   # the last step is the close we score against
                yes = x["pm"] - x["ask"] - kfee(x["ask"])
                no = x["bid"] - x["pm"] - kfee(1 - x["bid"])
                if max(yes, no) < e or max(yes, no) <= 0:
                    continue
                if yes >= no:
                    q, won, kc, pc = x["ask"], g["away_won"], k_close, pm_close
                else:
                    q, won, kc, pc = 1 - x["bid"], not g["away_won"], 1 - k_close, 1 - pm_close
                cost = q + kfee(q)
                r = {"league": g["league"], "pnl": (1.0 if won else 0.0) - cost, "k_clv": kc - cost,
                     "pm_clv": pc - cost, "edge_seen": max(yes, no), "mins_before": (g["start"] - x["t"]) // 60}
                trades[e].append(r)
                per_league.setdefault(g["league"], {}).setdefault(e, []).append(r)
                break
    summ = lambda rs: {"trades": len(rs), "pnl": mean_t([r["pnl"] for r in rs]),
                       "kalshi_clv": mean_t([r["k_clv"] for r in rs]), "pm_clv": mean_t([r["pm_clv"] for r in rs]),
                       "edge_seen": mean_t([r["edge_seen"] for r in rs]),
                       "mins_before_start": sorted(r["mins_before"] for r in rs)[len(rs) // 2] if rs else None}
    return {"points": total, "games": len(games),
            "gap_pm_minus_kalshi_mid": mean_t(gaps), "abs_gap": mean_t(absgaps), "kalshi_spread": mean_t(spreads),
            "share_outside_quotes_after_fee": round(outside / total, 4) if total else None,
            "corr_same_5min": corr(contemp),
            "kalshi_follows_pm_move_next15": mean_t(follow), "pm_follows_kalshi_move_next15": mean_t(lead_back),
            "trades": {str(e): summ(rs) for e, rs in trades.items()},
            "trades_by_league": {lg: {str(e): summ(rs) for e, rs in d.items()} for lg, d in per_league.items()}}


def main():
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 30
    now = now_ts()
    since = now - days * 86400
    games = []
    for league, series in LEAGUES.items():
        evs = k_events(series, since)
        with ThreadPoolExecutor(WORKERS) as ex:
            paired = [g for g in ex.map(lambda ke: pair(league, series, ke, since, now), evs) if g]
        log(f"{league}: {len(evs)} Kalshi events, {len(paired)} paired with Polymarket")
        games += paired
    with ThreadPoolExecutor(WORKERS) as ex:
        grids = list(ex.map(load, games))
    games = [dict(g, grid=gr) for g, gr in zip(games, grids) if gr]
    log(f"{len(games)} games with usable prices on both venues")
    res = analyse(games)
    res.update({"run": iso(now), "days": days})
    save_json(os.path.join(OUT, f"venues_{days}d.json"), res)
    c = lambda s: "n/a" if s["avg"] is None else f"{s['avg'] * 100:+.2f}c (t {s['t']}, n {s['n']})"
    log(f"=== KALSHI vs POLYMARKET, {res['games']} games, {res['points']} five-minute points, last {days} days ===")
    log(f"  Polymarket minus Kalshi mid: {c(res['gap_pm_minus_kalshi_mid'])}; average size {c(res['abs_gap'])}")
    log(f"  Kalshi spread: {c(res['kalshi_spread'])}; Polymarket outside Kalshi's quotes by more than the fee: "
        f"{res['share_outside_quotes_after_fee']}")
    log(f"  5-min moves correlate {res['corr_same_5min']}; after a 2c+ Polymarket move Kalshi follows "
        f"{c(res['kalshi_follows_pm_move_next15'])} in 15 min; after a 2c+ Kalshi move Polymarket follows "
        f"{c(res['pm_follows_kalshi_move_next15'])}")
    for e, s in res["trades"].items():
        log(f"  buy on Kalshi when Polymarket says it's {float(e) * 100:.0f}c+ cheap after fee: {s['trades']} trades, "
            f"result {c(s['pnl'])}, vs Kalshi close {c(s['kalshi_clv'])}, vs Polymarket close {c(s['pm_clv'])}, "
            f"median {s['mins_before_start']} min before start")
    for lg, d in res["trades_by_league"].items():
        s = d.get("0.01") or {}
        if s:
            log(f"  {lg} (1c+): {s['trades']} trades, result {c(s['pnl'])}, vs Kalshi close {c(s['kalshi_clv'])}")


if __name__ == "__main__":
    main()
