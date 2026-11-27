"""Weather MCP server backed by the free Open-Meteo geocoding and forecast APIs.

No API key is required for non-commercial/demo use. The city is explicit input;
this server never guesses or reads a user's precise location.
"""
from __future__ import annotations

import json
from typing import Any

import httpx
from fastmcp import FastMCP

mcp = FastMCP(
    name="Weather Server",
    instructions=(
        "Provide current conditions and short-range forecasts for a named city. "
        "Always state the location and timezone returned by the provider."
    ),
)

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog", 51: "Light drizzle",
    53: "Moderate drizzle", 55: "Dense drizzle", 56: "Freezing drizzle",
    57: "Heavy freezing drizzle", 61: "Slight rain", 63: "Moderate rain",
    65: "Heavy rain", 66: "Freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
    77: "Snow grains", 80: "Slight rain showers", 81: "Moderate rain showers",
    82: "Violent rain showers", 85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Thunderstorm with heavy hail",
}


@mcp.tool(
    name="get_weather",
    description=(
        "Get current weather and a daily forecast for a named city using Open-Meteo. "
        "Args: city (city/town name), forecast_days (1-7, default 3). "
        "Do not invent a city; ask the user if location is unclear."
    ),
)
async def get_weather(city: str, forecast_days: int = 3) -> str:
    city = city.strip()
    if not city:
        return json.dumps({"error": "Please provide a city name."})
    if not 1 <= forecast_days <= 7:
        return json.dumps({"error": "forecast_days must be between 1 and 7."})

    timeout = httpx.Timeout(12.0, connect=5.0)
    headers = {"User-Agent": "ProductivityAgent-Demo/1.0"}
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
            geo_response = await client.get(
                GEOCODING_URL,
                params={"name": city, "count": 1, "language": "en", "format": "json"},
            )
            geo_response.raise_for_status()
            locations = geo_response.json().get("results") or []
            if not locations:
                return json.dumps({"error": f"No matching location found for '{city}'."})

            place: dict[str, Any] = locations[0]
            response = await client.get(
                FORECAST_URL,
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": "temperature_2m,relative_humidity_2m,apparent_temperature,is_day,precipitation,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "forecast_days": forecast_days,
                    "timezone": "auto",
                },
            )
            response.raise_for_status()
            payload = response.json()

        current = payload.get("current", {})
        current_code = current.get("weather_code")
        daily = payload.get("daily", {})
        forecast = []
        for index, date in enumerate(daily.get("time", [])):
            code = daily.get("weather_code", [None] * len(daily.get("time", [])))[index]
            forecast.append({
                "date": date,
                "conditions": WEATHER_CODES.get(code, "Unknown conditions"),
                "high_c": daily.get("temperature_2m_max", [None] * len(daily.get("time", [])))[index],
                "low_c": daily.get("temperature_2m_min", [None] * len(daily.get("time", [])))[index],
                "precipitation_probability_percent": daily.get("precipitation_probability_max", [None] * len(daily.get("time", [])))[index],
            })
        result = {
            "provider": "Open-Meteo",
            "attribution": "Weather data by Open-Meteo (https://open-meteo.com/)",
            "location": {
                "name": place.get("name"), "admin1": place.get("admin1"),
                "country": place.get("country"), "timezone": payload.get("timezone"),
            },
            "current": {
                "time": current.get("time"),
                "temperature_c": current.get("temperature_2m"),
                "feels_like_c": current.get("apparent_temperature"),
                "humidity_percent": current.get("relative_humidity_2m"),
                "precipitation_mm": current.get("precipitation"),
                "wind_speed_kmh": current.get("wind_speed_10m"),
                "conditions": WEATHER_CODES.get(current_code, "Unknown conditions"),
            },
            "daily_forecast": forecast,
            "source_note": "Weather data is provided by Open-Meteo and may be delayed or approximate.",
        }
        return json.dumps(result, indent=2)
    except httpx.HTTPError as exc:
        return json.dumps({"error": "Weather provider is temporarily unavailable.", "details": str(exc)[:300]})
    except (KeyError, TypeError, ValueError) as exc:
        return json.dumps({"error": "Unexpected weather response format.", "details": str(exc)[:300]})


if __name__ == "__main__":
    mcp.run()
