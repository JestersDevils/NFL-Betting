"""Kickoff-window forecast from Open-Meteo (free, no key) at the home stadium."""
from datetime import datetime, timedelta, timezone

from ..http import get_json

URL = "https://api.open-meteo.com/v1/forecast"

WMO = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Fog",
       51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 61: "Light rain", 63: "Rain",
       65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain", 71: "Light snow", 73: "Snow",
       75: "Heavy snow", 77: "Snow grains", 80: "Rain showers", 81: "Rain showers",
       82: "Heavy showers", 85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
       96: "Thunderstorm w/ hail", 99: "Thunderstorm w/ hail"}


def forecast(lat, lon, kickoff_iso):
    ko = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00"))
    now = datetime.now(timezone.utc)
    if ko < now - timedelta(hours=4) or ko > now + timedelta(days=15):
        return None
    data, _ = get_json(URL, {
        "latitude": lat, "longitude": lon,
        "hourly": "temperature_2m,precipitation_probability,precipitation,wind_speed_10m,wind_gusts_10m,weather_code",
        "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch",
        "timezone": "UTC", "start_date": ko.date().isoformat(),
        "end_date": (ko + timedelta(hours=4)).date().isoformat(),
    })
    h = data.get("hourly") or {}
    times = [datetime.fromisoformat(t).replace(tzinfo=timezone.utc) for t in h.get("time", [])]
    # game window: kickoff through +3h
    idx = [i for i, t in enumerate(times) if ko - timedelta(minutes=30) <= t <= ko + timedelta(hours=3)]
    if not idx:
        return None

    def avg(k):
        vals = [h[k][i] for i in idx if h.get(k) and h[k][i] is not None]
        return sum(vals) / len(vals) if vals else None

    def mx(k):
        vals = [h[k][i] for i in idx if h.get(k) and h[k][i] is not None]
        return max(vals) if vals else None

    codes = [h["weather_code"][i] for i in idx if h.get("weather_code")]
    worst = max(codes) if codes else None
    return {
        "temp_f": avg("temperature_2m"), "wind_mph": avg("wind_speed_10m"), "gust_mph": mx("wind_gusts_10m"),
        "precip_prob": mx("precipitation_probability"),
        "precip_in": sum(h["precipitation"][i] or 0 for i in idx) if h.get("precipitation") else None,
        "description": WMO.get(worst, ""),
    }
