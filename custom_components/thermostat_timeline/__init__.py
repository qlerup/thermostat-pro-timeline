from __future__ import annotations

import asyncio
import logging
import os
import time
import traceback

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from homeassistant.core import HomeAssistant, ServiceCall, callback  # type: ignore[reportMissingImports]
from homeassistant.config_entries import ConfigEntry  # type: ignore[reportMissingImports]
from homeassistant.helpers import config_validation as cv  # type: ignore[reportMissingImports]
from homeassistant.helpers.storage import Store  # type: ignore[reportMissingImports]
from homeassistant.helpers.dispatcher import async_dispatcher_send, async_dispatcher_connect  # type: ignore[reportMissingImports]
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
    async_call_later,
) # type: ignore[reportMissingImports]
from homeassistant.util import dt as dt_util  # type: ignore[reportMissingImports]
from datetime import datetime, timedelta
from homeassistant.components.http import HomeAssistantView  # type: ignore[reportMissingImports]
from homeassistant.const import UnitOfTemperature  # type: ignore[reportMissingImports]
from typing import Any, Optional

from .const import DOMAIN, STORAGE_KEY, STORAGE_VERSION, SIGNAL_UPDATED, BACKUP_STORAGE_KEY

from .seasonal_sources import SeasonalSources
from .thermal import ThermalControl
from .room_air import RoomAir, adjustment

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)

def _norm_instance_id(raw: Any) -> str:
    """Normalize an instance id used to namespace schedules/settings.

    Must be stable, JSON-safe and reasonably human editable.
    """
    try:
        s = str(raw or "").strip()
    except Exception:
        s = ""
    if not s:
        return "default"
    # Keep a conservative charset to avoid surprises in storage keys and URLs.
    out = []
    for ch in s:
        if ch.isalnum() or ch in ("_", "-", "."):
            out.append(ch)
        else:
            out.append("_")
    s2 = "".join(out)
    s2 = s2[:64]
    return s2 or "default"


def _ensure_instances_loaded(hass: HomeAssistant) -> None:
    """Ensure hass.data[DOMAIN] has instances + active_instance_id.

    This is defensive in case older installs call services before async_setup_entry finished.
    """
    try:
        data = hass.data.setdefault(DOMAIN, {})
        if not isinstance(data.get("instances"), dict):
            data["instances"] = {"default": {"schedules": {}, "weekdays": {}, "profiles": {}, "settings": {}, "colors": {}}}
        if not isinstance(data.get("active_instance_id"), str):
            data["active_instance_id"] = "default"
    except Exception:
        pass


def _c_to_f(c: float) -> float:
    return (float(c) * 9.0 / 5.0) + 32.0


def _f_to_c(f: float) -> float:
    return (float(f) - 32.0) * 5.0 / 9.0


