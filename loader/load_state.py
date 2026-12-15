"""Load overnight stops for US states from Geofabrik OpenStreetMap extracts into Supabase.

Usage:  python loader/load_state.py alabama new-jersey      (or: all)
Needs:  osmium-tool on PATH, psycopg 3, env DATABASE_URL (Supabase session pooler URL).
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import psycopg

STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district-of-columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new-hampshire": "NH", "new-jersey": "NJ", "new-mexico": "NM", "new-york": "NY",
    "north-carolina": "NC", "north-dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode-island": "RI", "south-carolina": "SC",
    "south-dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west-virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY",
}

GEOFABRIK = "https://download.geofabrik.de/north-america/us/{slug}-latest.osm.pbf"

# OSM features we keep (osmium tags-filter expressions).
FILTERS = [
    "nwr/tourism=camp_site,caravan_site,hostel",
    "nwr/highway=rest_area,services",
]

DISPERSED_CAMP_TYPES = {"wildcamp", "non_designated"}


def classify(tags):
    """Return our stop_type for an OSM feature, or None to skip it."""
    if tags.get("highway") == "rest_area":
        return "rest_area"
    if tags.get("highway") == "services":
        return "service_plaza"
    if tags.get("tourism") == "hostel":
        return "hostel"
    if tags.get("tourism") in ("camp_site", "caravan_site"):
        if tags.get("backcountry") == "yes":
            return None  # hike-in only, not reachable by car
        if tags.get("access") in ("private", "no"):
            return None
        if (tags.get("informal") == "yes"
                or tags.get("camp_type") in DISPERSED_CAMP_TYPES
                or tags.get("dispersed") == "yes"):
            return "dispersed_camping"
        return "campground"
    return None


def osm_id(props):
    kind = {"node": "n", "way": "w", "relation": "r"}.get(props.get("@type"), "x")
    return f"{kind}{props.get('@id')}"


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def extract(slug, workdir):
    pbf = os.path.join(workdir, f"{slug}.osm.pbf")
    url = GEOFABRIK.format(slug=slug)
    print(f"Downloading {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "RoadsideNights-loader/1.0"})
    for attempt in range(1, 6):  # retry brief network hiccups
        try:
            with urllib.request.urlopen(req, timeout=600) as r, open(pbf, "wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            break
        except OSError as e:
            if attempt == 5:
                raise
            wait = 30 * attempt
            print(f"Download failed ({e}); retrying in {wait}s", flush=True)
            time.sleep(wait)
    filtered = os.path.join(workdir, f"{slug}-stops.osm.pbf")
    run(["osmium", "tags-filter", pbf, *FILTERS, "-o", filtered, "--overwrite"])
    out = os.path.join(workdir, f"{slug}-stops.geojsonseq")
    run(["osmium", "export", filtered, "-f", "geojsonseq", "-o", out, "--overwrite",
         "--attributes=type,id", "--geometry-types=point,linestring,polygon"])
    os.remove(pbf)
    return out


def read_features(path):
    rows = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            feat = json.loads(line)
            props = feat.get("properties") or {}
            tags = {k: v for k, v in props.items() if not k.startswith("@")}
            stop_type = classify(tags)
            if not stop_type or not feat.get("geometry"):
                continue
            rows[osm_id(props)] = (tags.get("name"), stop_type, json.dumps(tags),
                                   json.dumps(feat["geometry"]))
    return rows


def load(conn, state, rows):
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("insert into public.load_runs (state) values (%s) returning id, started_at",
                        (state,))
            run_id, started = cur.fetchone()
            cur.execute("""create temp table incoming (id text, name text, stop_type text,
                           tags jsonb, geojson text) on commit drop""")
            with cur.copy("copy incoming (id, name, stop_type, tags, geojson) from stdin") as cp:
                for rid, (name, stop_type, tags, geom) in rows.items():
                    cp.write_row((rid, name, stop_type, tags, geom))
            cur.execute("""
                insert into public.stops (id, name, stop_type, state, lat, lon, geom, tags, last_seen)
                select id, name, stop_type, %(state)s,
                       extensions.st_y(p), extensions.st_x(p), p::extensions.geography, tags, now()
                from (select *, extensions.st_pointonsurface(
                                  extensions.st_setsrid(extensions.st_geomfromgeojson(geojson), 4326)) as p
                      from incoming) s
                on conflict (id) do update set
                  name = excluded.name, stop_type = excluded.stop_type, state = excluded.state,
                  lat = excluded.lat, lon = excluded.lon, geom = excluded.geom,
                  tags = excluded.tags || case when (public.stops.tags -> 'ridb') is not null
                           then jsonb_build_object('ridb', public.stops.tags -> 'ridb')
                           else '{}'::jsonb end,
                  last_seen = excluded.last_seen
            """, {"state": state})
            loaded = cur.rowcount
            # Remove this state's OSM stops that no longer exist in OSM, but only when the new load
            # looks complete (guards against a bad or partial download wiping good data).
            cur.execute("""select count(*) from public.stops
                           where state = %s and source = 'osm' and last_seen < %s""",
                        (state, started))
            stale = cur.fetchone()[0]
            if stale and loaded >= stale * 2:
                cur.execute("""delete from public.stops
                               where state = %s and source = 'osm' and last_seen < %s""",
                            (state, started))
            cur.execute("""update public.load_runs set finished_at = now(), rows_loaded = %s,
                           status = 'ok', message = %s where id = %s""",
                        (loaded, f"stale removed: {stale if stale and loaded >= stale * 2 else 0}", run_id))
    return loaded


def connect():
    """Connect with just the password secret (DB_PASSWORD); fall back to a full DATABASE_URL."""
    if os.environ.get("DB_PASSWORD"):
        return psycopg.connect(
            host="aws-1-us-east-2.pooler.supabase.com", port=5432, dbname="postgres",
            user="postgres.frueniflnzbkqnwgnyes", password=os.environ["DB_PASSWORD"].strip(),
            sslmode="require", autocommit=True)
    return psycopg.connect(os.environ["DATABASE_URL"].strip(), autocommit=True)


def main(argv):
    slugs = list(STATES) if argv in ([], ["all"]) else argv
    unknown = [s for s in slugs if s not in STATES]
    if unknown:
        sys.exit(f"Unknown state names: {unknown}. Use Geofabrik names like new-jersey.")
    failures = []
    with connect() as conn:
        for slug in slugs:
            t0 = time.time()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    rows = read_features(extract(slug, tmp))
                n = load(conn, STATES[slug], rows)
                print(f"{STATES[slug]}: {n} stops loaded in {time.time() - t0:.0f}s", flush=True)
            except Exception as e:  # keep going with the other states
                failures.append(slug)
                print(f"{slug}: FAILED: {e}", flush=True)
        with conn.cursor() as cur:
            cur.execute("select state, stop_type, stops from public.stop_counts")
            for row in cur.fetchall():
                print(*row, sep="\t")
    if failures:
        sys.exit(f"Failed states: {failures}")


if __name__ == "__main__":
    main(sys.argv[1:])
