"""Load federal campgrounds from Recreation.gov (RIDB) into the stops table.

Usage:  python loader/load_ridb.py all            (or state names / two-letter codes: AZ NM utah)
Needs:  DB_PASSWORD (or DATABASE_URL) like load_state.py. No API key needed.

Reads Recreation.gov's full daily data download (every facility, all states) instead of asking
the API state by state; the API's state filter silently left out about half of the campgrounds.

Each campground's map pin comes from Recreation.gov's own coordinates, and its state is taken
from where that pin sits (the state of the nearest mapped stop), not from the mailing address,
which is often missing or is an agency office. tags.ridb records where each piece came from:
  location        "Recreation.gov coordinates" (+ "(approximate)" when the pin looks rough)
  state_source    "nearest mapped stop" | "address on file"
  address         the address on file, if any (may be an office, not the campground)
  agency          the managing agency from Recreation.gov, e.g. "US Army Corps of Engineers"
so a source that proves faulty can be found with a query on those fields.

A Recreation.gov campground within 300 m of an OpenStreetMap campground is attached to it
(tags.ridb) instead of being added twice; if two Recreation.gov campgrounds are nearest the
same OSM campground, only the closer one attaches and the other is added as its own stop.
Unmatched ones are added with source = 'ridb'. Data Source: Recreation.gov.
"""
import csv
import io
import json
import sys
import tempfile
import time
import urllib.request
import zipfile

from load_state import STATES, connect

EXPORT = "https://ridb.recreation.gov/downloads/RIDBFullExport_V1_CSV.zip"
MATCH_METERS = 300
NAME_MATCH_METERS = 3000      # same name (ignoring "Campground", "CG"...) within ~2 miles = same place
NEAR_STATE_METERS = 25000     # trust the nearest mapped stop's state within this distance
FAR_STATE_METERS = 300000     # last resort when there is no address on file
MIN_COMPLETE = 0.8            # only clean out old rows if this load found >= 80% as many


def download(path):
    for attempt in range(1, 6):
        try:
            req = urllib.request.Request(EXPORT, headers={"User-Agent": "RoadsideNights-loader/2.0"})
            with urllib.request.urlopen(req, timeout=300) as r, open(path, "wb") as out:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
            return
        except OSError as e:
            if attempt == 5:
                raise
            print(f"download failed ({e}); retrying", flush=True)
            time.sleep(30 * attempt)


def rows(z, name):
    with z.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def decimals(s):
    s = (s or "").strip()
    return len(s.split(".")[1].rstrip("0")) if "." in s else 0


def agency_name(orgs, org_id):
    """Walk up from the facility's organization to the federal agency it belongs to."""
    seen = set()
    while org_id in orgs and org_id not in seen:
        seen.add(org_id)
        o = orgs[org_id]
        if (o.get("OrgType") or "").strip().lower() == "federal agency" or not o.get("OrgParentID"):
            return (o.get("OrgName") or "").strip() or None
        org_id = o["OrgParentID"].strip()
    return None


def read_export(path):
    with zipfile.ZipFile(path) as z:
        orgs = {r["OrgID"].strip(): r for r in rows(z, "Organizations_API_v1.csv")}
        fac_org = {}
        for e in rows(z, "OrgEntities_API_v1.csv"):
            if (e.get("EntityType") or "").strip().lower() != "rec area":   # facility-level rows
                fac_org.setdefault(e["EntityID"].strip(), e["OrgID"].strip())
        addr = {}
        for a in rows(z, "FacilityAddresses_API_v1.csv"):
            st = (a.get("AddressStateCode") or "").strip().upper()
            parts = [(a.get(k) or "").strip() for k in ("FacilityStreetAddress1", "City")]
            text = ", ".join(p for p in parts if p)
            if st:
                text = (text + ", " if text else "") + st + (" " + a["PostalCode"].strip()
                                                            if (a.get("PostalCode") or "").strip() else "")
            fid = a["FacilityID"].strip()
            if fid not in addr or (a.get("FacilityAddressType") or "").lower().startswith("physical"):
                addr[fid] = (st if len(st) == 2 else None, text or None)
        camps = []
        for f in rows(z, "Facilities_API_v1.csv"):
            if (f.get("FacilityTypeDescription") or "").strip().lower() != "campground":
                continue
            if (f.get("Enabled") or "").strip().lower() == "false":
                continue
            try:
                lat, lon = float(f["FacilityLatitude"]), float(f["FacilityLongitude"])
            except (TypeError, ValueError, KeyError):
                continue
            if not (17 <= lat <= 72 and -180 <= lon <= -64):   # no pin, or not in the US
                continue
            camps.append((f, lat, lon, fac_org.get(f["FacilityID"].strip())
                          or (f.get("ParentOrgID") or "").strip()))
    # Pins shared by two or more campgrounds, or with 2 or fewer decimals (~1 km), are rough.
    pins = {}
    for f, lat, lon, org in camps:
        pins[(lat, lon)] = pins.get((lat, lon), 0) + 1
    out = {}
    for f, lat, lon, org in camps:
        fid = f["FacilityID"].strip()
        rough = (pins[(lat, lon)] > 1
                 or min(decimals(f["FacilityLatitude"]), decimals(f["FacilityLongitude"])) <= 2)
        addr_state, addr_text = addr.get(fid, (None, None))
        info = {
            "facility_id": fid,
            "name": f.get("FacilityName"),
            "reservable": (f.get("Reservable") or "").strip().lower() == "true",
            "fee": (f.get("FacilityUseFeeDescription") or "").strip()[:500] or None,
            "phone": (f.get("FacilityPhone") or "").strip() or None,
            "url": f"https://www.recreation.gov/camping/campgrounds/{fid}",
            "updated": (f.get("LastUpdatedDate") or "").strip() or None,
            "source": "Recreation.gov",
            "agency": agency_name(orgs, org),
            "address": addr_text,
            "location": "Recreation.gov coordinates" + (" (approximate)" if rough else ""),
        }
        out["ridb:" + fid] = ("ridb:" + fid, (f.get("FacilityName") or "").strip() or None,
                              lat, lon, addr_state, info)
    return list(out.values())