def _dbg_write_sync(path: str, msg: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(msg + "\n")


def _dbg(msg: str) -> None:
    """Write lightweight debug info to local debug.log without blocking the event loop."""
    try:
        base = os.path.dirname(__file__)
        path = os.path.join(base, "debug.log")

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _dbg_write_sync(path, msg)
            return

        # Fire-and-forget file write in a worker thread.
        loop.create_task(asyncio.to_thread(_dbg_write_sync, path, msg))
    except Exception:
        # Debug logging must never interfere with the integration.
        pass


def build_state_payload(hass: HomeAssistant, versions_only: bool = False, instance_id: str | None = None) -> dict[str, Any]:
    """Build a JSON-serializable snapshot of the current timeline state."""
    if not hass or DOMAIN not in hass.data:
        # Return safe defaults if integration not yet loaded
        _dbg("build_state_payload: hass or DOMAIN missing, returning defaults")
        return {
            "version": 1,
            "settings_version": 1,
            "colors_version": 1,
            "weekday_version": 1,
            "profile_version": 1,
            "backup_version": 1,
        } if versions_only else {
            "version": 1,
            "settings_version": 1,
            "colors_version": 1,
            "weekday_version": 1,
            "profile_version": 1,
            "backup_version": 1,
            "schedules": {},
            "weekdays": {},
            "profiles": {},
            "settings": {},
            "colors": {},
            "backup": {"slots": [], "slot_index": 0, "schedules": {}, "settings": {}, "weekdays": {}, "profiles": {}, "version": 1, "last_backup_ts": None, "partial_flags": None},
        }
    data = hass.data[DOMAIN]
    _ensure_instances_loaded(hass)
    instances = data.get("instances") if isinstance(data.get("instances"), dict) else {}
    active_iid = _norm_instance_id(data.get("active_instance_id") or "default")
    if active_iid not in instances and instances:
        # Pick first available instance if active id is missing.
        try:
            active_iid = sorted(instances.keys())[0]
        except Exception:
            active_iid = "default"
    req_iid = _norm_instance_id(instance_id) if instance_id else active_iid
    if req_iid not in instances and instances:
        req_iid = active_iid
    inst = instances.get(req_iid, {}) if isinstance(instances.get(req_iid), dict) else {}
    payload: dict[str, Any] = {
        "version": int(data.get("version", 1)),
        "settings_version": int(data.get("settings_version", data.get("version", 1))),
        "colors_version": int(data.get("colors_version", data.get("version", 1))),
        "weekday_version": int(data.get("weekday_version", data.get("version", 1))),
        "profile_version": int(data.get("profile_version", data.get("version", 1))),
        "backup_version": int(data.get("backup_version", 1)),
        "active_instance_id": active_iid,
        "instance_id": req_iid,
        "instances": sorted(list(instances.keys())) if isinstance(instances, dict) else ["default"],
    }
    if versions_only:
        return payload
    payload.update({
        "air_status": data["room_air"].status.get(req_iid, {}) if data.get("room_air") else {},
        "thermal_status": data["thermal"].status.get(req_iid, {}) if data.get("thermal") else {},
        # Return data for the requested instance (or the active instance when not specified).
        "schedules": inst.get("schedules", {}) if isinstance(inst, dict) else data.get("schedules", {}),
        "weekdays": inst.get("weekdays", {}) if isinstance(inst, dict) else data.get("weekday_schedules", {}),
        "profiles": inst.get("profiles", {}) if isinstance(inst, dict) else data.get("profile_schedules", {}),
        "settings": inst.get("settings", {}) if isinstance(inst, dict) else data.get("settings", {}),
        "colors": inst.get("colors", {}) if isinstance(inst, dict) else data.get("colors", {}),
        "backup": {
            "slots": data.get("backup_slots", []),
            "slot_index": data.get("backup_slot_index", 0),
            "schedules": data.get("backup_schedules", {}),
            "settings": data.get("backup_settings", {}),
            "weekdays": data.get("backup_weekdays", {}),
            "profiles": data.get("backup_profiles", {}),
            "version": data.get("backup_version", 1),
            "last_backup_ts": data.get("backup_last_ts"),
            "partial_flags": data.get("backup_partial_flags"),
        },
    })
    return payload


class ThermostatTimelineStateView(HomeAssistantView):
    url = "/api/thermostat_timeline/state"
    name = "api:thermostat_timeline_state"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        self.hass = hass

    async def get(self, request):
        try:
            _dbg("API /state requested")
            iid = None
            try:
                iid = request.query.get("instance_id")
            except Exception:
                iid = None
            if "air_status" in request.query:
                data = self.hass.data.get(DOMAIN, {})
                air = data.get("room_air")
                instance = _norm_instance_id(iid) if iid else data.get("active_instance_id") or "default"
                return self.json(air.snapshot(instance, request.query.get("room")) if air else {})
            payload = build_state_payload(self.hass, versions_only=False, instance_id=iid)
            room = request.query.get("thermal_room")
            thermal = self.hass.data.get(DOMAIN, {}).get("thermal")
            if room and thermal:
                payload["thermal_history"] = thermal.room_data(payload["instance_id"], room)
            _LOGGER.debug("API /state requested, version=%s", payload.get("version"))
            _dbg(f"API /state returning version={payload.get('version')}")
            return self.json(payload)
        except Exception as e:
            _LOGGER.error("API /state failed: %s", e, exc_info=True)
            _dbg("API /state failed: " + str(e) + "\n" + traceback.format_exc())
            return self.json({"error": str(e)}, status_code=500)


class ThermostatTimelineVersionView(HomeAssistantView):
    url = "/api/thermostat_timeline/version"
    name = "api:thermostat_timeline_version"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        self.hass = hass

    async def get(self, request):
        try:
            _dbg("API /version requested")
            payload = build_state_payload(self.hass, versions_only=True)
            _LOGGER.debug("API /version requested, returning: %s", payload)
            _dbg(f"API /version returning: {payload}")
            return self.json(payload)
        except Exception as e:
            _LOGGER.error("API /version failed: %s", e, exc_info=True)
            _dbg("API /version failed: " + str(e) + "\n" + traceback.format_exc())
            return self.json({"error": str(e)}, status_code=500)

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    # YAML fallback: hvis brugeren har 'thermostat_timeline:' i configuration.yaml
    if DOMAIN in config:
        # Opret/indlæs config entry via IMPORT
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "import"}, data={}
            )
        )
    return True

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}.json")
    data = await store.async_load() or {}
    backup_store = Store(hass, STORAGE_VERSION, f"{BACKUP_STORAGE_KEY}.json")
    backup_data = await backup_store.async_load() or {}

    _dbg("async_setup_entry: loaded data version=" + str(data.get("version")))

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN]["store"] = store

    # Ensure Lovelace card JS is available and resource is registered (best-effort)
    try:
        from .frontend import ensure_frontend
        await ensure_frontend(hass, entry)
    except Exception:
        _LOGGER.debug("%s: ensure_frontend failed", DOMAIN, exc_info=True)

    # --- Multi-instance store support (backwards compatible) ---
    instances: dict[str, Any] = {}
    active_iid = _norm_instance_id(data.get("active_instance_id") or data.get("active_instance") or "default")
    raw_instances = data.get("instances")
    if isinstance(raw_instances, dict):
        for k, v in raw_instances.items():
            if not isinstance(v, dict):
                continue
            iid = _norm_instance_id(k)
            instances[iid] = {
                "schedules": v.get("schedules", {}) if isinstance(v.get("schedules"), dict) else {},
                "weekdays": v.get("weekdays", {}) if isinstance(v.get("weekdays"), dict) else {},
                "profiles": v.get("profiles", {}) if isinstance(v.get("profiles"), dict) else {},
                "settings": v.get("settings", {}) if isinstance(v.get("settings"), dict) else {},
                "colors": v.get("colors", {}) if isinstance(v.get("colors"), dict) else {},
            }
    if not instances:
        # Legacy flat format: migrate into default instance.
        instances = {
            "default": {
                "schedules": data.get("schedules", {}) if isinstance(data.get("schedules"), dict) else {},
                "weekdays": data.get("weekdays", {}) if isinstance(data.get("weekdays"), dict) else {},
                "profiles": data.get("profiles", {}) if isinstance(data.get("profiles"), dict) else {},
                "settings": data.get("settings", {}) if isinstance(data.get("settings"), dict) else {},
                "colors": data.get("colors", {}) if isinstance(data.get("colors"), dict) else {},
            }
        }
        active_iid = "default"
    if active_iid not in instances:
        try:
            active_iid = sorted(instances.keys())[0]
        except Exception:
            active_iid = "default"

    hass.data[DOMAIN]["instances"] = instances
    hass.data[DOMAIN]["active_instance_id"] = active_iid

    # Keep legacy top-level keys pointing at the active instance for minimal change elsewhere.
    active_store = instances.get(active_iid, {}) if isinstance(instances.get(active_iid), dict) else {}
    hass.data[DOMAIN]["schedules"] = active_store.get("schedules", {})
    hass.data[DOMAIN]["weekday_schedules"] = active_store.get("weekdays", {}) or {}
    hass.data[DOMAIN]["profile_schedules"] = active_store.get("profiles", {}) or {}
    hass.data[DOMAIN]["settings"] = active_store.get("settings", {})
    hass.data[DOMAIN]["colors"] = active_store.get("colors", {}) or {}
    hass.data[DOMAIN]["version"] = int(data.get("version", 1))
    # Track a separate version for settings-only changes (for the new settings sensor)
    hass.data[DOMAIN]["settings_version"] = int(data.get("settings_version", data.get("version", 1)))
    # Track a separate version for colors-only changes
    hass.data[DOMAIN]["colors_version"] = int(data.get("colors_version", data.get("version", 1)))
    # Track a separate version for weekday-only changes
    hass.data[DOMAIN]["weekday_version"] = int(data.get("weekday_version", data.get("version", 1)))
    # Track a separate version for profiles-only changes
    hass.data[DOMAIN]["profile_version"] = int(data.get("profile_version", data.get("version", 1)))
    # Backup payloads
    hass.data[DOMAIN]["backup_schedules"] = backup_data.get("schedules", {})
    hass.data[DOMAIN]["backup_settings"] = backup_data.get("settings", {})
    hass.data[DOMAIN]["backup_weekdays"] = backup_data.get("weekdays", {}) or {}
    hass.data[DOMAIN]["backup_profiles"] = backup_data.get("profiles", {}) or {}
    hass.data[DOMAIN]["backup_version"] = int(backup_data.get("version", 1))
    hass.data[DOMAIN]["backup_last_ts"] = backup_data.get("last_backup_ts")
    # Track whether the backup is partial and which sections it includes
    hass.data[DOMAIN]["backup_partial_flags"] = backup_data.get("partial_flags")
    slots = backup_data.get("slots", [])
    if not isinstance(slots, list):
        slots = []
    # Normalize: only dict entries or None
    norm_slots = []
    for slot in slots:
        if isinstance(slot, dict):
            norm_slots.append(slot)
        else:
            norm_slots.append(None)
    hass.data[DOMAIN]["backup_slots"] = norm_slots
    hass.data[DOMAIN]["backup_slot_index"] = len([s for s in norm_slots if s])

    _dbg("async_setup_entry: setup complete, version=" + str(hass.data[DOMAIN]["version"]))

    async def _save_and_broadcast():
        # Broadcast first so UI updates immediately
        async_dispatcher_send(hass, SIGNAL_UPDATED)
        try:
            _ensure_instances_loaded(hass)
            instances = hass.data[DOMAIN].get("instances", {})
            active_iid = _norm_instance_id(hass.data[DOMAIN].get("active_instance_id") or "default")
            active_store = instances.get(active_iid, {}) if isinstance(instances, dict) else {}
            await store.async_save({
                # New multi-instance store
                "instances": instances,
                "active_instance_id": active_iid,
                # Legacy top-level mirror (active instance)
                "schedules": active_store.get("schedules", hass.data[DOMAIN].get("schedules", {})),
                "weekdays": active_store.get("weekdays", hass.data[DOMAIN].get("weekday_schedules", {})),
                "profiles": active_store.get("profiles", hass.data[DOMAIN].get("profile_schedules", {})),
                "settings": active_store.get("settings", hass.data[DOMAIN].get("settings", {})),
                "colors": active_store.get("colors", hass.data[DOMAIN].get("colors", {})),
                "version": hass.data[DOMAIN]["version"],
                "settings_version": hass.data[DOMAIN].get("settings_version", hass.data[DOMAIN]["version"]),
                "colors_version": hass.data[DOMAIN].get("colors_version", hass.data[DOMAIN]["version"]),
                "weekday_version": hass.data[DOMAIN].get("weekday_version", hass.data[DOMAIN]["version"]),
                "profile_version": hass.data[DOMAIN].get("profile_version", hass.data[DOMAIN]["version"]),
            })
        except Exception:
            # Storage failure shouldn't block UI update
            _LOGGER.warning("%s: failed to save store after broadcast", DOMAIN)

    async def _save_backup():
        # Broadcast so backup sensor updates
        async_dispatcher_send(hass, SIGNAL_UPDATED)
        try:
            await backup_store.async_save({
                "schedules": hass.data[DOMAIN].get("backup_schedules", {}),
                "settings": hass.data[DOMAIN].get("backup_settings", {}),
                "weekdays": hass.data[DOMAIN].get("backup_weekdays", {}),
                "profiles": hass.data[DOMAIN].get("backup_profiles", {}),
                "version": hass.data[DOMAIN].get("backup_version", 1),
                "last_backup_ts": hass.data[DOMAIN].get("backup_last_ts"),
                "partial_flags": hass.data[DOMAIN].get("backup_partial_flags"),
                "slots": hass.data[DOMAIN].get("backup_slots", []),
                "slot_index": hass.data[DOMAIN].get("backup_slot_index", 0),
            })
        except Exception:
            _LOGGER.warning("%s: failed to save backup store", DOMAIN)

    def _latest_backup_ts(slots: list) -> str | None:
        """Find newest backup timestamp across slots (iso string)."""
        newest = None
        try:
            for slot in (slots or []):
                if not isinstance(slot, dict):
                    continue
                ts = slot.get("ts") or slot.get("created_at") or slot.get("created")
                if not ts:
                    continue
                try:
                    dt = dt_util.parse_datetime(ts)
                except Exception:
                    dt = None
                if dt:
                    if not newest or dt > newest[0]:
                        newest = (dt, ts)
                else:
                    # Fallback: keep first seen string when parse fails
                    if not newest:
                        newest = (None, ts)
        except Exception:
            return None
        return newest[1] if newest else None

    async def set_store(call: ServiceCall):
        await update_store(call.data)

    async def update_store(data):
        force = bool(data.get("force"))
        _ensure_instances_loaded(hass)
        instances = hass.data[DOMAIN].setdefault("instances", {})
        iid_in_call = "instance_id" in data
        iid = _norm_instance_id(data.get("instance_id")) if iid_in_call else _norm_instance_id(
            hass.data[DOMAIN].get("active_instance_id") or "default"
        )

        # DEBUG temporaire : vérifier ce que le frontend envoie réellement
        try:
            dbg_settings = data.get("settings") or {}
            dbg_apply = dbg_settings.get("apply_enabled") or {}

            dbg_schedules = data.get("schedules") or {}

            def _temps(eid):
                row = dbg_schedules.get(eid) or {}
                blocks = row.get("blocks") or []
                return [
                    {
                        "start": b.get("startMin"),
                        "end": b.get("endMin"),
                        "temp": b.get("temp"),
                    }
                    for b in blocks
                    if isinstance(b, dict)
                ]

        except Exception as err:
            _LOGGER.warning("ThermostatTimeline set_store DEBUG failed: %s", err)

        inst = instances.get(iid)
        if not isinstance(inst, dict):
            inst = {"schedules": {}, "weekdays": {}, "profiles": {}, "settings": {}, "colors": {}}
            instances[iid] = inst

        cur_sched = inst.get("schedules", {}) if isinstance(inst.get("schedules"), dict) else {}
        try:
            dbg_sched = data.get("schedules")

        except Exception as err:
            _LOGGER.warning(
                "ThermostatTimeline set_store DEBUG schedules failed: %s",
                err,
            )
        cur_set = inst.get("settings", {}) if isinstance(inst.get("settings"), dict) else {}
        cur_colors = inst.get("colors", {}) if isinstance(inst.get("colors"), dict) else {}
        cur_week = inst.get("weekdays", {}) if isinstance(inst.get("weekdays"), dict) else {}
        cur_prof = inst.get("profiles", {}) if isinstance(inst.get("profiles"), dict) else {}

        # DEBUG temporaire : suivre précisément "merges" pour traquer le bug
        # "Florence revient sous Cuisine après un Ctrl+F5". On loggue à la fois
        # ce que le frontend vient d'envoyer et ce qui était déjà stocké, pour
        # voir si la clé "merges" est bien présente/vide dans la requête reçue,
        # ou si elle est absente (ce qui laisserait l'ancien merges inchangé).
        try:
            settings_in_call = ("settings" in data)
            dbg_settings2 = data.get("settings") or {}
            merges_key_present = isinstance(dbg_settings2, dict) and ("merges" in dbg_settings2)

        except Exception as err:
            _LOGGER.warning("ThermostatTimeline set_store DEBUG merges failed: %s", err)

        changed = False
        sched_changed = False
        settings_changed = False
        colors_changed = False
        weekday_changed = False
        profile_changed = False

        prev_active = _norm_instance_id(hass.data[DOMAIN].get("active_instance_id") or "default")
        activate = False
        if "activate" in data:
            activate = bool(data.get("activate"))
        elif iid_in_call:
            # New clients that pass instance_id will default to activating that instance.
            activate = True

        if "schedules" in data:
            schedules = data.get("schedules")
            if not isinstance(schedules, dict):
                _LOGGER.warning("%s.set_store: schedules must be an object when provided", DOMAIN)
                return
            if force or schedules != cur_sched:
                inst["schedules"] = schedules
                sched_changed = True
                changed = True
            if "weekdays" not in data:
                try:
                    new_week = {}
                    for eid, row in (schedules.items() if isinstance(schedules, dict) else []):
                        if not isinstance(row, dict):
                            continue
                        wk = {}
                        if "weekly" in row:
                            wk["weekly"] = row["weekly"]
                        if "weekly_modes" in row:
                            wk["weekly_modes"] = row["weekly_modes"]
                        if wk:
                            new_week[eid] = wk
                    if force or new_week != cur_week:
                        inst["weekdays"] = new_week
                        weekday_changed = True
                        changed = True
                except Exception:
                    pass
            if "profiles" not in data:
                try:
                    new_prof = {}
                    for eid, row in (schedules.items() if isinstance(schedules, dict) else []):
                        if not isinstance(row, dict):
                            continue
                        pr = {}
                        if "profiles" in row:
                            pr["profiles"] = row["profiles"]
                        if "activeProfile" in row:
                            pr["activeProfile"] = row["activeProfile"]
                        if pr:
                            new_prof[eid] = pr
                    if force or new_prof != cur_prof:
                        inst["profiles"] = new_prof
                        profile_changed = True
                        changed = True
                except Exception:
                    pass

        settings = data.get("settings")
        profile_edit = data.get("room_air_profile")
        if isinstance(profile_edit, dict):
            room, profile = profile_edit.get("room"), profile_edit.get("profile")
            rules = dict(cur_set.get("air_rooms") or {})
            rule = rules.get(room) or {}
            if rule.get("presence") and profile in ("automatic", "comfort", "eco", "night", "schedule"):
                if profile != "automatic" or rule.get("sensor"):
                    rules[room] = {**rule, "profile": profile}
                    settings = {**(settings or {}), "air_rooms": rules}
        if settings is not None:
            if isinstance(settings, dict):
                merged_settings = dict(cur_set)
                merged_settings.update(settings)
                try:
                    sw = merged_settings.get("boiler_switch")
                    if isinstance(sw, str) and sw:
                        dom = sw.split(".")[0]
                        if dom in ("switch", "input_boolean"):
                            merged_settings["boiler_switch_domain"] = dom
                except Exception:
                    pass
                if force or merged_settings != cur_set:
                    inst["settings"] = merged_settings
                    settings_changed = True
                    changed = True
                c_ranges = merged_settings.get("color_ranges")
                c_global = merged_settings.get("color_global")
                if c_ranges is not None or c_global is not None:
                    inst["colors"] = {
                        "color_ranges": c_ranges if c_ranges is not None else cur_colors.get("color_ranges", {}),
                        "color_global": c_global if c_global is not None else cur_colors.get("color_global", False),
                    }
                    changed = True
                    settings_changed = True
                    colors_changed = True

        if "colors" in data:
            colors = data.get("colors")
            if isinstance(colors, dict):
                if force or colors != cur_colors:
                    inst["colors"] = colors
                    colors_changed = True
                    changed = True

        if "weekdays" in data:
            weekdays = data.get("weekdays")
            if isinstance(weekdays, dict):
                if force or weekdays != cur_week:
                    inst["weekdays"] = weekdays
                    weekday_changed = True
                    changed = True
                try:
                    for eid, wk in (weekdays.items() if isinstance(weekdays, dict) else []):
                        if not isinstance(wk, dict):
                            continue
                        row = dict(inst.get("schedules", {}).get(eid, {}))
                        if "weekly" in wk:
                            row["weekly"] = wk["weekly"]
                        if "weekly_modes" in wk:
                            row["weekly_modes"] = wk["weekly_modes"]
                        inst.setdefault("schedules", {})[eid] = row
                        sched_changed = True
                except Exception:
                    pass

        if "profiles" in data:
            profiles = data.get("profiles")
            if isinstance(profiles, dict):
                if force or profiles != cur_prof:
                    inst["profiles"] = profiles
                    profile_changed = True
                    changed = True
                try:
                    for eid, pdata in (profiles.items() if isinstance(profiles, dict) else []):
                        if not isinstance(pdata, dict):
                            continue
                        row = dict(inst.get("schedules", {}).get(eid, {}))
                        if "profiles" in pdata:
                            row["profiles"] = pdata["profiles"]
                        if "activeProfile" in pdata:
                            row["activeProfile"] = pdata["activeProfile"]
                        inst.setdefault("schedules", {})[eid] = row
                        sched_changed = True
                except Exception:
                    pass

        # Allow activation-only switches (no payload changes).
        if not changed and not force and not (activate and prev_active != iid):
            return

        # Handle activation and keep legacy pointers synced.
        if activate:
            hass.data[DOMAIN]["active_instance_id"] = iid

        if activate or _norm_instance_id(hass.data[DOMAIN].get("active_instance_id") or "default") == iid:
            hass.data[DOMAIN]["schedules"] = inst.get("schedules", {})
            hass.data[DOMAIN]["weekday_schedules"] = inst.get("weekdays", {})
            hass.data[DOMAIN]["profile_schedules"] = inst.get("profiles", {})
            hass.data[DOMAIN]["settings"] = inst.get("settings", {})
            hass.data[DOMAIN]["colors"] = inst.get("colors", {})

        if sched_changed:
            hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        if settings_changed:
            hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", hass.data[DOMAIN].get("version", 1))) + 1
            if not sched_changed:
                hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        if colors_changed:
            hass.data[DOMAIN]["colors_version"] = int(hass.data[DOMAIN].get("colors_version", hass.data[DOMAIN].get("version", 1))) + 1
            if not sched_changed:
                hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        if weekday_changed:
            hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", hass.data[DOMAIN].get("version", 1))) + 1
            if not sched_changed:
                hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        if profile_changed:
            hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", hass.data[DOMAIN].get("version", 1))) + 1
            if not sched_changed:
                hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        if force and not sched_changed and not settings_changed:
            hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
            hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", hass.data[DOMAIN]["version"])) + 1
            hass.data[DOMAIN]["colors_version"] = int(hass.data[DOMAIN].get("colors_version", hass.data[DOMAIN]["version"])) + 1
            hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", hass.data[DOMAIN]["version"])) + 1
            hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", hass.data[DOMAIN]["version"])) + 1

        # Switching active instance should also trigger a refresh.
        if activate and prev_active != iid:
            hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        _LOGGER.info("set_store: version=%s, sched_changed=%s, settings_changed=%s",
                     hass.data[DOMAIN]["version"], sched_changed, settings_changed)
        await _save_and_broadcast()

    async def select_instance(call: ServiceCall):
        """Select the active instance id.

        Optional: create the instance if missing, and optionally copy from current active.
        """
        _ensure_instances_loaded(hass)
        instances = hass.data[DOMAIN].setdefault("instances", {})
        target = _norm_instance_id(call.data.get("instance_id"))
        create_if_missing = bool(call.data.get("create_if_missing"))
        copy_from_active = bool(call.data.get("copy_from_active"))
        prev_active = _norm_instance_id(hass.data[DOMAIN].get("active_instance_id") or "default")

        if target not in instances:
            if not create_if_missing:
                _LOGGER.warning("%s.select_instance: instance_id '%s' does not exist", DOMAIN, target)
                return
            base = {}
            if copy_from_active and prev_active in instances and isinstance(instances.get(prev_active), dict):
                base = instances.get(prev_active) or {}
            instances[target] = {
                "schedules": (base.get("schedules") or {}) if isinstance(base, dict) else {},
                "weekdays": (base.get("weekdays") or {}) if isinstance(base, dict) else {},
                "profiles": (base.get("profiles") or {}) if isinstance(base, dict) else {},
                "settings": (base.get("settings") or {}) if isinstance(base, dict) else {},
                "colors": (base.get("colors") or {}) if isinstance(base, dict) else {},
            }

        hass.data[DOMAIN]["active_instance_id"] = target
        inst = instances.get(target, {}) if isinstance(instances.get(target), dict) else {}
        hass.data[DOMAIN]["schedules"] = inst.get("schedules", {})
        hass.data[DOMAIN]["weekday_schedules"] = inst.get("weekdays", {})
        hass.data[DOMAIN]["profile_schedules"] = inst.get("profiles", {})
        hass.data[DOMAIN]["settings"] = inst.get("settings", {})
        hass.data[DOMAIN]["colors"] = inst.get("colors", {})

        if prev_active != target:
            hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 0)) + 1
        await _save_and_broadcast()

    async def rename_instance(call: ServiceCall):
        """Rename an instance id (move data)."""
        _ensure_instances_loaded(hass)
        instances = hass.data[DOMAIN].setdefault("instances", {})
        old_id = _norm_instance_id(call.data.get("old_instance_id") or call.data.get("old_id"))
        new_id = _norm_instance_id(call.data.get("new_instance_id") or call.data.get("new_id"))
        if old_id == new_id:
            return
        if old_id not in instances:
            _LOGGER.warning("%s.rename_instance: old instance '%s' not found", DOMAIN, old_id)
            return
        if new_id in instances:
            _LOGGER.warning("%s.rename_instance: new instance '%s' already exists", DOMAIN, new_id)
            return
        instances[new_id] = instances.pop(old_id)
        if _norm_instance_id(hass.data[DOMAIN].get("active_instance_id") or "default") == old_id:
            hass.data[DOMAIN]["active_instance_id"] = new_id
            inst = instances.get(new_id, {}) if isinstance(instances.get(new_id), dict) else {}
            hass.data[DOMAIN]["schedules"] = inst.get("schedules", {})
            hass.data[DOMAIN]["weekday_schedules"] = inst.get("weekdays", {})
            hass.data[DOMAIN]["profile_schedules"] = inst.get("profiles", {})
            hass.data[DOMAIN]["settings"] = inst.get("settings", {})
            hass.data[DOMAIN]["colors"] = inst.get("colors", {})
        hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 0)) + 1
        await _save_and_broadcast()

    async def clear_store(call: ServiceCall):
        # Explicit clear: wipe ALL instances + active and bump versions.
        hass.data[DOMAIN]["instances"] = {"default": {"schedules": {}, "weekdays": {}, "profiles": {}, "settings": {}, "colors": {}}}
        hass.data[DOMAIN]["active_instance_id"] = "default"
        hass.data[DOMAIN]["schedules"] = {}
        hass.data[DOMAIN]["weekday_schedules"] = {}
        hass.data[DOMAIN]["profile_schedules"] = {}
        hass.data[DOMAIN]["settings"] = {}
        hass.data[DOMAIN]["colors"] = {}
        hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 0)) + 1
        hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", hass.data[DOMAIN]["version"])) + 1
        hass.data[DOMAIN]["colors_version"] = int(hass.data[DOMAIN].get("colors_version", hass.data[DOMAIN]["version"])) + 1
        hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", hass.data[DOMAIN]["version"])) + 1
        hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", hass.data[DOMAIN]["version"])) + 1
        await _save_and_broadcast()

    async def factory_reset(call: ServiceCall):
        """Factory reset thermostat_timeline.

        Deletes the underlying .storage JSON files and recreates them empty.
        This is useful when the store has become corrupted or needs a hard reset.
        """
        # 1) Remove persisted files (best-effort)
        try:
            await store.async_remove()
        except Exception:
            pass
        try:
            await backup_store.async_remove()
        except Exception:
            pass

        # 2) Reset runtime state (equivalent to clear_store + clearing backups)
        hass.data[DOMAIN]["instances"] = {"default": {"schedules": {}, "weekdays": {}, "profiles": {}, "settings": {}, "colors": {}}}
        hass.data[DOMAIN]["active_instance_id"] = "default"
        hass.data[DOMAIN]["schedules"] = {}
        hass.data[DOMAIN]["weekday_schedules"] = {}
        hass.data[DOMAIN]["profile_schedules"] = {}
        hass.data[DOMAIN]["settings"] = {}
        hass.data[DOMAIN]["colors"] = {}
        hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 0)) + 1
        hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", hass.data[DOMAIN]["version"])) + 1
        hass.data[DOMAIN]["colors_version"] = int(hass.data[DOMAIN].get("colors_version", hass.data[DOMAIN]["version"])) + 1
        hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", hass.data[DOMAIN]["version"])) + 1
        hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", hass.data[DOMAIN]["version"])) + 1

        # Clear backups too
        hass.data[DOMAIN]["backup_schedules"] = {}
        hass.data[DOMAIN]["backup_settings"] = {}
        hass.data[DOMAIN]["backup_weekdays"] = {}
        hass.data[DOMAIN]["backup_profiles"] = {}
        hass.data[DOMAIN]["backup_partial_flags"] = None
        hass.data[DOMAIN]["backup_slot_index"] = 0
        hass.data[DOMAIN]["backup_last_ts"] = None
        hass.data[DOMAIN]["backup_slots"] = []
        hass.data[DOMAIN]["backup_version"] = int(hass.data[DOMAIN].get("backup_version", 1)) + 1

        # 3) Recreate empty files and broadcast
        await _save_and_broadcast()
        await _save_backup()

    async def backup_now(call: ServiceCall):
        """Create a backup of the current store.

        Supports selective sections via optional booleans:
          - main: base daily schedules (defaultTemp, blocks)
          - weekday: weekday schedules (weekly, weekly_modes)
          - presence: presence schedules (advanced away combos per room)
          - settings: editor/global settings (except color ranges)
          - holiday: holiday schedules per room
          - colors: color ranges and color mode
          - profiles: profile schedules (profiles, activeProfile)
        If no flags are provided, a full backup is made (backwards compatible).
        """
        want_main = bool(call.data.get("main", True))
        want_week = bool(call.data.get("weekday", True))
        want_presence = bool(call.data.get("presence", True))
        want_settings = bool(call.data.get("settings", True))
        want_holiday = bool(call.data.get("holiday", True))
        want_colors = bool(call.data.get("colors", True))
        want_profiles = bool(call.data.get("profiles", True))

        src_sched = hass.data[DOMAIN].get("schedules", {}) or {}
        src_week = hass.data[DOMAIN].get("weekday_schedules", {}) or {}
        src_prof = hass.data[DOMAIN].get("profile_schedules", {}) or {}
        src_set = hass.data[DOMAIN].get("settings", {}) or {}

        out_sched: dict = {}
        if any([want_main, want_week, want_presence, want_holiday, want_profiles]):
            for eid, row in (src_sched.items() if isinstance(src_sched, dict) else []):
                if not isinstance(row, dict):
                    continue
                new_row = {}
                if want_main:
                    if "defaultTemp" in row:
                        new_row["defaultTemp"] = row["defaultTemp"]
                    if "blocks" in row:
                        new_row["blocks"] = row["blocks"]
                if want_profiles:
                    prof_src = src_prof.get(eid, {}) if isinstance(src_prof, dict) else {}
                    if "profiles" in prof_src:
                        new_row["profiles"] = prof_src["profiles"]
                    elif "profiles" in row:
                        new_row["profiles"] = row["profiles"]
                    if "activeProfile" in prof_src:
                        new_row["activeProfile"] = prof_src["activeProfile"]
                    elif "activeProfile" in row:
                        new_row["activeProfile"] = row["activeProfile"]
                if want_week:
                    try:
                        wk_src = src_week.get(eid, {}) if isinstance(src_week, dict) else {}
                    except Exception:
                        wk_src = {}
                    if "weekly" in wk_src:
                        new_row["weekly"] = wk_src["weekly"]
                    elif "weekly" in row:
                        new_row["weekly"] = row["weekly"]
                    if "weekly_modes" in wk_src:
                        new_row["weekly_modes"] = wk_src["weekly_modes"]
                    elif "weekly_modes" in row:
                        new_row["weekly_modes"] = row["weekly_modes"]
                if want_presence and "presence" in row:
                    new_row["presence"] = row["presence"]
                if want_holiday and "holiday" in row:
                    new_row["holiday"] = row["holiday"]
                if new_row:
                    out_sched[eid] = new_row

        out_set: dict = {}
        if want_settings:
            for k, v in (src_set.items() if isinstance(src_set, dict) else []):
                if k in ("color_ranges", "color_global"):
                    continue
                out_set[k] = v
        if want_colors:
            if "color_ranges" in src_set:
                out_set["color_ranges"] = src_set["color_ranges"]
            if "color_global" in src_set:
                out_set["color_global"] = src_set["color_global"]

        legacy_full = (
            "main" not in call.data
            and "weekday" not in call.data
            and "presence" not in call.data
            and "settings" not in call.data
            and "holiday" not in call.data
            and "colors" not in call.data
            and "profiles" not in call.data
        )

        if legacy_full:
            hass.data[DOMAIN]["backup_schedules"] = dict(src_sched)
            hass.data[DOMAIN]["backup_settings"] = dict(src_set)
            hass.data[DOMAIN]["backup_profiles"] = dict(src_prof)
            hass.data[DOMAIN]["backup_weekdays"] = dict(src_week)
            hass.data[DOMAIN]["backup_partial_flags"] = None
        else:
            hass.data[DOMAIN]["backup_schedules"] = out_sched
            hass.data[DOMAIN]["backup_settings"] = out_set
            hass.data[DOMAIN]["backup_profiles"] = {k: v for k, v in (src_prof.items() if isinstance(src_prof, dict) else [])} if want_profiles else {}
            hass.data[DOMAIN]["backup_weekdays"] = {k: v for k, v in (src_week.items() if isinstance(src_week, dict) else [])}
            hass.data[DOMAIN]["backup_partial_flags"] = {
                "main": want_main,
                "weekday": want_week,
                "presence": want_presence,
                "settings": want_settings,
                "holiday": want_holiday,
                "colors": want_colors,
                "profiles": want_profiles,
            }

        # Maintain append-only backup list (unbounded)
        try:
            slots = hass.data[DOMAIN].get("backup_slots", [])
            if not isinstance(slots, list):
                slots = []
            # Colors come from live colors store (matches colors sensor)
            backup_colors = hass.data[DOMAIN].get("colors", {}) or {}
            entry = {
                "ts": dt_util.utcnow().isoformat(),
                "version": hass.data[DOMAIN].get("version", 1),
                "settings_version": hass.data[DOMAIN].get("settings_version", hass.data[DOMAIN].get("version", 1)),
                "weekday_version": hass.data[DOMAIN].get("weekday_version", hass.data[DOMAIN].get("version", 1)),
                "profile_version": hass.data[DOMAIN].get("profile_version", hass.data[DOMAIN].get("version", 1)),
                "colors_version": hass.data[DOMAIN].get("colors_version", hass.data[DOMAIN].get("version", 1)),
                "partial_flags": hass.data[DOMAIN].get("backup_partial_flags"),
                "sections": {
                    "schedules": hass.data[DOMAIN].get("backup_schedules", {}),
                    "settings": hass.data[DOMAIN].get("backup_settings", {}),
                    "weekdays": hass.data[DOMAIN].get("backup_weekdays", {}),
                    "profiles": hass.data[DOMAIN].get("backup_profiles", {}),
                    "colors": backup_colors,
                },
            }
            # Append new entry (skip None placeholders)
            slots = [s for s in slots if s is None or isinstance(s, dict)]
            slots.append(entry)
            hass.data[DOMAIN]["backup_slot_index"] = len(slots)
            hass.data[DOMAIN]["backup_slots"] = slots
        except Exception:
            pass

        hass.data[DOMAIN]["backup_version"] = int(hass.data[DOMAIN].get("backup_version", 1)) + 1
        try:
            hass.data[DOMAIN]["backup_last_ts"] = dt_util.utcnow().isoformat()
        except Exception:
            pass
        await _save_backup()

    async def delete_backup(call: ServiceCall):
        """Delete a specific backup slot or clear all backups when no slot is provided."""
        slots = hass.data[DOMAIN].get("backup_slots", [])
        if not isinstance(slots, list):
            slots = []

        slot_num = call.data.get("slot")
        changed = False

        if slot_num is not None:
            try:
                idx = int(slot_num) - 1
            except Exception:
                idx = -1
            if 0 <= idx < len(slots):
                try:
                    slots.pop(idx)
                except Exception:
                    pass
                else:
                    changed = True
        else:
            # Clear all backup payloads and slots
            hass.data[DOMAIN]["backup_schedules"] = {}
            hass.data[DOMAIN]["backup_settings"] = {}
            hass.data[DOMAIN]["backup_weekdays"] = {}
            hass.data[DOMAIN]["backup_profiles"] = {}
            hass.data[DOMAIN]["backup_partial_flags"] = None
            hass.data[DOMAIN]["backup_slot_index"] = 0
            hass.data[DOMAIN]["backup_last_ts"] = None
            slots = []
            changed = True

        if not changed:
            return

        hass.data[DOMAIN]["backup_slots"] = slots
        hass.data[DOMAIN]["backup_version"] = int(hass.data[DOMAIN].get("backup_version", 1)) + 1
        hass.data[DOMAIN]["backup_slot_index"] = len(slots)
        hass.data[DOMAIN]["backup_last_ts"] = _latest_backup_ts(slots)
        await _save_backup()

    async def import_backup(call: ServiceCall):
        """Import backup slots from a JSON payload and append as new slots.

        Accepted inputs:
        - slots: [ {slot objects} ]
        - data: { schedules, settings, weekdays, profiles, slots?, partial_flags? }
          If 'slots' is provided inside data, those are used. Otherwise a single
          slot is synthesized from schedules/settings/weekdays/profiles.
        """
        try:
            payload = call.data or {}
            slots_in = []
            if isinstance(payload.get("slots"), list):
                slots_in = payload.get("slots")
            elif isinstance(payload.get("data"), dict):
                d = payload.get("data")
                if isinstance(d.get("slots"), list):
                    slots_in = d.get("slots")
                else:
                    # Build a single slot from provided sections
                    sections = {
                        "schedules": d.get("schedules", {}) or {},
                        "settings": d.get("settings", {}) or {},
                        "weekdays": d.get("weekdays", {}) or {},
                        "profiles": d.get("profiles", {}) or {},
                        "colors": (d.get("colors") or {}),
                    }
                    slot = {
                        "ts": dt_util.utcnow().isoformat(),
                        "version": hass.data[DOMAIN].get("version", 1),
                        "settings_version": hass.data[DOMAIN].get("settings_version", 1),
                        "weekday_version": hass.data[DOMAIN].get("weekday_version", 1),
                        "profile_version": hass.data[DOMAIN].get("profile_version", 1),
                        "colors_version": hass.data[DOMAIN].get("colors_version", 1),
                        "partial_flags": d.get("partial_flags") or None,
                        "sections": sections,
                        "imported": True,
                    }
                    slots_in = [slot]
            else:
                # Try synthesizing from top-level sections (backward compat)
                sections = {
                    "schedules": payload.get("schedules", {}) or {},
                    "settings": payload.get("settings", {}) or {},
                    "weekdays": payload.get("weekdays", {}) or {},
                    "profiles": payload.get("profiles", {}) or {},
                    "colors": (payload.get("colors") or {}),
                }
                if any(len(sections.get(k, {})) for k in ("schedules","settings","weekdays","profiles")):
                    slots_in = [{
                        "ts": dt_util.utcnow().isoformat(),
                        "version": hass.data[DOMAIN].get("version", 1),
                        "settings_version": hass.data[DOMAIN].get("settings_version", 1),
                        "weekday_version": hass.data[DOMAIN].get("weekday_version", 1),
                        "profile_version": hass.data[DOMAIN].get("profile_version", 1),
                        "colors_version": hass.data[DOMAIN].get("colors_version", 1),
                        "partial_flags": payload.get("partial_flags") or None,
                        "sections": sections,
                    }]

            if not isinstance(slots_in, list) or not slots_in:
                return

            # Normalize and append
            slots = hass.data[DOMAIN].get("backup_slots", [])
            if not isinstance(slots, list):
                slots = []
            for s in slots_in:
                if not isinstance(s, dict):
                    continue
                sec = s.get("sections") if isinstance(s.get("sections"), dict) else None
                if sec is None:
                    # Skip invalid slot
                    continue
                # Ensure timestamp strings
                if not isinstance(s.get("ts"), str) or not s.get("ts"):
                    s["ts"] = dt_util.utcnow().isoformat()
                # Mark as imported (for UI labeling)
                try:
                    if "imported" not in s:
                        s["imported"] = True
                except Exception:
                    pass
                slots.append(s)

            hass.data[DOMAIN]["backup_slots"] = [x for x in slots if (x is None or isinstance(x, dict))]
            hass.data[DOMAIN]["backup_slot_index"] = len(hass.data[DOMAIN]["backup_slots"])
            hass.data[DOMAIN]["backup_version"] = int(hass.data[DOMAIN].get("backup_version", 1)) + 1
            hass.data[DOMAIN]["backup_last_ts"] = _latest_backup_ts(hass.data[DOMAIN]["backup_slots"]) or dt_util.utcnow().isoformat()
            await _save_backup()
            # Also broadcast so UI refreshes
            async_dispatcher_send(hass, SIGNAL_UPDATED)
        except Exception:
            _LOGGER.warning("%s: import_backup failed", DOMAIN, exc_info=True)

    async def restore_now(call: ServiceCall):
        """Restore from backup.

        Optional mode: 'replace' (default) or 'merge'.
        Optional section flags like backup_now: main, weekday, presence, settings, holiday, colors, profiles.
        Optional slot (1-based) to restore from rolling backup slots.
        If backup contains partial_flags and no mode is provided, merge is used by default.
        """
        # Always operate on the active instance as well as the legacy pointers.
        _ensure_instances_loaded(hass)
        instances = hass.data[DOMAIN].setdefault("instances", {})
        active_iid = _norm_instance_id(hass.data[DOMAIN].get("active_instance_id") or "default")
        inst = instances.get(active_iid)
        if not isinstance(inst, dict):
            inst = {"schedules": {}, "weekdays": {}, "profiles": {}, "settings": {}, "colors": {}}
            instances[active_iid] = inst
        slot_num = call.data.get("slot")
        slot_entry = None
        if slot_num is not None:
            try:
                idx = int(slot_num) - 1
                slots = hass.data[DOMAIN].get("backup_slots", []) if isinstance(hass.data[DOMAIN].get("backup_slots", []), list) else []
                if 0 <= idx < len(slots):
                    slot_entry = slots[idx]
            except Exception:
                slot_entry = None

        mode = str(call.data.get("mode", "")).lower().strip()
        flags = hass.data[DOMAIN].get("backup_partial_flags") or {}
        # Allow caller to override flags
        for key in ("main","weekday","presence","settings","holiday","colors","profiles"):
            if key in call.data:
                flags[key] = bool(call.data.get(key))

        sections = None
        if slot_entry and isinstance(slot_entry, dict):
            sections = slot_entry.get("sections", {}) if isinstance(slot_entry.get("sections"), dict) else {}
            flags = slot_entry.get("partial_flags") or flags

        backup_sched = (sections.get("schedules") if sections else None) or hass.data[DOMAIN].get("backup_schedules", {}) or {}
        backup_set = (sections.get("settings") if sections else None) or hass.data[DOMAIN].get("backup_settings", {}) or {}
        backup_week = (sections.get("weekdays") if sections else None) or hass.data[DOMAIN].get("backup_weekdays", {}) or {}
        backup_prof = (sections.get("profiles") if sections else None) or hass.data[DOMAIN].get("backup_profiles", {}) or {}

        # If no flags and mode empty, keep legacy behavior (replace)
        if not flags and mode not in ("merge", "replace"):
            # Legacy: full replace
            hass.data[DOMAIN]["schedules"] = dict(backup_sched)
            hass.data[DOMAIN]["settings"] = dict(backup_set)
            hass.data[DOMAIN]["weekday_schedules"] = dict(backup_week)
            hass.data[DOMAIN]["profile_schedules"] = dict(backup_prof)
            # Mirror into active instance so persistence uses the restored data
            inst["schedules"] = dict(backup_sched)
            inst["weekdays"] = dict(backup_week)
            inst["profiles"] = dict(backup_prof)
            inst["settings"] = dict(backup_set)
            # Keep colors in sync with settings if present
            try:
                inst["colors"] = {
                    "color_ranges": (backup_set.get("color_ranges") if isinstance(backup_set, dict) else {}) or {},
                    "color_global": bool((backup_set.get("color_global") if isinstance(backup_set, dict) else False)),
                }
            except Exception:
                pass
            hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 1)) + 1
            hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", 1)) + 1
            hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", 1)) + 1
            hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", 1)) + 1
            await _save_and_broadcast()
            return

        do_merge = (mode == "merge") or (not mode and bool(flags))
        if not do_merge:
            # Explicit replace
            hass.data[DOMAIN]["schedules"] = dict(backup_sched)
            hass.data[DOMAIN]["settings"] = dict(backup_set)
            hass.data[DOMAIN]["weekday_schedules"] = dict(backup_week)
            hass.data[DOMAIN]["profile_schedules"] = dict(backup_prof)
            # Mirror into active instance so persistence uses the restored data
            inst["schedules"] = dict(backup_sched)
            inst["weekdays"] = dict(backup_week)
            inst["profiles"] = dict(backup_prof)
            inst["settings"] = dict(backup_set)
            # Sync colors from settings if present
            try:
                inst["colors"] = {
                    "color_ranges": (backup_set.get("color_ranges") if isinstance(backup_set, dict) else {}) or {},
                    "color_global": bool((backup_set.get("color_global") if isinstance(backup_set, dict) else False)),
                }
            except Exception:
                pass
            hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 1)) + 1
            hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", 1)) + 1
            hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", 1)) + 1
            hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", 1)) + 1
            await _save_and_broadcast()
            return

        # Merge: only update selected sections/keys
        cur_sched = hass.data[DOMAIN].get("schedules", {}) or {}
        cur_set = hass.data[DOMAIN].get("settings", {}) or {}
        cur_week = hass.data[DOMAIN].get("weekday_schedules", {}) or {}
        cur_prof = hass.data[DOMAIN].get("profile_schedules", {}) or {}

        want_main = bool(flags.get("main", False))
        want_week = bool(flags.get("weekday", False))
        want_presence = bool(flags.get("presence", False))
        want_settings = bool(flags.get("settings", False))
        want_holiday = bool(flags.get("holiday", False))
        want_colors = bool(flags.get("colors", False))
        want_profiles = bool(flags.get("profiles", False))

        if any([want_main, want_week, want_presence, want_holiday, want_profiles]):
            for eid, brow in (backup_sched.items() if isinstance(backup_sched, dict) else []):
                if not isinstance(brow, dict):
                    continue
                row = dict(cur_sched.get(eid, {}))
                if want_main:
                    if "defaultTemp" in brow:
                        row["defaultTemp"] = brow["defaultTemp"]
                    if "blocks" in brow:
                        row["blocks"] = brow["blocks"]
                if want_profiles:
                    prof_src = backup_prof.get(eid, {}) if isinstance(backup_prof, dict) else {}
                    if "profiles" in prof_src:
                        row["profiles"] = prof_src["profiles"]
                    elif "profiles" in brow:
                        row["profiles"] = brow["profiles"]
                    if "activeProfile" in prof_src:
                        row["activeProfile"] = prof_src["activeProfile"]
                    elif "activeProfile" in brow:
                        row["activeProfile"] = brow["activeProfile"]
                if want_week:
                    wk_src = backup_week.get(eid, {}) if isinstance(backup_week, dict) else {}
                    if "weekly" in wk_src:
                        row["weekly"] = wk_src["weekly"]
                    elif "weekly" in brow:
                        row["weekly"] = brow["weekly"]
                    if "weekly_modes" in wk_src:
                        row["weekly_modes"] = wk_src["weekly_modes"]
                    elif "weekly_modes" in brow:
                        row["weekly_modes"] = brow["weekly_modes"]
                if want_presence and "presence" in brow:
                    row["presence"] = brow["presence"]
                if want_holiday and "holiday" in brow:
                    row["holiday"] = brow["holiday"]
                cur_sched[eid] = row

        if want_settings or want_colors:
            # Merge settings keys
            for k, v in (backup_set.items() if isinstance(backup_set, dict) else []):
                if (k in ("color_ranges", "color_global")) and not want_colors:
                    continue
                if (k not in ("color_ranges", "color_global")) and not want_settings:
                    continue
                cur_set[k] = v

        if want_week:
            hass.data[DOMAIN]["weekday_schedules"] = {k: v for k, v in (backup_week.items() if isinstance(backup_week, dict) else [])}
        else:
            hass.data[DOMAIN]["weekday_schedules"] = cur_week
        if want_profiles:
            hass.data[DOMAIN]["profile_schedules"] = {k: v for k, v in (backup_prof.items() if isinstance(backup_prof, dict) else [])}
        else:
            hass.data[DOMAIN]["profile_schedules"] = cur_prof

        hass.data[DOMAIN]["schedules"] = cur_sched
        hass.data[DOMAIN]["settings"] = cur_set
        # Mirror merge results into active instance for persistence
        inst["schedules"] = dict(cur_sched)
        inst["settings"] = dict(cur_set)
        inst["weekdays"] = dict(hass.data[DOMAIN]["weekday_schedules"])
        inst["profiles"] = dict(hass.data[DOMAIN]["profile_schedules"])
        try:
            if want_colors:
                inst["colors"] = {
                    "color_ranges": (backup_set.get("color_ranges") if isinstance(backup_set, dict) else {}) or inst.get("colors", {}).get("color_ranges", {}),
                    "color_global": bool((backup_set.get("color_global") if isinstance(backup_set, dict) else inst.get("colors", {}).get("color_global", False))),
                }
        except Exception:
            pass
        hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN].get("version", 1)) + 1
        hass.data[DOMAIN]["settings_version"] = int(hass.data[DOMAIN].get("settings_version", 1)) + 1
        if want_week:
            hass.data[DOMAIN]["weekday_version"] = int(hass.data[DOMAIN].get("weekday_version", 1)) + 1
        if want_profiles:
            hass.data[DOMAIN]["profile_version"] = int(hass.data[DOMAIN].get("profile_version", 1)) + 1
        await _save_and_broadcast()

    async def patch_entity(call: ServiceCall):
        eid = str(call.data.get("entity_id","")).strip()
        d = call.data.get("data", {})
        if not eid or not isinstance(d, dict):
            _LOGGER.warning("%s.patch_entity: invalid args", DOMAIN)
            return
        cur = dict(hass.data[DOMAIN]["schedules"].get(eid, {}))
        if "defaultTemp" in d: cur["defaultTemp"] = d["defaultTemp"]
        if "blocks" in d and isinstance(d["blocks"], list): cur["blocks"] = d["blocks"]
        hass.data[DOMAIN]["schedules"][eid] = cur
        hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        await _save_and_broadcast()

    async def clear(call: ServiceCall):
        hass.data[DOMAIN]["schedules"] = {}
        hass.data[DOMAIN]["version"] = int(hass.data[DOMAIN]["version"]) + 1
        await _save_and_broadcast()
    async def reload_frontend(call):
        """Redeploy Timeline JS and refresh Lovelace cache-buster."""
        try:
            from .frontend import ensure_frontend

            await ensure_frontend(hass)

            _LOGGER.info(
                "ThermostatTimeline frontend reloaded and Lovelace resource refreshed"
            )

        except Exception:
            _LOGGER.exception(
                "ThermostatTimeline frontend reload failed"
            )

    async def change_schedule_pause(call: ServiceCall):
        """Update only the requested scope, using the same flags as the card."""
        _ensure_instances_loaded(hass)
        store_data = hass.data[DOMAIN]
        iid = _norm_instance_id(call.data.get("instance_id", store_data.get("active_instance_id")))
        instance = store_data["instances"].get(iid)
        if instance is None:
            raise ServiceValidationError(f"Unknown Timeline instance: {iid}")
        paused = call.service == "pause_schedule"
        minutes = call.data.get("duration_minutes")
        until = int((time.time() + minutes * 60) * 1000) if paused and minutes else 0
        indefinite = paused and minutes is None
        if "entity_id" in call.data:
            entities = call.data["entity_id"]
            settings = instance.get("settings", {})
            rooms = set(instance.get("schedules", {})) | set(settings.get("entities") or [])
            if not entities or any(entity not in rooms for entity in entities):
                raise ServiceValidationError("Select at least one configured Timeline room.")
            pauses = dict(settings.get("room_pause") or {})
            for entity in entities:
                if paused:
                    pauses[entity] = {"indef": indefinite, "until_ms": until}
                else:
                    pauses.pop(entity, None)
            changes = {"room_pause": pauses}
        else:
            changes = {"pause_indef": indefinite, "pause_until_ms": until}
        # Enter update_store directly so no other task can change the pause map
        # between the read above and its in-memory update.
        await update_store({
            "instance_id": iid, "activate": False, "settings": changes,
        })

    pause_fields = {
        vol.Optional("entity_id"): cv.entity_ids,
        vol.Optional("instance_id"): cv.string,
    }
    hass.services.async_register(DOMAIN, "pause_schedule", change_schedule_pause,
        schema=vol.Schema({**pause_fields, vol.Optional("duration_minutes"): vol.All(vol.Coerce(int), vol.Range(min=1, max=525600))}))
    hass.services.async_register(DOMAIN, "resume_schedule", change_schedule_pause,
        schema=vol.Schema(pause_fields))
    hass.services.async_register(DOMAIN, "set_store", set_store)
    hass.services.async_register(DOMAIN, "clear_store", clear_store)
    hass.services.async_register(DOMAIN, "factory_reset", factory_reset)
    hass.services.async_register(DOMAIN, "select_instance", select_instance)
    hass.services.async_register(DOMAIN, "rename_instance", rename_instance)
    hass.services.async_register(DOMAIN, "backup_now", backup_now)
    hass.services.async_register(DOMAIN, "delete_backup", delete_backup)
    hass.services.async_register(DOMAIN, "import_backup", import_backup)
    hass.services.async_register(DOMAIN, "restore_now", restore_now)
    hass.services.async_register(DOMAIN, "patch_entity", patch_entity)
    hass.services.async_register(DOMAIN, "clear", clear)
    
    hass.services.async_register(
        DOMAIN,
        "reload_frontend",
        reload_frontend,
    )
    # no apply_now service (removed)

    # Expose lightweight HTTP views for clients (works over HA Cloud)
    try:
        hass.http.register_view(ThermostatTimelineStateView(hass))
        hass.http.register_view(ThermostatTimelineVersionView(hass))
    except Exception:
        _LOGGER.warning("%s: failed to register HTTP views", DOMAIN)

    # ---- Background Auto-Apply Manager (multi-instance) ----
    mgr = MultiInstanceAutoApplyManager(hass)
    hass.data[DOMAIN]["manager"] = mgr
    air = RoomAir(hass, entry, mgr)
    await air.load()
    hass.data[DOMAIN]["room_air"] = air
    await mgr.async_start()
    await SeasonalSources(hass, entry, mgr).start()
    # ---- Open Window Detection (background, multi-instance) ----
    owd = MultiInstanceOpenWindowManager(hass, apply_multi=mgr, entry=entry)
    # Keep legacy key for compatibility (points to the multi wrapper).
    hass.data[DOMAIN]["open_window_manager"] = owd
    await owd.async_start()
    # ---- Presence Sensor Manager (background, multi-instance) ----
    psm = MultiInstancePresenceSensorManager(hass, apply_multi=mgr, entry=entry)
    hass.data[DOMAIN]["presence_sensor_manager"] = psm
    await psm.async_start()
    # ---- Backup Manager (auto backup) ----
    bkm = BackupManager(hass, backup_cb=backup_now)
    hass.data[DOMAIN]["backup_manager"] = bkm
    await bkm.async_start()
    thermal = ThermalControl(hass, entry, mgr)
    hass.data[DOMAIN]["thermal"] = thermal
    await thermal.start()
    air.start()
    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return True


