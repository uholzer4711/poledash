from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from sqlmodel import Session, select

from .anomalies import run_anomaly_checks
from .automations import run_automations
from .backup import run_backup
from .c3_anomalies import (
    _c3_has_state,
    check_c3_disconnected,
    check_rain_windows,
    run_c3_anomaly_checks,
)
from .config import get_settings
from .db.models import (
    C3Snapshot,
    FetchError,
    LightWarningEvent,
    LogEntry,
    RawC3Snapshot,
    RawSnapshot,
    SohSnapshot,
    VehicleSnapshot,
)
from .db.session import get_engine
from .digest import weekly_digest
from .i18n import t
from .mqtt import schedule_publish, schedule_publish_c3
from .notify import notify
from .polestar.c3 import SW_PENDING_STATES, c3_dict_to_row, get_c3_snapshot
from .polestar.client import PolestarClient
from .polestar.fetcher import Snapshot, fetch_snapshot
from .sessions import CHARGING_STATES, previous_snapshot, update_session
from .software import check_software_updates, record_installed_version
from .util import fmt_local, haversine_km, in_hour_window, local_now, utcnow

# Retention for the raw-JSON safety net. Structured rows in VehicleSnapshot
# stay forever; the verbatim API payloads we keep just long enough to debug
# field-mapping gaps and to recover from a bad migration.
RAW_RETENTION_DAYS = 90

log = logging.getLogger(__name__)

JOB_ID = "polestar-poll"
C3_JOB_ID = "c3-poll"


def _persist(snap: Snapshot) -> None:
    # Project the Snapshot dataclass onto VehicleSnapshot's columns. Tolerant
    # to Snapshot growing new fields the DB doesn't know yet — they're just
    # dropped instead of raising TypeError on construction.
    db_fields = set(VehicleSnapshot.model_fields.keys())
    row_data = {
        f.name: getattr(snap, f.name)
        for f in dataclasses.fields(snap)
        if f.name != "raw" and f.name in db_fields
    }
    with Session(get_engine()) as s:
        s.add(VehicleSnapshot(**row_data))
        s.add(RawSnapshot(fetched_at=snap.fetched_at, vin=snap.vin, payload=snap.raw))
        s.commit()


def _maybe_notify(snap: Snapshot, closed_session) -> None:  # noqa: ANN001
    s = get_settings()

    # Charge complete
    if closed_session is not None:
        notify(
            kind="charge_complete",
            key=f"session-{closed_session.id}",
            title=t("Charging finished — {soc}%", soc=snap.soc_percent),
            body=t(
                "Reached {soc}% ({range} km).\n"
                "Session: {start} → {end}%, peak {peak:.1f} kW, ~{kwh:.1f} kWh.",
                soc=snap.soc_percent,
                range=snap.range_km,
                start=closed_session.soc_start,
                end=closed_session.soc_end,
                peak=(closed_session.peak_power_w or 0) / 1000,
                kwh=closed_session.energy_kwh or 0,
            ),
            vin=snap.vin,
            priority="high",
            tags=["battery", "zap"],
        )

    # Low SoC (once per day at most). Local date — UTC midnight is 02:00 here,
    # so a UTC key would roll the daily dedup over at the wrong time of day.
    if snap.soc_percent is not None and snap.soc_percent <= s.notify_low_soc:
        day_key = fmt_local(snap.fetched_at, "%Y-%m-%d")
        notify(
            kind="low_soc",
            key=f"{snap.vin}-{day_key}",
            title=t("Low battery — {soc}%", soc=snap.soc_percent),
            body=t("Only {range} km of range left.", range=snap.range_km or "?"),
            vin=snap.vin,
            priority="high",
            tags=["warning", "battery"],
        )

    # Service due soon
    if (
        snap.days_to_service is not None
        and snap.days_to_service <= s.notify_service_days
    ):
        notify(
            kind="service_due",
            # Bucket by week, not the raw day-count: keying on days_to_service
            # minted a fresh key every day (≈30 alerts for one service). A
            # weekly bucket caps it to a handful and self-re-arms after the
            # service is done (days_to_service jumps back up to a new bucket).
            key=f"{snap.vin}-service-w{snap.days_to_service // 7}",
            title=t("Service due soon"),
            body=t(
                "{days} days or {dist} km to next service.",
                days=snap.days_to_service,
                dist=snap.distance_to_service_km or "?",
            ),
            vin=snap.vin,
            tags=["wrench"],
        )


