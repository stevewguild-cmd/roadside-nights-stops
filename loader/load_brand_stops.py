"""Load one fuel-station brand's US locations from OpenStreetMap (Overpass API) into public.stops.

Usage:  python loader/load_brand_stops.py maverik
Needs:  psycopg 3, env DB_PASSWORD (or DATABASE_URL).

Each brand is kept as its own source (source = 'osm-<brand>'), so the whole brand can be
removed in one step if ever needed.  Stations are tagged rn:overnight = 'ask': the app should
say "Ask inside before staying overnight" and never promise that overnight parking is allowed.
Stations that sit within 150 m of a stop we already list under the same brand are skipped,
so nothing is listed twice.
"""
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from load_state import connect  # same database connection as the stops loader

BRANDS = {
    # slug: (Overpass brand regex, plain brand name used for matching existing stops)
    "maverik": ("^Maverik", "Maverik"),
}
OVERPASS = "https://overpass-api.de/api/interpreter"
UA = "RoadsideNights-loader/1.0 (github.com/stevewguild-cmd/roadside-nights-stops)"
KEEP_TAGS = ["addr:street", "addr:housenumber", "addr:city", "addr:postcode",
             "phone", "website", "opening_hours", "hgv"]


def fetch(regex):
    q = ('[out:json][timeout:180];area["ISO3166-1"="US"][admin_level=2]->.us;'
         f'nwr["brand"~"{regex}"](area.us);out center tags;')
    body = urllib.parse.urlencode({"data": q}).encode()
    for attempt in range(1, 6):
        try:
            req = urllib.request.Request(OVERPASS, data=body, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.load(r)["elements"]
        except OSError as e:
            if attempt == 5:
                raise
            print(f"Overpass failed ({e}); retrying in {60 * attempt}s", flush=True)
            time.sleep(60 * attempt)


def meters(a, b):
    r, rad = 6371000.0, math.pi / 180
    dlat, dlon = (b[0] - a[0]) * rad, (b[1] - a[1]) * rad
    x = math.sin(dlat / 2) ** 2 + math.cos(a[0] * rad) * math.cos(b[0] * rad) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(x))


def stations(elements):
    """One row per station: the pumps and the store are often mapped separately, so merge
    anything within 150 m, preferring the fuel feature."""
    feats = []
    for e in elements:
        t = e.get("tags") or {}
        if t.get("amenity") not in (None, "fuel") or t.get("shop") not in (None, "convenience"):
            continue
        lat = e.get("lat", (e.get("center") or {}).get("lat"))
        lon = e.get("lon", (e.get("center") or {}).get("lon"))
        if lat is None or lon is None:
            continue
        feats.append({"id": e["type"][0] + str(e["id"]), "pt": (lat, lon), "t": dict(t)})
    feats.sort(key=lambda f: 0 if f["t"].get("amenity") == "fuel" else 1)
    kept = []
    for f in feats:
        twin = next((k for k in kept if meters(k["pt"], f["pt"]) < 150), None)
        if twin:
            for k, v in f["t"].items():
                twin["t"].setdefault(k, v)
        else:
            kept.append(f)
    return kept


def load(slug):
    regex, brand = BRANDS[slug]
    source = f"osm-{slug}"
    kept = stations(fetch(regex))
    rows = []
    for f in kept:
        t = f["t"]
        state = (t.get("addr:state") or "").strip().upper()
        state = {"UTAH": "UT"}.get(state, state)
        if len(state) != 2 or not state.isalpha():
            state = None
        name = (t.get("name") or "").strip() or brand
        tags = {"brand": brand, "amenity": "fuel", "rn:source": source, "rn:overnight": "ask"}
        tags.update({k: t[k] for k in KEEP_TAGS if t.get(k)})
        rows.append((f"{slug[:3]}:{f['id']}", name[:200], state, f["pt"][0], f["pt"][1], json.dumps(tags)))

    with connect() as conn, conn.cursor() as cur:
        with conn.transaction():
            cur.execute("""create temp table brand_in(id text, name text, state text,
                           lat double precision, lon double precision, tags jsonb) on commit drop""")
            cur.executemany("insert into brand_in values (%s,%s,%s,%s,%s,%s::jsonb)", rows)
            cur.execute("""
                insert into public.stops(id, name, stop_type, state, lat, lon, geom, tags, source, last_seen)
                select b.id, b.name, 'service_plaza',
                       coalesce(b.state, (select s.state from public.stops s
                                          order by s.geom <-> ST_SetSRID(ST_MakePoint(b.lon, b.lat), 4326)::geography
                                          limit 1)),
                       b.lat, b.lon, ST_SetSRID(ST_MakePoint(b.lon, b.lat), 4326)::geography, b.tags, %s, now()
                from brand_in b
                where not exists (
                    select 1 from public.stops s
                    where s.source <> %s and s.name ilike %s
                      and ST_DWithin(s.geom, ST_SetSRID(ST_MakePoint(b.lon, b.lat), 4326)::geography, 150))
                on conflict (id) do update set name = excluded.name, state = excluded.state,
                    lat = excluded.lat, lon = excluded.lon, geom = excluded.geom,
                    tags = excluded.tags, last_seen = now()
            """, (source, source, f"%{brand}%"))
            print(f"{slug}: {len(rows)} stations from the map; {cur.rowcount} added or updated", flush=True)
            cur.execute("select distinct state from public.stops where source = %s", (source,))
            states = [r[0] for r in cur.fetchall()]
        for st in states:
            cur.execute("select public.refresh_near_towns(%s)", (st,))
            conn.commit()
    print(f"{slug}: near towns refreshed for {len(states)} states", flush=True)


def main(argv):
    unknown = [s for s in argv if s not in BRANDS]
    if not argv or unknown:
        sys.exit(f"Usage: load_brand_stops.py {' | '.join(BRANDS)}  (unknown: {unknown})")
    for s in argv:
        load(s)


if __name__ == "__main__":
    main(sys.argv[1:])
