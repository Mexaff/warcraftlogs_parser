"""Warcraft Logs (retail) top-100 parser -> SQLite.

  python wcl.py list
  python wcl.py raid  --boss "Name" --difficulty mythic --class Mage --spec Fire
  python wcl.py mplus --dungeon "Name" --level 15 --class Mage --spec Fire   (--level 15-18 for a range)
"""
import argparse, base64, json, sqlite3, sys, time, urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).parent
API = "https://www.warcraftlogs.com/api/v2/client"
TOKEN_URL = "https://www.warcraftlogs.com/oauth/token"
RAID_DIFFICULTY = {"lfr": 1, "normal": 3, "heroic": 4, "mythic": 5}
MPLUS_DIFFICULTY = 10
HEALERS = {("Paladin", "Holy"), ("Priest", "Holy"), ("Priest", "Discipline"), ("Druid", "Restoration"),
           ("Shaman", "Restoration"), ("Monk", "Mistweaver"), ("Evoker", "Preservation")}
EVENTS_PAGE = 10000


def metric_for(cls, spec):
    return "hps" if (cls, spec) in HEALERS else "dps"


def parse_levels(text):
    lo, _, hi = text.partition("-")
    lo, hi = int(lo), int(hi or lo)
    if lo > hi:
        raise argparse.ArgumentTypeError("level range must be low-high")
    return list(range(lo, hi + 1))


# ---------------- API ----------------

