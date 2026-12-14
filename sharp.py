#!/usr/bin/env python3
"""sharp.py: "Sharp Filter", one $100 paper account that copies only the bets the data says are worth copying.

Paper only: no keys, no orders. Built on copy5.py's Polymarket helpers.

How it decides (see README "Sharp Filter"). The rules come in variants (VARIANTS); LIVE picks the one the
paper account trades, and the walk-forward test runs every variant on the same days so they can be compared.
  1. Pool: Polymarket's all-time top sports wallets plus the Copy-5 leaders, minus market makers.
  2. Score every wallet on its copyable bets (pre-game buys, at least half its usual size, not hedged):
       v3 rules: result (1 if won, else 0) minus the price we'd have paid after slippage and Kalshi's fee.
       v4 rules: closing-line value (CLV): Polymarket's price at the game's start minus what we'd have paid.
                 Much less noisy than win/loss, so skill shows up in far fewer bets.
     Scores are shrunk for small samples. v3 shrinks toward zero with fixed weights per league; v4 measures
     from the data how much wallets really differ (empirical Bayes) and pools each wallet's leagues into
     sport families (all soccer, all basketball, ...), shrunk toward that wallet's overall score.
  3. Copy a wallet only in leagues/families where its shrunk edge is at least the variant's min_edge.
  4. Per bet: skip if the game has started, the bet is small for this wallet, the price hasn't reacted
     (if the variant requires it) or ran more than MAX_CHASE away, or another eligible wallet holds the
     other side. Another eligible wallet on the same side raises the stake.
  5. Size with a quarter of the Kelly stake for the estimated edge; caps per bet and per day; one bet per game.
     "maker" variants rest a limit order at the leader's price instead of buying at the market: lower fee,
     no slippage, but it only fills if the price later trades through it before the game.
  6. Leader sells half or more before the game: we sell. Wallets whose live copies lose are benched.

  python sharp.py run                        # one live cycle (rescoring the pool weekly)
  python sharp.py walkforward [--days 30]    # score on days 2N..N ago, trade days N..0, every variant
  python sharp.py clvdecay [--days 60]      # closing price vs the leader's own price and ours, 1/5/15 min later
  python sharp.py report
"""
import json, math, os, re, sys, time
from concurrent.futures import ThreadPoolExecutor

import copy5 as c5
from copy5 import get, log, iso, now_ts, parse_ts, kfee, save_json, PM, GAMMA

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(HERE, "sharp_state")
REPORT = os.path.join(HERE, "REPORT_sharp.md")

PREGAME = 15 * 60        # leader must bet at least this long before the start
MIN_CONV = 0.5           # ignore bets under half the wallet's median bet
MAX_CHASE = 0.10         # skip if the price moved more than 10 cents against us since the leader
PX_LO, PX_HI = 0.05, 0.95
K_WALLET, K_SPORT = 15, 8  # v3 shrinkage: pretend each score already has this many zero-edge bets
MIN_N = 8                # need at least this many scored bets for a wallet
KELLY = 0.25
MAX_BET = 0.05           # of equity
MAX_DAY = 0.20           # new stakes per day, of equity
AGREE_MULT = 1.5
MAKER_FEE = 0.0175       # Kalshi maker fee rate where a series charges one (many charge none): assume it always does
MAKER_THROUGH = 0.005    # a resting bid fills only if the price trades at least half a cent below it
BENCH_N, BENCH_ROI = 12, -0.15  # bench a wallet once 12+ of our copies settled and they returned under -15%
POOL_ALL = 100           # all-time sports leaderboard size used for the pool
SCORE_DAYS = 30
RESCORE_SEC = 7 * 86400
MAX_SCORE_BETS = 120     # per wallet, most recent, to bound API calls
SCORE_PAGES = 16         # x500 fills per wallet when scoring, so busy wallets' history reaches back far enough
WORKERS = 5
SCORE_V = 4              # bump when the scoring rules change, to force a rescore on the next run

V3 = {"score": "result", "group": "league", "eb": False, "react": 0.005, "delay": 15 * 60, "maker": False,
      "min_edge": 0.02, "min_group_n": 5}
V4 = {"score": "clv", "group": "family", "eb": True, "react": 0.005, "delay": 15 * 60, "maker": False,
      "min_edge": 0.01, "min_group_n": 3}
VARIANTS = {
    "v3": V3,                                              # the rules through Dec 2026, as a baseline
    "v4": V4,                                              # CLV scoring, sport families, empirical Bayes
    "v4-noreact": {**V4, "react": 0.0},                    # ...without "the price must have reacted"
    "v4-5min": {**V4, "react": 0.0, "delay": 5 * 60},      # ...copying 5 min after the leader, not 15
    "v4-maker": {**V4, "react": 0.0, "maker": True},       # ...resting a limit order at the leader's price
    "v4-maker-scored": {**V4, "react": 0.0, "maker": True, "maker_score": True},  # ...and wallets scored that way too
}
LIVE = "v3"              # the variant the paper account trades

# ---------------- data ----------------
def leaderboard(period, n):
    out, cur = [], None
    while len(out) < n:
        p = {"time_period": period, "category": "sports", "limit": 100}
        if cur:
            p["cursor"] = cur
        d = get(f"{PM}/v2/leaderboard", **p) or {}
        rows = d.get("data") or []
        out += [(x["user_id"].lower(), x.get("user_name") or x["user_id"][:10]) for x in rows]
        cur = (d.get("pagination") or {}).get("next_cursor")
        if not cur or not rows:
            break
    return out[:n]

# Wallets rivo.markets badges as MARKET MAKER (checked 2026-11-19): they trade both sides for the spread,
# so their buys aren't picks.
MARKET_MAKERS = {"flaznorp", "uptheblues", "rn1", "homerunhazard", "ferrarichampions2026",
                 "keeptheblueflagflyinghigh", "goallineghost", "takeormake"}

def pool():
    names = dict(leaderboard("all", POOL_ALL))
    for a in c5.load_accounts():
        names.setdefault(a["addr"].lower(), a["name"])
    return {a: n for a, n in names.items() if str(n).lower() not in MARKET_MAKERS}

