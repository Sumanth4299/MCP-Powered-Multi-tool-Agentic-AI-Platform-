"""
FastMCP Indian Government Holiday Server.
Inspects local curated holiday dataset for 2026 scheduling validation.
"""

from datetime import datetime
import json
from pathlib import Path
from typing import Any

try:
    from mcp.server.fastmcp import FastMCP, Context  # type: ignore[attr-defined]
except (ImportError, AttributeError):
    from fastmcp import FastMCP, Context  # type: ignore[no-redef]

mcp = FastMCP(
    name="Holiday Checker Server",
    instructions="Inspects gazetted and state public holidays for India in 2026.",
)

DATA_PATH = Path(__file__).parent.parent / "data" / "holidays.json"


def _load_holidays() -> list[dict[str, Any]]:
    if not DATA_PATH.exists():
        return []
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


@mcp.tool(
    name="check_holidays",
    description="Check if a specific date or date range contains Indian national or regional government holidays.",
)
async def check_holidays(
    date: str,
    region: str | None = "India",
    ctx: Any = None,
) -> str:
    """
    Args:
        date: Target date formatted as 'YYYY-MM-DD' (e.g., '2026-10-02').
        region: Geographic scope to include ('India', 'Telangana', etc.).
    """
    try:
        query_date = datetime.strptime(date.strip(), "%Y-%m-%d").date()
    except ValueError:
        return json.dumps({"error": f"Invalid date format: '{date}'. Use YYYY-MM-DD."})

    holidays = _load_holidays()
    target_region = (region or "India").lower()

    matches = []
    for h in holidays:
        h_date = datetime.strptime(h["date"], "%Y-%m-%d").date()
        h_region = h.get("region", "India").lower()

        if h_date == query_date:
            if target_region == "all" or h_region in ["india", target_region]:
                matches.append(h)

    if not matches:
        return json.dumps({
            "is_holiday": False,
            "date": date,
            "region": region,
            "message": f"No official public holidays detected on {date} for {region}."
        })

    return json.dumps({
        "is_holiday": True,
        "date": date,
        "holidays": matches,
        "message": f"Detected {len(matches)} official holiday(s) on {date}: {', '.join([m['name'] for m in matches])}."
    }, indent=2)


@mcp.tool(
    name="list_holidays",
    description=(
        "List Indian public holidays in a date range. Args: start_date and end_date "
        "(YYYY-MM-DD), region (India, Telangana, etc.; default India). The bundled dataset "
        "currently covers 2026 only, so always disclose that coverage limitation."
    ),
)
async def list_holidays(
    start_date: str, end_date: str, region: str = "India"
) -> str:
    try:
        start = datetime.strptime(start_date.strip(), "%Y-%m-%d").date()
        end = datetime.strptime(end_date.strip(), "%Y-%m-%d").date()
    except ValueError:
        return json.dumps({"error": "Dates must use YYYY-MM-DD format."})
    if end < start:
        return json.dumps({"error": "end_date must be on or after start_date."})
    if (end - start).days > 366:
        return json.dumps({"error": "Date range cannot exceed 367 days."})

    target_region = (region or "India").strip().lower()
    matches = []
    for holiday in _load_holidays():
        try:
            holiday_date = datetime.strptime(holiday["date"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            continue
        holiday_region = str(holiday.get("region", "India")).lower()
        if start <= holiday_date <= end and (
            target_region == "all" or holiday_region in {"india", target_region}
        ):
            matches.append(holiday)
    matches.sort(key=lambda item: item["date"])
    return json.dumps({
        "region": region, "start_date": start_date, "end_date": end_date,
        "holidays": matches, "count": len(matches),
        "dataset_coverage": "2026 only",
        "coverage_warning": "This bundled demo dataset covers 2026 only; an empty result outside 2026 does not confirm a working day.",
    }, indent=2)


if __name__ == "__main__":
    mcp.run()