class AutoApplyManager:
    def __init__(self, hass: HomeAssistant, instance_id: str = "default"):
        self.hass = hass
        self._instance_id = _norm_instance_id(instance_id)
        self._unsub_timer = None
        self._unsub_persons = None
        self._unsub_boiler = None
        self._unsub_boiler_interval = None
        self._unsub_pause_sensor = None
        self._pause_snapshot = None
        self._paused_by_room_control = set()
        self._disabled_schedule_rooms: set[str] = set()
        self._unsub_workdays = None
        self._stable_occupancy = {}
        self._workday_entities = ()
        self._unsub_season = None
        self._season_sensor = None
        self._unsub_targets = None
        self._watched_targets = ()
        self._last_pause_sensor_on: bool | None = None
        self._last_applied = {}  # eid -> {"min": int, "temp": float}
        self._manual_target_lock = asyncio.Lock()
        self._summer_power_lock = asyncio.Lock()
        self._next_trip = False
        self._next_is_resume = False
        self._next_room_resume = None
        self._next_room_resume_at = None
        self._timer_generation = 0

    async def async_start(self):
    # Apply once on startup and schedule next if enabled
        self._refresh_pause_state()
        self._refresh_schedule_switches()
        await self._maybe_apply_now(force=True)
        await self._maybe_control_boiler(force=True)
        await self._schedule_next()

        # Reconcile once more after startup, when climate entities
        # such as Versatile Thermostat have had time to become available.
        @callback
        def _startup_reconcile(_now):
            _LOGGER.debug("ThermostatTimeline STARTUP RECONCILE +30s")
            self.hass.async_create_task(
                self._maybe_apply_now(force=True, reconcile=True)
            )

        async_call_later(self.hass, 30, _startup_reconcile)

        # Re-apply on store updates
        @callback
        def _on_store_update():
            self.hass.async_create_task(self._on_store_changed())

        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_store_update)

        # Watch person.* states if away mode is used
        self._reset_person_watch()
        self._reset_boiler_watch()
        self._reset_boiler_interval()
        self._reset_pause_sensor_watch()
        self._watch_workdays()
        await self._watch_season()
        self._reset_target_recovery_watch()

    def _refresh_schedule_switches(self) -> set[str]:
        """Return rooms whose schedule was switched back on since the last save."""
        schedules, settings = self._get_data()
        switches = settings.get("apply_enabled") or {}
        if not isinstance(switches, dict):
            return set()
        disabled = {room for room, enabled in switches.items() if not enabled}
        resumed = (self._disabled_schedule_rooms - disabled).intersection(schedules)
        self._disabled_schedule_rooms = disabled
        return resumed

    async def _on_store_changed(self):
        # Reconcile only the rooms that resumed, preserving other manual overrides.
        released = self._refresh_pause_state() | self._refresh_schedule_switches()
        for room in released:
            await self._apply_room_now(room)
        # Respect apply_on_edit toggle: only apply immediately on store changes when enabled
        _s, settings = self._get_data()
        if bool(settings.get("apply_on_edit", True)):
            await self._maybe_apply_now(force=True)
        elif self._auto_apply_enabled() and (settings.get("summer_off_rooms") or settings.get("summer_previous_modes")):
            for eid in self._all_targets(_s, settings.get("merges") or {}):
                restoring = eid in (settings.get("summer_previous_modes") or {})
                if not await self._sync_summer_power(eid) and restoring:
                    await self.async_apply_entity_now(eid, reconcile=True)
        await self._maybe_control_boiler(force=True)
        await self._schedule_next()
        self._reset_person_watch()
        self._reset_boiler_watch()
        self._reset_boiler_interval()
        self._reset_pause_sensor_watch()
        self._watch_workdays()
        await self._watch_season()
        self._reset_target_recovery_watch()

    def _pause_sensor_on(self, settings: dict) -> bool:
        """Combine the independent binary-sensor and alarm pause rules."""
        if self._alarm_paused(self.hass, settings):
            return True
        try:
            if not bool(settings.get("pause_sensor_enabled")):
                return False
            eid = str(settings.get("pause_sensor_entity") or "").strip()
            if not eid or not eid.startswith("binary_sensor."):
                return False
            st = self.hass.states.get(eid)
            s = str(st.state if st else "").lower().strip()
            return s == "on"
        except Exception:
            return False

    @staticmethod
    def _alarm_paused(hass, settings):
        rule = settings.get("alarm_pause") or {}
        entity = rule.get("entity", "")
        states = rule.get("states") or []
        if not rule.get("enabled") or not entity.startswith("alarm_control_panel.") or not states:
            return False
        alarm = hass.states.get(entity)
        return not alarm or alarm.state in ("unknown", "unavailable") or alarm.state in states

    def _workday_plan(self, settings):
        rule = settings.get("workday_plans") or {}
        if not settings.get("weekdays_enabled") or not rule.get("enabled"):
            return None
        pair = []
        for field in ("today", "tomorrow"):
            entity = rule.get(field)
            state = self.hass.states.get(entity) if entity else None
            if not state or state.state not in ("on", "off"):
                return None
            pair.append(state.state)
        key = "_".join(pair)
        defaults = {"on_on": "mon", "on_off": "fri", "off_off": "sat", "off_on": "sun"}
        day = rule.get(key, defaults[key])
        return day if day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun") else None

    def _watch_workdays(self):
        _, settings = self._get_data()
        rule = settings.get("workday_plans") or {}
        entities = ()
        if self._is_active_instance() and settings.get("weekdays_enabled") and rule.get("enabled"):
            entities = tuple(dict.fromkeys(e for e in (rule.get("today"), rule.get("tomorrow")) if e))
        if entities == self._workday_entities:
            return
        if self._unsub_workdays:
            self._unsub_workdays()
            self._unsub_workdays = None
        self._workday_entities = entities
        if entities:
            async def changed(event):
                before, after = event.data.get("old_state"), event.data.get("new_state")
                if before and after and before.state == after.state:
                    return
                await self._maybe_apply_now(force=True)
                await self._maybe_control_boiler(force=True)
                await self._schedule_next()
            self._unsub_workdays = async_track_state_change_event(self.hass, entities, changed)

    def _observed_season(self, settings):
        rule = settings.get("season_follow") or {}
        if not settings.get("seasonal_enabled") or not rule.get("enabled"):
            return None
        state = self.hass.states.get(rule.get("entity") or "")
        value = state.state if state else None
        if value in ("summer", "winter"):
            return value
        if value in ("spring", "autumn"):
            return "summer" if rule.get(value) == "summer" else "winter"
        return None

    async def _watch_season(self):
        _, settings = self._get_data()
        rule = settings.get("season_follow") or {}
        entity = rule.get("entity") if settings.get("seasonal_enabled") and rule.get("enabled") else None
        if not self._is_active_instance():
            entity = None
        if entity != self._season_sensor:
            if self._unsub_season:
                self._unsub_season()
                self._unsub_season = None
            self._season_sensor = entity
            if entity:
                @callback
                def season_changed(event):
                    self.hass.async_create_task(self._watch_season())
                self._unsub_season = async_track_state_change_event(self.hass, [entity], season_changed)
        season = self._observed_season(settings) if entity else None
        if season and season != settings.get("sensor_season_last"):
            await self.hass.services.async_call(DOMAIN, "set_store", {
                "instance_id": self._instance_id, "activate": False,
                "settings": {"sensor_season_last": season},
            }, blocking=True)
            await self._maybe_apply_now(force=True)
            await self._maybe_control_boiler(force=True)
            await self._schedule_next()

    def _get_data(self):
        d = self.hass.data.get(DOMAIN, {})
        try:
            instances = d.get("instances") if isinstance(d.get("instances"), dict) else None
            if isinstance(instances, dict):
                inst = instances.get(self._instance_id)
                if isinstance(inst, dict):
                    schedules = inst.get("schedules", {}) if isinstance(inst.get("schedules"), dict) else {}
                    settings = inst.get("settings", {}) if isinstance(inst.get("settings"), dict) else {}
                    return schedules, settings
        except Exception:
            pass
        # Fallback to legacy active-instance pointers
        schedules = d.get("schedules", {})
        settings = d.get("settings", {})
        return schedules, settings

    def _owd_mgr(self):
        """Return the Open Window manager for this instance (if any)."""
        try:
            d = self.hass.data.get(DOMAIN, {})
            m = d.get("open_window_managers")
            if isinstance(m, dict):
                owd = m.get(self._instance_id)
                if owd is not None:
                    return owd
            return d.get("open_window_manager")
        except Exception:
            return None

    def _is_active_instance(self) -> bool:
        active = getattr(self.hass, "data", {}).get(DOMAIN, {}).get("active_instance_id")
        return not active or _norm_instance_id(active) == self._instance_id

    def _auto_apply_enabled(self) -> bool:
        if not self._is_active_instance():
            return False
        _s, settings = self._get_data()
        if not bool(settings.get("auto_apply_enabled")):
            return False
        # Pause via binary sensor (indefinite while sensor is on)
        try:
            if self._pause_sensor_on(settings):
                return False
        except Exception:
            pass
        # Pause gates
        try:
            if bool(settings.get("pause_indef")):
                return False
            pu = settings.get("pause_until_ms")
            if isinstance(pu, (int, float)):
                # compare in ms
                now_ms = dt_util.utcnow().timestamp() * 1000.0
                if float(pu) > now_ms:
                    return False
        except Exception:
            pass
        return True

    def _paused_until_dt(self):
        _s, settings = self._get_data()
        try:
            if bool(settings.get("pause_indef")):
                return None
            pu = settings.get("pause_until_ms")
            if isinstance(pu, (int, float)) and float(pu) > 0:
                # Ignore expired timestamps to avoid scheduling timers in the past,
                # which can create an immediate-fire feedback loop.
                now_ms = dt_util.utcnow().timestamp() * 1000.0
                if float(pu) <= (now_ms + 250.0):
                    return None
                return dt_util.utc_from_timestamp(float(pu) / 1000.0)
        except Exception:
            pass
        return None

    def _now_min(self) -> int:
        now = dt_util.now()
        return now.hour * 60 + now.minute

    def _today_key(self) -> str:
        # Monday=0 ... Sunday=6 -> map to keys
        idx = (dt_util.now().weekday())  # 0..6
        return ["mon","tue","wed","thu","fri","sat","sun"][idx]

    def _today_iso(self) -> str:
        """Return today's date in HA local timezone as YYYY-MM-DD."""
        try:
            return dt_util.now().date().isoformat()
        except Exception:
            return ""

    def _season_key(self, settings: dict) -> str:
        try:
            rule = settings.get("season_follow") or {}
            if rule.get("enabled") and rule.get("entity"):
                observed = self._observed_season(settings) or settings.get("sensor_season_last")
                if observed in ("summer", "winter"):
                    return observed
            return "summer" if str(settings.get("seasonal_mode") or "winter").lower().strip() == "summer" else "winter"
        except Exception:
            return "winter"

    def _seasonal_row(self, row: dict, settings: dict) -> dict:
        """Return row view using seasonal data when enabled."""
        try:
            if not bool(settings.get("seasonal_enabled")):
                return row
            seasons = row.get("seasons") if isinstance(row, dict) else None
            if not isinstance(seasons, dict):
                return row
            key = self._season_key(settings)
            srow = seasons.get(key)
            if not isinstance(srow, dict):
                return row
            out = dict(row)
            # Blocks: if missing in season, treat as empty (do not inherit).
            if isinstance(srow.get("blocks"), list):
                out["blocks"] = srow.get("blocks")
            else:
                out["blocks"] = []
            # Weekly/weekly_modes/presence: if missing, remove to avoid inheriting base data.
            if "weekly" in srow:
                out["weekly"] = srow.get("weekly")
            else:
                out.pop("weekly", None)
            if "weekly_modes" in srow:
                out["weekly_modes"] = srow.get("weekly_modes")
            else:
                out.pop("weekly_modes", None)
            if "presence" in srow:
                out["presence"] = srow.get("presence")
            else:
                out.pop("presence", None)
            return out
        except Exception:
            return row

    def _summer_off(self, eid, settings):
        if not settings.get("seasonal_enabled") or self._season_key(settings) != "summer":
            return False
        rooms = settings.get("summer_off_rooms") or []
        if not (eid in rooms or any(eid in (settings.get("merges") or {}).get(room, []) for room in rooms)):
            return False
        state = self.hass.states.get(eid)
        return bool(state and "off" in (state.attributes.get("hvac_modes") or []))

    async def _sync_summer_power(self, eid):
        """Store the mode we switched off so winter and restarts can restore it."""
        if not eid.startswith("climate."):
            return False
        async with self._summer_power_lock:
            _, settings = self._get_data()
            try:
                previous = dict(settings.get("summer_previous_modes") or {})
                summer = self._summer_off(eid, settings)
                if eid in previous:
                    state = self.hass.states.get(eid)
                    if not state or state.state in ("unknown", "unavailable"):
                        return True
                if not summer and eid not in previous:
                    return False
                primary = next((room for room, children in (settings.get("merges") or {}).items() if eid in children), eid)
                pause = (settings.get("room_pause") or {}).get(primary) or {}
                if self._room_control_paused(settings, primary) or not (settings.get("apply_enabled") or {}).get(primary, True) or pause.get("indef") or (pause.get("until_ms") or 0) > time.time() * 1000:
                    return True
                state = self.hass.states.get(eid)
                if not state or state.state in ("unknown", "unavailable"):
                    return True
                modes = state.attributes.get("hvac_modes") or []
                if summer and "off" not in modes:
                    return False
                async def save_modes():
                    await self.hass.services.async_call(DOMAIN, "set_store", {
                        "instance_id": self._instance_id, "activate": False,
                        "settings": {"summer_previous_modes": previous},
                    }, blocking=True)
                if summer:
                    if state.state != "off":
                        if eid not in previous:
                            previous[eid] = state.state
                            await save_modes()
                        await self.hass.services.async_call("climate", "set_hvac_mode",
                            {"entity_id": eid, "hvac_mode": "off"}, blocking=True)
                    self._last_applied.pop(eid, None)
                    return True
                mode = previous.pop(eid)
                if state.state == "off" and mode in modes:
                    await self.hass.services.async_call("climate", "set_hvac_mode",
                        {"entity_id": eid, "hvac_mode": mode}, blocking=True)
                await save_modes()
                self._last_applied.pop(eid, None)
                return False
            except HomeAssistantError as err:
                _LOGGER.warning("Could not change summer HVAC mode for %s: %s", eid, err)
                return True

    def _away_edges(self, settings):
        """Whole days in HA time. Advance the calendar date before converting to UTC."""
        away = settings.get("away") or {}
        if not isinstance(away, dict):
            return
        periods = away.get("periods")
        if not away.get("enabled") or not isinstance(periods, list):
            return
        zone = dt_util.now().tzinfo
        for period in periods:
            try:
                start_day = period["start"]
                end_day = period.get("end", start_day)
                first = datetime.fromisoformat(start_day)
                last = datetime.fromisoformat(end_day)
                if first.date().isoformat() != start_day or last.date().isoformat() != end_day or last < first:
                    continue
                start = first.replace(tzinfo=zone)
                end = last.replace(tzinfo=zone) + timedelta(days=1)
                yield dt_util.as_utc(start), dt_util.as_utc(end)
            except (KeyError, TypeError, ValueError, OverflowError):
                continue

    def _household_away(self, settings):
        away = settings.get("away") or {}
        if not away.get("enabled"):
            return False
        now = dt_util.utcnow()
        end = max((end for start, end in self._away_edges(settings) if start <= now < end), default=None)
        if end:
            return away.get("bypass_end_ms") != end.timestamp() * 1000
        persons = away.get("persons")
        if away.get("advanced_enabled") or not isinstance(persons, list) or not any(persons):
            return False
        return not any((state := self.hass.states.get(p)) and str(state.state).lower() == "home"
                       for p in persons if p)

    def _trip_edges(self, settings):
        if not settings.get("holidays_enabled") or settings.get("holidays_source") != "manual":
            return
        for trip in settings.get("holiday_trips") or []:
            try:
                start = dt_util.parse_datetime(trip["start"] + ":00")
                end = dt_util.parse_datetime(trip["end"] + ":00")
                if start and end and end > start:
                    zone = dt_util.now().tzinfo
                    yield (dt_util.as_utc(start.replace(tzinfo=zone)),
                           dt_util.as_utc(end.replace(tzinfo=zone)))
            except (KeyError, TypeError, ValueError):
                continue

    def _is_holiday_active(self, settings: dict) -> bool:
        """Determine whether Holiday mode is active.

        Uses settings written by the frontend card:
          - holidays_enabled: bool
          - holidays_source: 'calendar' | 'manual'
          - holidays_entity: entity id (calendar.* or binary_sensor.*)
          - holidays_dates: ['YYYY-MM-DD', ...]
        """
        try:
            if not bool(settings.get("holidays_enabled")):
                return False
            src = str(settings.get("holidays_source") or "calendar").lower().strip()
            if src == "manual":
                if settings.get("holiday_trips") and any(start <= dt_util.utcnow() < end for start, end in self._trip_edges(settings)):
                    return True
                dates = settings.get("holidays_dates")
                if not isinstance(dates, list) or not dates:
                    return False
                today = self._today_iso()
                return any(str(d) == today for d in dates)

            # calendar/binary_sensor entity
            eid = str(settings.get("holidays_entity") or "").strip()
            if not eid:
                return False
            st = self.hass.states.get(eid)
            s = str(st.state if st else "").lower()
            return s == "on"
        except Exception:
            return False

    def _effective_blocks_today(self, row: dict, settings: dict, primary=None):
        # Apply seasonal selection first (affects blocks/weekly/presence buckets).
        try:
            row = self._seasonal_row(row, settings)
        except Exception:
            pass
        # Holidays override have highest precedence when enabled and active.
        # Note: only apply holiday override when this room actually has holiday blocks.
        try:
            if self._is_holiday_active(settings):
                hol = row.get("holiday") or {}
                blk = hol.get("blocks") if isinstance(hol, dict) else None
                if isinstance(blk, list) and len(blk) > 0:
                    return blk
        except Exception:
            pass
        # Presence (advanced away) overrides if enabled and an active combo exists
        try:
            away = settings.get("away") or {}
            if not self._room_person(settings, primary) and away.get("advanced_enabled"):
                key = self._active_presence_combo_key(settings)
                if key:
                    pres = row.get("presence") or {}
                    blk = (pres.get(key) or {}).get("blocks")
                    if isinstance(blk, list) and len(blk) > 0:
                        return blk
                    # Presence combo is active but this room has no presence schedule:
                    # return a virtual all‑day block at Away temperature
                    try:
                        val = (away.get("target_c") if isinstance(away, dict) else None)
                        target = float(val) if isinstance(val, (int, float, str)) else None
                        if target is not None:
                            return [{"id": "__presence_away__", "startMin": 0, "endMin": 1440, "temp": target}]
                    except Exception:
                        pass
        except Exception:
            pass
        # Profiles override take precedence when enabled (per-room activeProfile)
        try:
            if settings.get("profiles_enabled"):
                ap = row.get("activeProfile")
                if ap:
                    profs = row.get("profiles") or {}
                    blk = (profs.get(ap) or {}).get("blocks")
                    # Treat empty profile blocks as "no override".
                    # If a manual profile is active globally but a room has no
                    # blocks defined for that profile, the room must follow its
                    # normal schedule instead of falling back to defaultTemp.
                    if isinstance(blk, list) and len(blk) > 0:
                        return blk
        except Exception:
            pass
        # Use weekday schedule only when weekday scheduling is actually enabled.
        try:
            if bool(settings.get("weekdays_enabled")):
                wk = row.get("weekly")
                if wk and isinstance(wk, dict):
                    days = wk.get("days") or {}
                    day = self._workday_plan(settings)
                    arr = days.get(day) if day else None
                    if not isinstance(arr, list):
                        arr = days.get(self._today_key())
                    if isinstance(arr, list):
                        return arr
        except Exception:
            pass

        return row.get("blocks") or []

    def _presence_persons(self, settings: dict) -> list[str]:
        try:
            away = settings.get("away") or {}
            persons = away.get("persons")
            return list(persons) if isinstance(persons, list) else []
        except Exception:
            return []

    def _presence_combo_key(self, home: list[str], away: list[str]) -> str:
        try:
            h = sorted([str(x) for x in (home or [])])
            a = sorted([str(x) for x in (away or [])])
            return f"H:{','.join(h)}|A:{','.join(a)}"
        except Exception:
            return "H:|A:"

    def _active_presence_combo_key(self, settings: dict) -> str | None:
        try:
            away = settings.get("away") or {}
            if not bool(away.get("advanced_enabled")):
                return None
            persons = self._presence_persons(settings)
            if not persons:
                return None
            home, not_home = [], []
            for p in persons:
                st = self.hass.states.get(p)
                if st and str(st.state).lower() == "home":
                    home.append(p)
                else:
                    not_home.append(p)
            key = self._presence_combo_key(home, not_home)
            combos = (away.get("combos") or {}) if isinstance(away, dict) else {}
            meta = combos.get(key)
            if meta and bool(meta.get("enabled")):
                return key
            return None
        except Exception:
            return None

    def _all_targets(self, schedules: dict, merges: dict) -> set[str]:
        out = set()
        for primary in schedules.keys():
            out.add(primary)
            linked = merges.get(primary) or []
            for e in linked:
                out.add(e)
        return out

    @staticmethod
    def _room_person(settings, primary):
        person = (settings.get("room_persons") or {}).get(primary)
        return person if isinstance(person, str) and person.startswith("person.") else None

    def _block_mode(self, eid, schedules, settings, minute):
        enabled = settings.get("block_mode_rooms") or {}
        if not eid.startswith("climate."):
            return None
        primary = eid if eid in schedules else next(
            (room for room, members in (settings.get("merges") or {}).items() if eid in members), eid)
        rule = (settings.get("air_rooms") or {}).get(primary) or {}
        fallback = None
        if rule.get("season") and settings.get("seasonal_enabled"):
            season_mode = "cool" if self._season_key(settings) == "summer" else "heat"
            state = self.hass.states.get(eid)
            if state and season_mode in state.attributes.get("hvac_modes", []):
                fallback = season_mode
        elif rule.get("enforce"):
            state = self.hass.states.get(eid)
            modes = state.attributes.get("hvac_modes", []) if state else []
            preferred = rule.get("enforce_mode", "heat")
            fallback = preferred if preferred in modes else None
        if not enabled.get(primary):
            return fallback
        person = self._room_person(settings, primary)
        state = self.hass.states.get(person) if person else None
        if state and state.state not in ("home", "unknown", "unavailable", ""):
            return None
        for block in self._effective_blocks_today(schedules.get(primary) or {}, settings, primary):
            try:
                active = int(block["startMin"]) <= minute < int(block["endMin"])
            except (TypeError, ValueError, KeyError):
                continue
            if active:
                mode = block.get("hvac_mode")
                return mode if isinstance(mode, str) and mode else fallback
        return fallback

    def _desired_for(self, eid: str, schedules: dict, settings: dict, now_min: int, use_early=True, air_profile=True) -> Optional[float]:
        # Resolve primary (merged)
        merges = settings.get("merges") or {}
        primary = None
        if eid in schedules:
            primary = eid
        else:
            # find primary that lists eid
            for p, lst in (merges.items() if isinstance(merges, dict) else []):
                try:
                    if eid in (lst or []):
                        primary = p
                        break
                except Exception:
                    continue
        if primary is None:
            primary = eid
        row = schedules.get(primary)
        if not isinstance(row, dict):
            return None
        # Determine which blocks are effective for today
        blocks = self._effective_blocks_today(row, settings, primary)
        # Track if advanced presence is active globally and whether this room has a presence schedule for the active combo
        person = self._room_person(settings, primary)
        presence_key_active = None if person else self._active_presence_combo_key(settings)
        room_has_presence_blocks = False
        try:
            if presence_key_active:
                pres = row.get("presence") or {}
                bl = (pres.get(presence_key_active) or {}).get("blocks")
                room_has_presence_blocks = isinstance(bl, list) and len(bl) > 0
        except Exception:
            room_has_presence_blocks = False
        hit = None
        for b in blocks:
            try:
                if now_min >= int(b.get("startMin", -1)) and now_min < int(b.get("endMin", -1)):
                    hit = b
                    break
            except Exception:
                continue
        early = getattr(self, "_early_blocks", {}).get(primary) if use_early else None
        if early and now_min < early[1] and early[0] == dt_util.now().date().isoformat():
            rules = settings.get("thermal_rooms")
            rule = rules.get(primary) if isinstance(rules, dict) else None
            if isinstance(rule, dict) and rule.get("learn"):
                hit = next((b for b in blocks if isinstance(b, dict)
                            and str(b.get("startMin")) == str(early[1]) and b.get("temp") == early[2]), hit)
        # Base desired setpoint
        if hit is not None:
            v = hit.get("temp") if isinstance(hit, dict) else None
            if isinstance(v, (int, float, str)):
                want = float(v)
            else:
                want = float(row.get("defaultTemp", 20))
        else:
            # When advanced presence is active but this room has no presence schedule,
            # use Away temperature instead of the room default.
            if presence_key_active and not room_has_presence_blocks:
                try:
                    away = settings.get("away") or {}
                    val = away.get("target_c")
                    if isinstance(val, (int, float, str)):
                        want = float(val)
                    else:
                        want = float(row.get("defaultTemp", 20))
                except Exception:
                    want = float(row.get("defaultTemp", 20))
            else:
                want = float(row.get("defaultTemp", 20))
        # A linked resident takes precedence over household dates and tracking.
        try:
            away_limit = None
            unit = str(settings.get("storage_temp_unit") or "").upper()
            legacy_f = not unit and settings.get("temp_unit") == "F" and want > 45
            storage_scale = 1.8 if unit == "F" or legacy_f else 1
            away = settings.get("away") or {}
            person_state = self.hass.states.get(person) if person else None
            person_away = person_state and person_state.state not in ("home", "unknown", "unavailable", "")
            if person_away:
                targets = settings.get("away_room_targets_c") or {}
                want = (float(targets[primary]) * storage_scale + (32 if storage_scale == 1.8 else 0)
                        if primary in targets else float(away.get("target_c", 62.6 if storage_scale == 1.8 else 17)))
            elif not person and self._household_away(settings):
                targets = settings.get("away_room_targets_c") or {}
                if primary in targets:
                    away_limit = float(targets[primary]) * storage_scale + (32 if storage_scale == 1.8 else 0)
                else:
                    away_limit = float(away.get("target_c", want))
                want = min(want, away_limit)
        except Exception:
            pass
        air_rule = (settings.get("air_rooms") or {}).get(primary) or {}
        # Per-room presence sensor override (simple presence entity)
        try:
            # Only when feature is enabled in settings
            if not person_away and not air_rule.get("presence") and bool(settings.get("presence_sensor_enabled")):
                # Map of primary climate/input_number to binary_sensor entity id
                pmap = settings.get("presence_sensors") or {}
                if isinstance(pmap, dict):
                    s_eid = str(pmap.get(primary) or "").strip()
                    if s_eid and s_eid.startswith("binary_sensor."):
                        st = self.hass.states.get(s_eid)
                        s = str(st.state if st else "").lower().strip()
                        eco = (settings.get("vacancy_offsets_c") or {}).get(primary)
                        if isinstance(eco, (int, float)) and eco >= 0:
                            key = (primary, s_eid)
                            if s in ("on", "off"):
                                delays = (settings.get("presence_sensor_delays") or {}).get(primary) or {}
                                delay = max(0, float(delays.get(s + "_s", 180)))
                                if (dt_util.utcnow() - st.last_changed).total_seconds() >= delay:
                                    self._stable_occupancy[key] = s
                                s = self._stable_occupancy.get(key)
                            else:
                                self._stable_occupancy.pop(key, None)
                            if s == "off" and away_limit is None:
                                mode = getattr(self.hass.states.get(primary), "state", None)
                                if mode in ("heat", "cool"):
                                    want += (eco if mode == "cool" else -eco) * storage_scale
                        if s == "on":
                            # Temperature override when presence is ON
                            tmap = settings.get("presence_sensor_temps") or {}
                            try:
                                val = tmap.get(primary)
                                offsets = settings.get("presence_offsets_c") or {}
                                if primary in offsets:
                                    want += float(offsets[primary]) * storage_scale
                                    if away_limit is not None:
                                        want = min(want, away_limit)
                                elif isinstance(val, (int, float, str)):
                                    want = float(val)
                            except Exception:
                                pass
        except Exception:
            pass
        if air_profile and air_rule.get("presence") and not person_away:
            context = getattr(self, "_air_context", {}).get(primary)
            if context:
                base = self._stored_setpoint_c(want, settings)
                profile, mode, indoor = context
                if air_rule.get("alarm"):
                    alarm = self.hass.states.get(air_rule["alarm"])
                    if not alarm or alarm.state in ("armed_away", "unavailable", "unknown"):
                        profile = "alarm_eco" if air_rule.get("alarm_eco") else "alarm"
                delta, _ = adjustment(air_rule, profile, mode, base, indoor)
                want += delta * storage_scale
                if away_limit is not None:
                    want = min(want, away_limit)
        # Clamp
        try:
            mn = settings.get("min_temp")
            mx = settings.get("max_temp")
            if mn is not None:
                want = max(want, float(mn))
            if mx is not None:
                want = min(want, float(mx))
        except Exception:
            pass
        return want

    async def _maybe_apply_now(self, force: bool = False, boundary_only: bool = False, reconcile: bool = False, only_targets=None):
        if not self._auto_apply_enabled():
            return
        schedules, settings = self._get_data()
        merges = settings.get("merges") or {}
        now_min = self._now_min()
        targets = self._all_targets(schedules, merges)
        if only_targets is not None:
            targets = targets.intersection(only_targets)
        for eid in targets:
            # Supported targets: climate.* and input_number.*
            if not isinstance(eid, str) or not (eid.startswith("climate.") or eid.startswith("input_number.")):
                continue
            if not self.hass.states.get(eid):
                continue
            # Open Window Detection: skip applying schedules while a room is suspended
            try:
                owd = self._owd_mgr()
                if owd and hasattr(owd, "is_entity_suspended") and owd.is_entity_suspended(eid):
                    continue
            except Exception:
                pass
            if await self._sync_summer_power(eid):
                continue
            # If we are at a boundary tick (timer), only apply for entities that have a boundary now
            if boundary_only:
                try:
                    primary = None
                    if eid in schedules:
                        primary = eid
                    else:
                        for p, lst in (merges.items() if isinstance(merges, dict) else []):
                            try:
                                if eid in (lst or []):
                                    primary = p
                                    break
                            except Exception:
                                continue
                    if primary is None:
                        primary = eid
                    row = schedules.get(primary) or {}
                    if not self._entity_has_boundary_now(row, now_min, primary):
                        continue
                except Exception:
                    # if in doubt, skip to avoid overriding manual changes unnecessarily
                    continue
            desired = self._desired_for(eid, schedules, settings, now_min)
            mode = self._block_mode(eid, schedules, settings, now_min)
            if desired is None:
                continue
            # Only apply when desired setpoint changes for this entity.
            # This prevents overriding manual thermostat changes just because
            # another room hits a new block (or any global refresh runs).
            #
            # Exceptions:
            # - On resume from pause we reconcile to the desired setpoint even
            #   if it hasn't changed (reconcile=True).
            last = self._last_applied.get(eid) or {}
            try:
                lt = last.get("temp")
                last_temp = float(lt) if isinstance(lt, (int, float, str)) else None
            except Exception:
                last_temp = None
            schedule_unchanged = (last_temp is not None) and abs(last_temp - float(desired)) < 0.05
            if (not reconcile) and schedule_unchanged and last.get("mode") == mode:
                continue
            # Manual override guard: only relevant when OUR desired value for this
            # entity hasn't changed (schedule_unchanged) - i.e. someone turned the
            # physical thermostat away from what we last set, and we shouldn't
            # immediately fight that until the next block boundary. When the
            # desired value HAS changed (a block/holiday/profile edit, presence
            # change, etc. - which is exactly what schedule_unchanged=False and
            # the check above already let through), the guard must never apply:
            # otherwise every edit made while sitting in the middle of a block's
            # active window (more than 5 min past its start) looks identical to a
            # manual override and gets silently dropped.
            # Guard window is 5 min after block start until 5 min before block end.
            # (Boundary ticks and resume reconciles are allowed to bypass it.)
            if not boundary_only and not reconcile and schedule_unchanged and last.get("mode") == mode:
                try:
                    guard_active = False
                    try:
                        primary = None
                        if eid in schedules:
                            primary = eid
                        else:
                            for p, lst in (merges.items() if isinstance(merges, dict) else []):
                                try:
                                    if eid in (lst or []):
                                        primary = p
                                        break
                                except Exception:
                                    continue
                        if primary is None:
                            primary = eid
                        row = schedules.get(primary) or {}
                        blocks = self._effective_blocks_today(row, settings, primary)
                        for b in blocks:
                            try:
                                s = int(b.get("startMin", -1))
                                e = int(b.get("endMin", -1))
                                if s < 0 or e < 0:
                                    continue
                                if s <= now_min < e:
                                    if (e - s) >= 10:
                                        guard_active = (now_min >= (s + 5)) and (now_min <= (e - 5))
                                    else:
                                        guard_active = False
                                    break
                            except Exception:
                                continue
                    except Exception:
                        guard_active = False

                    st = self.hass.states.get(eid)
                    cur = None
                    if st is not None:
                        if eid.startswith("input_number."):
                            try:
                                cur = float(st.state)
                            except Exception:
                                cur = None
                        else:
                            for attr in ("temperature", "target_temperature", "target_temp"):
                                v = st.attributes.get(attr)
                                if isinstance(v, (int, float)):
                                    cur = float(v)
                                    break

                    if cur is not None:
                        try:
                            u = self.hass.config.units.temperature_unit
                            ha_is_f = u == UnitOfTemperature.FAHRENHEIT or "F" in str(u).upper()
                        except Exception:
                            ha_is_f = False
                        cur_c = _f_to_c(cur) if ha_is_f else float(cur)

                        # Convert desired to °C (storage is canonical °C, but keep legacy fallback)
                        desired_c = float(desired)
                        su = str((settings or {}).get("storage_temp_unit") or "").upper().strip()
                        if su == "F":
                            desired_c = _f_to_c(desired_c)
                        elif su != "C":
                            legacy_u = str((settings or {}).get("temp_unit") or "").upper().strip()
                            if legacy_u == "F" and desired_c > 45.0:
                                desired_c = _f_to_c(desired_c)
                        if guard_active and abs(cur_c - desired_c) > 0.05:
                            continue
                except Exception:
                    pass
            # If current equals desired, just update cache
            st = self.hass.states.get(eid)
            cur = None
            if eid.startswith("input_number."):
                try:
                    cur = float(st.state)
                except Exception:
                    cur = None
            else:
                for attr in ("temperature","target_temperature","target_temp"):
                    v = st.attributes.get(attr)
                    if isinstance(v, (int, float)):
                        cur = float(v)
                        break
            if not mode and not last.get("mode") and cur is not None and abs(cur - float(desired)) < 0.05:
                self._last_applied[eid] = {"min": now_min, "temp": float(desired)}
                continue
            ok = await self._apply_setpoint(eid, float(desired), mode)
            if ok:
                self._last_applied[eid] = {"min": now_min, "temp": float(desired)}
                if mode:
                    self._last_applied[eid]["mode"] = mode
            elif getattr(self, "_last_apply_skipped_voluntarily", False):
                # Not a real failure: the room has "Apply schedule to this
                # thermostat" disabled. Nothing to warn about here.
                pass
            else:
                _LOGGER.warning("Auto-apply failed for %s", eid)

    async def async_apply_entity_now(self, eid: str, reconcile: bool = False) -> None:
        """Apply the current desired setpoint for a single entity (best-effort).

        Used by other managers (e.g. Open Window Detection) to reconcile a room
        back to schedule without forcing a global re-apply.
        """
        try:
            if not isinstance(eid, str):
                return
            if not (eid.startswith("climate.") or eid.startswith("input_number.")):
                return
            if not self.hass.states.get(eid):
                return
            if not self._auto_apply_enabled():
                return
            # Respect Open Window Detection suspension
            try:
                owd = self._owd_mgr()
                if owd and hasattr(owd, "is_entity_suspended") and owd.is_entity_suspended(eid):
                    return
            except Exception:
                pass

            schedules, settings = self._get_data()
            if await self._sync_summer_power(eid):
                return
            now_min = self._now_min()
            desired = self._desired_for(eid, schedules, settings, now_min)
            mode = self._block_mode(eid, schedules, settings, now_min)
            if desired is None:
                return

            if not reconcile:
                last = self._last_applied.get(eid) or {}
                try:
                    lt = last.get("temp")
                    last_temp = float(lt) if isinstance(lt, (int, float, str)) else None
                except Exception:
                    last_temp = None
                if last.get("mode") == mode and (last_temp is not None) and abs(last_temp - float(desired)) < 0.05:
                    return

            ok = await self._apply_setpoint(eid, float(desired), mode)
            if ok:
                self._last_applied[eid] = {"min": now_min, "temp": float(desired)}
                if mode:
                    self._last_applied[eid]["mode"] = mode
        except Exception:
            return

    def _next_boundary_dt(self):
        schedules, settings = self._get_data()
        now = dt_util.now()
        now_min = self._now_min()
        best_delta = None
        # consider all block boundaries today
        for eid, row in schedules.items():
            try:
                blocks = self._effective_blocks_today(row, settings, eid)
                for b in blocks:
                    for t in (int(b.get("startMin", -1)), int(b.get("endMin", -1))):
                        if t < 0:
                            continue
                        delta = (t - now_min) % 1440
                        if delta == 0:
                            delta = 1
                        if best_delta is None or delta < best_delta:
                            best_delta = delta
            except Exception:
                continue
        # always include midnight rollover
        delta_mid = (1440 - now_min) % 1440
        if delta_mid == 0:
            delta_mid = 1
        if best_delta is None or delta_mid < best_delta:
            best_delta = delta_mid
        # build dt in UTC
        return dt_util.as_utc(now + timedelta(minutes=best_delta or 1))

    def _next_room_pause_dt(self):
        """Return (datetime_utc, primary_eid) for the next timed room-pause expiry."""
        try:
            _schedules, settings = self._get_data()
            room_pause = settings.get("room_pause") or {}
            if not isinstance(room_pause, dict):
                return None, None

            now_ms = dt_util.utcnow().timestamp() * 1000.0
            best_ms = None
            best_eid = None

            for eid, entry in room_pause.items():
                if not isinstance(entry, dict):
                    continue
                if bool(entry.get("indef")):
                    continue

                try:
                    until_ms = float(entry.get("until_ms") or 0)
                except (TypeError, ValueError):
                    continue

                # Ignore expired/stale values.
                if until_ms <= (now_ms + 250.0):
                    continue

                if best_ms is None or until_ms < best_ms:
                    best_ms = until_ms
                    best_eid = str(eid)

            if best_ms is None:
                return None, None

            return dt_util.utc_from_timestamp(best_ms / 1000.0), best_eid

        except Exception:
            return None, None

    async def _apply_room_now(self, primary_eid: str) -> None:
        """Reconcile one room, including its merged thermostat entities."""
        try:
            _schedules, settings = self._get_data()
            targets = [primary_eid]

            merges = settings.get("merges") or {}
            if isinstance(merges, dict):
                for eid in merges.get(primary_eid, []) or []:
                    if eid not in targets:
                        targets.append(eid)

            for eid in targets:
                await self.async_apply_entity_now(eid, reconcile=True)

        except Exception:
            _LOGGER.warning(
                "ThermostatTimeline room pause resume failed for %s",
                primary_eid,
                exc_info=True,
            )

    async def _schedule_next(self):
        self._timer_generation += 1
        generation = self._timer_generation

        # Cancel the previous timer.
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None

        # Reset previous scheduled event.
        self._next_is_resume = False
        self._next_room_resume = None
        self._next_room_resume_at = None

        room_wake, room_eid = self._next_room_pause_dt()
        if not self._auto_apply_enabled():
            # Do not schedule normal boundaries while auto-apply is paused.
            # A timed global or per-room pause can still provide a wake-up.
            _s, settings = self._get_data()
            if bool(settings.get("pause_indef")):
                wake = None
                boundary = None
            else:
                wake = self._paused_until_dt()
                boundary = None
        else:
            wake = self._paused_until_dt()
            boundary = self._next_boundary_dt()

        candidates = []
        if boundary:
            _, settings = self._get_data()
            now = dt_util.utcnow()
            for interval in (*self._trip_edges(settings), *self._away_edges(settings)):
                candidates.extend(("trip", edge, None) for edge in interval if edge > now)

        if boundary:
            candidates.append(("boundary", boundary, None))
        if wake:
            candidates.append(("global_resume", wake, None))
        if room_wake and room_eid:
            candidates.append(("room_resume", room_wake, room_eid))

        if not candidates:
            return

        # A trip edge can coincide with the expiry of a manual pause.
        # Preserve room reconciliation as well as the new holiday timetable.
        priority = {"global_resume": 0, "room_resume": 1, "trip": 2, "boundary": 3}
        kind, when, room_eid = min(candidates, key=lambda item: (item[1], priority[item[0]]))
        self._next_trip = any(event == "trip" and at == when for event, at, _ in candidates)
        self._next_is_resume = kind == "global_resume"
        self._next_room_resume = room_eid if kind == "room_resume" else None
        self._next_room_resume_at = when if kind == "room_resume" else None

        try:
            when = dt_util.as_utc(when)
        except Exception:
            pass

        # Never schedule in the past. A one-second clamp is enough here because
        # room-pause expiry timestamps have sub-minute precision.
        try:
            now_utc = dt_util.utcnow()
            if when <= now_utc:
                when = now_utc + timedelta(seconds=1)
        except Exception:
            pass

        @callback
        def _cb(_now):
            if generation != self._timer_generation:
                return
            self.hass.async_create_task(
                self._timer_fire(generation=generation)
            )

        self._unsub_timer = async_track_point_in_utc_time(self.hass, _cb, when)

    async def _timer_fire(self, generation=None):
        if generation is not None:
            if generation != self._timer_generation:
                return

        self._refresh_pause_state()
        room_resume = self._next_room_resume
        room_resume_at = self._next_room_resume_at
        global_resume = bool(self._next_is_resume)
        trip_change = self._next_trip
        self._next_trip = False

        self._next_room_resume = None
        self._next_room_resume_at = None
        self._next_is_resume = False

        if room_resume:
            # Reconcile all rooms sharing the scheduled expiry.
            _schedules, settings = self._get_data()
            room_pauses = settings.get("room_pause") or {}

            if isinstance(room_pauses, dict) and room_resume_at:
                expiry_ms = room_resume_at.timestamp() * 1000.0
                now_ms = dt_util.utcnow().timestamp() * 1000.0

                for eid, entry in room_pauses.items():
                    if not isinstance(entry, dict):
                        continue
                    if bool(entry.get("indef")):
                        continue

                    try:
                        until_ms = float(entry.get("until_ms") or 0)
                    except (TypeError, ValueError):
                        continue

                    # Only pauses matching the scheduled expiry.
                    # Never resume a pause extended in the meantime.
                    if until_ms <= 0:
                        continue
                    if abs(until_ms - expiry_ms) > 250.0:
                        continue
                    if until_ms > now_ms:
                        continue

                    _LOGGER.debug(
                        "ThermostatTimeline ROOM PAUSE RESUME: %s",
                        eid,
                    )
                    await self._apply_room_now(str(eid))

            if trip_change:
                await self._maybe_apply_now(force=True)

        elif global_resume:
            await self._maybe_apply_now(
                force=True,
                boundary_only=False,
                reconcile=True,
            )

        else:
            await self._maybe_apply_now(
                force=True,
                boundary_only=not trip_change,
                reconcile=False,
            )

        await self._maybe_control_boiler(force=True)
        await self._schedule_next()

    def _reset_boiler_watch(self):
        if self._unsub_boiler:
            self._unsub_boiler()
            self._unsub_boiler = None
        _schedules, settings = self._get_data()
        try:
            if not bool(settings.get("boiler_enabled")):
                return
            # Backwards compat: if the new schedule-driven keys are absent,
            # keep the legacy sensor-based behavior.
            use_schedule_mode = (
                ("boiler_rooms" in settings)
                or ("boiler_on_offset" in settings)
                or ("boiler_off_offset" in settings)
                or ("boiler_multi_enabled" in settings)
                or ("boiler_room_settings" in settings)
            )

            if use_schedule_mode:
                schedules, _settings = self._get_data()
                merges = (settings.get("merges") or {}) if isinstance(settings, dict) else {}

                rooms = None
                if bool(settings.get("boiler_multi_enabled")):
                    try:
                        room_cfgs = settings.get("boiler_room_settings")
                        if isinstance(room_cfgs, dict):
                            rooms = []
                            for eid, rc in room_cfgs.items():
                                if not (isinstance(eid, str) and eid.startswith("climate.")):
                                    continue
                                if not (isinstance(rc, dict) and bool(rc.get("enabled"))):
                                    continue
                                sw = str(rc.get("switch") or "").strip()
                                if not sw:
                                    continue
                                if "." not in sw:
                                    dom = str(rc.get("switch_domain") or "").strip().lower()
                                    if dom in ("switch", "input_boolean"):
                                        sw = f"{dom}.{sw}"
                                if "." not in sw:
                                    continue
                                rooms.append(eid)
                            if not rooms:
                                return
                    except Exception:
                        rooms = None

                if rooms is None:
                    br = settings.get("boiler_rooms")
                    if isinstance(br, list):
                        rooms = [str(x).strip() for x in br if str(x).strip()]
                        if len(rooms) == 0:
                            return
                if rooms is None:
                    rooms = sorted(list(self._all_targets(schedules if isinstance(schedules, dict) else {}, merges)))

                watch = []
                for eid in rooms:
                    if isinstance(eid, str) and eid.startswith("climate."):
                        watch.append(eid)
                if not watch:
                    return

                @callback
                def _ch(_event):
                    self.hass.async_create_task(self._maybe_control_boiler(force=True))

                self._unsub_boiler = async_track_state_change_event(self.hass, watch, _ch)
                return

            # Legacy mode: react when boiler sensor updates
            sens = settings.get("boiler_temp_sensor")
            if not isinstance(sens, str) or not sens:
                return

            @callback
            def _ch(_event):
                # React quickly when boiler sensor updates
                self.hass.async_create_task(self._maybe_control_boiler(force=True))

            self._unsub_boiler = async_track_state_change_event(self.hass, [sens], _ch)
        except Exception:
            self._unsub_boiler = None

    def _reset_boiler_interval(self) -> None:
        if self._unsub_boiler_interval:
            try:
                self._unsub_boiler_interval()
            except Exception:
                pass
            self._unsub_boiler_interval = None

        _schedules, settings = self._get_data()
        try:
            if not bool(settings.get("boiler_enabled")):
                return

            @callback
            def _tick(_now):
                # Periodic sanity check (requested): independent of UI being open.
                self.hass.async_create_task(self._maybe_control_boiler(force=True))

            self._unsub_boiler_interval = async_track_time_interval(self.hass, _tick, timedelta(minutes=10))
        except Exception:
            self._unsub_boiler_interval = None
    
    def _ha_uses_fahrenheit(self) -> bool:
        try:
            unit = self.hass.config.units.temperature_unit
            return unit == UnitOfTemperature.FAHRENHEIT or "F" in str(unit).upper()
        except Exception:
            return False

    @staticmethod
    def _stored_setpoint_c(val: float, settings: dict) -> float:
        value = float(val)
        storage_unit = str(settings.get("storage_temp_unit") or "").upper().strip()
        # Legacy clients stored Fahrenheit values without a storage unit.
        legacy_f = storage_unit != "C" and str(settings.get("temp_unit") or "").upper().strip() == "F"
        return _f_to_c(value) if storage_unit == "F" or (legacy_f and value > 45.0) else value

    @staticmethod
    def _clamp_climate_setpoint_c(value: float, attrs, ha_is_f: bool) -> float:
        lower, upper = attrs.get("min_temp"), attrs.get("max_temp")
        if isinstance(lower, (int, float)):
            value = max(value, _f_to_c(lower) if ha_is_f else float(lower))
        if isinstance(upper, (int, float)):
            value = min(value, _f_to_c(upper) if ha_is_f else float(upper))
        return value

    def _manual_target_expiry(self, row, settings, primary=None):
        """Use a fixed duration or the room's next boundary or midnight."""
        now = dt_util.now()
        hold = settings.get("manual_target_hold")
        if isinstance(hold, dict) and hold.get("minutes") in (15, 30, 60, 120):
            return (now.timestamp() + hold["minutes"] * 60) * 1000.0
        minute = now.hour * 60 + now.minute
        boundaries = [1440]
        for block in self._effective_blocks_today(row, settings, primary):
            for key in ("startMin", "endMin"):
                try:
                    boundary = int(block.get(key, -1))
                except (TypeError, ValueError):
                    continue
                if minute < boundary <= 1440:
                    boundaries.append(boundary)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        expiry = (midnight + timedelta(minutes=min(boundaries))).timestamp()
        if (row.get("holiday") or {}).get("blocks"):
            for interval in self._trip_edges(settings):
                for edge in interval:
                    if now.timestamp() < edge.timestamp() < expiry:
                        expiry = edge.timestamp()
        return expiry * 1000.0

    async def _remember_manual_target(self, eid, temperature):
        """Persist manual target holds using Timeline's native timed room pause.

        VTherm restores the target itself. The saved pause prevents startup and
        availability reconciliation from replacing it before the hold expires.
        Normal schedule writes equal the desired value and cannot create holds.
        """
        async with self._manual_target_lock:
            try:
                if not self._auto_apply_enabled():
                    return
                schedules, settings = self._get_data()
                hold = settings.get("manual_target_hold")
                if isinstance(hold, dict) and hold.get("enabled") is False:
                    return
                primary = eid
                if primary not in schedules:
                    for candidate, members in (settings.get("merges") or {}).items():
                        if eid in (members or []):
                            primary = candidate
                            break
                row = schedules.get(primary)
                if not isinstance(row, dict):
                    return
                if not (settings.get("apply_enabled") or {}).get(primary, True):
                    return
                if self._room_control_paused(settings, primary):
                    return
                if ((settings.get("air_rooms") or {}).get(primary) or {}).get("enforce"):
                    return
                state = self.hass.states.get(eid)
                if state is None or state.state in ("off", "unknown", "unavailable"):
                    return
                current = state.attributes.get("temperature")
                if not isinstance(current, (int, float)) or abs(current - temperature) >= 0.05:
                    return  # A newer target superseded this queued event.
                desired = self._desired_for(eid, schedules, settings, self._now_min())
                if desired is None:
                    return
                ha_is_f = self._ha_uses_fahrenheit()
                target_c = _f_to_c(temperature) if ha_is_f else float(temperature)
                scheduled_c = self._clamp_climate_setpoint_c(
                    self._stored_setpoint_c(desired, settings), state.attributes, ha_is_f
                )
                pauses = dict(settings.get("room_pause") or {})
                existing = pauses.get(primary) or {}
                owned = existing.get("source") == "manual_target"
                active = bool(existing.get("indef")) or float(existing.get("until_ms") or 0) > time.time() * 1000.0
                if active and not owned:
                    return  # Preserve pauses explicitly chosen by the user.
                if abs(target_c - scheduled_c) < 0.05:
                    if not owned:
                        return
                    pauses.pop(primary, None)
                else:
                    pauses[primary] = {
                        "indef": False,
                        "until_ms": self._manual_target_expiry(row, settings, primary),
                        "source": "manual_target",
                        "target_c": target_c,
                    }
                await self.hass.services.async_call(
                    DOMAIN, "set_store",
                    {"instance_id": self._instance_id, "activate": False,
                     "settings": {"room_pause": pauses}},
                    blocking=True,
                )
                _LOGGER.info("ThermostatTimeline manual target hold: %s target=%s pause=%s",
                             primary, target_c, pauses.get(primary))
            except Exception:
                _LOGGER.exception("ThermostatTimeline failed to preserve manual target for %s", eid)

    def _reset_target_recovery_watch(self):
        """Reconcile a scheduled entity when its target temperature becomes available."""
    
        try:
            schedules, settings = self._get_data()
            merges = settings.get("merges") or {}
            targets = list(self._all_targets(schedules, merges))
        except Exception:
            return
    
        targets = [
            eid for eid in targets
            if isinstance(eid, str)
            and (eid.startswith("climate.") or eid.startswith("input_number."))
        ]

        watched_targets = tuple(sorted(set(targets)))
        if self._unsub_targets is not None and watched_targets == self._watched_targets:
            return  # Settings saves must not interrupt manual-target detection.
        if self._unsub_targets is not None:
            try:
                self._unsub_targets()
            except Exception:
                pass
            self._unsub_targets = None
        self._watched_targets = watched_targets
    
        if not targets:
            return
    
        @callback
        def _target_state_changed(event):
            eid = event.data.get("entity_id")
            old_state = event.data.get("old_state")
            new_state = event.data.get("new_state")
    
            if not eid or new_state is None:
                return
    
            def _target_temp(st):
                if st is None:
                    return None
    
                if eid.startswith("input_number."):
                    try:
                        return float(st.state)
                    except (TypeError, ValueError):
                        return None
    
                for attr in ("temperature", "target_temperature", "target_temp"):
                    try:
                        value = st.attributes.get(attr)
                        if isinstance(value, (int, float)):
                            return float(value)
                    except Exception:
                        pass
    
                return None
    
            old_temp = _target_temp(old_state)
            new_temp = _target_temp(new_state)
    
            if new_temp is None:
                return
    
            if old_temp is not None:
                if eid.startswith("climate.") and abs(new_temp - old_temp) >= 0.05:
                    self.hass.async_create_task(self._remember_manual_target(eid, new_temp))
                return
    
            _LOGGER.info(
                "ThermostatTimeline TARGET READY: %s target=%s -> reconcile",
                eid,
                new_temp,
            )
    
            self.hass.async_create_task(
                self.async_apply_entity_now(eid, reconcile=True)
            )
    
        self._unsub_targets = async_track_state_change_event(
            self.hass,
            targets,
            _target_state_changed,
        )
    def _room_control_paused(self, settings, room):
        entity = (settings.get("room_pause_controls") or {}).get(room)
        if not isinstance(entity, str) or not entity.startswith(("input_boolean.", "binary_sensor.", "switch.")):
            return False
        state = self.hass.states.get(entity)
        return state is None or state.state != "off"

    def _refresh_pause_state(self):
        schedules, settings = self._get_data()
        controls = settings.get("room_pause_controls") or {}
        paused = {room for room in controls if room in schedules and self._room_control_paused(settings, room)}
        released = self._paused_by_room_control - paused
        self._paused_by_room_control = paused
        rule = settings.get("pause_notifications") or {}
        if rule.get("enabled") is False:
            rule = {}
        season = self._season_key(settings) if (rule.get("season") and settings.get("seasonal_enabled")
            and settings.get("auto_apply_enabled") and self._is_active_instance()) else None
        previous_season = getattr(self, "_notification_season", None)
        self._notification_season = season
        if season and previous_season and season != previous_season:
            self.hass.async_create_task(self._send_pause_notification(rule, f"Switched to the {season} schedule."))
        if not (rule.get("paused") or rule.get("resumed")) or not self._is_active_instance() or not settings.get("auto_apply_enabled"):
            self._pause_snapshot = None
            return released
        now = time.time() * 1000
        global_reason = ""
        if self._alarm_paused(self.hass, settings):
            global_reason = "alarm pause rule"
        elif self._pause_sensor_on(settings):
            global_reason = settings.get("pause_sensor_entity")
        elif settings.get("pause_indef") or (settings.get("pause_until_ms") or 0) > now:
            global_reason = "schedule pause"
        reasons = {None: global_reason}
        for room in schedules:
            hold = (settings.get("room_pause") or {}).get(room) or {}
            reason = ""
            if room in paused:
                reason = controls[room]
            elif hold.get("indef") or (hold.get("until_ms") or 0) > now:
                reason = "manual temperature hold" if hold.get("source") == "manual_target" else "room pause"
            reasons[room] = global_reason or reason
        previous = self._pause_snapshot
        self._pause_snapshot = reasons
        if previous is None:
            return released
        scopes = [None] if bool(previous[None]) != bool(global_reason) else schedules
        for room in scopes:
            reason = reasons[room]
            if room not in previous or bool(previous[room]) == bool(reason):
                continue
            if not rule.get("paused" if reason else "resumed"):
                continue
            room_state = self.hass.states.get(room) if room else None
            name = (settings.get("labels") or {}).get(room) or getattr(room_state, "name", room) or "Global schedule"
            if reason and "." in reason:
                control_state = self.hass.states.get(reason)
                reason = getattr(control_state, "name", reason)
            message = f"{name} paused ({reason})." if reason else f"{name} resumed."
            self.hass.async_create_task(self._send_pause_notification(rule, message))
        return released

    async def _send_pause_notification(self, rule, message):
        destination = rule.get("destination") or "persistent_notification.create"
        data = {"title": "Thermostat Pro Timeline", "message": message}
        if destination.startswith("entity:notify."):
            domain, service = "notify", "send_message"
            data["entity_id"] = destination.removeprefix("entity:")
        elif destination.startswith("notify.") or destination == "persistent_notification.create":
            domain, service = destination.split(".", 1)
        else:
            return
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except Exception:
            _LOGGER.exception("Could not send Timeline pause notification to %s", destination)

    def _reset_pause_sensor_watch(self) -> None:
        if self._unsub_pause_sensor:
            try:
                self._unsub_pause_sensor()
            except Exception:
                pass
            self._unsub_pause_sensor = None
        _schedules, settings = self._get_data()
        try:
            entities = []
            eid = settings.get("pause_sensor_entity") or ""
            if settings.get("pause_sensor_enabled") and eid.startswith("binary_sensor."):
                entities.append(eid)
            rule = settings.get("alarm_pause") or {}
            if rule.get("enabled") and (rule.get("entity") or "").startswith("alarm_control_panel."):
                entities.append(rule["entity"])
            entities.extend(entity for entity in (settings.get("room_pause_controls") or {}).values()
                            if isinstance(entity, str) and entity.startswith(("input_boolean.", "binary_sensor.", "switch.")))
            if not entities:
                self._last_pause_sensor_on = None
                return

            # Prime last state
            self._last_pause_sensor_on = self._pause_sensor_on(settings)

            @callback
            def _ch(event):
                try:
                    now_on = self._pause_sensor_on(settings)
                except Exception:
                    return
                released = self._refresh_pause_state()
                global_change = now_on != self._last_pause_sensor_on
                if not released and not global_change:
                    return
                self._last_pause_sensor_on = now_on

                async def _handle() -> None:
                    # When pausing: just reschedule (cancels timers).
                    # When resuming: reconcile once and schedule.
                    if now_on:
                        await self._schedule_next()
                        return
                    if global_change:
                        await self._maybe_apply_now(force=True, reconcile=True)
                    else:
                        for room in released:
                            await self._apply_room_now(room)
                    await self._maybe_control_boiler(force=True)
                    await self._schedule_next()

                self.hass.async_create_task(_handle())

            self._unsub_pause_sensor = async_track_state_change_event(self.hass, entities, _ch)
        except Exception:
            self._unsub_pause_sensor = None
            self._last_pause_sensor_on = None

    @staticmethod
    def _f_to_c(v: float) -> float:
        return (float(v) - 32.0) * 5.0 / 9.0

    def _boiler_target_c(self, eid, schedules, settings, now_min):
        if settings.get("boiler_manual_targets"):
            primary = eid
            for room, members in (settings.get("merges") or {}).items():
                if eid in members:
                    primary = room
                    break
            hold = (settings.get("room_pause") or {}).get(primary) or {}
            if hold.get("source") == "manual_target" and (hold.get("until_ms") or 0) > time.time() * 1000:
                target = hold.get("target_c")
                if isinstance(target, (int, float)):
                    return target
        target = self._desired_for(eid, schedules, settings, now_min)
        return self._stored_setpoint_c(target, settings) if target is not None else None

    async def _maybe_control_boiler(self, force: bool = False) -> None:
        """Control boiler switch (switch.* or input_boolean.*).

        New (schedule-driven) mode:
        - ON if any included room current temp is below its desired schedule temp minus boiler_on_offset.
        - OFF when all included rooms are at/above desired schedule temp plus boiler_off_offset.

        Offsets are stored as °C deltas (independent of HA display unit).

        Backwards compat:
        - If schedule-driven keys are not present, fall back to legacy boiler sensor min/max logic.
        """
        try:
            if not self._auto_apply_enabled():
                return
            _schedules, settings = self._get_data()
            if not bool(settings.get("boiler_enabled")):
                return

            use_schedule_mode = (
                ("boiler_rooms" in settings)
                or ("boiler_on_offset" in settings)
                or ("boiler_off_offset" in settings)
                or ("boiler_multi_enabled" in settings)
                or ("boiler_room_settings" in settings)
            )

            if use_schedule_mode:
                schedules, settings = self._get_data()
                if not isinstance(schedules, dict):
                    return

                # HA display unit for climate attributes
                def _ha_is_f() -> bool:
                    try:
                        u = self.hass.config.units.temperature_unit
                        return u == UnitOfTemperature.FAHRENHEIT or "F" in str(u).upper()
                    except Exception:
                        return False

                ha_is_f = _ha_is_f()

                def _to_c_from_ha(val_ha: float) -> float:
                    return _f_to_c(val_ha) if ha_is_f else float(val_ha)

                try:
                    on_offset_c = float(settings.get("boiler_on_offset", 0.0) or 0.0)
                except Exception:
                    on_offset_c = 0.0
                try:
                    off_offset_c = float(settings.get("boiler_off_offset", 0.0) or 0.0)
                except Exception:
                    off_offset_c = 0.0

                # Multi-boiler mode
                if bool(settings.get("boiler_multi_enabled")):
                    room_cfgs = settings.get("boiler_room_settings")
                    if not isinstance(room_cfgs, dict):
                        return

                    def _clamp_offset(v):
                        try:
                            n = float(v)
                            return max(-10.0, min(10.0, n))
                        except Exception:
                            return None

                    groups = {}
                    for eid, rc in room_cfgs.items():
                        try:
                            if not (isinstance(eid, str) and eid.startswith("climate.")):
                                continue
                            if not (isinstance(rc, dict) and bool(rc.get("enabled"))):
                                continue
                            sw = str(rc.get("switch") or "").strip()
                            if not sw:
                                continue
                            if "." not in sw:
                                dom = str(rc.get("switch_domain") or "").strip().lower()
                                if dom in ("switch", "input_boolean"):
                                    sw = f"{dom}.{sw}"
                            if "." not in sw:
                                continue
                            sw_domain = sw.split(".", 1)[0]
                            if sw_domain not in ("switch", "input_boolean"):
                                continue
                            on_off = _clamp_offset(rc.get("on_offset"))
                            off_off = _clamp_offset(rc.get("off_offset"))
                            entry = {
                                "eid": eid,
                                "on_off": on_off if on_off is not None else on_offset_c,
                                "off_off": off_off if off_off is not None else off_offset_c,
                            }
                            groups.setdefault(sw, []).append(entry)
                        except Exception:
                            continue

                    if not groups:
                        return

                    now_min = self._now_min()
                    for sw, rooms in groups.items():
                        try:
                            if not rooms:
                                continue
                            st_sw = self.hass.states.get(sw)
                            cur = str(st_sw.state).lower().strip() if st_sw else ""

                            any_below = False
                            all_above = True
                            any_seen = False
                            any_unknown = False

                            for r in rooms:
                                try:
                                    if self._summer_off(r["eid"], settings) or self._block_mode(r["eid"], schedules, settings, now_min) in ("off", "cool", "fan_only", "dry"):
                                        any_seen = True
                                        continue
                                    desired_c = self._boiler_target_c(r["eid"], schedules, settings, now_min)
                                    if desired_c is None:
                                        any_unknown = True
                                        continue
                                    st = self.hass.states.get(r["eid"])
                                    if not st:
                                        any_unknown = True
                                        continue
                                    attrs = st.attributes or {}
                                    cur_ha = attrs.get("current_temperature")
                                    if cur_ha is None:
                                        cur_ha = attrs.get("temperature")
                                    if cur_ha is None:
                                        any_unknown = True
                                        continue
                                    cur_c = _to_c_from_ha(float(cur_ha))
                                    any_seen = True
                                    if cur_c < (float(desired_c) - float(r.get("on_off", on_offset_c))):
                                        any_below = True
                                        all_above = False
                                        break
                                    if cur_c < (float(desired_c) + float(r.get("off_off", off_offset_c))):
                                        all_above = False
                                except Exception:
                                    any_unknown = True
                                    continue

                            if not any_seen:
                                continue

                            want = None
                            if any_below:
                                want = "on"
                            else:
                                if any_unknown:
                                    continue
                                if all_above:
                                    want = "off"
                                else:
                                    continue

                            if want == "on" and cur == "on":
                                continue
                            if want == "off" and cur == "off":
                                continue

                            sw_domain = sw.split(".", 1)[0]
                            if sw_domain not in ("switch", "input_boolean"):
                                continue
                            await self.hass.services.async_call(
                                sw_domain,
                                "turn_on" if want == "on" else "turn_off",
                                {"entity_id": sw},
                                blocking=False,
                            )
                        except Exception:
                            continue
                    return

                # Single-boiler mode
                sw = settings.get("boiler_switch")
                if not isinstance(sw, str) or "." not in sw:
                    return
                sw_domain = sw.split(".", 1)[0]
                if sw_domain not in ("switch", "input_boolean"):
                    return

                # Determine current boiler state up-front (used by single mode)
                st_sw = self.hass.states.get(sw)
                cur = str(st_sw.state).lower().strip() if st_sw else ""

                merges = settings.get("merges") or {}
                rooms = None
                br = settings.get("boiler_rooms")
                if isinstance(br, list):
                    rooms = [str(x).strip() for x in br if str(x).strip()]
                    if len(rooms) == 0:
                        return
                if rooms is None:
                    rooms = sorted(list(self._all_targets(schedules, merges if isinstance(merges, dict) else {})))

                now_min = self._now_min()
                any_below = False
                all_above = True
                compared = 0
                missing = 0

                for eid in rooms:
                    try:
                        if not (isinstance(eid, str) and eid.startswith("climate.")):
                            missing += 1
                            continue

                        if self._summer_off(eid, settings) or self._block_mode(eid, schedules, settings, now_min) in ("off", "cool", "fan_only", "dry"):
                            compared += 1
                            continue
                        desired_c = self._boiler_target_c(eid, schedules, settings, now_min)
                        if desired_c is None:
                            missing += 1
                            continue

                        st = self.hass.states.get(eid)
                        if not st:
                            missing += 1
                            continue

                        attrs = st.attributes or {}
                        cur_ha = attrs.get("current_temperature")
                        if cur_ha is None:
                            # some devices only expose "temperature"
                            cur_ha = attrs.get("temperature")
                        if cur_ha is None:
                            missing += 1
                            continue
                        cur_c = _to_c_from_ha(float(cur_ha))

                        compared += 1
                        if cur_c < (float(desired_c) - on_offset_c):
                            any_below = True
                            all_above = False
                        elif cur_c < (float(desired_c) + off_offset_c):
                            all_above = False
                    except Exception:
                        missing += 1
                        continue

                if compared <= 0:
                    return

                want = None
                if any_below:
                    want = "on"
                else:
                    # Conservative OFF: require complete data for all included rooms.
                    if missing > 0:
                        return
                    if all_above:
                        want = "off"
                    else:
                        return

                if want == "on" and cur == "on":
                    return
                if want == "off" and cur == "off":
                    return

                await self.hass.services.async_call(
                    sw_domain,
                    "turn_on" if want == "on" else "turn_off",
                    {"entity_id": sw},
                    blocking=False,
                )
                return

            # ---- Legacy mode (sensor min/max hysteresis) ----
            sens = settings.get("boiler_temp_sensor")
            if not isinstance(sens, str) or "." not in sens:
                return

            st_sens = self.hass.states.get(sens)
            if not st_sens:
                return
            try:
                raw = float(st_sens.state)
            except Exception:
                return

            unit = str(settings.get("temp_unit") or "C").upper()
            bmin_raw = settings.get("boiler_min_temp")
            bmax_raw = settings.get("boiler_max_temp")

            if bmin_raw is None:
                min_c = 20.0
            else:
                min_v = float(bmin_raw)
                min_c = self._f_to_c(min_v) if unit == "F" else min_v

            if bmax_raw is None:
                max_c = 25.0
            else:
                max_v = float(bmax_raw)
                max_c = self._f_to_c(max_v) if unit == "F" else max_v

            lo = min(min_c, max_c)
            hi = max(min_c, max_c)

            val_c = raw
            try:
                u = st_sens.attributes.get("unit_of_measurement")
                if isinstance(u, str) and ("°F" in u or u.strip().upper() == "F"):
                    val_c = self._f_to_c(raw)
            except Exception:
                pass

            want = None
            if val_c < lo:
                want = "on"
            elif val_c > hi:
                want = "off"
            else:
                return

            if want == "on" and cur == "on":
                return
            if want == "off" and cur == "off":
                return

            await self.hass.services.async_call(
                sw_domain,
                "turn_on" if want == "on" else "turn_off",
                {"entity_id": sw},
                blocking=False,
            )
        except Exception:
            # Boiler control must never interfere with normal schedule apply
            return

    def _reset_person_watch(self):
        # Share one listener between household rules and linked rooms.
        if self._unsub_persons:
            self._unsub_persons()
            self._unsub_persons = None
        schedules, settings = self._get_data()
        away = settings.get("away") or {}
        household = set(away.get("persons") or []) if away.get("enabled") or away.get("advanced_enabled") else set()
        assignments = {room: self._room_person(settings, room) for room in schedules}
        persons = household | {person for person in assignments.values() if person}
        if persons:
            async def changed(event):
                before, after = event.data.get("old_state"), event.data.get("new_state")
                if before and after and before.state == after.state:
                    return
                entity = event.data["entity_id"]
                targets = set()
                merges = settings.get("merges") or {}
                for room, person in assignments.items():
                    if person == entity or (not person and entity in household):
                        targets.update([room, *merges.get(room, [])])
                await self._maybe_apply_now(force=True, reconcile=True, only_targets=targets)
                await self._maybe_control_boiler(force=True)
                await self._schedule_next()
            self._unsub_persons = async_track_state_change_event(self.hass, sorted(persons), changed)

    def _entity_has_boundary_now(self, row: dict, now_min: int, primary=None) -> bool:
        """Return True if the entity has a block boundary at (or just before) now.

        The timer intentionally schedules a few seconds/minutes past the exact
        boundary to avoid immediate execution collisions. That means the check
        here must tolerate a small offset, otherwise we miss the boundary and
        never apply. We therefore consider the current minute and the previous
        minute as being "at the boundary".
        """
        try:
            _s, settings = self._get_data()
            blocks = self._effective_blocks_today(row, settings, primary)
            # allow a 1‑minute grace window (handle wraparound at midnight)
            prev_min = (now_min - 1) % 1440
            for b in blocks:
                try:
                    s = int(b.get("startMin", -1))
                    e = int(b.get("endMin", -1))
                    if s in (now_min, prev_min) or e in (now_min, prev_min):
                        return True
                except Exception:
                    continue
        except Exception:
            pass
        return False

    async def _apply_setpoint(self, eid: str, desired: float, block_mode=None) -> bool:
        """Apply desired setpoint robustly across HVAC modes.

        Strategy:
        - If device exposes range (target_temp_low/high) and mode is heat_cool/auto, set a band around desired.
        - If preset supports a manual/hold, switch to it first.
        - If current mode is off/dry/fan_only, try switching to heat, else cool.
        - Fallback to single temperature set.
        """
        # Reset per-call so a previous voluntary skip doesn't leak into an
        # unrelated later call (e.g. for a different entity or a genuine retry).
        self._last_apply_skipped_voluntarily = False
        try:
            # Store contract: temperatures are canonical °C.
            # Backwards compat: older clients may have stored °F when temp_unit == 'F'.
            try:
                schedules, settings = self._get_data()
            except Exception:
                settings = {}
                schedules = {}

            # Per-room "Enable schedule updates" toggle: when disabled for this
            # room, the schedule keeps being tracked/stored but nothing is ever
            # pushed to the actual entity (no set_temperature, set_hvac_mode,
            # turn_on, or input_number.set_value). Applies to both climate and
            # input_number rooms. Defaults to enabled when the key is absent,
            # so existing configs keep behaving exactly as before this change.
            try:
                apply_map = settings.get("apply_enabled") or {}
                primary_for_apply = eid
                if isinstance(apply_map, dict) and eid not in apply_map:
                    merges = settings.get("merges") or {}
                    if isinstance(merges, dict):
                        for p, lst in merges.items():
                            try:
                                if eid in (lst or []):
                                    primary_for_apply = p
                                    break
                            except Exception:
                                continue
                apply_enabled = True
                if isinstance(apply_map, dict) and primary_for_apply in apply_map:
                    apply_enabled = bool(apply_map.get(primary_for_apply))
                # Normal schedule application is diagnostic, not a warning.
                _LOGGER.debug(
                    "ThermostatTimeline apply_setpoint: eid=%s desired=%.2f primary=%s apply_enabled=%s",
                    eid, desired, primary_for_apply, apply_enabled,
                )
                if not apply_enabled:
                    _LOGGER.debug("ThermostatTimeline apply_setpoint: SKIPPED (apply_enabled=False) for %s", eid)
                    # Mark this as a voluntary skip (not a real failure) so callers
                    # like _maybe_apply_now can avoid logging a misleading
                    # "Auto-apply failed" warning for something that worked exactly
                    # as configured.
                    self._last_apply_skipped_voluntarily = True
                    return False
            except Exception:
                # Never let this optional gate block a legitimate apply on error.
                pass

            # Per-room pause: temporary suppression independent of the global
            # pause_indef/pause_until_ms fields. Mirrors the same semantics
            # (indefinite, or a timed until_ms in the future) but scoped to a
            # single room via settings["room_pause"][primary_eid]. Uses the
            # same primary-entity resolution as apply_enabled above so a
            # merged/secondary entity correctly inherits its room's pause.
            try:
                if self._room_control_paused(settings, primary_for_apply):
                    self._last_apply_skipped_voluntarily = True
                    return False
                room_pause_map = settings.get("room_pause") or {}
                entry = room_pause_map.get(primary_for_apply) if isinstance(room_pause_map, dict) else None
                if isinstance(entry, dict):
                    is_indef = bool(entry.get("indef"))
                    until_ms = entry.get("until_ms")
                    now_ms = time.time() * 1000.0
                    is_timed_active = False
                    try:
                        is_timed_active = float(until_ms) > now_ms
                    except (TypeError, ValueError):
                        is_timed_active = False
                    if is_indef or is_timed_active:
                        _LOGGER.debug(
                            "ThermostatTimeline apply_setpoint: SKIPPED (room_pause active) for %s (primary=%s)",
                            eid, primary_for_apply,
                        )
                        self._last_apply_skipped_voluntarily = True
                        return False
            except Exception:
                # Never let this optional gate block a legitimate apply on error.
                pass

            air = self.hass.data.get(DOMAIN, {}).get("room_air") if settings.get("air_rooms") else None
            if air and self._instance_id + "/" + primary_for_apply in air.held:
                self._last_apply_skipped_voluntarily = True
                return False

            # Optional: for some thermostats we need to send a climate.turn_on command as well.
            # This is configured per primary room entity (merged entities inherit the primary room setting).
            do_turn_on = False
            turn_on_order = "before"  # 'before' | 'after'
            turn_on_delay_s = 1.0
            if isinstance(eid, str) and eid.startswith("climate."):
                try:
                    merges = settings.get("merges") or {}
                    primary = None
                    if isinstance(schedules, dict) and eid in schedules:
                        primary = eid
                    else:
                        for p, lst in (merges.items() if isinstance(merges, dict) else []):
                            try:
                                if eid in (lst or []):
                                    primary = p
                                    break
                            except Exception:
                                continue
                    if primary is None:
                        primary = eid

                    cfg_map = settings.get("turn_on") or {}
                    cfg = cfg_map.get(primary) if isinstance(cfg_map, dict) else None
                    if isinstance(cfg, dict):
                        do_turn_on = bool(cfg.get("enabled"))
                        o = str(cfg.get("order") or "before").lower().strip()
                        turn_on_order = "after" if o == "after" else "before"
                    # Allow optional global delay override (seconds)
                    try:
                        v = float(settings.get("turn_on_delay_s", turn_on_delay_s))
                        # Keep it short and safe
                        turn_on_delay_s = max(0.0, min(5.0, v))
                    except Exception:
                        turn_on_delay_s = 1.0
                except Exception:
                    do_turn_on = False

            async def _turn_on_and_delay() -> None:
                if not (do_turn_on and isinstance(eid, str) and eid.startswith("climate.")):
                    return
                try:
                    # blocking=True so ServiceNotSupported (e.g. room thermostats
                    # that only support set_temperature) is actually caught here
                    # instead of surfacing as an unhandled error in the HA log.
                    await self.hass.services.async_call("climate", "turn_on", {"entity_id": eid}, blocking=True)
                except Exception:
                    return
                try:
                    if turn_on_delay_s:
                        await asyncio.sleep(turn_on_delay_s)
                except Exception:
                    return

            ha_is_f = self._ha_uses_fahrenheit()

            def _to_ha_from_c(val_c: float) -> float:
                return _c_to_f(val_c) if ha_is_f else float(val_c)

            desired_c = self._stored_setpoint_c(desired, settings or {})

            st = self.hass.states.get(eid)
            if not st:
                return False
            # input_number support: set value directly (no HVAC modes/presets)
            if isinstance(eid, str) and eid.startswith("input_number."):
                attrs = st.attributes or {}
                min_v = attrs.get("min")
                max_v = attrs.get("max")

                # input_number min/max are in HA's unit system
                val = float(_to_ha_from_c(desired_c))
                try:
                    if isinstance(min_v, (int, float)):
                        val = max(val, float(min_v))
                    if isinstance(max_v, (int, float)):
                        val = min(val, float(max_v))
                except Exception:
                    pass
                await self.hass.services.async_call(
                    "input_number", "set_value", {"entity_id": eid, "value": float(val)}, blocking=False
                )
                return True
            attrs = st.attributes or {}
            hvac_mode = str(attrs.get("hvac_mode", st.state)).lower()
            hvac_modes = [str(x).lower() for x in (attrs.get("hvac_modes") or [])]
            preset_mode = str(attrs.get("preset_mode", "") or "").lower()
            preset_modes = [str(x).lower() for x in (attrs.get("preset_modes") or [])]
            def _clamp_c(val_c: float) -> float:
                return self._clamp_climate_setpoint_c(val_c, attrs, ha_is_f)

            if block_mode:
                do_turn_on = False
                if block_mode != "temperature_only":
                    if block_mode not in hvac_modes:
                        self._last_apply_skipped_voluntarily = True
                        return False
                    if hvac_mode != block_mode:
                        await self.hass.services.async_call("climate", "set_hvac_mode",
                            {"entity_id": eid, "hvac_mode": block_mode}, blocking=True)
                    hvac_mode = block_mode
                    if block_mode in ("off", "fan_only", "dry"):
                        return True

            # If preset has a manual/hold and not active, switch to it
            try:
                want_preset = None
                for cand in ("manual", "hold"):
                    if cand in preset_modes:
                        want_preset = cand
                        break
                if not block_mode and want_preset and preset_mode != want_preset:
                    await self.hass.services.async_call(
                        "climate", "set_preset_mode", {"entity_id": eid, "preset_mode": want_preset}, blocking=False
                    )
            except Exception:
                pass

            # If in a mode that ignores temperature, try switching to a workable one.
            #
            # BUGFIX: this used to run unconditionally whenever hvac_mode was
            # off/dry/fan_only, forcing climate.set_hvac_mode to heat/cool even
            # when the user had "Send turn_on command" (do_turn_on) disabled for
            # this room. That silently turned entities back ON (e.g. Versatile
            # Thermostat) after a manual OFF, even though set_temperature alone
            # does not require a mode change on such integrations. It is now
            # gated on do_turn_on, and only fires here when turn_on_order is
            # "before" — the "after" case is handled once the setpoint has
            # actually been sent, mirroring the existing turn_on/turn_off calls
            # further down.
            mode_ignores_setpoint = hvac_mode in ("off", "dry", "fan_only")
            try:
                if mode_ignores_setpoint and do_turn_on and turn_on_order == "before":
                    new_mode = None
                    if "heat" in hvac_modes:
                        new_mode = "heat"
                    elif "cool" in hvac_modes:
                        new_mode = "cool"
                    if new_mode:
                        await self.hass.services.async_call(
                            "climate", "set_hvac_mode", {"entity_id": eid, "hvac_mode": new_mode}, blocking=False
                        )
                        hvac_mode = new_mode
            except Exception:
                pass

            async def _mode_after_if_needed() -> None:
                if not (mode_ignores_setpoint and do_turn_on and turn_on_order == "after"):
                    return
                try:
                    new_mode = None
                    if "heat" in hvac_modes:
                        new_mode = "heat"
                    elif "cool" in hvac_modes:
                        new_mode = "cool"
                    if new_mode:
                        await self.hass.services.async_call(
                            "climate", "set_hvac_mode", {"entity_id": eid, "hvac_mode": new_mode}, blocking=False
                        )
                except Exception:
                    pass

            # Decide whether to use range or single setpoint
            has_low = isinstance(attrs.get("target_temp_low"), (int, float)) or ("target_temp_low" in attrs)
            has_high = isinstance(attrs.get("target_temp_high"), (int, float)) or ("target_temp_high" in attrs)
            use_range = (hvac_mode in ("heat_cool", "auto")) and has_low and has_high

            if use_range:
                # Build a narrow band around desired
                band = 1.0
                try:
                    # Allow global override via settings.range_band_c
                    _s, settings = self._get_data()
                    band = float(settings.get("range_band_c", 1.0))
                except Exception:
                    pass
                half = max(0.2, band / 2.0)
                low_c = _clamp_c(desired_c - half)
                high_c = _clamp_c(desired_c + half)
                if high_c <= low_c:
                    # Ensure valid ordering
                    high_c = min(_clamp_c(low_c + 0.5), _clamp_c(desired_c + 0.5))
                data = {
                    "entity_id": eid,
                    "target_temp_low": float(_to_ha_from_c(low_c)),
                    "target_temp_high": float(_to_ha_from_c(high_c)),
                }
                if turn_on_order == "before":
                    await _turn_on_and_delay()
                await self.hass.services.async_call("climate", "set_temperature", data, blocking=False)
                await _mode_after_if_needed()
                if turn_on_order == "after":
                    # Delay should be between set_temp and turn_on
                    try:
                        if turn_on_delay_s:
                            await asyncio.sleep(turn_on_delay_s)
                    except Exception:
                        pass
                    try:
                        if do_turn_on:
                            await self.hass.services.async_call("climate", "turn_on", {"entity_id": eid}, blocking=True)
                    except Exception:
                        pass
                return True

            # Fallback: single temperature
            data = {"entity_id": eid, "temperature": float(_to_ha_from_c(_clamp_c(desired_c)))}
            if turn_on_order == "before":
                await _turn_on_and_delay()
            await self.hass.services.async_call("climate", "set_temperature", data, blocking=False)
            await _mode_after_if_needed()
            if turn_on_order == "after":
                try:
                    if turn_on_delay_s:
                        await asyncio.sleep(turn_on_delay_s)
                except Exception:
                    pass
                try:
                    if do_turn_on:
                        await self.hass.services.async_call("climate", "turn_on", {"entity_id": eid}, blocking=False)
                except Exception:
                    pass
            return True
        except Exception:
            return False


