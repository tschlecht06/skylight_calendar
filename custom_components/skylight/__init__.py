"""The Skylight Calendar integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from datetime import date, datetime, timedelta
import logging
import mimetypes
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, Unauthorized, UnknownUser
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .api import SkylightAPI, SkylightAPIError, SkylightAuthError
from .errors import raise_write_error
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_CALENDAR_INTERVAL,
    CONF_DEVICE_FINGERPRINT,
    CONF_FRAME_ID,
    CONF_FRAME_INTERVAL,
    CONF_FRAME_NAME,
    CONF_LISTS_INTERVAL,
    CONF_PHOTOS_INTERVAL,
    CONF_REFRESH_TOKEN,
    CONF_SENSOR_INTERVAL,
    DOMAIN,
    PLATFORM_BINARY_SENSOR,
    PLATFORM_CALENDAR,
    PLATFORM_IMAGE,
    PLATFORM_NUMBER,
    PLATFORM_SENSOR,
    PLATFORM_SWITCH,
    PLATFORM_TIME,
    PLATFORM_TODO,
    SCAN_INTERVAL_OPTIONS,
)
from .buddy import SkylightBuddyCoordinator
from .chore_ids import split_chore_uid
from .coordinator import (
    SkylightCalendarCoordinator,
    SkylightFrameCoordinator,
    SkylightListsCoordinator,
    SkylightPhotosCoordinator,
    SkylightSensorCoordinator,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    PLATFORM_CALENDAR,
    PLATFORM_TODO,
    PLATFORM_SENSOR,
    PLATFORM_IMAGE,
    PLATFORM_SWITCH,
    PLATFORM_NUMBER,
    PLATFORM_TIME,
    PLATFORM_BINARY_SENSOR,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a Skylight frame from a config entry."""
    session = async_get_clientsession(hass)

    access_token = entry.data.get(CONF_ACCESS_TOKEN)
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
    device_fp = entry.data.get(CONF_DEVICE_FINGERPRINT, "")
    frame_id = entry.data.get(CONF_FRAME_ID)
    frame_name = entry.data.get(CONF_FRAME_NAME) or f"Skylight Frame {frame_id}"

    if not access_token or not refresh_token or not frame_id:
        _LOGGER.error(
            "Skylight config entry incomplete (missing tokens or frame_id) — "
            "please remove and re-add the integration"
        )
        return False

    async def _persist_tokens(new_access: str, new_refresh: str, new_fp: str | None) -> None:
        new_data = {
            **entry.data,
            CONF_ACCESS_TOKEN: new_access,
            CONF_REFRESH_TOKEN: new_refresh,
        }
        if new_fp:
            new_data[CONF_DEVICE_FINGERPRINT] = new_fp
        hass.config_entries.async_update_entry(entry, data=new_data)

    api = SkylightAPI(
        session=session,
        access_token=access_token,
        refresh_token=refresh_token,
        device_fingerprint=device_fp,
        token_update_cb=_persist_tokens,
    )

    def _interval(key: str) -> int:
        return int(entry.options.get(key, SCAN_INTERVAL_OPTIONS[key]))

    calendar_coord = SkylightCalendarCoordinator(
        hass, api, frame_id, _interval(CONF_CALENDAR_INTERVAL)
    )
    lists_coord = SkylightListsCoordinator(
        hass, api, frame_id, _interval(CONF_LISTS_INTERVAL)
    )
    sensor_coord = SkylightSensorCoordinator(
        hass, api, frame_id, _interval(CONF_SENSOR_INTERVAL)
    )
    frame_coord = SkylightFrameCoordinator(
        hass, api, frame_id, _interval(CONF_FRAME_INTERVAL)
    )
    photos_coord = SkylightPhotosCoordinator(
        hass, api, frame_id, _interval(CONF_PHOTOS_INTERVAL)
    )
    buddy_coord = SkylightBuddyCoordinator(
        hass, api, frame_id, _interval(CONF_FRAME_INTERVAL)
    )

    await calendar_coord.async_config_entry_first_refresh()
    await lists_coord.async_config_entry_first_refresh()
    await sensor_coord.async_config_entry_first_refresh()
    await frame_coord.async_config_entry_first_refresh()
    # Photos are optional — don't fail entry setup if the feed 500s.
    try:
        await photos_coord.async_config_entry_first_refresh()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Initial photos refresh failed — continuing without photos")
    # Buddies are optional too; their entities appear on a later refresh.
    try:
        await buddy_coord.async_config_entry_first_refresh()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Initial Buddy refresh failed — continuing without Buddies")

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "api": api,
        "frame_id": frame_id,
        "frame_name": frame_name,
        "calendar_coordinator": calendar_coord,
        "lists_coordinator": lists_coord,
        "sensor_coordinator": sensor_coord,
        "frame_coordinator": frame_coord,
        "photos_coordinator": photos_coord,
        "buddy_coordinator": buddy_coord,
        # Setup-time entry data/options, compared by _async_reload_entry so a
        # token-only update (see _persist_tokens) skips the full reload.
        "_setup_snapshot": (dict(entry.data), dict(entry.options)),
    }

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, frame_id)},
        manufacturer="Skylight",
        name=frame_name,
        model="Calendar Frame",
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    # Poll intervals are baked into the coordinators at construction, so a change
    # only takes effect on reload.
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    return True


# Entry-data keys that rotate during normal operation; updating them must not
# reload the entry (see _async_reload_entry).
_TOKEN_KEYS = frozenset({CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_DEVICE_FINGERPRINT})