class WCL:
    def __init__(self):
        env = dict(l.split("=", 1) for l in (HERE / ".env").read_text().split() if "=" in l)
        creds = base64.b64encode(f"{env['WCL_CLIENT_ID']}:{env['WCL_CLIENT_SECRET']}".encode()).decode()
        req = urllib.request.Request(TOKEN_URL, data=b"grant_type=client_credentials",
                                     headers={"Authorization": f"Basic {creds}"})
        with urllib.request.urlopen(req, timeout=60) as r:
            self.token = json.load(r)["access_token"]

    def q(self, query, **variables):
        body = json.dumps({"query": query, "variables": variables}).encode()
        for attempt in range(8):
            req = urllib.request.Request(API, data=body, headers={
                "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    out = json.load(r)
                if out.get("errors"):
                    raise RuntimeError(out["errors"])
                return out["data"]
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self.wait_for_points()
                elif e.code >= 500:
                    time.sleep(10 * (attempt + 1))
                else:
                    raise RuntimeError(f"HTTP {e.code}: {e.read()[:500]!r}")
            except (urllib.error.URLError, TimeoutError) as e:
                print(f"  network error {e}, retrying", file=sys.stderr)
                time.sleep(10 * (attempt + 1))
        raise RuntimeError("API keeps failing, giving up")

    def wait_for_points(self):
        try:
            # this query itself costs no points
            rl = self.q("{rateLimitData{pointsResetIn}}")["rateLimitData"]
            wait = rl["pointsResetIn"] + 5
        except RuntimeError:
            wait = 300
        print(f"  rate limit reached, sleeping {wait // 60} min", file=sys.stderr)
        time.sleep(wait)

    def points(self):
        rl = self.q("{rateLimitData{limitPerHour pointsSpentThisHour}}")["rateLimitData"]
        return f"{rl['pointsSpentThisHour']:.0f}/{rl['limitPerHour']} points used this hour"


def current_zones(api):
    data = api.q("""{worldData{expansions{id name zones{id name frozen
        difficulties{id} encounters{id name}}}}}""")
    junk = ("PTR", "Calibration", "Dummy", "Complete Raid")  # test zones, not real content
    for exp in sorted(data["worldData"]["expansions"], key=lambda e: e["id"], reverse=True):
        zones = [z for z in exp["zones"] or [] if not any(j in z["name"] for j in junk)]
        if zones:  # an upcoming expansion may have only test zones
            return [z for z in zones if not z["frozen"]] or zones
    return []


def find_encounter(api, name, mplus):
    zones = [z for z in current_zones(api)
             if (MPLUS_DIFFICULTY in {d["id"] for d in z["difficulties"]}) == mplus]
    # a dungeon can be in several seasons: the newest zone (highest id) wins
    newest = {e["name"]: e for z in sorted(zones, key=lambda z: z["id"]) for e in z["encounters"]}
    hits = [e for e in newest.values() if name.lower() in e["name"].lower()]
    hits = [e for e in hits if e["name"].lower() == name.lower()] or hits
    if len(hits) != 1:
        found = ", ".join(e["name"] for e in hits) or "nothing"
        sys.exit(f"'{name}' matched {found}. Run `python wcl.py list` and use a name from there.")
    return hits[0]


RANKINGS_Q = """query($id:Int!,$cls:String!,$spec:String!,$diff:Int!,$metric:CharacterRankingMetricType!,
    $bracket:Int,$page:Int){worldData{encounter(id:$id){characterRankings(className:$cls,specName:$spec,
    difficulty:$diff,metric:$metric,bracket:$bracket,page:$page)}}}"""


def top_rankings(api, enc_id, cls, spec, diff, limit, brackets=(None,)):
    metric = metric_for(cls, spec)
    rows = []
    for bracket in brackets:
        got, page = 0, 1
        while got < limit:  # each bracket can fill the whole top on its own
            r = api.q(RANKINGS_Q, id=enc_id, cls=cls, spec=spec, diff=diff, metric=metric,
                      bracket=bracket, page=page)["worldData"]["encounter"]["characterRankings"]
            rows += r.get("rankings", [])
            got += len(r.get("rankings", []))
            if not r.get("hasMorePages"):
                break
            page += 1
    rows.sort(key=lambda x: x["amount"], reverse=True)
    return metric, rows[:limit]


FIGHT_Q = """query($code:String!,$fight:Int!){reportData{report(code:$code){
    title startTime owner{name} guild{name server{name region{slug}}} zone{name}
    fights(fightIDs:[$fight]){id encounterID name startTime endTime kill difficulty keystoneLevel size}
    masterData{actors(type:"Player"){id name server subType}}
    damage:table(fightIDs:[$fight],dataType:DamageDone)
    healing:table(fightIDs:[$fight],dataType:Healing)}}}"""

EVENTS_Q = """query($code:String!,$fight:Int!,$start:Float,$end:Float,$filter:String){reportData{
    report(code:$code){events(fightIDs:[$fight],startTime:$start,endTime:$end,filterExpression:$filter,
    limit:%d){data nextPageTimestamp}}}}""" % EVENTS_PAGE


def player_events(api, code, fight, actor):
    """All events where the player is the source or the target."""
    # targetID arg and `target.id` filters are ignored by the API; names work
    name = actor["name"].replace('"', '\\"')
    flt = f'source.name = "{name}" or target.name = "{name}"'
    out, start = [], fight["startTime"]
    while start is not None:
        ev = api.q(EVENTS_Q, code=code, fight=fight["id"], start=start, end=fight["endTime"],
                   filter=flt)["reportData"]["report"]["events"]
        # drop a same-named player from another server in the same raid
        out += [e for e in ev["data"] if actor["id"] in (e.get("sourceID"), e.get("targetID"))]
        start = ev["nextPageTimestamp"]
    return out


# ---------------- DB ----------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS rankings(
    run TEXT, rank INT, mode TEXT, encounter_id INT, encounter TEXT, difficulty INT, key_level INT,
    class TEXT, spec TEXT, metric TEXT, amount REAL, player TEXT, server TEXT,
    report_code TEXT, fight_id INT, data JSON, PRIMARY KEY(run, rank));
CREATE TABLE IF NOT EXISTS fights(
    report_code TEXT, fight_id INT, player TEXT, player_id INT, class TEXT, spec TEXT,
    encounter TEXT, difficulty INT, key_level INT, kill INT, duration_ms INT, guild TEXT,
    report JSON, damage JSON, healing JSON, events_count INT, fetched_at TEXT,
    PRIMARY KEY(report_code, fight_id, player));
CREATE TABLE IF NOT EXISTS events(
    report_code TEXT, fight_id INT, player_id INT, timestamp INT, type TEXT,
    source_id INT, target_id INT, ability_id INT, data JSON);
CREATE INDEX IF NOT EXISTS events_fight ON events(report_code, fight_id, player_id);
"""


def open_db(path):
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def save_fight(db, code, fight_id, player, cls, spec, report, events):
    fight = report["fights"][0]
    actor = report["_actor"]
    with db:  # one transaction: a fight is either fully stored or not at all
        db.execute("DELETE FROM events WHERE report_code=? AND fight_id=? AND player_id=?",
                   (code, fight_id, actor["id"]))
        db.executemany("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", [
            (code, fight_id, actor["id"], e["timestamp"], e.get("type"), e.get("sourceID"),
             e.get("targetID"), e.get("abilityGameID"), json.dumps(e)) for e in events])
        db.execute("INSERT OR REPLACE INTO fights VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))", (
            code, fight_id, player, actor["id"], cls, spec, fight["name"], fight["difficulty"],
            fight.get("keystoneLevel"), int(bool(fight.get("kill"))), fight["endTime"] - fight["startTime"],
            (report.get("guild") or {}).get("name"),
            json.dumps({k: v for k, v in report.items() if k not in ("damage", "healing", "_actor")}),
            json.dumps(report["damage"]), json.dumps(report["healing"]), len(events)))


def find_actor(report, name, server):
    actors = [a for a in report["masterData"]["actors"] if a["name"] == name]
    same_server = [a for a in actors if server and a.get("server") == server]
    return (same_server or actors or [None])[0]


# ---------------- commands ----------------

def cmd_list(api, _):
    for z in current_zones(api):
        kind = "M+" if MPLUS_DIFFICULTY in {d["id"] for d in z["difficulties"]} else "raid"
        print(f"\n[{kind}] {z['name']}")
        for e in z["encounters"]:
            print(f"   {e['name']}")


def cmd_top(api, args):
    mplus = args.cmd == "mplus"
    enc = find_encounter(api, args.dungeon if mplus else args.boss, mplus)
    diff = MPLUS_DIFFICULTY if mplus else RAID_DIFFICULTY[args.difficulty]
    brackets = args.level if mplus else (None,)
    metric, rows = top_rankings(api, enc["id"], args.cls, args.spec, diff, args.limit, brackets)
    if not rows:
        sys.exit("No rankings found (check --class/--spec spelling, e.g. DeathKnight / BeastMastery).")
    level_txt = f"+{args.level[0]}" + (f"-{args.level[-1]}" if len(args.level) > 1 else "") if mplus else ""
    run = f"{args.cmd}|{enc['name']}|{args.difficulty if not mplus else level_txt}|{args.cls}|{args.spec}"
    print(f"{enc['name']} {level_txt or args.difficulty} {args.spec} {args.cls}: top {len(rows)} by {metric}")

    db = open_db(args.db)
    with db:
        db.execute("DELETE FROM rankings WHERE run=?", (run,))
        db.executemany("INSERT INTO rankings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            # bracketData is the key level in M+, item level in raids
            (run, i + 1, args.cmd, enc["id"], enc["name"], diff, r.get("bracketData") if mplus else None,
             args.cls, args.spec,
             metric, r["amount"], r["name"], (r.get("server") or {}).get("name"),
             r["report"]["code"], r["report"]["fightID"], json.dumps(r)) for i, r in enumerate(rows)])

    for i, r in enumerate(rows, 1):
        code, fight_id, name = r["report"]["code"], r["report"]["fightID"], r["name"]
        tag = f"[{i}/{len(rows)}] {name} {r['amount']:.0f} {code}#{fight_id}"
        if db.execute("SELECT 1 FROM fights WHERE report_code=? AND fight_id=? AND player=?",
                      (code, fight_id, name)).fetchone():
            print(f"{tag}: already in DB")
            continue
        try:
            report = api.q(FIGHT_Q, code=code, fight=fight_id)["reportData"]["report"]
        except RuntimeError as e:  # private/deleted reports
            print(f"{tag}: skipped ({str(e)[:120]})")
            continue
        actor = find_actor(report, name, (r.get("server") or {}).get("name"))
        if not report or not report["fights"] or not actor:
            print(f"{tag}: skipped (fight or player not found in report)")
            continue
        report["_actor"] = actor
        report["guild"] = report.get("guild") or r.get("guild")  # personal logs have no report guild
        events = player_events(api, code, report["fights"][0], actor)
        save_fight(db, code, fight_id, name, args.cls, args.spec, report, events)
        print(f"{tag}: {len(events)} events")
    print(f"Done. {api.points()}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=str(HERE / "wcl.sqlite"))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="show current raid bosses and M+ dungeons")
    for name in ("raid", "mplus"):
        s = sub.add_parser(name)
        if name == "raid":
            s.add_argument("--boss", required=True)
            s.add_argument("--difficulty", choices=RAID_DIFFICULTY, default="mythic")
        else:
            s.add_argument("--dungeon", required=True)
            s.add_argument("--level", type=parse_levels, required=True, help="15 or 15-18")
        s.add_argument("--class", dest="cls", required=True, help="e.g. Mage, DeathKnight, DemonHunter")
        s.add_argument("--spec", required=True, help="e.g. Fire, BeastMastery")
        s.add_argument("--limit", type=int, default=100)
    args = p.parse_args(argv)
    api = WCL()
    (cmd_list if args.cmd == "list" else cmd_top)(api, args)


def _selfcheck():
    assert parse_levels("15") == [15] and parse_levels("15-17") == [15, 16, 17]
    assert metric_for("Priest", "Discipline") == "hps" and metric_for("Priest", "Shadow") == "dps"
    rep = {"masterData": {"actors": [{"id": 1, "name": "A", "server": "X"}, {"id": 2, "name": "A", "server": "Y"}]}}
    assert find_actor(rep, "A", "Y")["id"] == 2 and find_actor(rep, "A", None)["id"] == 1
    assert find_actor(rep, "B", "Y") is None

    def zone(id, name, enc_id):
        return {"id": id, "name": name, "frozen": False, "difficulties": [{"id": MPLUS_DIFFICULTY}],
                "encounters": [{"id": enc_id, "name": "Dungeon"}]}

    class FakeAPI:
        def q(self, _):
            return {"worldData": {"expansions": [
                {"id": 2, "zones": [zone(9, "Season 1 (PTR)", 90)]},
                {"id": 1, "zones": [zone(6, "Season 3", 60), zone(5, "Season 2", 50)]}]}}
    assert find_encounter(FakeAPI(), "dung", True)["id"] == 60


if __name__ == "__main__":
    _selfcheck()
    main()