class MultiInstanceAutoApplyManager:
    """Run auto-apply/boiler control for all known instance_id namespaces.

    This makes the card's "Configuration ID" feature work fully in the background:
    each instance gets its own timers/watchers and runs independently.
    """

    def __init__(self, hass: HomeAssistant):
        self.hass = hass
        self._managers: dict[str, AutoApplyManager] = {}
        self._unsub = None

    def get(self, instance_id: str) -> AutoApplyManager | None:
        try:
            return self._managers.get(_norm_instance_id(instance_id))
        except Exception:
            return None

    async def async_start(self) -> None:
        await self._sync()

        @callback
        def _on_update():
            # New instances can appear via set_store; ensure they get background managers.
            self.hass.async_create_task(self._sync())

        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_update)

    async def _sync(self) -> None:
        try:
            _ensure_instances_loaded(self.hass)
            d = self.hass.data.get(DOMAIN, {})
            instances = d.get("instances") if isinstance(d.get("instances"), dict) else {}
            active_iid = _norm_instance_id(
                d.get("active_instance_id") or "default"
            )
            _LOGGER.debug(
                "ThermostatTimeline MULTI SYNC DATA: active=%s instances=%s",
                d.get("active_instance_id"),
                list(instances.keys()),
            )
            for iid in (instances.keys() if isinstance(instances, dict) else []):
                try:
                    iidn = _norm_instance_id(iid)

                    # Only the active Timeline instance is allowed to drive thermostats.
                    if iidn != active_iid:
                        continue

                    if iidn in self._managers:
                        continue

                    mgr = AutoApplyManager(self.hass, instance_id=iidn)
                    self._managers[iidn] = mgr
                    await mgr.async_start()

                except Exception:
                    _LOGGER.exception(
                        "ThermostatTimeline MULTI SYNC manager failed for iid=%s",
                        iid if 'iid' in locals() else '?',
                    )
                    continue
            # Expose for other components
            d["instance_managers"] = self._managers
        except Exception:
            _LOGGER.exception("ThermostatTimeline MULTI SYNC FAILED")
            return


