"""
Builds docs/playoffs.html, "Playoff Picture": the current standings plus every
remaining regular-season matchup. The page lets people pick winners and
recomputes, in the browser:

  - exact clinched / eliminated status, by enumerating every win/loss outcome
    of the still-open games (points-for tiebreaks treated as "could go either
    way", so a clinch shown on the page is a real clinch), and
  - playoff / bye odds, from a Monte Carlo sim that draws each team's weekly
    score from its own season scoring (shrunk toward the league average), so
    points-for tiebreaks get resolved the way they really would.

Run this by hand (not part of the polling workflow), ideally after each week
goes final so finished games lock in:

    python scripts/build_playoffs.py                                  # docs/playoffs.html
    python scripts/build_playoffs.py --out docs/playoffs-week14.html  # a separate page

A week counts as final once ESPN reports all its NFL games final, even before
Sleeper processes it into its own standings (that can lag a day or two).

Seeding follows the league's Sleeper settings: playoff_teams spots, wins
first (a tie counts as half a win), then total points for. No divisions.
The byes are the top 2 seeds when playoff_teams is 6 (Sleeper's bracket).
Everything is baked into one JSON blob in the HTML (no runtime API calls),
same as the other extras.
"""

import argparse
import json
import os
import statistics
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402
from build_redraft import LEAGUE_ID, week_is_final  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "scripts", "playoffs_template.html")
OUT = os.path.join(ROOT, "docs", "playoffs.html")

SHRINK_WEEKS = 4  # weight of the league average in each team's expected score, in weeks of data
BYES_FOR = {6: 2, 4: 0, 8: 0, 10: 6, 12: 4}  # Sleeper bracket byes by playoff field size


def pairs_for(matchups):
    """[(roster_a, pts_a, roster_b, pts_b)] for one week's matchups."""
    by_id = {}
    for m in matchups:
        if m.get("matchup_id") is not None:
            by_id.setdefault(m["matchup_id"], []).append(m)
    out = []
    for ms in by_id.values():
        if len(ms) == 2:
            a, b = sorted(ms, key=lambda m: m["roster_id"])
            out.append((a["roster_id"], round(a.get("points") or 0.0, 2),
                        b["roster_id"], round(b.get("points") or 0.0, 2)))
    return sorted(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUT, help="page to write (default: docs/playoffs.html)")
    args = ap.parse_args()

    state = common.get_state()
    season = str(state["season"])
    current = int(state.get("display_week") or state["week"])

    league = common.get_league(LEAGUE_ID)
    s = league["settings"]
    if s.get("divisions"):
        sys.exit("This league now has divisions; the page doesn't model division winners yet.")
    spots = int(s["playoff_teams"])
    byes = BYES_FOR.get(spots, 0)
    last_reg = int(s["playoff_week_start"]) - 1
    names = common.team_names(LEAGUE_ID)
    rosters = common.get_rosters(LEAGUE_ID)

    current_final = week_is_final(season, current)
    teams = {r["roster_id"]: {"id": r["roster_id"], "name": names[str(r["roster_id"])],
                              "w": 0, "l": 0, "t": 0, "pf": 0.0, "scores": []} for r in rosters}
    scored = int(s.get("last_scored_leg") or 0)
    sleeper_scored = {}  # roster -> [w, l, t, pf] through Sleeper's last scored week, for the cross-check
    games, results = [], {}
    for week in range(int(s.get("start_week") or 1), last_reg + 1):
        final = week < current or (week == current and current_final)
        live = week == current and not current_final
        for a, pa, b, pb in pairs_for(common.get_matchups(LEAGUE_ID, week)):
            if final:
                results.setdefault(week, []).append({"a": a, "b": b, "pa": pa, "pb": pb})
                for rid, mine, theirs in ((a, pa, pb), (b, pb, pa)):
                    t = teams[rid]
                    t["pf"] += mine
                    t["scores"].append(mine)
                    t["w" if mine > theirs else "l" if mine < theirs else "t"] += 1
                    if week <= scored:
                        c = sleeper_scored.setdefault(rid, [0, 0, 0, 0.0])
                        c[0 if mine > theirs else 1 if mine < theirs else 2] += 1
                        c[3] += mine
                continue
            g = {"week": week, "a": a, "b": b}
            if live and (pa or pb):
                g["live"] = [pa, pb]  # shown for context only; the game is still open
            games.append(g)

    # Cross-check our tally against Sleeper's own standings for the weeks it has scored.
    for r in rosters:
        rs, name = r["settings"], teams[r["roster_id"]]["name"]
        w, l, t, pf = sleeper_scored.get(r["roster_id"], [0, 0, 0, 0.0])
        sl_pf = rs["fpts"] + rs.get("fpts_decimal", 0) / 100
        if (rs["wins"], rs["losses"], rs["ties"]) != (w, l, t) or abs(sl_pf - pf) > 0.05:
            sys.exit(f"Standings mismatch for {name} through week {scored}: Sleeper {rs['wins']}-{rs['losses']}-"
                     f"{rs['ties']} {sl_pf:.2f}, computed {w}-{l}-{t} {pf:.2f}")
    final_through = max((len(t["scores"]) for t in teams.values()), default=0)

    all_scores = [x for t in teams.values() for x in t["scores"]]
    league_mu = statistics.fmean(all_scores) if all_scores else 110.0
    # Week-to-week spread around each team's own mean, pooled across the league.
    resid = [x - statistics.fmean(t["scores"]) for t in teams.values() if len(t["scores"]) > 1 for x in t["scores"]]
    sigma = statistics.pstdev(resid) if len(resid) > 1 else 25.0

    out_teams = []
    for t in sorted(teams.values(), key=lambda t: t["id"]):
        n = len(t["scores"])
        mu = (sum(t["scores"]) + SHRINK_WEEKS * league_mu) / (n + SHRINK_WEEKS)
        out_teams.append({"id": t["id"], "name": t["name"], "w": t["w"], "l": t["l"], "t": t["t"],
                          "pf": round(t["pf"], 2), "mu": round(mu, 2)})

    data = {
        "season": season,
        "spots": spots,
        "byes": byes,
        "lastReg": last_reg,
        "playoffStart": last_reg + 1,
        "sigma": round(sigma, 2),
        "teams": out_teams,
        "games": games,
        "finalThrough": final_through,
        # The most recent final week's games, shown as "Week N results".
        "lastResults": results.get(final_through, []),
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }

    with open(TEMPLATE, encoding="utf-8") as f:
        html = f.read()
    blob = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = html.replace("/*__PO_DATA__*/null", blob)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Wrote {args.out}: final through week {final_through}, {len(games)} open games, {spots} spots ({byes} byes), "
          f"league avg {league_mu:.1f}, weekly sd {sigma:.1f}.")


if __name__ == "__main__":
    main()
