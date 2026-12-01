"""
Builds docs/heartbreak.html, "Week N Heartbreak" (Bench Rescue): for each
of the week's close losses (under CLOSE_MARGIN points), the player takes over
the losing lineup with points hidden and picks the bench-for-starter swap that
gains the most. The page computes the answers from the baked lineups/points.

Run this by hand (not part of the polling workflow):

    python scripts/build_heartbreak.py            # latest final week
    python scripts/build_heartbreak.py --week 12  # a specific week

Points are Sleeper's own league-scored matchup numbers, so they match what
the league's scoreboard showed. Everything is baked into one JSON blob in
the HTML (no runtime API calls), same as build_wts.py / build_redraft.py.
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
from build_redraft import LEAGUE_ID, week_is_final  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "scripts", "heartbreak_template.html")
OUT = os.path.join(ROOT, "docs", "heartbreak.html")

CLOSE_MARGIN = 10.0
POS_ORDER = {"QB": 0, "RB": 1, "WR": 2, "TE": 3, "K": 4, "DEF": 5}
LABEL_RE = re.compile(r"^(.*) \(([A-Z]+)\)$")


def label(labels, pid):
    """(name, position) for a Sleeper player id; team DEFs are keyed by team code."""
    m = LABEL_RE.match(labels.get(pid, ""))
    if m:
        return m.group(1), m.group(2)
    if pid and pid.isalpha():
        return f"{pid} D/ST", "DEF"
    return pid or "?", "?"


def lineup_detail(m, slots, labels, teams_of):
    """Starters (in slot order) and bench, each player as {n, p, t, pts}."""
    pts = m.get("players_points") or {}
    starters = m.get("starters") or []

    def card(pid):
        name, pos = label(labels, pid)
        return {"n": name, "p": pos, "t": teams_of.get(pid, pid if pos == "DEF" else ""),
                "pts": round(pts.get(pid) or 0.0, 2)}

    lineup = []
    for slot, s in zip(slots, starters):
        if s and s != "0":
            lineup.append({"slot": slot, **card(s)})
        else:
            lineup.append({"slot": slot, "n": "Empty slot", "p": "", "t": "", "pts": 0.0})
    bench = [card(p) for p in (m.get("players") or []) if p not in starters]
    # Position then name, never points: point order would give the game's answer away.
    bench.sort(key=lambda c: (POS_ORDER.get(c["p"], 9), c["n"]))
    return lineup, bench


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--week", type=int, help="week to use (default: latest final week)")
    args = ap.parse_args()

    state = common.get_state()
    season = str(state["season"])
    current = int(state.get("display_week") or state["week"])
    week = args.week or (current if week_is_final(season, current) else current - 1)

    league = common.get_league(LEAGUE_ID)
    slots = [s for s in league["roster_positions"] if s not in ("BN", "IR", "TAXI")]
    names = common.team_names(LEAGUE_ID)
    labels = common.load_players_cache()
    teams_of = common.load_player_teams()

    ms = common.get_matchups(LEAGUE_ID, week)
    teams, pairs = {}, {}
    for m in ms:
        name = names[str(m["roster_id"])]
        lineup, bench = lineup_detail(m, slots, labels, teams_of)
        pts = round(m.get("points") or 0.0, 2)
        teams[m["roster_id"]] = {"name": name, "pts": pts, "lineup": lineup, "bench": bench}
        if m.get("matchup_id") is not None:
            pairs.setdefault(m["matchup_id"], []).append(m["roster_id"])

    games = []
    for ids in pairs.values():
        if len(ids) != 2:
            continue
        w, l = sorted((teams[i] for i in ids), key=lambda t: -t["pts"])
        if not 0 < w["pts"] - l["pts"] < CLOSE_MARGIN:
            continue
        games.append({"winner": w["name"], "wpts": w["pts"], "loser": l["name"], "lpts": l["pts"],
                      "margin": round(w["pts"] - l["pts"], 2),
                      "lineup": l["lineup"], "bench": l["bench"]})

    data = {
        "season": season,
        "week": week,
        "close": CLOSE_MARGIN,
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "games": sorted(games, key=lambda g: -g["margin"]),  # closest last
    }

    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read()
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = html.replace("/*__HB_DATA__*/null", blob)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Wrote {OUT}: week {week}, {len(games)} losses by under {CLOSE_MARGIN:g}.")


if __name__ == "__main__":
    main()
