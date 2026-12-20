# EFL Championship — FPL H2H Analysis

Lightweight single-file HTML analysis for FPL Head-to-Head League `263830` (manager `2963978` highlighted).

## Usage

- Open `index.html` directly in any browser (no server, no database, works offline).
- Refresh data after a gameweek:

```bash
python3 fetch_data.py
```

This pulls fresh league standings, H2H match results, and manager histories from the public FPL API, writes `data/league_263830.json`, `data/league_263830_matches.csv`, and `data/league_263830_summary.csv`, and embeds the updated dataset into `index.html`.
