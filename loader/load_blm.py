"""Add Bureau of Land Management (BLM) campgrounds and campsites nationwide.

Source: BLM National Recreation Sites public layer, no key needed.
Only sites that are NOT already within 300 m of a camping stop we have (from OpenStreetMap,
Recreation.gov or the Forest Service) are added, as source = 'blm'. BLM sites that sit
within 300 m of each other (e.g. numbered sites in one area) are added once.

Usage:  python loader/load_blm.py
Needs:  DB_PASSWORD (or DATABASE_URL) like load_state.py.
"""
import json
import sys
import time
import urllib.parse
import urllib.request

from load_state import connect

# BLM is moving its national services from /arcgis/ to /natl/ (see blm.gov/services/geospatial);
# try the new address first and fall back to the old one.
SERVICES = (
    "https://gis.blm.gov/natl/rest/services/recreation/BLM_Natl_Recreation/MapServer/3/query",
    "https://gis.blm.gov/arcgis/rest/services/recreation/BLM_Natl_Recreation/MapServer/3/query",
)
WHERE = "FET_TYPE IN (3, 10) OR FET_SUBTYPE = 'Campsite - Undeveloped'"
FIELDS = ["GLOBALID", "FET_NAME", "FET_TYPE", "FET_SUBTYPE", "LAT", "LONG", "UNIT_NAME",
          "ADMIN_ST", "WEB_LINK", "DESCRIPTION"]
MATCH_METERS = 300
PAGE = 1000


_service_ok = []


def query(params):
    params = dict(params, f="json")
    services = _service_ok or list(SERVICES)
    last = None
    for service in services:
        try:
            data = _query_one(service, params)
            if not _service_ok:
                _service_ok.append(service)
                print(f"using {service}", flush=True)
            return data
        except OSError as e:
            last = e
            print(f"{service} failed ({e}); trying the next address", flush=True)
    raise last


def _query_one(service, params):
    req = urllib.request.Request(service, data=urllib.parse.urlencode(params).encode(),
                                 headers={"User-Agent": "RoadsideNights-loader/1.0"})
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = json.load(r)
            if "error" in data:
                raise OSError(str(data["error"]))
            return data
        except OSError as e:
            if attempt == 3:
                raise
            print(f"request failed ({e}); retrying", flush=True)
            time.sleep(20 * attempt)


def fetch_all():
    """Standard ArcGIS approach: get every matching OBJECTID, then fetch them in chunks."""
    rows = []
    ids = query({"where": WHERE, "returnIdsOnly": "true"}).get("objectIds") or []
    print(f"BLM camping-related sites: {len(ids)}", flush=True)
    for i in range(0, len(ids), 250):
        data = query({"objectIds": ",".join(map(str, ids[i:i + 250])),
                      "outFields": "*", "returnGeometry": "false"})
        rows.extend({k.upper(): v for k, v in (f.get("attributes") or {}).items()}
                    for f in (data.get("features") or []))
        time.sleep(0.5)
    print(f"fetched {len(rows)} sites", flush=True)
    return rows


def clean(text, limit=500):
    text = (text or "").strip()
    return text[:limit] or None


def stop_type_for(a):
    sub = (a.get("FET_SUBTYPE") or "").lower()
    if "cabin" in sub:
        return None
    if a.get("FET_TYPE") == 10 or sub == "campground" or "developed" in sub and "undeveloped" not in sub:
        return "campground"
    if "primitive" in sub or "undeveloped" in sub:
        return "dispersed_camping"
    return None


def to_stop(a):
    stop_type = stop_type_for(a)
    try:
        lat, lon = float(a.get("LAT")), float(a.get("LONG"))
    except (TypeError, ValueError):
        return None
    if not stop_type or not lat or not lon or not (-180 <= lon <= -60 and 15 <= lat <= 72):
        return None
    info = {
        "name": a.get("FET_NAME"), "type": a.get("FET_SUBTYPE"), "unit": a.get("UNIT_NAME"),
        "admin_state": a.get("ADMIN_ST"), "url": a.get("WEB_LINK"),
        "description": clean(a.get("DESCRIPTION")), "source": "Bureau of Land Management",
    }
    gid = (a.get("GLOBALID") or "").strip("{}") or "%s,%s" % (round(lat, 5), round(lon, 5))
    return ("blm:%s" % gid, a.get("FET_NAME"), stop_type, lat, lon, json.dumps(info))