def market_meta(conds):
    """{cond: {start, closed, win, closed_ts}} from Gamma."""
    out, conds = {}, sorted(set(c for c in conds if c))
    chunks = [conds[i:i + 40] for i in range(0, len(conds), 40)]

    def one(chunk):
        res = {}
        for closed in ("false", "true"):
            for m in get(f"{GAMMA}/markets", condition_ids=chunk, closed=closed, limit=100) or []:
                try:
                    prices = [float(p) for p in json.loads(m.get("outcomePrices") or "[]")]
                except Exception:
                    continue
                if not prices:
                    continue
                done = bool(m.get("closed")) and max(prices) > 0.98
                start = parse_ts(m.get("gameStartTime"))
                res[m["conditionId"]] = {"start": start, "closed": done, "prices": prices,
                                         "win": prices.index(max(prices)) if done else None,
                                         "closed_ts": (parse_ts(m.get("closedTime")) or
                                                       (start + 4 * 3600 if start else None)) if done else None}
        return res
    with ThreadPoolExecutor(WORKERS) as ex:
        for r in ex.map(one, chunks):
            out.update(r)
    return out

def meta_for(conds, cache):
    """market_meta, remembering answers in cache['meta'] (markets Gamma doesn't know become {})."""
    m = cache.setdefault("meta", {})
    need = sorted(set(c for c in conds if c and c not in m))
    if need:
        m.update(market_meta(need))
        for c in need:
            m.setdefault(c, {})
    return m

def sport_of(g):
    """The league: the slug's prefix (nfl, epl, bra, chi1, ...)."""
    return (g.get("event_slug") or g.get("slug") or "other").split("-")[0]

FAMILIES = {
    "football": "nfl cfb ncaaf ufl cfl",
    "basketball": "nba wnba cbb ncaab ncaaw cwbb wcbb euroleague eurocup bkl nbl acb bsl lnb cba",
    "hockey": "nhl khl shl ahl liiga del nla",
    "baseball": "mlb kbo npb wbc",
    "tennis": "atp wta tennis itf",
    "combat": "ufc mma pfl boxing bellator",
    "esports": "cs2 csgo lol val dota2 dota cod r6 ow",
    "cricket": "ipl cricket t20 odi bbl psl cpl",
    "golf": "pga golf lpga liv",
    "racing": "f1 nascar indycar motogp",
    "soccer": "epl lal laliga sea seriea bun bundesliga fl1 ligue1 ucl uel uecl mls bra bra2 brco chi1 por elc "
              "efl efl1 efl2 col1 arg mex lmx tur ned ere bel sco spl jap kor aus den nor swe sui aut gre "
              "cze pol rus sau uru par per ecu bol ven cri unl fifa wc cwc copa lib sud conmebol concacaf "
              "afc caf euro nwsl uwcl fac efa cdr dfb itc frc kca ssc cpl1 bun2 lal2 sea2 fl2 isl",
}
FAMILY = {lg: fam for fam, lgs in FAMILIES.items() for lg in lgs.split()}

def family_of(g):
    """Sport family for pooling leagues: all soccer together, NFL with college football, and so on.
    Unknown prefixes stay their own family, except draw markets and league codes ending in a digit
    (chi1, col1, ...), which are soccer."""
    lg = sport_of(g)
    if lg in FAMILY:
        return FAMILY[lg]
    if (g.get("slug") or "").endswith("-draw") or re.fullmatch(r"[a-z]{2,4}\d", lg):
        return "soccer"
    return lg

def group_of(g, cfg):
    return family_of(g) if cfg["group"] == "family" else sport_of(g)

def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None

def wallet_bets(addr, since, pages=8):
    """Leader's merged BUY bets since 'since', plus its median bet size and its sell groups."""
    tr = c5.leader_trades(addr, since, pages)
    if not tr:
        return [], None, []
    groups = c5.group_fills(tr)
    buys = [g for g in groups if g["side"] == "BUY"]
    return buys, median([g["usd"] for g in buys]), [g for g in groups if g["side"] == "SELL"]

def all_bets(names, since, cache):
    """wallet_bets for every pool wallet, fetched once per run and shared by every variant."""
    wb = cache.setdefault("wb", {})
    need = [a for a in names if (a, since) not in wb]
    with ThreadPoolExecutor(WORKERS) as ex:
        for a, r in ex.map(lambda a: (a, wallet_bets(a, since, pages=SCORE_PAGES)), need):
            wb[(a, since)] = r
    return {a: wb[(a, since)] for a in names}

def two_sided(buys):
    """Markets where the wallet bought more than one outcome: hedging or market making, not a pick."""
    sides = {}
    for g in buys:
        sides.setdefault(g["cond"], set()).add(g["idx"])
    return {c for c, s in sides.items() if len(s) > 1}

def features(g, meta, med, cfg, at=None):
    """Bet-level facts for one leader buy. at = when we'd copy (default leader time + the variant's delay)."""
    m = meta.get(g["cond"]) or {}
    vwap = g["usd"] / g["shares"] if g["shares"] else None
    at = at or g["ts"] + cfg["delay"]
    return {"sport": sport_of(g), "group": group_of(g, cfg), "vwap": vwap,
            "conv": g["usd"] / med if med else 1.0, "start": m.get("start"),
            "pregame": bool(m.get("start")) and g["ts"] <= m["start"] - PREGAME and at < m["start"],
            "closed": m.get("closed"),
            "won": (int(g["idx"]) == m["win"]) if m.get("closed") and g["idx"] is not None else None,
            "closed_ts": m.get("closed_ts")}

def passes(f, px, cfg):
    """Bet-level filters at our copy price px. Returns None if OK, else the reason."""
    if not f["pregame"]:
        return "not pre-game"
    if f["conv"] < MIN_CONV:
        return "small bet for this wallet"
    if px is None:
        return "no price"
    if not PX_LO <= px <= PX_HI:
        return "price outside 5-95c"
    if abs(px - f["vwap"]) < cfg["react"]:
        return "market didn't react"
    if px - f["vwap"] > MAX_CHASE:
        return "price ran away"
    return None

def cost_per_contract(px):
    """Taker: market price + 1c slippage + Kalshi's taker fee, per contract."""
    p = min(px + c5.SLIP, 0.99)
    return p + c5.KALSHI_FEE * p * (1 - p)

