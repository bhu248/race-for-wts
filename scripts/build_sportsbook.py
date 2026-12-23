"""
Bryan Bucks Sportsbook: a fake-money betting game for the fantasy playoffs.

Every manager (all 14, eliminated teams included) gets the same bankroll of
fake "Bryan Bucks" to spread across fixed-odds bets before the playoffs lock.
Whoever has the most at the end of week 17 wins the side prize.

Three commands, all run by hand:

    python scripts/build_sportsbook.py odds          # ONCE, before lock: set the fixed odds
    python scripts/build_sportsbook.py add "BB1:..." # record a manager's bet slip code
    python scripts/build_sportsbook.py               # settle what's final + rebuild the page

`odds` Monte Carlo-simulates both real Sleeper brackets (winners + consolation)
and the top NFL players, then writes data/sportsbook/markets.json. Those odds
are FIXED from then on: `odds` refuses to overwrite the file (or run after
lock) without --force, and nothing else ever rewrites them, so a bet's price
is the price it was placed at.

Team model: each roster's expected weekly score is its best possible lineup
under Sleeper's projections for that week (scored with the league's own
scoring_settings), shaded down by the gap between best-possible and
actually-started lineups this season, blended 75/25 with its own recent
scoring. Checked against weeks 6-14 of this season: started-lineup
projections averaged 103.5 vs 102.8 actual, with a 22-point weekly spread.

Player model: each week's score is a gamma draw around Sleeper's projection
(spread by position), with a small chance per week of the player being lost
for the rest of the season.

Settlement reads only public Sleeper data (brackets, matchups, weekly stats)
plus ESPN's scoreboard to tell when a week is final, same as the other pages.
The page hides who bet what until lock, then shows every slip.
"""

import argparse
import json
import math
import os
import random
import re
import statistics
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
from build_redraft import LEAGUE_ID, week_is_final  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOK_DIR = os.path.join(ROOT, "data", "sportsbook")
MARKETS = os.path.join(BOOK_DIR, "markets.json")
BETS = os.path.join(BOOK_DIR, "bets.json")          # archive of every slip, written after lock
FIREBASE = os.path.join(BOOK_DIR, "firebase.json")  # public web config of the Firebase project
RULES_OUT = os.path.join(ROOT, "firestore.rules")
RESULTS = os.path.join(BOOK_DIR, "results.json")    # every market's result, frozen the first time it settles
TEMPLATE = os.path.join(ROOT, "scripts", "sportsbook_template.html")
OUT = os.path.join(ROOT, "docs", "sportsbook.html")

BANKROLL = 1000
MIN_STAKE = 5
PRIZE = "$20"
SIMS = 200000
SEED = 20261215

WEEKLY_SD = 22.0          # team score spread around expectation (measured, weeks 6-14)
OPT_BIAS = 3.0            # best-possible lineup projects ~3 pts above what managers actually start
CALIB = (1.083, -9.3)     # actual ~= 1.083 * started-lineup projection - 9.3 (weeks 6-14 regression)
PROJ_WEIGHT = 0.75        # vs. the team's own recent scoring
RECENT_WEEKS = 6
SHRINK_WEEKS = 4
PLAYER_CV = {"QB": 0.45, "RB": 0.6, "WR": 0.65, "TE": 0.7, "K": 0.5}
LOST_PER_WEEK = 0.03      # chance a player is lost for the rest of the season, each week

# Known injuries Sleeper's projections don't fully price in. For each player: the chance he misses each
# playoff round, as a chain: (P(out round 1), P(out round 2 | out round 1), ...). If he plays round 1, he's
# projected as healthy (the average of his round 2-3 projections, since a questionable player's own round 1
# number is already cut for the injury, and the out-chance here replaces that cut).
# One draw per simulated playoff is shared by his own stats AND his fantasy team's score, so the MVP
# market and the bracket markets agree on whether he played.
#   Trevor Lawrence (7523): concussion protocol, Questionable as of Dec 15. Roughly half of players in
#   protocol miss the next game; a small chance it lingers a second week.
OUT_RISK = {"7523": (0.50, 0.20)}

# Players always listed in a player market, even if the simulation ranks them just outside the top N.
ALWAYS_LIST = {"mvp": ["7564"]}   # Ja'Marr Chase
PLAYER_POS = ("QB", "RB", "WR", "TE", "K")

# No house edge: every price is the simulation's own chance, rounded toward the book by less than a dollar
# per $100. That rounding (plus FAIR_PAD, which covers `fair` being stored to 4 decimals) is what makes free
# profit impossible: every market is priced from the SAME simulated playoffs, so if each price is at least as
# short as its simulated chance, any mix of bets has an expected value of at most zero across those
# simulations, and a mix that profits in every possible outcome would need a positive one. See `check_no_arb`.
MARGIN_FUTURES = 0.0
MARGIN_TWO_WAY = 0.0
FAIR_PAD = 0.00005
MAX_ODDS = 10000          # longer chances are priced at +10000 (shorter than fair: still safe)


# ---------------------------------------------------------------- odds math

def to_american(p):
    """Chance -> American odds, always rounded toward the book (the price is never longer than the chance)."""
    p = min(max(p, 100 / (100 + MAX_ODDS)), 0.999)
    if p >= 0.5:
        return -max(math.ceil(100 * p / (1 - p) - 1e-9), 100)
    return int(min(max(math.floor(100 * (1 - p) / p + 1e-9), 100), MAX_ODDS))