def main():
    sites = fetch_all()
    if not sites:
        sys.exit("The BLM service returned no sites; nothing changed.")
    stops = {}
    for s in filter(None, map(to_stop, sites)):
        # one stop per BLM site id
        if s[0] not in stops or s[2] == "campground":
            stops[s[0]] = s
    print(f"{len(sites)} BLM sites, {len(stops)} usable camping sites", flush=True)
    if not stops:
        sys.exit("No usable sites after reading the data; nothing changed. First record: %r"
                 % (sites[0] if sites else None))
    with connect() as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("insert into public.load_runs (state, message) values ('US', 'blm') "
                    "returning id, started_at")
        run_id, started = cur.fetchone()
        cur.execute("""create temp table blm_in (id text, name text, stop_type text,
                       lat float8, lon float8, info jsonb) on commit drop""")
        with cur.copy("copy blm_in (id, name, stop_type, lat, lon, info) from stdin") as cp:
            for row in stops.values():
                cp.write_row(row)
        cur.execute("alter table blm_in add column g extensions.geography")
        cur.execute("""update blm_in set g = extensions.st_setsrid(
                           extensions.st_makepoint(lon, lat), 4326)::extensions.geography""")
        # Skip anything already covered by a map, Recreation.gov or Forest Service camping stop.
        cur.execute("""
            create temp table blm_new on commit drop as
            select u.* from blm_in u
            where not exists (
                select 1 from public.stops s
                where s.source in ('osm', 'ridb', 'usfs')
                  and s.stop_type in ('campground', 'dispersed_camping')
                  and extensions.st_dwithin(s.geom, u.g, %(m)s))
        """, {"m": MATCH_METERS})
        # Many BLM points are individual numbered sites in one area: keep one per 300 m.
        cur.execute("""delete from blm_new a using blm_new b
                       where a.id > b.id and extensions.st_dwithin(a.g, b.g, %(m)s)""",
                    {"m": MATCH_METERS})
        cur.execute("select count(*) from blm_in")
        total = cur.fetchone()[0]
        # State = the state of the nearest stop we already have (good enough away from borders).
        cur.execute("""
            insert into public.stops (id, name, stop_type, state, lat, lon, geom, tags, source, last_seen)
            select n.id, n.name, n.stop_type,
                   (select s.state from public.stops s where s.source in ('osm', 'ridb', 'usfs')
                    order by s.geom operator(extensions.<->) n.g limit 1),
                   n.lat, n.lon, n.g, jsonb_build_object('blm', n.info), 'blm', now()
            from blm_new n
            on conflict (id) do update set
              name = excluded.name, stop_type = excluded.stop_type, lat = excluded.lat,
              lon = excluded.lon, geom = excluded.geom, tags = excluded.tags,
              last_seen = excluded.last_seen
        """)
        added = cur.rowcount
        cur.execute("select count(*) from public.stops where source = 'blm' and last_seen < %s",
                    (started,))
        stale = cur.fetchone()[0]
        if stale and added >= stale * 2:
            cur.execute("delete from public.stops where source = 'blm' and last_seen < %s",
                        (started,))
        msg = f"blm: {total} camping sites, {added} added (rest already present or clustered)"
        cur.execute("""update public.load_runs set finished_at = now(), rows_loaded = %s,
                       status = 'ok', message = %s where id = %s""", (added, msg, run_id))
        print(msg, flush=True)
        cur.execute("""select state, count(*) from public.stops where source = 'blm'
                       group by state order by 2 desc limit 15""")
        for row in cur.fetchall():
            print(*row, sep="\t")


if __name__ == "__main__":
    sys.exit(main())