class MultiInstanceOpenWindowManager:
    """Run Open Window Detection independently per instance."""

    def __init__(self, hass: HomeAssistant, apply_multi: MultiInstanceAutoApplyManager, *, entry: ConfigEntry):
        self.hass = hass
        self._entry = entry
        self._apply_multi = apply_multi
        self._managers: dict[str, OpenWindowManager] = {}
        self._unsub = None

    def get(self, instance_id: str) -> 'OpenWindowManager' | None:
        try:
            return self._managers.get(_norm_instance_id(instance_id))
        except Exception:
            return None

    async def async_start(self) -> None:
        await self._sync()

        @callback
        def _on_update():
            self.hass.async_create_task(self._sync())

        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_update)

    async def _sync(self) -> None:
        try:
            _ensure_instances_loaded(self.hass)
            d = self.hass.data.get(DOMAIN, {})
            instances = d.get("instances") if isinstance(d.get("instances"), dict) else {}
            for iid in (instances.keys() if isinstance(instances, dict) else []):
                try:
                    iidn = _norm_instance_id(iid)
                    if iidn in self._managers:
                        continue
                    mgr = self._apply_multi.get(iidn)
                    if not mgr:
                        continue
                    owd = OpenWindowManager(self.hass, apply_mgr=mgr, instance_id=iidn, entry=self._entry)
                    self._managers[iidn] = owd
                    await owd.async_start()
                except Exception:
                    continue
            d["open_window_managers"] = self._managers
        except Exception:
            return