def load(conn, stops, codes):
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute("""create temp table ridb_in (id text, name text, lat float8, lon float8,
                           addr_state text, info jsonb, state text, state_source text,
                           geog extensions.geography) on commit drop""")
            with cur.copy("copy ridb_in (id, name, lat, lon, addr_state, info) from stdin") as cp:
                for (sid, name, lat, lon, addr_state, info) in stops:
                    cp.write_row((sid, name, lat, lon, addr_state, json.dumps(info)))
            cur.execute("""update ridb_in set geog = extensions.st_setsrid(
                             extensions.st_makepoint(lon, lat), 4326)::extensions.geography""")
            # State from where the pin sits: the nearest mapped stop's state.
            cur.execute("""
                update ridb_in r set state = n.state, state_source = 'nearest mapped stop'
                from (select r2.id, s.state, extensions.st_distance(s.geom, r2.geog) d
                      from ridb_in r2
                      cross join lateral (select s.state, s.geom from public.stops s
                                          where s.source = 'osm' and s.state is not null
                                          order by s.geom operator(extensions.<->) r2.geog
                                          limit 1) s) n
                where n.id = r.id and n.d <= %(near)s
            """, {"near": NEAR_STATE_METERS})
            cur.execute("""update ridb_in set state = addr_state, state_source = 'address on file'
                           where state is null and addr_state is not null""")
            cur.execute("""
                update ridb_in r set state = n.state, state_source = 'nearest mapped stop'
                from (select r2.id, s.state, extensions.st_distance(s.geom, r2.geog) d
                      from ridb_in r2
                      cross join lateral (select s.state, s.geom from public.stops s
                                          where s.source = 'osm' and s.state is not null
                                          order by s.geom operator(extensions.<->) r2.geog
                                          limit 1) s) n
                where n.id = r.id and r.state is null and n.d <= %(far)s
            """, {"far": FAR_STATE_METERS})
            cur.execute("""update ridb_in set info = info || jsonb_build_object('state_source', state_source)
                           where state is not null""")
            if codes is not None:
                cur.execute("delete from ridb_in where state is null or state <> all(%s)", (codes,))
            else:
                cur.execute("delete from ridb_in where state is null")
            cur.execute("select count(*) from ridb_in")
            found = cur.fetchone()[0]

            # Previous count, to judge whether this load looks complete.
            scope = "true" if codes is None else "s.state = any(%(codes)s)"
            cur.execute(f"""select count(*) from public.stops s
                            where s.tags ? 'ridb' and {scope}""", {"codes": codes})
            before = cur.fetchone()[0]
            complete = found >= before * MIN_COMPLETE
            if not complete:
                raise RuntimeError(f"Only {found} campgrounds found vs {before} already loaded; "
                                   "the download looks incomplete, so nothing was changed.")

            cur.execute("select now()")
            started = cur.fetchone()[0]

            # Match each Recreation.gov campground to its nearest OSM campground within 300 m;
            # each OSM campground keeps only the closest Recreation.gov campground.
            cur.execute("""
                create temp table ridb_match on commit drop as
                select distinct on (m.stop_id) r.id as ridb_id, m.stop_id
                from ridb_in r
                cross join lateral (
                    select s.id as stop_id, extensions.st_distance(s.geom, r.geog) as d
                    from public.stops s
                    where s.source = 'osm'
                      and s.stop_type in ('campground', 'dispersed_camping')
                      and extensions.st_dwithin(s.geom, r.geog, %(m)s)
                      -- Being close is not enough: a group site, cabin, yurt, pavilion or a differently
                      -- named campground next door must not be folded into this campground.
                      and ((s.name ~* '\\mgroup\\M') = (r.name ~* '\\mgroup\\M'))
                      and (r.name !~* '(cabin|shelter|yurt|lookout|pavilion|equestrian|horse camp|day use|picnic|guard station)'
                           or s.name ~* '(cabin|shelter|yurt|lookout|pavilion|equestrian|horse camp|day use|picnic|guard station)')
                      and (public.stop_name_key(s.name) is null or public.stop_name_key(r.name) is null
                           or public.stop_name_key(s.name) = public.stop_name_key(r.name)
                           or position(public.stop_name_key(r.name) in public.stop_name_key(s.name)) > 0
                           or position(public.stop_name_key(s.name) in public.stop_name_key(r.name)) > 0)
                    order by s.geom operator(extensions.<->) r.geog
                    limit 1) m
                order by m.stop_id, m.d
            """, {"m": MATCH_METERS})
            # Pins often sit far apart for the same campground (entrance vs. center): also match by
            # name within NAME_MATCH_METERS, skipping cabins, shelters, ranger stations and day use.
            cur.execute("""
                insert into ridb_match (ridb_id, stop_id)
                select distinct on (m.stop_id) r.id, m.stop_id
                from ridb_in r
                cross join lateral (
                    select s.id as stop_id, extensions.st_distance(s.geom, r.geog) as d
                    from public.stops s
                    where s.source = 'osm'
                      and s.stop_type in ('campground', 'dispersed_camping')
                      and extensions.st_dwithin(s.geom, r.geog, %(nm)s)
                      and public.stop_name_key(s.name) is not null
                      and public.stop_name_key(r.name) is not null
                      and (public.stop_name_key(s.name) = public.stop_name_key(r.name)
                           or (length(public.stop_name_key(r.name)) >= 5
                               and position(public.stop_name_key(r.name) in public.stop_name_key(s.name)) > 0)
                           or (length(public.stop_name_key(s.name)) >= 5
                               and position(public.stop_name_key(s.name) in public.stop_name_key(r.name)) > 0))
                    order by s.geom operator(extensions.<->) r.geog
                    limit 1) m
                where r.id not in (select ridb_id from ridb_match)
                  and m.stop_id not in (select stop_id from ridb_match)
                  and r.name !~* '(cabin|shelter|ranger|station|day use|picnic|lookout|group)'
                order by m.stop_id, m.d
            """, {"nm": NAME_MATCH_METERS})
            # Clear old Recreation.gov details from OSM stops in scope, then re-attach.
            cur.execute(f"""update public.stops s set tags = s.tags - 'ridb'
                            where s.source = 'osm' and s.tags ? 'ridb' and {scope}""",
                        {"codes": codes})
            cur.execute("""
                update public.stops s set tags = s.tags || jsonb_build_object('ridb', r.info)
                from ridb_match x join ridb_in r on r.id = x.ridb_id
                where s.id = x.stop_id
            """)
            attached = cur.rowcount
            cur.execute("""
                insert into public.stops (id, name, stop_type, state, lat, lon, geom, tags, source, last_seen)
                select r.id, r.name, 'campground', r.state, r.lat, r.lon, r.geog,
                       jsonb_build_object('ridb', r.info), 'ridb', now()
                from ridb_in r
                where r.id not in (select ridb_id from ridb_match)
                on conflict (id) do update set
                  name = excluded.name, state = excluded.state, lat = excluded.lat, lon = excluded.lon,
                  geom = excluded.geom, tags = excluded.tags, last_seen = excluded.last_seen
            """)
            added = cur.rowcount
            # Recreation.gov-only stops no longer listed (or now attached to an OSM stop) go away.
            cur.execute(f"""delete from public.stops s
                            where s.source = 'ridb' and s.last_seen < %(started)s and {scope}""",
                        {"started": started, "codes": codes})
            removed = cur.rowcount
            # One history row per state, like the other loaders.
            cur.execute("""
                insert into public.load_runs (state, started_at, finished_at, rows_loaded, status, message)
                select r.state, %(started)s, now(), count(*), 'ok',
                       'ridb (full download): ' || count(*) filter (where x.ridb_id is not null)
                       || ' attached to OSM, ' || count(*) filter (where x.ridb_id is null) || ' added'
                from ridb_in r left join ridb_match x on x.ridb_id = r.id
                group by r.state
            """, {"started": started})
    return found, attached, added, removed, before


def main(argv):
    if argv in ([], ["all"]):
        codes = None
    else:
        codes = sorted({STATES.get(a, a).upper() for a in argv})  # accepts 'arizona' or 'AZ'
    with tempfile.TemporaryDirectory() as tmp:
        path = tmp + "/ridb.zip"
        print("Downloading Recreation.gov full data export...", flush=True)
        download(path)
        stops = read_export(path)
    rough = sum(1 for s in stops if "approximate" in s[5]["location"])
    print(f"Recreation.gov campgrounds with a US map pin: {len(stops)} ({rough} with rough pins)",
          flush=True)
    with connect() as conn:
        found, attached, added, removed, before = load(conn, stops, codes)
        # Last step of every load: each stop's nearest town (all states, so stops near a state
        # line can use a town across it, and Recreation.gov-only stops get one too).
        with conn.cursor() as cur:
            cur.execute("select public.refresh_near_towns()")
            print(f"Nearest town set for {cur.fetchone()[0]} stops", flush=True)
    print(f"{'all states' if codes is None else ' '.join(codes)}: {found} campgrounds "
          f"(was {before}) -> {attached} matched OSM, {added} added/updated, "
          f"{removed} old Recreation.gov-only stops removed", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
