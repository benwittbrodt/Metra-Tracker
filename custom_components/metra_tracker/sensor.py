"""Sensor platform for Metra train arrivals (Public GTFS API)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp
from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util.dt import get_time_zone, now as ha_now
from homeassistant.helpers.device_registry import async_get
from homeassistant.util import slugify

from .const import (
    DOMAIN,
    CONF_API_TOKEN,
    CONF_LINE,
    DEFAULT_SCAN_INTERVAL,
    CONF_ORIGIN_STATION,
    CONF_DEST_STATION,
)

from .utils import (
    async_ensure_schedule_zip,
    async_build_route_context,
    _LOGGER,
)

from .schedule import async_get_next_scheduled_trips, async_get_static_index


# One tripupdates request returns every line, so entries share the parsed feed
# instead of each downloading it. The feed itself is kept, not a filtered
# result, because each entry looks for its own stops in it. It is kept for a
# little less than one scan interval, so nothing carries over to the next cycle.
_FEED_CACHE_KEY = "_tripupdates_feed_cache"
_FEED_CACHE_TTL = max(1, DEFAULT_SCAN_INTERVAL - 5)
# Entries set up together poll at almost the same moment. The lock lets the
# second one wait for the first one's download instead of starting its own.
_FEED_LOCK = asyncio.Lock()
# (time, token, message) of the last failed download, for entries already waiting.
_FEED_FAILURE_KEY = "_tripupdates_feed_failure"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Metra Tracker sensors from a config entry."""
    coordinator = MetraArrivalsCoordinator(hass, entry)
    # Store per-entry data under hass.data[DOMAIN][entry_id]
    hass.data.setdefault(DOMAIN, {}).setdefault(entry.entry_id, {})[
        "coordinator"
    ] = coordinator
    await coordinator.async_config_entry_first_refresh()

    device_registry = async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        configuration_url="https://metra.com/metra-gtfs-api",
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer="Metra",
        name=entry.title,
    )

    trainsensors = [
        MetraTrainSensor(coordinator, entry, 1, device),
        MetraTrainSensor(coordinator, entry, 2, device),
        MetraTrainSensor(coordinator, entry, 3, device),
    ]
    async_add_entities(trainsensors, update_before_add=True)

    hass.data[DOMAIN][entry.entry_id].update(
        {"device": device, "sensors": trainsensors}
    )


# When realtime trip_ids match nothing in the cached schedule (e.g. a Metra
# feed cutover), re-download schedule.zip at most this often.
_MISMATCH_REFRESH_INTERVAL = timedelta(hours=1)


class RealtimeFeedError(Exception):
    """The realtime feed could not be fetched or decoded.

    Raised only for problems on Metra's side (network, HTTP, bad payload) so
    the coordinator can fall back to the published schedule. Bugs in our own
    processing are not wrapped and still surface as errors.
    """


