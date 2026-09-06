"""Sensor platform for Metra train arrivals (Public GTFS API)."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import Any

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

from .schedule import async_get_next_scheduled_trips


# The tripupdates endpoint takes no route parameter: one request returns the
# whole system and each coordinator filters it afterwards. Since one
# coordinator is created per config entry, the number of identical requests
# scaled with the number of entries -- and two entries on one line is the
# normal setup, not an edge case, because the integration is directional and a
# commuter adds both "my station -> downtown" and the reverse.
#
# The parsed feed is shared between coordinators for the remainder of a cycle.
# It is the FEED that is cached, not any filtered result: the extraction below
# depends on each entry's own origin and destination stop ids, which differ
# between two entries even on the same line.
#
# TTL sits just under the scan interval so a sibling polling within the same
# cycle reuses the result, while nothing is ever carried across two cycles.
# When siblings fall outside the window this simply behaves as it always has.
#
# The entry lives in hass.data[DOMAIN] and is not removed on unload. It is a
# single bounded value, only ever read inside its own TTL, and hass.data[DOMAIN]
# is already created on setup and left in place, so nothing accumulates. Happy
# to clear it in async_unload_entry instead if you would rather it were
# explicit.
_FEED_CACHE_KEY = "_tripupdates_feed_cache"
_FEED_CACHE_TTL = max(1, DEFAULT_SCAN_INTERVAL - 5)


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

    @property
    def ctx(self):
        """Expose RouteContext to sensors."""
        return self._ctx

    async def _fetch_tripupdates_feed(self, session):
        """Return the parsed system-wide tripupdates feed, at most once a cycle.

        Shared across every coordinator in the integration. See the note beside
        _FEED_CACHE_KEY for why the feed rather than a filtered result is what
        gets cached.
        """
        cache = self.hass.data.setdefault(DOMAIN, {})
        cached = cache.get(_FEED_CACHE_KEY)
        if cached is not None and (time.monotonic() - cached[0]) < _FEED_CACHE_TTL:
            return cached[1]

        url = f"https://gtfspublic.metrarr.com/gtfs/public/tripupdates?api_token={self._api_token}"

        async with session.get(url, timeout=15) as response:
            if response.status != 200:
                raise RuntimeError(f"Realtime request failed HTTP {response.status}")

            raw_bytes = await response.read()

            feed_cls = getattr(gtfs_realtime_pb2, "FeedMessage", None)
            if feed_cls is None:
                raise RuntimeError(
                    "gtfs_realtime_pb2.FeedMessage not found. "
                    "Install/upgrade gtfs-realtime-bindings."
                )
            feed = feed_cls()  # type: ignore[operator]
            feed.ParseFromString(raw_bytes)

        # Only a successful parse is cached. A failure raises, and the next
        # coordinator retries rather than inheriting the error.
        cache[_FEED_CACHE_KEY] = (time.monotonic(), feed)
        return feed

    async def _fetch_realtime_by_trip(self, session) -> dict[str, dict[str, Any]]:
        """Return realtime predictions indexed by trip_id for our configured route."""
        if not self._api_token:
            return {}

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
                        if getattr(stu.departure, "delay", None) is not None:
                            live_delay_min = int(stu.departure.delay) // 60
                    elif stu.HasField("arrival") and getattr(stu.arrival, "time", 0):
                        ts = int(stu.arrival.time)
                        if getattr(stu.arrival, "delay", None) is not None:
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

            # 1) Scheduled: next trips INCLUDING tomorrow (lookahead_days)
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

            # 2) Realtime overlay
            realtime_by_trip = await self._fetch_realtime_by_trip(session)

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
                "line_name": ctx.route_label,
                "start_station_name": ctx.stop_display(ctx.origin_stop_id),
                "end_station_name": ctx.stop_display(ctx.destination_stop_id),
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

        base_attrs: dict[str, Any] = {
            "last_update": (self._coordinator.data or {}).get("last_update"),
            "train_number": self._train_number,
            "departure_station": (self._coordinator.data or {}).get(
                "start_station_name"
            ),
            "arrival_station": (self._coordinator.data or {}).get("end_station_name"),
            "line_name": (self._coordinator.data or {}).get("line_name"),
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