class OpenWindowManager:
    """Background Open Window Detection.

    Uses settings.open_window from the shared store.
    """

    def __init__(self, hass: HomeAssistant, apply_mgr: AutoApplyManager, instance_id: str = "default", *, entry: ConfigEntry):
        self.hass = hass
        self._entry = entry
        self._mgr = apply_mgr
        self._instance_id = _norm_instance_id(instance_id)
        self._unsub = None
        self._room_sensors: dict[str, list[str]] = {}
        self._open_delay_s: int = 0
        self._close_delay_s: int = 0
        self._room_tasks: dict[tuple[str, str], asyncio.Task] = {}  # (room, kind)
        self._suspended_entities: set[str] = set()

    def is_entity_suspended(self, eid: str) -> bool:
        try:
            return isinstance(eid, str) and eid in self._suspended_entities
        except Exception:
            return False

    def _settings(self) -> dict:
        try:
            d = self.hass.data.get(DOMAIN, {}) or {}
            insts = d.get("instances") if isinstance(d.get("instances"), dict) else None
            if isinstance(insts, dict):
                inst = insts.get(self._instance_id)
                if isinstance(inst, dict):
                    s = inst.get("settings")
                    if isinstance(s, dict):
                        return s
        except Exception:
            pass
        return (self.hass.data.get(DOMAIN, {}) or {}).get("settings", {}) or {}

    def _enabled(self, settings: dict | None = None) -> bool:
        try:
            settings = settings if isinstance(settings, dict) else self._settings()
            ow = settings.get("open_window") or {}
            if not (isinstance(ow, dict) and bool(ow.get("enabled"))):
                return False
            # Only run when background control is active
            if not bool(settings.get("auto_apply_enabled")):
                return False
            if AutoApplyManager._alarm_paused(self.hass, settings):
                return False
            # Respect pause via binary sensor
            try:
                if bool(settings.get("pause_sensor_enabled")):
                    eid = str(settings.get("pause_sensor_entity") or "").strip()
                    if eid and eid.startswith("binary_sensor."):
                        st = self.hass.states.get(eid)
                        if str(st.state if st else "").lower().strip() == "on":
                            return False
            except Exception:
                pass
            # Respect pause gates
            if bool(settings.get("pause_indef")):
                return False
            pu = settings.get("pause_until_ms")
            if isinstance(pu, (int, float)):
                now_ms = dt_util.utcnow().timestamp() * 1000.0
                if float(pu) > now_ms:
                    return False
            return True
        except Exception:
            return False

    @staticmethod
    def _clamp_int(v, default: int, lo: int, hi: int) -> int:
        try:
            n = int(float(v))
        except Exception:
            n = int(default)
        return max(lo, min(hi, n))

    @staticmethod
    def _is_open_state(state: str) -> bool:
        s = str(state or "").strip().lower()
        return s in ("on", "open", "true", "1")

    def _sensor_open(self, eid: str) -> bool:
        try:
            st = self.hass.states.get(eid)
            return self._is_open_state(st.state if st else "")
        except Exception:
            return False

    def _entities_for_room(self, room_eid: str, settings: dict) -> list[str]:
        out = [room_eid]
        try:
            merges = settings.get("merges") or {}
            linked = merges.get(room_eid) or []
            if isinstance(linked, list):
                out.extend([x for x in linked if isinstance(x, str) and x])
        except Exception:
            pass
        seen = set()
        uniq = []
        for e in out:
            if e in seen:
                continue
            seen.add(e)
            uniq.append(e)
        return uniq

    def _cancel_task(self, room: str, kind: str) -> None:
        t = self._room_tasks.pop((room, kind), None)
        if t:
            try:
                t.cancel()
            except Exception:
                pass

    async def async_start(self) -> None:
        @callback
        def _on_update():
            self.hass.async_create_task(self._rebuild())
        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_update)
        await self._rebuild()

    async def _rebuild(self) -> None:
        # Unsubscribe old watcher
        try:
            if self._unsub:
                self._unsub()
                self._unsub = None
        except Exception:
            self._unsub = None

        # Cancel pending tasks
        for k, t in list(self._room_tasks.items()):
            try:
                t.cancel()
            except Exception:
                pass
        self._room_tasks.clear()

        settings = self._settings()
        ow = settings.get("open_window") or {}
        self._open_delay_s = self._clamp_int(ow.get("open_delay_min"), 2, 0, 1440) * 60
        self._close_delay_s = self._clamp_int(ow.get("close_delay_min"), 5, 0, 1440) * 60

        sensors_map = ow.get("sensors") if isinstance(ow, dict) else None
        room_sensors: dict[str, list[str]] = {}
        flat: list[str] = []
        if isinstance(sensors_map, dict):
            for room, arr in sensors_map.items():
                if not isinstance(room, str) or not room:
                    continue
                if not isinstance(arr, list) or not arr:
                    continue
                clean = [x for x in arr if isinstance(x, str) and x.startswith("binary_sensor.")]
                if not clean:
                    continue
                room_sensors[room] = clean
                flat.extend(clean)

        self._room_sensors = room_sensors

        # If disabled, resume anything we previously turned off
        if not self._enabled(settings):
            await self._resume_all(settings)
            return

        flat = sorted(set(flat))
        if flat:
            @callback
            def _ch(_event):
                self.hass.async_create_task(self._evaluate_all())
            self._unsub = async_track_state_change_event(self.hass, flat, _ch)

        await self._evaluate_all()

    async def _evaluate_all(self) -> None:
        try:
            settings = self._settings()
            if not self._enabled(settings):
                await self._resume_all(settings)
                return
            for room in list(self._room_sensors.keys()):
                await self._evaluate_room(room, settings)
        except Exception:
            return

    async def _evaluate_room(self, room: str, settings: dict) -> None:
        sensors = self._room_sensors.get(room) or []
        if not sensors:
            await self._resume_room(room, settings)
            return

        open_now = any(self._sensor_open(s) for s in sensors)
        is_susp = any(e in self._suspended_entities for e in self._entities_for_room(room, settings))

        if open_now:
            self._cancel_task(room, "resume")
            if not is_susp and (room, "suspend") not in self._room_tasks:
                self._room_tasks[(room, "suspend")] = self._entry.async_create_background_task(
                    self.hass, self._delayed_suspend(room), f"thermostat_timeline window suspend {room}",
                    eager_start=False,
                )
        else:
            self._cancel_task(room, "suspend")
            if is_susp and (room, "resume") not in self._room_tasks:
                self._room_tasks[(room, "resume")] = self._entry.async_create_background_task(
                    self.hass, self._delayed_resume(room), f"thermostat_timeline window resume {room}",
                    eager_start=False,
                )

    async def _delayed_suspend(self, room: str) -> None:
        try:
            if self._open_delay_s:
                await asyncio.sleep(self._open_delay_s)
            settings = self._settings()
            if not self._enabled(settings):
                return
            sensors = self._room_sensors.get(room) or []
            if sensors and any(self._sensor_open(s) for s in sensors):
                await self._suspend_room(room, settings)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _delayed_resume(self, room: str) -> None:
        try:
            if self._close_delay_s:
                await asyncio.sleep(self._close_delay_s)
            settings = self._settings()
            if not self._enabled(settings):
                return
            sensors = self._room_sensors.get(room) or []
            if sensors and any(self._sensor_open(s) for s in sensors):
                return
            await self._resume_room(room, settings)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _turn_climate(self, eid: str, service: str) -> None:
        """Best-effort climate.turn_on/turn_off for one entity.

        Many room thermostats (e.g. Danfoss/Devolo paired with a separate
        radiator valve) only support set_temperature/set_hvac_mode and raise
        ServiceNotSupported for turn_on/turn_off. With blocking=False (the
        previous behaviour) that exception is raised inside HA's own background
        service-call task, *after* this function's try/except has already
        returned - so it always ended up as an unhandled error in the HA log
        regardless of any wrapping try/except here. Awaiting with
        blocking=True makes the exception observable (and therefore catchable)
        at the call site, so an unsupported entity is skipped quietly instead.
        """
        if not (isinstance(eid, str) and eid.startswith("climate.")):
            return
        try:
            await self.hass.services.async_call("climate", service, {"entity_id": eid}, blocking=True)
        except Exception:
            pass

    async def _suspend_room(self, room: str, settings: dict) -> None:
        try:
            entities = self._entities_for_room(room, settings)
            for eid in entities:
                self._suspended_entities.add(eid)
            for eid in entities:
                await self._turn_climate(eid, "turn_off")
        except Exception:
            return

    async def _resume_room(self, room: str, settings: dict) -> None:
        try:
            entities = self._entities_for_room(room, settings)
            for eid in entities:
                try:
                    self._suspended_entities.discard(eid)
                except Exception:
                    pass
            for eid in entities:
                if not self._mgr._summer_off(eid, settings):
                    await self._turn_climate(eid, "turn_on")
                try:
                    await self._mgr.async_apply_entity_now(eid, reconcile=True)
                except Exception:
                    pass
        except Exception:
            return

    async def _resume_all(self, settings: dict) -> None:
        try:
            if not self._suspended_entities:
                return
            to_resume = list(self._suspended_entities)
            self._suspended_entities.clear()
            for eid in to_resume:
                if not self._mgr._summer_off(eid, settings):
                    await self._turn_climate(eid, "turn_on")
                try:
                    await self._mgr.async_apply_entity_now(eid, reconcile=True)
                except Exception:
                    pass
        except Exception:
            return


