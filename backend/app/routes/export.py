import csv
import datetime as dt
import json
import io
import os
import re
from collections import defaultdict
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from .. import models
from ..database import get_db

router = APIRouter(prefix="/export", tags=["export"])

MOOD_IMAGE_DIR = Path(os.getenv("MOOD_IMAGE_DIR", "/app/uploads/mood_images"))
MOOD_IMAGE_REQUIRE_MOUNT = os.getenv("MOOD_IMAGE_REQUIRE_MOUNT", "1").strip().lower() in {"1", "true", "yes", "on"}
IMAGE_URL_PREFIX = "/mood/image/"
SAFE_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_ALLOWED_SOURCES = {
    "mood",
    "sleep",
    "hrv",
    "stress",
    "body_battery",
    "rhr",
    "hydration",
    "steps",
    "activities",
}


def _parse_sources(raw_sources: str) -> list[str]:
    values = [chunk.strip().lower() for chunk in raw_sources.split(",") if chunk.strip()]
    unique_values: list[str] = []
    for value in values:
        if value not in unique_values:
            unique_values.append(value)

    if not unique_values:
        raise HTTPException(status_code=400, detail="At least one source is required")

    invalid = [source for source in unique_values if source not in _ALLOWED_SOURCES]
    if invalid:
        allowed = ", ".join(sorted(_ALLOWED_SOURCES))
        raise HTTPException(status_code=400, detail=f"Unknown source(s): {', '.join(invalid)}. Allowed: {allowed}")

    return unique_values


def _parse_activity_ids(raw_activity_ids: str | None) -> set[int]:
    if not raw_activity_ids:
        return set()

    parsed: set[int] = set()
    for chunk in raw_activity_ids.split(","):
        trimmed = chunk.strip()
        if not trimmed:
            continue
        try:
            value = int(trimmed)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid activity id: {trimmed}") from exc
        if value > 0:
            parsed.add(value)
    return parsed


def _parse_mood_row_mode(raw_mode: str | None) -> str:
    mode = (raw_mode or "entry").strip().lower()
    if mode not in {"entry", "daily"}:
        raise HTTPException(status_code=400, detail="mood_row_mode must be one of: entry, daily")
    return mode


def _has_non_root_mount(path: Path) -> bool:
    current = path.resolve()
    while True:
        if current == Path("/"):
            return False
        if current.is_mount():
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _ensure_mood_image_dir() -> None:
    MOOD_IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    if MOOD_IMAGE_REQUIRE_MOUNT and not _has_non_root_mount(MOOD_IMAGE_DIR):
        raise HTTPException(
            status_code=503,
            detail="Image storage is not mounted. Configure a persistent mount for MOOD_IMAGE_DIR.",
        )


def _normalize_image_urls(image_url: str | None = None, image_urls: list[str] | None = None) -> list[str]:
    candidates = image_urls if image_urls is not None else ([image_url] if image_url else [])
    normalized: list[str] = []
    for candidate in candidates:
        cleaned = str(candidate or "").strip()
        if cleaned and cleaned not in normalized:
            normalized.append(cleaned)
    return normalized


def _mood_image_names_from_row(mood: models.Mood) -> list[str]:
    image_urls = _normalize_image_urls(image_url=mood.image_url, image_urls=mood.image_urls)
    image_names: list[str] = []
    for image_url in image_urls:
        if not image_url.startswith(IMAGE_URL_PREFIX):
            continue
        image_name = image_url[len(IMAGE_URL_PREFIX):]
        if image_name and SAFE_IMAGE_NAME_RE.fullmatch(image_name):
            image_names.append(image_name)
    return image_names


