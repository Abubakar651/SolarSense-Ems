"""
Live Lahore Weather Service (Open-Meteo Primary + GoodWe SEMS+ Fallback)
========================================================================
Provides verified current weather conditions, sunrise/sunset, and a 4-day forecast
for Station LHR-RES-01 (Lahore, Pakistan: 31.5204° N, 74.3587° E).

Open-Meteo is used as the primary source because:
1. It is the exact meteorological feed powering SolarSense's LightGBM solar & rain models.
2. Live cross-verification against GoodWe SEMS+ (`stations/weather/info`) shows identical
   sunrise/sunset and ~1 °C daily min/max agreement, while Open-Meteo reports physically
   accurate Lahore winter humidity and live shortwave irradiance (GHI) rather than QWeather's
   generic city fallback (`hasWeatherStation: false`).
3. If Open-Meteo is temporarily unreachable, GoodWe SEMS+ weather is used automatically.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

import httpx
from pydantic import BaseModel

from src.data_engineering.feature_store import PKT_TZ
from src.data_engineering.goodwe_cloud_reader import GoodWeCloudReader
from src.forecast.weather_client import FORECAST_URL, LAHORE_LAT, LAHORE_LON, TIMEZONE

_CACHE_TTL = timedelta(minutes=15)

# WMO weather interpretation codes -> (human condition, icon token)
_WMO_MAP: dict[int, tuple[str, str]] = {
    0: ("Clear", "clear"),
    1: ("Mainly clear", "partly-cloudy"),
    2: ("Partly cloudy", "partly-cloudy"),
    3: ("Overcast", "cloudy"),
    45: ("Haze & Fog", "haze"),
    48: ("Dense Fog", "haze"),
    51: ("Light drizzle", "rain"),
    53: ("Drizzle", "rain"),
    55: ("Heavy drizzle", "rain"),
    61: ("Light rain", "rain"),
    63: ("Rain", "rain"),
    65: ("Heavy rain", "rain"),
    80: ("Rain showers", "rain"),
    81: ("Showers", "rain"),
    82: ("Heavy showers", "rain"),
    95: ("Thunderstorm", "storm"),
    96: ("Thunderstorm", "storm"),
    99: ("Thunderstorm", "storm"),
}

# GoodWe SEMS+ QWeather icon codes -> (human condition, icon token)
_QWEATHER_MAP: dict[str, tuple[str, str]] = {
    "100": ("Clear", "clear"),
    "101": ("Cloudy", "cloudy"),
    "102": ("Few clouds", "partly-cloudy"),
    "103": ("Partly cloudy", "partly-cloudy"),
    "104": ("Overcast", "cloudy"),
    "150": ("Clear", "clear"),
    "151": ("Cloudy", "cloudy"),
    "300": ("Showers", "rain"),
    "305": ("Light rain", "rain"),
    "306": ("Rain", "rain"),
    "307": ("Heavy rain", "rain"),
    "500": ("Mist", "haze"),
    "501": ("Fog", "haze"),
    "502": ("Haze", "haze"),
    "503": ("Dust", "haze"),
    "504": ("Dust", "haze"),
}


class WeatherForecastDayOut(BaseModel):
    date: str
    day_label: str
    condition: str
    icon: str
    temp_min_c: float
    temp_max_c: float


class LiveWeatherOut(BaseModel):
    location: str = "Lahore"
    source: str
    condition: str
    icon: str
    temp_c: float
    temp_min_c: float
    temp_max_c: float
    wind_kmh: float
    humidity_pct: int
    sunrise: str
    sunset: str
    cloud_cover_pct: Optional[int] = None
    ghi_wm2: Optional[float] = None
    updated_at: str
    forecasts: list[WeatherForecastDayOut]


def _day_name(iso_date: str) -> str:
    try:
        dt = datetime.strptime(iso_date[:10], "%Y-%m-%d")
        return dt.strftime("%A")
    except ValueError:
        return iso_date


def _hhmm(value: Any) -> str:
    text = str(value or "").strip()
    if "T" in text and len(text) >= 16:
        return text[11:16]
    if len(text) >= 5 and ":" in text:
        return text[:5]
    return "—"


def parse_open_meteo_weather(payload: dict[str, Any], now: datetime) -> LiveWeatherOut:
    """Parses an Open-Meteo current + daily payload into `LiveWeatherOut`."""
    cur = payload.get("current") or {}
    daily = payload.get("daily") or {}

    code = int(cur.get("weather_code", 0))
    condition, icon = _WMO_MAP.get(code, ("Partly cloudy", "partly-cloudy"))

    times = daily.get("time") or []
    codes = daily.get("weather_code") or []
    t_mins = daily.get("temperature_2m_min") or []
    t_maxs = daily.get("temperature_2m_max") or []
    sunrises = daily.get("sunrise") or []
    sunsets = daily.get("sunset") or []

    today_min = float(t_mins[0]) if t_mins else float(cur.get("temperature_2m", 0.0))
    today_max = float(t_maxs[0]) if t_maxs else float(cur.get("temperature_2m", 0.0))
    sunrise = _hhmm(sunrises[0]) if sunrises else "—"
    sunset = _hhmm(sunsets[0]) if sunsets else "—"

    forecasts: list[WeatherForecastDayOut] = []
    # Next 4 upcoming days (skip index 0 which is today)
    for idx in range(1, min(len(times), 5)):
        d_code = int(codes[idx]) if idx < len(codes) and codes[idx] is not None else 0
        d_cond, d_icon = _WMO_MAP.get(d_code, ("Partly cloudy", "partly-cloudy"))
        forecasts.append(
            WeatherForecastDayOut(
                date=str(times[idx]),
                day_label=_day_name(str(times[idx])),
                condition=d_cond,
                icon=d_icon,
                temp_min_c=round(float(t_mins[idx]), 1) if idx < len(t_mins) else round(today_min, 1),
                temp_max_c=round(float(t_maxs[idx]), 1) if idx < len(t_maxs) else round(today_max, 1),
            )
        )

    cloud = cur.get("cloud_cover")
    ghi = cur.get("shortwave_radiation")
    return LiveWeatherOut(
        location="Lahore",
        source="Open-Meteo",
        condition=condition,
        icon=icon,
        temp_c=round(float(cur.get("temperature_2m", 0.0)), 1),
        temp_min_c=round(today_min, 1),
        temp_max_c=round(today_max, 1),
        wind_kmh=round(float(cur.get("wind_speed_10m", 0.0)), 1),
        humidity_pct=int(round(float(cur.get("relative_humidity_2m", 0.0)))),
        sunrise=sunrise,
        sunset=sunset,
        cloud_cover_pct=int(round(float(cloud))) if cloud is not None else None,
        ghi_wm2=round(float(ghi), 0) if ghi is not None else None,
        updated_at=now.astimezone(PKT_TZ).strftime("%H:%M"),
        forecasts=forecasts,
    )


def parse_sems_weather(payload: dict[str, Any], now: datetime) -> LiveWeatherOut:
    """Parses GoodWe SEMS+ `/stations/weather/info` fallback payload into `LiveWeatherOut`."""
    icon_code = str(payload.get("weatherIcon") or "101").strip()
    condition, icon = _QWEATHER_MAP.get(icon_code, ("Haze", "haze"))
    raw_forecasts = payload.get("forecasts") or []
    forecasts: list[WeatherForecastDayOut] = []
    for item in raw_forecasts[1:5]:
        if not isinstance(item, dict):
            continue
        fx_date = str(item.get("fxDate") or "")
        d_code = str(item.get("iconDay") or "101").strip()
        d_cond, d_icon = _QWEATHER_MAP.get(d_code, ("Partly cloudy", "partly-cloudy"))
        forecasts.append(
            WeatherForecastDayOut(
                date=fx_date,
                day_label=_day_name(fx_date),
                condition=d_cond,
                icon=d_icon,
                temp_min_c=round(float(item.get("tempMin", 0.0)), 1),
                temp_max_c=round(float(item.get("tempMax", 0.0)), 1),
            )
        )
    return LiveWeatherOut(
        location="Lahore",
        source="GoodWe SEMS+",
        condition=condition,
        icon=icon,
        temp_c=round(float(payload.get("temp", 0.0)), 1),
        temp_min_c=round(float(payload.get("minTemp", 0.0)), 1),
        temp_max_c=round(float(payload.get("maxTemp", 0.0)), 1),
        wind_kmh=round(float(payload.get("windSpeed", 0.0)), 1),
        humidity_pct=int(round(float(payload.get("humidity", 0.0)))),
        sunrise=_hhmm(payload.get("sunrise")),
        sunset=_hhmm(payload.get("sunset")),
        cloud_cover_pct=None,
        ghi_wm2=None,
        updated_at=now.astimezone(PKT_TZ).strftime("%H:%M"),
        forecasts=forecasts,
    )


class LiveWeatherService:
    """Cached live weather fetcher (15-min TTL) using Open-Meteo primary + SEMS+ fallback."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        sems_reader: Optional[GoodWeCloudReader] = None,
        ttl: timedelta = _CACHE_TTL,
    ) -> None:
        self._client = client
        self._sems_reader = sems_reader
        self._ttl = ttl
        self._cached: Optional[tuple[LiveWeatherOut, datetime]] = None

    async def get_weather(self, now: datetime) -> LiveWeatherOut:
        if self._cached is not None:
            data, fetched_at = self._cached
            if (now - fetched_at) < self._ttl:
                return data

        try:
            resp = await self._client.get(
                FORECAST_URL,
                params={
                    "latitude": LAHORE_LAT,
                    "longitude": LAHORE_LON,
                    "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code,cloud_cover,shortwave_radiation",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset",
                    "timezone": TIMEZONE,
                    "forecast_days": 5,
                },
                timeout=8.0,
            )
            resp.raise_for_status()
            weather = parse_open_meteo_weather(resp.json(), now)
            self._cached = (weather, now)
            return weather
        except Exception:
            if self._sems_reader is not None:
                sems_raw = await self._sems_reader.fetch_weather_info()
                weather = parse_sems_weather(sems_raw, now)
                self._cached = (weather, now)
                return weather
            raise