def maker_cost(limit):
    return limit + MAKER_FEE * limit * (1 - limit)

def mfee(contracts, p):
    return math.ceil(MAKER_FEE * contracts * p * (1 - p) * 100) / 100

def px_at(cache, token, ts):
    pc = cache.setdefault("px", {})
    k = (token, int(ts))
    if k not in pc:
        pc[k] = c5.price_at(token, int(ts))
    return pc[k]

def close_px(cache, token, start):
    """Closing line: Polymarket's last recorded price for 'token' before the game started."""
    cc = cache.setdefault("close", {})
    k = (token, int(start))
    if k not in cc:
        h = [x for x in c5.price_history(token, int(start) - 3 * 3600, int(start)) if x["t"] <= start]
        cc[k] = float(h[-1]["p"]) if h else None
    return cc[k]

def maker_fill(token, at, start, limit):
    """When a bid resting at 'limit' from 'at' would fill before 'start': the first recorded price at least
    MAKER_THROUGH below it (someone sold through our price). None if it never would."""
    span = int(start) - int(at)
    if span <= 0:
        return None
    for x in c5.price_history(token, int(at), int(start), buckets=(60, 300) if span <= 5 * 86400 else (300, 3600)):
        if at <= x["t"] < start and float(x["p"]) <= limit - MAKER_THROUGH:
            return int(x["t"])
    return None

def maker_limit(f, px):
    """Our resting bid: the leader's own price, or the market's if that's already lower."""
    return round(min(f["vwap"], px), 3)

def maker_fill_cached(cache, token, at, start, limit):
    mc = cache.setdefault("fill", {})
    k = (token, int(at), limit)
    if k not in mc:
        mc[k] = maker_fill(token, at, start, limit)
    return mc[k]

# ---------------- scoring ----------------
def eb_k(groups, default):
    """Empirical Bayes: how much do these groups' true means really differ, versus noise? One-way
    random-effects (ANOVA) estimate. groups: lists of values. Returns (overall mean, K) where K is the
    number of 'average' bets each group's mean gets shrunk with: noise variance / between-group variance."""
    gs = [g for g in groups if g]
    N = sum(len(g) for g in gs)
    if len(gs) < 5 or N - len(gs) < 5:
        return (sum(sum(g) for g in gs) / N if N else 0.0), default
    mu = sum(sum(g) for g in gs) / N
    means = [sum(g) / len(g) for g in gs]
    within = sum(sum((x - m) ** 2 for x in g) for g, m in zip(gs, means)) / (N - len(gs))
    between = sum(len(g) * (m - mu) ** 2 for g, m in zip(gs, means)) / (len(gs) - 1)
    n0 = (N - sum(len(g) ** 2 for g in gs) / N) / (len(gs) - 1)
    tau2 = (between - within) / n0 if n0 > 0 else 0
    K = within / tau2 if tau2 > 0 else 200
    return mu, min(max(K, 2.0), 200.0)

def score_bets(rows, cfg):
    """rows: [{wallet, group, edge}] -> ({wallet: {n, raw, edge, sports: {group: {n, edge}}}}, params) (shrunk)."""
    by = {}
    for r in rows:
        w = by.setdefault(r["wallet"], {"xs": [], "sports": {}})
        w["xs"].append(r["edge"])
        w["sports"].setdefault(r["group"], []).append(r["edge"])
    if cfg["eb"]:
        mu, kw = eb_k([w["xs"] for w in by.values()], K_WALLET)
        # each league/family's bets minus its wallet's mean: how much groups differ within a wallet, versus noise
        resid = [[x - sum(w["xs"]) / len(w["xs"]) for x in xs] for w in by.values() for xs in w["sports"].values()]
        ks = eb_k(resid, K_SPORT)[1]
    else:
        mu, kw, ks = 0.0, K_WALLET, K_SPORT
    out = {}
    for wa, w in by.items():
        n, s = len(w["xs"]), sum(w["xs"])
        we = (s + kw * mu) / (n + kw)
        out[wa] = {"n": n, "raw": round(s / n, 4), "edge": round(we, 4),
                   "sports": {sp: {"n": len(xs), "edge": round((sum(xs) + ks * we) / (len(xs) + ks), 4)}
                              for sp, xs in w["sports"].items()}}
    return out, {"prior": round(mu, 4), "k_wallet": round(kw, 1), "k_group": round(ks, 1)}

def eligible(scores, wallet, group, cfg):
    """Shrunk edge for this wallet in this league/family if it's copyable there, else None."""
    w = scores.get(wallet)
    if not w or w["n"] < MIN_N or w["edge"] <= 0:
        return None
    s = w["sports"].get(group)
    if not s or s["n"] < cfg["min_group_n"]:
        return None
    return s["edge"] if s["edge"] >= cfg["min_edge"] else None

def copyable(scores, wallet, cfg):
    w = scores.get(wallet) or {}
    return any(eligible(scores, wallet, sp, cfg) is not None for sp in w.get("sports", {}))

def corr(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs)); sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy), 3) if sx and sy else None

