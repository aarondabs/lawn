"""Rule-based reminder generation.

Evaluates a set of deterministic rules against recorded state and creates
reminder rows when a condition holds. The existing scheduled reminder check
(main.py) then notifies about anything due. Thresholds come from app_setting so
the operator can retune without a code change.

Idempotency without a schema change: each rule owns a stable tag embedded at the
end of its description. A rule creates a reminder only when no open (incomplete)
reminder already carries its tag, so a condition that persists for days yields
one reminder, not a daily pile. When the operator completes it (or the follow-up
that clears the condition), the rule is free to fire again next time.

Not here: anything needing a treatment calendar (a planned application's date
approaching). That calendar is Phase 3; this rule is intentionally omitted rather
than faked.
"""

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lawn_api.models.entities import CulturalPractice, Reminder, WeatherObservation
from lawn_api.services import settings as app_settings
from lawn_api.services.localtime import local_days_between, local_today

logger = logging.getLogger(__name__)

# Stable, machine-matchable tags. Kept terse and appended to the human text.
TAG_MOW = "[rule:mow-overdue]"
TAG_PREEMERGENT = "[rule:preemergent-window]"

# Grass is not growing (and does not need mowing) below this soil temperature.
GROWING_SOIL_TEMP_F = 50.0

# Mowing season, inclusive month-day bounds; overridable via app_setting. The
# soil reading above is the surface (0 cm) value, which swings 30°F within a day,
# so on its own it lets one mild winter morning fire a mow reminder. Outside this
# window the mow rule is silent whatever the soil temperature says.
MOW_SEASON_START_DEFAULT = "03-15"
MOW_SEASON_END_DEFAULT = "11-30"


async def _has_open_reminder_with_tag(db: AsyncSession, tag: str) -> bool:
    return (
        await db.execute(
            select(
                select(Reminder.id)
                .where(Reminder.completed.is_(False), Reminder.description.like(f"%{tag}"))
                .exists()
            )
        )
    ).scalar_one()


async def _close_open_reminders_with_tag(db: AsyncSession, tag: str, now: datetime) -> int:
    """Complete every open reminder carrying the tag; returns how many were closed."""
    result = await db.execute(
        update(Reminder)
        .where(Reminder.completed.is_(False), Reminder.description.like(f"%{tag}"))
        .values(completed=True, completed_at=now)
    )
    return result.rowcount


async def _latest_soil_temp(db: AsyncSession) -> float | None:
    value = (
        await db.execute(
            select(WeatherObservation.soil_temp_f)
            .where(WeatherObservation.soil_temp_f.isnot(None))
            .order_by(WeatherObservation.observed_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return float(value) if value is not None else None


async def _avg_soil_temp(db: AsyncSession, now: datetime, days: int) -> float | None:
    value = (
        await db.execute(
            select(func.avg(WeatherObservation.soil_temp_f)).where(
                WeatherObservation.observed_at >= now - timedelta(days=days),
                WeatherObservation.soil_temp_f.isnot(None),
            )
        )
    ).scalar_one_or_none()
    return float(value) if value is not None else None


async def _days_since_mow(db: AsyncSession, now: datetime) -> int | None:
    last = (
        await db.execute(
            select(func.max(CulturalPractice.performed_at)).where(CulturalPractice.practice_type == "mow")
        )
    ).scalar_one_or_none()
    return None if last is None else local_days_between(last, now)


def _season_window(today: date, start_md: str, end_md: str) -> bool:
    """True when today falls in the [start, end] month-day window of this year."""
    try:
        sm, sd = (int(p) for p in start_md.split("-"))
        em, ed = (int(p) for p in end_md.split("-"))
        return date(today.year, sm, sd) <= today <= date(today.year, em, ed)
    except (ValueError, TypeError):
        return False


def _is_month_day(value: str) -> bool:
    try:
        month, day = (int(p) for p in value.split("-"))
        date(2000, month, day)  # leap year, so 02-29 is accepted
        return True
    except (ValueError, TypeError):
        return False


async def _in_mow_season(db: AsyncSession, today: date) -> bool:
    """Whether today is inside the configured mowing season.

    A malformed setting falls back to its default rather than to "out of
    season" -- a typo must not silence mow reminders all year.
    """
    start = await app_settings.get_str(db, app_settings.MOW_SEASON_START_MONTH_DAY, MOW_SEASON_START_DEFAULT)
    end = await app_settings.get_str(db, app_settings.MOW_SEASON_END_MONTH_DAY, MOW_SEASON_END_DEFAULT)
    if not _is_month_day(start):
        logger.warning("Ignoring malformed %s=%r", app_settings.MOW_SEASON_START_MONTH_DAY, start)
        start = MOW_SEASON_START_DEFAULT
    if not _is_month_day(end):
        logger.warning("Ignoring malformed %s=%r", app_settings.MOW_SEASON_END_MONTH_DAY, end)
        end = MOW_SEASON_END_DEFAULT
    return _season_window(today, start, end)


async def _create(db: AsyncSession, reminder_type: str, description: str, due: date) -> Reminder:
    reminder = Reminder(reminder_type=reminder_type, description=description, due_date=due)
    db.add(reminder)
    return reminder


async def evaluate_reminder_rules(db: AsyncSession, now: datetime | None = None) -> list[Reminder]:
    """Create reminders for any rule whose condition holds and isn't already open.

    Also retires an open mow-overdue reminder once the mowing season has ended,
    so one raised late in the season does not keep notifying all winter.
    """
    now = now or datetime.now(tz=ZoneInfo("UTC"))
    today = local_today(now)
    created: list[Reminder] = []
    closed = 0

    # --- Mow overdue -------------------------------------------------------
    # Only in the mowing season and while the grass is growing -- a dormant
    # lawn does not need mowing.
    soil_temp = await _latest_soil_temp(db)
    growing = soil_temp is not None and soil_temp > GROWING_SOIL_TEMP_F
    days_since_mow = await _days_since_mow(db, now)
    mow_threshold = await app_settings.get_int(db, app_settings.DAYS_SINCE_MOW_THRESHOLD, 10)

    if not await _in_mow_season(db, today):
        closed = await _close_open_reminders_with_tag(db, TAG_MOW, now)
        if closed:
            logger.info("Mowing season is over: closed %d open mow-overdue reminder(s)", closed)
    elif growing and days_since_mow is not None and days_since_mow > mow_threshold:
        if not await _has_open_reminder_with_tag(db, TAG_MOW):
            created.append(
                await _create(
                    db,
                    "cultural",
                    f"Time to mow — {days_since_mow} days since the last mow. {TAG_MOW}",
                    today,
                )
            )

    # --- Spring pre-emergent window ----------------------------------------
    # Soil temperature sustaining above the threshold in spring is the classic
    # pre-emergent timing signal for crabgrass.
    if _season_window(today, "02-15", "05-15"):
        threshold_f = await app_settings.get_decimal(db, app_settings.SOIL_TEMP_PREEMERGENT_F, Decimal("55"))
        avg = await _avg_soil_temp(db, now, days=5)
        if avg is not None and avg >= float(threshold_f):
            if not await _has_open_reminder_with_tag(db, TAG_PREEMERGENT):
                created.append(
                    await _create(
                        db,
                        "check",
                        (
                            f"Soil temp is averaging {avg:.0f}°F — the pre-emergent window is opening. "
                            f"Apply before germination. {TAG_PREEMERGENT}"
                        ),
                        today,
                    )
                )

    if created or closed:
        await db.commit()
        for reminder in created:
            await db.refresh(reminder)
    return created