async def poll_once(client: PolestarClient) -> None:
    """Single poll cycle. Always re-schedules itself — any exception in
    persistence/notify/MQTT must not kill the loop (we lost ~1h once because
    a logging bug in update_session crashed poll_once *before* _reschedule)."""
    any_charging = False
    try:
        # If the startup login failed (or dropped), `connect()` never populated
        # the client. Retry here so a transient outage at boot doesn't leave the
        # loop polling-and-failing forever until a manual restart.
        if not client.connected:
            try:
                await client.connect()
            except Exception:  # noqa: BLE001
                log.exception("poll_once: reconnect failed — will retry next interval")
                return

        if not client.vins:
            log.warning("poll_once: no VINs known, skipping")
            return

        for vin in client.vins:
            try:
                snap = await fetch_snapshot(client, vin)
            except Exception as e:  # noqa: BLE001
                log.exception("Fetch failed for VIN %s", vin)
                with Session(get_engine()) as s:
                    s.add(FetchError(occurred_at=utcnow(), vin=vin, message=str(e)))
                    s.commit()
                continue

            # Each post-fetch step is isolated — a crash in notify or MQTT
            # should not lose the snapshot or break the poll cadence.
            # Read the previous snapshot *before* persisting the new one so
            # both update_session and run_anomaly_checks see the same view,
            # and so we don't repeat the indexed lookup three times.
            try:
                with Session(get_engine()) as _s:
                    prev = previous_snapshot(_s, snap.vin, snap.fetched_at)
                    if prev is not None:
                        _s.expunge(prev)
            except Exception:  # noqa: BLE001
                log.exception("previous_snapshot lookup failed for VIN %s", vin)
                prev = None
            try:
                _persist(snap)
            except Exception:  # noqa: BLE001
                log.exception("Persist failed for VIN %s", vin)
            try:
                closed = update_session(snap, prev=prev)
            except Exception:  # noqa: BLE001
                log.exception("update_session failed for VIN %s", vin)
                closed = None
            # Records installed-version changes + may notify (blocking I/O) —
            # offload like the other notify steps.
            try:
                await asyncio.to_thread(record_installed_version, snap)
            except Exception:  # noqa: BLE001
                log.exception("Software version tracking failed for VIN %s", vin)
            # notify() and the anomaly checks do blocking network I/O (ntfy
            # HTTP, SMTP up to 15 s, Telegram) — run them off the event loop so
            # they can't stall the poll cadence or anything else on the loop.
            try:
                await asyncio.to_thread(_maybe_notify, snap, closed)
            except Exception:  # noqa: BLE001
                log.exception("Notify failed for VIN %s", vin)
            if closed is not None:
                try:
                    from .app_settings import get_spritmonitor_auto_export
                    from .spritmonitor import auto_export_latest

                    if get_spritmonitor_auto_export():
                        await asyncio.to_thread(auto_export_latest, closed)
                except Exception:  # noqa: BLE001
                    log.exception("Spritmonitor auto-export failed for VIN %s", vin)
            try:
                schedule_publish(snap)
            except Exception:  # noqa: BLE001
                log.exception("MQTT publish failed for VIN %s", vin)
            try:
                await asyncio.to_thread(run_anomaly_checks, snap, prev=prev)
            except Exception:  # noqa: BLE001
                log.exception("Anomaly checks failed for VIN %s", vin)

            if snap.charging_status in CHARGING_STATES:
                any_charging = True

            log.info(
                "Stored snapshot for VIN %s (SoC=%s%%, status=%s)",
                vin,
                snap.soc_percent,
                snap.charging_status,
            )
    except Exception:  # noqa: BLE001
        log.exception("poll_once: unexpected error — rescheduling anyway")
    finally:
        _reschedule(client, charging=any_charging)