def build_scores(names, t_from, t_to, cfg, cache=None):
    """Score every pool wallet on its pre-game buys placed in [t_from, t_to) that settled before t_to."""
    cache = cache if cache is not None else {}
    bets = all_bets(names, t_from, cache)
    per, conds = {}, []
    for a, (buys, _, _) in bets.items():
        buys = [g for g in buys if g["ts"] < t_to]
        per[a] = (buys, median([g["usd"] for g in buys]))
        conds += [g["cond"] for g in buys]
    meta = meta_for(conds, cache)
    todo = []
    for a, (buys, med) in per.items():
        cand, hedged = [], two_sided(buys)
        for g in buys:
            if g["cond"] in hedged:
                continue
            f = features(g, meta, med, cfg)
            if f["pregame"] and f["conv"] >= MIN_CONV and f["closed"] and f["closed_ts"] and f["closed_ts"] < t_to:
                cand.append((g, f))
        for g, f in cand[-MAX_SCORE_BETS:]:
            todo.append((a, g, f))
    log(f"scoring {len(todo)} bets from {len(per)} wallets")
    with ThreadPoolExecutor(WORKERS) as ex:
        prices = list(ex.map(lambda it: px_at(cache, it[1]["token"], it[1]["ts"] + cfg["delay"]), todo))
    ok = [(it, p) for it, p in zip(todo, prices) if not passes(it[2], p, cfg)]
    with ThreadPoolExecutor(WORKERS) as ex:
        closes = list(ex.map(lambda x: close_px(cache, x[0][1]["token"], x[0][2]["start"]), ok)) \
            if cfg["score"] == "clv" else [None] * len(ok)
    fills = [True] * len(ok)
    if cfg.get("maker_score"):   # score as resting limit orders: only bets whose bid would have filled count
        with ThreadPoolExecutor(WORKERS) as ex:
            fills = list(ex.map(lambda x: maker_fill_cached(cache, x[0][1]["token"], x[0][1]["ts"] + cfg["delay"],
                                                              x[0][2]["start"], maker_limit(x[0][2], x[1])), ok))
    rows = []
    for ((a, g, f), p), cl, fl in zip(ok, closes, fills):
        if not fl:
            continue
        cost = maker_cost(maker_limit(f, p)) if cfg.get("maker_score") else cost_per_contract(p)
        res = (1.0 if f["won"] else 0.0) - cost
        clv = cl - cost if cl is not None else None
        edge = clv if cfg["score"] == "clv" else res
        if edge is None:
            continue
        rows.append({"wallet": a, "group": f["group"], "edge": edge, "res": res, "clv": clv})
    scores, params = score_bets(rows, cfg)
    both = [r for r in rows if r["clv"] is not None]
    params.update({"fill_rate": round(sum(1 for x in fills if x) / len(fills), 3) if fills else None, "bets": len(rows), "clv_vs_result_corr": corr([r["clv"] for r in both], [r["res"] for r in both])})
    log(f"scored {len(rows)} bets: {params}")
    for a in scores:
        scores[a]["name"] = names.get(a, a[:10])
        scores[a]["median_usd"] = per[a][1]
    return scores, params

# ---------------- account ----------------
def new_account(since, rules):
    st = c5.new_state({"id": "S", "name": "Sharp Filter", "addr": "-"}, since)
    st.update({"lead": {}, "seen": {}, "day": {}, "live": {}, "bench": [], "bets": [], "rules": rules})
    return st

def stake_for(st, edge, cost, mult, day):
    kelly = edge / (1 - cost) if cost < 1 else 0
    eq = c5.equity_at_cost(st)
    stake = min(KELLY * kelly * mult, MAX_BET) * eq
    room = MAX_DAY * eq - st["day"].get(day, 0.0)
    return round(max(0.0, min(stake, room, st["cash"])), 2)

def try_copy(st, g, f, px, at, edge, wallet, wname, others, cfg, limit=None):
    """others: {(cond, idx): set(wallets)} of eligible wallets' recent buys, for agreement/opposition.
    px: the market price we decided on. limit: maker fill price (the order filled at 'at'), else a taker buy."""
    why = passes(f, px, cfg)
    same = set()
    if not why:
        same = others.get((g["cond"], g["idx"]), set()) - {wallet}
        opp = set().union(*[v for (cd, ix), v in others.items() if cd == g["cond"] and ix != g["idx"]] or [set()]) - {wallet}
        if opp:
            why = "another sharp wallet is on the other side"
        elif any(p["event_slug"] == g["event_slug"] for p in st["positions"].values()):
            why = "already have a bet on this game"
        elif wallet in st["bench"]:
            why = "wallet benched (our copies of it are losing)"
    if why:
        st["skipped"] += 1
        c5.note(st, at, "skip", g, reason=why, price=round(px, 3) if px else None,
                leader_price=round(f["vwap"], 3), leader=wname)
        return
    mult = AGREE_MULT if same else 1.0
    day = iso(at)[:10]
    p = limit if limit is not None else min(px + c5.SLIP, 0.99)
    cost = maker_cost(p) if limit is not None else cost_per_contract(px)
    stake = stake_for(st, edge, cost, mult, day)
    if stake < c5.MIN_ORDER:
        st["skipped"] += 1
        c5.note(st, at, "skip", g, reason="daily limit or cash", leader=wname)
        return
    sh = stake / p
    fee = mfee(sh, p) if limit is not None else kfee(sh, p)
    st["positions"][g["token"]] = {"cond": g["cond"], "idx": g["idx"], "outcome": g["outcome"], "title": g["title"],
                                   "slug": g["slug"], "event_slug": g["event_slug"], "shares": sh, "cost": stake,
                                   "kfee": fee, "opened": iso(at), "leader": wallet, "leader_name": wname,
                                   "leader_shares": g["shares"], "edge": edge}
    st["cash"] = round(st["cash"] - stake, 4)
    st["kfees"] = round(st["kfees"] + fee, 4)
    st["day"][day] = round(st["day"].get(day, 0.0) + stake, 2)
    st["copied"] += 1
    st.setdefault("bets", []).append({"token": g["token"], "start": f["start"], "paid": round(p + fee / sh, 4),
                                      "title": g["title"], "outcome": g["outcome"]})
    c5.note(st, at, "buy", g, stake=stake, price=round(p, 3), leader_price=round(f["vwap"], 3), leader=wname,
            edge=round(edge, 3), agree=bool(same), maker=limit is not None)

def leader_sold(st, g, px, at, wallet):
    """Leader sold part of a token we copied from it: if they've now sold half or more, we sell all."""
    p = st["positions"].get(g["token"])
    if not p or p.get("leader") != wallet:
        return
    p["leader_sold"] = p.get("leader_sold", 0.0) + g["shares"]
    if p["leader_sold"] < 0.5 * p["leader_shares"] or px is None:
        return
    sell = max(px - c5.SLIP, 0.01)
    proceeds = p["shares"] * sell
    fee = kfee(p["shares"], sell)
    st["cash"] = round(st["cash"] + proceeds, 4)
    st["kfees"] = round(st["kfees"] + fee, 4)
    track_live(st, p, proceeds - p["cost"] - p["kfee"] - fee)
    c5.realize(st, g["token"], p, 1.0, proceeds - p["cost"], "sold with leader", at, sell, p["kfee"] + fee)

