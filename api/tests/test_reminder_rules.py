"""Reminder rule engine tests."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select

from lawn_api.db import AsyncSessionLocal
from lawn_api.models.entities import AppSetting, Reminder, WeatherObservation
from lawn_api.services import settings as app_settings
from lawn_api.services.reminder_rules import TAG_MOW, evaluate_reminder_rules

# The mow rule only fires inside the mowing season (default 03-15..11-30), so
# the rule tests pin "now" instead of depending on the date the suite runs.
IN_SEASON = datetime(2026, 7, 15, 17, tzinfo=UTC)
OFF_SEASON = datetime(2026, 12, 3, 14, tzinfo=UTC)


async def _set_soil_temp(temp_f: float) -> None:
    async with AsyncSessionLocal() as db:
        db.add(WeatherObservation(observed_at=datetime.now(UTC), source="openmeteo", soil_temp_f=temp_f))
        await db.commit()


@asynccontextmanager
async def _mow_season(start: str, end: str) -> AsyncIterator[None]:
    """Override the mow-season settings, removing them again on exit.

    app_setting is not truncated between tests, so a leftover row would leak
    into every later test.
    """
    keys = (app_settings.MOW_SEASON_START_MONTH_DAY, app_settings.MOW_SEASON_END_MONTH_DAY)
    async with AsyncSessionLocal() as db:
        for key, value in zip(keys, (start, end), strict=True):
            await db.merge(AppSetting(key=key, value=value))
        await db.commit()
    try:
        yield
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(AppSetting).where(AppSetting.key.in_(keys)))
            await db.commit()


async def _open_reminder_count() -> int:
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(func.count()).select_from(Reminder).where(Reminder.completed.is_(False)))
        ).scalar_one()


@pytest.mark.asyncio
async def test_mow_overdue_creates_one_reminder(client: AsyncClient) -> None:
    """Overdue mow in the growing season creates a reminder, once."""
    await _set_soil_temp(70)  # growing
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (IN_SEASON - timedelta(days=15)).isoformat(),
            "practice_type": "mow",
        },
    )

    async with AsyncSessionLocal() as db:
        created = await evaluate_reminder_rules(db, now=IN_SEASON)
    assert len(created) == 1
    assert TAG_MOW in created[0].description

    # Idempotent: a second run with the condition still true adds nothing.
    async with AsyncSessionLocal() as db:
        again = await evaluate_reminder_rules(db, now=IN_SEASON)
    assert again == []
    assert await _open_reminder_count() == 1


@pytest.mark.asyncio
async def test_mow_not_overdue_no_reminder(client: AsyncClient) -> None:
    await _set_soil_temp(70)
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (IN_SEASON - timedelta(days=3)).isoformat(),
            "practice_type": "mow",
        },
    )
    async with AsyncSessionLocal() as db:
        created = await evaluate_reminder_rules(db, now=IN_SEASON)
    assert created == []


@pytest.mark.asyncio
async def test_no_mow_reminder_when_dormant(client: AsyncClient) -> None:
    """Below the growing soil temp, an overdue mow does not fire -- grass is dormant."""
    await _set_soil_temp(42)  # dormant
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (IN_SEASON - timedelta(days=30)).isoformat(),
            "practice_type": "mow",
        },
    )
    async with AsyncSessionLocal() as db:
        created = await evaluate_reminder_rules(db, now=IN_SEASON)
    assert created == []


@pytest.mark.asyncio
async def test_no_mow_reminder_out_of_season(client: AsyncClient) -> None:
    """A warm soil reading in winter does not fire -- the season window gates the rule."""
    await _set_soil_temp(53)  # one mild morning, above the growing threshold
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (OFF_SEASON - timedelta(days=25)).isoformat(),
            "practice_type": "mow",
        },
    )
    async with AsyncSessionLocal() as db:
        created = await evaluate_reminder_rules(db, now=OFF_SEASON)
    assert created == []
    assert await _open_reminder_count() == 0


@pytest.mark.asyncio
async def test_out_of_season_closes_open_mow_reminder(client: AsyncClient) -> None:
    """A mow reminder left open when the season ends is retired, not left to nag all winter."""
    await _set_soil_temp(70)
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (IN_SEASON - timedelta(days=15)).isoformat(),
            "practice_type": "mow",
        },
    )
    async with AsyncSessionLocal() as db:
        await evaluate_reminder_rules(db, now=IN_SEASON)
        # An unrelated open reminder must survive the season ending.
        db.add(Reminder(reminder_type="check", description="Check the sprayer", due_date=IN_SEASON.date()))
        await db.commit()
    assert await _open_reminder_count() == 2

    async with AsyncSessionLocal() as db:
        created = await evaluate_reminder_rules(db, now=OFF_SEASON)
    assert created == []

    async with AsyncSessionLocal() as db:
        reminders = (await db.execute(select(Reminder))).scalars().all()
    mow = next(r for r in reminders if TAG_MOW in r.description)
    other = next(r for r in reminders if TAG_MOW not in r.description)
    assert mow.completed is True
    assert mow.completed_at == OFF_SEASON
    assert other.completed is False


@pytest.mark.asyncio
async def test_mow_season_window_is_configurable(client: AsyncClient) -> None:
    """Widening the window via app_setting lets the rule fire on a date the default excludes."""
    await _set_soil_temp(70)
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (OFF_SEASON - timedelta(days=25)).isoformat(),
            "practice_type": "mow",
        },
    )
    async with _mow_season("01-01", "12-31"):
        async with AsyncSessionLocal() as db:
            created = await evaluate_reminder_rules(db, now=OFF_SEASON)
    assert len(created) == 1


@pytest.mark.asyncio
async def test_malformed_mow_season_falls_back_to_default(client: AsyncClient) -> None:
    """A typo in the setting must not silence mow reminders all year."""
    await _set_soil_temp(70)
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (IN_SEASON - timedelta(days=15)).isoformat(),
            "practice_type": "mow",
        },
    )
    async with _mow_season("march", "13-45"):
        async with AsyncSessionLocal() as db:
            created = await evaluate_reminder_rules(db, now=IN_SEASON)
    assert len(created) == 1


@pytest.mark.asyncio
async def test_evaluate_reminders_endpoint(client: AsyncClient) -> None:
    await _set_soil_temp(70)
    await client.post(
        "/api/v1/cultural-practices",
        json={
            "performed_at": (datetime.now(UTC) - timedelta(days=20)).isoformat(),
            "practice_type": "mow",
        },
    )
    # The endpoint evaluates against the real clock, which may be off-season.
    async with _mow_season("01-01", "12-31"):
        r = await client.post("/api/v1/admin/evaluate-reminders")
    assert r.status_code == 200
    assert len(r.json()["created"]) == 1