def _mood_activity_details_text(mood: models.Mood, selected_activity_ids: set[int]) -> str:
    by_activity: dict[int, list[models.MoodActivityDetail]] = defaultdict(list)
    for detail in mood.activity_details:
        by_activity[detail.activity_id].append(detail)

    values: list[str] = []
    for activity in mood.activities:
        if selected_activity_ids and activity.id not in selected_activity_ids:
            continue
        details = by_activity.get(activity.id, [])
        if not details:
            continue
        detail_text: list[str] = []
        for detail in details:
            positions: list[str] = []
            if detail.position:
                try:
                    parsed = json.loads(detail.position)
                    positions = parsed if isinstance(parsed, list) else [str(parsed)]
                except (TypeError, json.JSONDecodeError):
                    positions = [detail.position]
            parts = [", ".join(positions)] if positions else []
            if detail.severity is not None:
                parts.append(f"severity {detail.severity}")
            if detail.quantity_numeric is not None:
                quantity = str(detail.quantity_numeric)
                parts.append(f"{quantity} {detail.quantity_unit}".strip())
            if parts:
                detail_text.append(" / ".join(parts))
        if detail_text:
            values.append(f"{activity.name}: {', '.join(detail_text)}")
    return "; ".join(values)


_SOURCE_MODEL_DATE_COLUMN = {
    "sleep": (models.GarminSleepDaily, models.GarminSleepDaily.sleep_date),
    "hrv": (models.GarminHRVDaily, models.GarminHRVDaily.hrv_date),
    "stress": (models.GarminStressDaily, models.GarminStressDaily.stress_date),
    "body_battery": (models.GarminBodyBatteryDaily, models.GarminBodyBatteryDaily.battery_date),
    "rhr": (models.GarminRestingHeartRateDaily, models.GarminRestingHeartRateDaily.heart_rate_date),
    "hydration": (models.GarminHydrationDaily, models.GarminHydrationDaily.hydration_date),
    "steps": (models.GarminStepsDaily, models.GarminStepsDaily.steps_date),
    "activities": (models.GarminActivity, models.GarminActivity.activity_date),
}


@router.get("/preview")
def export_preview(
    sources: str = Query(..., description="Comma-separated sources"),
    start_date: dt.date = Query(...),
    end_date: dt.date = Query(...),
    activity_ids: str | None = Query(default=None, description="Optional comma-separated mood activity IDs"),
    include_images: bool = Query(default=False, description="Include attached mood images in a ZIP export"),
    db: Session = Depends(get_db),
):
    """Lightweight row/photo counts for the selected filters, shown before download."""
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="end_date must be on or after start_date")

    selected_sources = _parse_sources(sources)
    selected_activity_ids = _parse_activity_ids(activity_ids)

    mood_query = (
        db.query(models.Mood)
        .options(selectinload(models.Mood.activities))
        .filter(func.date(models.Mood.timestamp) >= start_date)
        .filter(func.date(models.Mood.timestamp) <= end_date)
    )
    if selected_activity_ids:
        matching_mood_ids = (
            db.query(models.Mood.id)
            .join(models.Mood.activities)
            .filter(func.date(models.Mood.timestamp) >= start_date)
            .filter(func.date(models.Mood.timestamp) <= end_date)
            .filter(models.Activity.id.in_(selected_activity_ids))
            .distinct()
            .subquery()
        )
        mood_query = mood_query.filter(models.Mood.id.in_(matching_mood_ids))

    allowed_dates: set[dt.date] | None = None
    if selected_activity_ids:
        mood_date_rows = (
            db.query(func.date(models.Mood.timestamp))
            .join(models.Mood.activities)
            .filter(func.date(models.Mood.timestamp) >= start_date)
            .filter(func.date(models.Mood.timestamp) <= end_date)
            .filter(models.Activity.id.in_(selected_activity_ids))
            .distinct()
            .all()
        )
        allowed_dates = {row_date for (row_date,) in mood_date_rows if isinstance(row_date, dt.date)}

    counts: dict[str, int] = {}
    if "mood" in selected_sources:
        counts["mood"] = mood_query.count()

    for source in selected_sources:
        if source == "mood":
            continue
        model, date_column = _SOURCE_MODEL_DATE_COLUMN[source]
        rows_query = db.query(model).filter(date_column >= start_date).filter(date_column <= end_date)
        if allowed_dates is not None:
            rows_query = rows_query.filter(date_column.in_(allowed_dates)) if allowed_dates else rows_query.filter(False)
        counts[source] = rows_query.count()

    photo_count = 0
    photo_size_bytes = 0
    if include_images and "mood" in selected_sources:
        _ensure_mood_image_dir()
        image_names: set[str] = set()
        for row in mood_query.all():
            image_names.update(_mood_image_names_from_row(row))
        photo_count = len(image_names)
        for image_name in image_names:
            image_path = (MOOD_IMAGE_DIR / image_name).resolve()
            try:
                image_path.relative_to(MOOD_IMAGE_DIR.resolve())
            except ValueError:
                continue
            if image_path.exists() and image_path.is_file():
                photo_size_bytes += image_path.stat().st_size

    return {
        "counts": counts,
        "photo_count": photo_count,
        "photo_size_bytes": photo_size_bytes,
    }