class MultiInstancePresenceSensorManager:
    """Runs PresenceSensorManager per instance for per-room presence entity delays.

    This mirrors the card's frontend presence feature in the background so
    overrides apply even when the card is closed.
    """

    def __init__(self, hass: HomeAssistant, apply_multi: MultiInstanceAutoApplyManager, *, entry: ConfigEntry):
        self.hass = hass
        self._entry = entry
        self._apply_multi = apply_multi
        self._managers: dict[str, PresenceSensorManager] = {}

    def get(self, instance_id: str) -> 'PresenceSensorManager' | None:
        try:
            return self._managers.get(_norm_instance_id(instance_id))
        except Exception:
            return None

    async def async_start(self) -> None:
        await self._sync()

        @callback
        def _on_update():
            self.hass.async_create_task(self._sync())
        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_update)

    async def _sync(self) -> None:
        try:
            _ensure_instances_loaded(self.hass)
            d = self.hass.data.get(DOMAIN, {})
            instances = d.get("instances") if isinstance(d.get("instances"), dict) else {}
            for iid in (instances.keys() if isinstance(instances, dict) else []):
                try:
                    iidn = _norm_instance_id(iid)
                    if iidn in self._managers:
                        continue
                    mgr = self._apply_multi.get(iidn)
                    if not mgr:
                        continue
                    psm = PresenceSensorManager(self.hass, apply_mgr=mgr, instance_id=iidn, entry=self._entry)
                    self._managers[iidn] = psm
                    await psm.async_start()
                except Exception:
                    continue
            d["presence_sensor_managers"] = self._managers
        except Exception:
            return


