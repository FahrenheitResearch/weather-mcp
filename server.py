#!/usr/bin/env python3
"""Weather MCP Server — 12 tools for conditions, forecasts, alerts, model imagery,
radar, and meteorological calculations.

Data tools call NWS/SPC/METAR/Open-Meteo APIs directly (pure Python).
Image rendering and calculations use Rust-backed packages (optional).

Usage:
    python server.py              # stdio transport (Claude Code)
    python server.py --port 8080  # SSE transport (remote)
"""

import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import requests
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Server setup
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "weather",
    instructions=(
        "Weather data, NWP model imagery, NEXRAD radar, and 205 verified "
        "meteorological calculations. Data tools are always available. "
        "Image and calculation tools require optional Rust-backed packages."
    ),
)

logger = logging.getLogger("weather-mcp")
logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")

# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

_SESSION = requests.Session()
_SESSION.headers.update({
    "User-Agent": "(weather-mcp, github.com/FahrenheitResearch)",
    "Accept": "application/geo+json,application/json",
})
_TIMEOUT = 30


def _get(url: str, params: dict = None) -> dict:
    resp = _SESSION.get(url, params=params, timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _get_text(url: str, params: dict = None) -> str:
    resp = _SESSION.get(url, params=params, timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp.text


def _val(props: dict, key: str):
    """Extract value from NWS observation property."""
    v = props.get(key)
    if isinstance(v, dict):
        return v.get("value")
    return v


# ---------------------------------------------------------------------------
# NWS helpers
# ---------------------------------------------------------------------------

def _resolve_gridpoint(lat: float, lon: float) -> dict:
    data = _get(f"https://api.weather.gov/points/{lat},{lon}")
    return data["properties"]


# ---------------------------------------------------------------------------
# Image output directory
# ---------------------------------------------------------------------------

_IMG_DIR = Path.home() / ".weather-mcp" / "images"
_IMG_DIR.mkdir(parents=True, exist_ok=True)

_EXE = ".exe" if os.name == "nt" else ""
RADAR_RENDER = os.environ.get(
    "RADAR_RENDER_PATH",
    str(Path.home() / "rustdar" / "target" / "release" / f"radar-render{_EXE}"),
)


# ---------------------------------------------------------------------------
# Availability checks
# ---------------------------------------------------------------------------

def _has_rustweather() -> bool:
    try:
        import rustweather
        return True
    except ImportError:
        return False


def _has_radar_render() -> bool:
    return os.path.isfile(RADAR_RENDER)


def _has_metrust() -> bool:
    try:
        import metrust
        return True
    except ImportError:
        return False


# ===========================================================================
# Tier 1 — Data tools (pure Python, always available)
# ===========================================================================

@mcp.tool()
def wx_conditions(lat: float, lon: float) -> str:
    """Current weather conditions — temperature, wind, visibility, sky, dewpoint, pressure.
    Use as the default for 'how's the weather' questions."""
    try:
        point = _resolve_gridpoint(lat, lon)
        stations_url = point["observationStations"]
        stations = _get(stations_url)
        if not stations.get("features"):
            return json.dumps({"error": "No observation stations found"})

        station = stations["features"][0]
        station_id = station["properties"]["stationIdentifier"]
        obs = _get(f"https://api.weather.gov/stations/{station_id}/observations/latest")
        props = obs["properties"]

        return json.dumps({
            "station": station_id,
            "station_name": station["properties"].get("name", ""),
            "timestamp": props.get("timestamp"),
            "temperature_c": _val(props, "temperature"),
            "dewpoint_c": _val(props, "dewpoint"),
            "wind_speed_kmh": _val(props, "windSpeed"),
            "wind_direction_deg": _val(props, "windDirection"),
            "wind_gust_kmh": _val(props, "windGust"),
            "barometric_pressure_pa": _val(props, "barometricPressure"),
            "visibility_m": _val(props, "visibility"),
            "text_description": props.get("textDescription", ""),
            "raw_metar": props.get("rawMessage", ""),
        })
    except Exception as e:
        return json.dumps({"error": f"conditions failed: {e}"})


@mcp.tool()
def wx_forecast(lat: float, lon: float, hourly: bool = False) -> str:
    """NWS 7-day or hourly forecast. Returns periods with temperature, wind, precip chance.
    Use for 'what's the forecast' or 'will it rain tomorrow'."""
    try:
        point = _resolve_gridpoint(lat, lon)
        url = point["forecastHourly"] if hourly else point["forecast"]
        data = _get(url)
        periods = data["properties"]["periods"]
        result = []
        for p in periods[:24 if hourly else 14]:
            result.append({
                "name": p.get("name", ""),
                "start": p.get("startTime"),
                "end": p.get("endTime"),
                "temperature": p.get("temperature"),
                "temperature_unit": p.get("temperatureUnit"),
                "wind_speed": p.get("windSpeed"),
                "wind_direction": p.get("windDirection"),
                "short_forecast": p.get("shortForecast"),
                "detailed_forecast": p.get("detailedForecast", ""),
                "precip_chance": p.get("probabilityOfPrecipitation", {}).get("value"),
            })
        return json.dumps({"periods": result, "location": {"lat": lat, "lon": lon}})
    except Exception as e:
        return json.dumps({"error": f"forecast failed: {e}"})


@mcp.tool()
def wx_alerts(
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    state: Optional[str] = None,
    event_type: Optional[str] = None,
) -> str:
    """Active NWS alerts (warnings, watches, advisories) with GeoJSON geometry for map overlays.
    Query by lat/lon or state code. Optionally filter by event_type
    (e.g. 'Red Flag Warning', 'Fire Weather Watch', 'Tornado Warning').
    Returns polygons suitable for Mapbox/Leaflet overlays."""
    try:
        params = {"status": "actual", "message_type": "alert"}
        if state:
            params["area"] = state.upper()
        elif lat is not None and lon is not None:
            params["point"] = f"{lat},{lon}"
        else:
            return json.dumps({"error": "Provide lat/lon or state"})

        data = _get("https://api.weather.gov/alerts/active", params=params)
        alerts = []
        for f in data.get("features", []):
            p = f["properties"]
            # Filter by event type if specified
            if event_type and event_type.lower() not in p.get("event", "").lower():
                continue
            alerts.append({
                "event": p.get("event"),
                "severity": p.get("severity"),
                "urgency": p.get("urgency"),
                "certainty": p.get("certainty"),
                "headline": p.get("headline"),
                "description": p.get("description", "")[:500],
                "onset": p.get("onset"),
                "expires": p.get("expires"),
                "sender_name": p.get("senderName"),
                "area_desc": p.get("areaDesc"),
                "geometry": f.get("geometry"),
                "affected_zones": p.get("affectedZones", []),
            })
        return json.dumps({"count": len(alerts), "alerts": alerts})
    except Exception as e:
        return json.dumps({"error": f"alerts failed: {e}"})


@mcp.tool()
def wx_metar(station: str) -> str:
    """Raw and decoded METAR for an ICAO station (e.g. KPDX, KJFK).
    Returns temperature, dewpoint, wind, altimeter, visibility, clouds."""
    try:
        url = "https://aviationweather.gov/api/data/metar"
        params = {"ids": station.upper(), "format": "json"}
        data = _get(url, params=params)
        if not data:
            return json.dumps({"error": f"No METAR for {station}"})
        obs = data[0] if isinstance(data, list) else data
        return json.dumps({
            "station": station.upper(),
            "raw": obs.get("rawOb", ""),
            "temperature_c": obs.get("temp"),
            "dewpoint_c": obs.get("dewp"),
            "wind_dir_deg": obs.get("wdir"),
            "wind_speed_kt": obs.get("wspd"),
            "wind_gust_kt": obs.get("wgst"),
            "visibility_mi": obs.get("visib"),
            "altimeter_inhg": obs.get("altim"),
            "flight_category": obs.get("fltcat"),
            "clouds": obs.get("clouds", []),
            "observation_time": obs.get("reportTime"),
        })
    except Exception as e:
        return json.dumps({"error": f"metar failed: {e}"})


@mcp.tool()
def wx_brief(lat: float, lon: float) -> str:
    """Quick weather briefing — conditions + 3-period forecast + alert count in one call."""
    try:
        conditions = json.loads(wx_conditions(lat, lon))
        forecast = json.loads(wx_forecast(lat, lon))
        alerts = json.loads(wx_alerts(lat=lat, lon=lon))
        return json.dumps({
            "conditions": conditions,
            "forecast_periods": forecast.get("periods", [])[:3],
            "alert_count": alerts.get("count", 0),
            "alerts_summary": [a.get("headline") for a in alerts.get("alerts", [])[:3]],
        })
    except Exception as e:
        return json.dumps({"error": f"brief failed: {e}"})


@mcp.tool()
def wx_global(lat: float, lon: float) -> str:
    """Global weather via Open-Meteo — works ANYWHERE in the world, not just US.
    Returns temperature, humidity, wind, precipitation."""
    try:
        params = {
            "latitude": lat,
            "longitude": lon,
            "current": (
                "temperature_2m,relative_humidity_2m,apparent_temperature,"
                "precipitation,weather_code,wind_speed_10m,wind_direction_10m,"
                "wind_gusts_10m,surface_pressure"
            ),
            "temperature_unit": "fahrenheit",
            "wind_speed_unit": "mph",
        }
        data = _get("https://api.open-meteo.com/v1/forecast", params=params)
        return json.dumps(data.get("current", {}))
    except Exception as e:
        return json.dumps({"error": f"global weather failed: {e}"})


@mcp.tool()
def wx_severe(
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    state: Optional[str] = None,
) -> str:
    """SPC Day 1 categorical outlook + active watches.
    Use for severe weather risk or SPC forecast questions."""
    try:
        outlook_url = "https://www.spc.noaa.gov/products/outlook/day1otlk_cat.nolyr.geojson"
        outlook = _get(outlook_url)

        categories = []
        for f in outlook.get("features", []):
            props = f.get("properties", {})
            categories.append({
                "label": props.get("LABEL", ""),
                "label2": props.get("LABEL2", ""),
                "stroke": props.get("stroke", ""),
            })

        watches_url = "https://www.spc.noaa.gov/products/watch/activeWW.json"
        try:
            watches_data = _get(watches_url)
            watches = watches_data if isinstance(watches_data, list) else []
        except Exception:
            watches = []

        return json.dumps({
            "day1_outlook": categories,
            "active_watches": watches,
        })
    except Exception as e:
        return json.dumps({"error": f"severe failed: {e}"})


# ===========================================================================
# Tier 2 — Image tools (require Rust-backed packages)
# ===========================================================================

# Product metadata: alias → (solar7_key, title, units)
_PRODUCT_META = {
    "cape":        ("cape",     "Surface-Based CAPE",                    "J/kg"),
    "mlcape":      ("mlcape",   "Mixed-Layer CAPE (0-90 mb)",            "J/kg"),
    "mucape":      ("mucape",   "Most-Unstable CAPE",                    "J/kg"),
    "sbcape":      ("sbcape",   "Surface-Based CAPE",                    "J/kg"),
    "cin":         ("cin",      "Surface-Based CIN",                     "J/kg"),
    "mlcin":       ("mlcin",    "Mixed-Layer CIN (0-90 mb)",             "J/kg"),
    "refl":        ("dbz",      "Composite Reflectivity",                "dBZ"),
    "reflectivity":("dbz",      "Composite Reflectivity",                "dBZ"),
    "temp":        ("temp",     "2-m Temperature",                       "F"),
    "temperature": ("temp",     "2-m Temperature",                       "F"),
    "dewpoint":    ("dp2m",     "2-m Dewpoint Temperature",              "F"),
    "td":          ("dp2m",     "2-m Dewpoint Temperature",              "F"),
    "rh":          ("rh2m",     "2-m Relative Humidity",                 "%"),
    "relative_humidity": ("rh2m", "2-m Relative Humidity",               "%"),
    "gust":        ("wspd10",   "Surface Wind Gust",                     "m/s"),
    "wind":        ("wspd10",   "10-m Wind Speed",                       "m/s"),
    "srh":         ("srh",      "0-3 km Storm-Relative Helicity",        "m^2/s^2"),
    "srh01":       ("srh1",     "0-1 km Storm-Relative Helicity",        "m^2/s^2"),
    "srh03":       ("srh3",     "0-3 km Storm-Relative Helicity",        "m^2/s^2"),
    "helicity":    ("srh3",     "0-3 km Storm-Relative Helicity",        "m^2/s^2"),
    "uh":          ("uhel",     "2-5 km Updraft Helicity (hourly max)",   "m^2/s^2"),
    "updraft_helicity": ("uhel","2-5 km Updraft Helicity (hourly max)",   "m^2/s^2"),
    "pwat":        ("pw",       "Precipitable Water",                    "kg/m^2"),
    "precipitable_water": ("pw","Precipitable Water",                    "kg/m^2"),
    "precip":      ("precip",   "Total Precipitation",                   "mm"),
    "precipitation":("precip",  "Total Precipitation",                   "mm"),
    "mslp":        ("slp",      "Mean Sea Level Pressure",               "hPa"),
    "pressure":    ("slp",      "Mean Sea Level Pressure",               "hPa"),
    "heights_500": ("height",   "500 mb Geopotential Height",            "gpm"),
    "vorticity_500":("avo",     "500 mb Absolute Vorticity",             "1/s"),
    "stp":         ("stp",      "Significant Tornado Parameter",         ""),
    "scp":         ("scp",      "Supercell Composite Parameter",         ""),
    "ehi":         ("ehi",      "Energy-Helicity Index",                 ""),
    "bulk_shear":  ("bulk_shear","0-6 km Bulk Wind Shear",               "m/s"),
    "shear_0_6km": ("shear_0_6km","0-6 km Bulk Wind Shear",             "1/s"),
    "shear_0_1km": ("shear_0_1km","0-1 km Bulk Wind Shear",             "1/s"),
    "cape3d":      ("cape3d",   "0-3 km CAPE",                           "J/kg"),
    "cloud":       ("cloudfrac","Total Cloud Cover",                     "%"),
}


def _build_rgba_palette(cmap_name):
    """Build RGBA color list from solar7 composite color definitions."""
    from wrf.solar7 import _COMPOSITE_SEGS, _COMPOSITE_QUANTS, _lerp_colors
    from wrf.solar7 import (
        _WINDS_COLORS, _TEMPERATURE_COLORS, _REFLECTIVITY_COLORS,
        _DEWPOINT_DRY, _DEWPOINT_MOIST_SEGS,
        _RH_SEG1_COLORS, _RH_SEG2_COLORS, _RH_SEG3_COLORS,
        _RELVORT_COLORS, _GEOPOT_ANOMALY_COLORS,
        _SIM_IR_SEG_COOL, _SIM_IR_SEG_WARM, _SIM_IR_SEG_GRAY,
        _PRECIP_SEGS,
    )
    import numpy as np

    key = cmap_name.replace("solar7_", "")

    if key in _COMPOSITE_QUANTS:
        colors = []
        for seg_colors, n in zip(_COMPOSITE_SEGS, _COMPOSITE_QUANTS[key]):
            if n > 0:
                colors.extend(_lerp_colors(seg_colors, n))
        return [(int(r*255), int(g*255), int(b*255), 255) for r, g, b in colors]

    def _hex_to_rgba(hex_list):
        def h2r(h):
            h = h.lstrip("#")
            return (int(h[0:2], 16)/255, int(h[2:4], 16)/255, int(h[4:6], 16)/255)
        return [(int(r*255), int(g*255), int(b*255), 255) for r, g, b in [h2r(c) for c in hex_list]]

    builders = {
        "winds": lambda: _lerp_colors(_WINDS_COLORS, 60),
        "temperature": lambda: _lerp_colors(_TEMPERATURE_COLORS, 180),
        "dewpoint": lambda: (
            _lerp_colors(_DEWPOINT_DRY, 80) +
            sum([_lerp_colors(s, n) for s, n in _DEWPOINT_MOIST_SEGS], [])
        ),
        "rh": lambda: (
            _lerp_colors(_RH_SEG1_COLORS, 40) +
            _lerp_colors(_RH_SEG2_COLORS, 50) +
            _lerp_colors(_RH_SEG3_COLORS, 10)
        ),
        "relvort": lambda: _lerp_colors(_RELVORT_COLORS, 100),
        "geopot_anomaly": lambda: _lerp_colors(_GEOPOT_ANOMALY_COLORS, 100),
        "sim_ir": lambda: (
            _lerp_colors(_SIM_IR_SEG_COOL, 10) +
            _lerp_colors(_SIM_IR_SEG_WARM, 60) +
            _lerp_colors(_SIM_IR_SEG_GRAY, 60)
        ),
        "precip": lambda: sum(
            [_lerp_colors(seg, n) for seg, n in _PRECIP_SEGS], []
        ),
    }

    if key == "reflectivity":
        return _hex_to_rgba(_REFLECTIVITY_COLORS)

    if key in builders:
        colors = builders[key]()
        return [(int(r*255), int(g*255), int(b*255), 255) for r, g, b in colors]

    return None


def _render_with_rust(data, lat, lon, product_key, title, out_path):
    """Render a GRIB field using wrf-render (Rust) with solar7 styling."""
    import numpy as np
    from wrf._wrf import render_grib
    from wrf.solar7 import SOLAR7_STYLES

    style = SOLAR7_STYLES.get(product_key)
    if not style:
        return False

    levels = style.get("levels")
    if levels is None or len(levels) < 2:
        return False
    levels = list(levels.astype(float))

    cmap_name = style.get("cmap", "solar7_cape")
    rgba = _build_rgba_palette(cmap_name)
    if not rgba:
        return False

    n_intervals = len(levels) - 1
    indices = np.linspace(0, len(rgba)-1, n_intervals).astype(int)
    rgba_resampled = [rgba[i] for i in indices]

    mask_below = float(levels[0]) if levels[0] > 0 else None

    png = render_grib(
        data.astype(np.float64),
        lat.astype(np.float64),
        lon.astype(np.float64),
        levels,
        rgba_resampled,
        title=title,
        borders=True,
        mask_below=mask_below,
        over_color=rgba[-1],
        under_color=(0, 0, 0, 0),
        width=1200,
        height=900,
        colorbar=True,
    )

    with open(out_path, "wb") as f:
        f.write(png)
    return True


@mcp.tool()
def wx_model_image(
    var: str,
    model: str = "hrrr",
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    radius_km: float = 500,
    fhour: int = 0,
    cycle: Optional[int] = None,
    date: Optional[str] = None,
) -> str:
    """Render NWP model field(s) as PNG. Supports HRRR (3km), NAM (12km), RAP (13km).

    Variables (comma-separated for batch): cape, mlcape, mucape, cin, refl, temp,
    dewpoint, rh, gust, wind, srh, srh01, helicity, uh, pwat, precip, mslp,
    heights_500, stp, scp, ehi, bulk_shear, cloud, and more.

    Example: var='cape,stp,srh,uh' renders 4 images in one call.
    Add lat/lon + radius_km to zoom into a region."""
    if not _has_rustweather():
        return json.dumps({
            "error": "rustweather not installed. Install with: pip install rustweather rusbie cfrust",
            "hint": "Image tools require Rust-backed packages. Data tools (wx_conditions, wx_alerts, etc.) work without them.",
        })

    vars_list = [v.strip() for v in var.split(",") if v.strip()]
    if not vars_list:
        return json.dumps({"error": "var is required"})

    try:
        from rustweather import plot

        # Build date string for cycle selection
        date_str = None
        if cycle is not None:
            date_part = date or ""
            if date_part:
                d = date_part
                date_str = f"{d[:4]}-{d[4:6]}-{d[6:8]} {cycle:02d}:00"
            else:
                from datetime import datetime, timezone
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                date_str = f"{today} {cycle:02d}:00"

        # Build area for regional zoom
        area = "conus"
        if lat is not None and lon is not None:
            deg = radius_km / 111.0
            area = (lon - deg, lon + deg, lat - deg, lat + deg)

        # Resolve to latest available cycle
        if not date_str:
            from rusbie import Herbie as _RH
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            _now = _dt.now(_tz.utc)
            for _lb in range(0, 8):
                _hour = (_now.hour - _lb) % 24
                _d = _now if _hour <= _now.hour else _now - _td(days=1)
                _ds = _d.strftime("%Y-%m-%d") + f" {_hour:02d}:00"
                try:
                    _h = _RH(_ds, model=model, fxx=fhour)
                    if _h.grib_source:
                        date_str = _ds
                        break
                except Exception:
                    continue

        results = []
        for v in vars_list:
            path = str(_IMG_DIR / f"model_{v}_{model}_f{fhour}_{os.getpid()}.png")
            try:
                rust_ok = False
                meta = _PRODUCT_META.get(v.lower())
                solar_key = meta[0] if meta else None

                if solar_key:
                    try:
                        from rusbie import Herbie as RH
                        from rustweather.models import FIELD_ALIASES
                        import numpy as np

                        grib_search = FIELD_ALIASES.get(v.lower(), v)
                        H_dl = RH(model=model, fxx=fhour, date=date_str)
                        ds = H_dl.xarray(grib_search, verbose=False)
                        vname = list(ds.data_vars)[0]
                        data_arr = ds[vname].values
                        lat_arr = ds.latitude.values
                        lon_arr = ds.longitude.values

                        if lat_arr.ndim == 1 and lon_arr.ndim == 1:
                            lon_arr, lat_arr = np.meshgrid(lon_arr, lat_arr)

                        product_name = meta[1] if meta else v
                        units = meta[2] if meta else ""
                        units_str = f" ({units})" if units else ""
                        init_str = date_str.replace(" ", " ").replace(":00", "z") if date_str else ""
                        title = f"{model.upper()} {init_str} | F{fhour:03d} | {product_name}{units_str}"

                        rust_ok = _render_with_rust(
                            data_arr, lat_arr, lon_arr, solar_key, title, path
                        )
                    except Exception as e:
                        logger.debug("Rust render failed for %s: %s", v, e)

                if not rust_ok:
                    plot(
                        model=model, search=v, fxx=fhour,
                        date=date_str, area=area, save=path,
                    )

                if os.path.isfile(path):
                    results.append({
                        "image_path": path,
                        "image_file": os.path.basename(path),
                        "variable": v,
                    })
                else:
                    results.append({"variable": v, "error": "no image produced"})
            except Exception as e:
                results.append({"variable": v, "error": str(e)})

        return json.dumps({
            "model": model.upper(),
            "forecast_hour": fhour,
            "images": results,
            "count": len([r for r in results if "image_path" in r]),
        })
    except Exception as e:
        return json.dumps({"error": f"model image failed: {type(e).__name__}: {e}"})


@mcp.tool()
def wx_radar_image(
    site: Optional[str] = None,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    product: str = "ref",
    size: int = 1024,
    min_dbz: float = 10,
    range_km: float = 200,
) -> str:
    """Render NEXRAD Level 2 radar as PNG. High-res reflectivity, velocity, or dual-pol.
    Specify a site (KTLX, KRTX, KLOT) or lat/lon to find nearest.
    Default: 1024px, 200km range, 10dBZ noise filter."""
    if not _has_radar_render():
        return json.dumps({
            "error": f"radar-render binary not found at {RADAR_RENDER}",
            "hint": "Build from rustdar: cd rustdar && cargo build --release --bin radar-render",
        })

    cmd = [RADAR_RENDER]
    if site:
        cmd.extend(["--site", site.upper()])
    elif lat is not None and lon is not None:
        cmd.extend(["--lat", str(lat), "--lon", str(lon)])
    else:
        return json.dumps({"error": "Provide site or lat/lon"})

    cmd.extend(["--product", product])
    cmd.extend(["--size", str(size)])
    cmd.extend(["--min-dbz", str(min_dbz)])
    cmd.extend(["--range-km", str(range_km)])

    out_path = str(_IMG_DIR / f"radar_{site or 'auto'}_{os.getpid()}.png")
    cmd.extend(["-o", out_path])

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            err = result.stderr.strip()
            return json.dumps({"error": err or f"radar-render exited {result.returncode}"})

        stdout = result.stdout.strip()
        if not stdout:
            return json.dumps({"error": "radar-render returned no output"})

        data = json.loads(stdout)
        data["image_file"] = os.path.basename(data.get("image_path", ""))
        return json.dumps(data)
    except subprocess.TimeoutExpired:
        return json.dumps({"error": "radar-render timed out (60s)"})
    except FileNotFoundError:
        return json.dumps({"error": f"radar-render not found at {RADAR_RENDER}"})
    except Exception as e:
        return json.dumps({"error": f"radar image failed: {e}"})


@mcp.tool()
def wx_storm_image(site: str) -> str:
    """Radar with storm cell analysis overlaid. Use during active severe weather."""
    if not site:
        return json.dumps({"error": "site is required"})
    return wx_radar_image(site=site, product="ref", size=1024, min_dbz=10)


# ===========================================================================
# Tier 3 — Calculation tools (require metrust)
# ===========================================================================

@mcp.tool()
def wx_calc(function: str, args: Optional[dict] = None) -> str:
    """Perform a verified meteorological calculation using metrust — 205 Rust-backed
    functions verified against MetPy.

    Supports thermodynamics (dewpoint, LCL, CAPE, wet bulb), kinematics (shear,
    vorticity, helicity), fire weather (Fosberg, Haines, hot-dry-windy), and more.

    Common functions: dewpoint_from_relative_humidity, wind_speed, wind_chill,
    heat_index, lcl, lfc, el, cape_cin, wet_bulb_temperature,
    fosberg_fire_weather_index, bulk_shear, storm_relative_helicity,
    lifted_index, k_index, total_totals, precipitable_water.

    Args use units: {"temperature": "30 degC", "relative_humidity": "65 percent"}"""
    if not function:
        return json.dumps({"error": "function name is required"})

    if not _has_metrust():
        return json.dumps({
            "error": "metrust not installed. Install with: pip install metrust",
            "hint": "metrust provides 205 Rust-backed meteorological calculations verified against MetPy.",
        })

    try:
        from metrust import calc
        from metrust.units import units as ureg
    except ImportError as e:
        return json.dumps({"error": f"metrust import failed: {e}"})

    func = getattr(calc, function, None)
    if func is None:
        return json.dumps({
            "error": f"Unknown function: {function}",
            "hint": "Use a metrust.calc function name like 'dewpoint_from_relative_humidity', 'wind_speed', 'lcl', etc.",
        })

    func_args = args or {}
    if not isinstance(func_args, dict):
        return json.dumps({"error": "args must be a JSON object"})

    try:
        import numpy as np
        parsed = {}
        for key, val in func_args.items():
            if isinstance(val, str) and any(c.isalpha() for c in val):
                parsed[key] = ureg.Quantity(val)
            elif isinstance(val, list):
                parsed[key] = np.array(val)
            else:
                parsed[key] = val

        result = func(**parsed)

        if hasattr(result, "magnitude"):
            mag = result.magnitude
            if hasattr(mag, "ndim"):
                v = float(mag) if mag.ndim == 0 else mag.tolist()
            else:
                v = float(mag)
            return json.dumps({
                "function": function,
                "result": v,
                "units": str(result.units),
            })
        elif hasattr(result, "__len__") and not isinstance(result, str):
            formatted = []
            for r in result:
                if hasattr(r, "magnitude"):
                    mag = r.magnitude
                    if hasattr(mag, "ndim"):
                        v = float(mag) if mag.ndim == 0 else mag.tolist()
                    else:
                        v = float(mag)
                    formatted.append({"value": v, "units": str(r.units)})
                else:
                    formatted.append({"value": r})
            return json.dumps({"function": function, "results": formatted})
        else:
            return json.dumps({"function": function, "result": str(result)})

    except Exception as e:
        return json.dumps({
            "function": function,
            "error": f"{type(e).__name__}: {e}",
        })


@mcp.tool()
def wx_sounding(lat: float, lon: float, model: str = "hrrr") -> str:
    """Model-derived atmospheric sounding at a point — downloads pressure-level data
    and computes all convective parameters (CAPE, CIN, LCL, LFC, EL, shear, SRH,
    helicity, lapse rates, STP, precipitable water, Bunkers storm motion).

    Models: hrrr (3km), rap (13km), nam (12km), gfs (global)."""
    if not _has_metrust():
        return json.dumps({
            "error": "metrust + rusbie required. Install with: pip install metrust rusbie cfrust",
        })

    try:
        from rusbie import HerbieLatest
        from metrust import calc
        from metrust.units import units as ureg
        import numpy as np

        product = "prs" if model in ("hrrr", "rap") else None
        H = HerbieLatest(model=model, fxx=0, n=1, product=product)
        cycle_str = str(H.date)

        ds_tmp = H.xarray(":TMP:.*mb:", verbose=False)
        ds_dpt = H.xarray(":DPT:.*mb:", verbose=False)
        ds_u = H.xarray(":UGRD:.*mb:", verbose=False)
        ds_v = H.xarray(":VGRD:.*mb:", verbose=False)
        ds_hgt = H.xarray(":HGT:.*mb:", verbose=False)

        def _nearest(ds, lat_, lon_):
            lat_arr = ds.latitude.values
            lon_arr = ds.longitude.values
            if lat_arr.ndim == 1:
                j = np.argmin(np.abs(lat_arr - lat_))
                i = np.argmin(np.abs(lon_arr - lon_))
                vname = list(ds.data_vars)[0]
                vals = ds[vname].values
                while vals.ndim > 1:
                    if vals.shape[-2] > 1 and vals.shape[-1] > 1:
                        return vals[:, j, i] if vals.ndim == 3 else vals[j, i]
                    vals = vals.squeeze()
                return vals
            else:
                lon_g = lon_arr
                if lon_g.max() > 180:
                    lon_g = np.where(lon_g > 180, lon_g - 360, lon_g)
                dist = (lat_arr - lat_)**2 + (lon_g - lon_)**2
                j, i = np.unravel_index(dist.argmin(), dist.shape)
                vname = list(ds.data_vars)[0]
                vals = ds[vname].values
                if vals.ndim == 3:
                    return vals[:, j, i]
                elif vals.ndim == 2:
                    return vals[j, i]
                return vals

        # Pressure levels
        pres_coord = None
        pres_scale = 1.0
        for coord in ds_tmp.coords:
            vals = ds_tmp[coord].values
            if vals.ndim == 1 and len(vals) > 3:
                if 100 < vals.max() < 1100:
                    pres_coord = coord
                    break
                elif vals.max() > 50000:
                    pres_coord = coord
                    pres_scale = 0.01
                    break

        if pres_coord is None:
            return json.dumps({"error": "Could not identify pressure levels"})

        pressure = ds_tmp[pres_coord].values * pres_scale
        temp_k = _nearest(ds_tmp, lat, lon)
        dewp_k = _nearest(ds_dpt, lat, lon)
        u_ms = _nearest(ds_u, lat, lon)
        v_ms = _nearest(ds_v, lat, lon)
        hgt_m = _nearest(ds_hgt, lat, lon)

        sort_idx = np.argsort(pressure)[::-1]
        pressure = pressure[sort_idx]
        temp_k = temp_k[sort_idx]
        dewp_k = dewp_k[sort_idx]
        u_ms = u_ms[sort_idx]
        v_ms = v_ms[sort_idx]
        hgt_m = hgt_m[sort_idx]

        temp_c = temp_k - 273.15
        dewp_c = dewp_k - 273.15
        wspd_kt = np.sqrt(u_ms**2 + v_ms**2) * 1.94384
        wdir_deg = (270 - np.degrees(np.arctan2(v_ms, u_ms))) % 360

        p_q = ureg.Quantity(pressure, "hPa")
        t_q = ureg.Quantity(temp_c, "degC")
        td_q = ureg.Quantity(dewp_c, "degC")
        u_q = ureg.Quantity(u_ms, "m/s")
        v_q = ureg.Quantity(v_ms, "m/s")
        h_q = ureg.Quantity(hgt_m, "m")

        params = {}

        # Surface
        params["sfc_pressure_hpa"] = round(float(pressure[0]), 1)
        params["sfc_temp_c"] = round(float(temp_c[0]), 1)
        params["sfc_temp_f"] = round(float(temp_c[0]) * 9/5 + 32, 1)
        params["sfc_dewpoint_c"] = round(float(dewp_c[0]), 1)
        params["sfc_dewpoint_f"] = round(float(dewp_c[0]) * 9/5 + 32, 1)
        params["sfc_wind_kt"] = round(float(wspd_kt[0]), 1)
        params["sfc_wind_dir"] = round(float(wdir_deg[0]))

        # LCL
        try:
            lcl_p, lcl_t = calc.lcl(p_q[0], t_q[0], td_q[0])
            params["lcl_pressure_hpa"] = round(float(lcl_p.magnitude), 1)
            params["lcl_temp_c"] = round(float(lcl_t.magnitude), 1)
            lcl_hgt_idx = np.argmin(np.abs(pressure - float(lcl_p.magnitude)))
            params["lcl_height_m_agl"] = round(float(hgt_m[lcl_hgt_idx] - hgt_m[0]))
        except Exception:
            pass

        # LFC
        try:
            lfc_p, lfc_t = calc.lfc(p_q, t_q, td_q)
            params["lfc_pressure_hpa"] = round(float(lfc_p.magnitude), 1)
        except Exception:
            pass

        # EL
        try:
            el_p, el_t = calc.el(p_q, t_q, td_q)
            params["el_pressure_hpa"] = round(float(el_p.magnitude), 1)
        except Exception:
            pass

        # CAPE/CIN
        try:
            cape, cin = calc.surface_based_cape_cin(p_q, t_q, td_q)
            params["sbcape_jkg"] = round(float(cape.magnitude), 1)
            params["sbcin_jkg"] = round(float(cin.magnitude), 1)
        except Exception:
            pass

        try:
            mlcape, mlcin = calc.mixed_layer_cape_cin(p_q, t_q, td_q)
            params["mlcape_jkg"] = round(float(mlcape.magnitude), 1)
            params["mlcin_jkg"] = round(float(mlcin.magnitude), 1)
        except Exception:
            pass

        try:
            mucape, mucin = calc.most_unstable_cape_cin(p_q, t_q, td_q)
            params["mucape_jkg"] = round(float(mucape.magnitude), 1)
            params["mucin_jkg"] = round(float(mucin.magnitude), 1)
        except Exception:
            pass

        # Indices
        try:
            li = calc.lifted_index(p_q, t_q, td_q)
            params["lifted_index"] = round(float(li.magnitude), 1)
        except Exception:
            pass

        try:
            ki = calc.k_index(p_q, t_q, td_q)
            params["k_index"] = round(float(ki.magnitude), 1)
        except Exception:
            pass

        try:
            tt = calc.total_totals(p_q, t_q, td_q)
            params["total_totals"] = round(float(tt.magnitude), 1)
        except Exception:
            pass

        # Shear
        try:
            bs = calc.bulk_shear(p_q, u_q, v_q, height=h_q, depth=ureg.Quantity(6000, "m"))
            bs_mag = float(np.sqrt(bs[0].magnitude**2 + bs[1].magnitude**2))
            params["bulk_shear_0_6km_kt"] = round(bs_mag * 1.94384, 1)
        except Exception:
            pass

        try:
            bs1 = calc.bulk_shear(p_q, u_q, v_q, height=h_q, depth=ureg.Quantity(1000, "m"))
            bs1_mag = float(np.sqrt(bs1[0].magnitude**2 + bs1[1].magnitude**2))
            params["bulk_shear_0_1km_kt"] = round(bs1_mag * 1.94384, 1)
        except Exception:
            pass

        # SRH
        try:
            srh3 = calc.storm_relative_helicity(p_q, u_q, v_q, h_q, depth=ureg.Quantity(3000, "m"))
            if hasattr(srh3, '__len__') and len(srh3) >= 3:
                params["srh_0_3km"] = round(float(srh3[2].magnitude), 1)
            else:
                params["srh_0_3km"] = round(float(srh3.magnitude), 1)
        except Exception:
            pass

        try:
            srh1 = calc.storm_relative_helicity(p_q, u_q, v_q, h_q, depth=ureg.Quantity(1000, "m"))
            if hasattr(srh1, '__len__') and len(srh1) >= 3:
                params["srh_0_1km"] = round(float(srh1[2].magnitude), 1)
            else:
                params["srh_0_1km"] = round(float(srh1.magnitude), 1)
        except Exception:
            pass

        # Precipitable water
        try:
            pw = calc.precipitable_water(p_q, td_q)
            params["precipitable_water_mm"] = round(float(pw.magnitude), 1)
        except Exception:
            pass

        # Bunkers
        try:
            rm, lm, mean = calc.bunkers_storm_motion(p_q, u_q, v_q, h_q)
            rm_spd = float(np.sqrt(rm[0].magnitude**2 + rm[1].magnitude**2)) * 1.94384
            params["bunkers_rm_kt"] = round(rm_spd, 1)
        except Exception:
            pass

        # STP
        try:
            stp = calc.significant_tornado(
                ureg.Quantity(params.get("sbcape_jkg", 0), "J/kg"),
                ureg.Quantity(params.get("lcl_height_m_agl", 2000), "m"),
                ureg.Quantity(params.get("srh_0_1km", 0), "m^2/s^2"),
                ureg.Quantity(params.get("bulk_shear_0_6km_kt", 0) / 1.94384, "m/s"),
            )
            params["stp_fixed"] = round(float(stp.magnitude), 2)
        except Exception:
            pass

        # Lapse rates
        try:
            sfc_idx = 0
            idx_3km = np.argmin(np.abs(hgt_m - (hgt_m[0] + 3000)))
            if idx_3km > sfc_idx:
                lr_03 = -(temp_c[idx_3km] - temp_c[sfc_idx]) / ((hgt_m[idx_3km] - hgt_m[sfc_idx]) / 1000)
                params["lapse_rate_0_3km_c_km"] = round(float(lr_03), 1)
            idx_700 = np.argmin(np.abs(pressure - 700))
            idx_500 = np.argmin(np.abs(pressure - 500))
            if idx_700 != idx_500:
                lr_75 = -(temp_c[idx_500] - temp_c[idx_700]) / ((hgt_m[idx_500] - hgt_m[idx_700]) / 1000)
                params["lapse_rate_700_500_c_km"] = round(float(lr_75), 1)
        except Exception:
            pass

        # Freezing level
        try:
            freeze_idx = np.where(temp_c <= 0)[0]
            if len(freeze_idx) > 0:
                params["freezing_level_m_agl"] = round(float(hgt_m[freeze_idx[0]] - hgt_m[0]))
        except Exception:
            pass

        # Profile
        profile = []
        for p_level in [1000, 925, 850, 700, 500, 300, 250]:
            idx = np.argmin(np.abs(pressure - p_level))
            if abs(pressure[idx] - p_level) < 25:
                profile.append({
                    "pressure_hpa": round(float(pressure[idx])),
                    "height_m": round(float(hgt_m[idx])),
                    "temp_c": round(float(temp_c[idx]), 1),
                    "dewpoint_c": round(float(dewp_c[idx]), 1),
                    "wind_dir": round(float(wdir_deg[idx])),
                    "wind_kt": round(float(wspd_kt[idx]), 1),
                })

        return json.dumps({
            "location": {"lat": lat, "lon": lon},
            "model": model,
            "cycle": cycle_str,
            "parameters": params,
            "profile": profile,
            "levels_available": len(pressure),
        })

    except ImportError as e:
        return json.dumps({"error": f"Missing package: {e}"})
    except Exception as e:
        return json.dumps({"error": f"sounding failed: {type(e).__name__}: {e}"})


# ===========================================================================
# Main
# ===========================================================================

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Weather MCP Server")
    parser.add_argument("--port", type=int, help="Run SSE transport on this port")
    cli_args = parser.parse_args()

    # Log available tiers
    tiers = ["Data (7 tools)"]
    if _has_rustweather():
        tiers.append("Model images")
    if _has_radar_render():
        tiers.append("Radar images")
    if _has_metrust():
        tiers.append("Calculations (205 functions)")
    logger.info("Weather MCP starting — available: %s", ", ".join(tiers))

    if cli_args.port:
        mcp.run(transport="sse", port=cli_args.port)
    else:
        mcp.run()
