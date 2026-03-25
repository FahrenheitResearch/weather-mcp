# Weather MCP — Tool Guide

You have 12 weather tools via the `weather` MCP server. Use them to build weather apps, analyze conditions, render model imagery, and perform meteorological calculations.

## Tool Selection

| User wants... | Tool |
|---|---|
| Current conditions | `wx_conditions` |
| Forecast | `wx_forecast` |
| Warnings/watches/advisories | `wx_alerts` |
| Raw METAR | `wx_metar` |
| Quick overview | `wx_brief` (conditions + forecast + alerts in one call) |
| International weather | `wx_global` |
| Severe weather outlook | `wx_severe` |
| Model map (CAPE, temp, wind, etc.) | `wx_model_image` |
| Radar imagery | `wx_radar_image` |
| Radar + storm cells | `wx_storm_image` |
| Meteorological calculation | `wx_calc` |
| Atmospheric sounding | `wx_sounding` |

## Rules

1. **Start lightweight.** Use `wx_conditions` or `wx_brief` before heavier tools.
2. **Images only when needed.** Don't call image tools unless building a visual app or the user wants to SEE something.
3. **US vs international.** Use `wx_global` for non-US locations.
4. **Don't stack redundant calls.** `wx_brief` already includes conditions + forecast + alerts.
5. **BATCH model images.** NEVER call `wx_model_image` multiple times for different variables. Use comma-separated vars in ONE call: `var="cape,helicity,uh,srh"`. This renders all images at once.
6. **ZOOM to the area of interest.** When building for a specific region, ALWAYS pass lat/lon and radius_km. Don't show full CONUS when the user cares about one state.

## Alerts & Map Overlays

`wx_alerts` returns **GeoJSON geometry** for every alert — polygons ready for Mapbox/Leaflet/MapLibre overlays.

### Filtering alerts by type
Use the `event_type` parameter to filter:
- `event_type="Red Flag Warning"` — fire weather warnings
- `event_type="Fire Weather Watch"` — fire weather watches
- `event_type="Tornado Warning"` — tornado warnings
- `event_type="Severe Thunderstorm"` — severe storms
- Leave empty for all alerts

### Overlay pattern (Mapbox GL JS)
```javascript
// Fetch alerts and add as map layer
const alerts = await fetch('/api/alerts?state=CA');
const geojson = {
  type: "FeatureCollection",
  features: alerts.alerts
    .filter(a => a.geometry)
    .map(a => ({ type: "Feature", geometry: a.geometry, properties: a }))
};
map.addSource('alerts', { type: 'geojson', data: geojson });
map.addLayer({
  id: 'alert-polygons',
  type: 'fill',
  source: 'alerts',
  paint: {
    'fill-color': ['match', ['get', 'severity'],
      'Extreme', '#ff0000', 'Severe', '#ff6600',
      'Moderate', '#ffcc00', '#888888'],
    'fill-opacity': 0.3
  }
});
```

## Model Images

22+ fields rendered with Solarpower07 color tables. Lambert Conformal projection, state/country borders, colorbars.

**Variables:** cape, mlcape, mucape, cin, refl, temp, dewpoint, rh, gust, wind, srh, srh01, helicity, uh, pwat, precip, mslp, heights_500, vorticity_500, stp, scp, ehi, bulk_shear, shear_0_6km, shear_0_1km, cloud

**Models:** hrrr (3km hourly 0-48h), nam (12km 6-hourly 0-84h), rap (13km hourly 0-51h)

**Zoom examples:**
- "Ohio Valley" → `lat=39.5, lon=-83, radius_km=400`
- "Texas" → `lat=31.5, lon=-99, radius_km=500`
- "Southeast" → `lat=33, lon=-85, radius_km=600`
- "Southern California" → `lat=34, lon=-118, radius_km=200`

## Meteorological Calculations (wx_calc)

205 Rust-backed functions verified against MetPy. Pass function name + args with units.

### Common functions
```
dewpoint_from_relative_humidity  wind_speed  wind_direction
wind_chill  heat_index  wet_bulb_temperature
lcl  lfc  el  cape_cin
surface_based_cape_cin  mixed_layer_cape_cin
potential_temperature  equivalent_potential_temperature
fosberg_fire_weather_index  bulk_shear
storm_relative_helicity  lifted_index
k_index  total_totals  precipitable_water
```

### Examples
- Dewpoint: `function="dewpoint_from_relative_humidity", args={"temperature": "30 degC", "relative_humidity": "65 percent"}`
- Wind chill: `function="wind_chill", args={"temperature": "-5 degC", "speed": "30 km/hr"}`
- Heat index: `function="heat_index", args={"temperature": "95 degF", "relative_humidity": "60 percent"}`
- LCL: `function="lcl", args={"pressure": "1000 hPa", "temperature": "30 degC", "dewpoint": "20 degC"}`
- Fosberg FWI: `function="fosberg_fire_weather_index", args={"temperature": "35 degC", "relative_humidity": "10 percent", "wind_speed": "30 km/hr"}`

## Soundings (wx_sounding)

Full atmospheric profile at a point with all derived parameters: CAPE/CIN (SB, ML, MU), LCL/LFC/EL, lifted index, K-index, total totals, bulk shear (0-1km, 0-6km), SRH (0-1km, 0-3km), Bunkers storm motion, STP, lapse rates, precipitable water, freezing level, and standard-level profiles.

## Package Tiers

The server gracefully degrades based on what's installed:

| Tier | Tools | Requires |
|------|-------|----------|
| Data | wx_conditions, wx_forecast, wx_alerts, wx_metar, wx_brief, wx_global, wx_severe | `requests` only |
| Model images | wx_model_image | `rustweather`, `rusbie`, `cfrust` |
| Radar images | wx_radar_image, wx_storm_image | `radar-render` binary (rustdar) |
| Calculations | wx_calc, wx_sounding | `metrust`, `rusbie`, `cfrust` |

Tools that aren't available return helpful install instructions instead of cryptic errors.
