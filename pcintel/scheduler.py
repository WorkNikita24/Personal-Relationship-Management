"""APScheduler cadence with owner-scoped, durable at-most-once delivery claims."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select, text

from pcintel.db import SchedulerRegistration

logger = logging.getLogger(__name__)
DAYS = {"daily": "*", "three_per_week": "mon,wed,fri", "weekly": "mon"}


def utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("Scheduler clock must be timezone-aware")
    return value.astimezone(UTC)


def _trigger(preferences: dict) -> CronTrigger:
    frequency = preferences.get("frequency")
    zone_name = preferences.get("timezone")
    time_string = preferences.get("time")
    if frequency not in DAYS or not zone_name or not time_string:
        raise ValueError("Incomplete reminder settings")
    hour, minute = map(int, time_string.split(":"))
    if not 8 <= hour <= 21 or not 0 <= minute <= 59:
        raise ValueError("Reminder time is outside active hours")
    return CronTrigger(
        day_of_week=DAYS[frequency], hour=hour, minute=minute, second=0,
        timezone=ZoneInfo(zone_name),
    )


@dataclass(frozen=True)
class DueSlot:
    key: str
    scheduled_at: datetime
    next_run_at: datetime


def next_run_at(preferences: dict, current: datetime) -> datetime | None:
    """Ask the library for the next future local-time occurrence, including DST."""
    if not preferences.get("enabled") or preferences.get("blocked"):
        return None
    trigger = _trigger(preferences)
    after = _aware(current) + timedelta(microseconds=1)
    if preferences.get("paused_until"):
        after = max(after, datetime.fromisoformat(str(preferences["paused_until"])).astimezone(UTC))
    result = trigger.get_next_fire_time(None, after)
    return result.astimezone(UTC) if result else None


def due_slot(preferences: dict, current: datetime, grace: timedelta = timedelta(minutes=15)) -> DueSlot | None:
    """Only the current day's recent slot is eligible; old days are never replayed."""
    current = _aware(current)
    if not preferences.get("enabled") or preferences.get("blocked"):
        return None
    paused = preferences.get("paused_until")
    if paused and datetime.fromisoformat(str(paused)).astimezone(UTC) > current:
        return None
    trigger = _trigger(preferences)
    local = current.astimezone(trigger.timezone)
    if not 8 <= local.hour <= 21:
        return None
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    planned = trigger.get_next_fire_time(None, midnight)
    if planned is None or planned.date() != local.date():
        return None
    planned_utc = planned.astimezone(UTC)
    elapsed = current - planned_utc
    if elapsed < timedelta(0) or elapsed > grace:
        return None
    frequency = preferences["frequency"]
    if frequency == "weekly":
        iso = local.isocalendar()
        period = f"{iso.year}-W{iso.week:02d}"
    else:
        period = local.date().isoformat()
    following = next_run_at(preferences, planned_utc)
    if following is None:
        return None
    return DueSlot(f"{frequency}:{period}", planned_utc, following)


async def _notification(engagement, owner: int, task: dict):
    from pcintel.bot import build_notification

    return await build_notification(engagement, owner, task)


