"""Load overnight stops for US states from Geofabrik OpenStreetMap extracts into Supabase.

Also loads the state's named cities, towns and villages into public.towns, and sets each stop's
nearest town (stops.near_town / near_town_mi, computed by public.refresh_near_towns).

Usage:  python loader/load_state.py alabama new-jersey      (or: all = every US state)
        python loader/load_state.py yukon british-columbia alberta   (Canadian provinces/territories)
Canadian loads also store the province outline in public.regions; Canadian stops only show on
trips that enter one of those outlines (see public.route_country_set / point_country).
Needs:  osmium-tool on PATH, psycopg 3, env DATABASE_URL (Supabase session pooler URL).
"""
import json
import math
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

# Canadian provinces/territories along the Alaska Highway (Geofabrik names -> our state codes).
# Codes must match public.country_of_state(). Loaded by the load-canada workflow, not by "all".
PROVINCES = {"british-columbia": "BC", "yukon": "YT", "alberta": "AB"}
GEOFABRIK_CANADA = "https://download.geofabrik.de/north-america/canada/{slug}-latest.osm.pbf"
REGIONS = {**STATES, **PROVINCES}

# Big-box stores and truck stops that often allow overnight parking (by brand or name).
# Matching is on the start of the brand/name, lowercased. Policies vary by store: the app
# must show these as "often allowed, check signs / ask the store".
PARKING_BRANDS = {
    "walmart": "big_box", "cracker barrel": "big_box", "cabela's": "big_box",
    "bass pro": "big_box", "camping world": "big_box",
    "love's": "truck_stop", "pilot": "truck_stop", "flying j": "truck_stop", "ta": "truck_stop",
    "ta travel": "truck_stop", "travelcenters of america": "truck_stop", "ta express": "truck_stop",
    "petro": "truck_stop",
}
PARKING_EXACT = ["Walmart", "Walmart Supercenter", "Cracker Barrel",
                 "Cracker Barrel Old Country Store", "Cabela's", "Bass Pro Shops",
                 "Bass Pro Shops Outdoor World", "Camping World", "Love's",
                 "Love's Travel Stop", "Love's Travel Stops", "Pilot", "Pilot Travel Center",
                 "Pilot Travel Centers", "Flying J", "Flying J Travel Center", "TA",
                 "TA Travel Center", "TravelCenters of America", "TA Express", "Petro",
                 "Petro Stopping Center", "Petro Stopping Centers"]
SKIP_WORDS = ("neighborhood market", "pharmacy", "vision", "auto care", "tire", "fuel station",
              "dog", "photo", "bank", "atm", "garden center", "garden centre")
# Brands that are one business for de-duplication (a store and its fuel/truck lot = one stop).
BRAND_GROUP = {"ta travel": "ta", "travelcenters of america": "ta", "ta express": "ta"}
SAME_STOP_METERS = 300
# The same campground / rest area is often mapped twice (an outline and a point) under one name.
SAME_NAME_METERS = 500

# OSM features we keep (osmium tags-filter expressions).
FILTERS = [
    "nwr/tourism=camp_site,caravan_site,hostel",
    "nwr/highway=rest_area,services",
    "nwr/brand=" + ",".join(PARKING_EXACT),
    "nwr/name=" + ",".join(PARKING_EXACT),
]

DISPERSED_CAMP_TYPES = {"wildcamp", "non_designated"}

# Places used to say which town a stop is near (hamlets are too small to be useful).
TOWN_FILTER = "n/place=city,town,village"
TOWN_KINDS = {"city", "town", "village"}

# Map features we never load, even if OpenStreetMap still lists them. Mis-tagged places that
# would mislead travelers. Add the id ("n" node / "w" way / "r" relation + OSM id) and a note.
NEVER_LOAD = {
    "n1674050347",  # "Bowling Green Drug Rehab" (PA), tagged as a hostel in OSM. Removed Dec 15, 2026.
}


def parking_brand(tags):
    """The PARKING_BRANDS prefix this feature matches (grouped), or None."""
    label = (tags.get("brand") or tags.get("name") or "").strip().lower()
    for prefix in sorted(PARKING_BRANDS, key=len, reverse=True):
        if label == prefix or label.startswith(prefix + " ") or label.startswith(prefix + "'"):
            return BRAND_GROUP.get(prefix, prefix)
    return None


def parking_kind(tags):
    """'big_box' / 'truck_stop' for stores and truck stops that often allow overnight parking."""
    label = (tags.get("brand") or tags.get("name") or "").strip().lower()
    name = (tags.get("name") or "").lower()
    if not label or any(w in name for w in SKIP_WORDS):
        return None
    for prefix, kind in PARKING_BRANDS.items():
        if label == prefix or label.startswith(prefix + " ") or label.startswith(prefix + "'"):
            if kind == "big_box" and prefix == "walmart" and tags.get("amenity") == "fuel":
                return None  # Walmart gas station, not the store lot
            if prefix == "pilot" and tags.get("amenity") not in ("fuel", None) and \
                    "travel" not in label:
                return None
            return kind
    return None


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
    if parking_kind(tags):
        return "overnight_parking"
    return None


