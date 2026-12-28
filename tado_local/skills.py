"""
Tado Local Server - Skills Engine

Implements native local versions of Tado App Skills:
1. Open Window Detection (local Auto-Assist heating shut-off)
2. Away Mode (home/away toggle with eco temperature)
3. Early Start (smart preheating ahead of schedule blocks)
4. Air Comfort & Mold Risk (dew point, mold risk, ventilation guidance)
5. Care & Protect (heating performance diagnostics, stall detection, battery health)
"""

import asyncio
import datetime
import json
import logging
import math
import sqlite3
import statistics
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import aiohttp
except ImportError:
    aiohttp = None

logger = logging.getLogger("tado_local.skills")

# Skill identifiers
SKILL_OPEN_WINDOW = "open_window"
SKILL_AWAY_MODE = "away_mode"
SKILL_EARLY_START = "early_start"
SKILL_AIR_COMFORT = "air_comfort"
SKILL_CARE_PROTECT = "care_protect"
SKILL_VALVE_EXERCISE = "valve_exercise"

ALL_SKILLS = [
    SKILL_OPEN_WINDOW,
    SKILL_AWAY_MODE,
    SKILL_EARLY_START,
    SKILL_AIR_COMFORT,
    SKILL_CARE_PROTECT,
    SKILL_VALVE_EXERCISE,
]

DEFAULT_SKILLS_META = {
    SKILL_OPEN_WINDOW: {
        "name": "Open Window Detection",
        "description": "Automatically pauses heating in a zone when a sudden temperature drop (open window) is detected.",
        "icon": "🪟",
        "default_enabled": True,
        "default_config": {
            "action": "frost_protect",  # "frost_protect" (5.0°C) or "turn_off" (mode 0)
            "frost_temp": 5.0,
            "temp_drop_threshold": 1.0,  # °C drop to trigger
            "time_window_minutes": 20,  # minutes window to measure drop
            "default_open_duration": 30,  # minutes to keep heating paused
            "default_rest_duration": 15,  # minutes of rest before re-triggering
        },
    },
    SKILL_AWAY_MODE: {
        "name": "Away Mode",
        "description": "Lowers target temperature across zones to an eco temperature when you leave home.",
        "icon": "🚶",
        "default_enabled": True,
        "default_config": {
            "is_away": False,
            "away_temp": 16.0,
            "guest_mode": False,
            "resume_schedule_on_home": True,
            "clear_overrides_on_presence_change": True,
        },
    },
    SKILL_EARLY_START: {
        "name": "Early Start",
        "description": "Intelligently learns how fast each room heats up and starts preheating dynamically before scheduled blocks.",
        "icon": "⏱️",
        "default_enabled": True,
        "default_config": {
            "lookahead_minutes": 30,
            "min_temp_deficit": 0.5,
            "adaptive_learning": True,
            "weather_compensation_enabled": True,
            "default_max_preheat": 120,
            "preheat_buffer_minutes": 5,
            "optimal_stop_enabled": True,
            "optimal_stop_max_lead_minutes": 45,
            "optimal_stop_comfort_drop_c": 0.2,
            "optimal_stop_min_drop_c": 0.5,
        },
    },
    SKILL_AIR_COMFORT: {
        "name": "Air Comfort & Mold Risk",
        "description": "Monitors room humidity and dew point to alert against high mold risk and advise ventilation.",
        "icon": "🍃",
        "default_enabled": True,
        "default_config": {
            "mold_risk_humidity": 70.0,
            "dry_air_humidity": 30.0,
            "wall_insulation_factor": 0.70,
            "ventilation_ah_threshold": 1.0,
            "weather_source": "manual",
            "latitude": None,
            "longitude": None,
            "outdoor_temp": None,
            "outdoor_humidity": None,
            "outdoor_updated_at": None,
            "operative_comfort_enabled": False,
        },
    },
    SKILL_CARE_PROTECT: {
        "name": "Care & Protect",
        "description": "Monitors heating performance, detects stalled radiators/heating anomalies, and tracks battery health.",
        "icon": "🛡️",
        "default_enabled": True,
        "default_config": {
            "anomaly_timeout_minutes": 60,
            "min_temp_increase": 0.2,
            "low_battery_threshold": 15,
        },
    },
    SKILL_VALVE_EXERCISE: {
        "name": "Valve Exercise (Summer Flush)",
        "description": "Periodically opens inactive radiator valves to prevent sticking or calcification during summer months.",
        "icon": "🚿",
        "default_enabled": True,
        "default_config": {
            "inactivity_days": 14,
            "duration_minutes": 5,
            "exercise_temp": 28.0,
            "preferred_hour": 12,
            "stagger_zones": True,
        },
    },
}