class PresenceSensorManager:
    """Background handler for simple per-room presence sensors with ON/OFF delays."""

    def __init__(self, hass: HomeAssistant, apply_mgr: AutoApplyManager, instance_id: str = "default", *, entry: ConfigEntry):
        self.hass = hass
        self._entry = entry
        self._mgr = apply_mgr
        self._instance_id = _norm_instance_id(instance_id)
        self._unsub = None
        self._room_sensor: dict[str, str] = {}
        self._delays_s: dict[str, tuple[int, int]] = {}  # room -> (on_s, off_s)
        self._tasks: dict[tuple[str, str], asyncio.Task] = {}  # (room, kind)

    def _settings(self) -> dict:
        try:
            d = self.hass.data.get(DOMAIN, {}) or {}
            insts = d.get("instances") if isinstance(d.get("instances"), dict) else None
            if isinstance(insts, dict):
                inst = insts.get(self._instance_id)
                if isinstance(inst, dict):
                    s = inst.get("settings")
                    if isinstance(s, dict):
                        return s
        except Exception:
            pass
        return (self.hass.data.get(DOMAIN, {}) or {}).get("settings", {}) or {}

    def _enabled(self, settings: dict | None = None) -> bool:
        try:
            settings = settings if isinstance(settings, dict) else self._settings()
            if not bool(settings.get("presence_sensor_enabled")):
                return False
            if not bool(settings.get("auto_apply_enabled")):
                return False
            if AutoApplyManager._alarm_paused(self.hass, settings):
                return False
            # Respect pause via sensor and pause gates
            try:
                if bool(settings.get("pause_sensor_enabled")):
                    eid = str(settings.get("pause_sensor_entity") or "").strip()
                    if eid and eid.startswith("binary_sensor."):
                        st = self.hass.states.get(eid)
                        if str(st.state if st else "").lower().strip() == "on":
                            return False
            except Exception:
                pass
            if bool(settings.get("pause_indef")):
                return False
            pu = settings.get("pause_until_ms")
            if isinstance(pu, (int, float)):
                now_ms = dt_util.utcnow().timestamp() * 1000.0
                if float(pu) > now_ms:
                    return False
            return True
        except Exception:
            return False

    async def async_start(self) -> None:
        @callback
        def _on_update():
            self.hass.async_create_task(self._rebuild())
        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_update)
        await self._rebuild()

    def _cancel_task(self, room: str, kind: str) -> None:
        t = self._tasks.pop((room, kind), None)
        if t:
            try:
                t.cancel()
            except Exception:
                pass

    async def _rebuild(self) -> None:
        # Unsubscribe previous watchers and cancel tasks
        try:
            if self._unsub:
                self._unsub()
                self._unsub = None
        except Exception:
            self._unsub = None
        for k, t in list(self._tasks.items()):
            try:
                t.cancel()
            except Exception:
                pass
        self._tasks.clear()

        settings = self._settings()
        if not self._enabled(settings):
            return

        # Build maps
        rooms_list = settings.get("entities") or []
        pmap = settings.get("presence_sensors") or {}
        dmap = settings.get("presence_sensor_delays") or {}
        room_sensor: dict[str, str] = {}
        delays_s: dict[str, tuple[int, int]] = {}
        flat: list[str] = []
        if isinstance(pmap, dict):
            for room in (rooms_list if isinstance(rooms_list, list) else []):
                try:
                    if not isinstance(room, str) or not room:
                        continue
                    s_eid = str(pmap.get(room) or "").strip()
                    if not s_eid or not s_eid.startswith("binary_sensor."):
                        continue
                    room_sensor[room] = s_eid
                    flat.append(s_eid)
                    # delays stored in seconds by the editor
                    cfg = dmap.get(room) if isinstance(dmap, dict) else None
                    on_s = int(float(cfg.get("on_s", 180))) if isinstance(cfg, dict) else 180
                    off_s = int(float(cfg.get("off_s", 180))) if isinstance(cfg, dict) else 180
                    on_s = max(0, on_s)
                    off_s = max(0, off_s)
                    delays_s[room] = (on_s, off_s)
                except Exception:
                    continue
        self._room_sensor = room_sensor
        self._delays_s = delays_s

        if not flat:
            return

        @callback
        def _ch(event):
            try:
                eid = str(event.data.get("entity_id") or "")
                # Find the room for this sensor
                for room, se in list(self._room_sensor.items()):
                    if se == eid:
                        ns = event.data.get("new_state")
                        s = str(ns.state if ns else "").lower().strip()
                        self.hass.async_create_task(self._schedule_room(room, s))
            except Exception:
                return

        self._unsub = async_track_state_change_event(self.hass, sorted(set(flat)), _ch)

        # Initial evaluation: if sensors already stable past delay, apply now
        try:
            for room, se in self._room_sensor.items():
                st = self.hass.states.get(se)
                if not st:
                    continue
                s = str(st.state or "").lower().strip()
                try:
                    changed = st.last_changed
                    if hasattr(changed, "timestamp"):
                        age_s = max(0.0, (dt_util.utcnow() - changed).total_seconds())
                    else:
                        age_s = 0.0
                except Exception:
                    age_s = 0.0
                on_s, off_s = self._delays_s.get(room, (180, 180))
                need = on_s if s == "on" else off_s
                if age_s >= need:
                    # Apply immediately based on current state
                    self.hass.async_create_task(self._mgr._maybe_apply_now(force=True))
                elif s in ("on", "off"):
                    await self._schedule_room(room, s, age_s)
        except Exception:
            pass

    async def _schedule_room(self, room: str, state: str, age_s: float = 0) -> None:
        try:
            on_s, off_s = self._delays_s.get(room, (180, 180))
            if state not in ("on", "off"):
                self._cancel_task(room, "on")
                self._cancel_task(room, "off")
                if room in (self._settings().get("vacancy_offsets_c") or {}):
                    await self._mgr._maybe_apply_now(force=True)
                return
            if state == "on":
                self._cancel_task(room, "off")
                if (room, "on") in self._tasks:
                    return
                async def _fire_on():
                    try:
                        if on_s:
                            await asyncio.sleep(max(0, on_s - age_s))
                        # still on?
                        se = self._room_sensor.get(room)
                        st = self.hass.states.get(se) if se else None
                        if str(st.state if st else "").lower().strip() != "on":
                            return
                        await self._mgr._maybe_apply_now(force=True)
                        await self._mgr._schedule_next()
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        return
                    finally:
                        if self._tasks.get((room, "on")) is asyncio.current_task():
                            self._tasks.pop((room, "on"), None)
                self._tasks[(room, "on")] = self._entry.async_create_background_task(
                    self.hass, _fire_on(), f"thermostat_timeline presence on {room}",
                    eager_start=False,
                )
            elif state == "off":
                self._cancel_task(room, "on")
                if (room, "off") in self._tasks:
                    return
                async def _fire_off():
                    try:
                        if off_s:
                            await asyncio.sleep(max(0, off_s - age_s))
                        se = self._room_sensor.get(room)
                        st = self.hass.states.get(se) if se else None
                        if str(st.state if st else "").lower().strip() != "off":
                            return
                        await self._mgr._maybe_apply_now(force=True)
                        await self._mgr._schedule_next()
                    except asyncio.CancelledError:
                        return
                    except Exception:
                        return
                    finally:
                        if self._tasks.get((room, "off")) is asyncio.current_task():
                            self._tasks.pop((room, "off"), None)
                self._tasks[(room, "off")] = self._entry.async_create_background_task(
                    self.hass, _fire_off(), f"thermostat_timeline presence off {room}",
                    eager_start=False,
                )
        except Exception:
            return


class BackupManager:
    def __init__(self, hass: HomeAssistant, backup_cb):
        self.hass = hass
        self._unsub_timer = None
        self._backup_cb = backup_cb

    def _settings(self):
        d = self.hass.data.get(DOMAIN, {})
        return d.get("settings", {})

    def _enabled(self) -> bool:
        s = self._settings()
        return bool(s.get("backup_auto_enabled", False))

    def _interval_min(self) -> int:
        s = self._settings()
        # Prefer days; fallback to minutes for backward compat
        try:
            if "backup_interval_days" in s:
                d = max(1, min(365, int(s.get("backup_interval_days", 1))))
                return d * 1440
        except Exception:
            pass
        try:
            v = int(s.get("backup_interval_min", 1440))
            return max(1440, min(365*1440, v))
        except Exception:
            return 1440

    async def async_start(self):
        await self._schedule_next()
        # Re-schedule on any store update
        @callback
        def _on_update():
            self.hass.async_create_task(self._schedule_next())
        async_dispatcher_connect(self.hass, SIGNAL_UPDATED, _on_update)

    async def _schedule_next(self):
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None
        if not self._enabled():
            return
        mins = self._interval_min()
        when = dt_util.utcnow() + timedelta(minutes=mins)
        @callback
        def _cb(_now):
            self.hass.async_create_task(self._do_backup())
        self._unsub_timer = async_track_point_in_utc_time(self.hass, _cb, when)

    async def _do_backup(self):
        try:
            await self._backup_cb(ServiceCall(DOMAIN, "backup_now", {}))
        except Exception:
            _LOGGER.warning("%s: auto backup failed", DOMAIN)
        await self._schedule_next()