class MetraArrivalsCoordinator(DataUpdateCoordinator):
    """Fetch realtime updates and merge with static schedule to return next 3 trains."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )
        self._api_token = (entry.data.get(CONF_API_TOKEN) or "").strip()

        # Stored as route_id (per GTFS)
        self._route_id = (entry.data.get(CONF_LINE) or "").strip()

        # Stored as stop_id codes
        self._origin_stop_id = (entry.data.get(CONF_ORIGIN_STATION) or "").strip()
        self._destination_stop_id = (entry.data.get(CONF_DEST_STATION) or "").strip()

        self._tz = get_time_zone("America/Chicago")
        self._ctx = None  # RouteContext, built lazily

        # Realtime feed health, reported on the sensors. None until first fetch.
        self._realtime_error: str | None = None
        self._realtime_ok: bool | None = None
        self._realtime_last_success: datetime | None = None

        # Last forced schedule.zip refresh triggered by a trip_id mismatch
        self._last_mismatch_refresh: datetime | None = None

    @property
    def ctx(self):
        """Expose RouteContext to sensors."""
        return self._ctx

    async def _fetch_tripupdates_feed(self, session):
        """Return the parsed tripupdates feed, shared by every config entry."""
        asked = time.monotonic()
        async with _FEED_LOCK:
            cache = self.hass.data.setdefault(DOMAIN, {})
            cached = cache.get(_FEED_CACHE_KEY)
            started = time.monotonic()
            if cached is not None and started - cached[0] < _FEED_CACHE_TTL:
                return cached[1]

            # If the download we waited for failed, share that failure. Retrying
            # one by one would add up to 15 seconds per entry in an outage. An
            # entry with a different token still tries, as the token may be why.
            failure = cache.get(_FEED_FAILURE_KEY)
            if (
                failure is not None
                and failure[0] >= asked
                and failure[1] == self._api_token
            ):
                raise RealtimeFeedError(failure[2])

            try:
                feed = await self._download_tripupdates_feed(session)
            except RealtimeFeedError as ex:
                cache[_FEED_FAILURE_KEY] = (
                    time.monotonic(),
                    self._api_token,
                    str(ex),
                )
                raise

            # Only a good download is kept. After a failure the next poll tries again.
            cache[_FEED_CACHE_KEY] = (started, feed)
            return feed

    async def _download_tripupdates_feed(self, session):
        """Download and parse the tripupdates feed."""
        url = f"https://gtfspublic.metrarr.com/gtfs/public/tripupdates?api_token={self._api_token}"

        try:
            async with session.get(url, timeout=15) as response:
                if response.status != 200:
                    raise RealtimeFeedError(f"HTTP {response.status}")
                raw_bytes = await response.read()
        except (asyncio.TimeoutError, TimeoutError) as ex:
            raise RealtimeFeedError("request timed out") from ex
        except aiohttp.ClientError as ex:
            # aiohttp messages can include the request URL, which carries the token
            raise RealtimeFeedError(
                self._redact_token(f"{type(ex).__name__}: {ex}")
            ) from ex

        feed_cls = getattr(gtfs_realtime_pb2, "FeedMessage", None)
        if feed_cls is None:
            raise RuntimeError(
                "gtfs_realtime_pb2.FeedMessage not found. "
                "Install/upgrade gtfs-realtime-bindings."
            )
        feed = feed_cls()  # type: ignore[operator]
        try:
            feed.ParseFromString(raw_bytes)
        except DecodeError as ex:
            raise RealtimeFeedError(
                "response was not a valid GTFS-realtime feed"
            ) from ex
        return feed

    async def _fetch_realtime_by_trip(self, session) -> dict[str, dict[str, Any]]:
        """Return realtime predictions indexed by trip_id for our configured route."""
        if not self._api_token:
            raise RealtimeFeedError("no API token configured")

        realtime: dict[str, dict[str, Any]] = {}

        feed = await self._fetch_tripupdates_feed(session)

        ctx = self._ctx
        if ctx is None:
            return {}

        for entity in feed.entity:
            if not entity.HasField("trip_update"):
                continue

            tu = entity.trip_update
            trip = tu.trip

            if (trip.route_id or "").strip() != ctx.route_id:
                continue

            trip_id = (trip.trip_id or "").strip()
            if not trip_id:
                continue

            live_dep: datetime | None = None
            live_arr: datetime | None = None
            live_delay_min: int | None = None

            for stu in tu.stop_time_update:
                stop_id = (stu.stop_id or "").strip()

                # ORIGIN: prefer departure.time, fallback arrival.time
                if stop_id == ctx.origin_stop_id:
                    ts = 0
                    if stu.HasField("departure") and getattr(stu.departure, "time", 0):
                        ts = int(stu.departure.time)
                        # Unset proto2 fields read as 0, not None; only trust
                        # delay when the feed actually sent it.
                        if stu.departure.HasField("delay"):
                            live_delay_min = int(stu.departure.delay) // 60
                    elif stu.HasField("arrival") and getattr(stu.arrival, "time", 0):
                        ts = int(stu.arrival.time)
                        if stu.arrival.HasField("delay"):
                            live_delay_min = int(stu.arrival.delay) // 60

                    if ts:
                        live_dep = datetime.fromtimestamp(ts, tz=self._tz)

                # DESTINATION: prefer arrival.time, fallback departure.time
                if stop_id == ctx.destination_stop_id:
                    ts = 0
                    if stu.HasField("arrival") and getattr(stu.arrival, "time", 0):
                        ts = int(stu.arrival.time)
                    elif stu.HasField("departure") and getattr(
                        stu.departure, "time", 0
                    ):
                        ts = int(stu.departure.time)

                    if ts:
                        live_arr = datetime.fromtimestamp(ts, tz=self._tz)

            if live_dep or live_arr:
                realtime[trip_id] = {
                    "live_dep_dt": live_dep,
                    "live_arr_dt": live_arr,
                    "delay_min": live_delay_min,
                }

        return realtime

    @staticmethod
    def _trip_ids_mismatch(realtime_by_trip: dict[str, Any], static) -> bool:
        """Realtime has trips for our route, but none exist in the cached schedule.

        This is what a Metra feed cutover looks like: realtime switches to the
        new trip_id format before our cached schedule.zip does.
        """
        return bool(realtime_by_trip) and not any(
            tid in static.trip_route for tid in realtime_by_trip
        )

    async def _refresh_schedule_for_mismatch(
        self,
        session,
        static,
        realtime_by_trip: dict[str, Any],
        now: datetime,
        route_id: str,
    ):
        """Re-download schedule.zip (at most hourly) and return the new index."""
        last = self._last_mismatch_refresh
        if last is not None and now - last < _MISMATCH_REFRESH_INTERVAL:
            _LOGGER.debug(
                "Realtime trip_ids still match no static trips; next schedule "
                "refresh after %s",
                (last + _MISMATCH_REFRESH_INTERVAL).isoformat(),
            )
            return static

        self._last_mismatch_refresh = now
        old_version = static.feed_version or "unknown"
        _LOGGER.info(
            "Realtime trip_ids for route %s match no trips in the cached schedule "
            "(feed version %s); downloading a fresh schedule.zip",
            route_id,
            old_version,
        )
        try:
            await async_ensure_schedule_zip(self.hass, session, force=True)
            static = await async_get_static_index(self.hass, session)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Schedule refresh after trip_id mismatch failed", exc_info=True)
            return static

        if self._trip_ids_mismatch(realtime_by_trip, static):
            _LOGGER.warning(
                "Realtime trip_ids for route %s still match no static trips after "
                "refreshing schedule.zip (feed version %s). Metra's static and "
                "realtime feeds may be out of step; retrying in %s",
                route_id,
                static.feed_version or "unknown",
                _MISMATCH_REFRESH_INTERVAL,
            )
        else:
            _LOGGER.info(
                "Schedule refreshed (feed version %s -> %s); realtime trips match again",
                old_version,
                static.feed_version or "unknown",
            )
        return static

    def _redact_token(self, text: str) -> str:
        """Strip the API token (raw or URL-encoded) from a message."""
        if self._api_token:
            for secret in (self._api_token, quote(self._api_token, safe="")):
                text = text.replace(secret, "***")
        return text

    def _record_realtime_status(self, error: str | None, now: datetime) -> None:
        """Track realtime feed health; log only when it goes down or recovers."""
        if error is None:
            if self._realtime_ok is False:
                _LOGGER.info("Metra realtime feed is back; live predictions restored")
            self._realtime_last_success = now
        elif self._realtime_ok is not False:
            _LOGGER.warning(
                "Metra realtime feed unavailable (%s); showing the published "
                "schedule until it recovers",
                error,
            )
        else:
            _LOGGER.debug("Metra realtime feed still unavailable: %s", error)

        self._realtime_ok = error is None
        self._realtime_error = error

    async def _async_update_data(self) -> dict[str, Any]:
        current_time = ha_now(self._tz)

        try:
            session = async_get_clientsession(self.hass)

            # Ensure schedule.zip exists
            try:
                await async_ensure_schedule_zip(self.hass, session)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Could not ensure schedule.zip cache.", exc_info=True)

            # Build RouteContext once (uses cached schedule.zip)
            if self._ctx is None:
                self._ctx = await async_build_route_context(
                    self.hass,
                    session,
                    route_id=self._route_id,
                    origin_stop_id=self._origin_stop_id,
                    destination_stop_id=self._destination_stop_id,
                )

            ctx = self._ctx
            if ctx is None:
                return {"error": "RouteContext not initialized"}

            # 1) Realtime. A feed outage falls back to the published schedule
            # instead of taking every sensor down.
            try:
                realtime_by_trip = await self._fetch_realtime_by_trip(session)
                realtime_error: str | None = None
            except RealtimeFeedError as ex:
                realtime_by_trip = {}
                realtime_error = str(ex)
            self._record_realtime_status(realtime_error, current_time)

            # 2) Make sure the cached schedule speaks the same trip_ids as
            # realtime. Fetched before the schedule lookup so a refresh is
            # used in this same update.
            static = await async_get_static_index(self.hass, session)
            if self._trip_ids_mismatch(realtime_by_trip, static):
                static = await self._refresh_schedule_for_mismatch(
                    session, static, realtime_by_trip, current_time, ctx.route_id
                )

            # 3) Scheduled: next trips INCLUDING tomorrow (lookahead_days)
            scheduled = await async_get_next_scheduled_trips(
                self.hass,
                session,
                route_short_or_id=ctx.route_id,  # schedule.py can resolve short/id
                start_stop_id=ctx.origin_stop_id,
                end_stop_id=ctx.destination_stop_id,
                now_local=current_time,
                limit=3,
                lookahead_days=7,
            )

            trains: list[dict[str, Any]] = []

            for s in scheduled:
                trip_id = s["trip_id"]

                sched_dep_dt: datetime = s["scheduled_departure_dt"]
                sched_arr_dt: datetime | None = s.get("scheduled_arrival_dt")

                live = realtime_by_trip.get(trip_id, {})
                live_dep_dt: datetime | None = live.get("live_dep_dt")
                live_arr_dt: datetime | None = live.get("live_arr_dt")

                dep_dt = live_dep_dt or sched_dep_dt
                arr_dt = live_arr_dt or sched_arr_dt

                is_live = bool(live_dep_dt or live_arr_dt)

                delay_min = live.get("delay_min")
                if delay_min is None and live_dep_dt:
                    delay_min = int((live_dep_dt - sched_dep_dt).total_seconds() // 60)

                trains.append(
                    {
                        # Primary times (used by sensor state)
                        "start_time": dep_dt.strftime("%H:%M"),
                        "end_time": arr_dt.strftime("%H:%M") if arr_dt else None,
                        "start_full": dep_dt.isoformat(),
                        "end_full": arr_dt.isoformat() if arr_dt else None,
                        "date": dep_dt.date(),
                        "trip_id": trip_id,
                        "is_live": is_live,
                        # Schedule baseline
                        "scheduled_start_time": sched_dep_dt.strftime("%H:%M"),
                        "scheduled_end_time": (
                            sched_arr_dt.strftime("%H:%M") if sched_arr_dt else None
                        ),
                        "scheduled_start_full": sched_dep_dt.isoformat(),
                        "scheduled_end_full": (
                            sched_arr_dt.isoformat() if sched_arr_dt else None
                        ),
                        "delay_min": delay_min,
                        # Extra info from schedule.py
                        "trip_headsign": s.get("trip_headsign"),
                        "direction_id": s.get("direction_id"),
                        "service_id": s.get("service_id"),
                        "route_id": s.get("route_id") or ctx.route_id,
                    }
                )

            # Best-effort fallback: realtime-only if schedule lookup yields nothing
            if not trains and realtime_by_trip:
                fallback: list[dict[str, Any]] = []
                for trip_id, live in realtime_by_trip.items():
                    live_dep = live.get("live_dep_dt")
                    live_arr = live.get("live_arr_dt")
                    if not live_dep:
                        continue
                    if (live_dep - current_time).total_seconds() < -300:
                        continue

                    fallback.append(
                        {
                            "start_time": live_dep.strftime("%H:%M"),
                            "end_time": (
                                live_arr.strftime("%H:%M") if live_arr else None
                            ),
                            "start_full": live_dep.isoformat(),
                            "end_full": live_arr.isoformat() if live_arr else None,
                            "date": live_dep.date(),
                            "trip_id": trip_id,
                            "is_live": True,
                            "scheduled_start_time": None,
                            "scheduled_end_time": None,
                            "scheduled_start_full": None,
                            "scheduled_end_full": None,
                            "delay_min": live.get("delay_min"),
                            "route_id": ctx.route_id,
                        }
                    )

                fallback.sort(key=lambda x: x["start_full"])
                trains = fallback[:3]

            return {
                "trains": trains,
                "count": len(trains),
                "last_update": current_time.isoformat(),
                "realtime_available": realtime_error is None,
                "realtime_error": realtime_error,
                "realtime_last_success": (
                    self._realtime_last_success.isoformat()
                    if self._realtime_last_success
                    else None
                ),
                "line_name": ctx.route_label,
                "start_station_name": ctx.stop_display(ctx.origin_stop_id),
                "end_station_name": ctx.stop_display(ctx.destination_stop_id),
                "feed_version": static.feed_version,
                "feed_start_date": static.feed_start_date,
                "feed_end_date": static.feed_end_date,
            }

        except Exception as ex:  # noqa: BLE001
            _LOGGER.exception("Error fetching or decoding GTFS data: %s", ex)
            return {"error": str(ex)}


class MetraTrainSensor(SensorEntity):
    """Representation of an individual upcoming Metra train."""

    _attr_icon = "mdi:train"
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MetraArrivalsCoordinator,
        entry: ConfigEntry,
        train_number: int,
        device,
    ) -> None:
        self._coordinator = coordinator
        self._train_number = train_number
        self._entry = entry
        self._attr_unique_id = f"metra_{entry.entry_id}_train_{train_number}"
        self._device = device

        ctx = coordinator.ctx
        if ctx is not None:
            self._attr_name = ctx.entity_name(train_number)

            start_disp = ctx.stop_display(ctx.origin_stop_id)
            end_disp = ctx.stop_display(ctx.destination_stop_id)
            # Clean entity_id for new installs
            self._attr_suggested_object_id = slugify(
                f"{ctx.route_label}_{start_disp}_{end_disp}_{train_number}"
            )
        else:
            self._attr_name = f"Train {train_number}"

    @property
    def device_info(self):
        return {
            "identifiers": self._device.identifiers,
            "name": self._device.name,
            "manufacturer": self._device.manufacturer,
        }

    @property
    def state(self) -> str:
        if not self.available:
            return "Unavailable"

        trains = (self._coordinator.data or {}).get("trains", [])
        if len(trains) >= self._train_number:
            train = trains[self._train_number - 1]
            today = ha_now(self._coordinator._tz).date()
            date_str = (
                " (Tomorrow)" if train.get("date") and train["date"] != today else ""
            )
            end_time = train.get("end_time")
            if end_time:
                return f"{train['start_time']} → {end_time}{date_str}"
            return f"{train['start_time']}{date_str}"

        return "No upcoming trains"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.available:
            return {}

        data = self._coordinator.data or {}
        base_attrs: dict[str, Any] = {
            "last_update": data.get("last_update"),
            # Feed-wide: when false, every train is on the published schedule
            "realtime_available": data.get("realtime_available"),
            "realtime_error": data.get("realtime_error"),
            "realtime_last_success": data.get("realtime_last_success"),
            "train_number": self._train_number,
            "departure_station": (self._coordinator.data or {}).get(
                "start_station_name"
            ),
            "arrival_station": (self._coordinator.data or {}).get("end_station_name"),
            "line_name": (self._coordinator.data or {}).get("line_name"),
            "feed_version": (self._coordinator.data or {}).get("feed_version"),
        }

        trains = (self._coordinator.data or {}).get("trains", [])
        if len(trains) >= self._train_number:
            train = trains[self._train_number - 1]
            base_attrs.update(
                {
                    "departure_time": train.get("start_time"),
                    "arrival_time": train.get("end_time"),
                    "departure_full": train.get("start_full"),
                    "arrival_full": train.get("end_full"),
                    "trip_id": train.get("trip_id"),
                    # field for understanding if there are realtime updates or not
                    "is_live": train.get("is_live", False),
                    # schedule baseline + delay
                    "scheduled_departure_time": train.get("scheduled_start_time"),
                    "scheduled_arrival_time": train.get("scheduled_end_time"),
                    "scheduled_departure_full": train.get("scheduled_start_full"),
                    "scheduled_arrival_full": train.get("scheduled_end_full"),
                    "delay_min": train.get("delay_min"),
                    # extra relevant info
                    "trip_headsign": train.get("trip_headsign"),
                    "direction_id": train.get("direction_id"),
                    "service_id": train.get("service_id"),
                    "route_id": train.get("route_id"),
                }
            )

        return base_attrs

    @property
    def available(self) -> bool:
        return self._coordinator.last_update_success and "error" not in (
            self._coordinator.data or {}
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )

    @property
    def should_poll(self) -> bool:
        return False
