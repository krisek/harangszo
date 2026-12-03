#!/usr/bin/env python3

import os
from contextlib import asynccontextmanager
import csv
import io
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

try:
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover
    dict_row = None
    ConnectionPool = None


TZ = ZoneInfo("Europe/Budapest")
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://harangszo.bvar.in").rstrip("/")  # absolute URL for share cards
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:rootpassword@localhost:5432/it")


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = None
    if ConnectionPool is not None and dict_row is not None:
        pool = ConnectionPool(conninfo=DATABASE_URL, kwargs={"row_factory": dict_row})
        pool.open(wait=False)
    app.state.db_pool = pool
    yield
    if pool is not None:
        pool.close()


app = FastAPI(title="Harangszó", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.globals["public_url"] = PUBLIC_URL
# Ids of type 'church' are Nevtar ids (verified on a 50-church sample); other-location ids are not.
NEVTAR_URL = "https://www.evangelikus.hu/nevtar/nevtar-talalat-intezmenyek?terulet=intezmenyek&nevtarid={}"
templates.env.globals["nevtar_url"] = lambda loc: NEVTAR_URL.format(loc["szervegyseg_id"]) if loc.get("type") == "church" else None


# Travel modes: effective speed on straight-line distance (absorbs detours)
# plus a fixed overhead (parking, waiting for the bus, locking the bike...).
MODES = {
    "car": {"speed_kmh": 35.0, "overhead_min": 5.0},  # 25 km/h inside Budapest, see speed_for()
    # Transit: only a rough weight for ranking/filtering. Real rural timetables
    # are not modelled, so the UI must NOT present this as a travel time or a
    # departure time (show_timing=False). Do not add precision here.
    "transit": {"speed_kmh": 15.0, "overhead_min": 10.0},
    "bike": {"speed_kmh": 15.0, "overhead_min": 2.0},
}
DEFAULT_MODE = "transit"
SHOW_TIMING = {"car": True, "bike": True, "transit": False}
# rough bounding box of Budapest (south, west, north, east)
BUDAPEST_BBOX = (47.35, 18.93, 47.63, 19.34)


def in_budapest(lat: float, lng: float) -> bool:
    s, w, n, e = BUDAPEST_BBOX
    return s <= lat <= n and w <= lng <= e


def speed_for(mode: str, lat: float, lng: float) -> Dict[str, float]:
    params = dict(MODES.get(mode, MODES[DEFAULT_MODE]))
    if mode == "car" and in_budapest(lat, lng):
        params["speed_kmh"] = 25.0
    return params

POINT = "ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography"

# --- ranking -----------------------------------------------------------
# v1 ranking: distance -> travel time (per mode). A service is reachable only
# if now + travel_min <= start. Duplicate ICS rows are collapsed and a
# location's services on the same day share one row (merge_same_day). Final order: day, part of day, then travel time (done in Python,
# see group_sermons). To try a weighted score, change the ORDER BY in `n`
# or the sort in group_sermons; travel_min, distance_m, starts_at are available.
SERMONS_SQL = f"""
    WITH nearby AS (
        SELECT szervegyseg_id, type, title, address, gps_lat, gps_lng,
               ST_Distance(location, {POINT}) AS distance_m,
               ST_Distance(location, {POINT}) / 1000.0 / %(speed_kmh)s * 60.0
                   + %(overhead_min)s AS travel_min
        FROM locations
        WHERE location IS NOT NULL
          AND ST_DWithin(location, {POINT}, %(radius_m)s)
    ),
    n AS (
        SELECT DISTINCT ON (l.szervegyseg_id, e.starts_at)
               l.*, e.id AS event_id, e.title AS event_title, e.starts_at,
               e.ends_at, e.location_text, e.description
        FROM nearby l
        JOIN events e ON e.location_id = l.szervegyseg_id
        WHERE e.starts_at >= %(from_ts)s + l.travel_min * interval '1 minute'
          AND e.starts_at <  %(from_ts)s + make_interval(hours => %(horizon_h)s)
        ORDER BY l.szervegyseg_id, e.starts_at, e.id
    )
    SELECT * FROM n ORDER BY starts_at ASC, travel_min ASC LIMIT 1000
"""

# Cards in the church list: every church in the radius plus every other venue
# that has a service in the window, so each service in the top list has a target.
CHURCHES_SQL = f"""
    SELECT szervegyseg_id, type, title, address, gps_lat, gps_lng,
           ST_Distance(location, {POINT}) AS distance_m
    FROM locations l
    WHERE location IS NOT NULL
      AND ST_DWithin(location, {POINT}, %(radius_m)s)
      AND (type = 'church' OR EXISTS (
            SELECT 1 FROM events e
            WHERE e.location_id = l.szervegyseg_id
              AND e.starts_at >= %(from_ts)s
              AND e.starts_at <  %(from_ts)s + make_interval(hours => %(horizon_h)s)))
    ORDER BY distance_m ASC LIMIT 300
"""

# Nearest known location, via the GiST index (KNN). Used to tell "nothing found"
# from "search point is not in Hungary" (e.g. a VPN exit abroad).
NEAREST_SQL = f"""
    SELECT ST_Distance(location, {POINT}) AS d
    FROM locations
    WHERE location IS NOT NULL
    ORDER BY location <-> {POINT}
    LIMIT 1
"""
# Max search radius is 50 km, and churches just across the border count, so a
# point is only treated as "outside" when even the nearest location is farther.
OUTSIDE_KM = 50.0

MISSING_SQL = """
    SELECT l.szervegyseg_id, l.type, l.title, l.address,
           CASE WHEN l.location IS NULL THEN 'no_gps' ELSE 'no_events' END AS problem,
           count(e.id) AS events
    FROM locations l LEFT JOIN events e ON e.location_id = l.szervegyseg_id
    WHERE l.location IS NULL
       OR NOT EXISTS (SELECT 1 FROM events x WHERE x.location_id = l.szervegyseg_id)
    GROUP BY l.szervegyseg_id ORDER BY problem, l.title
"""


def _add_distance(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    for row in rows:
        d = float(row.get("distance_m") or 0.0)
        row["distance_m"] = d
        row["distance_km"] = d / 1000.0
        if row.get("travel_min") is not None:
            row["travel_min"] = float(row["travel_min"])
            row["leave_by"] = None
        if row.get("starts_at"):
            row["starts_local"] = row["starts_at"].astimezone(TZ)
            row["time_label"] = f"{row['starts_local']:%H:%M}"
            row["roundtrip_min"] = 2.0 * float(row["travel_min"]) if row.get("travel_min") is not None else None
            if row.get("travel_min") is not None:
                row["leave_by"] = row["starts_local"] - timedelta(minutes=row["travel_min"])
    return rows


HU_DAYS = ["hétfő", "kedd", "szerda", "csütörtök", "péntek", "szombat", "vasárnap"]
HU_MONTHS = ["január", "február", "március", "április", "május", "június", "július",
             "augusztus", "szeptember", "október", "november", "december"]
DEFAULT_HORIZON_H = 24 * 14  # two weeks


def hu_day(d) -> str:
    """Proper Hungarian date without year: 'november 29., vasárnap'."""
    return f"{HU_MONTHS[d.month - 1]} {d.day}., {HU_DAYS[d.weekday()]}"


def merge_same_day(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per (location, day); times joined: '09:00, 11:00'."""
    merged: Dict[Any, Dict[str, Any]] = {}
    for r in rows:
        key = (r["szervegyseg_id"], r["starts_local"].date())
        m = merged.get(key)
        if m is None:
            merged[key] = {**r, "times": [r["time_label"]], "event_titles": [r["event_title"]]}
        else:
            m["times"].append(r["time_label"])
            m["event_titles"].append(r["event_title"])
    for m in merged.values():
        m["time_label"] = ", ".join(m["times"])
        special = [t for t in dict.fromkeys(m["event_titles"]) if t != "Istentisztelet"]
        m["event_title"] = "Istentisztelet" + (f" ({', '.join(x.replace('Istentisztelet ', '') for x in special)})" if special else "")
    return list(merged.values())


def group_by_day(rows: List[Dict[str, Any]], key) -> List[Dict[str, Any]]:
    """Chronological day groups; inside a day rows are ordered by `key`."""
    days: Dict[Any, List[Dict[str, Any]]] = {}
    for r in rows:
        days.setdefault(r["starts_local"].date(), []).append(r)
    return [
        {"label": hu_day(d), "rows": sorted(v, key=key)} for d, v in sorted(days.items())
    ]


def round_trip_min(row: Dict[str, Any]) -> float:
    """Ranking key (v1): there-and-back travel time, lower is better.
    The service itself lasts the same everywhere, so it does not change the order.
    Replace/extend this to experiment (e.g. add a weight on waiting time)."""
    return 2.0 * row["travel_min"]


def fetch_nearby(
    pool: Optional["ConnectionPool"], lat: float, lng: float, radius_km: int, horizon_h: int,
    mode: str = DEFAULT_MODE,
) -> Dict[str, List[Dict[str, Any]]]:
    if pool is None:
        return {"sermons": [], "sermon_count": 0, "churches": [], "nearest_km": None, "outside_hu": False}
    params = {
        "lat": lat,
        "lng": lng,
        "radius_m": float(radius_km) * 1000.0,
        "from_ts": datetime.now(TZ),
        "horizon_h": horizon_h,
        **speed_for(mode, lat, lng),
    }
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(SERMONS_SQL, params)
        sermons = cur.fetchall()
        cur.execute(CHURCHES_SQL, params)
        churches = cur.fetchall()
        cur.execute(NEAREST_SQL, params)
        nearest = cur.fetchone()
    nearest_km = float(nearest["d"]) / 1000.0 if nearest and nearest["d"] is not None else None
    sermons_merged = merge_same_day(_add_distance(sermons))
    return {
        "sermons": group_by_day(sermons_merged, key=lambda r: (round_trip_min(r), r["starts_at"])),
        "sermon_count": len(sermons_merged),
        "churches": _add_distance(churches),
        "nearest_km": nearest_km,
        "outside_hu": nearest_km is not None and nearest_km > OUTSIDE_KM,
    }


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> PlainTextResponse:
    return PlainTextResponse("ok")


@app.get("/impresszum", response_class=HTMLResponse)
async def impresszum(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "impresszum.html", {})


@app.get("/adatvedelem", response_class=HTMLResponse)
async def adatvedelem(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request, "adatvedelem.html", {})


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "index.html",
        {"default_radius": 5, "default_lat": 47.4877866, "default_lng": 19.0663309},
    )


@app.get("/api/nearby", response_class=HTMLResponse)
async def nearby(
    request: Request,
    lat: float = Query(..., description="Latitude"),
    lng: float = Query(..., description="Longitude"),
    radius_km: int = Query(5, ge=1, le=200, description="Search radius in kilometers"),
    horizon_h: int = Query(DEFAULT_HORIZON_H, ge=1, le=24 * 90, description="Look-ahead window in hours"),
    mode: str = Query(DEFAULT_MODE, pattern="^(car|transit|bike)$", description="Travel mode"),
) -> HTMLResponse:
    error = None
    data: Dict[str, Any] = {"sermons": [], "sermon_count": 0, "churches": [], "nearest_km": None, "outside_hu": False}
    try:
        data = fetch_nearby(request.app.state.db_pool, lat, lng, radius_km, horizon_h, mode)
    except Exception as exc:  # pragma: no cover
        error = f"Database query failed: {exc}"
    return templates.TemplateResponse(
        request,
        "_results.html",
        {**data, "error": error, "lat": lat, "lng": lng, "radius_km": radius_km, "horizon_h": horizon_h, "mode": mode,
         "show_timing": SHOW_TIMING.get(mode, False)},
    )


@app.get("/api/maintenance/data-problems.csv", response_class=PlainTextResponse)
async def data_problems(request: Request) -> PlainTextResponse:
    """Locations the data maintainer needs to fix: missing GPS or no events."""
    pool = request.app.state.db_pool
    if pool is None:
        return PlainTextResponse("no database", status_code=503)
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(MISSING_SQL)
        rows = cur.fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["szervegyseg_id", "type", "title", "address", "problem", "events"])
    for r in rows:
        w.writerow([r["szervegyseg_id"], r["type"], r["title"], r["address"], r["problem"], r["events"]])
    return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8")


EVENTS_SQL = """
    SELECT DISTINCT ON (starts_at) id, title, starts_at, ends_at, description
    FROM events
    WHERE location_id = %(id)s AND starts_at >= %(from_ts)s
      AND starts_at < %(from_ts)s + make_interval(hours => %(horizon_h)s)
    ORDER BY starts_at LIMIT %(limit)s
"""


@app.get("/api/locations/{location_id}/events", response_class=HTMLResponse)
async def location_events(
    request: Request, location_id: int, limit: int = Query(12, ge=1, le=100)
) -> HTMLResponse:
    error = None
    rows: List[Dict[str, Any]] = []
    days: List[Dict[str, Any]] = []
    pool = request.app.state.db_pool
    try:
        if pool is not None:
            with pool.connection() as conn, conn.cursor() as cur:
                cur.execute(EVENTS_SQL, {"id": location_id, "from_ts": datetime.now(TZ), "limit": limit, "horizon_h": DEFAULT_HORIZON_H})
                rows = cur.fetchall()
        for r in rows:
            r["starts_local"] = r["starts_at"].astimezone(TZ)
            r["time_label"] = f"{r['starts_local']:%H:%M}"
        days = group_by_day(rows, key=lambda r: r["starts_at"])
    except Exception as exc:  # pragma: no cover
        error = f"Database query failed: {exc}"
    return templates.TemplateResponse(request, "_location_events.html", {"days": days, "error": error})
