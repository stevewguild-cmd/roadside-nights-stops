"""Load named trailheads (OpenStreetMap highway=trailhead) for US states into public.trailheads.

Usage:  python loader/load_trailheads.py idaho montana      (or: all)
Needs:  osmium-tool on PATH, psycopg 3, env DB_PASSWORD (or DATABASE_URL).
Each state's rows are replaced on every run, so trailheads removed from the map disappear here too.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import psycopg

sys.path.insert(0, os.path.dirname(__file__))
from load_state import STATES, GEOFABRIK, connect  # same state list, download source and connection

FILTER = "nwr/highway=trailhead"


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def download(slug, workdir):
    pbf = os.path.join(workdir, f"{slug}.osm.pbf")
    url = GEOFABRIK.format(slug=slug)
    print(f"Downloading {url}", flush=True)
    req = urllib.request.Request(url, headers={"User-Agent": "RoadsideNights-loader/1.0"})
    for attempt in range(1, 6):
        try:
            with urllib.request.urlopen(req, timeout=600) as r, open(pbf, "wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            return pbf
        except OSError as e:
            if attempt == 5:
                raise
            print(f"Download failed ({e}); retrying in {30 * attempt}s", flush=True)
            time.sleep(30 * attempt)


def point_of(geom):
    """A representative lon/lat: the point itself, or the middle vertex of a line/outline."""
    c = geom.get("coordinates")
    if geom.get("type") == "Point":
        return c
    while isinstance(c, list) and c and isinstance(c[0], list) and isinstance(c[0][0], list):
        c = c[0]
    if isinstance(c, list) and c and isinstance(c[0], list):
        return c[len(c) // 2]
    return None


def load(slug):
    state = STATES[slug]
    with tempfile.TemporaryDirectory() as workdir:
        pbf = download(slug, workdir)
        filtered = os.path.join(workdir, "th.osm.pbf")
        run(["osmium", "tags-filter", pbf, FILTER, "-o", filtered, "--overwrite"])
        out = os.path.join(workdir, "th.geojsonseq")
        run(["osmium", "export", filtered, "-f", "geojsonseq", "-o", out, "--overwrite",
             "--attributes=type,id", "--geometry-types=point,linestring,polygon"])
        rows, seen = [], set()
        with open(out) as f:
            for line in f:
                line = line.strip().lstrip("\x1e")
                if not line:
                    continue
                feat = json.loads(line)
                p = feat.get("properties") or {}
                if p.get("highway") != "trailhead":
                    continue
                name = (p.get("name") or "").strip()
                if not name or p.get("access") in ("private", "no"):
                    continue
                pt = point_of(feat.get("geometry") or {})
                if not pt:
                    continue
                kind = {"node": "n", "way": "w", "relation": "r"}.get(p.get("@type"), "x")
                tid = f"{kind}{p.get('@id')}"
                if tid in seen:
                    continue
                seen.add(tid)
                rows.append((tid, name[:200], state, float(pt[1]), float(pt[0]),
                             (p.get("operator") or None), (p.get("website") or p.get("url") or None)))
    with connect() as conn, conn.cursor() as cur:
        with conn.transaction():
            cur.execute("delete from public.trailheads where state = %s", (state,))
            for r in rows:
                cur.execute("""insert into public.trailheads(id, name, state, lat, lon, geom, operator, website, last_seen)
                               values (%s,%s,%s,%s,%s, ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography, %s,%s, now())
                               on conflict (id) do update set name=excluded.name, state=excluded.state, lat=excluded.lat,
                                 lon=excluded.lon, geom=excluded.geom, operator=excluded.operator,
                                 website=excluded.website, last_seen=now()""",
                            (r[0], r[1], r[2], r[3], r[4], r[4], r[3], r[5], r[6]))
    print(f"{slug}: {len(rows)} named trailheads", flush=True)
    return len(rows)


def main(argv):
    slugs = list(STATES) if argv in ([], ["all"]) else argv
    unknown = [s for s in slugs if s not in STATES]
    if unknown:
        sys.exit(f"Unknown state(s): {unknown}")
    total = sum(load(s) for s in slugs)
    print(f"Total named trailheads: {total}")


if __name__ == "__main__":
    main(sys.argv[1:])