def track_live(st, p, net):
    w = st["live"].setdefault(p.get("leader", "?"), {"n": 0, "net": 0.0, "cost": 0.0})
    w["n"] += 1; w["net"] = round(w["net"] + net, 2); w["cost"] = round(w.get("cost", 0.0) + p["cost"], 2)
    st["bench"] = [a for a, v in st["live"].items()
                   if v["n"] >= BENCH_N and v.get("cost") and v["net"] / v["cost"] < BENCH_ROI]

def settle(st, meta, upto, live=False):
    for token, p in list(st["positions"].items()):
        m = meta.get(p["cond"])
        if m and m["closed"] and (live or (m.get("closed_ts") and m["closed_ts"] <= upto)):
            won = int(p["idx"]) == m["win"]
            payout = p["shares"] if won else 0.0
            st["cash"] = round(st["cash"] + payout, 4)
            track_live(st, p, payout - p["cost"] - p["kfee"])
            c5.realize(st, token, p, 1.0, payout - p["cost"], "won" if won else "lost",
                       upto if live else m["closed_ts"], 1.0 if won else 0.0, p["kfee"])

def clv_stats(bets):
    """Closing-line value of our own copies, in dollars per contract after all costs: the go-live measure."""
    xs = [b["clv"] for b in bets if b.get("clv") is not None]
    n = len(xs)
    if not n:
        return {"clv_n": 0, "clv_avg": None, "clv_t": None}
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1)) if n > 1 else 0
    return {"clv_n": n, "clv_avg": round(m, 4), "clv_t": round(m / (sd / math.sqrt(n)), 2) if sd else None}

def fill_clv(bets, cache, upto, limit=None):
    """Look up the closing price for bets whose game has started; at most 'limit' lookups."""
    todo = [b for b in bets if b.get("clv") is None and b.get("start") and b["start"] <= upto
            and not b.get("no_close")][:limit]
    with ThreadPoolExecutor(WORKERS) as ex:
        closes = list(ex.map(lambda b: close_px(cache, b["token"], b["start"]), todo))
    for b, cl in zip(todo, closes):
        if cl is None:
            b["no_close"] = True
        else:
            b["clv"] = round(cl - b["paid"], 4)

# ---------------- walk-forward test ----------------
def run_variant(name, cfg, names, t_test, ts, days, cache):
    scores, params = build_scores(names, t_test - days * 86400, t_test, cfg, cache)
    elig = {a: s for a, s in scores.items() if copyable(scores, a, cfg)}
    log(f"[{name}] {len(elig)} wallets have a league/family with edge >= {cfg['min_edge']}")
    bets = all_bets(names, t_test - days * 86400, cache)
    events, conds, meds = [], [], {}
    for a in elig:
        buys, _, sells = bets[a]
        buys = [g for g in buys if g["ts"] >= t_test]
        sells = [g for g in sells if g["ts"] >= t_test]
        meds[a] = median([g["usd"] for g in buys])
        events += [(g["ts"] + cfg["delay"], "buy", a, g) for g in buys]
        events += [(g["ts"] + cfg["delay"], "sell", a, g) for g in sells]
        conds += [g["cond"] for g in buys]
    meta = meta_for(conds, cache)
    cand, sides = [], {}
    for e in sorted(events, key=lambda x: x[0]):
        at, kind, a, g = e
        if kind == "buy":
            s = sides.setdefault((a, g["cond"]), set())
            s.add(g["idx"])
            if len(s) > 1:   # this wallet now holds both sides of this market: not a pick
                continue
            f = features(g, meta, meds[a], cfg)
            edge = eligible(scores, a, f["group"], cfg)
            if edge is not None and f["pregame"] and f["conv"] >= MIN_CONV:
                cand.append((e, f, edge))
    toks = {(c[0][2], c[0][3]["token"]) for c in cand}
    cand += [(e, None, None) for e in events if e[1] == "sell" and (e[2], e[3]["token"]) in toks]
    log(f"[{name}] test period: {sum(1 for c in cand if c[1])} candidate bets")
    with ThreadPoolExecutor(WORKERS) as ex:
        prices = list(ex.map(lambda c: px_at(cache, c[0][3]["token"], c[0][0]), cand))
    # (time, order, event, f, edge, decision price, maker limit)
    items = []
    makers = []
    for (e, f, edge), px in zip(cand, prices):
        if cfg["maker"] and f and not passes(f, px, cfg):
            makers.append((e, f, edge, px, maker_limit(f, px)))
        else:
            items.append((e[0], e, f, edge, px, None))
    with ThreadPoolExecutor(WORKERS) as ex:
        fills = list(ex.map(lambda m: maker_fill(m[0][3]["token"], m[0][0], m[1]["start"], m[4]), makers))
    unfilled = 0
    for (e, f, edge, px, lim), ft in zip(makers, fills):
        if ft is None:
            unfilled += 1
        else:
            items.append((ft, e, f, edge, px, lim))
    st = new_account(t_test, name)
    st["skipped"] += unfilled
    recent = []  # (at, cond, idx, wallet) of eligible wallets' copyable buys, for agreement/opposition
    for t, e, f, edge, px, lim in sorted(items, key=lambda x: x[0]):
        _, kind, a, g = e
        settle(st, meta, t)
        if kind == "sell":
            leader_sold(st, g, px, t, a)
            continue
        recent = [r for r in recent if t - r[0] < 86400]
        others = {}
        for r in recent:
            others.setdefault((r[1], r[2]), set()).add(r[3])
        try_copy(st, g, f, px, t, edge, a, names.get(a, a[:10]), others, cfg, limit=lim)
        if not passes(f, px, cfg):
            recent.append((t, g["cond"], g["idx"], a))
        st["history"].append({"t": iso(t), "equity": round(c5.equity_at_cost(st), 2)})
    settle(st, meta, ts)
    eq = c5.settle_and_mark(st, c5.market_info([p["cond"] for p in st["positions"].values()]), ts)
    st["history"].append({"t": iso(ts), "equity": eq})
    fill_clv(st["bets"], cache, ts)
    s = c5.summary(st)
    s.update(clv_stats(st["bets"]))
    skips = count_skips(st)
    if unfilled:
        skips["limit order never filled"] = unfilled
    s.update({"eligible": len(elig), "scoring": params, "skips": skips, "kfees": round(st["kfees"], 2)})
    save_json(os.path.join(STATE_DIR, f"walkforward_{days}d_{name}.json"),
              {"run": iso(ts), "variant": name, "rules": cfg, "summary": s, "state": st,
               "eligible": elig})
    log(f"[{name}] WALK-FORWARD {days}d: ${s['equity']:.2f} ({s['pnl']:+.2f}; after Kalshi fees "
        f"{s['pnl_after_kalshi_fees']:+.2f}), {s['won']}-{s['lost']}, sold early {s['sold_early']}, open {s['open']}, "
        f"copied {s['copied']}, skipped {s['skipped']}; CLV {s['clv_avg']} over {s['clv_n']} (t {s['clv_t']})")
    for a, v in sorted(elig.items(), key=lambda x: -x[1]["edge"]):
        good = {sp: x for sp, x in v["sports"].items() if eligible(scores, a, sp, cfg) is not None}
        log(f"  {v['name']}: {v['n']} bets, raw {v['raw']:+.3f}, shrunk {v['edge']:+.3f}; copy in {good}")
    log(f"  skips: {skips}")
    return s