@router.get("/csv")
def export_csv(
    sources: str = Query(..., description="Comma-separated sources"),
    start_date: dt.date = Query(...),
    end_date: dt.date = Query(...),
    activity_ids: str | None = Query(default=None, description="Optional comma-separated mood activity IDs"),
    include_notes: bool = Query(default=True, description="Include mood notes in the export"),
    include_images: bool = Query(default=False, description="Include attached mood images in a ZIP export"),
    mood_row_mode: str = Query(default="entry", description="Mood row format: entry or daily"),
    db: Session = Depends(get_db),
):
    if end_date < start_date:
        raise HTTPException(status_code=400, detail="end_date must be on or after start_date")

    selected_sources = _parse_sources(sources)
    selected_activity_ids = _parse_activity_ids(activity_ids)
    selected_mood_row_mode = _parse_mood_row_mode(mood_row_mode)
    use_mood_entry_rows = "mood" in selected_sources and selected_mood_row_mode == "entry"
    if include_images and "mood" not in selected_sources:
        raise HTTPException(status_code=400, detail="include_images requires mood to be selected")

    allowed_dates: set[dt.date] = set()
    if selected_activity_ids:
        mood_date_rows = (
            db.query(func.date(models.Mood.timestamp))
            .join(models.Mood.activities)
            .filter(func.date(models.Mood.timestamp) >= start_date)
            .filter(func.date(models.Mood.timestamp) <= end_date)
            .filter(models.Activity.id.in_(selected_activity_ids))
            .distinct()
            .all()
        )
        allowed_dates = {row_date for (row_date,) in mood_date_rows if isinstance(row_date, dt.date)}

    by_date: dict[str, dict[str, object]] = {}
    mood_entry_rows: list[dict[str, object]] = []
    mood_entry_rows_by_date: dict[dt.date, list[dict[str, object]]] = defaultdict(list)
    export_image_names: set[str] = set()
    column_order: list[str] = []

    def ensure_row(date_value: dt.date) -> dict[str, object]:
        iso = date_value.isoformat()
        if iso not in by_date:
            by_date[iso] = {"Date": iso}
        return by_date[iso]

    def add_columns(columns: list[str]) -> None:
        for column in columns:
            if column not in column_order:
                column_order.append(column)

    def targets_for_date(date_value: dt.date) -> list[dict[str, object]]:
        if use_mood_entry_rows:
            return mood_entry_rows_by_date.get(date_value, [])
        return [ensure_row(date_value)]

    def date_allowed(target_date: dt.date) -> bool:
        if use_mood_entry_rows:
            return target_date in mood_entry_rows_by_date
        if not selected_activity_ids:
            return True
        return target_date in allowed_dates

    if "mood" in selected_sources and use_mood_entry_rows:
        mood_columns = [
            "Mood Entry ID",
            "Mood Timestamp",
            "Mood Score",
            "Subjective Sleep Rating",
            "Mood Activities",
            "Mood Activity Details",
        ]
        if include_notes:
            mood_columns.append("Mood Notes")
        add_columns(mood_columns)

        query = (
            db.query(models.Mood)
            .options(selectinload(models.Mood.activities), selectinload(models.Mood.activity_details))
            .filter(func.date(models.Mood.timestamp) >= start_date)
            .filter(func.date(models.Mood.timestamp) <= end_date)
        )
        if selected_activity_ids:
            matching_mood_ids = (
                db.query(models.Mood.id)
                .join(models.Mood.activities)
                .filter(func.date(models.Mood.timestamp) >= start_date)
                .filter(func.date(models.Mood.timestamp) <= end_date)
                .filter(models.Activity.id.in_(selected_activity_ids))
                .distinct()
                .subquery()
            )
            query = query.filter(models.Mood.id.in_(matching_mood_ids))

        rows = query.order_by(models.Mood.timestamp.asc(), models.Mood.id.asc()).all()
        for row in rows:
            row_date = row.timestamp.date()
            activity_names: list[str] = []
            for activity in row.activities:
                if selected_activity_ids and activity.id not in selected_activity_ids:
                    continue
                if activity.name and activity.name.strip():
                    activity_names.append(activity.name.strip())

            export_row = {
                "Date": row_date.isoformat(),
                "Mood Entry ID": row.id,
                "Mood Timestamp": row.timestamp.isoformat(),
                "Mood Score": int(row.mood_score) if row.mood_score is not None else None,
                "Subjective Sleep Rating": int(row.subjective_sleep_rating) if row.subjective_sleep_rating is not None else None,
                "Mood Activities": ", ".join(sorted(set(activity_names))),
                "Mood Activity Details": _mood_activity_details_text(row, selected_activity_ids) or None,
            }
            if include_notes:
                export_row["Mood Notes"] = (row.notes or "").strip() or None
            mood_entry_rows.append(export_row)
            mood_entry_rows_by_date[row_date].append(export_row)
            if include_images:
                export_image_names.update(_mood_image_names_from_row(row))

    if "sleep" in selected_sources:
        add_columns([
            "Sleep Score",
            "Total Sleep (min)",
            "Deep Sleep (min)",
            "Light Sleep (min)",
            "REM Sleep (min)",
            "Awake (min)",
        ])
        rows = (
            db.query(models.GarminSleepDaily)
            .filter(models.GarminSleepDaily.sleep_date >= start_date)
            .filter(models.GarminSleepDaily.sleep_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.sleep_date):
                continue
            for target in targets_for_date(row.sleep_date):
                target["Sleep Score"] = row.sleep_score
                target["Total Sleep (min)"] = row.total_sleep_minutes
                target["Deep Sleep (min)"] = row.deep_sleep_minutes
                target["Light Sleep (min)"] = row.light_sleep_minutes
                target["REM Sleep (min)"] = row.rem_sleep_minutes
                target["Awake (min)"] = row.awake_minutes

    if "hrv" in selected_sources:
        add_columns(["HRV Weekly Avg", "HRV Status"])
        rows = (
            db.query(models.GarminHRVDaily)
            .filter(models.GarminHRVDaily.hrv_date >= start_date)
            .filter(models.GarminHRVDaily.hrv_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.hrv_date):
                continue
            for target in targets_for_date(row.hrv_date):
                target["HRV Weekly Avg"] = row.weekly_avg
                target["HRV Status"] = row.status

    if "stress" in selected_sources:
        add_columns([
            "Stress Level",
            "Stress: Rest (min)",
            "Stress: Low (min)",
            "Stress: Medium (min)",
            "Stress: High (min)",
        ])
        rows = (
            db.query(models.GarminStressDaily)
            .filter(models.GarminStressDaily.stress_date >= start_date)
            .filter(models.GarminStressDaily.stress_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.stress_date):
                continue
            for target in targets_for_date(row.stress_date):
                target["Stress Level"] = row.overall_stress_level
                target["Stress: Rest (min)"] = row.rest_stress_duration
                target["Stress: Low (min)"] = row.low_stress_duration
                target["Stress: Medium (min)"] = row.medium_stress_duration
                target["Stress: High (min)"] = row.high_stress_duration

    if "body_battery" in selected_sources:
        add_columns([
            "Body Battery: Morning",
            "Body Battery: End of Day",
            "Body Battery: Peak",
            "Body Battery: Low",
        ])
        rows = (
            db.query(models.GarminBodyBatteryDaily)
            .filter(models.GarminBodyBatteryDaily.battery_date >= start_date)
            .filter(models.GarminBodyBatteryDaily.battery_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.battery_date):
                continue
            for target in targets_for_date(row.battery_date):
                target["Body Battery: Morning"] = row.morning_value
                target["Body Battery: End of Day"] = row.end_of_day_value
                target["Body Battery: Peak"] = row.peak_value
                target["Body Battery: Low"] = row.low_value

    if "rhr" in selected_sources:
        add_columns([
            "Resting Heart Rate (bpm)",
            "Min Heart Rate (bpm)",
            "Max Heart Rate (bpm)",
        ])
        rows = (
            db.query(models.GarminRestingHeartRateDaily)
            .filter(models.GarminRestingHeartRateDaily.heart_rate_date >= start_date)
            .filter(models.GarminRestingHeartRateDaily.heart_rate_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.heart_rate_date):
                continue
            for target in targets_for_date(row.heart_rate_date):
                target["Resting Heart Rate (bpm)"] = row.resting_heart_rate
                target["Min Heart Rate (bpm)"] = row.min_heart_rate
                target["Max Heart Rate (bpm)"] = row.max_heart_rate

    if "hydration" in selected_sources:
        add_columns(["Hydration Consumed (ml)", "Hydration Goal (ml)"])
        rows = (
            db.query(models.GarminHydrationDaily)
            .filter(models.GarminHydrationDaily.hydration_date >= start_date)
            .filter(models.GarminHydrationDaily.hydration_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.hydration_date):
                continue
            for target in targets_for_date(row.hydration_date):
                target["Hydration Consumed (ml)"] = row.consumed_ml
                target["Hydration Goal (ml)"] = row.goal_ml

    if "steps" in selected_sources:
        add_columns(["Total Steps", "Steps Distance (m)", "Steps Calories Burned"])
        rows = (
            db.query(models.GarminStepsDaily)
            .filter(models.GarminStepsDaily.steps_date >= start_date)
            .filter(models.GarminStepsDaily.steps_date <= end_date)
            .all()
        )
        for row in rows:
            if not date_allowed(row.steps_date):
                continue
            for target in targets_for_date(row.steps_date):
                target["Total Steps"] = row.total_steps
                target["Steps Distance (m)"] = row.distance_meters
                target["Steps Calories Burned"] = row.calories_burned

    if "activities" in selected_sources:
        add_columns([
            "Garmin Activity Count",
            "Garmin Activity Names",
            "Garmin Activity Types",
            "Garmin Total Distance (m)",
            "Garmin Total Duration (sec)",
            "Garmin Total Calories",
        ])
        rows = (
            db.query(models.GarminActivity)
            .filter(models.GarminActivity.activity_date >= start_date)
            .filter(models.GarminActivity.activity_date <= end_date)
            .all()
        )
        grouped: dict[dt.date, list[models.GarminActivity]] = defaultdict(list)
        for row in rows:
            if not date_allowed(row.activity_date):
                continue
            grouped[row.activity_date].append(row)

        for activity_date, date_rows in grouped.items():
            activity_names = [
                activity.activity_name.strip()
                for activity in date_rows
                if activity.activity_name and activity.activity_name.strip()
            ]
            activity_types = sorted(
                {
                    activity.activity_type.strip()
                    for activity in date_rows
                    if activity.activity_type and activity.activity_type.strip()
                }
            )
            for target in targets_for_date(activity_date):
                target["Garmin Activity Count"] = len(date_rows)
                target["Garmin Activity Names"] = ", ".join(activity_names)
                target["Garmin Activity Types"] = ", ".join(activity_types)
                target["Garmin Total Distance (m)"] = sum(int(activity.distance_meters or 0) for activity in date_rows)
                target["Garmin Total Duration (sec)"] = sum(int(activity.duration_seconds or 0) for activity in date_rows)
                target["Garmin Total Calories"] = sum(int(activity.calories or 0) for activity in date_rows)

    if "mood" in selected_sources and not use_mood_entry_rows:
        mood_columns = ["Mood Score", "Mood Activities", "Mood Entries"]
        if include_notes:
            mood_columns.insert(2, "Mood Notes")
        add_columns(mood_columns)

        query = (
            db.query(models.Mood)
            .options(selectinload(models.Mood.activities))
            .filter(func.date(models.Mood.timestamp) >= start_date)
            .filter(func.date(models.Mood.timestamp) <= end_date)
        )
        if selected_activity_ids:
            matching_mood_ids = (
                db.query(models.Mood.id)
                .join(models.Mood.activities)
                .filter(func.date(models.Mood.timestamp) >= start_date)
                .filter(func.date(models.Mood.timestamp) <= end_date)
                .filter(models.Activity.id.in_(selected_activity_ids))
                .distinct()
                .subquery()
            )
            query = query.filter(models.Mood.id.in_(matching_mood_ids))
        rows = query.all()

        grouped_scores: dict[dt.date, list[int]] = defaultdict(list)
        grouped_activities: dict[dt.date, set[str]] = defaultdict(set)
        grouped_notes: dict[dt.date, list[str]] = defaultdict(list)
        grouped_entries: dict[dt.date, int] = defaultdict(int)

        for row in rows:
            row_date = row.timestamp.date()
            if not date_allowed(row_date):
                continue
            grouped_entries[row_date] += 1
            if row.mood_score is not None:
                grouped_scores[row_date].append(int(row.mood_score))
            if row.notes:
                text = row.notes.strip()
                if text:
                    grouped_notes[row_date].append(text)
            if include_images:
                export_image_names.update(_mood_image_names_from_row(row))
            for activity in row.activities:
                if selected_activity_ids and activity.id not in selected_activity_ids:
                    continue
                if activity.name and activity.name.strip():
                    grouped_activities[row_date].add(activity.name.strip())

        for mood_date in grouped_entries.keys():
            target = ensure_row(mood_date)
            scores = grouped_scores.get(mood_date, [])
            target["Mood Score"] = round(sum(scores) / len(scores), 2) if scores else None
            target["Mood Activities"] = ", ".join(sorted(grouped_activities.get(mood_date, set())))
            if include_notes:
                target["Mood Notes"] = " | ".join(grouped_notes.get(mood_date, []))
            target["Mood Entries"] = grouped_entries[mood_date]

    def _sanitize_csv_cell(value: object) -> object:
        if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
            return f"'{value}"
        return value

    header = ["Date", *column_order]

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=header, extrasaction="ignore")
    writer.writeheader()

    if use_mood_entry_rows:
        for row in mood_entry_rows:
            writer.writerow({column: _sanitize_csv_cell(row.get(column)) for column in header})
    else:
        for date_key in sorted(by_date.keys()):
            row = by_date[date_key]
            writer.writerow({column: _sanitize_csv_cell(row.get(column)) for column in header})

    csv_payload = output.getvalue()
    output.close()

    if include_images:
        _ensure_mood_image_dir()
        archive = io.BytesIO()
        with ZipFile(archive, mode="w", compression=ZIP_DEFLATED) as zip_file:
            zip_file.writestr("export.csv", csv_payload)
            for image_name in sorted(export_image_names):
                image_path = (MOOD_IMAGE_DIR / image_name).resolve()
                try:
                    image_path.relative_to(MOOD_IMAGE_DIR.resolve())
                except ValueError:
                    continue
                if image_path.exists() and image_path.is_file():
                    zip_file.write(image_path, arcname=f"images/{image_name}")
        archive_bytes = archive.getvalue()
        filename = f"export_{start_date.isoformat()}_{end_date.isoformat()}.zip"
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(len(archive_bytes)),
        }
        return StreamingResponse(iter([archive_bytes]), media_type="application/zip", headers=headers)

    filename = f"export_{start_date.isoformat()}_{end_date.isoformat()}.csv"
    csv_bytes = csv_payload.encode("utf-8")
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Length": str(len(csv_bytes)),
    }
    return StreamingResponse(iter([csv_bytes]), media_type="text/csv", headers=headers)
