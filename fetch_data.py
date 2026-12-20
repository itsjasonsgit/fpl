#!/usr/bin/env python3
"""Pull historic FPL H2H league data, player picks, and xG/xA/xGC stats into JSON/CSV and embed into index.html."""

import argparse
import csv
import json
import math
import re
import time
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

LEAGUE_ID = 263830
MANAGER_ID = 2963978
BASE_URL = "https://fantasy.premierleague.com/api"
ROOT_DIR = Path(__file__).resolve().parent
OUT_DIR = ROOT_DIR / "data"
HTML_PATH = ROOT_DIR / "index.html"

GOAL_PTS = {"GKP": 10, "DEF": 6, "MID": 5, "FWD": 4}
CS_PTS = {"GKP": 4, "DEF": 4, "MID": 1, "FWD": 0}


def sample_sd(vals):
    n = len(vals)
    if n < 2:
        return 0.0
    mean = sum(vals) / n
    return math.sqrt(sum((x - mean) ** 2 for x in vals) / (n - 1))


def fetch_json(path: str):
    url = f"{BASE_URL}/{path}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; FPLLeagueAnalysis/1.0)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pull_from_api():
    print("Fetching bootstrap-static events & players...")
    boot = fetch_json("bootstrap-static/")
    events = [
        {
            "id": e["id"],
            "name": e["name"],
            "deadline_time": e["deadline_time"],
            "finished": e["finished"],
            "data_checked": e["data_checked"],
            "is_current": e["is_current"],
            "average_entry_score": e["average_entry_score"],
            "highest_score": e["highest_score"],
        }
        for e in boot["events"]
    ]
    clubs = {t["id"]: t["short_name"] for t in boot["teams"]}
    pos_map = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
    players = {
        str(el["id"]): {
            "name": el["web_name"],
            "team": clubs.get(el["team"], ""),
            "pos": pos_map.get(el["element_type"], ""),
        }
        for el in boot["elements"]
    }

    print(f"Fetching H2H standings for league {LEAGUE_ID}...")
    standings_raw = fetch_json(f"leagues-h2h/{LEAGUE_ID}/standings/")
    league = standings_raw["league"]
    standings = standings_raw["standings"]["results"]
    page = 2
    while standings_raw["standings"].get("has_next"):
        time.sleep(0.2)
        standings_raw = fetch_json(
            f"leagues-h2h/{LEAGUE_ID}/standings/?page_standings={page}"
        )
        standings.extend(standings_raw["standings"]["results"])
        page += 1

    print(f"Found {len(standings)} teams in '{league['name']}'.")

    print("Fetching all H2H matches...")
    matches = []
    page = 1
    while True:
        time.sleep(0.2)
        m_page = fetch_json(f"leagues-h2h-matches/league/{LEAGUE_ID}/?page={page}")
        matches.extend(m_page["results"])
        if not m_page.get("has_next"):
            break
        page += 1
    print(f"Fetched {len(matches)} H2H match records.")

    print("Fetching per-manager season history (chips, hits, bench points)...")
    histories = {}
    for team in standings:
        entry_id = team["entry"]
        time.sleep(0.15)
        h = fetch_json(f"entry/{entry_id}/history/")
        histories[str(entry_id)] = {
            "current": h.get("current", []),
            "chips": h.get("chips", []),
        }

    payload = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "league_id": LEAGUE_ID,
        "highlight_manager_id": MANAGER_ID,
        "league": league,
        "events": events,
        "standings": standings,
        "matches": matches,
        "histories": histories,
    }

    picks_cache = pull_picks(payload, players)
    return payload, picks_cache


