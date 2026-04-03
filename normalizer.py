"""
Parses the Manheim weekly run list CSV into normalized ManheimVehicle objects.

Manheim's CSV export doesn't have a fixed schema — column names shift slightly
depending on the auction location and export method. This normalizer handles
the known variants and falls back gracefully on missing fields.

Expected columns (flexible matching):
    VIN, Year, Make, Model, Trim, Odometer/Mileage, Color, CR Grade,
    Days in Inventory, Seller Type, Lane, Run Date, MMR
"""

from __future__ import annotations
import io
import logging
from datetime import datetime
from typing import Optional

import pandas as pd

from app.models.vehicle import ManheimVehicle

logger = logging.getLogger(__name__)

# Map of known Manheim column name variants → our canonical name
COLUMN_ALIASES: dict[str, str] = {
    # VIN
    "vin": "vin",
    "vehicle identification number": "vin",
    # Year
    "year": "year",
    "model year": "year",
    "yr": "year",
    # Make
    "make": "make",
    "manufacturer": "make",
    # Model
    "model": "model",
    # Trim
    "trim": "trim",
    "series": "trim",
    "trim level": "trim",
    # Mileage
    "mileage": "mileage",
    "odometer": "mileage",
    "miles": "mileage",
    "odometer reading": "mileage",
    # Color
    "color": "color",
    "ext color": "color",
    "exterior color": "color",
    # CR Grade
    "cr": "condition_grade",
    "cr grade": "condition_grade",
    "condition": "condition_grade",
    "condition grade": "condition_grade",
    # Lot days
    "days in inventory": "lot_days",
    "days on lot": "lot_days",
    "lot days": "lot_days",
    "age": "lot_days",
    # Seller
    "seller type": "seller_type",
    "seller": "seller_type",
    "consignor type": "seller_type",
    # Lane
    "lane": "lane",
    "run lane": "lane",
    # Run date
    "run date": "run_date",
    "auction date": "run_date",
    "sale date": "run_date",
    # MMR
    "mmr": "mmr",
    "manheim market report": "mmr",
    "market value": "mmr",
    # Run number
    "run number": "run_number",
    "run #": "run_number",
    "run no": "run_number",
    "run": "run_number",
    "lot number": "run_number",
}


def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Rename DataFrame columns to canonical names using COLUMN_ALIASES."""
    renamed = {}
    for col in df.columns:
        canonical = COLUMN_ALIASES.get(col.strip().lower())
        if canonical:
            renamed[col] = canonical
    return df.rename(columns=renamed)


def _parse_mileage(val) -> Optional[int]:
    if pd.isna(val):
        return None
    try:
        return int(str(val).replace(",", "").replace(" mi", "").strip())
    except (ValueError, TypeError):
        return None


def _parse_float(val) -> Optional[float]:
    if pd.isna(val):
        return None
    try:
        return float(str(val).replace("$", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def _parse_int(val) -> Optional[int]:
    f = _parse_float(val)
    return int(f) if f is not None else None


def _parse_date(val) -> Optional[datetime]:
    if pd.isna(val):
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(str(val).strip(), fmt)
        except ValueError:
            continue
    return None


def parse_runlist_csv(
    content: bytes | str,
    auction_date: Optional[datetime] = None,
) -> tuple[list[ManheimVehicle], list[dict]]:
    """
    Parse a Manheim run list CSV.

    Returns:
        vehicles: successfully parsed ManheimVehicle objects
        errors: list of {row_index, vin, error} for rows that failed

    Args:
        content: raw CSV bytes or string
        auction_date: override run_date for all rows (used when CSV lacks date)
    """
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig")  # handle BOM from Excel exports

    df = pd.read_csv(io.StringIO(content), dtype=str, keep_default_na=False)
    df = df.replace("", None)
    df = _normalize_columns(df)

    # Drop completely empty rows
    df = df.dropna(how="all")

    vehicles: list[ManheimVehicle] = []
    errors: list[dict] = []

    for idx, row in df.iterrows():
        raw_vin = row.get("vin")
        if not raw_vin or len(str(raw_vin).strip()) < 11:
            errors.append({"row": idx, "vin": raw_vin, "error": "Missing or invalid VIN"})
            continue

        raw_year = _parse_int(row.get("year"))
        if not raw_year or raw_year < 1990 or raw_year > datetime.now().year + 2:
            errors.append({"row": idx, "vin": raw_vin, "error": f"Invalid year: {row.get('year')}"})
            continue

        raw_mileage = _parse_mileage(row.get("mileage"))
        if raw_mileage is None:
            errors.append({"row": idx, "vin": raw_vin, "error": "Missing mileage"})
            continue

        run_number = str(row.get("run_number") or f"row-{idx}")

        try:
            vehicle = ManheimVehicle(
                run_number=run_number,
                vin=raw_vin,
                year=raw_year,
                make=str(row.get("make") or "").strip(),
                model=str(row.get("model") or "").strip(),
                trim=str(row.get("trim") or "").strip() or None,
                mileage=raw_mileage,
                color=str(row.get("color") or "").strip() or None,
                condition_grade=_parse_float(row.get("condition_grade")),
                lot_days=_parse_int(row.get("lot_days")),
                seller_type=str(row.get("seller_type") or "").strip() or None,
                lane=str(row.get("lane") or "").strip() or None,
                run_date=auction_date or _parse_date(row.get("run_date")),
                mmr=_parse_float(row.get("mmr")),
            )
            vehicles.append(vehicle)
        except Exception as exc:
            errors.append({"row": idx, "vin": raw_vin, "error": str(exc)})
            logger.warning("Row %s parse error: %s", idx, exc)

    logger.info(
        "Run list parsed: %d vehicles loaded, %d errors (%.1f%% success)",
        len(vehicles),
        len(errors),
        100 * len(vehicles) / max(1, len(vehicles) + len(errors)),
    )
    return vehicles, errors