def cmd_walkforward(days, only=None):
    ts = now_ts()
    t_test = ts - days * 86400
    names = pool()
    log(f"pool: {len(names)} wallets; training on days {2 * days}-{days} ago, trading the last {days} days")
    cache, res = {}, {}
    for name, cfg in VARIANTS.items():
        if only and name not in only:
            continue
        try:
            res[name] = run_variant(name, cfg, names, t_test, ts, days, cache)
        except Exception as ex:   # one broken variant shouldn't lose the others' results
            log(f"[{name}] failed: {ex!r}")
    keep = ("equity", "pnl", "pnl_after_kalshi_fees", "won", "lost", "open", "copied", "skipped",
            "max_drawdown_pct", "clv_n", "clv_avg", "clv_t", "eligible", "scoring", "skips", "kfees")
    out = {"run": iso(ts), "days": days, "live": LIVE,
           "variants": {n: {k: s.get(k) for k in keep} for n, s in res.items()},
           "summary": res.get(LIVE) and {k: res[LIVE].get(k) for k in keep}}
    save_json(os.path.join(STATE_DIR, f"walkforward_{days}d.json"), out)
    log(f"=== WALK-FORWARD {days}d, all variants (CLV = closing price minus what we paid, per contract) ===")
    for n, s in res.items():
        log(f"  {n:11s} ${s['equity']:7.2f}  after fees {s['pnl_after_kalshi_fees']:+7.2f}  {s['won']}-{s['lost']}  "
            f"copied {s['copied']}  fees {s.get('kfees', 0):.2f}  CLV {s['clv_avg']} n={s['clv_n']} t={s['clv_t']}")
    return out

# ---------------- CLV decay: where does the leaders' edge go? ----------------
LAGS = (60, 300, 900)    # market price this long after the leader's fill

def lagged(h, t0, lag, start):
    """First recorded price at or after t0 + lag, if that's still before the start."""
    for x in h:
        if x["t"] >= t0 + lag:
            return x["p"] if x["t"] < start else None
    return None

def mean_t(xs):
    xs = [x for x in xs if x is not None]
    n = len(xs)
    if n < 2:
        return {"n": n, "avg": round(xs[0], 4) if xs else None, "t": None}
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return {"n": n, "avg": round(m, 4), "t": round(m / (sd / math.sqrt(n)), 2) if sd else None}

def cmd_clvdecay(days):
    """Does the leaders' edge exist at their own price, and how fast does it fade? For every pool wallet's
    copyable pre-game buys in the last 'days' days: closing price minus the leader's own fill price, minus the
    market price 1, 5 and 15 minutes later (before our costs), and minus our taker cost at 15 minutes."""
    ts = now_ts()
    t_from = ts - days * 86400
    names = pool()
    cache = {}
    log(f"CLV decay: {len(names)} wallets, last {days} days")
    bets = all_bets(names, t_from, cache)
    meta = meta_for([g["cond"] for buys, _, _ in bets.values() for g in buys], cache)
    todo = []
    for a, (buys, med, _) in bets.items():
        hedged, cand = two_sided(buys), []
        for g in buys:
            if g["cond"] in hedged:
                continue
            f = features(g, meta, med, V4, at=g["ts"])
            if f["pregame"] and f["conv"] >= MIN_CONV and f["start"] < ts and f["vwap"] and PX_LO <= f["vwap"] <= PX_HI:
                cand.append((a, g, f))
        todo += cand[-MAX_SCORE_BETS:]
    log(f"{len(todo)} bets to check")

    def one(item):
        a, g, f = item
        h = c5.price_history(g["token"], g["ts"], min(g["ts"] + max(LAGS) + 600, f["start"]))
        return close_px(cache, g["token"], f["start"]), [lagged(h, g["ts"], L, f["start"]) for L in LAGS]
    with ThreadPoolExecutor(WORKERS) as ex:
        res = list(ex.map(one, todo))
    rows = []
    for (a, g, f), (cl, ps) in zip(todo, res):
        if cl is None:
            continue
        r = {"wallet": a, "family": family_of(g), "vwap": f["vwap"], "won": f["won"], "leader": cl - f["vwap"]}
        for L, p in zip(LAGS, ps):
            r[f"m{L // 60}"] = None if p is None else cl - p
        r["ours15"] = None if ps[-1] is None else cl - cost_per_contract(ps[-1])
        rows.append(r)
    keys = ["leader"] + [f"m{L // 60}" for L in LAGS] + ["ours15"]

    def summ(rs):
        return {k: mean_t([r[k] for r in rs]) for k in keys}
    overall = summ(rows)
    fams, wal = {}, {}
    for r in rows:
        fams.setdefault(r["family"], []).append(r)
        wal.setdefault(r["wallet"], []).append(r)
    by_fam = {k: summ(v) for k, v in sorted(fams.items(), key=lambda x: -len(x[1])) if len(v) >= 20}
    by_wallet = sorted(({"wallet": a, "name": names.get(a, a[:10]), **summ(v)} for a, v in wal.items() if len(v) >= 10),
                       key=lambda x: -(x["leader"]["t"] or -99))
    # No closing-line assumption: did the leaders' bets win more often than their own price implied? (noisy)
    realized = mean_t([(1.0 if r["won"] else 0.0) - r["vwap"] for r in rows if r["won"] is not None])
    out = {"run": iso(ts), "days": days, "bets": len(rows), "overall": overall,
           "realized_vs_leader_price": realized, "by_family": by_fam, "by_wallet": by_wallet}
    save_json(os.path.join(STATE_DIR, f"clv_decay_{days}d.json"), out)
    fmt = lambda s: "n/a" if s["avg"] is None else f"{s['avg'] * 100:+.2f}c (t {s['t']}, n {s['n']})"
    log(f"=== CLV DECAY, {len(rows)} bets: closing price minus the price at each point ===")
    for k, lab in zip(keys, ["leader's own fill", "market +1 min", "market +5 min", "market +15 min", "our cost at +15"]):
        log(f"  {lab:18s} {fmt(overall[k])}")
    log(f"  won minus leader's price: {fmt(realized)}")
    for k, v in by_fam.items():
        log(f"  {k}: leader {fmt(v['leader'])}; +15 min {fmt(v['m15'])}")
    for w in by_wallet[:20]:
        log(f"  {w['name']}: leader {fmt(w['leader'])}; +5 min {fmt(w['m5'])}; ours {fmt(w['ours15'])}")
    return out

