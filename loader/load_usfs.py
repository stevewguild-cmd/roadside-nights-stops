"""Add Forest Service recreation sites (campgrounds + dispersed camping) nationwide.

Source: USDA Forest Service "Recreation Opportunities" public layer (EDW), no key needed.
Only sites that are NOT already within 300 m of a camping stop we have (from OpenStreetMap
or Recreation.gov) are added, as source = 'usfs'.

Usage:  python loader/load_usfs.py
Needs:  DB_PASSWORD (or DATABASE_URL) like load_state.py.
"""
import json
import sys
import time
import urllib.parse
import urllib.request

from load_state import connect

SERVICE = ("https://apps.fs.usda.gov/arcx/rest/services/EDW/"
           "EDW_RecreationOpportunities_01/MapServer/0/query")
KEEP = {  # Forest Service activity -> our stop type
    "Campground Camping": "campground",
    "RV Camping": "campground",
    "Dispersed Camping": "dispersed_camping",
}
FIELDS = ["RECAREAID", "RECAREANAME", "LATITUDE", "LONGITUDE", "MARKERACTIVITY", "FORESTNAME",
          "RECAREAURL", "FEEDESCRIPTION", "RESERVATION_INFO", "OPEN_SEASON_START",
          "OPEN_SEASON_END", "OPENSTATUS"]
MATCH_METERS = 300
PAGE = 1000


def query(params):
    params = dict(params, f="json")
    req = urllib.request.Request(SERVICE, data=urllib.parse.urlencode(params).encode(),
                                 headers={"User-Agent": "RoadsideNights-loader/1.0"})
    for attempt in range(1, 6):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            if "error" in data:
                raise OSError(str(data["error"]))
            return data
        except OSError as e:
            if attempt == 5:
                raise
            print(f"request failed ({e}); retrying", flush=True)
            time.sleep(20 * attempt)


def fetch_all():
    """Standard ArcGIS approach: get every matching OBJECTID, then fetch them in chunks."""
    rows = []
    for activity in KEEP:
        ids = query({"where": f"MARKERACTIVITY = '{activity}'", "returnIdsOnly": "true"}
                    ).get("objectIds") or []
        print(f"{activity}: {len(ids)} sites", flush=True)
        for i in range(0, len(ids), 250):
            chunk = ids[i:i + 250]
            data = query({"objectIds": ",".join(map(str, chunk)),
                          "outFields": ",".join(FIELDS), "returnGeometry": "false"})
            rows.extend({k.upper(): v for k, v in (f.get("attributes") or {}).items()}
                        for f in (data.get("features") or []))  # server returns lowercase names
            time.sleep(0.5)
    print(f"fetched {len(rows)} sites", flush=True)
    return rows


def clean(text, limit=500):
    text = (text or "").strip()
    return text[:limit] or None


def to_stop(a):
    stop_type = KEEP.get(a.get("MARKERACTIVITY"))
    try:
        lat, lon = float(a.get("LATITUDE")), float(a.get("LONGITUDE"))
    except (TypeError, ValueError):
        return None
    if not stop_type or not lat or not lon or not (-180 <= lon <= -60 and 15 <= lat <= 72):
        return None
    info = {
        "recarea_id": a.get("RECAREAID"), "forest": a.get("FORESTNAME"),
        "activity": a.get("MARKERACTIVITY"), "url": a.get("RECAREAURL"),
        "fee": clean(a.get("FEEDESCRIPTION")), "reservations": clean(a.get("RESERVATION_INFO")),
        "season": " to ".join(x for x in (a.get("OPEN_SEASON_START"), a.get("OPEN_SEASON_END")) if x)
                  or None,
        "status": a.get("OPENSTATUS"), "source": "USDA Forest Service",
    }
    return ("usfs:%s" % a.get("RECAREAID"), a.get("RECAREANAME"), stop_type, lat, lon,
            json.dumps(info))


def main():
    sites = fetch_all()
    if not sites:
        sys.exit("The Forest Service service returned no sites; nothing changed.")
    stops = {}
    for s in filter(None, map(to_stop, sites)):
        # one stop per Forest Service site; prefer "campground" if listed under both
        if s[0] not in stops or s[2] == "campground":
            stops[s[0]] = s
    print(f"{len(sites)} Forest Service sites, {len(stops)} usable camping sites", flush=True)
    if not stops:
        sys.exit("No usable sites after reading the data; nothing changed. First record: %r"
                 % (sites[0] if sites else None))
    with connect() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("insert into public.load_runs (state, message) values ('US', 'usfs') "
                    "returning id, started_at")
        run_id, started = cur.fetchone()
        cur.execute("""create temp table usfs_in (id text, name text, stop_type text,
                       lat float8, lon float8, info jsonb) on commit drop""")
        with cur.copy("copy usfs_in (id, name, stop_type, lat, lon, info) from stdin") as cp:
            for row in stops.values():
                cp.write_row(row)
        cur.execute("alter table usfs_in add column g extensions.geography")
        cur.execute("""update usfs_in set g = extensions.st_setsrid(
                           extensions.st_makepoint(lon, lat), 4326)::extensions.geography""")
        # Skip anything already covered by a map or Recreation.gov camping stop.
        cur.execute("""
            create temp table usfs_new on commit drop as
            select u.* from usfs_in u
            where not exists (
                select 1 from public.stops s
                where s.source in ('osm', 'ridb')
                  and s.stop_type in ('campground', 'dispersed_camping')
                  and extensions.st_dwithin(s.geom, u.g, %(m)s))
        """, {"m": MATCH_METERS})
        cur.execute("select count(*) from usfs_in")
        total = cur.fetchone()[0]
        # State = the state of the nearest stop we already have (good enough away from borders).
        cur.execute("""
            insert into public.stops (id, name, stop_type, state, lat, lon, geom, tags, source, last_seen)
            select n.id, n.name, n.stop_type,
                   (select s.state from public.stops s where s.source <> 'usfs'
                    order by s.geom operator(extensions.<->) n.g limit 1),
                   n.lat, n.lon, n.g, jsonb_build_object('usfs', n.info), 'usfs', now()
            from usfs_new n
            on conflict (id) do update set
              name = excluded.name, stop_type = excluded.stop_type, lat = excluded.lat,
              lon = excluded.lon, geom = excluded.geom, tags = excluded.tags,
              last_seen = excluded.last_seen
        """)
        added = cur.rowcount
        cur.execute("select count(*) from public.stops where source = 'usfs' and last_seen < %s",
                    (started,))
        stale = cur.fetchone()[0]
        if stale and added >= stale * 2:
            cur.execute("delete from public.stops where source = 'usfs' and last_seen < %s",
                        (started,))
        msg = f"usfs: {total} camping sites, {total - added} already present, {added} added"
        cur.execute("""update public.load_runs set finished_at = now(), rows_loaded = %s,
                       status = 'ok', message = %s where id = %s""", (added, msg, run_id))
        print(msg, flush=True)
        cur.execute("""select state, count(*) from public.stops where source = 'usfs'
                       group by state order by 2 desc limit 15""")
        for row in cur.fetchall():
            print(*row, sep="\t")


if __name__ == "__main__":
    sys.exit(main())