def first_point(geom):
    """A rough representative lon/lat for de-duplicating nearby features."""
    c = geom.get("coordinates")
    while isinstance(c, list) and c and isinstance(c[0], list):
        c = c[0]
    return c if isinstance(c, list) and len(c) >= 2 else None


def osm_id(props):
    kind = {"node": "n", "way": "w", "relation": "r"}.get(props.get("@type"), "x")
    return f"{kind}{props.get('@id')}"


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def extract(slug, workdir):
    pbf = os.path.join(workdir, f"{slug}.osm.pbf")
    url = (GEOFABRIK_CANADA if slug in PROVINCES else GEOFABRIK).format(slug=slug)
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
    towns_pbf = os.path.join(workdir, f"{slug}-towns.osm.pbf")
    run(["osmium", "tags-filter", pbf, TOWN_FILTER, "-o", towns_pbf, "--overwrite"])
    towns_out = os.path.join(workdir, f"{slug}-towns.geojsonseq")
    run(["osmium", "export", towns_pbf, "-f", "geojsonseq", "-o", towns_out, "--overwrite",
         "--attributes=type,id", "--geometry-types=point"])
    region_out = None
    if slug in PROVINCES:
        # The province/territory outline, used to tell whether a trip enters Canada.
        region_pbf = os.path.join(workdir, f"{slug}-region.osm.pbf")
        run(["osmium", "tags-filter", pbf, f"r/ISO3166-2=CA-{PROVINCES[slug]}", "-o", region_pbf,
             "--overwrite"])
        region_out = os.path.join(workdir, f"{slug}-region.geojsonseq")
        run(["osmium", "export", region_pbf, "-f", "geojsonseq", "-o", region_out, "--overwrite",
             "--attributes=type,id", "--geometry-types=polygon"])
    os.remove(pbf)
    return out, towns_out, region_out


def meters_apart(a, b):
    """Approximate ground distance between two lon/lat points (fine at a few hundred metres)."""
    dx = (a[0] - b[0]) * 111_320 * math.cos(math.radians((a[1] + b[1]) / 2))
    dy = (a[1] - b[1]) * 110_540
    return math.hypot(dx, dy)


def keep_priority(tags, geom):
    """Lower sorts first: prefer the store/lot itself over a fuel canopy, and areas over points."""
    return (tags.get("amenity") == "fuel", geom.get("type") == "Point", not tags.get("name"))


def read_features(path):
    rows, parking = {}, []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            feat = json.loads(line)
            props = feat.get("properties") or {}
            tags = {k: v for k, v in props.items() if not k.startswith("@")}
            stop_type = classify(tags)
            if not stop_type or not feat.get("geometry") or osm_id(props) in NEVER_LOAD:
                continue
            row = (tags, stop_type, feat["geometry"])
            if stop_type == "overnight_parking":
                tags["parking_kind"] = parking_kind(tags)
                parking.append((osm_id(props), row))
            else:
                rows[osm_id(props)] = row
    # Same name + same type within SAME_NAME_METERS = one place: keep the most detailed feature
    # (most tags, then areas over points), so a campground mapped as outline + point shows once.
    named = sorted(rows.items(), key=lambda kv: (-len(kv[1][0]), kv[1][2].get("type") == "Point"))
    seen, rows = {}, {}
    for rid, row in named:
        tags, stop_type, geom = row
        name = (tags.get("name") or "").strip().lower()
        pt = first_point(geom)
        key = (stop_type, name)
        if name and pt and any(meters_apart(pt, q) <= SAME_NAME_METERS for q in seen.get(key, [])):
            continue
        if name and pt:
            seen.setdefault(key, []).append(pt)
        rows[rid] = row
    # A store, its fuel station and its truck lot are often separate map features:
    # keep one per brand within SAME_STOP_METERS. Different brands next door both stay.
    kept = {}
    parking.sort(key=lambda r: keep_priority(r[1][0], r[1][2]))
    for rid, row in parking:
        pt = first_point(row[2])
        brand = parking_brand(row[0])
        if pt and any(meters_apart(pt, q) <= SAME_STOP_METERS for q in kept.get(brand, [])):
            continue
        if pt:
            kept.setdefault(brand, []).append(pt)
        rows[rid] = row
    return {rid: (tags.get("name"), stop_type, json.dumps(tags), json.dumps(geom))
            for rid, (tags, stop_type, geom) in rows.items()}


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
                -- Canadian loads: skip features from the extract's overlap into the US (keep
                -- only points within 1 km of a Canadian province/territory outline).
                where not %(canada)s or exists (
                    select 1 from public.regions r where r.country = 'CA'
                    and extensions.st_dwithin(r.geom::extensions.geography, s.p::extensions.geography, 1000))
                on conflict (id) do update set
                  name = excluded.name, stop_type = excluded.stop_type, state = excluded.state,
                  lat = excluded.lat, lon = excluded.lon, geom = excluded.geom,
                  tags = excluded.tags || case when (public.stops.tags -> 'ridb') is not null
                           then jsonb_build_object('ridb', public.stops.tags -> 'ridb')
                           else '{}'::jsonb end,
                  last_seen = excluded.last_seen
                -- A border feature found in both a US and a Canadian extract keeps its country.
                where public.country_of_state(public.stops.state) = public.country_of_state(excluded.state)
            """, {"state": state, "canada": state in PROVINCES.values()})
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


def read_towns(path):
    """Named city / town / village points from the state's map file."""
    towns = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            feat = json.loads(line)
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            name = (props.get("name") or "").strip()
            kind = props.get("place")
            if not name or kind not in TOWN_KINDS or geom.get("type") != "Point":
                continue
            lon, lat = geom["coordinates"][:2]
            try:
                pop = int(str(props.get("population") or "").replace(",", "").split(".")[0])
            except ValueError:
                pop = None
            towns[osm_id(props)] = (name, kind, pop, lat, lon)
    return towns


