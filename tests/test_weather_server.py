import json
import pytest

from mcp_servers.weather_server import get_weather


@pytest.mark.asyncio
async def test_weather_requires_a_city():
    result = json.loads(await get_weather("   "))
    assert "error" in result


@pytest.mark.asyncio
async def test_weather_limits_forecast_horizon():
    result = json.loads(await get_weather("Hyderabad", forecast_days=8))
    assert "error" in result
    assert "1 and 7" in result["error"]