def pull_picks(payload: dict, players: dict):
    """Fetch GW live player stats (pts, xG, xA, xGC, CS) + team picks, reusing cached finished GWs."""
    picks_path = OUT_DIR / f"league_{LEAGUE_ID}_picks.json"
    existing = {}
    if picks_path.exists():
        existing = json.loads(picks_path.read_text(encoding="utf-8"))

    live_pts = existing.get("live_pts", {})
    live_stats = existing.get("live_stats", {})
    picks_data = existing.get("picks", {})

    finished_gws = {e["id"] for e in payload["events"] if e["finished"]}
    max_gw = max(
        e["id"] for e in payload["events"] if e["finished"] or e["is_current"]
    )
    entries = [s["entry"] for s in payload["standings"]]

    live_to_fetch = [
        gw
        for gw in range(1, max_gw + 1)
        if str(gw) not in live_stats or gw not in finished_gws
    ]
    if live_to_fetch:
        print(f"Fetching live player stats (xG/xA/xGC/CS) for GWs {live_to_fetch}...")
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(fetch_json, f"event/{gw}/live/"): gw for gw in live_to_fetch}
            for f in as_completed(futs):
                gw = futs[f]
                d = f.result()
                live_pts[str(gw)] = {
                    str(el["id"]): el["stats"]["total_points"] for el in d["elements"]
                }
                live_stats[str(gw)] = {
                    str(el["id"]): {
                        "pts": el["stats"]["total_points"],
                        "min": el["stats"]["minutes"],
                        "g": el["stats"]["goals_scored"],
                        "a": el["stats"]["assists"],
                        "cs": el["stats"]["clean_sheets"],
                        "gc": el["stats"]["goals_conceded"],
                        "xg": float(el["stats"]["expected_goals"]),
                        "xa": float(el["stats"]["expected_assists"]),
                        "xgc": float(el["stats"]["expected_goals_conceded"]),
                    }
                    for el in d["elements"]
                }

    pick_tasks = []
    for e in entries:
        e_key = str(e)
        picks_data.setdefault(e_key, {})
        for gw in range(1, max_gw + 1):
            if str(gw) not in picks_data[e_key] or gw not in finished_gws:
                pick_tasks.append((e, gw))

    if pick_tasks:
        print(f"Fetching picks for {len(pick_tasks)} team-gameweeks...")
        with ThreadPoolExecutor(max_workers=8) as ex:
            futs = {
                ex.submit(fetch_json, f"entry/{e}/event/{gw}/picks/"): (e, gw)
                for e, gw in pick_tasks
            }
            for f in as_completed(futs):
                e, gw = futs[f]
                d = f.result()
                picks_data[str(e)][str(gw)] = {
                    "chip": d.get("active_chip"),
                    "eh_pts": d.get("entry_history", {}).get("points", 0),
                    "picks": [
                        [p["element"], p["multiplier"], p["is_captain"], p["is_vice_captain"]]
                        for p in d.get("picks", [])
                        if p["multiplier"] > 0
                    ],
                }

    return {
        "players": players,
        "live_pts": live_pts,
        "live_stats": live_stats,
        "picks": picks_data,
    }


def build_compact(payload: dict, picks_cache: dict) -> dict:
    max_gw = max(
        e["id"] for e in payload["events"] if e["finished"] or e["is_current"]
    )

    used_player_ids = set()
    used_pairs = set()
    team_gw_picks = {}
    live_stats = picks_cache.get("live_stats", {})
    picks_map = picks_cache.get("picks", {})
    all_players = picks_cache.get("players", {})

    for s in payload["standings"]:
        eid = str(s["entry"])
        gw_out = {}
        for gw in range(1, max_gw + 1):
            rec = picks_map.get(eid, {}).get(str(gw))
            if not rec:
                continue
            tuples = []
            for el_id, mult, _, _ in rec["picks"]:
                pid = str(el_id)
                used_player_ids.add(pid)
                used_pairs.add((str(gw), pid))
                tuples.append([el_id, mult])
            gw_out[str(gw)] = tuples
        team_gw_picks[eid] = gw_out

    # Deduplicated per-GW player stats for only players fielded in this league:
    # [pts, g, xg*100, a, xa*100, cs, xcs*100]
    compact_pstats = {}
    for gw_s, pid in sorted(used_pairs, key=lambda x: (int(x[0]), int(x[1]))):
        st = live_stats.get(gw_s, {}).get(pid)
        if not st:
            continue
        pos = all_players.get(pid, {}).get("pos", "")
        el_cs = st["cs"] if pos != "FWD" else 0
        el_xcs = math.exp(-st["xgc"]) if (pos != "FWD" and st["min"] >= 60) else 0.0
        compact_pstats.setdefault(gw_s, {})[pid] = [
            st["pts"],
            st["g"],
            round(st["xg"] * 100),
            st["a"],
            round(st["xa"] * 100),
            el_cs,
            round(el_xcs * 100),
        ]

    compact_players = {
        pid: [
            all_players[pid]["name"],
            all_players[pid]["team"],
            all_players[pid]["pos"],
        ]
        for pid in sorted(used_player_ids, key=int)
        if pid in all_players
    }

    return {
        "fetched_at": payload["fetched_at"],
        "league_id": payload["league_id"],
        "highlight_manager_id": payload["highlight_manager_id"],
        "league_name": payload["league"]["name"],
        "events": [e for e in payload["events"] if e["id"] <= max_gw],
        "standings": [
            {
                "entry": s["entry"],
                "team": s["entry_name"],
                "manager": s["player_name"],
                "rank": s["rank"],
                "last_rank": s["last_rank"],
                "total": s["total"],
                "played": s["matches_played"],
                "w": s["matches_won"],
                "d": s["matches_drawn"],
                "l": s["matches_lost"],
                "pf": s["points_for"],
            }
            for s in payload["standings"]
        ],
        "matches": [
            {
                "gw": m["event"],
                "e1": m["entry_1_entry"],
                "p1": m["entry_1_points"],
                "w1": m["entry_1_win"],
                "d1": m["entry_1_draw"],
                "l1": m["entry_1_loss"],
                "e2": m["entry_2_entry"],
                "p2": m["entry_2_points"],
                "w2": m["entry_2_win"],
                "d2": m["entry_2_draw"],
                "l2": m["entry_2_loss"],
            }
            for m in payload["matches"]
            if m["event"] <= max_gw
        ],
        "histories": {
            eid: {
                "gws": [
                    {
                        "gw": g["event"],
                        "pts": g["points"],
                        "cost": g["event_transfers_cost"],
                        "bench": g["points_on_bench"],
                        "or": g["overall_rank"],
                    }
                    for g in h["current"]
                    if g["event"] <= max_gw
                ],
                "chips": [{"gw": c["event"], "name": c["name"]} for c in h["chips"]],
            }
            for eid, h in payload["histories"].items()
        },
        "players": compact_players,
        "picks": team_gw_picks,
        "pstats": compact_pstats,
    }