def _reschedule(client: PolestarClient, *, charging: bool) -> None:
    """Schedule the next single-shot poll at fast/slow cadence.

    Runs from poll_once's `finally`, so it MUST NOT raise: an exception here
    (DB locked during the interval calc, APScheduler rejecting the job) would
    break the single-shot trigger chain and stall the poll loop until restart.
    Every step is guarded — a failed adaptive calc falls back to the base
    interval, a failed add_job retries once with a bare fixed-interval job."""
    sched: AsyncIOScheduler | None = _SCHEDULER
    if sched is None:
        return
    try:
        s = get_settings()
        base = s.fast_poll_interval_min if charging else s.poll_interval_min
        interval = _adaptive_interval(
            base, charging=charging, driving=False,
            night_interval=s.night_poll_interval_min,
            idle_interval=s.idle_poll_interval_min,
            winter_interval=s.winter_poll_interval_min,
        )
    except Exception:  # noqa: BLE001
        log.exception("_reschedule: interval calc failed — using safe 10 min default")
        base = interval = 10
    next_run = utcnow() + timedelta(minutes=interval)
    try:
        sched.add_job(
            poll_once,
            DateTrigger(run_date=next_run),
            args=[client],
            id=JOB_ID,
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        mode = "fast" if charging else ("slow" if interval == base else f"idle/{interval}m")
        log.info("Next poll at %s (%s mode)", next_run.isoformat(), mode)
    except Exception:  # noqa: BLE001
        log.exception("_reschedule: add_job failed — retrying with bare fixed job")
        try:
            sched.add_job(
                poll_once, DateTrigger(run_date=utcnow() + timedelta(minutes=10)),
                args=[client], id=JOB_ID, replace_existing=True,
            )
        except Exception:  # noqa: BLE001
            log.critical("_reschedule: fallback add_job ALSO failed — "
                         "poll loop will stall until restart")


_SCHEDULER: AsyncIOScheduler | None = None
# Kept so the C3 loop can pull the main pypolestar poll forward (it needs the
# client to re-arm poll_once). Set in build_scheduler.
_CLIENT: PolestarClient | None = None


def _nudge_main_poll(*, delay_sec: int = 90) -> None:
    """Pull the main pypolestar poll forward when the C3 loop just saw a state
    change the main loop would otherwise miss for a whole (possibly
    idle-stretched, up to 20 min) interval — chiefly a charge that started
    mid-interval.

    Only ever moves the job *earlier*, never later. Keeps a ~90 s gap from the
    C3 fetch that just ran so the two libraries don't hit the shared account
    rate limit together (firing them simultaneously shows up as
    'not authorized')."""
    sched = _SCHEDULER
    client = _CLIENT
    if sched is None or client is None:
        return
    target = utcnow() + timedelta(seconds=delay_sec)
    job = sched.get_job(JOB_ID)
    # APScheduler stores next_run_time tz-aware in UTC; utcnow() is naive UTC.
    if (job is not None and job.next_run_time is not None
            and job.next_run_time.replace(tzinfo=None) <= target):
        return  # already running at least this soon — leave it
    sched.add_job(
        poll_once,
        DateTrigger(run_date=target),
        args=[client],
        id=JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    log.info("C3 nudged main poll forward to %s (charge state change)",
             target.isoformat())


def _latest_c3(vin: str) -> C3Snapshot | None:
    from sqlmodel import select

    with Session(get_engine()) as s:
        row = s.exec(
            select(C3Snapshot)
            .where(C3Snapshot.vin == vin)
            .order_by(C3Snapshot.fetched_at.desc())
            .limit(1)
        ).first()
        if row is not None:
            s.expunge(row)
        return row


def _known_c3_vin() -> str | None:
    """The most recently seen C3 VIN, for the outage path: when the fetch fails
    so hard it doesn't even return the static vehicle section, we still need a VIN
    to key the disconnect alert and the diagnostic raw row on."""
    with Session(get_engine()) as s:
        return s.exec(
            select(C3Snapshot.vin).order_by(C3Snapshot.fetched_at.desc()).limit(1)
        ).first()


_USAGE_MODE_IN_USE = {"driving", "active", "engine on"}
_USAGE_MODE_AT_REST = {"abandoned", "inactive"}


def _c3_rest_state() -> str:
    """Best-effort 'is the car in use?' from the two latest C3 snapshots.

    Returns 'in_use' (unlocked, moved since the last fix, or the car's own
    usage_mode says so), 'at_rest' (locked, not moving, and usage_mode agrees),
    or 'unknown' (no C3 data, e.g. C3 disabled). Drives the night/idle poll
    throttling.
    """
    from sqlmodel import select

    try:
        with Session(get_engine()) as s:
            rows = list(s.exec(
                select(C3Snapshot).order_by(C3Snapshot.fetched_at.desc()).limit(2)
            ).all())
    except Exception:  # noqa: BLE001
        log.exception("rest-state lookup failed")
        return "unknown"
    if not rows:
        return "unknown"
    latest = rows[0]
    # Direct car-reported signal first — no need to infer from lock/GPS when
    # the car already told us. Availability.usage_mode was only added in
    # v1.46.0, so keep the inferred checks below as the fallback for older
    # rows / cars that never populate it.
    if latest.usage_mode in _USAGE_MODE_IN_USE:
        return "in_use"
    if latest.is_locked is False:
        return "in_use"
    if len(rows) > 1:
        prev = rows[1]
        if (latest.lat is not None and latest.lng is not None
                and prev.lat is not None and prev.lng is not None
                and haversine_km(prev.lat, prev.lng, latest.lat, latest.lng) > 0.3):
            return "in_use"
        # Mid-drive, C3 freezes GPS at the departure point while SoC keeps
        # falling — without this a locked car on the road counts as at_rest
        # and gets night/idle-throttled in the middle of a drive.
        if (latest.charge_level is not None and prev.charge_level is not None
                and latest.charge_level < prev.charge_level
                and latest.gps_ts is not None and latest.gps_ts == prev.gps_ts
                and not latest.is_charging):
            return "in_use"
    if (latest.speed or 0) >= 3:
        return "in_use"
    if latest.is_locked is True:
        return "at_rest"
    if latest.usage_mode in _USAGE_MODE_AT_REST:
        return "at_rest"
    return "unknown"


def _adaptive_interval(
    base: int, *, charging: bool, driving: bool, night_interval: int, idle_interval: int,
    winter_interval: int | None = None,
) -> int:
    """Stretch `base` when the car is at rest. Never slows active use: charging,
    driving, or an unlocked/recently-moved car keep the base cadence.

    Winter mode (manual "on", or auto-detected long-term parking) takes
    priority over the night/idle rules below — it's meant to hold around the
    clock, not just overnight or while locked, and it must still apply even
    with adaptive_idle_enabled=false."""
    if charging or driving:
        return base
    if winter_interval is not None:
        from .app_settings import winter_mode_effective

        if winter_mode_effective():
            return max(base, winter_interval)
    s = get_settings()
    if not s.adaptive_idle_enabled:
        return base
    rest = _c3_rest_state()
    if rest == "in_use":
        return base
    hour = local_now().hour
    if in_hour_window(hour, s.night_hour_from, s.night_hour_to):
        return max(base, night_interval)  # hard night, parked
    if rest == "at_rest":
        return max(base, idle_interval)   # daytime, locked & parked
    return base


def _maybe_notify_c3_software(vin: str, data: dict) -> None:
    """Notify once when the car itself reports a pending OTA update (a
    `new_sw_version` in a not-yet-installed state). More reliable than the
    manual-scrape path, which can't compare when pypolestar reports no version.
    Deduped per version via the notify() NotificationLog."""
    sw = data.get("software") or {}
    version = sw.get("new_version")
    if not version:
        return
    # Stamp the first time we ever see this version so /software can show
    # "since <date>" — independent of whether it's a pending update or not.
    from .software import c3_software_seen, record_c3_software_event

    c3_software_seen(version)
    # Persist every (version, state) transition — the OTA state used to live
    # only in the volatile C3 cache, so a restart erased the history.
    record_c3_software_event(vin, sw)
    if sw.get("state_code") not in SW_PENDING_STATES:
        return
    notes = (sw.get("notes") or "").strip()
    notify(
        kind="c3_software_pending",
        key=f"{vin}-{version}",
        title=t("Software update available: {v}", v=version),
        body=t("Your Polestar reports version {v} ({state}).", v=version,
               state=sw.get("state") or "?")
        + (f"\n\n{notes[:600]}" if notes else ""),
        vin=vin,
        priority="high",
        tags=["gear"],
    )


def _record_light_events(row: C3Snapshot, prev: C3Snapshot | None) -> None:
    """Persist per-bulb fault/cleared transitions (LightWarningEvent) by diffing
    the comma-joined ``failed_lights`` against the previous C3 row. Skipped when
    the health section didn't fetch (all-None row) so a C3 hiccup can't fake a
    "cleared" event."""
    if row.any_light_failure is None:
        return
    now = {x for x in (row.failed_lights or "").split(",") if x}
    before: set[str] = set()
    if prev is not None and prev.any_light_failure is not None:
        before = {x for x in (prev.failed_lights or "").split(",") if x}
    events = [(lamp, "fault") for lamp in sorted(now - before)]
    events += [(lamp, "cleared") for lamp in sorted(before - now)]
    if not events:
        return
    with Session(get_engine()) as s:
        for lamp, event in events:
            s.add(LightWarningEvent(
                vin=row.vin, detected_at=row.fetched_at, lamp=lamp, event=event,
            ))
        s.commit()
    log.info("C3 light events for VIN %s: %s",
             row.vin, ", ".join(f"{lamp} {event}" for lamp, event in events))


async def c3_poll_once() -> None:
    """Single C3 (Volvo Cloud Connectivity) poll. Mirrors poll_once's defensive
    shape: every post-fetch step is isolated and the reschedule lives in a
    finally, so a C3 outage never kills its own loop and never touches the main
    pypolestar poll. Deliberately slower + staggered (shared rate limit)."""
    charging = False
    driving = False
    try:
        data = await get_c3_snapshot(force=True)
        ok = bool(data.get("ok"))
        row_data = c3_dict_to_row(data) if ok else None
        row = (
            C3Snapshot(fetched_at=utcnow(), **row_data)
            if row_data and row_data.get("vin")
            else None
        )
        # A fetch that failed outright (ok=False) or "succeeded" with every
        # dynamic section PERMISSION_DENIED — the degraded-login / lost-car-relation
        # case, where only the static vehicle section resolves so the row carries
        # no state — is an *outage* poll. Don't persist a useless all-None
        # C3Snapshot (it pollutes every "last known state" / aggregate reader and
        # used to pile up by the hundreds over a multi-hour outage). Keep just the
        # raw payload (its _errors are the diagnosis) and let the disconnect alert
        # fire once per episode. Deliberately no per-poll FetchError: a day-long
        # outage would flood /errors — the deduped notification + the /api/c3/
        # coverage strip are the surfaces for it.
        if row is None or not _c3_has_state(row):
            vin = (row_data or {}).get("vin") or _known_c3_vin()
            if vin:
                try:
                    with Session(get_engine()) as s:
                        s.add(RawC3Snapshot(fetched_at=utcnow(), vin=vin, payload=data))
                        s.commit()
                except Exception:  # noqa: BLE001
                    log.exception("C3 outage raw-persist failed for VIN %s", vin)
                try:
                    await asyncio.to_thread(check_c3_disconnected, vin, utcnow())
                except Exception:  # noqa: BLE001
                    log.exception("C3 disconnect check failed for VIN %s", vin)
            if ok:
                log.warning("C3 poll: degraded — no usable state "
                            "(likely PERMISSION_DENIED) for VIN %s", vin)
            else:
                log.warning("C3 poll: backend error — %s", data.get("error"))
            return
        vin = row.vin
        charging = bool((data.get("battery") or {}).get("is_charging"))

        try:
            prev = _latest_c3(vin)
        except Exception:  # noqa: BLE001
            log.exception("C3 previous-row lookup failed for VIN %s", vin)
            prev = None

        # Driving → poll faster so the GPS trail is dense enough to draw a route.
        # Detected from the car's own speed, or movement since the last fix.
        # Third signal: SoC dropping while the GPS fix is frozen (same gps_ts as
        # the last poll). C3 reports SoC live during a drive but freezes
        # GPS+odometer until arrival, so mid-drive neither speed nor movement
        # fires — the frozen fix + falling SoC is exactly that situation. A
        # pre-conditioning car can also match (SoC drop while parked); the fast
        # cadence then simply lasts until the SoC stabilises, which is fine.
        # Fourth signal: the car's own usage_mode says "driving" directly —
        # catches drives none of the above heuristics see (e.g. short hop,
        # no SoC change yet, GPS not stale enough to compare).
        speed = row.speed or 0
        moved = (
            prev is not None
            and prev.lat is not None and prev.lng is not None
            and row.lat is not None and row.lng is not None
            and haversine_km(prev.lat, prev.lng, row.lat, row.lng) > 0.3
        )
        soc_dropping_fix_frozen = (
            not charging
            and prev is not None
            and prev.charge_level is not None and row.charge_level is not None
            and row.charge_level < prev.charge_level
            and row.gps_ts is not None and row.gps_ts == prev.gps_ts
        )
        driving = (
            speed >= 3 or moved or soc_dropping_fix_frozen
            or row.usage_mode == "driving"
        )
        try:
            with Session(get_engine()) as s:
                s.add(row)
                s.add(RawC3Snapshot(fetched_at=row.fetched_at, vin=vin, payload=data))
                s.commit()
                s.refresh(row)
                s.expunge(row)
        except Exception:  # noqa: BLE001
            log.exception("C3 persist failed for VIN %s", vin)
        # C3 sees a charge start within its own (≤5 min) cadence — well before
        # the main poll, which may be idle-stretched out to 20 min. On a fresh
        # off→on transition, nudge the main poll forward so the dashboard's
        # charging hero (driven by the VehicleSnapshot) lights up promptly.
        if charging and prev is not None and not prev.is_charging:
            try:
                _nudge_main_poll()
            except Exception:  # noqa: BLE001
                log.exception("Main-poll nudge failed for VIN %s", vin)
        try:
            _record_light_events(row, prev)
        except Exception:  # noqa: BLE001
            log.exception("C3 light-event recording failed for VIN %s", vin)
        try:
            await asyncio.to_thread(run_c3_anomaly_checks, row, prev=prev)
        except Exception:  # noqa: BLE001
            log.exception("C3 anomaly checks failed for VIN %s", vin)
        try:
            await check_rain_windows(row)
        except Exception:  # noqa: BLE001
            log.exception("C3 rain/windows check failed for VIN %s", vin)
        try:
            await run_automations(row, driving=driving)
        except Exception:  # noqa: BLE001
            log.exception("C3 automations failed for VIN %s", vin)
        try:
            schedule_publish_c3(row)
        except Exception:  # noqa: BLE001
            log.exception("C3 MQTT publish failed for VIN %s", vin)
        try:
            await asyncio.to_thread(_maybe_notify_c3_software, vin, data)
        except Exception:  # noqa: BLE001
            log.exception("C3 software-update notify failed for VIN %s", vin)
        log.info("Stored C3 snapshot for VIN %s (locked=%s, charging=%s, climate=%s/%s)",
                 vin, row.is_locked, charging, row.climate_active, row.climate_running)
    except Exception:  # noqa: BLE001
        log.exception("c3_poll_once: unexpected error — rescheduling anyway")
    finally:
        _reschedule_c3(charging=charging, driving=driving)


def _reschedule_c3(*, charging: bool, driving: bool = False) -> None:
    """Re-arm the C3 poll. Like _reschedule, this runs from a `finally` and
    must never raise — guarded so a failed interval calc or add_job can't kill
    the C3 loop until restart."""
    sched: AsyncIOScheduler | None = _SCHEDULER
    try:
        s = get_settings()
        if sched is None or not s.c3_enabled:
            return
        if charging:
            interval = s.c3_fast_poll_interval_min
        elif driving:
            interval = s.c3_drive_poll_interval_min
        else:
            interval = _adaptive_interval(
                s.c3_poll_interval_min, charging=False, driving=False,
                night_interval=s.c3_night_poll_interval_min,
                idle_interval=s.c3_idle_poll_interval_min,
                winter_interval=s.c3_winter_poll_interval_min,
            )
    except Exception:  # noqa: BLE001
        log.exception("_reschedule_c3: interval calc failed — using safe 5 min default")
        interval = 5
    if sched is None:
        return
    next_run = utcnow() + timedelta(minutes=interval)
    try:
        sched.add_job(
            c3_poll_once,
            DateTrigger(run_date=next_run),
            id=C3_JOB_ID,
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
    except Exception:  # noqa: BLE001
        log.exception("_reschedule_c3: add_job failed — retrying with bare fixed job")
        try:
            sched.add_job(
                c3_poll_once, DateTrigger(run_date=utcnow() + timedelta(minutes=5)),
                id=C3_JOB_ID, replace_existing=True,
            )
        except Exception:  # noqa: BLE001
            log.critical("_reschedule_c3: fallback add_job ALSO failed — "
                         "C3 loop will stall until restart")


def _prune_raw_snapshots() -> None:
    """Delete RawSnapshot + RawC3Snapshot rows older than RAW_RETENTION_DAYS to
    keep the DB from growing unbounded (~20 KB/poll × every 2–10 min = >1 GB/year)."""
    cutoff = utcnow() - timedelta(days=RAW_RETENTION_DAYS)
    with Session(get_engine()) as s:
        result = s.execute(
            RawSnapshot.__table__.delete().where(RawSnapshot.fetched_at < cutoff)
        )
        result_c3 = s.execute(
            RawC3Snapshot.__table__.delete().where(RawC3Snapshot.fetched_at < cutoff)
        )
        s.commit()
    log.info("Pruned %s RawSnapshot + %s RawC3Snapshot rows older than %s days",
             getattr(result, "rowcount", "?"), getattr(result_c3, "rowcount", "?"),
             RAW_RETENTION_DAYS)
    # Activity-log history — its own (usually longer) retention window.
    try:
        log_cutoff = utcnow() - timedelta(days=get_settings().log_retention_days)
        with Session(get_engine()) as s:
            r_log = s.execute(LogEntry.__table__.delete().where(LogEntry.ts < log_cutoff))
            s.commit()
        if getattr(r_log, "rowcount", 0):
            log.info("Pruned %s LogEntry rows older than %s days",
                     r_log.rowcount, get_settings().log_retention_days)
    except Exception:  # noqa: BLE001
        log.exception("LogEntry retention prune failed")
    # Also sweep stale one-tap confirm tokens (short-lived; never accumulate).
    try:
        from .pending_actions import sweep_pending

        swept = sweep_pending()
        if swept:
            log.info("Swept %s expired pending-action tokens", swept)
    except Exception:  # noqa: BLE001
        log.exception("pending-action sweep failed")


def _enrich_c3_env() -> None:
    """Periodic catch-up: pull on-car temperature + cabin PM2.5 (and GPS) from
    the C3 history into imported trips and charge sessions as that history
    grows. Trips/sessions are normally enriched on import / at session close,
    but only against the C3 data available *then* — this fills rows whose C3
    window only materialised later. Each piece isolated so one failure doesn't
    skip the rest."""
    from .c3_enrich import backfill_session_c3_env, enrich_journey_imports_from_c3

    try:
        r = enrich_journey_imports_from_c3(limit=1000)
        if r.get("updated"):
            log.info("C3 trip enrichment filled %s/%s trips", r["updated"], r["checked"])
    except Exception:  # noqa: BLE001
        log.exception("C3 trip enrichment failed")
    try:
        r = backfill_session_c3_env(limit=1000)
        if r.get("updated"):
            log.info("C3 session enrichment filled %s/%s sessions", r["updated"], r["checked"])
    except Exception:  # noqa: BLE001
        log.exception("C3 session enrichment failed")


def _persist_logs() -> None:
    """Flush the in-memory activity-log ring to the LogEntry table.

    Runs every ``log_persist_interval_min``. The ring (last 2000 lines) is the
    live tail; this is what makes the /log history durable across restarts and
    beyond the ring's size. On a write failure the batch is re-queued so the
    next tick retries instead of dropping lines."""
    from .logbuffer import drain_pending, requeue_pending, take_dropped

    dropped = take_dropped()
    if dropped:
        log.warning("Activity-log pending queue overflowed: %s lines lost before "
                    "flush (raise log_persist_interval cadence?)", dropped)

    pending = drain_pending()
    if not pending:
        return
    rows = [
        LogEntry(
            # Store naive-UTC to match utcnow() used everywhere else in the DB.
            ts=datetime.fromtimestamp(r["ts"], tz=UTC).replace(tzinfo=None),
            level=r["level"],
            levelno=r["levelno"],
            logger=r["logger"],
            msg=r["msg"],
            exc=r["exc"],
        )
        for r in pending
    ]
    try:
        with Session(get_engine()) as s:
            s.add_all(rows)
            s.commit()
    except Exception:  # noqa: BLE001
        requeue_pending(pending)
        log.exception("LogEntry flush failed (%s rows re-queued)", len(pending))
        return
    _maybe_notify_log_errors(pending)


def _maybe_notify_log_errors(pending: list[dict]) -> None:
    """Opt-in: alert on freshly-logged ERROR/CRITICAL lines. Deduped to one per
    logger per hour via the NotificationLog so a recurring fault can't spam."""
    if not get_settings().notify_log_errors:
        return
    errors = [r for r in pending if r["levelno"] >= 40]
    if not errors:
        return
    # One alert per (logger, hour) bucket, summarising that logger's errors.
    by_logger: dict[str, list[dict]] = {}
    for r in errors:
        by_logger.setdefault(r["logger"], []).append(r)
    for logger_name, recs in by_logger.items():
        hour = datetime.fromtimestamp(recs[-1]["ts"], tz=UTC).strftime("%Y-%m-%dT%H")
        short = logger_name.replace("polestar_dash.", "") or "app"
        first = recs[0]["msg"].splitlines()[0][:200]
        try:
            notify(
                kind="log_error",
                key=f"{logger_name}-{hour}",
                title=t("Error logged in {source}", source=short),
                body=(t("{n} error(s) this hour. First:", n=len(recs)) + f"\n{first}"),
                priority="high",
                tags=["warning"],
            )
        except Exception:  # noqa: BLE001
            log.exception("log-error notification failed")


def flush_logs_now() -> None:
    """Best-effort synchronous flush, for graceful shutdown."""
    _persist_logs()


def _persist_soh() -> None:
    """Store today's battery State-of-Health estimate for the trend chart on
    Battery & Charging. At most one row per day (updates today's in place);
    no-op until there's enough data."""
    from .insights_extras import compute_soh

    soh = compute_soh()
    if not soh.get("enough_data") or soh.get("soh_pct") is None:
        return
    today = utcnow().date()
    midnight = datetime(today.year, today.month, today.day)
    with Session(get_engine()) as s:
        row = s.exec(
            select(SohSnapshot).where(SohSnapshot.computed_at >= midnight)
        ).first()
        if row is None:
            row = SohSnapshot(computed_at=utcnow(), soh_pct=soh["soh_pct"],
                              implied_kwh=soh["implied_kwh"],
                              nominal_kwh=soh["nominal_kwh"], samples=soh["samples"])
        else:
            row.soh_pct = soh["soh_pct"]
            row.implied_kwh = soh["implied_kwh"]
            row.nominal_kwh = soh["nominal_kwh"]
            row.samples = soh["samples"]
        s.add(row)
        s.commit()


def build_scheduler(client: PolestarClient, interval_min: int) -> AsyncIOScheduler:
    global _SCHEDULER, _CLIENT
    s = get_settings()
    _CLIENT = client
    # Pin to UTC — every timestamp we write uses utcnow(), and APScheduler
    # interprets naive datetimes in *its* timezone. Without this, deploying
    # the image with TZ=Europe/Vienna would offset every reschedule by 2h.
    sched = AsyncIOScheduler(timezone=UTC)
    sched.add_job(
        poll_once,
        DateTrigger(run_date=utcnow()),  # immediately
        args=[client],
        id=JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    sched.add_job(
        run_backup,
        CronTrigger(hour=3, minute=15),
        id="daily-backup",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    sched.add_job(
        _prune_raw_snapshots,
        CronTrigger(hour=3, minute=45),
        id="raw-retention",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    # Flush the activity-log ring to the DB so /log history survives restarts.
    sched.add_job(
        _persist_logs,
        CronTrigger(minute=f"*/{s.log_persist_interval_min}"),
        id="log-persist",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    # Battery State-of-Health: seed one point shortly after start (so the chart
    # isn't blank right after deploy) then refresh once a day.
    sched.add_job(
        _persist_soh,
        DateTrigger(run_date=utcnow() + timedelta(seconds=30)),
        id="soh-seed",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    sched.add_job(
        _persist_soh,
        CronTrigger(hour=3, minute=30),
        id="soh-daily",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    sched.add_job(
        weekly_digest,
        CronTrigger(day_of_week="sun", hour=17, minute=0),
        id="weekly-digest",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    # Software-update watch — twice a day (UTC 06:00 / 18:00 ≈ 08:00 / 20:00
    # Vienna). Scrapes the manual and emails when a newer version is listed.
    sched.add_job(
        check_software_updates,
        CronTrigger(hour="6,18", minute=0),
        id="software-update-check",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    # C3 poll — own loop, started staggered (half a C3 interval after the main
    # poll) so the two libraries don't hammer the shared account at the same
    # instant. Reschedules itself adaptively from c3_poll_once's finally block.
    if s.c3_enabled:
        sched.add_job(
            c3_poll_once,
            DateTrigger(run_date=utcnow() + timedelta(minutes=s.c3_poll_interval_min / 2)),
            id=C3_JOB_ID,
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        # Hourly catch-up that flows freshly-polled C3 temp/PM2.5 into trips +
        # sessions whose enrichment window only became available after import.
        sched.add_job(
            _enrich_c3_env,
            CronTrigger(minute=25),
            id="c3-enrich",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
    _SCHEDULER = sched
    return sched