def count_skips(st):
    c = {}
    for l in st["log"]:
        if l["kind"] == "skip":
            c[l.get("reason")] = c.get(l.get("reason"), 0) + 1
    return c

# ---------------- live ----------------
def cmd_run():
    ts = now_ts()
    cfg = VARIANTS[LIVE]
    os.makedirs(STATE_DIR, exist_ok=True)
    sp = os.path.join(STATE_DIR, "scores.json")
    sc = json.load(open(sp, encoding="utf-8")) if os.path.exists(sp) else {}
    if ts - sc.get("ts", 0) > RESCORE_SEC or sc.get("v") != SCORE_V or sc.get("rules", "v3") != LIVE:
        names = pool()
        scores, params = build_scores(names, ts - SCORE_DAYS * 86400, ts, cfg)
        sc = {"ts": ts, "scored": iso(ts), "scores": scores, "v": SCORE_V, "rules": LIVE, "params": params}
        save_json(sp, sc)
        log(f"rescored {len(scores)} wallets")
    scores = sc["scores"]
    ap = os.path.join(STATE_DIR, "account.json")
    st = json.load(open(ap, encoding="utf-8")) if os.path.exists(ap) else new_account(ts, LIVE)
    if st.get("rules", "v3") != LIVE:   # new rules: keep the old account's record, start a fresh $100
        save_json(os.path.join(STATE_DIR, f"account_{st.get('rules', 'v3')}.json"), st)
        log(f"rules changed {st.get('rules', 'v3')} -> {LIVE}: old account archived, new $100 account")
        st = new_account(ts, LIVE)
    st["rules"] = LIVE
    st.setdefault("bets", [])
    elig = [a for a in scores if copyable(scores, a, cfg)]
    seen = st["seen"]
    news, conds = [], []
    for a in elig:
        since = seen.get(a, ts - 3600)
        buys, _, sells = wallet_bets(a, since, pages=2)
        news += [("buy", a, g) for g in buys] + [("sell", a, g) for g in sells]
        conds += [g["cond"] for g in buys + sells]
        last = max([g["ts_last"] for g in buys + sells], default=None)
        if last:
            seen[a] = last
        elif a not in seen:
            seen[a] = since
    meta = market_meta(conds + [p["cond"] for p in st["positions"].values()])
    recent = [r for r in st.get("recent", []) if ts - r[0] < 86400]
    for kind, a, g in sorted(news, key=lambda x: x[2]["ts"]):
        if kind == "sell":
            if g["token"] in st["positions"]:
                leader_sold(st, g, c5.price_at(g["token"], ts), ts, a)
            continue
        sd = st.setdefault("sides", {}).setdefault(a, {})
        idxs = sd.setdefault(g["cond"], [])
        if g["idx"] not in idxs:
            idxs.append(g["idx"])
        if len(idxs) > 1:   # leader holds both sides of this market: not a pick
            continue
        f = features(g, meta, scores[a].get("median_usd"), cfg, at=ts)
        edge = eligible(scores, a, f["group"], cfg)
        if edge is None or not f["pregame"]:
            continue
        px = c5.price_at(g["token"], ts)
        others = {}
        for r in recent:
            others.setdefault((r[1], r[2]), set()).add(r[3])
        try_copy(st, g, f, px, ts, edge, a, scores[a].get("name", a[:10]), others, cfg)
        if not passes(f, px, cfg):
            recent.append([ts, g["cond"], g["idx"], a])
    st["recent"] = recent
    for a, sd in st.get("sides", {}).items():   # keep the last 300 markets per wallet
        if len(sd) > 300:
            st["sides"][a] = dict(list(sd.items())[-300:])
    settle(st, meta, ts, live=True)
    eq = c5.settle_and_mark(st, c5.market_info([p["cond"] for p in st["positions"].values()]), ts)
    st["history"].append({"t": iso(ts), "equity": eq})
    st["history"] = st["history"][-4000:]
    st["day"] = {k: v for k, v in st["day"].items() if k >= iso(ts - 3 * 86400)[:10]}
    fill_clv(st["bets"], {}, ts - 600, limit=20)
    st["bets"] = st["bets"][-500:]
    save_json(ap, st)
    write_report(st, sc)
    s = c5.summary(st)
    log(f"Sharp Filter ({LIVE}): ${s['equity']:.2f} ({s['pnl']:+.2f}; after fees {s['pnl_after_kalshi_fees']:+.2f}), "
        f"{s['won']}-{s['lost']}, {s['open']} open; {len(elig)} eligible wallets, {len(news)} new leader bets")

def cents(x):
    return "n/a" if x is None else f"{x * 100:+.1f}c"