def load_towns(conn, state, towns):
    """Upsert the state's towns, drop ones gone from the map (only if the load looks complete),
    then refresh near_town for the state's stops."""
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("select now()")
            started = cur.fetchone()[0]
            cur.execute("""create temp table towns_in (id text, name text, kind text, population int,
                           lat float8, lon float8) on commit drop""")
            with cur.copy("copy towns_in (id, name, kind, population, lat, lon) from stdin") as cp:
                for tid, (name, kind, pop, lat, lon) in towns.items():
                    cp.write_row((tid, name, kind, pop, lat, lon))
            cur.execute("""
                insert into public.towns (id, name, kind, state, population, lat, lon, geom, last_seen)
                select id, name, kind, %(state)s, population, lat, lon,
                       extensions.st_setsrid(extensions.st_makepoint(lon, lat), 4326)::extensions.geography,
                       now()
                from towns_in
                on conflict (id) do update set
                  name = excluded.name, kind = excluded.kind, state = excluded.state,
                  population = excluded.population, lat = excluded.lat, lon = excluded.lon,
                  geom = excluded.geom, last_seen = excluded.last_seen
            """, {"state": state})
            loaded = cur.rowcount
            cur.execute("select count(*) from public.towns where state = %s and last_seen < %s",
                        (state, started))
            stale = cur.fetchone()[0]
            if stale and loaded >= stale * 2:
                cur.execute("delete from public.towns where state = %s and last_seen < %s",
                            (state, started))
            cur.execute("select public.refresh_near_towns(%s)", (state,))
    return loaded


def load_region(conn, code, path):
    """Store a province/territory outline in public.regions (simplified; only used for checks)."""
    best = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            feat = json.loads(line)
            geom = feat.get("geometry") or {}
            if geom.get("type") in ("Polygon", "MultiPolygon"):
                if best is None or len(line) > best[0]:
                    best = (len(line), geom, (feat.get("properties") or {}).get("name"))
    if best is None:
        raise RuntimeError(f"no outline found for {code}")
    with conn.cursor() as cur:
        cur.execute("""
            insert into public.regions (code, country, name, geom, updated_at)
            values (%s, 'CA', %s, extensions.st_multi(extensions.st_simplifypreservetopology(
                    extensions.st_setsrid(extensions.st_geomfromgeojson(%s), 4326), 0.002)), now())
            on conflict (code) do update set name = excluded.name, geom = excluded.geom,
                                             updated_at = now()
        """, (code, best[2], json.dumps(best[1])))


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
    unknown = [s for s in slugs if s not in REGIONS]
    if unknown:
        sys.exit(f"Unknown state names: {unknown}. Use Geofabrik names like new-jersey or yukon.")
    failures = []
    with connect() as conn:
        for slug in slugs:
            t0 = time.time()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    stops_path, towns_path, region_path = extract(slug, tmp)
                    rows = read_features(stops_path)
                    towns = read_towns(towns_path)
                    if region_path:
                        load_region(conn, REGIONS[slug], region_path)
                n = load(conn, REGIONS[slug], rows)
                t = load_towns(conn, REGIONS[slug], towns)
                print(f"{REGIONS[slug]}: {n} stops and {t} towns loaded in {time.time() - t0:.0f}s",
                      flush=True)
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