def _tokens_only_changed(
    old_data: Mapping[str, Any],
    new_data: Mapping[str, Any],
    old_options: Mapping[str, Any],
    new_options: Mapping[str, Any],
) -> bool:
    """Whether a config-entry update only rotated auth tokens.

    The client already holds the new tokens in memory (and _persist_tokens
    stores them through async_update_entry), so a reload would tear down every
    platform for an hourly no-op — and strand in-flight requests while no
    entries are loaded.
    """

    def without_tokens(data: Mapping[str, Any]) -> dict:
        return {k: v for k, v in data.items() if k not in _TOKEN_KEYS}

    return without_tokens(old_data) == without_tokens(new_data) and dict(old_options) == dict(
        new_options
    )


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload after the options flow saves — but not for token rotations.

    _persist_tokens stores refreshed tokens through async_update_entry, which
    fires this listener on every routine refresh (~hourly). Reloading there
    tears down all platforms for a no-op; when only token keys moved, refresh
    the snapshot and carry on with the already-updated client.
    """
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    snapshot = runtime.get("_setup_snapshot") if runtime else None
    if snapshot is not None and _tokens_only_changed(
        snapshot[0], entry.data, snapshot[1], entry.options
    ):
        runtime["_setup_snapshot"] = (dict(entry.data), dict(entry.options))
        return
    await hass.config_entries.async_reload(entry.entry_id)


SERVICE_UPLOAD_MEDIA = "upload_media"
SERVICE_CREATE_EVENT = "create_event"
SERVICE_UPDATE_EVENT = "update_event"
SERVICE_DELETE_EVENT = "delete_event"
SERVICE_GET_EVENTS = "get_events"
SERVICE_GET_REWARDS = "get_rewards"
SERVICE_CREATE_CHORE = "create_chore"
SERVICE_UPDATE_CHORE = "update_chore"
SERVICE_COMPLETE_CHORE = "complete_chore"
SERVICE_CREATE_TASK = "create_task"
SERVICE_CREATE_LIST = "create_list"
SERVICE_DELETE_LIST = "delete_list"
SERVICE_DELETE_CHORE = "delete_chore"
SERVICE_CREATE_REWARD = "create_reward"
SERVICE_REDEEM_REWARD = "redeem_reward"
SERVICE_CREATE_RECIPE = "create_recipe"
SERVICE_PLAN_MEAL = "plan_meal"
SERVICE_ADD_RECIPE_TO_GROCERY_LIST = "add_recipe_to_grocery_list"
SERVICE_GET_MEAL_CATEGORIES = "get_meal_categories"
SERVICE_GET_RECIPES = "get_recipes"
SERVICE_GET_MEALS = "get_meals"
SERVICE_UPDATE_RECIPE = "update_recipe"
SERVICE_DELETE_RECIPE = "delete_recipe"
SERVICE_DELETE_MEAL = "delete_meal"

_ALLOWED_EXTS = {
    # images
    "jpg", "jpeg", "png", "gif", "heic", "heif", "webp",
    # videos (Skylight app accepts short clips)
    "mp4", "mov", "m4v",
}

# Every service accepts an optional frame_id; it's only required when more than
# one frame is configured.
_FRAME_ID_FIELD = {vol.Optional("frame_id"): vol.All(str, vol.Length(min=1))}

# Skylight document IDs are numeric. Anything else is refused before it can
# be interpolated into a request path (e.g. "1/../../other_frame").
_NUMERIC_ID = vol.All(cv.string, vol.Match(r"^[0-9]+\Z"))
_SUMMARY = vol.All(str, vol.Length(min=1))
_POINTS = vol.All(vol.Coerce(int), vol.Range(min=0))


UPLOAD_MEDIA_SCHEMA = vol.Schema(
    {
        vol.Required("file_path"): vol.All(str, vol.Length(min=1)),
        vol.Optional("caption", default=""): str,
        **_FRAME_ID_FIELD,
    }
)

CREATE_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("summary"): _SUMMARY,
        # A bare date makes an all-day event; a date and time makes a timed one.
        # cv.date first: cv.datetime also accepts a bare date (as midnight).
        vol.Required("start"): vol.Any(cv.date, cv.datetime),
        vol.Optional("end"): vol.Any(cv.date, cv.datetime),
        vol.Optional("description"): cv.string,
        vol.Optional("location"): cv.string,
        # Unlike chores, Skylight keeps one event for all its assignees.
        vol.Optional("assignees"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
        **_FRAME_ID_FIELD,
    }
)


_EVENT_TIME = vol.Any(cv.date, cv.datetime)  # cv.date first; see CREATE_EVENT_SCHEMA

UPDATE_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("event_id"): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional("summary"): _SUMMARY,
        vol.Optional("start"): _EVENT_TIME,
        vol.Optional("end"): _EVENT_TIME,
        vol.Optional("description"): cv.string,
        vol.Optional("location"): cv.string,
        # Replaces the event's family members; an empty list unassigns it.
        vol.Optional("assignees"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
        **_FRAME_ID_FIELD,
    }
)

DELETE_EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("event_id"): vol.All(cv.string, vol.Length(min=1)),
        **_FRAME_ID_FIELD,
    }
)

GET_EVENTS_SCHEMA = vol.Schema(
    {
        vol.Optional("start"): cv.date,
        vol.Optional("end"): cv.date,
        vol.Optional("query"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

GET_REWARDS_SCHEMA = vol.Schema(
    {
        vol.Optional("query"): cv.string,
        vol.Optional("who"): cv.string,
        vol.Optional("include_redeemed", default=False): cv.boolean,
        **_FRAME_ID_FIELD,
    }
)

# How far back skylight.get_rewards looks for redeemed rewards, as the web app does.
REDEEMED_WINDOW = timedelta(days=30)


def _has_assignee(data: dict) -> dict:
    """A normal chore needs an assignee; an up-for-grabs chore is
    intentionally unassigned, so the requirement is skipped in that case."""
    if data.get("up_for_grabs"):
        return data
    if not data.get("assignees") and not data.get("category_ids"):
        raise vol.Invalid(
            "A chore needs an assignee: pass assignees (family member names) "
            "or category_ids (raw IDs), unless up_for_grabs is true."
        )
    return data


def _has_renewal_schedule(data: dict) -> dict:
    """Require one complete scheduling mode for completion-based renewal."""
    interval = data.get("renewal_interval")
    unit = data.get("renewal_unit")
    if (interval is None) != (unit is None):
        raise vol.Invalid("renewal_interval and renewal_unit must be supplied together")
    if interval is not None and (
        data.get("recurrence_set") or data.get("recurring_until")
    ):
        raise vol.Invalid("Renewal cannot be combined with calendar recurrence")
    return data


CREATE_CHORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("summary"): _SUMMARY,
            # Either form works, and both accept one value or several — the
            # route creates one chore per assignee.
            vol.Optional("assignees"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional("start"): cv.date,
            vol.Optional("start_time"): cv.string,
            vol.Optional("description"): cv.string,
            vol.Optional("routine", default=False): cv.boolean,
            vol.Optional("up_for_grabs", default=False): cv.boolean,
            vol.Optional("recurrence_set"): cv.string,
            vol.Optional("recurring_until"): cv.date,
            vol.Optional("renewal_interval"): vol.All(
                vol.Coerce(int), vol.Range(min=1)
            ),
            vol.Optional("renewal_unit"): vol.In(["day", "week", "month"]),
            **_FRAME_ID_FIELD,
        }
    ),
    _has_assignee,
    _has_renewal_schedule,
)


def _has_chore_metadata(data: dict) -> dict:
    """Avoid issuing empty updates or accidentally addressing an occurrence."""
    if not data["chore_id"].isascii() or not data["chore_id"].isdigit():
        raise vol.Invalid("chore_id must be the bare numeric series ID")
    if "emoji" not in data and "reward_points" not in data:
        raise vol.Invalid("Supply emoji or reward_points, or both")
    return data


UPDATE_CHORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("chore_id"): cv.string,
            vol.Optional("emoji"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("reward_points"): _POINTS,
            **_FRAME_ID_FIELD,
        }
    ),
    _has_chore_metadata,
)


def _has_completion_target(data: dict) -> dict:
    """Validate exact chore identity and one explicit completion recipient."""
    # Anything that doesn't parse comes back whole as the "series", so a bad
    # occurrence suffix fails the digit check below.
    series_id = split_chore_uid(data["chore_id"]).series
    if not series_id.isascii() or not series_id.isdigit():
        raise vol.Invalid(
            "chore_id must be a numeric series ID, optionally followed by "
            "-YYYY-MM-DD or -YYYY-MM-DD-HHMM"
        )
    if bool(data.get("assignee")) == bool(data.get("category_id")):
        raise vol.Invalid("Supply exactly one of assignee or category_id")
    if "assignee" in data and not data["assignee"].strip():
        raise vol.Invalid("assignee must contain a family member name")
    return data


COMPLETE_CHORE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("chore_id"): cv.string,
            vol.Optional("assignee"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("category_id"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("completed_on"): cv.date,
            **_FRAME_ID_FIELD,
        }
    ),
    _has_completion_target,
)


CREATE_TASK_SCHEMA = vol.Schema(
    {
        vol.Required("summary"): _SUMMARY,
        vol.Optional("emoji"): cv.string,
        vol.Optional("reward_points"): _POINTS,
        vol.Optional("routine", default=False): cv.boolean,
        **_FRAME_ID_FIELD,
    }
)

CREATE_LIST_SCHEMA = vol.Schema(
    {
        vol.Required("label"): _SUMMARY,
        vol.Optional("kind", default="to_do"): vol.In(["to_do", "shopping"]),
        vol.Optional("color"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

DELETE_LIST_SCHEMA = vol.Schema(
    {vol.Required("list_id"): cv.string, **_FRAME_ID_FIELD}
)

DELETE_CHORE_SCHEMA = vol.Schema(
    {vol.Required("chore_id"): cv.string, **_FRAME_ID_FIELD}
)

CREATE_REWARD_SCHEMA = vol.Schema(
    {
        vol.Required("name"): _SUMMARY,
        vol.Required("point_value"): _POINTS,
        vol.Optional("description"): cv.string,
        vol.Optional("emoji"): cv.string,
        vol.Optional("category_ids"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("respawn_on_redemption", default=False): cv.boolean,
        **_FRAME_ID_FIELD,
    }
)

REDEEM_REWARD_SCHEMA = vol.Schema(
    {
        vol.Required("reward_id"): cv.string,
        vol.Optional("category_id"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

CREATE_RECIPE_SCHEMA = vol.Schema(
    {
        vol.Required("summary"): _SUMMARY,
        vol.Optional("description"): cv.string,
        # Skylight rejects recipes without a slot ("categoryless recipes").
        vol.Required("meal_category_id"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

PLAN_MEAL_SCHEMA = vol.Schema(
    {
        vol.Required("date"): cv.date,
        vol.Required("meal_category_id"): cv.string,
        vol.Optional("recipe_id"): _NUMERIC_ID,
        **_FRAME_ID_FIELD,
    }
)

ADD_RECIPE_TO_GROCERY_LIST_SCHEMA = vol.Schema(
    {vol.Required("recipe_id"): _NUMERIC_ID, **_FRAME_ID_FIELD}
)

GET_MEAL_CATEGORIES_SCHEMA = vol.Schema({**_FRAME_ID_FIELD})

GET_RECIPES_SCHEMA = vol.Schema(
    {vol.Optional("query"): cv.string, **_FRAME_ID_FIELD}
)

GET_MEALS_SCHEMA = vol.Schema(
    {
        vol.Required("start"): cv.date,
        vol.Optional("end"): cv.date,
        **_FRAME_ID_FIELD,
    }
)

UPDATE_RECIPE_SCHEMA = vol.Schema(
    {
        vol.Required("recipe_id"): _NUMERIC_ID,
        vol.Optional("summary"): _SUMMARY,
        vol.Optional("description"): cv.string,
        vol.Optional("meal_category_id"): cv.string,
        **_FRAME_ID_FIELD,
    }
)

DELETE_RECIPE_SCHEMA = vol.Schema(
    {vol.Required("recipe_id"): _NUMERIC_ID, **_FRAME_ID_FIELD}
)

DELETE_MEAL_SCHEMA = vol.Schema(
    {
        vol.Required("meal_id"): _NUMERIC_ID,
        vol.Optional("date"): cv.date,
        **_FRAME_ID_FIELD,
    }
)


def _resolve_entry(hass: HomeAssistant, target_frame: str | None) -> dict:
    """Pick the loaded config entry a service call targets."""
    entries = hass.data.get(DOMAIN, {})
    if not entries:
        raise HomeAssistantError("No Skylight config entries loaded.")

    if target_frame:
        entry_data = next(
            (v for v in entries.values() if str(v.get("frame_id")) == str(target_frame)),
            None,
        )
        if entry_data is None:
            raise HomeAssistantError(
                f"No Skylight frame with id={target_frame} configured."
            )
        return entry_data

    if len(entries) > 1:
        raise HomeAssistantError(
            "Multiple Skylight frames configured — pass frame_id to disambiguate."
        )
    return next(iter(entries.values()))


# ── Service actions ─────────────────────────────────────────────────────
# Each takes the resolved client + frame and the validated call data. The
# dispatcher in _make_write_handler owns entry resolution, error translation and
# the follow-up coordinator refresh, so these stay one call each.

ServiceAction = Callable[[SkylightAPI, str, Mapping[str, Any]], Awaitable[dict | None]]


async def _resolve_assignees(
    api: SkylightAPI, frame_id: str, names: list[str]
) -> list[str]:
    """Map family member names onto category IDs.

    Only categories with ``linked_to_profile`` are candidates. A frame's
    category list also holds calendar buckets ("US Holidays", "Garbage Pickup")
    and near-miss names — "Robbie" and "Robbie's Calendar" both exist on a real
    frame — and assigning a chore to one of those is silently wrong rather than
    an error, so they're excluded outright. Exact matches beat substring ones
    for the same reason.
    """
    people: list[tuple[str, str]] = [
        (str(c.get("id")), (c.get("attributes") or {}).get("label") or "")
        for c in (await api.get_categories(frame_id)).get("data", []) or []
        if (c.get("attributes") or {}).get("linked_to_profile")
    ]

    resolved: list[str] = []
    unknown: list[str] = []
    for name in names:
        wanted = name.strip().lower()
        exact = next((cid for cid, label in people if label.lower() == wanted), None)
        partial = next((cid for cid, label in people if wanted in label.lower()), None)
        if match := (exact or partial):
            resolved.append(match)
        else:
            unknown.append(name)

    if unknown:
        known = ", ".join(sorted(label for _, label in people if label)) or "none"
        raise HomeAssistantError(
            f"Unknown Skylight family member(s): {', '.join(unknown)}. "
            f"Known members on this frame: {known}."
        )
    return resolved


async def _create_chore(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    start: date | None = data.get("start")
    until: date | None = data.get("recurring_until")
    category_ids = list(data.get("category_ids") or [])
    if names := data.get("assignees"):
        category_ids += await _resolve_assignees(api, frame_id, names)
    await api.create_chores(
        frame_id,
        summary=data["summary"],
        start=(start or dt_util.now().date()).isoformat(),
        category_ids=category_ids,
        description=data.get("description"),
        start_time=data.get("start_time"),
        routine=data["routine"],
        up_for_grabs=data["up_for_grabs"],
        recurrence_set=data.get("recurrence_set"),
        recurring_until=until.isoformat() if until else None,
        renewal_interval=data.get("renewal_interval"),
        renewal_unit=data.get("renewal_unit"),
    )


def _event_window(start, end):
    """Normalise a start/end pair: (start, end, all_day).

    A bare date is all-day and ends the next day by default (HA's exclusive end
    convention); a date and time is timed and ends an hour later by default.
    Naive times use HA's time zone.
    """
    all_day = not isinstance(start, datetime)
    if end is not None and isinstance(end, datetime) == all_day:
        raise HomeAssistantError(
            "Start and end must both be dates (all-day) or both be date and time."
        )
    if all_day:
        end = end or start + timedelta(days=1)
    else:
        tz = dt_util.get_default_time_zone()
        start = start if start.tzinfo else start.replace(tzinfo=tz)
        end = end or start + timedelta(hours=1)
        end = end if end.tzinfo else end.replace(tzinfo=tz)
    if end <= start:
        raise HomeAssistantError("The event has to end after it starts.")
    return start, end, all_day


async def _create_event(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Create an event on the frame's own calendar, optionally for family members.

    This is what ``calendar.create_event`` can't do: the generic HA action has no
    way to say whose event it is, so events made there show up unassigned.
    """
    start, end, all_day = _event_window(data["start"], data.get("end"))
    category_ids = list(data.get("category_ids") or [])
    if names := data.get("assignees"):
        category_ids += await _resolve_assignees(api, frame_id, names)
    await api.create_calendar_event(
        frame_id,
        summary=data["summary"],
        starts_at=start.isoformat(),
        ends_at=end.isoformat(),
        all_day=all_day,
        description=data.get("description"),
        location=data.get("location"),
        category_ids=list(dict.fromkeys(category_ids)) or None,
        timezone=str(dt_util.get_default_time_zone()),
    )


