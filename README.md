# warcraftlogs_parser

Downloads the top logs for a chosen spec from [Warcraft Logs](https://www.warcraftlogs.com/) (Retail) through the official API v2 and stores them in SQLite. Works with raid bosses and Mythic+ dungeons.

Requires only Python 3, no third-party dependencies.

## Setup

1. Create a client at https://www.warcraftlogs.com/api/clients (leave *Public Client* unchecked).
2. Copy `.env.example` to `.env` and fill in your Client ID and Client Secret. `.env` is ignored by git.

## Usage

```
python wcl.py list
python wcl.py raid --boss "Sszorak" --difficulty mythic --class Warrior --spec Fury
python wcl.py mplus --dungeon "Altar of Fangs" --level 15 --class Mage --spec Fire
```

- `list` shows the current bosses and dungeons.
- `--difficulty`: `lfr`, `normal`, `heroic` or `mythic` (default: `mythic`).
- `--level`: a key level or a range, e.g. `14-16`.
- `--limit`: how many top logs to fetch (default: 100).
- `--db`: database path (default: `wcl.sqlite`). Goes before the command: `python wcl.py --db my.sqlite raid ...`
- Write class and spec names without spaces: `DeathKnight`, `BeastMastery`.

DPS and tank specs are ranked by DPS, healers by HPS. Running the same command again skips fights that are already downloaded. When the API limit is reached, the script waits for it to reset.

## Data

- `rankings`: top players
- `fights`: fight details, damage and healing tables (JSON)
- `events`: events where the player is the source or the target (pet events are not included)