class SkillsManager:
    """Manages all local Tado skills, their persistence, and runtime behaviors."""

    def __init__(self, db_path: str, api=None):
        self.db_path = db_path
        self.api = api
        self.window_saved_states: Dict[int, Dict[str, Any]] = {}  # zone_id -> saved state
        self.window_timers: Dict[int, asyncio.Task] = {}  # zone_id -> close timer task
        self.window_open_timestamps: Dict[int, float] = {}  # zone_id -> opened_at timestamp
        self.away_saved_states: Dict[int, Dict[str, Any]] = {}  # zone_id -> saved state
        self.heating_start_times: Dict[int, Dict[str, Any]] = {}  # zone_id -> {'time': ts, 'start_temp': temp}
        self.thermal_sessions: Dict[int, Dict[str, Any]] = {}  # zone_id -> active heating ramp session
        self.cooling_sessions: Dict[int, Dict[str, Any]] = {}  # zone_id -> passive cooling ramp session
        self.optimal_stop_active: Dict[int, Dict[str, Any]] = {}  # zone_id -> active optimal stop coasting info
        self.valve_exercise_active: Dict[int, Dict[str, Any]] = {}  # zone_id -> active valve flush metadata
        self.valve_exercise_batch_task: Optional[asyncio.Task] = None
        self._limit_enforce_cooldown: Dict[int, float] = {}
        self._heating_stats_cache: Optional[Tuple[float, Dict[int, Dict[str, Any]]]] = None
        self._ext_window_delay_tasks: Dict[int, asyncio.Task] = {}
        self._ext_window_states: Dict[int, bool] = {}
        self._ext_temp_cooldown: Dict[int, float] = {}
        self._open_meteo_last_attempt: float = 0.0
        self._energy_report_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._vent_open_at: Dict[int, float] = {}

        self._ensure_default_skills()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS zone_temperature_limits (
                zone_id INTEGER PRIMARY KEY,
                min_temp REAL,
                max_temp REAL,
                child_lock BOOLEAN NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS zone_external_sensors (
                zone_id INTEGER PRIMARY KEY,
                ext_window_enabled BOOLEAN NOT NULL DEFAULT 0,
                ext_window_sensor TEXT,
                window_open_delay_s INTEGER NOT NULL DEFAULT 0,
                window_close_delay_s INTEGER NOT NULL DEFAULT 0,
                window_max_timeout_m INTEGER NOT NULL DEFAULT 30,
                ext_temp_enabled BOOLEAN NOT NULL DEFAULT 0,
                ext_temp_sensor TEXT,
                temp_threshold_c REAL NOT NULL DEFAULT 0.5,
                temp_cooldown_m INTEGER NOT NULL DEFAULT 5,
                apply_offset_to_cloud BOOLEAN NOT NULL DEFAULT 0,
                local_temp_offset REAL,
                last_offset_applied_at TIMESTAMP,
                valve_control_mode TEXT NOT NULL DEFAULT 'offset',
                valve_target_c REAL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS insight_history (
                insight_key TEXT PRIMARY KEY,
                zone_id INTEGER,
                insight_type TEXT NOT NULL,
                first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                resolved_at TIMESTAMP,
                base_severity TEXT NOT NULL DEFAULT 'medium',
                current_severity TEXT NOT NULL DEFAULT 'medium',
                title TEXT,
                summary TEXT
            )
        """)
        for stmt in (
            "ALTER TABLE zone_external_sensors ADD COLUMN valve_control_mode TEXT NOT NULL DEFAULT 'offset'",
            "ALTER TABLE zone_external_sensors ADD COLUMN valve_target_c REAL",
            "ALTER TABLE zone_thermal_profiles ADD COLUMN cooling_rate_c_per_hour REAL NOT NULL DEFAULT 0.5",
            "ALTER TABLE zone_thermal_profiles ADD COLUMN cooling_sample_count INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE zones ADD COLUMN radiator_watts INTEGER NOT NULL DEFAULT 1000",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass
        for ddl in (
            """
            CREATE TABLE IF NOT EXISTS zone_hygrothermal_state (
                zone_id INTEGER PRIMARY KEY,
                vtt_index REAL NOT NULL DEFAULT 0.0,
                vtt_dry_hours REAL NOT NULL DEFAULT 0.0,
                last_rh_surf REAL,
                last_wall_temp REAL,
                last_updated_ts REAL,
                operative_comp_enabled BOOLEAN NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS energy_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                unit_price REAL NOT NULL DEFAULT 1.5,
                currency TEXT NOT NULL DEFAULT 'DKK',
                energy_unit TEXT NOT NULL DEFAULT 'kWh',
                kwh_per_m3 REAL NOT NULL DEFAULT 10.5,
                calibration_factor REAL NOT NULL DEFAULT 1.0,
                boiler_efficiency REAL NOT NULL DEFAULT 0.90,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS energy_meter_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reading_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                meter_value REAL NOT NULL,
                energy_unit TEXT NOT NULL DEFAULT 'kWh',
                estimated_kwh_cumulative REAL NOT NULL DEFAULT 0.0,
                applied_factor REAL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS zone_ventilation_state (
                zone_id INTEGER PRIMARY KEY,
                last_aired_at TIMESTAMP,
                last_aired_duration_minutes INTEGER NOT NULL DEFAULT 0,
                aired_count_today INTEGER NOT NULL DEFAULT 0,
                aired_count_date TEXT,
                min_airing_minutes INTEGER NOT NULL DEFAULT 3,
                remind_after_hours INTEGER NOT NULL DEFAULT 24,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """,
        ):
            conn.execute(ddl)
        return conn

    def _ensure_default_skills(self):
        """Seed default rows in skills_config if not already present."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            for skill_id, meta in DEFAULT_SKILLS_META.items():
                cur.execute("SELECT skill_id FROM skills_config WHERE skill_id = ?", (skill_id,))
                if not cur.fetchone():
                    cur.execute(
                        """
                        INSERT INTO skills_config (skill_id, enabled, config_json)
                        VALUES (?, ?, ?)
                        """,
                        (skill_id, 1 if meta["default_enabled"] else 0, json.dumps(meta["default_config"])),
                    )
            conn.commit()
        except Exception as e:
            logger.error(f"Error seeding default skills: {e}")
        finally:
            conn.close()

    # -------------------------------------------------------------------------
    # Generic Skill CRUD
    # -------------------------------------------------------------------------

    def get_skills(self) -> Dict[str, Dict[str, Any]]:
        """Return all skills with metadata and current status."""
        conn = self._get_connection()
        skills = {}
        try:
            cur = conn.cursor()
            cur.execute("SELECT skill_id, enabled, config_json, updated_at FROM skills_config")
            rows = {r["skill_id"]: r for r in cur.fetchall()}

            for skill_id, meta in DEFAULT_SKILLS_META.items():
                row = rows.get(skill_id)
                enabled = bool(row["enabled"]) if row else meta["default_enabled"]
                config = json.loads(row["config_json"]) if row and row["config_json"] else meta["default_config"].copy()
                updated_at = row["updated_at"] if row else None

                skills[skill_id] = {
                    "id": skill_id,
                    "name": meta["name"],
                    "description": meta["description"],
                    "icon": meta["icon"],
                    "enabled": enabled,
                    "config": config,
                    "updated_at": updated_at,
                }
        finally:
            conn.close()
        return skills

    def get_skill(self, skill_id: str) -> Optional[Dict[str, Any]]:
        """Return single skill info."""
        all_s = self.get_skills()
        return all_s.get(skill_id)

    def is_skill_enabled(self, skill_id: str, zone_id: Optional[int] = None) -> bool:
        """Check if skill is enabled globally and (optionally) for a specific zone."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT enabled FROM skills_config WHERE skill_id = ?", (skill_id,))
            row = cur.fetchone()
            if not row or not row["enabled"]:
                return False

            if zone_id is not None:
                cur.execute(
                    "SELECT enabled FROM zone_skills_config WHERE zone_id = ? AND skill_id = ?",
                    (zone_id, skill_id),
                )
                z_row = cur.fetchone()
                if z_row is not None and not z_row["enabled"]:
                    return False

            return True
        finally:
            conn.close()

    def set_skill_enabled(self, skill_id: str, enabled: bool) -> Dict[str, Any]:
        """Toggle a skill on or off globally."""
        if skill_id not in DEFAULT_SKILLS_META:
            raise ValueError(f"Unknown skill: {skill_id}")

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE skills_config
                SET enabled = ?, updated_at = CURRENT_TIMESTAMP
                WHERE skill_id = ?
                """,
                (1 if enabled else 0, skill_id),
            )
            conn.commit()
        finally:
            conn.close()

        logger.info(f"[Skills] Skill '{skill_id}' set enabled={enabled}")
        return self.get_skill(skill_id)

    def update_skill_config(self, skill_id: str, config_updates: Dict[str, Any]) -> Dict[str, Any]:
        """Merge updates into a skill's configuration."""
        skill = self.get_skill(skill_id)
        if not skill:
            raise ValueError(f"Unknown skill: {skill_id}")

        current_config = skill["config"]
        current_config.update(config_updates)

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE skills_config
                SET config_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE skill_id = ?
                """,
                (json.dumps(current_config), skill_id),
            )
            conn.commit()
        finally:
            conn.close()

        logger.info(f"[Skills] Skill '{skill_id}' config updated: {config_updates}")
        return self.get_skill(skill_id)

    # -------------------------------------------------------------------------
    # Skill 1: Open Window Detection & Auto-Assist
    # -------------------------------------------------------------------------

    async def handle_temperature_update_for_window(
        self, device_id: int, device_info: Dict[str, Any], char_type: str
    ):
        """Analyze temperature updates on leader devices for open window detection."""
        if not self.is_skill_enabled(SKILL_OPEN_WINDOW):
            return

        zone_id = device_info.get("zone_id")
        if not zone_id:
            return

        if not self.is_skill_enabled(SKILL_OPEN_WINDOW, zone_id=zone_id):
            return

        skill = self.get_skill(SKILL_OPEN_WINDOW)
        config = skill["config"] if skill else {}
        drop_threshold = float(config.get("temp_drop_threshold", 1.0))
        time_window = int(config.get("time_window_minutes", 20))

        if not self.api or not self.api.state_manager:
            return

        leader_state = self.api.state_manager.get_current_state(device_id)
        if not leader_state:
            return

        # Fetch recent temperature history
        history = self.api.state_manager.get_device_history_info(device_id, age=time_window)
        if not history or history.get("history_count", 0) < 2:
            return

        earliest_temp = history["earliest_entry"][0]
        latest_temp = history["latest_entry"][0]
        if earliest_temp is None or latest_temp is None:
            return

        temp_drop = earliest_temp - latest_temp
        current_window_state = leader_state.get("window", 0)

        # Check if window already open
        if current_window_state == 1:
            return

        # Check rest window: if in rest state (2), ensure rest time passed
        latest_window_ts = history["latest_entry"][2]
        if current_window_state == 2 and latest_window_ts:
            rest_minutes_passed = (time.time() - int(latest_window_ts)) // 60
            rest_threshold = device_info.get("window_rest_time", config.get("default_rest_duration", 15))
            if rest_minutes_passed < rest_threshold:
                return

        # Significant temp drop detected! Trigger open window action
        if temp_drop >= drop_threshold:
            zone_name = device_info.get("zone_name", f"Zone {zone_id}")
            logger.warning(
                f"[Skill:OpenWindow] Open window detected in '{zone_name}'! "
                f"Temp dropped {temp_drop:.1f}°C in last {time_window} min."
            )
            await self.trigger_open_window(zone_id, device_id, device_info)

    async def trigger_open_window(self, zone_id: int, device_id: int, device_info: Dict[str, Any]):
        """Execute local Auto-Assist: pause heating and start open window timer."""
        skill = self.get_skill(SKILL_OPEN_WINDOW)
        config = skill["config"] if skill else {}
        open_duration = device_info.get("window_open_time", config.get("default_open_duration", 30))

        # Save current state before shutting off
        current_state = self.api.state_manager.get_current_state(device_id) if self.api else {}
        saved_target = current_state.get("target_temperature", 20.0)
        saved_mode = current_state.get("target_heating_cooling_state", 1)

        self.window_saved_states[zone_id] = {
            "target_temperature": saved_target,
            "target_heating_cooling_state": saved_mode,
            "device_id": device_id,
            "device_info": device_info,
            "open_duration": open_duration,
        }
        self.window_open_timestamps[zone_id] = time.time()
        self._vent_open_at.setdefault(zone_id, self.window_open_timestamps[zone_id])

        # Update state manager window status to 1 (Open)
        if self.api and self.api.state_manager:
            self.api.state_manager.update_device_window_status(device_id, 1)

        # Turn off heating or apply frost protect
        action = config.get("action", "frost_protect")
        frost_temp = float(config.get("frost_temp", 5.0))
        target_temp = frost_temp if action == "frost_protect" else 5.0

        if self.api:
            try:
                await self.api.set_zone_temperature(zone_id, target_temp, heating_enabled=False)
                logger.info(
                    f"[Skill:OpenWindow] Paused heating for zone {zone_id} ({device_info.get('zone_name')}) "
                    f"to {target_temp}°C for {open_duration} minutes."
                )
            except Exception as e:
                logger.error(f"[Skill:OpenWindow] Failed to pause heating in zone {zone_id}: {e}")

        # Cancel any existing timer
        if zone_id in self.window_timers:
            task = self.window_timers.pop(zone_id)
            if not task.done():
                task.cancel()

        # Schedule timer to restore heating
        task = asyncio.create_task(self._window_close_timer(zone_id, device_id, device_info, open_duration))
        self.window_timers[zone_id] = task

        # Broadcast SSE event
        if self.api and hasattr(self.api, "broadcast_event"):
            await self.api.broadcast_event({
                "type": "skill_open_window",
                "zone_id": zone_id,
                "status": "open",
                "duration_minutes": open_duration,
                "opened_at": self.window_open_timestamps[zone_id],
            })

    async def _window_close_timer(
        self, zone_id: int, device_id: int, device_info: Dict[str, Any], open_duration: int
    ):
        """Timer task that automatically closes the window and resumes heating."""
        try:
            await asyncio.sleep(open_duration * 60)
            logger.info(f"[Skill:OpenWindow] Open duration ({open_duration}m) elapsed for zone {zone_id}.")
            await self.restore_open_window(zone_id)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Skill:OpenWindow] Error in timer for zone {zone_id}: {e}")

    async def restore_open_window(self, zone_id: int):
        """Restore heating after window is closed or timer elapsed."""
        saved = self.window_saved_states.pop(zone_id, None)
        opened_at = self.window_open_timestamps.pop(zone_id, None)
        vent_opened = self._vent_open_at.pop(zone_id, opened_at)
        if vent_opened is not None:
            elapsed_m = max(1, int(round((time.time() - float(vent_opened)) / 60.0)))
            self.maybe_record_window_airing(zone_id, elapsed_m)
        task = self.window_timers.pop(zone_id, None)
        if task and not task.done():
            task.cancel()

        device_id = saved.get("device_id") if saved else None
        if not device_id and self.api and self.api.state_manager:
            zone = self.api.state_manager.zone_cache.get(zone_id)
            if zone:
                device_id = zone.get("leader_device_id")

        # Set window status to rest state (2)
        if device_id and self.api and self.api.state_manager:
            self.api.state_manager.update_device_window_status(device_id, 2)

        # Restore heating
        if self.api:
            scheduler = getattr(self.api, "scheduler", None)
            is_sched = False
            if scheduler and hasattr(scheduler, "get_zone_schedule"):
                try:
                    sched_cfg = scheduler.get_zone_schedule(zone_id)
                    if asyncio.iscoroutine(sched_cfg):
                        sched_cfg = await sched_cfg
                    if isinstance(sched_cfg, dict):
                        is_sched = sched_cfg.get("enabled", False)
                except Exception:
                    is_sched = False

            if is_sched and scheduler:
                logger.info(f"[Skill:OpenWindow] Resuming local schedule for zone {zone_id}")
                await scheduler.evaluate_zone(zone_id, force=True)
            elif saved:
                orig_temp = saved.get("target_temperature", 20.0)
                orig_mode = saved.get("target_heating_cooling_state", 1)
                logger.info(f"[Skill:OpenWindow] Restoring saved heating: {orig_temp}°C (mode {orig_mode}) for zone {zone_id}")
                await self.api.set_zone_temperature(zone_id, orig_temp, heating_enabled=(orig_mode != 0))

        # Broadcast SSE event
        if self.api and hasattr(self.api, "broadcast_event"):
            await self.api.broadcast_event({
                "type": "skill_open_window",
                "zone_id": zone_id,
                "status": "closed",
            })

    def get_open_window_status(self) -> Dict[str, Any]:
        """Get live open window status across all zones."""
        active_windows = {}
        now = time.time()
        for zone_id, saved in self.window_saved_states.items():
            opened_at = self.window_open_timestamps.get(zone_id, now)
            duration = saved.get("open_duration", 30)
            elapsed = int(now - opened_at)
            remaining = max(0, (duration * 60) - elapsed)
            active_windows[zone_id] = {
                "zone_id": zone_id,
                "opened_at": opened_at,
                "duration_minutes": duration,
                "remaining_seconds": remaining,
            }
        return active_windows

    # -------------------------------------------------------------------------
    # Skill 2: Away Mode / Geofencing
    # -------------------------------------------------------------------------

    def get_away_status(self) -> Dict[str, Any]:
        """Return current Away mode status."""
        skill = self.get_skill(SKILL_AWAY_MODE)
        config = skill["config"] if skill else {}
        return {
            "enabled": skill["enabled"] if skill else True,
            "is_away": bool(config.get("is_away", False)),
            "away_temp": float(config.get("away_temp", 16.0)),
            "guest_mode": bool(config.get("guest_mode", False)),
        }

    def get_guest_status(self) -> Dict[str, Any]:
        """Return current Guest Mode status and per-zone guest exemptions."""
        skill = self.get_skill(SKILL_AWAY_MODE)
        config = skill["config"] if skill else {}
        presence_map = self.get_all_zone_presence()
        exempt_zones = [zid for zid, p in presence_map.items() if p.get("guest_exempt")]
        return {
            "enabled": bool(config.get("guest_mode", False)),
            "guest_zone_ids": exempt_zones,
            "zones": presence_map,
        }

    async def set_guest_mode(
        self, enabled: bool, guest_zone_ids: Optional[List[int]] = None
    ) -> Dict[str, Any]:
        """Toggle Guest Mode (keeps guest_exempt rooms on their Home schedule even when Away)."""
        self.update_skill_config(SKILL_AWAY_MODE, {"guest_mode": bool(enabled)})
        if guest_zone_ids is not None:
            id_set = {int(z) for z in guest_zone_ids}
            conn = self._get_connection()
            try:
                rows = conn.execute("SELECT zone_id FROM zones").fetchall()
                for r in rows:
                    zid = int(r["zone_id"])
                    conn.execute(
                        "UPDATE zones SET guest_exempt = ? WHERE zone_id = ?",
                        (1 if zid in id_set else 0, zid),
                    )
                conn.commit()
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()
            if self.api and getattr(self.api, "state_manager", None):
                for zid, zinfo in self.api.state_manager.zone_cache.items():
                    zinfo["guest_exempt"] = zid in id_set

        away = self.get_away_status()
        scheduler = getattr(self.api, "scheduler", None) if self.api else None
        if away.get("is_away") and scheduler and hasattr(scheduler, "evaluate_all"):
            await scheduler.evaluate_all(force=True)

        if self.api and hasattr(self.api, "broadcast_event"):
            await self.api.broadcast_event({"type": "skill_guest_mode", "enabled": bool(enabled)})

        return self.get_guest_status()

    def get_zone_presence(self, zone_id: int) -> Dict[str, Any]:
        """Return per-room presence override configuration."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT zone_id, presence_mode, presence_updated_at, guest_exempt, unoccupied_temp FROM zones WHERE zone_id = ?",
                (zone_id,),
            ).fetchone()
            if row:
                return {
                    "zone_id": int(row["zone_id"]),
                    "presence_mode": row["presence_mode"] or "follow_home",
                    "presence_updated_at": row["presence_updated_at"],
                    "guest_exempt": bool(row["guest_exempt"]),
                    "unoccupied_temp": float(row["unoccupied_temp"]) if row["unoccupied_temp"] is not None else None,
                }
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

        zcache = self.api.state_manager.zone_cache.get(zone_id, {}) if (self.api and getattr(self.api, "state_manager", None)) else {}
        return {
            "zone_id": zone_id,
            "presence_mode": zcache.get("presence_mode", "follow_home"),
            "presence_updated_at": zcache.get("presence_updated_at"),
            "guest_exempt": bool(zcache.get("guest_exempt", False)),
            "unoccupied_temp": zcache.get("unoccupied_temp"),
        }

    def get_all_zone_presence(self) -> Dict[int, Dict[str, Any]]:
        """Return per-room presence settings for all known zones."""
        res: Dict[int, Dict[str, Any]] = {}
        zids = set()
        if self.api and getattr(self.api, "state_manager", None) and getattr(self.api.state_manager, "zone_cache", None):
            zids.update(self.api.state_manager.zone_cache.keys())
        conn = self._get_connection()
        try:
            for r in conn.execute("SELECT zone_id FROM zones").fetchall():
                zids.add(int(r["zone_id"]))
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
        for zid in sorted(zids):
            res[zid] = self.get_zone_presence(zid)
        return res

    async def set_zone_presence(
        self,
        zone_id: int,
        presence_mode: Optional[str] = None,
        guest_exempt: Optional[bool] = None,
        unoccupied_temp: Optional[float] = None,
        clear_unoccupied_temp: bool = False,
    ) -> Dict[str, Any]:
        """Set per-room presence override ('follow_home', 'occupied', 'unoccupied') and guest flag."""
        cur = self.get_zone_presence(zone_id)
        if presence_mode is not None:
            mode_norm = str(presence_mode).strip().lower()
            if mode_norm not in ("follow_home", "occupied", "unoccupied"):
                raise ValueError("presence_mode must be follow_home, occupied, or unoccupied")
            cur["presence_mode"] = mode_norm
        if guest_exempt is not None:
            cur["guest_exempt"] = bool(guest_exempt)
        if clear_unoccupied_temp:
            cur["unoccupied_temp"] = None
        elif unoccupied_temp is not None:
            val = float(unoccupied_temp)
            if not (5.0 <= val <= 25.0):
                raise ValueError("unoccupied_temp must be between 5.0 and 25.0°C")
            cur["unoccupied_temp"] = round(val, 1)

        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        conn = self._get_connection()
        try:
            conn.execute(
                """
                UPDATE zones
                SET presence_mode = ?,
                    presence_updated_at = ?,
                    guest_exempt = ?,
                    unoccupied_temp = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE zone_id = ?
                """,
                (
                    cur["presence_mode"],
                    now_iso,
                    1 if cur["guest_exempt"] else 0,
                    cur["unoccupied_temp"],
                    zone_id,
                ),
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

        if self.api and getattr(self.api, "state_manager", None):
            zinfo = self.api.state_manager.zone_cache.get(zone_id)
            if isinstance(zinfo, dict):
                zinfo["presence_mode"] = cur["presence_mode"]
                zinfo["presence_updated_at"] = now_iso
                zinfo["guest_exempt"] = cur["guest_exempt"]
                zinfo["unoccupied_temp"] = cur["unoccupied_temp"]

        scheduler = getattr(self.api, "scheduler", None) if self.api else None
        evaluated = None
        if scheduler and hasattr(scheduler, "evaluate_zone"):
            evaluated = await scheduler.evaluate_zone(zone_id, force=True)

        # If local scheduler isn't managing this zone, still apply immediate setback/restore cleanly
        if evaluated is None and self.api and hasattr(self.api, "set_zone_temperature"):
            if cur["presence_mode"] == "unoccupied":
                sb = cur["unoccupied_temp"] if cur["unoccupied_temp"] is not None else self.get_away_status()["away_temp"]
                await self.api.set_zone_temperature(zone_id, float(sb), heating_enabled=True)

        return self.get_zone_presence(zone_id)

    def resolve_zone_presence_behavior(self, zone_id: int) -> str:
        """
        Resolve effective scheduling mode for a zone given Home/Away, Guest Mode, and room presence:
        returns 'home_schedule', 'away_schedule', 'away_setback', or 'unoccupied_setback'.
        """
        away_status = self.get_away_status()
        is_away = bool(away_status.get("enabled") and away_status.get("is_away"))
        guest_mode = bool(away_status.get("guest_mode", False))
        rp = self.get_zone_presence(zone_id)
        pmode = rp.get("presence_mode", "follow_home")
        guest_exempt = bool(rp.get("guest_exempt", False))

        if pmode == "occupied":
            return "home_schedule"
        if pmode == "unoccupied":
            if guest_mode and guest_exempt:
                return "home_schedule"
            return "unoccupied_setback"

        # follow_home
        if not is_away:
            return "home_schedule"
        if guest_mode and guest_exempt:
            return "home_schedule"
        return "away_or_setback"

    async def _apply_or_restore_setback_mode(
        self,
        enable: bool,
        setback_temp: float,
        saved_states: Dict[int, Dict[str, Any]],
        label: str,
        skip_zone_id: Optional[int] = None,
    ):
        """Shared helper to snapshot zone targets on setback or restore schedules/targets on exit."""
        if not self.api or not self.api.state_manager:
            return
        zones = self.api.state_manager.zone_cache
        scheduler = getattr(self.api, "scheduler", None)
        away_cfg = self.get_away_status() if label == "AwayMode" else {}
        guest_active = bool(away_cfg.get("guest_mode", False))

        if enable:
            logger.info(f"[Skill:{label}] Activating setback at {setback_temp}°C across {len(zones)} zones")
            for zone_id, zinfo in zones.items():
                if skip_zone_id is not None and zone_id == skip_zone_id:
                    continue
                if label == "AwayMode":
                    pmode = zinfo.get("presence_mode", "follow_home")
                    if pmode == "occupied" or (guest_active and zinfo.get("guest_exempt")):
                        logger.info(f"[Skill:AwayMode] Keeping zone {zone_id} warm (presence={pmode}, guest_exempt={zinfo.get('guest_exempt')})")
                        continue

                leader_id = zinfo.get("leader_device_id")
                cur_state = self.api.state_manager.get_current_state(leader_id) if leader_id else {}
                saved_states[zone_id] = {
                    "target_temperature": cur_state.get("target_temperature", 20.0),
                    "target_heating_cooling_state": cur_state.get("target_heating_cooling_state", 1),
                }

                target_for_zone = setback_temp
                if label == "AwayMode" and scheduler and hasattr(scheduler, "get_zone_away_target"):
                    try:
                        away_sched_temp = scheduler.get_zone_away_target(zone_id)
                        if away_sched_temp is not None:
                            target_for_zone = float(away_sched_temp)
                    except Exception:
                        pass

                try:
                    await self.api.set_zone_temperature(zone_id, target_for_zone, heating_enabled=True)
                except Exception as e:
                    logger.error(f"[Skill:{label}] Failed setting zone {zone_id} to {target_for_zone}°C: {e}")
            return

        logger.info(f"[Skill:{label}] Deactivating setback (restoring schedules / previous targets)")
        scheduler = getattr(self.api, "scheduler", None)
        for zone_id in list(zones.keys()):
            if skip_zone_id is not None and zone_id == skip_zone_id:
                saved_states.pop(zone_id, None)
                continue
            is_sched = False
            if scheduler and hasattr(scheduler, "get_zone_schedule"):
                try:
                    sched_cfg = scheduler.get_zone_schedule(zone_id)
                    if asyncio.iscoroutine(sched_cfg):
                        sched_cfg = await sched_cfg
                    if isinstance(sched_cfg, dict):
                        is_sched = sched_cfg.get("enabled", False)
                except Exception:
                    is_sched = False

            if is_sched and scheduler:
                await scheduler.evaluate_zone(zone_id, force=True)
                saved_states.pop(zone_id, None)
            elif zone_id in saved_states:
                saved = saved_states.pop(zone_id)
                try:
                    await self.api.set_zone_temperature(
                        zone_id,
                        saved.get("target_temperature", 20.0),
                        heating_enabled=(saved.get("target_heating_cooling_state", 1) != 0),
                    )
                except Exception as e:
                    logger.error(f"[Skill:{label}] Failed restoring zone {zone_id}: {e}")

    async def set_away_mode(self, is_away: bool, away_temp: Optional[float] = None) -> Dict[str, Any]:
        """Toggle Away Mode on or off and apply to all zones."""
        skill = self.get_skill(SKILL_AWAY_MODE)
        config = skill["config"] if skill else {}
        current_is_away = bool(config.get("is_away", False))
        temp = away_temp if away_temp is not None else float(config.get("away_temp", 16.0))

        if is_away == current_is_away:
            if away_temp is not None:
                self.update_skill_config(SKILL_AWAY_MODE, {"away_temp": temp})
            return self.get_away_status()

        self.update_skill_config(SKILL_AWAY_MODE, {"is_away": is_away, "away_temp": temp})
        new_presence = "away" if is_away else "home"
        if bool(config.get("clear_overrides_on_presence_change", True)):
            scheduler = getattr(self.api, "scheduler", None) if self.api else None
            if scheduler and hasattr(scheduler, "clear_overrides_for_presence_change"):
                scheduler.clear_overrides_for_presence_change(new_presence)
        await self._apply_or_restore_setback_mode(is_away, temp, self.away_saved_states, "AwayMode")

        if self.api and hasattr(self.api, "broadcast_event"):
            await self.api.broadcast_event({
                "type": "skill_away_mode",
                "is_away": is_away,
                "away_temp": temp,
            })

        return self.get_away_status()

    def get_holiday_status(self, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        """Return current Holiday mode status, target temperature, and optional auto-return time."""
        skill = self.get_skill(SKILL_AWAY_MODE)
        config = skill["config"] if skill else {}
        enabled = bool(config.get("holiday_enabled", False))
        return_at = config.get("holiday_return_at")
        preheat_mins = int(config.get("holiday_preheat_minutes", 0))
        rem_sec = None
        if enabled and return_at:
            try:
                ret_dt = datetime.datetime.fromisoformat(return_at)
                now_dt = now or datetime.datetime.now()
                rem_sec = max(0, int((ret_dt - now_dt).total_seconds()))
            except ValueError:
                pass
        return {
            "enabled": enabled,
            "holiday_temp": float(config.get("holiday_temp", 15.0)),
            "return_at": return_at,
            "preheat_minutes": preheat_mins,
            "remaining_seconds": rem_sec,
        }

    async def set_holiday_mode(
        self,
        enabled: bool,
        holiday_temp: Optional[float] = None,
        return_at: Optional[str] = None,
        clear_return_at: bool = False,
        preheat_minutes: Optional[int] = None,
        skip_zone_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Enable or disable Holiday Mode with optional return date/time auto-resume."""
        skill = self.get_skill(SKILL_AWAY_MODE)
        config = skill["config"] if skill else {}
        was_enabled = bool(config.get("holiday_enabled", False))
        temp = float(holiday_temp) if holiday_temp is not None else float(config.get("holiday_temp", 15.0))
        if not (5.0 <= temp <= 25.0):
            raise ValueError("holiday_temp must be between 5.0 and 25.0°C")

        new_return_at = None if (clear_return_at or not enabled) else (
            return_at if return_at is not None else config.get("holiday_return_at")
        )
        if new_return_at:
            datetime.datetime.fromisoformat(new_return_at)  # validate ISO format

        new_preheat = int(preheat_minutes) if preheat_minutes is not None else int(config.get("holiday_preheat_minutes", 0))
        new_preheat = max(0, min(360, new_preheat))

        updates: Dict[str, Any] = {
            "holiday_enabled": bool(enabled),
            "holiday_temp": temp,
            "holiday_return_at": new_return_at,
            "holiday_preheat_minutes": new_preheat,
        }
        if enabled:
            updates["is_away"] = False
        self.update_skill_config(SKILL_AWAY_MODE, updates)

        if enabled != was_enabled or (enabled and holiday_temp is not None):
            await self._apply_or_restore_setback_mode(
                bool(enabled), temp, self.away_saved_states, "HolidayMode", skip_zone_id=skip_zone_id
            )

        if self.api and hasattr(self.api, "broadcast_event"):
            await self.api.broadcast_event({
                "type": "skill_holiday_mode",
                "enabled": bool(enabled),
                "holiday_temp": temp,
                "return_at": new_return_at,
            })

        return self.get_holiday_status()

    async def check_and_expire_holiday(
        self, now: Optional[datetime.datetime] = None, skip_zone_id: Optional[int] = None
    ) -> bool:
        """Automatically end Holiday Mode once return_at (minus preheat lead) is reached."""
        st = self.get_holiday_status(now=now)
        if not st["enabled"] or not st["return_at"]:
            return False
        try:
            ret_dt = datetime.datetime.fromisoformat(st["return_at"])
        except ValueError:
            return False
        resume_dt = ret_dt - datetime.timedelta(minutes=int(st.get("preheat_minutes", 0)))
        now_dt = now or datetime.datetime.now()
        if now_dt >= resume_dt:
            logger.info("[Skill:HolidayMode] Return window reached (%s); resuming normal operation", st["return_at"])
            await self.set_holiday_mode(enabled=False, skip_zone_id=skip_zone_id)
            return True
        return False

    # -------------------------------------------------------------------------
    # Skill 3: Early Start Preheating & Adaptive Thermal Learning
    # -------------------------------------------------------------------------

    def get_zone_thermal_profile(self, zone_id: int) -> Dict[str, Any]:
        """Return thermal learning profile for a specific zone."""
        skill = self.get_skill(SKILL_EARLY_START)
        cfg = skill["config"] if skill else {}
        default_max = int(cfg.get("default_max_preheat", 120))

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    """
                    SELECT zone_id, heating_rate_c_per_hour, sample_count,
                           last_learned_rate, cooling_rate_c_per_hour, cooling_sample_count,
                           max_preheat_minutes, adaptive_enabled, updated_at
                    FROM zone_thermal_profiles
                    WHERE zone_id = ?
                    """,
                    (zone_id,),
                )
            except sqlite3.OperationalError:
                cur.execute(
                    """
                    SELECT zone_id, heating_rate_c_per_hour, sample_count,
                           last_learned_rate, max_preheat_minutes, adaptive_enabled, updated_at
                    FROM zone_thermal_profiles
                    WHERE zone_id = ?
                    """,
                    (zone_id,),
                )
            row = cur.fetchone()
            if row:
                rate = float(row["heating_rate_c_per_hour"] or 1.5)
                cool_rate = (
                    float(row["cooling_rate_c_per_hour"])
                    if "cooling_rate_c_per_hour" in row.keys() and row["cooling_rate_c_per_hour"] is not None
                    else 0.5
                )
                cool_samples = (
                    int(row["cooling_sample_count"] or 0)
                    if "cooling_sample_count" in row.keys()
                    else 0
                )
                return {
                    "zone_id": int(row["zone_id"]),
                    "heating_rate_c_per_hour": round(rate, 2),
                    "sample_count": int(row["sample_count"] or 0),
                    "last_learned_rate": round(float(row["last_learned_rate"]), 2) if row["last_learned_rate"] is not None else None,
                    "cooling_rate_c_per_hour": round(cool_rate, 2),
                    "cooling_sample_count": cool_samples,
                    "max_preheat_minutes": int(row["max_preheat_minutes"] or default_max),
                    "adaptive_enabled": bool(row["adaptive_enabled"]),
                    "minutes_per_degree": round(60.0 / max(0.2, rate), 1),
                    "updated_at": row["updated_at"],
                }
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

        return {
            "zone_id": zone_id,
            "heating_rate_c_per_hour": 1.5,
            "sample_count": 0,
            "last_learned_rate": None,
            "cooling_rate_c_per_hour": 0.5,
            "cooling_sample_count": 0,
            "max_preheat_minutes": default_max,
            "adaptive_enabled": True,
            "minutes_per_degree": 40.0,
            "updated_at": None,
        }

    def get_all_thermal_profiles(self) -> Dict[int, Dict[str, Any]]:
        """Return thermal profiles for all known zones."""
        profiles: Dict[int, Dict[str, Any]] = {}
        zone_ids = set()

        if self.api and getattr(self.api, "state_manager", None) and getattr(self.api.state_manager, "zone_cache", None):
            zone_ids.update(self.api.state_manager.zone_cache.keys())

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            try:
                cur.execute("SELECT zone_id FROM zones")
                for row in cur.fetchall():
                    zone_ids.add(int(row["zone_id"]))
            except sqlite3.OperationalError:
                pass
            try:
                cur.execute("SELECT zone_id FROM zone_thermal_profiles")
                for row in cur.fetchall():
                    zone_ids.add(int(row["zone_id"]))
            except sqlite3.OperationalError:
                pass
        finally:
            conn.close()

        for zid in sorted(zone_ids):
            prof = self.get_zone_thermal_profile(zid)
            if self.api and getattr(self.api, "state_manager", None) and getattr(self.api.state_manager, "zone_cache", None):
                zinfo = self.api.state_manager.zone_cache.get(zid)
                if zinfo:
                    prof["zone_name"] = zinfo.get("name", f"Zone {zid}")
            profiles[zid] = prof

        return profiles

    def update_zone_thermal_config(
        self,
        zone_id: int,
        max_preheat_minutes: Optional[int] = None,
        adaptive_enabled: Optional[bool] = None,
        heating_rate_c_per_hour: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Update per-zone adaptive Early Start configuration or calibrate heating rate."""
        current = self.get_zone_thermal_profile(zone_id)

        new_max = (
            max(10, min(360, int(max_preheat_minutes)))
            if max_preheat_minutes is not None
            else current["max_preheat_minutes"]
        )
        new_adaptive = (
            bool(adaptive_enabled)
            if adaptive_enabled is not None
            else current["adaptive_enabled"]
        )
        new_rate = (
            round(max(0.2, min(10.0, float(heating_rate_c_per_hour))), 2)
            if heating_rate_c_per_hour is not None
            else current["heating_rate_c_per_hour"]
        )
        new_samples = current["sample_count"]
        if heating_rate_c_per_hour is not None and new_samples == 0:
            new_samples = 1

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_thermal_profiles (
                    zone_id, heating_rate_c_per_hour, sample_count,
                    last_learned_rate, max_preheat_minutes, adaptive_enabled, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    heating_rate_c_per_hour = excluded.heating_rate_c_per_hour,
                    sample_count = excluded.sample_count,
                    max_preheat_minutes = excluded.max_preheat_minutes,
                    adaptive_enabled = excluded.adaptive_enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    new_rate,
                    new_samples,
                    current["last_learned_rate"],
                    new_max,
                    1 if new_adaptive else 0,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        return self.get_zone_thermal_profile(zone_id)

    def reset_zone_thermal_profile(self, zone_id: int) -> Dict[str, Any]:
        """Reset learned heating & cooling thermal statistics for a zone back to defaults."""
        self.thermal_sessions.pop(zone_id, None)
        current = self.get_zone_thermal_profile(zone_id)

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_thermal_profiles (
                    zone_id, heating_rate_c_per_hour, sample_count,
                    last_learned_rate, cooling_rate_c_per_hour, cooling_sample_count,
                    max_preheat_minutes, adaptive_enabled, updated_at
                )
                VALUES (?, 1.5, 0, NULL, 0.5, 0, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    heating_rate_c_per_hour = 1.5,
                    sample_count = 0,
                    last_learned_rate = NULL,
                    cooling_rate_c_per_hour = 0.5,
                    cooling_sample_count = 0,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, current["max_preheat_minutes"], 1 if current["adaptive_enabled"] else 0),
            )
            conn.commit()
        finally:
            conn.close()

        logger.info(f"[Skill:EarlyStart] Reset learned thermal profile (heating + cooling) for zone {zone_id}")
        return self.get_zone_thermal_profile(zone_id)

    def _record_learned_rate(self, zone_id: int, measured_rate: float) -> Dict[str, Any]:
        """Apply exponential moving average to update a zone's learned heating rate."""
        clamped_rate = round(max(0.2, min(10.0, float(measured_rate))), 2)
        profile = self.get_zone_thermal_profile(zone_id)
        old_rate = profile["heating_rate_c_per_hour"]
        old_count = profile["sample_count"]

        if old_count == 0:
            new_rate = clamped_rate
        else:
            alpha = 0.4 if old_count < 3 else 0.25
            new_rate = round((1.0 - alpha) * old_rate + alpha * clamped_rate, 2)
            new_rate = max(0.2, min(10.0, new_rate))

        new_count = old_count + 1
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_thermal_profiles (
                    zone_id, heating_rate_c_per_hour, sample_count,
                    last_learned_rate, max_preheat_minutes, adaptive_enabled, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    heating_rate_c_per_hour = excluded.heating_rate_c_per_hour,
                    sample_count = excluded.sample_count,
                    last_learned_rate = excluded.last_learned_rate,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    new_rate,
                    new_count,
                    clamped_rate,
                    profile["max_preheat_minutes"],
                    1 if profile["adaptive_enabled"] else 0,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        logger.info(
            f"[Skill:EarlyStart] Learned zone {zone_id} heating rate: {clamped_rate:.2f}°C/h "
            f"-> smoothed {new_rate:.2f}°C/h (samples={new_count})"
        )
        return self.get_zone_thermal_profile(zone_id)

    def _finalize_thermal_session(self, zone_id: int) -> Optional[float]:
        """Finalize an active heating ramp session and record if valid."""
        session = self.thermal_sessions.pop(zone_id, None)
        if not session:
            return None

        delta_t = session["peak_temp"] - session["start_temp"]
        dt_hours = (session["peak_time"] - session["start_time"]) / 3600.0

        # Require meaningful rise (>= 0.4°C) and duration (5 min .. 8 hours) to avoid noise
        if delta_t >= 0.4 and (5.0 / 60.0) <= dt_hours <= 8.0:
            measured_rate = delta_t / dt_hours
            self._record_learned_rate(zone_id, measured_rate)
            return round(measured_rate, 2)

        return None

    def record_thermal_sample(
        self,
        zone_id: Optional[int],
        cur_heating: Any,
        current_temp: Any,
        target_temp: Any = None,
        now: Optional[float] = None,
        track_valve_activity: bool = True,
    ) -> Optional[float]:
        """
        Track real-time heating sessions for a zone and learn its actual heating speed (°C/h).
        Returns newly learned rate (°C/h) if a session finalized on this update, else None.
        """
        if not isinstance(zone_id, int) or zone_id <= 0:
            return None
        if not isinstance(current_temp, (int, float)) or isinstance(current_temp, bool):
            return None
        if not isinstance(cur_heating, (int, float)) or isinstance(cur_heating, bool):
            cur_heating = 0

        valid_target = (
            float(target_temp)
            if isinstance(target_temp, (int, float)) and not isinstance(target_temp, bool)
            else None
        )
        cur_temp_f = float(current_temp)
        ts = float(now) if now is not None else time.time()

        # Never pollute thermal learning while a window is detected open or valve exercise is running
        if zone_id in self.window_saved_states or zone_id in self.valve_exercise_active:
            self.thermal_sessions.pop(zone_id, None)
            return None

        if int(cur_heating) == 1:
            self._finalize_cooling_session(zone_id)
            if track_valve_activity:
                self.record_valve_activity(zone_id, timestamp=ts)
            if zone_id not in self.thermal_sessions:
                # Start tracking when zone is actively calling for heat below target
                if valid_target is None or valid_target >= cur_temp_f + 0.3:
                    self.thermal_sessions[zone_id] = {
                        "start_time": ts,
                        "start_temp": cur_temp_f,
                        "peak_temp": cur_temp_f,
                        "peak_time": ts,
                        "target_temp": valid_target,
                    }
            else:
                session = self.thermal_sessions[zone_id]
                # Discard session if there's an unreasonably long gap without updates (> 2 hours)
                if ts - session["peak_time"] > 7200:
                    self.thermal_sessions[zone_id] = {
                        "start_time": ts,
                        "start_temp": cur_temp_f,
                        "peak_temp": cur_temp_f,
                        "peak_time": ts,
                        "target_temp": valid_target,
                    }
                    return None

                if valid_target is not None:
                    session["target_temp"] = valid_target

                if cur_temp_f > session["peak_temp"]:
                    session["peak_temp"] = cur_temp_f
                    session["peak_time"] = ts
                elif cur_temp_f < session["start_temp"] - 0.5:
                    # Cooling override (e.g. door open) before climb started: reset baseline
                    session["start_time"] = ts
                    session["start_temp"] = cur_temp_f
                    session["peak_temp"] = cur_temp_f
                    session["peak_time"] = ts

                # If target has been reached after a measurable rise, finalize and learn immediately
                if (
                    session["target_temp"] is not None
                    and cur_temp_f >= session["target_temp"]
                    and (session["peak_temp"] - session["start_temp"]) >= 0.4
                ):
                    return self._finalize_thermal_session(zone_id)
        else:
            self._track_cooling_sample(zone_id, cur_temp_f, ts)
            if zone_id in self.thermal_sessions:
                return self._finalize_thermal_session(zone_id)

        return None

    def _record_cooling_rate(self, zone_id: int, measured_rate: float) -> Dict[str, Any]:
        """Apply EMA to update a zone's passive cooling rate (°C/h)."""
        clamped = round(max(0.05, min(3.0, float(measured_rate))), 2)
        profile = self.get_zone_thermal_profile(zone_id)
        old_rate = float(profile.get("cooling_rate_c_per_hour", 0.5))
        old_count = int(profile.get("cooling_sample_count", 0))
        if old_count == 0:
            new_rate = clamped
        else:
            alpha = 0.35 if old_count < 3 else 0.2
            new_rate = round(max(0.05, min(3.0, (1.0 - alpha) * old_rate + alpha * clamped)), 2)
        new_count = old_count + 1
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_thermal_profiles (
                    zone_id, cooling_rate_c_per_hour, cooling_sample_count,
                    max_preheat_minutes, adaptive_enabled, updated_at
                )
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    cooling_rate_c_per_hour = excluded.cooling_rate_c_per_hour,
                    cooling_sample_count = excluded.cooling_sample_count,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    new_rate,
                    new_count,
                    profile["max_preheat_minutes"],
                    1 if profile["adaptive_enabled"] else 0,
                ),
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
        return self.get_zone_thermal_profile(zone_id)

    def _track_cooling_sample(self, zone_id: int, cur_temp_f: float, ts: float):
        cs = self.cooling_sessions.get(zone_id)
        if cs is None:
            self.cooling_sessions[zone_id] = {
                "start_time": ts,
                "start_temp": cur_temp_f,
                "low_temp": cur_temp_f,
                "low_time": ts,
            }
            return
        if ts - cs["low_time"] > 7200:
            self.cooling_sessions[zone_id] = {
                "start_time": ts,
                "start_temp": cur_temp_f,
                "low_temp": cur_temp_f,
                "low_time": ts,
            }
            return
        if cur_temp_f < cs["low_temp"]:
            cs["low_temp"] = cur_temp_f
            cs["low_time"] = ts
        elif cur_temp_f > cs["start_temp"] + 0.3:
            self._finalize_cooling_session(zone_id)

    def _finalize_cooling_session(self, zone_id: int) -> Optional[float]:
        cs = self.cooling_sessions.pop(zone_id, None)
        if not cs:
            return None
        drop_c = cs["start_temp"] - cs["low_temp"]
        dt_hours = (cs["low_time"] - cs["start_time"]) / 3600.0
        if drop_c >= 0.3 and 0.25 <= dt_hours <= 10.0:
            rate = drop_c / dt_hours
            self._record_cooling_rate(zone_id, rate)
            return round(rate, 2)
        return None

    def learn_from_history(
        self,
        zone_id: Optional[int] = None,
        days: Optional[int] = 30,
        force: bool = False,
    ) -> int:
        """
        Analyze historical device_state_history data to learn zone heating rates.
        Returns the number of heating sessions learned.
        """
        learned_sessions = 0
        zone_histories: List[Tuple[int, Optional[int], List[Dict[str, Any]]]] = []

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if zone_id is not None:
                cur.execute("SELECT zone_id, leader_device_id FROM zones WHERE zone_id = ?", (zone_id,))
            else:
                cur.execute("SELECT zone_id, leader_device_id FROM zones")
            zone_rows = cur.fetchall()

            cutoff_bucket = None
            if days is not None and days > 0:
                cutoff_dt = datetime.datetime.now() - datetime.timedelta(days=days)
                cutoff_bucket = cutoff_dt.strftime("%Y%m%d%H%M%S")

            for zrow in zone_rows:
                zid = int(zrow["zone_id"])
                leader_id = zrow["leader_device_id"]
                if not force:
                    prof = self.get_zone_thermal_profile(zid)
                    if prof["sample_count"] > 0:
                        continue

                cur.execute("SELECT device_id FROM devices WHERE zone_id = ?", (zid,))
                dev_ids = [int(r["device_id"]) for r in cur.fetchall()]
                if not dev_ids and leader_id:
                    dev_ids = [int(leader_id)]
                if not dev_ids:
                    continue

                placeholders = ",".join("?" for _ in dev_ids)
                params: List[Any] = list(dev_ids)
                query = f"""
                    SELECT device_id, timestamp_bucket, current_temperature, target_temperature,
                           current_heating_cooling_state, window
                    FROM device_state_history
                    WHERE device_id IN ({placeholders})
                """
                if cutoff_bucket:
                    query += " AND timestamp_bucket >= ?"
                    params.append(cutoff_bucket)
                query += " ORDER BY timestamp_bucket ASC"

                cur.execute(query, params)
                rows = [dict(r) for r in cur.fetchall()]
                if rows:
                    zone_histories.append((zid, int(leader_id) if leader_id is not None else None, rows))
        except sqlite3.OperationalError as e:
            logger.debug(f"[Skill:EarlyStart] Skipping history learning: {e}")
        finally:
            conn.close()

        # Replay each zone cleanly after closing the read connection
        for zid, leader_id, history_rows in zone_histories:
            self.thermal_sessions.pop(zid, None)
            zone_temp = None
            zone_target = None
            heating_by_dev: Dict[int, int] = {}
            last_ts = None

            for hrow in history_rows:
                bucket = str(hrow["timestamp_bucket"])
                if len(bucket) < 14:
                    continue
                try:
                    ts = datetime.datetime.strptime(bucket[:14], "%Y%m%d%H%M%S").timestamp()
                except ValueError:
                    continue

                if last_ts is not None and (ts - last_ts) > 3600:
                    if self._finalize_thermal_session(zid) is not None:
                        learned_sessions += 1
                last_ts = ts

                dev_id = int(hrow["device_id"])
                if hrow["window"] == 1:
                    self.thermal_sessions.pop(zid, None)
                    continue

                if leader_id is None or dev_id == leader_id:
                    if hrow["current_temperature"] is not None:
                        zone_temp = float(hrow["current_temperature"])
                    if hrow["target_temperature"] is not None:
                        zone_target = float(hrow["target_temperature"])

                if hrow["current_heating_cooling_state"] is not None:
                    heating_by_dev[dev_id] = int(hrow["current_heating_cooling_state"])

                zone_heating = 1 if any(v == 1 for v in heating_by_dev.values()) else 0
                if zone_temp is not None:
                    res = self.record_thermal_sample(
                        zid,
                        zone_heating,
                        zone_temp,
                        zone_target,
                        now=ts,
                        track_valve_activity=False,
                    )
                    if res is not None:
                        learned_sessions += 1

            if self._finalize_thermal_session(zid) is not None:
                learned_sessions += 1

        return learned_sessions

    def calculate_preheat_info(
        self,
        zone_id: int,
        current_temp: float,
        next_block_temp: float,
    ) -> Dict[str, Any]:
        """Compute required preheat lookahead minutes using learned thermal rate or fixed fallback."""
        skill = self.get_skill(SKILL_EARLY_START)
        config = skill["config"] if skill else {}
        fallback_lookahead = int(config.get("lookahead_minutes", 30))
        min_deficit = float(config.get("min_temp_deficit", 0.5))
        global_adaptive = bool(config.get("adaptive_learning", True))
        buffer_minutes = int(config.get("preheat_buffer_minutes", 5))

        deficit = next_block_temp - current_temp
        if deficit < min_deficit:
            return {
                "should_preheat": False,
                "lookahead_minutes": 0,
                "deficit": round(deficit, 2),
                "mode": "none",
            }

        profile = self.get_zone_thermal_profile(zone_id)
        weather_comp = bool(config.get("weather_compensation_enabled", True))
        weather = self.get_weather_status() if weather_comp else {}
        outdoor_temp = weather.get("outdoor_temp") if isinstance(weather, dict) else None
        weather_factor = 1.0
        if weather_comp and outdoor_temp is not None and outdoor_temp < 10.0:
            weather_factor = round(min(1.5, 1.0 + (10.0 - float(outdoor_temp)) * 0.02), 2)

        if global_adaptive and profile["adaptive_enabled"] and profile["sample_count"] > 0:
            rate = max(0.2, float(profile["heating_rate_c_per_hour"]))
            raw_minutes = math.ceil((deficit / rate) * 60.0 * weather_factor) + buffer_minutes
            max_cap = int(profile.get("max_preheat_minutes", config.get("default_max_preheat", 120)))
            effective_lookahead = max(10, min(max_cap, raw_minutes))
            return {
                "should_preheat": True,
                "lookahead_minutes": effective_lookahead,
                "deficit": round(deficit, 2),
                "heating_rate_c_per_hour": rate,
                "sample_count": profile["sample_count"],
                "weather_factor": weather_factor,
                "outdoor_temp": outdoor_temp,
                "mode": "adaptive",
            }

        comp_fixed = int(round(fallback_lookahead * weather_factor))
        return {
            "should_preheat": True,
            "lookahead_minutes": comp_fixed,
            "deficit": round(deficit, 2),
            "heating_rate_c_per_hour": profile["heating_rate_c_per_hour"],
            "sample_count": profile["sample_count"],
            "weather_factor": weather_factor,
            "outdoor_temp": outdoor_temp,
            "mode": "fixed",
        }

    def check_early_start(
        self,
        zone_id: int,
        current_temp: float,
        next_block_temp: float,
        minutes_until_block: int,
    ) -> Optional[float]:
        """
        Check if Early Start should begin preheating ahead of next block.
        Uses adaptive thermal learning when samples exist, or configured fallback lookahead.
        Returns the preheat target temperature if applicable, or None.
        """
        if not self.is_skill_enabled(SKILL_EARLY_START, zone_id=zone_id):
            return None

        info = self.calculate_preheat_info(zone_id, current_temp, next_block_temp)
        if not info["should_preheat"]:
            return None

        lookahead = info["lookahead_minutes"]
        if 0 < minutes_until_block <= lookahead:
            logger.info(
                f"[Skill:EarlyStart] Preheating zone {zone_id} to {next_block_temp}°C "
                f"({minutes_until_block}m ahead <= {lookahead}m [{info['mode']}], "
                f"deficit: {info['deficit']:.1f}°C, rate: {info['heating_rate_c_per_hour']:.2f}°C/h)"
            )
            return next_block_temp

        return None

    def check_optimal_stop(
        self,
        zone_id: int,
        current_temp: float,
        current_target: float,
        next_block_temp: float,
        minutes_until_block: int,
    ) -> Optional[float]:
        """
        Optimal Stop (Coast-in): switch early to a lower upcoming block target when the
        room's thermal mass keeps temperature within comfort tolerance until transition.
        Returns the coasting target temperature or None.
        """
        if not self.is_skill_enabled(SKILL_EARLY_START, zone_id=zone_id):
            self.optimal_stop_active.pop(zone_id, None)
            return None

        skill = self.get_skill(SKILL_EARLY_START)
        cfg = skill["config"] if skill else {}
        if not bool(cfg.get("optimal_stop_enabled", True)):
            self.optimal_stop_active.pop(zone_id, None)
            return None

        max_lead = int(cfg.get("optimal_stop_max_lead_minutes", 45))
        min_drop = float(cfg.get("optimal_stop_min_drop_c", 0.5))
        comfort_drop = float(cfg.get("optimal_stop_comfort_drop_c", 0.2))

        if (current_target - next_block_temp) < min_drop:
            self.optimal_stop_active.pop(zone_id, None)
            return None
        if not (0 < minutes_until_block <= max_lead):
            self.optimal_stop_active.pop(zone_id, None)
            return None
        if current_temp < (current_target - 0.1):
            self.optimal_stop_active.pop(zone_id, None)
            return None

        profile = self.get_zone_thermal_profile(zone_id)
        cooling_rate = max(0.05, float(profile.get("cooling_rate_c_per_hour", 0.5)))
        estimated_drop = (cooling_rate * float(minutes_until_block)) / 60.0
        projected_temp = current_temp - estimated_drop

        if projected_temp >= (current_target - comfort_drop):
            self.optimal_stop_active[zone_id] = {
                "coasting_to": float(next_block_temp),
                "minutes_saved": int(minutes_until_block),
                "projected_end_temp": round(projected_temp, 2),
                "cooling_rate_c_per_hour": round(cooling_rate, 2),
            }
            logger.info(
                f"[Skill:OptimalStop] Coasting zone {zone_id} to {next_block_temp}°C "
                f"({minutes_until_block}m before block change, est. end {projected_temp:.1f}°C)"
            )
            return float(next_block_temp)

        self.optimal_stop_active.pop(zone_id, None)
        return None

    # -------------------------------------------------------------------------
    # Skill 4: Air Comfort & Mold Risk Analysis
    # -------------------------------------------------------------------------

    @staticmethod
    def calculate_dew_point(temp: Optional[float], humidity: Optional[float]) -> Optional[float]:
        """Calculate dew point using Magnus-Tetens approximation."""
        if temp is None or humidity is None or humidity <= 0:
            return None
        a = 17.27
        b = 237.7
        alpha = ((a * temp) / (b + temp)) + math.log(humidity / 100.0)
        return round((b * alpha) / (a - alpha), 1)

    @staticmethod
    def calculate_absolute_humidity(
        temp: Optional[float], humidity: Optional[float]
    ) -> Optional[float]:
        """Compute absolute humidity in g/m3 using Magnus saturation vapor formula."""
        if temp is None or humidity is None:
            return None
        rh = max(0.0, min(100.0, float(humidity)))
        t = float(temp)
        sat_vp_hpa = 6.112 * math.exp((17.67 * t) / (t + 243.5))
        ah = (sat_vp_hpa * rh * 2.1674) / (273.15 + t)
        return round(ah, 2)

    @staticmethod
    def calculate_cold_wall_surface(
        indoor_temp: Optional[float],
        indoor_humidity: Optional[float],
        outdoor_temp: Optional[float],
        f_rsi: float = 0.70,
    ) -> Dict[str, Any]:
        """Estimate exterior wall inner surface temperature & RH (ISO 13788)."""
        if indoor_temp is None or indoor_humidity is None or outdoor_temp is None:
            return {
                "wall_surface_temp": None,
                "wall_surface_humidity": None,
                "wall_condensation_risk": False,
            }
        t_in = float(indoor_temp)
        t_out = float(outdoor_temp)
        rh_in = max(0.0, min(100.0, float(indoor_humidity)))
        factor = max(0.40, min(0.95, float(f_rsi)))

        t_surf = t_in - (1.0 - factor) * (t_in - t_out)
        p_sat_in = 610.78 * math.exp((17.27 * t_in) / (237.3 + t_in))
        p_vapor = (rh_in / 100.0) * p_sat_in
        p_sat_surf = 610.78 * math.exp((17.27 * t_surf) / (237.3 + t_surf))
        rh_surf = min(100.0, (p_vapor / max(1e-6, p_sat_surf)) * 100.0)

        return {
            "wall_surface_temp": round(t_surf, 1),
            "wall_surface_humidity": round(rh_surf, 1),
            "wall_condensation_risk": rh_surf >= 80.0,
        }

    def get_weather_status(self) -> Dict[str, Any]:
        """Return configured outdoor weather state used for Air Comfort v2."""
        skill = self.get_skill(SKILL_AIR_COMFORT)
        cfg = skill.get("config", {}) if skill else {}
        out_t = cfg.get("outdoor_temp")
        out_h = cfg.get("outdoor_humidity")
        return {
            "weather_source": cfg.get("weather_source", "manual"),
            "latitude": cfg.get("latitude"),
            "longitude": cfg.get("longitude"),
            "outdoor_temp": float(out_t) if out_t is not None else None,
            "outdoor_humidity": float(out_h) if out_h is not None else None,
            "outdoor_ah_g_m3": self.calculate_absolute_humidity(out_t, out_h),
            "outdoor_updated_at": cfg.get("outdoor_updated_at"),
            "wall_insulation_factor": float(cfg.get("wall_insulation_factor", 0.70)),
            "ventilation_ah_threshold": float(cfg.get("ventilation_ah_threshold", 1.0)),
        }

    def set_outdoor_weather(
        self,
        outdoor_temp: Optional[float] = None,
        outdoor_humidity: Optional[float] = None,
        weather_source: Optional[str] = None,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        wall_insulation_factor: Optional[float] = None,
        ventilation_ah_threshold: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Update outdoor temperature/humidity or weather/wall physics config."""
        updates: Dict[str, Any] = {}
        if outdoor_temp is not None:
            updates["outdoor_temp"] = round(float(outdoor_temp), 1)
            updates["outdoor_updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        if outdoor_humidity is not None:
            updates["outdoor_humidity"] = round(max(0.0, min(100.0, float(outdoor_humidity))), 1)
            updates["outdoor_updated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        if weather_source is not None:
            updates["weather_source"] = str(weather_source)
        if latitude is not None:
            updates["latitude"] = float(latitude)
        if longitude is not None:
            updates["longitude"] = float(longitude)
        if wall_insulation_factor is not None:
            updates["wall_insulation_factor"] = round(
                max(0.40, min(0.95, float(wall_insulation_factor))), 2
            )
        if ventilation_ah_threshold is not None:
            updates["ventilation_ah_threshold"] = round(
                max(0.1, min(10.0, float(ventilation_ah_threshold))), 2
            )
        if updates:
            self.update_skill_config(SKILL_AIR_COMFORT, updates)
        return self.get_weather_status()

    async def fetch_open_meteo_weather(
        self, latitude: Optional[float] = None, longitude: Optional[float] = None
    ) -> Dict[str, Any]:
        """Fetch current outdoor temperature and humidity from Open-Meteo."""
        if aiohttp is None:
            raise RuntimeError("aiohttp is required to fetch Open-Meteo weather")
        st = self.get_weather_status()
        lat = latitude if latitude is not None else st.get("latitude")
        lon = longitude if longitude is not None else st.get("longitude")
        if lat is None or lon is None:
            raise ValueError("Latitude and longitude must be set for Open-Meteo")

        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={float(lat)}&longitude={float(lon)}"
            "&current=temperature_2m,relative_humidity_2m"
        )
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Open-Meteo returned HTTP {resp.status}")
                payload = await resp.json()

        cur = payload.get("current", {})
        temp = cur.get("temperature_2m")
        hum = cur.get("relative_humidity_2m")
        if temp is None or hum is None:
            raise RuntimeError("Open-Meteo response missing temperature/humidity")

        return self.set_outdoor_weather(
            outdoor_temp=float(temp),
            outdoor_humidity=float(hum),
            weather_source="open_meteo",
            latitude=float(lat),
            longitude=float(lon),
        )

    async def maybe_refresh_open_meteo(
        self, max_age_minutes: int = 60, now: Optional[datetime.datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """Auto-refresh Open-Meteo weather in background when stale (hourly)."""
        st = self.get_weather_status()
        if st.get("weather_source") != "open_meteo":
            return None
        if st.get("latitude") is None or st.get("longitude") is None:
            return None
        now_ts = time.time()
        if now is None and (now_ts - self._open_meteo_last_attempt) < 300:
            return None

        updated_str = st.get("outdoor_updated_at")
        now_dt = now or datetime.datetime.now()
        if updated_str:
            try:
                upd_dt = datetime.datetime.fromisoformat(updated_str)
                if (now_dt - upd_dt).total_seconds() < max_age_minutes * 60:
                    return None
            except ValueError:
                pass

        self._open_meteo_last_attempt = now_ts
        try:
            return await self.fetch_open_meteo_weather()
        except Exception as e:
            logger.debug(f"[Weather] Background Open-Meteo refresh failed: {e}")
            return None

    def evaluate_zone_air_comfort(
        self,
        temp: Optional[float],
        humidity: Optional[float],
        outdoor_temp: Optional[float] = None,
        outdoor_humidity: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Compute air comfort, dew point, AH ventilation advice, and cold-wall risk."""
        skill = self.get_skill(SKILL_AIR_COMFORT)
        if skill and not skill.get("enabled", True):
            return None

        config = skill.get("config", {}) if skill else {}
        mold_threshold = float(config.get("mold_risk_humidity", 70.0))
        dry_threshold = float(config.get("dry_air_humidity", 30.0))
        elevated_threshold = max(dry_threshold + 10.0, mold_threshold - 10.0)
        f_rsi = float(config.get("wall_insulation_factor", 0.70))
        ah_vent_thresh = float(config.get("ventilation_ah_threshold", 1.0))

        eff_out_temp = outdoor_temp if outdoor_temp is not None else config.get("outdoor_temp")
        eff_out_hum = (
            outdoor_humidity if outdoor_humidity is not None else config.get("outdoor_humidity")
        )

        dew_point = self.calculate_dew_point(temp, humidity)
        indoor_ah = self.calculate_absolute_humidity(temp, humidity)
        outdoor_ah = self.calculate_absolute_humidity(eff_out_temp, eff_out_hum)
        ah_delta = (
            round(indoor_ah - outdoor_ah, 2)
            if (indoor_ah is not None and outdoor_ah is not None)
            else None
        )
        vent_advisable = bool(ah_delta is not None and ah_delta >= ah_vent_thresh)
        wall_info = self.calculate_cold_wall_surface(temp, humidity, eff_out_temp, f_rsi=f_rsi)

        if temp is None or humidity is None:
            return {
                "temp": temp,
                "humidity": humidity,
                "dew_point": dew_point,
                "indoor_ah_g_m3": None,
                "outdoor_ah_g_m3": outdoor_ah,
                "ah_delta_g_m3": None,
                "ventilation_advisable": None,
                "wall_surface_temp": None,
                "wall_surface_humidity": None,
                "wall_condensation_risk": False,
                "mold_risk": "unknown",
                "mold_risk_label": "Unknown",
                "recommendation": "normal",
                "recommendation_label": "Sensor data unavailable",
                "comfort_level": "unknown",
            }

        # Mold risk calculation based on configured humidity + cold wall surface physics
        wall_rh = wall_info.get("wall_surface_humidity")
        wall_cond_risk = bool(wall_info.get("wall_condensation_risk", False))
        if humidity >= mold_threshold or (wall_rh is not None and wall_rh >= 88.0):
            mold_risk = "high"
            mold_risk_label = "High Mold Risk"
            recommendation = "ventilate"
            if ah_delta is not None and not vent_advisable:
                recommendation_label = "Humid outdoors — use brief cross-ventilation or dehumidify"
            elif wall_cond_risk and wall_info.get("wall_surface_temp") is not None:
                recommendation_label = (
                    f"Cold wall {wall_info['wall_surface_temp']}°C ({wall_rh:.0f}% surf RH) — air out"
                )
            else:
                recommendation_label = "Open window to reduce humidity"
        elif humidity >= elevated_threshold or wall_cond_risk:
            mold_risk = "moderate"
            mold_risk_label = "Cold Wall Risk" if wall_cond_risk else "Elevated Humidity"
            recommendation = "ventilate_soon"
            if vent_advisable:
                recommendation_label = f"Dry air outside (-{ah_delta:.1f} g/m³) — good time to vent"
            elif ah_delta is not None and ah_delta < 0:
                recommendation_label = "Outdoor air is damper — avoid long window opening"
            else:
                recommendation_label = "Consider airing out soon"
        elif humidity < dry_threshold:
            mold_risk = "low"
            mold_risk_label = "Dry Air"
            recommendation = "too_dry"
            recommendation_label = "Air is dry; humidification suggested"
        else:
            mold_risk = "low"
            mold_risk_label = "Optimal"
            recommendation = "optimal"
            recommendation_label = "Indoor climate is optimal"

        # General comfort level
        if humidity > 75:
            comfort_level = "humid"
        elif humidity < dry_threshold:
            comfort_level = "dry"
        elif 20 <= temp <= 23 and 40 <= humidity <= 60:
            comfort_level = "perfect"
        else:
            comfort_level = "comfortable"

        return {
            "temp": temp,
            "humidity": humidity,
            "dew_point": dew_point,
            "indoor_ah_g_m3": indoor_ah,
            "outdoor_ah_g_m3": outdoor_ah,
            "ah_delta_g_m3": ah_delta,
            "ventilation_advisable": vent_advisable if ah_delta is not None else None,
            "wall_surface_temp": wall_info.get("wall_surface_temp"),
            "wall_surface_humidity": wall_rh,
            "wall_condensation_risk": wall_cond_risk,
            "mold_risk": mold_risk,
            "mold_risk_label": mold_risk_label,
            "recommendation": recommendation,
            "recommendation_label": recommendation_label,
            "comfort_level": comfort_level,
        }

    # -------------------------------------------------------------------------
    # Feature 7: Dynamic VTT Mould Index [0..6] & Operative Temperature (T_op)
    # -------------------------------------------------------------------------

    def get_zone_hygrothermal_status(self, zone_id: int) -> Dict[str, Any]:
        """Return persisted VTT Mould Index [0..6], dry hours, and operative boost state."""
        skill = self.get_skill(SKILL_AIR_COMFORT)
        global_op = bool((skill or {}).get("config", {}).get("operative_comfort_enabled", False))
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM zone_hygrothermal_state WHERE zone_id = ?", (zone_id,)
            ).fetchone()
            if row:
                vtt = round(float(row["vtt_index"] or 0.0), 3)
                zone_op = bool(row["operative_comp_enabled"])
                eff_op = global_op or zone_op
                return {
                    "zone_id": zone_id,
                    "vtt_index": vtt,
                    "vtt_dry_hours": round(float(row["vtt_dry_hours"] or 0.0), 1),
                    "vtt_risk": (
                        "critical" if vtt >= 3.0 else ("high" if vtt >= 2.0 else ("moderate" if vtt >= 1.0 else "low"))
                    ),
                    "wall_surface_temp": float(row["last_wall_temp"]) if row["last_wall_temp"] is not None else None,
                    "wall_surface_humidity": float(row["last_rh_surf"]) if row["last_rh_surf"] is not None else None,
                    "last_updated_ts": row["last_updated_ts"],
                    "operative_comp_enabled": zone_op,
                    "operative_effective": eff_op,
                    "operative_temp": None,
                    "operative_boost_c": 0.0,
                }
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
        return {
            "zone_id": zone_id,
            "vtt_index": 0.0,
            "vtt_dry_hours": 0.0,
            "vtt_risk": "low",
            "wall_surface_temp": None,
            "wall_surface_humidity": None,
            "last_updated_ts": None,
            "operative_comp_enabled": False,
            "operative_effective": global_op,
            "operative_temp": None,
            "operative_boost_c": 0.0,
        }

    def set_zone_operative_comp(self, zone_id: int, enabled: bool) -> Dict[str, Any]:
        """Enable or disable per-zone cold-wall Operative Temp (+0.5°C) boost."""
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_hygrothermal_state (zone_id, operative_comp_enabled, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    operative_comp_enabled = excluded.operative_comp_enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, 1 if enabled else 0),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_zone_hygrothermal_status(zone_id)

    def update_zone_hygrothermal(
        self,
        zone_id: int,
        indoor_temp: Optional[float],
        indoor_humidity: Optional[float],
        outdoor_temp: Optional[float] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Update dynamic VTT Mould Growth Index [0..6] and Operative Temperature T_op for a zone.
        Short shower spikes accumulate negligible VTT growth and reset on drying, while
        sustained condensation on cold walls grows the index toward 1..6.
        """
        cur = self.get_zone_hygrothermal_status(zone_id)
        if indoor_temp is None or indoor_humidity is None:
            return cur

        skill = self.get_skill(SKILL_AIR_COMFORT)
        cfg = (skill or {}).get("config", {})
        f_rsi = float(cfg.get("wall_insulation_factor", 0.70))
        eff_out = outdoor_temp if outdoor_temp is not None else cfg.get("outdoor_temp")
        wall_info = self.calculate_cold_wall_surface(indoor_temp, indoor_humidity, eff_out, f_rsi=f_rsi)
        t_wall = wall_info.get("wall_surface_temp")
        rh_surf = wall_info.get("wall_surface_humidity")

        t_air = float(indoor_temp)
        if t_wall is not None:
            mrt = 0.3 * float(t_wall) + 0.7 * t_air
            t_op = round(0.5 * t_air + 0.5 * mrt, 1)
            deficit = max(0.0, t_air - t_op)
            op_boost = min(0.5, round(deficit * 2.0) / 2.0) if cur["operative_effective"] and deficit >= 0.3 else 0.0
        else:
            t_op = round(t_air, 1)
            op_boost = 0.0

        ts = float(now_ts) if now_ts is not None else time.time()
        last_ts = cur.get("last_updated_ts")
        dt_hours = min(6.0, max(0.0, (ts - float(last_ts)) / 3600.0)) if last_ts is not None else 0.0

        vtt = float(cur["vtt_index"])
        dry_hours = float(cur["vtt_dry_hours"])

        if t_wall is not None and rh_surf is not None and dt_hours > 0.0:
            rh_crit = 80.0 if t_wall >= 20.0 else min(100.0, 80.0 + (20.0 - float(t_wall)))
            if float(t_wall) > 0.0 and float(rh_surf) >= rh_crit:
                dry_hours = 0.0
                excess = (float(rh_surf) - rh_crit) / max(1.0, 100.0 - rh_crit)
                temp_factor = min(1.0, float(t_wall) / 20.0)
                vtt = min(6.0, vtt + 0.08 * excess * temp_factor * dt_hours)
            else:
                dry_hours += dt_hours
                if dry_hours >= 24.0:
                    vtt = max(0.0, vtt - 0.015 * dt_hours)
                elif dry_hours >= 6.0:
                    vtt = max(0.0, vtt - 0.004 * dt_hours)

        vtt = round(vtt, 3)
        dry_hours = round(dry_hours, 2)
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_hygrothermal_state (
                    zone_id, vtt_index, vtt_dry_hours, last_rh_surf, last_wall_temp,
                    last_updated_ts, operative_comp_enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    vtt_index = excluded.vtt_index,
                    vtt_dry_hours = excluded.vtt_dry_hours,
                    last_rh_surf = excluded.last_rh_surf,
                    last_wall_temp = excluded.last_wall_temp,
                    last_updated_ts = excluded.last_updated_ts,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    vtt,
                    dry_hours,
                    rh_surf,
                    t_wall,
                    ts,
                    1 if cur["operative_comp_enabled"] else 0,
                ),
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

        return {
            "zone_id": zone_id,
            "vtt_index": vtt,
            "vtt_dry_hours": dry_hours,
            "vtt_risk": (
                "critical" if vtt >= 3.0 else ("high" if vtt >= 2.0 else ("moderate" if vtt >= 1.0 else "low"))
            ),
            "wall_surface_temp": t_wall,
            "wall_surface_humidity": rh_surf,
            "last_updated_ts": ts,
            "operative_comp_enabled": cur["operative_comp_enabled"],
            "operative_effective": cur["operative_effective"],
            "operative_temp": t_op,
            "operative_boost_c": op_boost,
        }

    def get_all_hygrothermal_status(self) -> Dict[int, Dict[str, Any]]:
        """Evaluate/return hygrothermal VTT + T_op metrics for all known zones."""
        res: Dict[int, Dict[str, Any]] = {}
        if not self.api or not getattr(self.api, "state_manager", None):
            return res
        for zid, zinfo in self.api.state_manager.zone_cache.items():
            lid = zinfo.get("leader_device_id")
            st = self.api.state_manager.get_current_state(lid) if lid else {}
            res[zid] = self.update_zone_hygrothermal(
                zid,
                st.get("current_temperature") if isinstance(st, dict) else None,
                st.get("humidity") if isinstance(st, dict) else None,
            )
        return res

    def get_all_air_comfort(self) -> Dict[int, Dict[str, Any]]:
        """Get air comfort + VTT hygrothermal metrics for all zones (empty when skill is disabled)."""
        results = {}
        if not self.is_skill_enabled(SKILL_AIR_COMFORT):
            return results
        if not self.api or not self.api.state_manager:
            return results

        for zone_id, zinfo in self.api.state_manager.zone_cache.items():
            leader_id = zinfo.get("leader_device_id")
            cur_state = self.api.state_manager.get_current_state(leader_id) if leader_id else {}
            temp = cur_state.get("current_temperature")
            hum = cur_state.get("humidity")
            eval_data = self.evaluate_zone_air_comfort(temp, hum)
            if eval_data is None:
                continue
            hygro = self.update_zone_hygrothermal(zone_id, temp, hum)
            eval_data["vtt_index"] = hygro.get("vtt_index", 0.0)
            eval_data["vtt_risk"] = hygro.get("vtt_risk", "low")
            eval_data["operative_temp"] = hygro.get("operative_temp")
            eval_data["operative_boost_c"] = hygro.get("operative_boost_c", 0.0)
            eval_data["zone_id"] = zone_id
            eval_data["zone_name"] = zinfo.get("name", f"Zone {zone_id}")
            results[zone_id] = eval_data

        return results

    # -------------------------------------------------------------------------
    # Skill 5: Care & Protect / System Diagnostics
    # -------------------------------------------------------------------------

    def check_heating_stall(self, zone_id: Optional[int], cur_heating: int, current_temp: Optional[float]):
        """Track heating start time to detect heating stall anomalies."""
        if not zone_id:
            return
        if not self.is_skill_enabled(SKILL_CARE_PROTECT):
            self.heating_start_times.pop(zone_id, None)
            return
        now = time.time()
        if cur_heating == 1 and current_temp is not None:
            if zone_id not in self.heating_start_times:
                self.heating_start_times[zone_id] = {
                    "started_at": now,
                    "start_temp": current_temp,
                    "max_temp": current_temp,
                }
            else:
                entry = self.heating_start_times[zone_id]
                entry["max_temp"] = max(entry["max_temp"], current_temp)
        else:
            self.heating_start_times.pop(zone_id, None)

    def get_diagnostics(self) -> Dict[str, Any]:
        """
        Run diagnostics across heating systems, battery states, and device connectivity.
        """
        anomalies = []
        low_batteries = []
        now = time.time()

        if not self.is_skill_enabled(SKILL_CARE_PROTECT):
            return {
                "status": "disabled",
                "enabled": False,
                "anomalies": [],
                "low_batteries": [],
                "total_issues": 0,
            }

        if not self.api or not self.api.state_manager:
            return {"status": "ok", "enabled": True, "anomalies": [], "low_batteries": []}

        skill = self.get_skill(SKILL_CARE_PROTECT)
        config = skill["config"] if skill else {}
        timeout_min = int(config.get("anomaly_timeout_minutes", 60))
        min_rise = float(config.get("min_temp_increase", 0.2))
        low_batt_thresh = int(config.get("low_battery_threshold", 15))

        # Check heating stall anomalies
        for zone_id, entry in list(self.heating_start_times.items()):
            running_minutes = int((now - entry["started_at"]) / 60)
            if running_minutes >= timeout_min:
                zinfo = self.api.state_manager.zone_cache.get(zone_id, {})
                leader_id = zinfo.get("leader_device_id")
                cur_state = self.api.state_manager.get_current_state(leader_id) if leader_id else {}
                current_temp = cur_state.get("current_temperature", entry["start_temp"])
                rise = current_temp - entry["start_temp"]
                if rise < min_rise:
                    anomalies.append({
                        "zone_id": zone_id,
                        "zone_name": zinfo.get("name", f"Zone {zone_id}"),
                        "running_minutes": running_minutes,
                        "start_temp": entry["start_temp"],
                        "current_temp": current_temp,
                        "issue": "Heating active but room temperature is not rising. Check radiator valve or boiler.",
                    })

        # Check battery health across all devices
        for dev in self.api.state_manager.get_all_devices():
            dev_id = dev.get("device_id")
            cur_state = self.api.state_manager.get_current_state(dev_id) if dev_id else {}
            battery_state = cur_state.get("battery_state")
            battery_level = cur_state.get("battery_level")

            if battery_state == "LOW" or (battery_level is not None and battery_level < low_batt_thresh):
                anomalies.append({
                    "device_id": dev_id,
                    "name": dev.get("name"),
                    "zone_name": dev.get("zone_name"),
                    "battery_level": battery_level,
                    "battery_state": battery_state,
                    "issue": f"Low battery ({battery_level or 'LOW'}%) - replacement recommended.",
                })
                low_batteries.append({
                    "device_id": dev_id,
                    "name": dev.get("name"),
                    "battery_level": battery_level,
                })

        # Check heating dynamics (overshoot & short-cycling over last 7 days)
        dynamics = self.analyze_heating_dynamics(days=7)
        for zid, dyn in dynamics.items():
            zinfo = self.api.state_manager.zone_cache.get(zid, {})
            zname = zinfo.get("name", f"Zone {zid}")
            if dyn["overshoot_events"] >= 3 and dyn["max_overshoot_c"] >= 1.2:
                anomalies.append({
                    "zone_id": zid,
                    "zone_name": zname,
                    "max_overshoot_c": dyn["max_overshoot_c"],
                    "overshoot_events": dyn["overshoot_events"],
                    "issue": (
                        f"Frequent temperature overshoot (+{dyn['max_overshoot_c']:.1f}°C above "
                        f"target across {dyn['overshoot_events']} runs)."
                    ),
                })
            if dyn["short_cycles"] >= 6:
                anomalies.append({
                    "zone_id": zid,
                    "zone_name": zname,
                    "short_cycles": dyn["short_cycles"],
                    "issue": (
                        f"Frequent heating short-cycling ({dyn['short_cycles']} cycles < 15m "
                        "in 7d) — check flow temperature or valve balance."
                    ),
                })

        status = "warning" if anomalies else "ok"
        return {
            "status": status,
            "enabled": True,
            "anomalies": anomalies,
            "low_batteries": low_batteries,
            "heating_dynamics": dynamics,
            "total_issues": len(anomalies),
        }

    # -------------------------------------------------------------------------
    # Actionable Insights + Health Score (0-100) + Escalation + 4h Staleness Guard
    # -------------------------------------------------------------------------

    _SEVERITY_WEIGHTS = {"critical": 25, "high": 15, "medium": 8, "low": 3}
    _SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3, "critical": 4}

    def get_insights(self, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
        """
        Aggregate deduplicated actionable insights across all zones/devices, track duration
        & severity escalation in SQLite, enforce the 4-hour staleness guard, and compute
        a 0-100 Home Health Score.
        """
        now_dt = now or datetime.datetime.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        now_ts = now_dt.timestamp()
        candidates: Dict[str, Dict[str, Any]] = {}

        def _add(key: str, zone_id: Optional[int], zone_name: Optional[str], itype: str, severity: str, title: str, summary: str):
            existing = candidates.get(key)
            if existing and self._SEVERITY_RANK.get(existing["base_severity"], 0) >= self._SEVERITY_RANK.get(severity, 0):
                return
            candidates[key] = {
                "insight_key": key,
                "zone_id": zone_id,
                "zone_name": zone_name,
                "insight_type": itype,
                "base_severity": severity,
                "title": title,
                "summary": summary,
            }

        state_mgr = getattr(self.api, "state_manager", None) if self.api else None
        zones_cache = getattr(state_mgr, "zone_cache", {}) if state_mgr else {}
        offline_map = getattr(self.api, "offline_devices", {}) if self.api else {}

        # 1. Care & Protect anomalies (stalled heating, batteries, overshoot, short-cycling)
        diag = self.get_diagnostics()
        for a in diag.get("anomalies", []):
            zid = a.get("zone_id")
            zname = a.get("zone_name") or (f"Zone {zid}" if zid else "Home")
            if a.get("device_id"):
                lvl = a.get("battery_level")
                sev = "critical" if (lvl is not None and lvl <= 5) else "high"
                _add(
                    f"battery_low:{a['device_id']}",
                    zid,
                    zname,
                    "battery_low",
                    sev,
                    f"Low battery: {a.get('name') or zname}",
                    a.get("issue", "Battery replacement recommended."),
                )
            elif a.get("running_minutes") is not None:
                _add(
                    f"stalled_heating:{zid}",
                    zid,
                    zname,
                    "stalled_heating",
                    "high",
                    f"Stalled heating: {zname}",
                    a.get("issue", "Heating active without temperature rise."),
                )
            elif a.get("overshoot_events") is not None:
                _add(
                    f"overshoot:{zid}",
                    zid,
                    zname,
                    "overshoot",
                    "medium",
                    f"Temperature overshoot: {zname}",
                    a.get("issue", "Frequent overshoot detected."),
                )
            elif a.get("short_cycles") is not None:
                _add(
                    f"short_cycling:{zid}",
                    zid,
                    zname,
                    "short_cycling",
                    "medium",
                    f"Short-cycling: {zname}",
                    a.get("issue", "Frequent short cycles detected."),
                )

        # 2. 4-hour Staleness Guard (offline devices or stale readings > 4h)
        if state_mgr and hasattr(state_mgr, "get_all_devices"):
            for dev in state_mgr.get_all_devices():
                dev_id = dev.get("device_id")
                zid = dev.get("zone_id")
                zname = dev.get("zone_name") or dev.get("name") or f"Device {dev_id}"
                stale_hours = None
                if isinstance(offline_map, dict) and dev_id in offline_map:
                    stale_hours = max(0.0, (time.time() - float(offline_map[dev_id])) / 3600.0)
                else:
                    cur_s = state_mgr.get_current_state(dev_id) if hasattr(state_mgr, "get_current_state") else {}
                    last_upd = cur_s.get("last_update") if isinstance(cur_s, dict) else None
                    if last_upd is not None:
                        age_h = (time.time() - float(last_upd)) / 3600.0
                        if age_h >= 4.0:
                            stale_hours = age_h
                    elif dev.get("last_seen"):
                        parsed = self._parse_iso_dt(dev.get("last_seen"))
                        if parsed is not None:
                            age_h = (now_dt - parsed).total_seconds() / 3600.0
                            if age_h >= 4.0:
                                stale_hours = age_h

                if stale_hours is not None:
                    _add(
                        f"device_stale:{dev_id}",
                        zid,
                        zname,
                        "device_stale",
                        "high",
                        f"Offline / stale sensor: {dev.get('name') or zname}",
                        f"No fresh update for {stale_hours:.1f}h (4h staleness guard).",
                    )

        # 3. Air Comfort & VTT Mold Risk (deduplicated per zone: mold + ventilation merged)
        air_map = self.get_all_air_comfort()
        for zid, ac in air_map.items():
            mr = ac.get("mold_risk")
            vtt_val = ac.get("vtt_index", 0.0)
            vtt_risk = ac.get("vtt_risk", "low")
            if mr in ("high", "moderate") or vtt_risk in ("moderate", "high", "critical"):
                sev = (
                    "critical" if vtt_risk == "critical"
                    else ("high" if (mr == "high" or vtt_risk == "high") else "medium")
                )
                zname = ac.get("zone_name") or f"Zone {zid}"
                vtt_txt = f" · VTT {vtt_val:.2f}/6" if vtt_val > 0 else ""
                _add(
                    f"mold_risk:{zid}",
                    zid,
                    zname,
                    "mold_risk",
                    sev,
                    f"Humidity & mold risk: {zname}",
                    f"Humidity {ac.get('humidity')}%, dew point {ac.get('dew_point')}°C{vtt_txt} — {ac.get('recommendation_label', mr)}",
                )

        # 3b. Ventilation overdue tracker ("Sidst udluftet")
        try:
            for zid, vst in self.get_all_ventilation_status(now=now_dt).items():
                if vst.get("status") == "overdue" and vst.get("hours_since_aired") is not None:
                    zname = vst.get("zone_name") or f"Zone {zid}"
                    hrs = vst["hours_since_aired"]
                    _add(
                        f"ventilation_overdue:{zid}",
                        zid,
                        zname,
                        "ventilation_overdue",
                        "low",
                        f"Fresh air needed: {zname}",
                        f"Last aired {hrs:.0f}h ago (threshold {vst.get('remind_after_hours', 24)}h).",
                    )
        except Exception:
            pass

        # 4. Hydraulic Balance (slow flow rooms)
        try:
            bal = self.get_hydraulic_balance_report()
            for zentry in bal.get("zones", []):
                if zentry.get("status") == "slow":
                    zid = zentry.get("zone_id")
                    zname = zentry.get("zone_name") or f"Zone {zid}"
                    _add(
                        f"hydraulic_slow:{zid}",
                        zid,
                        zname,
                        "hydraulic_slow",
                        "low",
                        f"Slow heating balance: {zname}",
                        f"Heats at {zentry.get('heating_rate_c_per_hour')}°C/h vs house median {bal.get('median_rate_c_per_hour')}°C/h.",
                    )
        except Exception:
            pass

        # 5. Open Window stuck open (> 45 min)
        for zid, ow in self.get_open_window_status().items():
            opened_at = ow.get("opened_at")
            if opened_at and (time.time() - float(opened_at)) >= 2700:
                mins = int((time.time() - float(opened_at)) // 60)
                zname = ow.get("zone_name") or f"Zone {zid}"
                _add(
                    f"open_window_long:{zid}",
                    zid,
                    zname,
                    "open_window_long",
                    "medium",
                    f"Window open > 45m: {zname}",
                    f"Window open detection active for {mins} minutes.",
                )

        # 6. Away mode active heating without guest exemption
        away_st = self.get_away_status()
        if away_st.get("enabled") and away_st.get("is_away") and zones_cache:
            guest_on = bool(away_st.get("guest_mode", False))
            for zid, zinfo in zones_cache.items():
                if zinfo.get("presence_mode") == "occupied" or (guest_on and zinfo.get("guest_exempt")):
                    continue
                lid = zinfo.get("leader_device_id")
                cur_s = state_mgr.get_current_state(lid) if (lid and state_mgr) else {}
                tgt = cur_s.get("target_temperature") if isinstance(cur_s, dict) else None
                cur_h = cur_s.get("current_heating_cooling_state") if isinstance(cur_s, dict) else 0
                if cur_h == 1 and tgt is not None and float(tgt) > float(away_st["away_temp"]) + 1.0:
                    zname = zinfo.get("name", f"Zone {zid}")
                    _add(
                        f"away_heating:{zid}",
                        zid,
                        zname,
                        "away_heating",
                        "medium",
                        f"Heating while Away: {zname}",
                        f"Target is {tgt:.1f}°C (above Away target {away_st['away_temp']:.1f}°C).",
                    )

        # Persist & apply auto-escalation rules
        resolved_keys: List[str] = []
        enriched: List[Dict[str, Any]] = []
        conn = self._get_connection()
        try:
            existing_rows = {
                r["insight_key"]: dict(r)
                for r in conn.execute("SELECT * FROM insight_history").fetchall()
            }
            for key, item in candidates.items():
                prev = existing_rows.get(key)
                if prev and not prev.get("resolved_at"):
                    first_iso = prev["first_seen_at"] or now_iso
                else:
                    first_iso = now_iso

                try:
                    first_dt = datetime.datetime.fromisoformat(str(first_iso).replace(" ", "T")[:19])
                    persisting_hours = max(0.0, (now_dt - first_dt).total_seconds() / 3600.0)
                except ValueError:
                    persisting_hours = 0.0
                persisting_days = persisting_hours / 24.0

                sev = item["base_severity"]
                itype = item["insight_type"]
                if itype == "mold_risk":
                    if persisting_days >= 7.0:
                        sev = "critical"
                    elif persisting_days >= 3.0 and self._SEVERITY_RANK.get(sev, 0) < 3:
                        sev = "high"
                elif itype == "battery_low" and persisting_days >= 14.0:
                    sev = "critical"
                elif itype == "device_stale" and persisting_days >= 2.0:
                    sev = "critical"
                elif itype == "stalled_heating" and persisting_days >= 1.0:
                    sev = "critical"
                elif itype in ("overshoot", "short_cycling") and persisting_days >= 7.0:
                    sev = "high"

                conn.execute(
                    """
                    INSERT INTO insight_history (
                        insight_key, zone_id, insight_type, first_seen_at, last_seen_at,
                        resolved_at, base_severity, current_severity, title, summary
                    )
                    VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                    ON CONFLICT(insight_key) DO UPDATE SET
                        first_seen_at = CASE WHEN insight_history.resolved_at IS NOT NULL THEN excluded.first_seen_at ELSE insight_history.first_seen_at END,
                        last_seen_at = excluded.last_seen_at,
                        resolved_at = NULL,
                        base_severity = excluded.base_severity,
                        current_severity = excluded.current_severity,
                        title = excluded.title,
                        summary = excluded.summary
                    """,
                    (
                        key,
                        item["zone_id"],
                        itype,
                        first_iso,
                        now_iso,
                        item["base_severity"],
                        sev,
                        item["title"],
                        item["summary"],
                    ),
                )
                enriched.append({
                    **item,
                    "severity": sev,
                    "escalated": sev != item["base_severity"],
                    "first_seen_at": first_iso,
                    "persisting_hours": round(persisting_hours, 1),
                    "persisting_days": int(persisting_days),
                })

            for old_key, prev in existing_rows.items():
                if old_key not in candidates and not prev.get("resolved_at"):
                    resolved_keys.append(old_key)
                    conn.execute(
                        "UPDATE insight_history SET resolved_at = ? WHERE insight_key = ?",
                        (now_iso, old_key),
                    )
            conn.commit()

            cutoff_7d = (now_dt - datetime.timedelta(days=7)).isoformat(timespec="seconds")
            opened_7d = conn.execute(
                "SELECT COUNT(*) FROM insight_history WHERE first_seen_at >= ?", (cutoff_7d,)
            ).fetchone()[0]
            resolved_7d = conn.execute(
                "SELECT COUNT(*) FROM insight_history WHERE resolved_at IS NOT NULL AND resolved_at >= ?",
                (cutoff_7d,),
            ).fetchone()[0]
        except sqlite3.OperationalError:
            opened_7d = len(candidates)
            resolved_7d = 0
        finally:
            conn.close()

        enriched.sort(key=lambda x: (-self._SEVERITY_RANK.get(x["severity"], 0), -(x["persisting_hours"])))
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        deduction = 0
        for ins in enriched:
            s = ins["severity"]
            counts[s] = counts.get(s, 0) + 1
            deduction += self._SEVERITY_WEIGHTS.get(s, 0)
        health_score = max(0, min(100, 100 - deduction))
        top_severity = enriched[0]["severity"] if enriched else "none"
        summary = (
            " · ".join(i["title"] for i in enriched[:3])
            if enriched
            else "All zones and devices healthy"
        )

        return {
            "health_score": health_score,
            "status": "ok" if not enriched else top_severity,
            "top_severity": top_severity,
            "total_active": len(enriched),
            "counts": counts,
            "summary": summary,
            "insights": enriched,
            "weekly_digest": {
                "opened_7d": int(opened_7d),
                "resolved_7d": int(resolved_7d),
                "recently_resolved": len(resolved_keys),
            },
            "generated_at": now_iso,
        }

    # -------------------------------------------------------------------------
    # Skill 6: Valve Exercise (Summer Flush)
    # -------------------------------------------------------------------------

    def record_valve_activity(self, zone_id: int, timestamp: Optional[float] = None):
        """Record latest normal heating movement for a zone so summer inactivity resets."""
        if not isinstance(zone_id, int) or zone_id <= 0 or zone_id in self.valve_exercise_active:
            return
        dt_str = datetime.datetime.fromtimestamp(
            timestamp if timestamp is not None else time.time()
        ).strftime("%Y-%m-%d %H:%M:%S")
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_valve_exercise (zone_id, last_active_heating_at, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    last_active_heating_at = excluded.last_active_heating_at,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, dt_str),
            )
            conn.commit()
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    def _get_last_heating_from_history(self, zone_id: int) -> Optional[str]:
        """Look up most recent heating activity in device_state_history as ISO timestamp string."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT device_id FROM devices WHERE zone_id = ?", (zone_id,))
            dev_ids = [int(r["device_id"]) for r in cur.fetchall()]
            if not dev_ids:
                return None
            placeholders = ",".join("?" for _ in dev_ids)
            cur.execute(
                f"""
                SELECT MAX(timestamp_bucket) as max_b
                FROM device_state_history
                WHERE device_id IN ({placeholders})
                  AND (current_heating_cooling_state = 1 OR valve_position > 10)
                """,
                dev_ids,
            )
            row = cur.fetchone()
            if row and row["max_b"]:
                b = str(row["max_b"])
                if len(b) >= 14:
                    dt = datetime.datetime.strptime(b[:14], "%Y%m%d%H%M%S")
                    return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        finally:
            conn.close()
        return None

    @staticmethod
    def _parse_iso_dt(dt_str: Optional[str]) -> Optional[datetime.datetime]:
        if not dt_str:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.datetime.strptime(str(dt_str)[:19], fmt)
            except ValueError:
                continue
        return None

    def get_zone_valve_status(
        self, zone_id: int, now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        """Return valve exercise status, inactivity days, and active flush info for a zone."""
        now_dt = now or datetime.datetime.now()
        skill = self.get_skill(SKILL_VALVE_EXERCISE)
        cfg = skill["config"] if skill else {}
        inactivity_days = int(cfg.get("inactivity_days", 14))

        last_heating_str = None
        last_exercised_str = None
        exercise_count = 0

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT last_active_heating_at, last_exercised_at, exercise_count
                FROM zone_valve_exercise
                WHERE zone_id = ?
                """,
                (zone_id,),
            )
            row = cur.fetchone()
            if row:
                last_heating_str = row["last_active_heating_at"]
                last_exercised_str = row["last_exercised_at"]
                exercise_count = int(row["exercise_count"] or 0)
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

        if last_heating_str is None:
            hist_str = self._get_last_heating_from_history(zone_id)
            if hist_str:
                last_heating_str = hist_str

        dt_heat = self._parse_iso_dt(last_heating_str)
        dt_ex = self._parse_iso_dt(last_exercised_str)
        latest_move = max([d for d in (dt_heat, dt_ex) if d is not None], default=None)

        days_inactive = None
        needs_exercise = False
        if latest_move is not None:
            days_inactive = max(0, int((now_dt - latest_move).total_seconds() // 86400))
            needs_exercise = days_inactive >= inactivity_days

        active_info = self.valve_exercise_active.get(zone_id)
        remaining_seconds = None
        if active_info:
            elapsed = time.time() - active_info["started_at"]
            total_sec = active_info["duration_minutes"] * 60
            remaining_seconds = max(0, int(total_sec - elapsed))

        return {
            "zone_id": zone_id,
            "last_active_heating_at": last_heating_str,
            "last_exercised_at": last_exercised_str,
            "exercise_count": exercise_count,
            "days_inactive": days_inactive,
            "inactivity_threshold_days": inactivity_days,
            "needs_exercise": needs_exercise,
            "is_exercising": active_info is not None,
            "remaining_seconds": remaining_seconds,
        }

    def get_all_valve_exercise_status(self, now: Optional[datetime.datetime] = None) -> Dict[int, Dict[str, Any]]:
        """Get valve exercise status for all heating zones."""
        statuses: Dict[int, Dict[str, Any]] = {}
        zone_map: Dict[int, Dict[str, Any]] = {}

        if self.api and getattr(self.api, "state_manager", None) and getattr(self.api.state_manager, "zone_cache", None):
            for zid, zinfo in self.api.state_manager.zone_cache.items():
                zone_map[zid] = zinfo

        if not zone_map:
            conn = self._get_connection()
            try:
                cur = conn.cursor()
                cur.execute("SELECT zone_id, name, zone_type FROM zones")
                for r in cur.fetchall():
                    zone_map[int(r["zone_id"])] = dict(r)
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()

        for zid, zinfo in sorted(zone_map.items()):
            ztype = (zinfo.get("zone_type") or "HEATING").upper()
            if ztype not in ("HEATING", ""):
                continue
            st = self.get_zone_valve_status(zid, now=now)
            st["zone_name"] = zinfo.get("name", f"Zone {zid}")
            statuses[zid] = st

        return statuses

    async def exercise_zone(
        self,
        zone_id: int,
        duration_minutes: Optional[int] = None,
        exercise_temp: Optional[float] = None,
        trigger: str = "manual",
        wait: bool = False,
    ) -> Dict[str, Any]:
        """Open a zone's radiator valve briefly to prevent calcification, then restore."""
        if not self.api or not self.api.state_manager:
            raise ValueError("API or state manager not initialized")

        if zone_id in self.window_saved_states:
            return {"zone_id": zone_id, "status": "skipped", "reason": "open_window"}

        if zone_id in self.valve_exercise_active:
            return {"zone_id": zone_id, "status": "already_active"}

        skill = self.get_skill(SKILL_VALVE_EXERCISE)
        cfg = skill["config"] if skill else {}
        dur_min = max(1, min(30, int(duration_minutes if duration_minutes is not None else cfg.get("duration_minutes", 5))))
        target_t = float(exercise_temp if exercise_temp is not None else cfg.get("exercise_temp", 28.0))

        zone_info = self.api.state_manager.zone_cache.get(zone_id, {})
        leader_id = zone_info.get("leader_device_id")
        cur_state = self.api.state_manager.get_current_state(leader_id) if leader_id else {}
        saved_temp = cur_state.get("target_temperature", 20.0) if isinstance(cur_state, dict) else 20.0
        saved_mode = cur_state.get("target_heating_cooling_state", 0) if isinstance(cur_state, dict) else 0

        self.valve_exercise_active[zone_id] = {
            "started_at": time.time(),
            "duration_minutes": dur_min,
            "saved_temp": saved_temp,
            "saved_mode": saved_mode,
            "trigger": trigger,
            "task": None,
        }

        logger.info(
            f"[Skill:ValveExercise] Starting {trigger} flush on zone {zone_id} "
            f"({target_t}°C for {dur_min}m; saved={saved_temp}°C/mode={saved_mode})"
        )

        success = await self.api.set_zone_temperature(zone_id, target_t, heating_enabled=True)
        if not success:
            self.valve_exercise_active.pop(zone_id, None)
            return {"zone_id": zone_id, "status": "failed"}

        if hasattr(self.api, "broadcast_event"):
            await self.api.broadcast_event({
                "type": "skill_valve_exercise",
                "zone_id": zone_id,
                "status": "started",
                "duration_minutes": dur_min,
            })

        async def _finish_after_duration():
            try:
                await asyncio.sleep(dur_min * 60)
                await self.restore_valve_exercise(zone_id, completed=True)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"[Skill:ValveExercise] Error completing flush for zone {zone_id}: {e}")

        if wait:
            await _finish_after_duration()
            return {"zone_id": zone_id, "status": "completed", "duration_minutes": dur_min}

        task = asyncio.create_task(_finish_after_duration())
        if zone_id in self.valve_exercise_active:
            self.valve_exercise_active[zone_id]["task"] = task

        return {"zone_id": zone_id, "status": "started", "duration_minutes": dur_min}

    async def restore_valve_exercise(self, zone_id: int, completed: bool = True):
        """Restore zone heating back to its previous state after a valve flush."""
        info = self.valve_exercise_active.pop(zone_id, None)
        if info:
            task = info.get("task")
            if task and not task.done() and asyncio.current_task() is not task:
                task.cancel()

        if completed:
            now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn = self._get_connection()
            try:
                conn.execute(
                    """
                    INSERT INTO zone_valve_exercise (zone_id, last_exercised_at, exercise_count, updated_at)
                    VALUES (?, ?, 1, CURRENT_TIMESTAMP)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        last_exercised_at = excluded.last_exercised_at,
                        exercise_count = zone_valve_exercise.exercise_count + 1,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (zone_id, now_str),
                )
                conn.commit()
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()

        if self.api:
            away_st = self.get_away_status()
            scheduler = getattr(self.api, "scheduler", None)
            is_sched = False
            if scheduler and hasattr(scheduler, "get_zone_schedule"):
                try:
                    sched_cfg = scheduler.get_zone_schedule(zone_id)
                    if asyncio.iscoroutine(sched_cfg):
                        sched_cfg = await sched_cfg
                    if isinstance(sched_cfg, dict):
                        is_sched = sched_cfg.get("enabled", False)
                except Exception:
                    is_sched = False

            if away_st.get("enabled") and away_st.get("is_away"):
                await self.api.set_zone_temperature(zone_id, away_st.get("away_temp", 16.0), heating_enabled=True)
            elif is_sched and scheduler:
                await scheduler.evaluate_zone(zone_id, force=True)
            elif info:
                orig_temp = info.get("saved_temp", 20.0)
                orig_mode = info.get("saved_mode", 0)
                await self.api.set_zone_temperature(zone_id, orig_temp, heating_enabled=(orig_mode != 0))

            if hasattr(self.api, "broadcast_event"):
                await self.api.broadcast_event({
                    "type": "skill_valve_exercise",
                    "zone_id": zone_id,
                    "status": "completed" if completed else "cancelled",
                })

        logger.info(f"[Skill:ValveExercise] Restored zone {zone_id} (completed={completed})")

    async def run_valve_exercise(
        self,
        zone_id: Optional[int] = None,
        trigger: str = "manual",
    ) -> Dict[str, Any]:
        """Run valve exercise on one specific zone or all heating zones."""
        if zone_id is not None:
            res = await self.exercise_zone(zone_id, trigger=trigger, wait=False)
            return {"status": res.get("status"), "zones": [zone_id], "details": {zone_id: res}}

        statuses = self.get_all_valve_exercise_status()
        target_zones = list(statuses.keys())
        if not target_zones:
            return {"status": "no_zones", "zones": []}

        skill = self.get_skill(SKILL_VALVE_EXERCISE)
        cfg = skill["config"] if skill else {}
        stagger = bool(cfg.get("stagger_zones", True))

        if not stagger:
            results = {}
            for zid in target_zones:
                results[zid] = await self.exercise_zone(zid, trigger=trigger, wait=False)
            return {"status": "started", "staggered": False, "zones": target_zones, "details": results}

        # Staggered sequential execution in background
        if self.valve_exercise_batch_task and not self.valve_exercise_batch_task.done():
            return {"status": "already_running", "staggered": True, "zones": target_zones}

        async def _run_staggered():
            try:
                for zid in target_zones:
                    await self.exercise_zone(zid, trigger=trigger, wait=True)
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(f"[Skill:ValveExercise] Staggered batch failed: {e}")

        self.valve_exercise_batch_task = asyncio.create_task(_run_staggered())
        return {"status": "started", "staggered": True, "zones": target_zones}

    async def cancel_valve_exercise(self, zone_id: Optional[int] = None) -> Dict[str, Any]:
        """Cancel active or queued valve exercises and restore normal zone states."""
        if zone_id is None:
            if self.valve_exercise_batch_task and not self.valve_exercise_batch_task.done():
                self.valve_exercise_batch_task.cancel()
            active_ids = list(self.valve_exercise_active.keys())
            for zid in active_ids:
                await self.restore_valve_exercise(zid, completed=False)
            return {"status": "cancelled", "zones": active_ids}

        await self.restore_valve_exercise(zone_id, completed=False)
        return {"status": "cancelled", "zones": [zone_id]}

    async def check_and_run_valve_exercise(self, now: Optional[datetime.datetime] = None) -> List[int]:
        """Periodic check called by LocalScheduler to trigger summer valve flush when due."""
        if not self.is_skill_enabled(SKILL_VALVE_EXERCISE):
            return []
        if self.valve_exercise_active or (self.valve_exercise_batch_task and not self.valve_exercise_batch_task.done()):
            return []

        now_dt = now or datetime.datetime.now()
        skill = self.get_skill(SKILL_VALVE_EXERCISE)
        cfg = skill["config"] if skill else {}
        preferred_hour = int(cfg.get("preferred_hour", 12))

        if now_dt.hour != preferred_hour:
            return []

        statuses = self.get_all_valve_exercise_status(now=now_dt)
        due_zones = [zid for zid, st in statuses.items() if st.get("needs_exercise")]
        if not due_zones:
            return []

        logger.info(f"[Skill:ValveExercise] Scheduled summer flush due for zones: {due_zones}")
        stagger = bool(cfg.get("stagger_zones", True))
        if stagger:
            async def _run_due():
                try:
                    for zid in due_zones:
                        await self.exercise_zone(zid, trigger="auto", wait=True)
                        await asyncio.sleep(2)
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.error(f"[Skill:ValveExercise] Scheduled flush error: {e}")

            self.valve_exercise_batch_task = asyncio.create_task(_run_due())
        else:
            for zid in due_zones:
                await self.exercise_zone(zid, trigger="auto", wait=False)

        return due_zones

    # -------------------------------------------------------------------------
    # Skill 7: Temperature Limits, Child Lock & Heating Duration Analytics
    # -------------------------------------------------------------------------

    def get_zone_limits(self, zone_id: int) -> Dict[str, Any]:
        """Get configured min/max temperature limits and child lock state for a zone."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT zone_id, min_temp, max_temp, child_lock FROM zone_temperature_limits WHERE zone_id = ?",
                (zone_id,),
            ).fetchone()
            if not row:
                return {"zone_id": zone_id, "min_temp": None, "max_temp": None, "child_lock": False}
            return {
                "zone_id": row["zone_id"],
                "min_temp": float(row["min_temp"]) if row["min_temp"] is not None else None,
                "max_temp": float(row["max_temp"]) if row["max_temp"] is not None else None,
                "child_lock": bool(row["child_lock"]),
            }
        finally:
            conn.close()

    def get_all_zone_limits(self) -> Dict[int, Dict[str, Any]]:
        """Get temperature limits and child lock states for all configured zones."""
        conn = self._get_connection()
        results: Dict[int, Dict[str, Any]] = {}
        try:
            for row in conn.execute(
                "SELECT zone_id, min_temp, max_temp, child_lock FROM zone_temperature_limits"
            ).fetchall():
                results[row["zone_id"]] = {
                    "zone_id": row["zone_id"],
                    "min_temp": float(row["min_temp"]) if row["min_temp"] is not None else None,
                    "max_temp": float(row["max_temp"]) if row["max_temp"] is not None else None,
                    "child_lock": bool(row["child_lock"]),
                }
            return results
        finally:
            conn.close()

    def set_zone_limits(
        self,
        zone_id: int,
        min_temp: Optional[float] = None,
        max_temp: Optional[float] = None,
        child_lock: Optional[bool] = None,
        clear_min: bool = False,
        clear_max: bool = False,
    ) -> Dict[str, Any]:
        """Save per-zone temperature guard limits and child lock flag."""
        cur = self.get_zone_limits(zone_id)
        new_min = None if clear_min else (float(min_temp) if min_temp is not None else cur["min_temp"])
        new_max = None if clear_max else (float(max_temp) if max_temp is not None else cur["max_temp"])
        new_lock = bool(child_lock) if child_lock is not None else cur["child_lock"]

        if new_min is not None and not (5.0 <= new_min <= 30.0):
            raise ValueError("min_temp must be between 5.0 and 30.0°C")
        if new_max is not None and not (5.0 <= new_max <= 30.0):
            raise ValueError("max_temp must be between 5.0 and 30.0°C")
        if new_min is not None and new_max is not None and new_min > new_max:
            raise ValueError("min_temp cannot exceed max_temp")

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_temperature_limits (zone_id, min_temp, max_temp, child_lock, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    min_temp = excluded.min_temp,
                    max_temp = excluded.max_temp,
                    child_lock = excluded.child_lock,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, new_min, new_max, 1 if new_lock else 0),
            )
            conn.commit()
            return self.get_zone_limits(zone_id)
        finally:
            conn.close()

    def clamp_temperature_for_zone(
        self, zone_id: int, temperature: float
    ) -> Tuple[float, Optional[str]]:
        """Clamp target temperature against configured zone min/max limits."""
        limits = self.get_zone_limits(zone_id)
        min_t = limits.get("min_temp")
        max_t = limits.get("max_temp")
        if min_t is not None and temperature < min_t:
            return min_t, f"clamped to zone minimum ({min_t:.1f}°C)"
        if max_t is not None and temperature > max_t:
            return max_t, f"clamped to zone maximum ({max_t:.1f}°C)"
        return temperature, None

    async def enforce_zone_temperature_limits(
        self, zone_id: int, observed_target: Optional[float]
    ) -> Optional[float]:
        """Push physical dial changes back inside configured zone min/max bounds."""
        if observed_target is None or not self.api:
            return None
        clamped, reason = self.clamp_temperature_for_zone(zone_id, float(observed_target))
        if not reason:
            return None

        now_ts = time.time()
        if now_ts - self._limit_enforce_cooldown.get(zone_id, 0.0) < 5.0:
            return None
        self._limit_enforce_cooldown[zone_id] = now_ts

        logger.info(
            f"[TempLimits] Zone {zone_id} observed {observed_target:.1f}°C ({reason}); enforcing {clamped:.1f}°C"
        )
        await self.api.set_zone_temperature(zone_id, clamped)
        return clamped

    def get_all_heating_stats(
        self, now: Optional[datetime.datetime] = None, cache_seconds: float = 60.0
    ) -> Dict[int, Dict[str, Any]]:
        """Compute today's, last-24h, and 7-day active heating minutes per zone from history."""
        now_ts = time.time()
        if (
            now is None
            and self._heating_stats_cache is not None
            and (now_ts - self._heating_stats_cache[0]) < cache_seconds
        ):
            return self._heating_stats_cache[1]

        now_dt = now or datetime.datetime.now()
        today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        day24_start = now_dt - datetime.timedelta(hours=24)
        week_start = now_dt - datetime.timedelta(days=7)
        cutoff_bucket = week_start.strftime("%Y%m%d%H%M%S")

        results: Dict[int, Dict[str, Any]] = {}
        if not self.api or not getattr(self.api, "state_manager", None):
            return results

        sm = self.api.state_manager
        dev_to_zones: Dict[int, List[int]] = {}
        for zid, zinfo in getattr(sm, "zone_cache", {}).items():
            results[zid] = {"today_minutes": 0, "last_24h_minutes": 0, "week_minutes": 0}
            leader_id = zinfo.get("leader_device_id")
            if zinfo.get("is_circuit_driver"):
                valve_devs = [
                    did for did, dinfo in getattr(sm, "device_info_cache", {}).items()
                    if dinfo.get("zone_id") == zid and not dinfo.get("is_circuit_driver")
                ]
                target_dev = valve_devs[0] if valve_devs else leader_id
            else:
                target_dev = leader_id
            if target_dev is not None:
                dev_to_zones.setdefault(target_dev, []).append(zid)

        if not dev_to_zones:
            return results

        conn = self._get_connection()
        try:
            placeholders = ",".join("?" for _ in dev_to_zones)
            rows = conn.execute(
                f"""
                SELECT device_id, timestamp_bucket, current_heating_cooling_state
                FROM device_state_history
                WHERE device_id IN ({placeholders})
                  AND timestamp_bucket >= ?
                  AND current_heating_cooling_state IS NOT NULL
                ORDER BY device_id ASC, timestamp_bucket ASC
                """,
                (*dev_to_zones.keys(), cutoff_bucket),
            ).fetchall()
        finally:
            conn.close()

        per_dev: Dict[int, List[Tuple[datetime.datetime, int]]] = {}
        for r in rows:
            bkt = r["timestamp_bucket"]
            try:
                dt = datetime.datetime.strptime(bkt[:14], "%Y%m%d%H%M%S")
            except (ValueError, TypeError):
                continue
            per_dev.setdefault(r["device_id"], []).append((dt, int(r["current_heating_cooling_state"])))

        max_gap = 60.0  # cap per-interval carry to 60 min so offline gaps don't overcount
        for did, samples in per_dev.items():
            if not samples:
                continue
            today_sec = 0.0
            h24_sec = 0.0
            week_sec = 0.0
            # Include tail up to now_dt (capped at max_gap)
            extended = samples + [(now_dt, samples[-1][1])]
            for idx in range(len(samples)):
                t0, state0 = extended[idx]
                t1, _ = extended[idx + 1]
                if state0 != 1:
                    continue
                t1_capped = min(t1, t0 + datetime.timedelta(minutes=max_gap))
                if t1_capped <= t0:
                    continue
                if t1_capped > week_start:
                    week_sec += (t1_capped - max(t0, week_start)).total_seconds()
                if t1_capped > day24_start:
                    h24_sec += (t1_capped - max(t0, day24_start)).total_seconds()
                if t1_capped > today_start:
                    today_sec += (t1_capped - max(t0, today_start)).total_seconds()

            for zid in dev_to_zones.get(did, []):
                results[zid] = {
                    "today_minutes": int(round(today_sec / 60.0)),
                    "last_24h_minutes": int(round(h24_sec / 60.0)),
                    "week_minutes": int(round(week_sec / 60.0)),
                }

        if now is None:
            self._heating_stats_cache = (now_ts, results)
        return results

    def analyze_heating_dynamics(
        self, days: int = 7, now: Optional[datetime.datetime] = None
    ) -> Dict[int, Dict[str, Any]]:
        """Analyze overshoot and short-cycling (<15m runs) from device_state_history."""
        now_dt = now or datetime.datetime.now()
        cutoff = (now_dt - datetime.timedelta(days=int(days))).strftime("%Y%m%d%H%M%S")
        dev_to_zones: Dict[int, List[int]] = {}
        if self.api and getattr(self.api, "state_manager", None):
            for zid, zinfo in self.api.state_manager.zone_cache.items():
                ztype = (zinfo.get("zone_type") or "HEATING").upper()
                lid = zinfo.get("leader_device_id")
                if ztype == "HEATING" and lid:
                    dev_to_zones.setdefault(lid, []).append(zid)

        conn = self._get_connection()
        results: Dict[int, Dict[str, Any]] = {}
        try:
            if not dev_to_zones:
                for r in conn.execute(
                    "SELECT zone_id, leader_device_id FROM zones "
                    "WHERE leader_device_id IS NOT NULL"
                ).fetchall():
                    dev_to_zones.setdefault(int(r["leader_device_id"]), []).append(int(r["zone_id"]))
            if not dev_to_zones:
                return results
            placeholders = ",".join("?" for _ in dev_to_zones)
            rows = conn.execute(
                f"""
                SELECT device_id, timestamp_bucket, current_temperature,
                       target_temperature, current_heating_cooling_state
                FROM device_state_history
                WHERE device_id IN ({placeholders})
                  AND timestamp_bucket >= ?
                ORDER BY device_id ASC, timestamp_bucket ASC
                """,
                (*dev_to_zones.keys(), cutoff),
            ).fetchall()
        except sqlite3.OperationalError:
            return results
        finally:
            conn.close()

        per_dev: Dict[int, List[sqlite3.Row]] = {}
        for r in rows:
            per_dev.setdefault(int(r["device_id"]), []).append(r)

        for did, samples in per_dev.items():
            max_over = 0.0
            overshoot_events = 0
            in_overshoot = False
            short_cycles = 0
            total_cycles = 0
            heat_start_dt: Optional[datetime.datetime] = None
            last_heat_dt: Optional[datetime.datetime] = None

            for s in samples:
                try:
                    dt = datetime.datetime.strptime(s["timestamp_bucket"][:14], "%Y%m%d%H%M%S")
                except (ValueError, TypeError):
                    continue
                cur_t = s["current_temperature"]
                tgt_t = s["target_temperature"]
                st = s["current_heating_cooling_state"]

                if st == 1:
                    if heat_start_dt is None:
                        heat_start_dt = dt
                        total_cycles += 1
                    last_heat_dt = dt
                elif st == 0 and heat_start_dt is not None:
                    dur_min = (dt - heat_start_dt).total_seconds() / 60.0
                    if 0.5 <= dur_min < 15.0:
                        short_cycles += 1
                    heat_start_dt = None

                # Overshoot check while heating or within 30m after heating stopped
                recent_heat = st == 1 or (
                    last_heat_dt is not None and (dt - last_heat_dt).total_seconds() <= 1800
                )
                if recent_heat and cur_t is not None and tgt_t is not None and 5.0 <= tgt_t <= 30.0:
                    diff = float(cur_t) - float(tgt_t)
                    if diff > max_over:
                        max_over = diff
                    if diff >= 0.8:
                        if not in_overshoot:
                            overshoot_events += 1
                            in_overshoot = True
                    else:
                        in_overshoot = False
                else:
                    in_overshoot = False

            for zid in dev_to_zones.get(did, []):
                results[zid] = {
                    "max_overshoot_c": round(max_over, 2),
                    "overshoot_events": overshoot_events,
                    "short_cycles": short_cycles,
                    "total_cycles": total_cycles,
                }
        return results

    def get_hydraulic_balance_report(self) -> Dict[str, Any]:
        """Compare learned heating speeds across rooms to identify hydraulic imbalances."""
        profiles = self.get_all_thermal_profiles()
        heating_stats = self.get_all_heating_stats()
        dynamics = self.analyze_heating_dynamics(days=7)

        zones_map: Dict[int, Dict[str, Any]] = {}
        if self.api and getattr(self.api, "state_manager", None):
            zones_map = dict(self.api.state_manager.zone_cache)

        if not zones_map:
            conn = self._get_connection()
            try:
                for r in conn.execute(
                    "SELECT zone_id, name, zone_type, leader_device_id FROM zones ORDER BY zone_id"
                ).fetchall():
                    zones_map[int(r["zone_id"])] = dict(r)
            finally:
                conn.close()

        calibrated_rates: List[float] = []
        raw_entries: List[Dict[str, Any]] = []
        for zid, zinfo in sorted(zones_map.items()):
            ztype = (zinfo.get("zone_type") or "HEATING").upper()
            if ztype != "HEATING":
                continue
            prof = profiles.get(zid) or self.get_zone_thermal_profile(zid)
            rate = float(prof.get("heating_rate_c_per_hour", 1.5))
            samples = int(prof.get("sample_count", 0))
            stats = heating_stats.get(zid, {})
            dyn = dynamics.get(zid, {})
            if samples > 0:
                calibrated_rates.append(rate)
            raw_entries.append({
                "zone_id": zid,
                "name": zinfo.get("name", f"Zone {zid}"),
                "heating_rate_c_per_hour": round(rate, 2),
                "minutes_per_degree": prof.get("minutes_per_degree", round(60.0 / max(0.2, rate), 1)),
                "sample_count": samples,
                "week_heating_minutes": int(stats.get("week_minutes", 0)),
                "max_overshoot_c": dyn.get("max_overshoot_c", 0.0),
                "overshoot_events": dyn.get("overshoot_events", 0),
                "short_cycles": dyn.get("short_cycles", 0),
                "total_cycles": dyn.get("total_cycles", 0),
            })

        median_rate = round(float(statistics.median(calibrated_rates)), 2) if calibrated_rates else 1.5
        balanced_cnt = fast_cnt = slow_cnt = uncal_cnt = 0
        ratios_dev: List[float] = []

        for entry in raw_entries:
            if entry["sample_count"] <= 0:
                entry["ratio"] = None
                entry["pct_vs_median"] = None
                entry["status"] = "insufficient_data"
                entry["recommendation"] = "Needs heating history samples (click Learn History)."
                uncal_cnt += 1
                continue

            ratio = entry["heating_rate_c_per_hour"] / max(0.2, median_rate)
            pct_diff = int(round((ratio - 1.0) * 100))
            entry["ratio"] = round(ratio, 2)
            entry["pct_vs_median"] = pct_diff
            ratios_dev.append(abs(ratio - 1.0))

            if ratio >= 1.35:
                entry["status"] = "fast_flow"
                entry["recommendation"] = (
                    "Heats much faster than house median — consider slightly throttling return valve."
                )
                fast_cnt += 1
            elif ratio <= 0.70:
                entry["status"] = "slow_flow"
                entry["recommendation"] = (
                    "Heats slower than median — check lockshield valve opening or bleed radiator air."
                )
                slow_cnt += 1
            else:
                entry["status"] = "balanced"
                entry["recommendation"] = "Well balanced relative to other rooms."
                balanced_cnt += 1

        raw_entries.sort(
            key=lambda x: (x["ratio"] is None, -(x["ratio"] or 0.0), x["name"])
        )
        avg_dev = (sum(ratios_dev) / len(ratios_dev)) if ratios_dev else 0.0
        balance_score = max(0, min(100, int(round(100.0 - avg_dev * 100.0)))) if calibrated_rates else None

        return {
            "median_rate_c_per_hour": median_rate,
            "calibrated_zones": len(calibrated_rates),
            "total_heating_zones": len(raw_entries),
            "balance_score": balance_score,
            "summary": {
                "balanced": balanced_cnt,
                "fast_flow": fast_cnt,
                "slow_flow": slow_cnt,
                "insufficient_data": uncal_cnt,
            },
            "zones": raw_entries,
        }

    # -------------------------------------------------------------------------
    # Optional External Sensors (Opt-in per zone: disabled by default)
    # -------------------------------------------------------------------------

    @staticmethod
    def _default_ext_config(zone_id: int) -> Dict[str, Any]:
        return {
            "zone_id": zone_id,
            "ext_window_enabled": False,
            "ext_window_sensor": None,
            "window_open_delay_s": 0,
            "window_close_delay_s": 0,
            "window_max_timeout_m": 30,
            "ext_temp_enabled": False,
            "ext_temp_sensor": None,
            "temp_threshold_c": 0.5,
            "temp_cooldown_m": 5,
            "apply_offset_to_cloud": False,
            "local_temp_offset": None,
            "last_offset_applied_at": None,
            "valve_control_mode": "offset",
            "valve_target_c": None,
            "last_external_temp": None,
            "last_external_temp_at": None,
        }

    def get_zone_external_config(self, zone_id: int) -> Dict[str, Any]:
        """Return opt-in external sensor config (disabled by default) for a zone."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM zone_external_sensors WHERE zone_id = ?", (zone_id,)
            ).fetchone()
            if not row:
                return self._default_ext_config(zone_id)
            keys = row.keys()
            return {
                "zone_id": int(row["zone_id"]),
                "ext_window_enabled": bool(row["ext_window_enabled"]),
                "ext_window_sensor": row["ext_window_sensor"],
                "window_open_delay_s": int(row["window_open_delay_s"] or 0),
                "window_close_delay_s": int(row["window_close_delay_s"] or 0),
                "window_max_timeout_m": int(row["window_max_timeout_m"] or 30),
                "ext_temp_enabled": bool(row["ext_temp_enabled"]),
                "ext_temp_sensor": row["ext_temp_sensor"],
                "temp_threshold_c": float(row["temp_threshold_c"] if row["temp_threshold_c"] is not None else 0.5),
                "temp_cooldown_m": int(row["temp_cooldown_m"] if row["temp_cooldown_m"] is not None else 5),
                "apply_offset_to_cloud": bool(row["apply_offset_to_cloud"]),
                "local_temp_offset": float(row["local_temp_offset"]) if row["local_temp_offset"] is not None else None,
                "last_offset_applied_at": row["last_offset_applied_at"],
                "valve_control_mode": (row["valve_control_mode"] or "offset") if "valve_control_mode" in keys else "offset",
                "valve_target_c": float(row["valve_target_c"]) if ("valve_target_c" in keys and row["valve_target_c"] is not None) else None,
                "last_external_temp": float(row["last_external_temp"]) if ("last_external_temp" in keys and row["last_external_temp"] is not None) else None,
                "last_external_temp_at": row["last_external_temp_at"] if "last_external_temp_at" in keys else None,
            }
        finally:
            conn.close()

    def get_all_zone_external_configs(self) -> Dict[int, Dict[str, Any]]:
        """Return all configured zone external sensor settings."""
        conn = self._get_connection()
        out: Dict[int, Dict[str, Any]] = {}
        try:
            for row in conn.execute("SELECT zone_id FROM zone_external_sensors").fetchall():
                zid = int(row["zone_id"])
                out[zid] = self.get_zone_external_config(zid)
        finally:
            conn.close()
        return out

    def set_zone_external_config(
        self,
        zone_id: int,
        ext_window_enabled: Optional[bool] = None,
        ext_window_sensor: Optional[str] = None,
        window_open_delay_s: Optional[int] = None,
        window_close_delay_s: Optional[int] = None,
        window_max_timeout_m: Optional[int] = None,
        ext_temp_enabled: Optional[bool] = None,
        ext_temp_sensor: Optional[str] = None,
        temp_threshold_c: Optional[float] = None,
        temp_cooldown_m: Optional[int] = None,
        apply_offset_to_cloud: Optional[bool] = None,
        valve_control_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update opt-in external window contact and external temp sensor options."""
        cur_cfg = self.get_zone_external_config(zone_id)
        if ext_window_enabled is not None:
            cur_cfg["ext_window_enabled"] = bool(ext_window_enabled)
        if ext_window_sensor is not None:
            cur_cfg["ext_window_sensor"] = ext_window_sensor.strip() or None
        if window_open_delay_s is not None:
            cur_cfg["window_open_delay_s"] = max(0, min(300, int(window_open_delay_s)))
        if window_close_delay_s is not None:
            cur_cfg["window_close_delay_s"] = max(0, min(300, int(window_close_delay_s)))
        if window_max_timeout_m is not None:
            cur_cfg["window_max_timeout_m"] = max(5, min(240, int(window_max_timeout_m)))
        if ext_temp_enabled is not None:
            cur_cfg["ext_temp_enabled"] = bool(ext_temp_enabled)
        if ext_temp_sensor is not None:
            cur_cfg["ext_temp_sensor"] = ext_temp_sensor.strip() or None
        if temp_threshold_c is not None:
            cur_cfg["temp_threshold_c"] = max(0.1, min(5.0, float(temp_threshold_c)))
        if temp_cooldown_m is not None:
            cur_cfg["temp_cooldown_m"] = max(0, min(1440, int(temp_cooldown_m)))
        if apply_offset_to_cloud is not None:
            cur_cfg["apply_offset_to_cloud"] = bool(apply_offset_to_cloud)
        if valve_control_mode is not None:
            vmode = str(valve_control_mode).strip().lower()
            if vmode not in ("offset", "valve_target"):
                raise ValueError("valve_control_mode must be 'offset' or 'valve_target'")
            cur_cfg["valve_control_mode"] = vmode

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_external_sensors (
                    zone_id, ext_window_enabled, ext_window_sensor,
                    window_open_delay_s, window_close_delay_s, window_max_timeout_m,
                    ext_temp_enabled, ext_temp_sensor, temp_threshold_c,
                    temp_cooldown_m, apply_offset_to_cloud, valve_control_mode, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    ext_window_enabled = excluded.ext_window_enabled,
                    ext_window_sensor = excluded.ext_window_sensor,
                    window_open_delay_s = excluded.window_open_delay_s,
                    window_close_delay_s = excluded.window_close_delay_s,
                    window_max_timeout_m = excluded.window_max_timeout_m,
                    ext_temp_enabled = excluded.ext_temp_enabled,
                    ext_temp_sensor = excluded.ext_temp_sensor,
                    temp_threshold_c = excluded.temp_threshold_c,
                    temp_cooldown_m = excluded.temp_cooldown_m,
                    apply_offset_to_cloud = excluded.apply_offset_to_cloud,
                    valve_control_mode = excluded.valve_control_mode,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    1 if cur_cfg["ext_window_enabled"] else 0,
                    cur_cfg["ext_window_sensor"],
                    cur_cfg["window_open_delay_s"],
                    cur_cfg["window_close_delay_s"],
                    cur_cfg["window_max_timeout_m"],
                    1 if cur_cfg["ext_temp_enabled"] else 0,
                    cur_cfg["ext_temp_sensor"],
                    cur_cfg["temp_threshold_c"],
                    cur_cfg["temp_cooldown_m"],
                    1 if cur_cfg["apply_offset_to_cloud"] else 0,
                    cur_cfg["valve_control_mode"],
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_zone_external_config(zone_id)

    async def handle_external_window_event(
        self,
        zone_id: int,
        is_open: bool,
        sensor_name: Optional[str] = None,
        skip_delay: bool = False,
    ) -> Dict[str, Any]:
        """Handle opt-in external window/door contact sensor transition for a zone."""
        cfg = self.get_zone_external_config(zone_id)
        if not cfg["ext_window_enabled"]:
            return {"handled": False, "reason": "external_window_disabled", "zone_id": zone_id}

        self._ext_window_states[zone_id] = bool(is_open)
        prior_task = self._ext_window_delay_tasks.pop(zone_id, None)
        if prior_task and not prior_task.done():
            prior_task.cancel()

        zinfo = (
            self.api.state_manager.zone_cache.get(zone_id, {})
            if (self.api and getattr(self.api, "state_manager", None))
            else {}
        )
        device_id = zinfo.get("leader_device_id")
        device_info = {
            "zone_id": zone_id,
            "zone_name": zinfo.get("name", f"Zone {zone_id}"),
            "window_open_time": cfg["window_max_timeout_m"],
        }

        async def _apply_window(target_open: bool, delay_s: int):
            try:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                if self._ext_window_states.get(zone_id) != target_open:
                    return
                if target_open:
                    self._vent_open_at.setdefault(zone_id, time.time())
                    if zone_id not in self.window_saved_states:
                        await self.trigger_open_window(zone_id, device_id or 0, device_info)
                elif not target_open:
                    opened_ts = self._vent_open_at.pop(zone_id, None)
                    if zone_id in self.window_saved_states:
                        await self.restore_open_window(zone_id)
                    elif opened_ts is not None:
                        elapsed_m = max(1, int(round((time.time() - float(opened_ts)) / 60.0)))
                        self.maybe_record_window_airing(zone_id, elapsed_m)
            except asyncio.CancelledError:
                pass

        delay = 0 if skip_delay else (cfg["window_open_delay_s"] if is_open else cfg["window_close_delay_s"])
        if delay > 0:
            self._ext_window_delay_tasks[zone_id] = asyncio.create_task(_apply_window(bool(is_open), delay))
            return {
                "handled": True,
                "scheduled": True,
                "delay_seconds": delay,
                "is_open": bool(is_open),
                "sensor": sensor_name or cfg["ext_window_sensor"],
            }

        await _apply_window(bool(is_open), 0)
        return {
            "handled": True,
            "scheduled": False,
            "is_open": bool(is_open),
            "open_window_active": zone_id in self.window_saved_states,
            "sensor": sensor_name or cfg["ext_window_sensor"],
        }

    async def handle_external_temperature_reading(
        self,
        zone_id: int,
        external_temp: float,
        sensor_name: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Compute (and optionally push to Tado Cloud) TRV offset from an opt-in room sensor."""
        cfg = self.get_zone_external_config(zone_id)
        if not cfg["ext_temp_enabled"]:
            return {"handled": False, "reason": "external_temp_disabled", "zone_id": zone_id}

        ts = now_ts if now_ts is not None else time.time()
        ext_f = float(external_temp)
        ext_iso = datetime.datetime.fromtimestamp(ts).isoformat(timespec="seconds")
        try:
            conn_rec = self._get_connection()
            try:
                conn_rec.execute(
                    """
                    UPDATE zone_external_sensors
                    SET last_external_temp = ?, last_external_temp_at = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE zone_id = ?
                    """,
                    (round(ext_f, 2), ext_iso, zone_id),
                )
                conn_rec.commit()
            finally:
                conn_rec.close()
        except sqlite3.OperationalError:
            pass

        if zone_id in self.window_saved_states:
            return {"handled": False, "reason": "window_open", "zone_id": zone_id}

        cooldown_s = cfg["temp_cooldown_m"] * 60
        last_ts = self._ext_temp_cooldown.get(zone_id, 0.0)
        if cooldown_s > 0 and (ts - last_ts) < cooldown_s:
            return {"handled": False, "reason": "cooldown_active", "zone_id": zone_id}

        zinfo = (
            self.api.state_manager.zone_cache.get(zone_id, {})
            if (self.api and getattr(self.api, "state_manager", None))
            else {}
        )
        lid = zinfo.get("leader_device_id")
        cur_state = self.api.state_manager.get_current_state(lid) if (lid and self.api) else {}
        trv_temp = cur_state.get("current_temperature")
        if trv_temp is None:
            return {"handled": False, "reason": "trv_temp_unavailable", "zone_id": zone_id}

        raw_diff = float(external_temp) - float(trv_temp)

        # Smart Valve Target mode: compensate locally over HomeKit beyond +-10C TRV offset limits
        if cfg.get("valve_control_mode") == "valve_target":
            scheduler = getattr(self.api, "scheduler", None) if self.api else None
            desired_target = None
            if scheduler and hasattr(scheduler, "get_manual_override"):
                ov = scheduler.get_manual_override(zone_id)
                if ov and ov.get("active"):
                    desired_target = ov.get("target_temperature")
            if desired_target is None and scheduler and hasattr(scheduler, "get_active_block"):
                blk = scheduler.get_active_block(zone_id)
                if blk:
                    desired_target = blk.get("target_temperature")
            if desired_target is None:
                desired_target = cur_state.get("target_temperature")
            if desired_target is None:
                return {"handled": False, "reason": "desired_target_unavailable", "zone_id": zone_id}

            desired_f = float(desired_target)
            ext_f = float(external_temp)
            gap = desired_f - ext_f  # positive = room colder than desired
            prev_valve = cfg.get("valve_target_c")

            if abs(gap) < 0.3 and prev_valve is not None:
                return {
                    "handled": False,
                    "reason": "within_hysteresis",
                    "zone_id": zone_id,
                    "desired_target": desired_f,
                    "external_temp": ext_f,
                    "valve_target": prev_valve,
                }

            if gap >= 0.3:
                valve_target = min(30.0, max(5.0, round((float(trv_temp) + gap) * 2.0) / 2.0))
            else:
                valve_target = min(30.0, max(5.0, round(desired_f * 2.0) / 2.0))

            if prev_valve is not None and abs(valve_target - float(prev_valve)) < cfg["temp_threshold_c"]:
                return {
                    "handled": False,
                    "reason": "below_threshold",
                    "zone_id": zone_id,
                    "valve_target": prev_valve,
                }

            self._ext_temp_cooldown[zone_id] = ts
            now_iso = datetime.datetime.now().isoformat(timespec="seconds")
            conn = self._get_connection()
            try:
                conn.execute(
                    """
                    UPDATE zone_external_sensors
                    SET valve_target_c = ?, local_temp_offset = ?, last_offset_applied_at = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE zone_id = ?
                    """,
                    (valve_target, round(raw_diff, 1), now_iso, zone_id),
                )
                conn.commit()
            finally:
                conn.close()

            local_written = False
            if self.api and hasattr(self.api, "set_zone_temperature"):
                local_written = bool(await self.api.set_zone_temperature(zone_id, valve_target, heating_enabled=True))

            return {
                "handled": True,
                "mode": "valve_target",
                "zone_id": zone_id,
                "external_temp": ext_f,
                "trv_temp": float(trv_temp),
                "desired_target": desired_f,
                "valve_target": valve_target,
                "local_written": local_written,
                "cloud_written": False,
                "sensor": sensor_name or cfg["ext_temp_sensor"],
            }

        prev_offset = cfg["local_temp_offset"] or 0.0
        if cfg["apply_offset_to_cloud"]:
            new_offset = round(max(-10.0, min(10.0, prev_offset + raw_diff)), 1)
            change_mag = abs(raw_diff)
        else:
            new_offset = round(max(-10.0, min(10.0, raw_diff)), 1)
            change_mag = abs(new_offset - prev_offset) if cfg["local_temp_offset"] is not None else abs(raw_diff)
        if change_mag < cfg["temp_threshold_c"]:
            return {
                "handled": False,
                "reason": "below_threshold",
                "diff_c": round(raw_diff, 2),
                "threshold_c": cfg["temp_threshold_c"],
            }

        self._ext_temp_cooldown[zone_id] = ts
        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        conn = self._get_connection()
        try:
            conn.execute(
                """
                UPDATE zone_external_sensors
                SET local_temp_offset = ?, last_offset_applied_at = ?, updated_at = CURRENT_TIMESTAMP
                WHERE zone_id = ?
                """,
                (new_offset, now_iso, zone_id),
            )
            conn.commit()
        finally:
            conn.close()

        cloud_written = False
        if cfg["apply_offset_to_cloud"] and self.api and getattr(self.api, "cloud_api", None):
            cloud_api = self.api.cloud_api
            if cloud_api.is_authenticated():
                for dev_info in getattr(self.api.state_manager, "device_info_cache", {}).values():
                    if dev_info.get("zone_id") == zone_id and dev_info.get("serial_number"):
                        ok = await cloud_api.set_device_temperature_offset(
                            dev_info["serial_number"], new_offset
                        )
                        if ok:
                            cloud_written = True

            return {
            "handled": True,
            "zone_id": zone_id,
            "external_temp": float(external_temp),
            "trv_temp": float(trv_temp),
            "recommended_offset": new_offset,
            "cloud_written": cloud_written,
            "sensor": sensor_name or cfg["ext_temp_sensor"],
        }

    def get_local_external_compensation(
        self,
        zone_id: int,
        raw_current_temp: Optional[float],
        desired_target: float,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Compute local room temperature & compensated TRV target when opt-in
        external temperature is active in local 'valve_target' mode (0 Cloud calls).
        """
        desired_f = float(desired_target)
        cfg = self.get_zone_external_config(zone_id)
        if (
            not cfg.get("ext_temp_enabled")
            or cfg.get("valve_control_mode") != "valve_target"
            or cfg.get("apply_offset_to_cloud")
        ):
            return {
                "active": False,
                "effective_room_temp": raw_current_temp,
                "compensated_target": desired_f,
            }

        ts = now_ts if now_ts is not None else time.time()
        ext_temp = cfg.get("last_external_temp")
        ext_at = cfg.get("last_external_temp_at")
        eff_room_temp: Optional[float] = raw_current_temp

        use_fresh_ext = False
        if ext_temp is not None and ext_at:
            try:
                dt_at = datetime.datetime.fromisoformat(str(ext_at))
                if (ts - dt_at.timestamp()) <= 14400:  # 4h freshness window
                    use_fresh_ext = True
            except Exception:
                pass

        if use_fresh_ext and ext_temp is not None:
            eff_room_temp = float(ext_temp)
        elif raw_current_temp is not None and cfg.get("local_temp_offset") is not None:
            eff_room_temp = round(float(raw_current_temp) + float(cfg["local_temp_offset"]), 2)

        comp_target = round(desired_f * 2.0) / 2.0
        if eff_room_temp is not None and raw_current_temp is not None:
            gap = desired_f - eff_room_temp
            if gap >= 0.3 or (gap <= -0.3 and float(raw_current_temp) < desired_f):
                comp_target = min(30.0, max(5.0, round((float(raw_current_temp) + gap) * 2.0) / 2.0))

        return {
            "active": True,
            "effective_room_temp": eff_room_temp,
            "compensated_target": comp_target,
            "offset_used": round(eff_room_temp - float(raw_current_temp), 2) if (eff_room_temp is not None and raw_current_temp is not None) else cfg.get("local_temp_offset"),
        }

    # -------------------------------------------------------------------------
    # Feature 9: Energy & Consumption Estimator + Watt Demand
    # -------------------------------------------------------------------------

    def get_energy_settings(self) -> Dict[str, Any]:
        """Return energy pricing, radiator conversion factors, and meter calibration."""
        conn = self._get_connection()
        try:
            row = conn.execute("SELECT * FROM energy_settings WHERE id = 1").fetchone()
            readings = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, reading_at, meter_value, energy_unit, estimated_kwh_cumulative, applied_factor FROM energy_meter_readings ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            if row:
                return {
                    "unit_price": float(row["unit_price"]),
                    "currency": row["currency"] or "DKK",
                    "energy_unit": row["energy_unit"] or "kWh",
                    "kwh_per_m3": float(row["kwh_per_m3"] or 10.5),
                    "calibration_factor": float(row["calibration_factor"] or 1.0),
                    "boiler_efficiency": float(row["boiler_efficiency"] or 0.90),
                    "updated_at": row["updated_at"],
                    "meter_readings": readings,
                }
        except sqlite3.OperationalError:
            readings = []
        finally:
            conn.close()
        return {
            "unit_price": 1.5,
            "currency": "DKK",
            "energy_unit": "kWh",
            "kwh_per_m3": 10.5,
            "calibration_factor": 1.0,
            "boiler_efficiency": 0.90,
            "updated_at": None,
            "meter_readings": readings,
        }

    def update_energy_settings(
        self,
        unit_price: Optional[float] = None,
        currency: Optional[str] = None,
        energy_unit: Optional[str] = None,
        kwh_per_m3: Optional[float] = None,
        calibration_factor: Optional[float] = None,
        boiler_efficiency: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Update tariff pricing, gas conversion, or boiler efficiency settings."""
        cur = self.get_energy_settings()
        if unit_price is not None:
            cur["unit_price"] = round(max(0.0, min(1000.0, float(unit_price))), 3)
        if currency is not None and str(currency).strip():
            cur["currency"] = str(currency).strip().upper()[:8]
        if energy_unit is not None:
            eu = str(energy_unit).strip()
            if eu.lower() in ("kwh", "m3"):
                cur["energy_unit"] = "m3" if eu.lower() == "m3" else "kWh"
        if kwh_per_m3 is not None:
            cur["kwh_per_m3"] = round(max(5.0, min(20.0, float(kwh_per_m3))), 2)
        if calibration_factor is not None:
            cur["calibration_factor"] = round(max(0.25, min(4.0, float(calibration_factor))), 3)
        if boiler_efficiency is not None:
            cur["boiler_efficiency"] = round(max(0.50, min(1.15, float(boiler_efficiency))), 2)

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO energy_settings (
                    id, unit_price, currency, energy_unit, kwh_per_m3,
                    calibration_factor, boiler_efficiency, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    unit_price = excluded.unit_price,
                    currency = excluded.currency,
                    energy_unit = excluded.energy_unit,
                    kwh_per_m3 = excluded.kwh_per_m3,
                    calibration_factor = excluded.calibration_factor,
                    boiler_efficiency = excluded.boiler_efficiency,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    cur["unit_price"],
                    cur["currency"],
                    cur["energy_unit"],
                    cur["kwh_per_m3"],
                    cur["calibration_factor"],
                    cur["boiler_efficiency"],
                ),
            )
            conn.commit()
        finally:
            conn.close()
        self._energy_report_cache = None
        return self.get_energy_settings()

    def set_zone_radiator_watts(self, zone_id: int, watts: int) -> Dict[str, Any]:
        """Set nominal radiator power (Watts at dT50) for a zone."""
        w = max(100, min(15000, int(watts)))
        conn = self._get_connection()
        try:
            conn.execute(
                "UPDATE zones SET radiator_watts = ?, updated_at = CURRENT_TIMESTAMP WHERE zone_id = ?",
                (w, zone_id),
            )
            conn.commit()
        finally:
            conn.close()
        if self.api and getattr(self.api, "state_manager", None):
            zinfo = self.api.state_manager.zone_cache.get(zone_id)
            if isinstance(zinfo, dict):
                zinfo["radiator_watts"] = w
        self._energy_report_cache = None
        return {"zone_id": zone_id, "radiator_watts": w}

    def add_meter_reading(self, meter_value: float) -> Dict[str, Any]:
        """
        Record a real utility meter reading (kWh or m3) and auto-calibrate
        calibration_factor once >= 2 readings exist with elapsed estimated energy.
        """
        val = float(meter_value)
        if val < 0:
            raise ValueError("meter_value must be non-negative")
        report = self.get_energy_report(cache_seconds=0.0)
        settings = self.get_energy_settings()
        est_cum = float(report.get("cumulative_raw_kwh", 0.0))

        conn = self._get_connection()
        applied_factor = None
        try:
            prev_row = conn.execute(
                "SELECT meter_value, estimated_kwh_cumulative FROM energy_meter_readings ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if prev_row is not None:
                delta_meter = val - float(prev_row["meter_value"])
                delta_est = est_cum - float(prev_row["estimated_kwh_cumulative"])
                if delta_meter > 0 and delta_est >= 0.5:
                    real_kwh = delta_meter * float(settings["kwh_per_m3"]) if settings["energy_unit"] == "m3" else delta_meter
                    applied_factor = round(max(0.25, min(4.0, real_kwh / delta_est)), 3)

            conn.execute(
                """
                INSERT INTO energy_meter_readings (meter_value, energy_unit, estimated_kwh_cumulative, applied_factor)
                VALUES (?, ?, ?, ?)
                """,
                (val, settings["energy_unit"], round(est_cum, 3), applied_factor),
            )
            conn.commit()
        finally:
            conn.close()

        if applied_factor is not None:
            self.update_energy_settings(calibration_factor=applied_factor)
        self._energy_report_cache = None
        return {
            "recorded_value": val,
            "energy_unit": settings["energy_unit"],
            "estimated_kwh_at_reading": round(est_cum, 3),
            "calibrated": applied_factor is not None,
            "calibration_factor": applied_factor if applied_factor is not None else settings["calibration_factor"],
        }

    def get_energy_report(
        self,
        now: Optional[datetime.datetime] = None,
        cache_seconds: float = 60.0,
    ) -> Dict[str, Any]:
        """Compute live active heat demand (W) plus today/24h/7d kWh, m3, and cost estimates."""
        now_ts = time.time()
        if (
            now is None
            and cache_seconds > 0
            and self._energy_report_cache is not None
            and (now_ts - self._energy_report_cache[0]) < cache_seconds
        ):
            return self._energy_report_cache[1]

        now_dt = now or datetime.datetime.now()
        today_start = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        day24_start = now_dt - datetime.timedelta(hours=24)
        week_start = now_dt - datetime.timedelta(days=7)
        settings = self.get_energy_settings()
        cal = float(settings["calibration_factor"])
        eff = max(0.5, float(settings["boiler_efficiency"]))
        kwh_per_m3 = max(5.0, float(settings["kwh_per_m3"]))
        unit_price = float(settings["unit_price"])
        energy_unit = settings["energy_unit"]

        sm = getattr(self.api, "state_manager", None) if self.api else None
        zones_cache = getattr(sm, "zone_cache", {}) if sm else {}
        dev_cache = getattr(sm, "device_info_cache", {}) if sm else {}

        dev_to_zones: Dict[int, List[int]] = {}
        zone_watts: Dict[int, int] = {}
        active_watts_by_zone: Dict[int, int] = {}

        conn = self._get_connection()
        try:
            db_watts: Dict[int, int] = {}
            try:
                for zr in conn.execute("SELECT zone_id, radiator_watts, leader_device_id FROM zones").fetchall():
                    zid = int(zr["zone_id"])
                    db_watts[zid] = int(zr["radiator_watts"]) if zr["radiator_watts"] is not None else 1000
                    if not zones_cache and zr["leader_device_id"] is not None:
                        dev_to_zones.setdefault(int(zr["leader_device_id"]), []).append(zid)
            except sqlite3.OperationalError:
                pass

            for zid, zinfo in zones_cache.items():
                ztype = (zinfo.get("zone_type") or "HEATING").upper()
                if ztype not in ("HEATING", ""):
                    continue
                watts = int(zinfo.get("radiator_watts") or db_watts.get(zid) or 1000)
                zone_watts[zid] = watts
                lid = zinfo.get("leader_device_id")
                if zinfo.get("is_circuit_driver"):
                    vdevs = [did for did, dinfo in dev_cache.items() if dinfo.get("zone_id") == zid and not dinfo.get("is_circuit_driver")]
                    tdev = vdevs[0] if vdevs else lid
                else:
                    tdev = lid
                if tdev is not None:
                    dev_to_zones.setdefault(tdev, []).append(zid)

                # Live active Watt demand
                cur_s = sm.get_current_state(lid) if (lid and sm and hasattr(sm, "get_current_state")) else {}
                cur_h = cur_s.get("current_heating_cooling_state") if isinstance(cur_s, dict) else 0
                valve_pct = 0
                if cur_h == 1:
                    if hasattr(sm, "estimate_valve_position"):
                        valve_pct = sm.estimate_valve_position(
                            cur_h,
                            cur_s.get("current_temperature"),
                            cur_s.get("target_temperature"),
                            real_valve_position=cur_s.get("valve_position"),
                        )
                    else:
                        valve_pct = 100
                active_watts_by_zone[zid] = int(round(watts * (valve_pct / 100.0)))

            for zid, w in db_watts.items():
                zone_watts.setdefault(zid, w)
                active_watts_by_zone.setdefault(zid, 0)

            rows = []
            if dev_to_zones:
                placeholders = ",".join("?" for _ in dev_to_zones)
                rows = conn.execute(
                    f"""
                    SELECT device_id, timestamp_bucket, current_heating_cooling_state, valve_position
                    FROM device_state_history
                    WHERE device_id IN ({placeholders})
                    ORDER BY device_id ASC, timestamp_bucket ASC
                    """,
                    (*dev_to_zones.keys(),),
                ).fetchall()
        finally:
            conn.close()

        per_dev: Dict[int, List[Tuple[datetime.datetime, int, Optional[int]]]] = {}
        for r in rows:
            try:
                dt = datetime.datetime.strptime(str(r["timestamp_bucket"])[:14], "%Y%m%d%H%M%S")
            except (ValueError, TypeError):
                continue
            cur_h = int(r["current_heating_cooling_state"]) if r["current_heating_cooling_state"] is not None else 0
            vp = int(r["valve_position"]) if r["valve_position"] is not None else None
            per_dev.setdefault(int(r["device_id"]), []).append((dt, cur_h, vp))

        zone_raw_kwh: Dict[int, Dict[str, float]] = {
            zid: {"today": 0.0, "h24": 0.0, "week": 0.0, "cum": 0.0} for zid in zone_watts
        }
        max_gap = 60.0
        for did, samples in per_dev.items():
            if not samples:
                continue
            extended = samples + [(now_dt, samples[-1][1], samples[-1][2])]
            for idx in range(len(samples)):
                t0, st0, vp0 = extended[idx]
                t1, _, _ = extended[idx + 1]
                if st0 != 1 and (vp0 is None or vp0 <= 0):
                    continue
                duty = (max(0, min(100, vp0)) / 100.0) if vp0 is not None else 0.65
                t1_c = min(t1, t0 + datetime.timedelta(minutes=max_gap))
                if t1_c <= t0:
                    continue
                for zid in dev_to_zones.get(did, []):
                    kw = (zone_watts.get(zid, 1000) / 1000.0) * duty / eff
                    zone_raw_kwh[zid]["cum"] += ((t1_c - t0).total_seconds() / 3600.0) * kw
                    if t1_c > week_start:
                        zone_raw_kwh[zid]["week"] += ((t1_c - max(t0, week_start)).total_seconds() / 3600.0) * kw
                    if t1_c > day24_start:
                        zone_raw_kwh[zid]["h24"] += ((t1_c - max(t0, day24_start)).total_seconds() / 3600.0) * kw
                    if t1_c > today_start:
                        zone_raw_kwh[zid]["today"] += ((t1_c - max(t0, today_start)).total_seconds() / 3600.0) * kw

        per_zone_out: Dict[int, Dict[str, Any]] = {}
        tot_today_kwh = 0.0
        tot_h24_kwh = 0.0
        tot_week_kwh = 0.0
        tot_cum_raw = 0.0
        for zid, raw in zone_raw_kwh.items():
            t_kwh = round(raw["today"] * cal, 2)
            h_kwh = round(raw["h24"] * cal, 2)
            w_kwh = round(raw["week"] * cal, 2)
            tot_cum_raw += raw["cum"]
            tot_today_kwh += t_kwh
            tot_h24_kwh += h_kwh
            tot_week_kwh += w_kwh
            t_cost = round((t_kwh / kwh_per_m3 if energy_unit == "m3" else t_kwh) * unit_price, 2)
            w_cost = round((w_kwh / kwh_per_m3 if energy_unit == "m3" else w_kwh) * unit_price, 2)
            per_zone_out[zid] = {
                "zone_id": zid,
                "zone_name": (zones_cache.get(zid) or {}).get("name", f"Zone {zid}"),
                "radiator_watts": zone_watts[zid],
                "active_watts": active_watts_by_zone.get(zid, 0),
                "today_kwh": t_kwh,
                "last_24h_kwh": h_kwh,
                "week_kwh": w_kwh,
                "today_m3": round(t_kwh / kwh_per_m3, 3),
                "week_m3": round(w_kwh / kwh_per_m3, 3),
                "today_cost": t_cost,
                "week_cost": w_cost,
                "currency": settings["currency"],
            }

        tot_today_kwh = round(tot_today_kwh, 2)
        tot_h24_kwh = round(tot_h24_kwh, 2)
        tot_week_kwh = round(tot_week_kwh, 2)
        tot_active_watts = sum(active_watts_by_zone.values())
        tot_nominal_watts = sum(zone_watts.values())
        result = {
            "active_watts": tot_active_watts,
            "total_radiator_watts": tot_nominal_watts,
            "today_kwh": tot_today_kwh,
            "last_24h_kwh": tot_h24_kwh,
            "week_kwh": tot_week_kwh,
            "today_m3": round(tot_today_kwh / kwh_per_m3, 3),
            "week_m3": round(tot_week_kwh / kwh_per_m3, 3),
            "today_cost": round((tot_today_kwh / kwh_per_m3 if energy_unit == "m3" else tot_today_kwh) * unit_price, 2),
            "week_cost": round((tot_week_kwh / kwh_per_m3 if energy_unit == "m3" else tot_week_kwh) * unit_price, 2),
            "cumulative_raw_kwh": round(tot_cum_raw, 3),
            "settings": settings,
            "zones": per_zone_out,
        }
        if now is None:
            self._energy_report_cache = (now_ts, result)
        return result

    # -------------------------------------------------------------------------
    # Feature 10: Ventilation / Luftskifte Tracker ("Sidst udluftet")
    # -------------------------------------------------------------------------

    def maybe_record_window_airing(
        self, zone_id: int, duration_minutes: int, now: Optional[datetime.datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """Record an airing event automatically when window duration meets min_airing_minutes (default 3m)."""
        st = self.get_zone_ventilation_status(zone_id, now=now)
        min_m = int(st.get("min_airing_minutes", 3))
        if int(duration_minutes) < min_m:
            return None
        return self.mark_zone_aired(zone_id, duration_minutes=duration_minutes, now=now)

    def mark_zone_aired(
        self, zone_id: int, duration_minutes: int = 5, now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        """Record that a zone was freshly aired out."""
        now_dt = now or datetime.datetime.now()
        now_iso = now_dt.isoformat(timespec="seconds")
        today_str = now_dt.strftime("%Y-%m-%d")
        cur = self.get_zone_ventilation_status(zone_id, now=now_dt)
        prev_count = cur["aired_count_today"] if cur.get("aired_count_date") == today_str else 0
        new_count = prev_count + 1

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_ventilation_state (
                    zone_id, last_aired_at, last_aired_duration_minutes,
                    aired_count_today, aired_count_date, min_airing_minutes,
                    remind_after_hours, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    last_aired_at = excluded.last_aired_at,
                    last_aired_duration_minutes = excluded.last_aired_duration_minutes,
                    aired_count_today = excluded.aired_count_today,
                    aired_count_date = excluded.aired_count_date,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    now_iso,
                    max(1, int(duration_minutes)),
                    new_count,
                    today_str,
                    int(cur.get("min_airing_minutes", 3)),
                    int(cur.get("remind_after_hours", 24)),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_zone_ventilation_status(zone_id, now=now_dt)

    def set_zone_ventilation_config(
        self,
        zone_id: int,
        min_airing_minutes: Optional[int] = None,
        remind_after_hours: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Update per-zone airing reminder threshold and minimum window open minutes."""
        cur = self.get_zone_ventilation_status(zone_id)
        min_m = max(1, min(60, int(min_airing_minutes))) if min_airing_minutes is not None else int(cur["min_airing_minutes"])
        rem_h = max(4, min(168, int(remind_after_hours))) if remind_after_hours is not None else int(cur["remind_after_hours"])
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_ventilation_state (
                    zone_id, min_airing_minutes, remind_after_hours, updated_at
                ) VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    min_airing_minutes = excluded.min_airing_minutes,
                    remind_after_hours = excluded.remind_after_hours,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, min_m, rem_h),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_zone_ventilation_status(zone_id)

    def get_zone_ventilation_status(
        self, zone_id: int, now: Optional[datetime.datetime] = None
    ) -> Dict[str, Any]:
        """Return hours since last airing, daily count, and freshness status for a zone."""
        now_dt = now or datetime.datetime.now()
        today_str = now_dt.strftime("%Y-%m-%d")
        conn = self._get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM zone_ventilation_state WHERE zone_id = ?", (zone_id,)
            ).fetchone()
        except sqlite3.OperationalError:
            row = None
        finally:
            conn.close()

        last_aired_at = row["last_aired_at"] if row else None
        last_dur = int(row["last_aired_duration_minutes"] or 0) if row else 0
        aired_date = row["aired_count_date"] if row else None
        aired_today = int(row["aired_count_today"] or 0) if (row and aired_date == today_str) else 0
        min_m = int(row["min_airing_minutes"] or 3) if row else 3
        rem_h = int(row["remind_after_hours"] or 24) if row else 24

        hours_since = None
        status = "unknown"
        if last_aired_at:
            try:
                last_dt = datetime.datetime.fromisoformat(str(last_aired_at).replace(" ", "T")[:19])
                hours_since = round(max(0.0, (now_dt - last_dt).total_seconds() / 3600.0), 1)
                if hours_since >= rem_h:
                    status = "overdue"
                elif hours_since >= rem_h * 0.75:
                    status = "due_soon"
                else:
                    status = "fresh"
            except ValueError:
                pass

        return {
            "zone_id": zone_id,
            "last_aired_at": last_aired_at,
            "last_aired_duration_minutes": last_dur,
            "hours_since_aired": hours_since,
            "aired_count_today": aired_today,
            "aired_count_date": aired_date,
            "min_airing_minutes": min_m,
            "remind_after_hours": rem_h,
            "ventilation_needed": status == "overdue",
            "status": status,
        }

    def get_all_ventilation_status(self, now: Optional[datetime.datetime] = None) -> Dict[int, Dict[str, Any]]:
        """Return ventilation tracker summary for all zones."""
        res: Dict[int, Dict[str, Any]] = {}
        zmap: Dict[int, str] = {}
        if self.api and getattr(self.api, "state_manager", None) and getattr(self.api.state_manager, "zone_cache", None):
            for zid, zinfo in self.api.state_manager.zone_cache.items():
                zmap[zid] = zinfo.get("name", f"Zone {zid}")
        else:
            conn = self._get_connection()
            try:
                for r in conn.execute("SELECT zone_id, name FROM zones").fetchall():
                    zmap[int(r["zone_id"])] = r["name"]
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()

        for zid in sorted(zmap.keys()):
            st = self.get_zone_ventilation_status(zid, now=now)
            st["zone_name"] = zmap[zid]
            res[zid] = st
        return res
