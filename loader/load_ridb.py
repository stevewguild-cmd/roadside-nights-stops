"""Load federal campgrounds from Recreation.gov (RIDB) into the stops table.

Usage:  python loader/load_ridb.py AZ NM UT      (two-letter states, or: all)
Needs:  env RIDB_API_KEY, plus DB_PASSWORD (or DATABASE_URL) like load_state.py.

A Recreation.gov campground that matches an OpenStreetMap campground within 300 m is
attached to that stop (tags.ridb) instead of being added twice. Unmatched ones are added
as their own stops with source = 'ridb'. Data Source: Recreation.gov.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

from load_state import STATES, connect

API = "https://ridb.recreation.gov/api/v1/facilities"
CAMP_TYPES = {"campground"}
MATCH_METERS = 300


def fetch_state(code, key):
    rows, offset = [], 0
    while True:
        url = API + "?" + urllib.parse.urlencode(
            {"state": code, "limit": 50, "offset": offset, "full": "true", "apikey": key})
        req = urllib.request.Request(url, headers={"apikey": key, "accept": "application/json",
                                                   "User-Agent": "RoadsideNights-loader/1.0"})
        for attempt in range(1, 6):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.load(r)
                break
            except OSError as e:
                if getattr(e, "code", None) in (401, 403):
                    sys.exit("Recreation.gov rejected the API key (HTTP %s). "
                             "Check the RIDB_API_KEY secret in GitHub." % e.code)
                if attempt == 5:
                    raise
                print(f"{code}: request failed ({e}); retrying", flush=True)
                time.sleep(15 * attempt)
        batch = data.get("RECDATA") or []
        rows.extend(batch)
        total = int(((data.get("METADATA") or {}).get("RESULTS") or {}).get("TOTAL_COUNT") or 0)
        offset += len(batch)
        time.sleep(1.3)  # stay under RIDB's rate limit
        if not batch or offset >= total:
            return rows


def in_state(f, code):
    """Double-check the facility's own address state (if it lists one)."""
    states = {(a.get("AddressStateCode") or "").strip().upper()
              for a in (f.get("FACILITYADDRESS") or [])} - {""}
    return not states or code in states


def to_stop(f):
    if (f.get("FacilityTypeDescription") or "").strip().lower() not in CAMP_TYPES:
        return None
    if f.get("Enabled") is False:
        return None
    lat, lon = f.get("FacilityLatitude"), f.get("FacilityLongitude")
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not lat or not lon:
        return None
    fid = str(f.get("FacilityID"))
    info = {
        "facility_id": fid,
        "name": f.get("FacilityName"),
        "reservable": f.get("Reservable"),
        "fee": (f.get("FacilityUseFeeDescription") or "").strip()[:500] or None,
        "phone": f.get("FacilityPhone") or None,
        "url": f"https://www.recreation.gov/camping/campgrounds/{fid}",
        "updated": f.get("LastUpdatedDate"),
        "source": "Recreation.gov",
    }
    return ("ridb:" + fid, f.get("FacilityName"), lat, lon, json.dumps(info))


def load(conn, code, stops):
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("insert into public.load_runs (state, message) values (%s, 'ridb') "
                        "returning id, started_at", (code,))
            run_id, started = cur.fetchone()
            cur.execute("""create temp table ridb_in (id text, name text, lat float8, lon float8,
                           info jsonb) on commit drop""")
            with cur.copy("copy ridb_in (id, name, lat, lon, info) from stdin") as cp:
                for row in stops:
                    cp.write_row(row)
            cur.execute("""
                create temp table ridb_match on commit drop as
                select r.id as ridb_id, m.id as stop_id
                from ridb_in r
                cross join lateral (
                    select s.id from public.stops s
                    where s.source = 'osm'
                      and s.stop_type in ('campground', 'dispersed_camping')
                      and extensions.st_dwithin(s.geom,
                            extensions.st_setsrid(extensions.st_makepoint(r.lon, r.lat), 4326)::extensions.geography,
                            %(m)s)
                    order by s.geom operator(extensions.<->)
                             extensions.st_setsrid(extensions.st_makepoint(r.lon, r.lat), 4326)::extensions.geography
                    limit 1) m
            """, {"m": MATCH_METERS})
            cur.execute("""
                update public.stops s set tags = s.tags || jsonb_build_object('ridb', r.info)
                from ridb_match x join ridb_in r on r.id = x.ridb_id
                where s.id = x.stop_id
            """)
            attached = cur.rowcount
            cur.execute("""
                insert into public.stops (id, name, stop_type, state, lat, lon, geom, tags, source, last_seen)
                select r.id, r.name, 'campground', %(state)s, r.lat, r.lon,
                       extensions.st_setsrid(extensions.st_makepoint(r.lon, r.lat), 4326)::extensions.geography,
                       jsonb_build_object('ridb', r.info), 'ridb', now()
                from ridb_in r
                where r.id not in (select ridb_id from ridb_match)
                on conflict (id) do update set
                  name = excluded.name, lat = excluded.lat, lon = excluded.lon,
                  geom = excluded.geom, tags = excluded.tags, last_seen = excluded.last_seen
            """, {"state": code})
            added = cur.rowcount
            # Federal-only stops that are no longer listed (or now match an OSM stop) go away,
            # but only when this load looks complete.
            cur.execute("""select count(*) from public.stops
                           where state = %s and source = 'ridb' and last_seen < %s""", (code, started))
            stale = cur.fetchone()[0]
            if stale and (added + attached) >= stale * 2:
                cur.execute("""delete from public.stops
                               where state = %s and source = 'ridb' and last_seen < %s""",
                            (code, started))
            cur.execute("""update public.load_runs set finished_at = now(), rows_loaded = %s,
                           status = 'ok', message = %s where id = %s""",
                        (added + attached, f"ridb: {attached} attached to OSM, {added} added", run_id))
    return attached, added


def main(argv):
    codes = (sorted(set(STATES.values())) if argv in ([], ["all"])
             else [STATES.get(a, a).upper() for a in argv])  # accepts 'arizona' or 'AZ'
    key = os.environ["RIDB_API_KEY"].strip().strip('"').strip("'")
    looks_like_uuid = len(key) == 36 and key.count("-") == 4
    print(f"Using RIDB key: {len(key)} characters, "
          f"{'looks like' if looks_like_uuid else 'does NOT look like'} a standard RIDB key", flush=True)
    failures = []
    with connect() as conn:
        for code in codes:
            try:
                facilities = fetch_state(code, key)
                stops = [s for s in map(to_stop, (f for f in facilities if in_state(f, code))) if s]
                stops = list({s[0]: s for s in stops}.values())  # RIDB can repeat a facility across pages
                attached, added = load(conn, code, stops)
                print(f"{code}: {len(facilities)} facilities, {len(stops)} campgrounds -> "
                      f"{attached} matched OSM, {added} new", flush=True)
            except Exception as e:  # keep going with the other states
                failures.append(code)
                print(f"{code}: FAILED: {e}", flush=True)
    if failures:
        sys.exit(f"Failed states: {failures}")


if __name__ == "__main__":
    main(sys.argv[1:])