def write_report(st, sc):
    cfg = VARIANTS[LIVE]
    s = c5.summary(st)
    s.update(clv_stats(st.get("bets", [])))
    scores = sc.get("scores", {})
    L = [f"# Sharp Filter paper account\n\nUpdated {iso(now_ts())} UTC. Started with ${st['start']:.0f} on "
         f"{iso(st['since'])[:10]} with the **{LIVE}** rules. Paper only. Wallet scores from {sc.get('scored', '?')[:10]}.\n",
         f"**${s['equity']:.2f}** ({s['pnl']:+.2f}; after Kalshi fees {s['pnl_after_kalshi_fees']:+.2f}) · "
         f"{s['won']}-{s['lost']} · sold early {s['sold_early']} · {s['open']} open (${s['at_risk']:.2f}) · "
         f"max drawdown {s['max_drawdown_pct']}%\n",
         f"Closing-line value of our copies, after costs: {cents(s['clv_avg'])} per contract over {s['clv_n']} bets"
         f"{'' if s['clv_t'] is None else ' (t = %.1f)' % s['clv_t']}. Go-live bar: 150+ bets, above +1c, t of 2 or more.\n",
         "## Wallets it copies (and where)\n", "| Wallet | Scored bets | Edge | Copied in |", "| --- | --- | --- | --- |"]
    for a, v in sorted(scores.items(), key=lambda x: -x[1]["edge"]):
        good = [f"{sp} {x['edge']:+.2f}" for sp, x in v["sports"].items() if eligible(scores, a, sp, cfg) is not None]
        if good:
            L.append(f"| [{v.get('name', a[:10])}](https://polymarket.com/profile/{a}) | {v['n']} | {v['edge']:+.3f} | "
                     f"{', '.join(good)}{' (benched)' if a in st['bench'] else ''} |")
    L += ["\n## Open\n", "| Game | Pick | Leader | Cost | Now |", "| --- | --- | --- | --- | --- |"]
    for p in st["positions"].values():
        now = "" if p.get("mark") is None else "%.0fc" % (p["mark"] * 100)
        L.append(f"| {p['title']} | {p['outcome']} | {p.get('leader_name', '')} | ${p['cost']:.2f} | {now} |")
    L += ["\n## Recent decisions\n", "| Time | Action | Game | Pick | Leader | Note |", "| --- | --- | --- | --- | --- | --- |"]
    for l in st["log"][-40:][::-1]:
        note = f"${l['stake']:.2f} at {l['price'] * 100:.0f}c" if l.get("stake") else l.get("reason") or ""
        L.append(f"| {l['ts'][5:16].replace('T', ' ')} | {l['kind']} | {l['title']} | {l['outcome']} | {l.get('leader', '')} | {note} |")
    wf = os.path.join(STATE_DIR, "walkforward_30d.json")
    w = json.load(open(wf, encoding="utf-8")) if os.path.exists(wf) else None
    if w:
        L.append(f"\n## Walk-forward test ({w['run'][:10]})\n\nScored wallets on days 60-30 ago, then traded the last "
                 f"30 days with those scores, once per set of rules.\n")
        L += ["| Rules | End | After fees | Record | Copied | CLV/contract | CLV t |", "| --- | --- | --- | --- | --- | --- | --- |"]
        for n, v in (w.get("variants") or {LIVE: w["summary"]}).items():
            L.append(f"| {n}{' (live)' if n == LIVE else ''} | ${v['equity']:.2f} | {v['pnl_after_kalshi_fees']:+.2f} | "
                     f"{v['won']}-{v['lost']} | {v['copied']} | {cents(v.get('clv_avg'))} | {v.get('clv_t') or 'n/a'} |")
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    # Same data as JSON for the phone page (copied into it by the hourly Claude routine).
    wallets = []
    for a, v in sorted(scores.items(), key=lambda x: -x[1]["edge"]):
        good = [{"sport": sp, "edge": x["edge"], "n": x["n"]} for sp, x in v["sports"].items()
                if eligible(scores, a, sp, cfg) is not None]
        if good:
            wallets.append({"addr": a, "name": v.get("name", a[:10]), "n": v["n"], "edge": v["edge"],
                            "sports": good, "benched": a in st["bench"]})
    wfd = None
    ws = w and (w.get("variants", {}).get(LIVE) or w.get("summary"))
    if ws:
        wfd = {"run": w["run"], "days": w["days"], "equity": ws["equity"], "pnl": ws["pnl"],
               "pnl_after_kalshi_fees": ws["pnl_after_kalshi_fees"], "won": ws["won"], "lost": ws["lost"],
               "copied": ws["copied"], "skipped": ws["skipped"], "clv_avg": ws.get("clv_avg"),
               "clv_t": ws.get("clv_t"), "rules": LIVE,
               "variants": {n: {k: v.get(k) for k in ("equity", "pnl_after_kalshi_fees", "won", "lost", "copied",
                                                      "clv_avg", "clv_n", "clv_t")}
                            for n, v in (w.get("variants") or {}).items()}}
    s.update({"history": c5.thin_history(st["history"]), "scored": sc.get("scored"), "wallets": wallets, "walkforward": wfd,
              "rules": LIVE,
              "positions": [{"title": p["title"], "outcome": p["outcome"], "leader": p.get("leader_name"),
                             "cost": round(p["cost"], 2), "avg": round(p["cost"] / p["shares"], 3) if p["shares"] else None,
                             "mark": p.get("mark")} for p in st["positions"].values()],
              "closed": st["closed"][-60:][::-1], "log": st["log"][-60:][::-1], "updated": iso(now_ts()),
              "start": st["start"]})
    save_json(os.path.join(HERE, "docs", "sharp.json"), s)

def main():
    args = sys.argv[1:] or ["run"]
    if args[0] == "run":
        cmd_run()
    elif args[0] == "walkforward":
        only = args[args.index("--only") + 1].split(",") if "--only" in args else None
        cmd_walkforward(int(args[args.index("--days") + 1]) if "--days" in args else 30, only)
    elif args[0] == "clvdecay":
        cmd_clvdecay(int(args[args.index("--days") + 1]) if "--days" in args else 60)
    elif args[0] == "report":
        print(open(REPORT, encoding="utf-8").read())
    else:
        print(__doc__)

if __name__ == "__main__":
    main()