async def _update_event(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Change only the supplied fields of one event, including who it's for."""
    attributes: dict[str, Any] = {}
    if "summary" in data:
        attributes["summary"] = data["summary"]
    for key in ("description", "location"):
        if key in data:
            attributes[key] = data[key] or ""
    if "start" in data:
        start, end, all_day = _event_window(data["start"], data.get("end"))
        attributes.update(
            starts_at=start.isoformat(), ends_at=end.isoformat(), all_day=all_day
        )
    elif "end" in data:
        raise HomeAssistantError("Pass start together with end when moving an event.")
    if "assignees" in data or "category_ids" in data:
        category_ids = list(data.get("category_ids") or [])
        if names := data.get("assignees"):
            category_ids += await _resolve_assignees(api, frame_id, names)
        attributes["category_ids"] = list(dict.fromkeys(category_ids))
    if not attributes:
        raise HomeAssistantError("Nothing to change: pass at least one field to update.")
    attributes["timezone"] = str(dt_util.get_default_time_zone())
    await api.update_calendar_event(frame_id, data["event_id"], attributes)


async def _delete_event(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.delete_calendar_event(frame_id, data["event_id"])


def _event_category_ids(ev: Mapping[str, Any]) -> list[str]:
    """Family-member (category) IDs on one calendar event, whichever shape the feed uses.

    The create/update body takes a flat ``category_ids`` list, but the read feed has been
    seen to carry members elsewhere, so accept the attribute and JSON:API relationship forms.
    """
    def ids_of(value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, dict):
            value = value.get("data", value)
            if isinstance(value, dict):
                value = [value]
        if not isinstance(value, (list, tuple)):
            value = [value]
        out = []
        for item in value:
            item_id = item.get("id") if isinstance(item, dict) else item
            if item_id not in (None, ""):
                out.append(str(item_id))
        return out

    attrs = ev.get("attributes") or {}
    rels = ev.get("relationships") or {}
    for value in (
        attrs.get("category_ids"), attrs.get("categories"), attrs.get("category_id"),
        rels.get("categories"), rels.get("category"),
    ):
        if found := ids_of(value):
            return found
    _LOGGER.debug(
        "Skylight event %s: no family members found (attribute keys %s, relationship keys %s)",
        ev.get("id"), sorted(attrs), sorted(rels),
    )
    return []


async def _get_events(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """List events with their Skylight IDs and family members (read-only).

    calendar.get_events returns neither, so edits and deletes need this to find
    the event they mean.
    """
    start: date = data.get("start") or dt_util.now().date()
    end: date = data.get("end") or start + timedelta(days=14)
    if end < start:
        raise HomeAssistantError("end must not be before start.")
    query = (data.get("query") or "").strip().casefold()
    names = {
        str(c.get("id")): (c.get("attributes") or {}).get("label") or ""
        for c in (await api.get_categories(frame_id)).get("data", []) or []
    }
    raw = await api.get_calendar_events(
        frame_id, start.isoformat(), (end + timedelta(days=1)).isoformat(),
        timezone=str(dt_util.get_default_time_zone()),
    )
    events = []
    for ev in raw.get("data", []) or []:
        attrs = ev.get("attributes") or {}
        summary = attrs.get("summary") or ""
        if query and query not in summary.casefold():
            continue
        ids = _event_category_ids(ev)
        events.append(
            {
                "event_id": str(ev.get("id")),
                "summary": summary,
                "start": attrs.get("starts_at"),
                "end": attrs.get("ends_at"),
                "all_day": bool(attrs.get("all_day")),
                "location": attrs.get("location") or "",
                "description": attrs.get("description") or "",
                "assignees": [names.get(i, i) for i in ids],
            }
        )
    events.sort(key=lambda e: e["start"] or "")
    return {"events": events}


def _reward_category_id(reward: Mapping[str, Any]) -> str:
    """The family member a reward belongs to: Skylight gives each reward one category."""
    rel = ((reward.get("relationships") or {}).get("category") or {}).get("data")
    if isinstance(rel, dict) and rel.get("id") is not None:
        return str(rel["id"])
    attrs = reward.get("attributes") or {}
    if attrs.get("category_id") is not None:
        return str(attrs["category_id"])
    many = ((reward.get("relationships") or {}).get("categories") or {}).get("data") or []
    return str(many[0].get("id")) if many and isinstance(many[0], dict) else ""


async def _get_rewards(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """List rewards with their IDs, star cost and family member (read-only).

    skylight.redeem_reward needs a reward_id and the member's category_id; nothing else
    gives them. Skylight keeps one reward record per family member, so the same reward
    appears once for each member it was made for.
    """
    query = (data.get("query") or "").strip().casefold()
    who = (data.get("who") or "").strip().casefold()
    include_redeemed = bool(data.get("include_redeemed"))
    names = {
        str(c.get("id")): (c.get("attributes") or {}).get("label") or ""
        for c in (await api.get_categories(frame_id)).get("data", []) or []
    }
    if include_redeemed:
        now = dt_util.now()
        raw = await api.get_rewards(
            frame_id, (now - REDEEMED_WINDOW).isoformat(), now.isoformat()
        )
    else:
        raw = await api.get_rewards(frame_id)
    records = (raw or {}).get("data") or []
    rewards = []
    for reward in records if isinstance(records, list) else []:
        if not isinstance(reward, dict):
            continue
        attrs = reward.get("attributes") or {}
        name = attrs.get("name") or ""
        category_id = _reward_category_id(reward)
        member = names.get(category_id, "")
        redeemed_at = attrs.get("redeemed_at")
        if redeemed_at and not include_redeemed:
            continue
        if query and query not in name.casefold():
            continue
        if who and not member.casefold().startswith(who):
            continue
        rewards.append(
            {
                "reward_id": str(reward.get("id")),
                "name": name,
                "point_value": attrs.get("point_value"),
                "emoji": attrs.get("emoji_icon") or "",
                "description": attrs.get("description") or "",
                "category_id": category_id,
                "who": member,
                "redeemed": bool(redeemed_at),
                "redeemed_at": redeemed_at,
                "stays_available": bool(attrs.get("respawn_on_redemption")),
            }
        )
    rewards.sort(key=lambda r: (r["who"].casefold(), r["point_value"] or 0, r["name"].casefold()))
    return {"rewards": rewards}


async def _update_chore(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> None:
    """Only change explicitly supplied metadata; zero means no star reward."""
    attributes = {}
    if "emoji" in data:
        attributes["emoji_icon"] = data["emoji"]
    if "reward_points" in data:
        # Skylight rejects numeric zero; null is its native no-reward value.
        attributes["reward_points"] = data["reward_points"] or None
    await api.update_chore(frame_id, data["chore_id"], attributes)


async def _complete_chore(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> None:
    """Complete a fresh pending occurrence for one exact family member."""
    members = [
        c for c in (await api.get_categories(frame_id)).get("data", []) or []
        if (c.get("attributes") or {}).get("linked_to_profile") and c.get("id")
    ]
    if "category_id" in data:
        matches = [c for c in members if str(c["id"]) == data["category_id"]]
    else:
        wanted = data["assignee"].strip().casefold()
        matches = [
            c for c in members
            if ((c.get("attributes") or {}).get("label") or "").strip().casefold()
            == wanted
        ]
    if len(matches) != 1:
        raise HomeAssistantError(
            "Completion recipient must identify exactly one family member on this frame"
        )
    category_id = str(matches[0]["id"])
    series_id, instance_date, instance_time = split_chore_uid(data["chore_id"])
    completed_on = data.get("completed_on") or dt_util.now().date()
    day = date.fromisoformat(instance_date) if instance_date else completed_on
    payload = await api.get_chores(
        frame_id, day.isoformat(), (day + timedelta(days=1)).isoformat()
    )
    chores = [
        c for c in payload.get("data", []) or []
        if str(c.get("id")) == data["chore_id"]
    ]
    if len(chores) != 1:
        raise HomeAssistantError("Chore occurrence was not found; refresh its ID first")
    attrs = chores[0].get("attributes") or {}
    if attrs.get("status") in {"complete", "completed"} or attrs.get(
        "completed_on"
    ) or attrs.get("completed_at"):
        return  # Do not award stars again or change an existing completion's owner.
    if attrs.get("status") != "pending":
        raise HomeAssistantError("Chore does not have a confirmed pending status")
    category = (chores[0].get("relationships") or {}).get("category") or {}
    assigned = (category.get("data") or {}).get("id") or attrs.get("category_id")
    if not attrs.get("up_for_grabs") and str(assigned or "") != category_id:
        raise HomeAssistantError("Chore is assigned to a different family member")
    await api.complete_chore(
        frame_id, series_id, completed_on.isoformat(), instance_date,
        instance_time=instance_time, category_id=category_id,
    )


async def _create_task(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_task_box_item(
        frame_id,
        summary=data["summary"],
        emoji_icon=data.get("emoji"),
        routine=data["routine"],
        reward_points=data.get("reward_points"),
    )


async def _create_list(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_list(
        frame_id, label=data["label"], kind=data["kind"], color=data.get("color")
    )


async def _delete_list(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.delete_list(frame_id, data["list_id"])


async def _delete_chore(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Delete a chore outright — the only supported way to remove an
    up-for-grabs chore, since it has no assignee and so never appears in a
    per-member todo list (todo.remove_item has nothing to target).

    Accepts an occurrence id as listed in a chores sensor; the route is keyed on
    the series, so the date/time suffix is dropped, as the todo entity does."""
    await api.delete_chore(frame_id, split_chore_uid(data["chore_id"]).series)


async def _create_reward(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.create_reward(
        frame_id,
        name=data["name"],
        point_value=data["point_value"],
        description=data.get("description"),
        emoji_icon=data.get("emoji"),
        category_ids=data.get("category_ids"),
        respawn_on_redemption=data["respawn_on_redemption"],
    )


async def _redeem_reward(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.redeem_reward(frame_id, data["reward_id"], data.get("category_id"))


def _doc_id(resp: Any) -> str | None:
    """ID of a created document, whether the reply is plain JSON or JSON:API."""
    if isinstance(resp, list):
        resp = resp[0] if len(resp) == 1 else None
    if not isinstance(resp, dict):
        return None
    data = resp.get("data")
    if isinstance(data, list) and len(data) == 1:
        data = data[0]
    doc = data if isinstance(data, dict) else resp
    ident = doc.get("id")
    return str(ident) if ident is not None else None


def _doc_list(resp: Any) -> list[dict]:
    """The document list of a reply, whether plain JSON or JSON:API."""
    if isinstance(resp, list):
        return [d for d in resp if isinstance(d, dict)]
    if isinstance(resp, dict) and isinstance(resp.get("data"), list):
        return [d for d in resp["data"] if isinstance(d, dict)]
    return []


def _rel_id(doc: dict, name: str) -> str | None:
    rel = ((doc.get("relationships") or {}).get(name) or {}).get("data") or {}
    ident = rel.get("id") if isinstance(rel, dict) else None
    if ident is None:
        ident = (doc.get("attributes") or {}).get(f"{name}_id", doc.get(f"{name}_id"))
    return str(ident) if ident is not None else None


def _attrs(doc: dict) -> dict:
    return doc.get("attributes") if isinstance(doc.get("attributes"), dict) else doc


async def _get_meal_categories(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> dict:
    """Meal slots with their frame-specific IDs (needed by plan_meal)."""
    resp = await api.get_meal_categories(frame_id)
    return {
        "categories": [
            {"id": str(d.get("id")), "label": _attrs(d).get("label")}
            for d in _doc_list(resp)
        ]
    }


async def _get_recipes(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """Recipes in the frame's meal planner, with their IDs."""
    query = (data.get("query") or "").casefold()
    recipes = []
    for d in _doc_list(await api.get_recipes(frame_id)):
        a = _attrs(d)
        summary = a.get("summary") or ""
        if query and query not in summary.casefold():
            continue
        recipes.append(
            {
                "id": str(d.get("id")),
                "summary": summary,
                "description": a.get("description"),
                "meal_category_id": _rel_id(d, "meal_category"),
            }
        )
    return {"recipes": recipes}


async def _get_meals(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    """Planned meals (sittings) between start and end, inclusive, with IDs."""
    start: date = data["start"]
    end: date = data.get("end") or start
    if end < start:
        raise HomeAssistantError("end must be on or after start")
    resp = await api.get_meals(
        frame_id, start.isoformat(), (end + timedelta(days=1)).isoformat()
    )
    included = resp.get("included", []) if isinstance(resp, dict) else []
    labels = {
        str(i.get("id")): _attrs(i).get("label")
        for i in included or []
        if i.get("type") == "meal_category"
    }
    titles = {
        str(i.get("id")): _attrs(i).get("summary")
        for i in included or []
        if i.get("type") == "meal_recipe"
    }
    meals = []
    for d in _doc_list(resp):
        a = _attrs(d)
        cat_id = _rel_id(d, "meal_category")
        recipe_id = _rel_id(d, "meal_recipe")
        meals.append(
            {
                "id": str(d.get("id")),
                "date": a.get("date") or ((a.get("instances") or [None])[0]),
                "instances": a.get("instances"),
                "recurring": a.get("recurring"),
                "meal_category_id": cat_id,
                "category": labels.get(cat_id or ""),
                "recipe_id": recipe_id,
                "recipe": titles.get(recipe_id or "") or a.get("summary"),
                "note": a.get("note"),
            }
        )
    return {"meals": meals}


async def _create_recipe(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    resp = await api.create_recipe(
        frame_id,
        summary=data["summary"],
        description=data.get("description"),
        meal_category_id=data.get("meal_category_id"),
    )
    return {"recipe_id": _doc_id(resp)}


async def _plan_meal(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> dict:
    resp = await api.create_meal_sitting(
        frame_id,
        date=data["date"].isoformat(),
        meal_category_id=data["meal_category_id"],
        recipe_id=data.get("recipe_id"),
    )
    meal_id = _doc_id(resp)
    if meal_id is None:
        # The sitting endpoint's reply carries no usable ID: find the new
        # sitting by date + slot + recipe. Newest wins if there are several.
        day: date = data["date"]
        listed = await _get_meals(api, frame_id, {"start": day, "end": day})
        matches = [
            m["id"]
            for m in listed["meals"]
            if m["meal_category_id"] == str(data["meal_category_id"])
            and m["recipe_id"] == (str(data["recipe_id"]) if data.get("recipe_id") else None)
        ]
        meal_id = max(matches, key=lambda i: int(i) if i.isdigit() else 0) if matches else None
    return {"meal_id": meal_id}


async def _update_recipe(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    attributes = {
        k: data[k] for k in ("summary", "description", "meal_category_id") if k in data
    }
    if not attributes:
        raise HomeAssistantError("update_recipe needs at least one field to change")
    await api.update_recipe(frame_id, data["recipe_id"], attributes)


async def _delete_recipe(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    await api.delete_recipe(frame_id, data["recipe_id"])


async def _delete_meal(api: SkylightAPI, frame_id: str, data: Mapping[str, Any]) -> None:
    """Delete one day of a planned meal. ``date`` may be omitted for a one-off
    meal; it is then looked up within the next year."""
    day: date | None = data.get("date")
    if day is None:
        today = dt_util.now().date()
        listed = await _get_meals(
            api, frame_id, {"start": today - timedelta(days=31), "end": today + timedelta(days=366)}
        )
        meal = next((m for m in listed["meals"] if m["id"] == str(data["meal_id"])), None)
        if meal is None:
            raise HomeAssistantError(f"No planned meal {data['meal_id']} found; pass date")
        instances = meal.get("instances") or ([meal["date"]] if meal.get("date") else [])
        if meal.get("recurring") or len(instances) != 1:
            raise HomeAssistantError(
                f"Meal {data['meal_id']} repeats; pass the date of the day to delete"
            )
        day = date.fromisoformat(str(instances[0])[:10])
    await api.delete_meal_sitting_instance(frame_id, data["meal_id"], day.isoformat())


async def _add_recipe_to_grocery(
    api: SkylightAPI, frame_id: str, data: Mapping[str, Any]
) -> None:
    await api.add_recipe_to_grocery_list(frame_id, data["recipe_id"])


# (service name, schema, coordinator to refresh afterwards, action)
_WRITE_SERVICES: tuple[tuple[str, vol.Schema, str, ServiceAction], ...] = (
    (SERVICE_CREATE_EVENT, CREATE_EVENT_SCHEMA, "calendar_coordinator", _create_event),
    (SERVICE_UPDATE_EVENT, UPDATE_EVENT_SCHEMA, "calendar_coordinator", _update_event),
    (SERVICE_DELETE_EVENT, DELETE_EVENT_SCHEMA, "calendar_coordinator", _delete_event),
    (SERVICE_CREATE_CHORE, CREATE_CHORE_SCHEMA, "sensor_coordinator", _create_chore),
    (SERVICE_UPDATE_CHORE, UPDATE_CHORE_SCHEMA, "sensor_coordinator", _update_chore),
    (SERVICE_COMPLETE_CHORE, COMPLETE_CHORE_SCHEMA, "sensor_coordinator", _complete_chore),
    (SERVICE_CREATE_TASK, CREATE_TASK_SCHEMA, "sensor_coordinator", _create_task),
    (SERVICE_CREATE_LIST, CREATE_LIST_SCHEMA, "lists_coordinator", _create_list),
    (SERVICE_DELETE_LIST, DELETE_LIST_SCHEMA, "lists_coordinator", _delete_list),
    (SERVICE_DELETE_CHORE, DELETE_CHORE_SCHEMA, "sensor_coordinator", _delete_chore),
    (SERVICE_CREATE_REWARD, CREATE_REWARD_SCHEMA, "sensor_coordinator", _create_reward),
    (SERVICE_REDEEM_REWARD, REDEEM_REWARD_SCHEMA, "sensor_coordinator", _redeem_reward),
    (SERVICE_CREATE_RECIPE, CREATE_RECIPE_SCHEMA, "sensor_coordinator", _create_recipe),
    (SERVICE_PLAN_MEAL, PLAN_MEAL_SCHEMA, "sensor_coordinator", _plan_meal),
    (
        SERVICE_ADD_RECIPE_TO_GROCERY_LIST,
        ADD_RECIPE_TO_GROCERY_LIST_SCHEMA,
        "lists_coordinator",
        _add_recipe_to_grocery,
    ),
    (SERVICE_UPDATE_RECIPE, UPDATE_RECIPE_SCHEMA, "sensor_coordinator", _update_recipe),
    (SERVICE_DELETE_RECIPE, DELETE_RECIPE_SCHEMA, "sensor_coordinator", _delete_recipe),
    (SERVICE_DELETE_MEAL, DELETE_MEAL_SCHEMA, "sensor_coordinator", _delete_meal),
)

# Write services that also return the created document's ID when asked.
_RESPONSE_WRITES = frozenset({SERVICE_CREATE_RECIPE, SERVICE_PLAN_MEAL})

# Read-only services: (name, schema, action), each returning a response.
_READ_SERVICES: tuple[tuple[str, vol.Schema, ServiceAction], ...] = (
    (SERVICE_GET_MEAL_CATEGORIES, GET_MEAL_CATEGORIES_SCHEMA, _get_meal_categories),
    (SERVICE_GET_RECIPES, GET_RECIPES_SCHEMA, _get_recipes),
    (SERVICE_GET_MEALS, GET_MEALS_SCHEMA, _get_meals),
)

_ALL_SERVICES = (
    SERVICE_UPLOAD_MEDIA,
    SERVICE_GET_EVENTS,
    SERVICE_GET_REWARDS,
    *(name for name, *_ in _WRITE_SERVICES),
    *(name for name, *_ in _READ_SERVICES),
)


async def _async_authorize_frame_write(
    hass: HomeAssistant, call: ServiceCall, frame_id: str
) -> None:
    """Require control of the selected frame's aggregate calendar.

    HA's generic service dispatch preserves user context but does not enforce
    entity permissions for domain services. Context-free trusted automations
    retain their existing behavior. Media upload additionally needs an admin.
    """
    if not call.context.user_id:
        return
    user = await hass.auth.async_get_user(call.context.user_id)
    if user is None:
        raise UnknownUser(context=call.context)
    if not user.is_active:
        raise Unauthorized(context=call.context)
    if call.service == SERVICE_UPLOAD_MEDIA:
        if not user.is_admin:
            raise Unauthorized(context=call.context)
        return
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "calendar", DOMAIN, f"skylight_{frame_id}_calendar"
    )
    if entity_id is None or not user.permissions.check_entity(entity_id, POLICY_CONTROL):
        raise Unauthorized(context=call.context)


def _make_write_handler(
    hass: HomeAssistant, coordinator_key: str, action: ServiceAction
):
    """Wrap a service action with entry resolution, error mapping and a refresh."""

    async def _handler(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        result = None
        try:
            result = await action(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action=f"calling skylight.{call.service}",
                api_message=f"Skylight rejected {DOMAIN}.{call.service}: {err}",
            )
        coordinator = entry_data.get(coordinator_key)
        if coordinator is not None:
            await coordinator.async_request_refresh()
        return result if call.return_response else None

    return _handler


def _make_read_handler(hass: HomeAssistant, action: ServiceAction):
    """Wrap a read-only action with entry resolution and error mapping."""

    async def _handler(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await action(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action=f"calling skylight.{call.service}",
                api_message=f"Skylight rejected {DOMAIN}.{call.service}: {err}",
            )

    return _handler


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain-level services once. Idempotent."""
    if hass.services.has_service(DOMAIN, SERVICE_UPLOAD_MEDIA):
        return

    async def _handle_upload_media(call: ServiceCall) -> None:
        file_path = call.data["file_path"]
        caption = call.data.get("caption", "") or ""

        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        api: SkylightAPI = entry_data["api"]
        frame_id: str = entry_data["frame_id"]

        # Validate + read the file. Path check is defensive — HA doesn't restrict
        # local paths but we surface an actionable error early.
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise HomeAssistantError(f"File not found: {path}")

        # Enforce allowlist_external_dirs so users can't sneak arbitrary reads.
        if not hass.config.is_allowed_path(str(path)):
            raise HomeAssistantError(
                f"{path} is not under an allowlist_external_dirs entry. "
                "Add its parent to `homeassistant.allowlist_external_dirs` in "
                "configuration.yaml, or drop the file into /config."
            )

        ext = path.suffix.lstrip(".").lower() or "jpg"
        if ext not in _ALLOWED_EXTS:
            raise HomeAssistantError(
                f"Extension .{ext} not supported. Allowed: "
                + ", ".join(sorted(_ALLOWED_EXTS))
            )
        content_type = mimetypes.guess_type(str(path))[0] or f"image/{ext}"

        # Read off the event loop.
        file_data = await hass.async_add_executor_job(path.read_bytes)

        _LOGGER.info(
            "Skylight upload_media: uploading %s (%d bytes, %s) to frame %s",
            path.name, len(file_data), content_type, frame_id,
        )
        try:
            result = await api.upload_media(
                frame_ids=[frame_id],
                file_data=file_data,
                ext=ext,
                content_type=content_type,
                caption=caption,
            )
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="uploading media",
                api_message=f"Skylight upload failed: {err}",
            )

        msg_ids = (result or {}).get("data", {}).get("message_ids", [])
        _LOGGER.info(
            "Skylight upload_media: success, message_ids=%s (frame %s)",
            msg_ids, frame_id,
        )

        # Kick the photos coordinator to refresh quickly so image.<frame>_latest_photo
        # updates within seconds instead of waiting for the next scheduled poll.
        photos_coord: SkylightPhotosCoordinator | None = entry_data.get(
            "photos_coordinator"
        )
        if photos_coord is not None:
            await photos_coord.async_request_refresh()

    hass.services.async_register(
        DOMAIN, SERVICE_UPLOAD_MEDIA, _handle_upload_media, schema=UPLOAD_MEDIA_SCHEMA
    )

    for name, schema, coordinator_key, action in _WRITE_SERVICES:
        hass.services.async_register(
            DOMAIN,
            name,
            _make_write_handler(hass, coordinator_key, action),
            schema=schema,
            supports_response=(
                SupportsResponse.OPTIONAL
                if name in _RESPONSE_WRITES
                else SupportsResponse.NONE
            ),
        )

    for name, schema, action in _READ_SERVICES:
        hass.services.async_register(
            DOMAIN,
            name,
            _make_read_handler(hass, action),
            schema=schema,
            supports_response=SupportsResponse.ONLY,
        )

    async def _handle_get_events(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_events(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching events",
                api_message=f"Skylight rejected {DOMAIN}.get_events: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_EVENTS, _handle_get_events,
        schema=GET_EVENTS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )

    async def _handle_get_rewards(call: ServiceCall) -> ServiceResponse:
        entry_data = _resolve_entry(hass, call.data.get("frame_id"))
        await _async_authorize_frame_write(hass, call, entry_data["frame_id"])
        try:
            return await _get_rewards(entry_data["api"], entry_data["frame_id"], call.data)
        except (SkylightAPIError, SkylightAuthError) as err:
            raise_write_error(
                err,
                auth_action="fetching rewards",
                api_message=f"Skylight rejected {DOMAIN}.get_rewards: {err}",
            )

    hass.services.async_register(
        DOMAIN, SERVICE_GET_REWARDS, _handle_get_rewards,
        schema=GET_REWARDS_SCHEMA, supports_response=SupportsResponse.ONLY,
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        # Remove the shared services when the last entry unloads.
        if not hass.data.get(DOMAIN):
            for name in _ALL_SERVICES:
                if hass.services.has_service(DOMAIN, name):
                    hass.services.async_remove(DOMAIN, name)
    return unload_ok