def decimal(american):
    return 1 + (american / 100 if american > 0 else 100 / -american)


def price(probs, margin):
    """Fair probabilities -> American odds with a house margin spread proportionally."""
    # Priced from the chance as stored (4 decimals) plus FAIR_PAD, so check_no_arb can verify it from the file.
    return [to_american(round(p * (1 + margin), 4) + FAIR_PAD) for p in probs]


def check_no_arb(book):
    """Every price must be at least as short as its simulated chance (with FAIR_PAD for the 4-decimal rounding).
    Returns a list of problems; empty means no mix of bets can lock in a profit."""
    bad = []
    for m in book["markets"]:
        for o in m["options"]:
            if 1 / decimal(o["odds"]) < o["fair"] + FAIR_PAD - 1e-12:
                bad.append(f"{m['id']}/{o['id']}: {o['odds']:+d} is longer than its {o['fair']:.4f} chance")
    return bad


def cmd_reprice(args):
    """Re-price the existing book from its stored fair chances (no new simulation). Before lock only."""
    book, _ = load_book()
    if datetime.now(timezone.utc) >= datetime.strptime(book["lock"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc):
        sys.exit("Past lock: odds can't change now.")
    for m in book["markets"]:
        for o in m["options"]:
            o["odds"] = to_american(o["fair"] + FAIR_PAD)
        edge = sum(1 / decimal(o["odds"]) for o in m["options"]) - 1
        print(f"  {m['id']:8s} book edge {edge * 100:5.2f}%   " + "  ".join(f"{o['odds']:+d}" for o in m["options"][:6]))
    problems = check_no_arb(book)
    if problems:
        sys.exit("Refusing to save, free profit possible:\n  " + "\n  ".join(problems))
    book["edge"] = "none: fair odds rounded toward the book"
    with open(MARKETS, "w", encoding="utf-8") as f:
        json.dump(book, f, indent=1)
    print(f"Wrote {MARKETS}. Run `python scripts/build_sportsbook.py` to rebuild the page.")


# ---------------------------------------------------------------- league data

def player_positions():
    labels = common.load_players_cache()
    out = {}
    for pid, label in labels.items():
        m = re.search(r"\((\w+)\)$", label)
        if m:
            out[pid] = m.group(1)
    return labels, out


def pos_of(pid, positions):
    return "DEF" if not pid[0].isdigit() else positions.get(pid, "?")


def best_lineup(players, proj, slots, positions):
    elig = {"QB": {"QB"}, "RB": {"RB"}, "WR": {"WR"}, "TE": {"TE"}, "K": {"K"}, "DEF": {"DEF"},
            "FLEX": {"RB", "WR", "TE"}, "SUPER_FLEX": {"QB", "RB", "WR", "TE"}, "REC_FLEX": {"WR", "TE"},
            "WRRB_FLEX": {"WR", "RB"}}
    order = sorted(slots, key=lambda s: len(elig.get(s, ())))  # fill strict slots before flex
    ranked = sorted(players, key=lambda p: -proj.get(p, 0.0))
    used, total = set(), 0.0
    for s in order:
        for p in ranked:
            if p not in used and pos_of(p, positions) in elig.get(s, ()):
                used.add(p)
                total += proj.get(p, 0.0)
                break
    return total


def bracket_weeks(league):
    start = int(league["settings"]["playoff_week_start"])
    return {r: start + r - 1 for r in (1, 2, 3)}


def get_brackets():
    wb = common._get(f"{common.BASE}/league/{LEAGUE_ID}/winners_bracket")
    lb = common._get(f"{common.BASE}/league/{LEAGUE_ID}/losers_bracket")
    return wb, lb


def scored_stats(season, week, scoring):
    raw = common._get(f"{common.BASE}/stats/nfl/regular/{season}/{week}") or {}
    return {pid: common.score_stats(s, scoring) for pid, s in raw.items() if isinstance(s, dict)}


# ---------------------------------------------------------------- simulation

def sim_bracket(bracket, scores_for_round, rng):
    """Play one bracket. scores_for_round(r) -> {roster: score}. Returns {m: (w, l, s1, s2, t1, t2)}."""
    res = {}
    for g in sorted(bracket, key=lambda g: (g["r"], g["m"])):
        def side(key):
            if g.get(key):
                return g[key]
            src = g.get(key + "_from") or {}
            if "w" in src:
                return res[src["w"]][0]
            if "l" in src:
                return res[src["l"]][1]
            return None
        t1, t2 = side("t1"), side("t2")
        sc = scores_for_round(g["r"])
        s1, s2 = sc[t1], sc[t2]
        w, l = (t1, t2) if s1 > s2 or (s1 == s2 and rng.random() < 0.5) else (t2, t1)
        res[g["m"]] = (w, l, s1, s2, t1, t2)
    return res


def gamma_draw(rng, mean, cv):
    if mean <= 0:
        return 0.0
    k = 1 / (cv * cv)
    return rng.gammavariate(k, mean / k)


def cmd_odds(args):
    if os.path.exists(MARKETS) and not args.force:
        sys.exit(f"{MARKETS} already exists: the odds are fixed. Pass --force only if no bets have been taken yet.")
    state = common.get_state()
    season = str(state["season"])
    league = common.get_league(LEAGUE_ID)
    scoring = league["scoring_settings"]
    slots = [s for s in league["roster_positions"] if s not in ("BN", "IR", "TAXI")]
    weeks = bracket_weeks(league)
    names = common.team_names(LEAGUE_ID)
    rosters = common.get_rosters(LEAGUE_ID)
    users = {u["user_id"]: u for u in common.get_users(LEAGUE_ID)}
    labels, positions = player_positions()
    player_teams = common.load_player_teams()
    wb, lb = get_brackets()

    events = sorted(common.get_scoreboard(season, weeks[1]).get("events", []), key=lambda e: e["date"])
    lock = datetime.strptime(events[0]["date"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
    # No override, --force included: new prices after lock would void every bet already placed.
    if os.path.exists(MARKETS):
        with open(MARKETS, encoding="utf-8") as f:
            lock = min(lock, datetime.strptime(json.load(f)["lock"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc))
    if datetime.now(timezone.utc) >= lock:
        sys.exit("Past lock: odds can't be set or changed now, even with --force.")

    proj = {w: {pid: common.score_stats(s, scoring) for pid, s in common.get_projections(season, w).items()}
            for w in weeks.values()}

    # ---- teams
    history = {}
    for w in range(1, weeks[1]):
        for m in common.get_matchups(LEAGUE_ID, w):
            history.setdefault(m["roster_id"], []).append(m.get("points") or 0.0)
    league_mu = statistics.fmean(x for v in history.values() for x in v)
    # Injured players: plays-as-healthy projection, and which fantasy roster carries him.
    for pid in OUT_RISK:
        later = [proj[weeks[k]].get(pid, 0.0) for k in (2, 3)]
        proj[weeks[1]][pid] = max(proj[weeks[1]].get(pid, 0.0), sum(later) / len(later))
    risky_owner = {pid: r["roster_id"] for r in rosters for pid in (r.get("players") or []) if pid in OUT_RISK}
    teams, mu, mu_out = [], {}, {}
    for r in rosters:
        rid = r["roster_id"]
        recent = history.get(rid, [])[-RECENT_WEEKS:]
        form = (sum(recent) + SHRINK_WEEKS * league_mu) / (len(recent) + SHRINK_WEEKS)
        mine = [pid for pid, o in risky_owner.items() if o == rid]
        assert len(mine) <= 1, f"roster {rid}: more than one OUT_RISK player isn't modeled"
        mu[rid] = {}
        for rnd, w in weeks.items():
            def team_mu(pw_proj):
                started = best_lineup(r.get("players") or [], pw_proj, slots, positions) - OPT_BIAS
                return PROJ_WEIGHT * (CALIB[0] * started + CALIB[1]) + (1 - PROJ_WEIGHT) * form
            mu[rid][rnd] = team_mu(proj[w])
            if mine:  # same roster with the injured player out that week
                mu_out[(rid, rnd)] = team_mu({**proj[w], mine[0]: 0.0})
        u = users.get(r.get("owner_id"), {})
        rs = r["settings"]
        teams.append({"id": rid, "name": names[str(rid)], "manager": u.get("display_name") or "",
                      "rec": f"{rs['wins']}-{rs['losses']}" + (f"-{rs['ties']}" if rs.get("ties") else ""),
                      "mu": [round(mu[rid][k], 1) for k in (1, 2, 3)]})
    teams.sort(key=lambda t: t["id"])
    tname = {t["id"]: t["name"] for t in teams}

    # ---- players
    def proj_total(pid, ws):
        return sum(proj[w].get(pid, 0.0) for w in ws)
    pool = [pid for pid in set().union(*proj.values()) if pos_of(pid, positions) in PLAYER_POS]
    pw = list(weeks.values())
    season_pts = {}
    for w in range(1, weeks[1]):
        for pid, pts in scored_stats(season, w, scoring).items():
            if pos_of(pid, positions) in PLAYER_POS:
                season_pts[pid] = season_pts.get(pid, 0.0) + pts
    mvp_pool = sorted(pool, key=lambda p: -proj_total(p, pw))[:80]
    crown_pool = sorted(set(pool) | set(season_pts), key=lambda p: -(season_pts.get(p, 0) + proj_total(p, pw)))[:40]
    sim_players = sorted(set(mvp_pool) | set(crown_pool))

    rng = random.Random(SEED)
    champ, consol, high, maxscore, tgt = {}, {}, {}, [], []
    h2h = {}
    mvp, crown, mvp_qb = {}, {}, 0
    r1_games = [("W", g) for g in wb if g["r"] == 1] + [("L", g) for g in lb if g["r"] == 1]
    w_final = next(g["m"] for g in wb if g.get("p") == 1)
    l_final = next(g["m"] for g in lb if g.get("p") == 1)
    def draw_outs():
        """pid -> set of rounds (1-3) he sits out, this simulated playoff."""
        outs = {}
        for pid, chain in OUT_RISK.items():
            outs[pid] = set()
            for rnd, p in enumerate(chain, start=1):
                if rng.random() >= p:
                    break
                outs[pid].add(rnd)
        return outs

    for _ in range(SIMS):
        outs = draw_outs()
        out_rosters = {(risky_owner[pid], rnd) for pid, rs in outs.items() if pid in risky_owner for rnd in rs}
        draws = {rnd: {rid: rng.gauss(mu_out[(rid, rnd)] if (rid, rnd) in out_rosters else mu[rid][rnd], WEEKLY_SD)
                       for rid in mu} for rnd in (1, 2, 3)}
        rw = sim_bracket(wb, lambda r: draws[r], rng)
        rl = sim_bracket(lb, lambda r: draws[r], rng)
        champ[rw[w_final][0]] = champ.get(rw[w_final][0], 0) + 1
        consol[rl[l_final][0]] = consol.get(rl[l_final][0], 0) + 1
        for side, g in r1_games:
            res = (rw if side == "W" else rl)[g["m"]]
            key = f"{side}{g['m']}"
            h2h.setdefault(key, {})
            h2h[key][res[0]] = h2h[key].get(res[0], 0) + 1
        # bracket-game scores, all three rounds, both brackets
        best_team, best = None, -1e9
        for res in list(rw.values()) + list(rl.values()):
            for t, s in ((res[4], res[2]), (res[5], res[3])):
                if s > best:
                    best_team, best = t, s
        high[best_team] = high.get(best_team, 0) + 1
        maxscore.append(best)
        f = rw[w_final]
        tgt.append(f[2] + f[3])
        # players
        tot_po, tot_season = {}, {}
        for pid in sim_players:
            cv = PLAYER_CV[pos_of(pid, positions)]
            s, alive, sits = 0.0, True, outs.get(pid, ())
            for rnd, w in enumerate(pw, start=1):
                if alive and rng.random() < LOST_PER_WEEK:
                    alive = False
                if alive and rnd not in sits:
                    s += gamma_draw(rng, proj[w].get(pid, 0.0), cv)
            tot_po[pid] = s
            tot_season[pid] = season_pts.get(pid, 0.0) + s
        top = max(mvp_pool, key=lambda p: tot_po[p])
        mvp[top] = mvp.get(top, 0) + 1
        if pos_of(top, positions) == "QB":
            mvp_qb += 1
        topc = max(crown_pool, key=lambda p: tot_season[p])
        crown[topc] = crown.get(topc, 0) + 1

    def team_market(mid, title, desc, counts, ids, margin, kind="team", extra=None):
        probs = [counts.get(i, 0) / SIMS for i in ids]
        odds = price(probs, margin)
        m = {"id": mid, "title": title, "desc": desc, "kind": kind,
             "options": [{"id": str(i), "label": tname[i], "team": i, "odds": o, "fair": round(p, 4)}
                         for i, p, o in zip(ids, probs, odds)]}
        m["options"].sort(key=lambda o: -o["fair"])
        if extra:
            m.update(extra)
        return m

    def player_market(mid, title, desc, counts, listed_n, extra_note):
        ranked = sorted(counts, key=lambda p: -counts[p])[:listed_n]
        ranked += [p for p in ALWAYS_LIST.get(mid, []) if p not in ranked]
        ranked.sort(key=lambda p: -counts.get(p, 0))
        probs = [counts.get(p, 0) / SIMS for p in ranked]
        field = 1 - sum(probs)
        odds = price(probs + [field], MARGIN_FUTURES)
        opts = []
        for pid, p, o in zip(ranked, probs, odds):
            opts.append({"id": pid, "label": re.sub(r"\s*\(\w+\)$", "", labels.get(pid, pid)),
                         "pos": pos_of(pid, positions), "nfl": player_teams.get(pid, ""),
                         "odds": o, "fair": round(p, 4), "note": extra_note(pid)})
        opts.append({"id": "FIELD", "label": "Anyone else", "pos": "", "nfl": "", "odds": odds[-1],
                     "fair": round(field, 4), "note": "every player not listed"})
        return {"id": mid, "title": title, "desc": desc, "kind": "player", "options": opts}

    def yes_no(mid, title, desc, p_yes, extra):
        o = price([p_yes, 1 - p_yes], MARGIN_TWO_WAY)
        m = {"id": mid, "title": title, "desc": desc, "kind": "prop",
             "options": [{"id": "Y", "label": extra.get("yes", "Yes"), "odds": o[0], "fair": round(p_yes, 4)},
                         {"id": "N", "label": extra.get("no", "No"), "odds": o[1], "fair": round(1 - p_yes, 4)}]}
        m.update({k: v for k, v in extra.items() if k not in ("yes", "no")})
        return m

    winners_ids = sorted({t for g in wb for t in (g.get("t1"), g.get("t2")) if t})
    losers_ids = sorted({t for g in lb for t in (g.get("t1"), g.get("t2")) if t})
    tgt.sort()
    line = math.floor(tgt[len(tgt) // 2]) + 0.5
    p_over = sum(1 for x in tgt if x > line) / SIMS

    markets = [
        team_market("champ", "League champion", "Wins the week 17 title game.", champ, winners_ids, MARGIN_FUTURES,
                    extra={"settle": {"type": "bracket", "bracket": "W", "m": w_final}}),
        team_market("consol", "Consolation bracket winner",
                    "Wins all three consolation games, weeks 15-17. The higher score wins each game.",
                    consol, losers_ids, MARGIN_FUTURES,
                    extra={"settle": {"type": "bracket", "bracket": "L", "m": l_final}}),
    ]
    for side, g in r1_games:
        key = f"{side}{g['m']}"
        ids = [g["t1"], g["t2"]]
        mk = team_market(f"wk{weeks[1]}_{key}",
                         f"Week {weeks[1]}: {tname[ids[0]]} vs {tname[ids[1]]}",
                         ("Playoff" if side == "W" else "Consolation") + " round 1. Moneyline: pick the winner.",
                         h2h[key], ids, MARGIN_TWO_WAY, kind="h2h",
                         extra={"settle": {"type": "bracket", "bracket": side, "m": g["m"]}})
        mk["options"].sort(key=lambda o: ids.index(o["team"]))
        markets.append(mk)
    markets.append(team_market(
        "high", "Highest single-game score of the playoffs",
        f"Top score posted in any winners- or consolation-bracket game, weeks {weeks[1]}-{weeks[3]}. "
        "Bye weeks and weeks a team has no bracket game don't count. Ties split the payout.",
        high, [t["id"] for t in teams], MARGIN_FUTURES, extra={"settle": {"type": "high"}}))
    markets.append(player_market(
        "mvp", f"Playoff MVP: top scoring player, weeks {weeks[1]}-{weeks[3]}",
        "Most fantasy points (this league's scoring) across all three playoff weeks, any QB/RB/WR/TE/K, rostered "
        "or not. Ties split the payout.", mvp, 14,
        lambda pid: f"proj {proj_total(pid, pw):.0f} pts" + (" if healthy · concussion" if pid in OUT_RISK else "")))
    markets[-1]["settle"] = {"type": "players", "weeks": [weeks[1], weeks[3]]}
    markets.append(player_market(
        "crown", f"Season scoring crown, weeks 1-{weeks[3]}",
        f"Most fantasy points (this league's scoring) over the whole fantasy season, weeks 1-{weeks[3]}, any "
        "QB/RB/WR/TE/K. Ties split the payout.", crown, 4,
        lambda pid: f"{season_pts.get(pid, 0):.1f} so far"))
    markets[-1]["settle"] = {"type": "players", "weeks": [1, weeks[3]]}
    maxscore.sort()
    hi_line = math.floor(maxscore[len(maxscore) // 2]) + 0.5
    markets.append(yes_no("hiou", f"Highest single-game score: over/under {hi_line}",
                          "The same top score as the market above: any winners- or consolation-bracket game, weeks "
                          f"{weeks[1]}-{weeks[3]}. (This season's best so far: {max(max(v) for v in history.values()):.2f}.)",
                          sum(1 for x in maxscore if x > hi_line) / SIMS,
                          {"yes": f"Over {hi_line}", "no": f"Under {hi_line}", "settle": {"type": "hiou", "line": hi_line}}))
    markets.append(yes_no("tgt", f"Title game total points: over/under {line}",
                          "Both finalists' week 17 scores added together.", p_over,
                          {"yes": f"Over {line}", "no": f"Under {line}", "settle": {"type": "tgt", "line": line}}))
    markets.append(yes_no("mvpqb", "Is the Playoff MVP a quarterback?",
                          "Settles with the Playoff MVP market. If the top spot is tied, Yes wins if any of the tied "
                          "players is a QB.", mvp_qb / SIMS, {"settle": {"type": "mvpqb"}}))

    book = {
        "season": season,
        "lock": lock.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lockNote": f"{events[0]['name']}, week {weeks[1]} kickoff",
        "bankroll": BANKROLL, "minStake": MIN_STAKE, "prize": PRIZE,
        "weeks": weeks, "sims": SIMS, "seed": SEED,
        "set": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "teams": teams,
        "markets": markets,
    }
    problems = check_no_arb(book)
    if problems:
        sys.exit("Refusing to save, free profit possible:\n  " + "\n  ".join(problems))
    book["edge"] = "none: fair odds rounded toward the book"
    os.makedirs(BOOK_DIR, exist_ok=True)
    with open(MARKETS, "w", encoding="utf-8") as f:
        json.dump(book, f, indent=1)
    if not os.path.exists(BETS):
        with open(BETS, "w", encoding="utf-8") as f:
            json.dump({}, f)
    print(f"Wrote {MARKETS}: {len(markets)} markets, lock {book['lock']}.")
    for m in markets:
        print(f"\n{m['title']}")
        for o in m["options"]:
            print(f"  {o['odds']:+6d}  {o['fair']*100:5.1f}%  {o['label']}")


# ---------------------------------------------------------------- slips (Firebase)

def load_book():
    if not os.path.exists(MARKETS):
        sys.exit("No odds yet: run `python scripts/build_sportsbook.py odds` first.")
    with open(MARKETS, encoding="utf-8") as f:
        book = json.load(f)
    bets = {}
    if os.path.exists(BETS):
        with open(BETS, encoding="utf-8") as f:
            bets = json.load(f)
    return book, bets


def load_firebase():
    """The Firebase web config (public by design: Firestore rules, not this, guard the data), or None."""
    if not os.path.exists(FIREBASE):
        return None
    with open(FIREBASE, encoding="utf-8") as f:
        cfg = json.load(f)
    return cfg if cfg.get("projectId") and cfg.get("apiKey") else None


def _fs_value(v):
    """Decode one Firestore REST value."""
    if "stringValue" in v:
        return v["stringValue"]
    if "integerValue" in v:
        return int(v["integerValue"])
    if "doubleValue" in v:
        return v["doubleValue"]
    if "booleanValue" in v:
        return v["booleanValue"]
    if "timestampValue" in v:
        return v["timestampValue"]
    if "arrayValue" in v:
        return [_fs_value(x) for x in v["arrayValue"].get("values", [])]
    if "mapValue" in v:
        return {k: _fs_value(x) for k, x in v["mapValue"].get("fields", {}).items()}
    return None


SLIP_ID = re.compile(r"^(\d+)_[A-Z2-9]{12}$")


def _ts(at):
    """Firestore timestamp string -> datetime (fraction digits vary), for picking a team's newest slip."""
    if not at:
        return datetime.min.replace(tzinfo=timezone.utc)
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z$", at)
    if not m:
        return datetime.min.replace(tzinfo=timezone.utc)
    base = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    return base.replace(microsecond=int((m.group(2) or "0")[:6].ljust(6, "0")))


def fetch_slips(cfg):
    """Every team's slip, read anonymously through Firestore's REST API (the rules only allow this after lock).

    Slips are saved as slips/{teamId}_{secret code}, so nobody can look one up before lock. A manager who bets
    from a second device without their code makes a second slip; the newest one for a team is the one that counts.
    Returns {teamId: {at, bets}}.
    """
    url = (f"https://firestore.googleapis.com/v1/projects/{cfg['projectId']}/databases/(default)/documents/slips"
           f"?pageSize=300&key={cfg['apiKey']}")
    out, page = {}, None
    while True:
        res = common._get(url + (f"&pageToken={page}" if page else ""))
        for d in res.get("documents", []):
            m = SLIP_ID.match(d["name"].rsplit("/", 1)[1])
            if not m:
                continue  # old-style test slips from before codes existed
            fields = {k: _fs_value(v) for k, v in d.get("fields", {}).items()}
            team, at = m.group(1), fields.get("at")
            if team not in out or _ts(at) > _ts(out[team]["at"]):
                out[team] = {"at": at, "bets": fields.get("bets") or []}
        page = res.get("nextPageToken")
        if not page:
            return out


def cmd_rules(args):
    """Write firestore.rules with this book's lock time and team ids baked in."""
    book, _ = load_book()
    lock = datetime.strptime(book["lock"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    lock_ms = int(lock.timestamp() * 1000)
    ids = ", ".join(f"'{t['id']}'" for t in book["teams"])
    rules = RULES.replace("__LOCK_MS__", str(lock_ms)).replace("__LOCK_ISO__", book["lock"]).replace("__TEAM_IDS__", ids)
    with open(RULES_OUT, "w", encoding="utf-8") as f:
        f.write(rules)
    print(f"Wrote {RULES_OUT}: lock {book['lock']}, {len(book['teams'])} teams. Paste it into Firebase console > "
          "Firestore Database > Rules, then Publish.")


RULES = """rules_version = '2';
// Bryan Bucks Sportsbook: generated by `python scripts/build_sportsbook.py rules`. Don't edit by hand.
// No sign-in (league trusts itself); the one thing enforced is the lock: __LOCK_ISO__.
// Google checks these rules on its servers, so nobody can save bets after that, Bryan included.
service cloud.firestore {
  match /databases/{database}/documents {
    function beforeLock() { return request.time < timestamp.value(__LOCK_MS__); }
    function isTeam(rid) { return rid in [__TEAM_IDS__]; }
    // A slip's id is "{teamId}_{12-character secret code}". Only the device that made the code
    // (or someone it's shared with) knows it, and listing is closed until lock, so slips stay private.
    function isSlip(rid) { return rid.matches('[0-9]+_[A-Z2-9]{12}') && isTeam(rid.split('_')[0]); }

    // slips/{teamId}_{code}: the bets. Loadable only by its exact id; the whole list
    // (everyone's bets) opens up only at lock. No writes at all from lock on.
    match /slips/{rid} {
      allow get: if isSlip(rid);
      allow list: if !beforeLock();
      allow create, update: if beforeLock() && isSlip(rid)
        && request.resource.data.keys().hasOnly(['bets', 'at'])
        && request.resource.data.bets is list && request.resource.data.bets.size() <= 60
        && request.resource.data.at == request.time;
      allow delete: if false;
    }

    // saved/{teamId}: when each team last saved and how many bets that slip has (n), so the leaderboard
    // can show who has bets in before lock without revealing them. n = 0 means they cancelled everything.
    match /saved/{rid} {
      allow read: if true;
      allow create, update: if beforeLock() && isTeam(rid)
        && request.resource.data.keys().hasOnly(['at', 'n'])
        && request.resource.data.at == request.time
        && (!('n' in request.resource.data)
            || (request.resource.data.n is int && request.resource.data.n >= 0 && request.resource.data.n <= 60));
      allow delete: if false;
    }
  }
}
"""


# ---------------------------------------------------------------- settlement

def consolation_by_points(lb, weeks, final):
    """(teams still unbeaten, winner or None) when the HIGHER score wins each losers-bracket game.

    Sleeper advances the lower score as "w", so the high scorers move along the "l" links: round 1, then the
    games fed by two "l"s, then the one fed by those (its 7th place game). Only final weeks count. A tied
    game knocks nobody out and leaves the market open.
    """
    path = {g["m"]: g for g in lb if g["r"] == 1}
    for rnd in (2, 3):
        path.update({g["m"]: g for g in lb if g["r"] == rnd and all(
            (g.get(k) or {}).get("l") in path for k in ("t1_from", "t2_from"))})
    alive = {t for g in path.values() if g["r"] == 1 for t in (g["t1"], g["t2"])}
    champ = None
    for g in sorted(path.values(), key=lambda g: g["r"]):
        week = weeks[g["r"]]
        if not final.get(week) or not g.get("t1") or not g.get("t2"):
            continue
        pts = {x["roster_id"]: x.get("points") or 0.0 for x in common.get_matchups(LEAGUE_ID, week)}
        p1, p2 = pts.get(g["t1"], 0.0), pts.get(g["t2"], 0.0)
        if p1 == p2:
            continue
        alive.discard(g["t2"] if p1 > p2 else g["t1"])
        if g["r"] == 3:
            champ = g["t1"] if p1 > p2 else g["t2"]
    return alive, champ


def settle(book):
    """Per market: {status, note, options: {oid: share-won (0..1) or None while pending}}."""
    season = book["season"]
    weeks = {int(k): v for k, v in book["weeks"].items()}
    league = common.get_league(LEAGUE_ID)
    scoring = league["scoring_settings"]
    wb, lb = get_brackets()
    brackets = {"W": wb, "L": lb}
    _, positions = player_positions()
    final = {w: week_is_final(season, w) for w in range(weeks[1], weeks[3] + 1)}
    tname = {t["id"]: t["name"] for t in book["teams"]}

    # Bracket-game scores per week, only once that week is final and its games are set.
    game_scores, weeks_counted = [], 0
    for rnd, w in weeks.items():
        games = [g for b in (wb, lb) for g in b if g["r"] == rnd]
        if not final.get(w) or any(not g.get("t1") or not g.get("t2") for g in games):
            continue
        pts = {m["roster_id"]: m.get("points") or 0.0 for m in common.get_matchups(LEAGUE_ID, w)}
        weeks_counted += 1
        for g in games:
            for t in (g["t1"], g["t2"]):
                game_scores.append((round(pts.get(t, 0.0), 2), t, w))
    all_weeks_in = weeks_counted == 3

    player_totals = {}
    needed = set()
    for m in book["markets"]:
        if m["settle"]["type"] == "players":
            a, b = m["settle"]["weeks"]
            needed.update(range(a, b + 1))
    if final.get(weeks[3]):  # settle player markets only once the last week is in
        for w in sorted(needed):
            for pid, p in scored_stats(season, w, scoring).items():
                if pos_of(pid, positions) in PLAYER_POS:
                    player_totals.setdefault(pid, {})[w] = p

    def top_players(a, b):
        tot = {pid: sum(v for w, v in d.items() if a <= w <= b) for pid, d in player_totals.items()}
        best = max(tot.values())
        return [p for p, v in tot.items() if abs(v - best) < 1e-6], best

    def shares(market, winners):
        """Dead-heat split across a list of winning ids; unlisted winners go to FIELD."""
        ids = {o["id"] for o in market["options"]}
        out = {o["id"]: 0.0 for o in market["options"]}
        for w in winners:
            key = w if w in ids else "FIELD"
            out[key] += 1 / len(winners)
        return out

    results = {}
    mvp_winners = None
    for m in book["markets"]:
        st = m["settle"]
        r = {"status": "open", "note": "", "options": {o["id"]: None for o in m["options"]}}
        t = st["type"]
        if t == "bracket":
            br = brackets[st["bracket"]]
            g = next(x for x in br if x["m"] == st["m"])
            if st["bracket"] == "L":
                # Sleeper runs this league's losers bracket as a toilet bowl: its "w" is the LOWER score,
                # the team that advances toward last place. The bets were sold and priced as the higher
                # score winning, so never read "w" here; settle head-to-heads on points.
                week = weeks[g["r"]]
                if m["kind"] == "h2h" and final.get(week):
                    pts = {x["roster_id"]: x.get("points") or 0.0 for x in common.get_matchups(LEAGUE_ID, week)}
                    p1, p2 = pts.get(g["t1"], 0.0), pts.get(g["t2"], 0.0)
                    if p1 != p2:
                        win = g["t1"] if p1 > p2 else g["t2"]
                        r["status"] = "settled"
                        r["note"] = f"Winner: {tname[win]}, {max(p1, p2):.2f} to {min(p1, p2):.2f}"
                        r["options"] = {o["id"]: 1.0 if o["team"] == win else 0.0 for o in m["options"]}
                elif m["kind"] == "team":
                    # Commissioner's ruling (2026-12-23): higher scores win, as the odds were simulated.
                    alive, champ = consolation_by_points(lb, weeks, final)
                    for o in m["options"]:
                        if o["team"] not in alive:
                            r["options"][o["id"]] = 0.0
                    if champ:
                        r["status"] = "settled"
                        r["note"] = f"Winner: {tname[champ]}"
                        r["options"] = {o["id"]: 1.0 if o["team"] == champ else 0.0 for o in m["options"]}
            elif g.get("w"):
                r["status"] = "settled"
                r["note"] = f"Winner: {tname.get(g['w'], g['w'])}"
                for o in m["options"]:
                    r["options"][o["id"]] = 1.0 if o["team"] == g["w"] else 0.0
            else:
                # A team is out once it loses any game on the path to this final.
                path_losers = {x["l"] for x in br if x.get("l") and x.get("p") in (None, 1)}
                if st["m"] != next(x["m"] for x in br if x.get("p") == 1):
                    path_losers = set()
                for o in m["options"]:
                    if o["team"] in path_losers:
                        r["options"][o["id"]] = 0.0
        elif t == "high":
            if game_scores:
                best = max(s for s, _, _ in game_scores)
                leaders = [(tm, w) for s, tm, w in game_scores if s == best]
                r["note"] = ("Winner" if all_weeks_in else "Leader") + f": {tname[leaders[0][0]]} {best:.2f} (week {leaders[0][1]})"
                if all_weeks_in:
                    r["status"] = "settled"
                    r["options"] = shares(m, [str(tm) for tm, _ in leaders])
        elif t == "hiou":
            hit = [(s, tm, w) for s, tm, w in game_scores if s > st["line"]]
            if hit:
                s, tm, w = hit[0]
                r.update(status="settled", note=f"Over: {tname[tm]} scored {s:.2f} in week {w}",
                         options={"Y": 1.0, "N": 0.0})
            elif all_weeks_in:
                best = max(s for s, _, _ in game_scores)
                r.update(status="settled", note=f"Under: top score was {best:.2f}", options={"Y": 0.0, "N": 1.0})
        elif t == "tgt":
            g = next(x for x in wb if x.get("p") == 1)
            if g.get("w") and final.get(weeks[3]):
                pts = {mm["roster_id"]: mm.get("points") or 0.0 for mm in common.get_matchups(LEAGUE_ID, weeks[3])}
                tot = round(pts.get(g["t1"], 0) + pts.get(g["t2"], 0), 2)
                over = tot > st["line"]
                r.update(status="settled", note=f"Title game total {tot:.2f}",
                         options={"Y": 1.0 if over else 0.0, "N": 0.0 if over else 1.0})
        elif t == "players" and player_totals:
            a, b = st["weeks"]
            winners, best = top_players(a, b)
            labels = common.load_players_cache()
            r["status"] = "settled"
            r["note"] = "Winner: " + ", ".join(labels.get(p, p) for p in winners) + f", {best:.2f} pts"
            r["options"] = shares(m, winners)
            if m["id"] == "mvp":
                mvp_winners = winners
        results[m["id"]] = r
    if "mvpqb" in results and mvp_winners:
        yes = any(pos_of(p, positions) == "QB" for p in mvp_winners)
        results["mvpqb"].update(status="settled", note="Yes" if yes else "No",
                                options={"Y": 1.0 if yes else 0.0, "N": 0.0 if yes else 1.0})
    return results


def team_avatars():
    """roster id -> the manager's Sleeper avatar URL (public CDN), for the page. Empty if Sleeper is unreachable."""
    try:
        users = {u["user_id"]: u for u in common.get_users(LEAGUE_ID)}
        out = {}
        for r in common.get_rosters(LEAGUE_ID):
            u = users.get(r.get("owner_id")) or {}
            url = (u.get("metadata") or {}).get("avatar") or (
                f"https://sleepercdn.com/avatars/thumbs/{u['avatar']}" if u.get("avatar") else None)
            if url and url.startswith("https://sleepercdn.com/"):
                out[str(r["roster_id"])] = url
        return out
    except Exception as e:
        print(f"Couldn't fetch avatars ({e}); the page falls back to initials.")
        return {}


def freeze_results(results, path=None):
    """Keep each market's result exactly as it was the first time it settled.

    The rules say stat corrections after a market settles don't change it, and the build keeps running
    every game window long after the playoffs, so a settled result is saved to results.json and never
    recalculated. To re-settle a market on purpose (say Sleeper had bad data), delete its entry from that
    file and rebuild.
    """
    path = path or RESULTS
    frozen = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            frozen = json.load(f)
    out = dict(results)
    for mid, r in frozen.items():
        if mid in out and r.get("status") == "settled":
            out[mid] = r
    settled = {mid: r for mid, r in out.items() if r.get("status") == "settled"}
    if settled != frozen:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(settled, f, indent=1, sort_keys=True)
    return out


def cmd_build(args):
    book, archived = load_book()
    cfg = load_firebase()
    now = datetime.now(timezone.utc)
    lock = datetime.strptime(book["lock"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    locked = now >= lock
    results = freeze_results(settle(book)) if locked else {}

    # After lock, keep a copy of every slip in the repo, so the record survives even without Firebase.
    slips = archived
    if locked and cfg:
        try:
            slips = fetch_slips(cfg)
            with open(BETS, "w", encoding="utf-8") as f:
                json.dump(slips, f, indent=1, sort_keys=True)
        except Exception as e:
            print(f"Couldn't read slips from Firebase ({e}); using the archived copy.")

    data = {
        "book": book,
        "avatars": team_avatars(),
        "firebase": cfg,
        "locked": locked,
        "results": results,
        "slips": slips if locked else {},
        "built": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "allSettled": locked and all(r["status"] == "settled" for r in results.values()),
    }
    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read()
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = html.replace("/*__BB_DATA__*/null", blob)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(html)
    settled = sum(1 for r in results.values() if r["status"] == "settled")
    print(f"Wrote {OUT}: " + (f"{len(slips)} slips, {settled}/{len(book['markets'])} markets settled."
                              if locked else "before lock, slips stay in Firebase.")
          + ("" if cfg else " (No Firebase config yet: saving is off.)"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd")
    o = sub.add_parser("odds", help="set the fixed odds (once, before lock)")
    o.add_argument("--force", action="store_true")
    sub.add_parser("rules", help="write firestore.rules for the Firebase console")
    sub.add_parser("reprice", help="re-price the book at fair odds from its stored chances (before lock)")
    sub.add_parser("build", help="settle and rebuild the page (the default)")
    args = ap.parse_args()
    {"odds": cmd_odds, "rules": cmd_rules, "reprice": cmd_reprice}.get(args.cmd, cmd_build)(args)


if __name__ == "__main__":
    main()