class EnrichmentScheduler:
    """Each process ticks independently; DB owner locks and unique claims arbitrate."""

    def __init__(
        self, engagement, bot: Bot, *, clock: Callable[[], datetime] = utc_now,
        payload_builder: Callable[..., Awaitable[tuple[str, Any]]] = _notification,
        interval_seconds: int = 30,
    ):
        self.engagement = engagement
        self.bot = bot
        self.clock = clock
        self.payload_builder = payload_builder
        self.interval_seconds = max(5, min(interval_seconds, 300))
        self.scheduler: AsyncIOScheduler | None = None

    def registered_owner_ids(self) -> list[int]:
        """Trusted routing discovery, with no profile/contact/evidence access.

        Its worker SELECT policy applies ONLY to scheduler_registrations. All
        subsequent application operations use Database.session(owner).
        """
        database = self.engagement.db
        with database.lock, database.engine.begin() as connection:
            if connection.dialect.name == "postgresql":
                connection.execute(text("SELECT set_config('app.scheduler_worker', '1', true)"))
            return list(connection.scalars(select(SchedulerRegistration.owner_id)))

    def start(self):
        if self.scheduler is not None:
            return
        self.scheduler = AsyncIOScheduler(timezone=UTC)
        self.scheduler.add_job(
            self.tick, "interval", seconds=self.interval_seconds, id="enrichment-tick",
            coalesce=True, max_instances=1, misfire_grace_time=15,
            next_run_time=_aware(self.clock()),
        )
        self.scheduler.start()

    async def stop(self):
        if self.scheduler is not None:
            self.scheduler.shutdown(wait=False)
            self.scheduler = None
            await asyncio.sleep(0)

    async def tick(self) -> dict[str, int]:
        counts = {"sent": 0, "skipped": 0, "failed": 0}
        owners = await asyncio.to_thread(self.registered_owner_ids)
        for owner in owners:
            try:
                outcome = await self._owner(owner)
                counts[outcome] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate one owner's failure
                logger.warning("Reminder processing failed (%s)", type(exc).__name__)
                counts["failed"] += 1
        return counts

    async def _owner(self, owner: int) -> str:
        current = _aware(self.clock())
        preferences = await asyncio.to_thread(self.engagement.notification_settings, owner)
        slot = due_slot(preferences, current)
        if slot is None:
            if preferences.get("enabled"):
                upcoming = next_run_at(preferences, current)
                await asyncio.to_thread(self.engagement.update_schedule, owner, upcoming)
            return "skipped"
        delivery = await asyncio.to_thread(
            self.engagement.claim_reminder, owner, slot.key, slot.next_run_at,
        )
        if not delivery:
            return "skipped"
        delivery_id = delivery["delivery_id"]
        task = delivery["task"]
        try:
            body, markup = await self.payload_builder(self.engagement, owner, task)
            # Recheck consent immediately before network I/O, after rendering.
            latest = await asyncio.to_thread(self.engagement.notification_settings, owner)
            latest_slot = due_slot(latest, _aware(self.clock()))
            if latest_slot is None or latest_slot.key != slot.key or latest_slot.scheduled_at != slot.scheduled_at:
                await asyncio.to_thread(
                    self.engagement.finish_reminder, owner, delivery_id, "FAILED", "settings_changed",
                )
                return "skipped"
            if not await asyncio.to_thread(self.engagement.reminder_delivery_ready, owner, delivery_id, task["id"]):
                await asyncio.to_thread(
                    self.engagement.finish_reminder, owner, delivery_id, "FAILED", "contact_data_changed",
                )
                return "skipped"
            await self.bot.send_message(owner, body, reply_markup=markup, parse_mode=None)
        except asyncio.CancelledError:
            await asyncio.shield(asyncio.to_thread(
                self.engagement.finish_reminder, owner, delivery_id, "UNKNOWN", "shutdown",
            ))
            raise
        except TelegramForbiddenError:
            await asyncio.to_thread(
                self.engagement.finish_reminder, owner, delivery_id, "BLOCKED", "forbidden",
            )
            return "failed"
        except TelegramRetryAfter:
            await asyncio.to_thread(
                self.engagement.finish_reminder, owner, delivery_id, "FAILED", "rate_limit",
            )
            return "failed"
        except (TelegramNetworkError, TimeoutError):
            await asyncio.to_thread(
                self.engagement.finish_reminder, owner, delivery_id, "UNKNOWN", "network",
            )
            return "failed"
        except TelegramBadRequest:
            await asyncio.to_thread(
                self.engagement.finish_reminder, owner, delivery_id, "FAILED", "bad_request",
            )
            return "failed"
        except Exception as exc:  # noqa: BLE001 - never retry an uncertain delivery
            logger.warning("Reminder send failed (%s)", type(exc).__name__)
            await asyncio.to_thread(
                self.engagement.finish_reminder, owner, delivery_id, "UNKNOWN", "delivery_error",
            )
            return "failed"
        await asyncio.to_thread(self.engagement.finish_reminder, owner, delivery_id, "SENT")
        await asyncio.to_thread(self.engagement.activate_reminder_dialog, owner, task["id"])
        return "sent"