def write_exports(payload: dict, picks_cache: dict):
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    json_path = OUT_DIR / f"league_{LEAGUE_ID}.json"
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Wrote {json_path}")

    picks_path = OUT_DIR / f"league_{LEAGUE_ID}_picks.json"
    picks_path.write_text(json.dumps(picks_cache), encoding="utf-8")
    print(f"Wrote {picks_path}")

    finished_gws = {e["id"] for e in payload["events"] if e["finished"]}
    completed = [m for m in payload["matches"] if m["event"] in finished_gws]

    matches_csv = OUT_DIR / f"league_{LEAGUE_ID}_matches.csv"
    with matches_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "gw",
                "team_1_id",
                "team_1_name",
                "team_1_manager",
                "team_1_points",
                "team_2_id",
                "team_2_name",
                "team_2_manager",
                "team_2_points",
                "team_1_result",
            ]
        )
        for m in completed:
            res = "W" if m["entry_1_win"] else ("D" if m["entry_1_draw"] else "L")
            w.writerow(
                [
                    m["event"],
                    m["entry_1_entry"],
                    m["entry_1_name"],
                    m["entry_1_player_name"],
                    m["entry_1_points"],
                    m["entry_2_entry"],
                    m["entry_2_name"],
                    m["entry_2_player_name"],
                    m["entry_2_points"],
                    res,
                ]
            )
    print(f"Wrote {matches_csv}")

    teams = {}
    for s in payload["standings"]:
        teams[s["entry"]] = {
            "rank": s["rank"],
            "team": s["entry_name"],
            "manager": s["player_name"],
            "pts": s["total"],
            "played": 0,
            "w": 0,
            "d": 0,
            "l": 0,
            "pf": 0,
            "pa": 0,
            "scores_for": [],
            "scores_against": [],
        }

    gw_scores = defaultdict(dict)
    for m in completed:
        gw = m["event"]
        e1, e2 = m["entry_1_entry"], m["entry_2_entry"]
        p1, p2 = m["entry_1_points"], m["entry_2_points"]
        gw_scores[gw][e1] = p1
        gw_scores[gw][e2] = p2
        for me, pf, pa, w_, d_, l_ in [
            (e1, p1, p2, m["entry_1_win"], m["entry_1_draw"], m["entry_1_loss"]),
            (e2, p2, p1, m["entry_2_win"], m["entry_2_draw"], m["entry_2_loss"]),
        ]:
            t = teams[me]
            t["played"] += 1
            t["w"] += w_
            t["d"] += d_
            t["l"] += l_
            t["pf"] += pf
            t["pa"] += pa
            t["scores_for"].append(pf)
            t["scores_against"].append(pa)

    live_stats = picks_cache.get("live_stats", {})
    picks_map = picks_cache.get("picks", {})
    players_meta = picks_cache.get("players", {})

    summary_csv = OUT_DIR / f"league_{LEAGUE_ID}_summary.csv"
    with summary_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "rank",
                "team",
                "manager",
                "pts",
                "played",
                "w",
                "d",
                "l",
                "avg_for",
                "sd_for",
                "low_for",
                "high_for",
                "avg_against",
                "sd_against",
                "low_against",
                "high_against",
                "avg_diff",
                "xpts",
                "luck",
                "hits",
                "avg_bench",
                "goals",
                "xg",
                "assists",
                "xa",
                "clean_sheets",
                "xcs",
                "xpts_delta",
            ]
        )
        for eid, t in sorted(teams.items(), key=lambda kv: kv[1]["rank"]):
            n = max(1, t["played"])
            af = t["pf"] / n
            aa = t["pa"] / n
            sf = sample_sd(t["scores_for"])
            sa = sample_sd(t["scores_against"])
            xpts = 0.0
            for gw, sc_map in gw_scores.items():
                my = sc_map[eid]
                wins = sum(1 for o, p in sc_map.items() if o != eid and my > p)
                draws = sum(1 for o, p in sc_map.items() if o != eid and my == p)
                xpts += (3 * wins + draws) / max(1, len(sc_map) - 1)
            hist_gws = [
                g
                for g in payload["histories"][str(eid)]["current"]
                if g["event"] in finished_gws
            ]
            hits = sum(g["event_transfers_cost"] for g in hist_gws)
            avg_bench = sum(g["points_on_bench"] for g in hist_gws) / max(
                1, len(hist_gws)
            )

            g_tot = xg_tot = a_tot = xa_tot = cs_tot = xcs_tot = xpts_delta = 0.0
            for gw in sorted(finished_gws):
                rec = picks_map.get(str(eid), {}).get(str(gw))
                if not rec:
                    continue
                gw_s = live_stats.get(str(gw), {})
                for el, mult, _, _ in rec["picks"]:
                    pid = str(el)
                    st = gw_s.get(pid)
                    if not st:
                        continue
                    pos = players_meta.get(pid, {}).get("pos", "MID")
                    el_cs = st["cs"] if pos != "FWD" else 0
                    el_xcs = (
                        math.exp(-st["xgc"])
                        if (pos != "FWD" and st["min"] >= 60)
                        else 0.0
                    )
                    g_tot += st["g"]
                    xg_tot += st["xg"]
                    a_tot += st["a"]
                    xa_tot += st["xa"]
                    cs_tot += el_cs
                    xcs_tot += el_xcs
                    xpts_delta += mult * (
                        (st["g"] - st["xg"]) * GOAL_PTS.get(pos, 4)
                        + (st["a"] - st["xa"]) * 3
                        + (el_cs - el_xcs) * CS_PTS.get(pos, 0)
                    )

            w.writerow(
                [
                    t["rank"],
                    t["team"],
                    t["manager"],
                    t["pts"],
                    t["played"],
                    t["w"],
                    t["d"],
                    t["l"],
                    f"{af:.2f}",
                    f"{sf:.2f}",
                    min(t["scores_for"]) if t["scores_for"] else 0,
                    max(t["scores_for"]) if t["scores_for"] else 0,
                    f"{aa:.2f}",
                    f"{sa:.2f}",
                    min(t["scores_against"]) if t["scores_against"] else 0,
                    max(t["scores_against"]) if t["scores_against"] else 0,
                    f"{af - aa:.2f}",
                    f"{xpts:.2f}",
                    f"{t['pts'] - xpts:.2f}",
                    hits,
                    f"{avg_bench:.2f}",
                    int(g_tot),
                    f"{xg_tot:.2f}",
                    int(a_tot),
                    f"{xa_tot:.2f}",
                    int(cs_tot),
                    f"{xcs_tot:.2f}",
                    f"{xpts_delta:.2f}",
                ]
            )
    print(f"Wrote {summary_csv}")

    compact = build_compact(payload, picks_cache)
    compact_json = json.dumps(
        compact, ensure_ascii=False, separators=(",", ":")
    ).replace("</", "<\\/")
    if HTML_PATH.exists():
        html = HTML_PATH.read_text(encoding="utf-8")
        pattern = r"<!-- FPL_DATA_START -->.*?<!-- FPL_DATA_END -->"
        replacement = (
            "<!-- FPL_DATA_START -->\n"
            f'  <script id="fpl-data" type="application/json">{compact_json}</script>\n'
            "  <!-- FPL_DATA_END -->"
        )
        new_html, count = re.subn(pattern, lambda _: replacement, html, flags=re.S)
        if count != 1:
            raise RuntimeError("Could not locate FPL_DATA markers in index.html")
        HTML_PATH.write_text(new_html, encoding="utf-8")
        print(f"Embedded compact JSON into {HTML_PATH} ({len(compact_json)} bytes)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--from-cache",
        action="store_true",
        help="Reuse existing data/league_<id>.json & picks cache without calling FPL API",
    )
    args = parser.parse_args()

    cache_path = OUT_DIR / f"league_{LEAGUE_ID}.json"
    picks_path = OUT_DIR / f"league_{LEAGUE_ID}_picks.json"
    if args.from_cache and cache_path.exists() and picks_path.exists():
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        picks_cache = json.loads(picks_path.read_text(encoding="utf-8"))
        print(f"Loaded cached payload & picks from {OUT_DIR}")
    else:
        payload, picks_cache = pull_from_api()

    write_exports(payload, picks_cache)


if __name__ == "__main__":
    main()
