#
# Copyright 2025-2026 The TadoLocal and AmpScm contributors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

"""Local Schedule Engine for Tado Local.

Allows setting per-zone heating schedules locally on the LAN without relying
on or sending data to the Tado Cloud app. When active, it overrules the Tado Cloud
app schedule by maintaining target temperatures on schedule transitions.
"""

import asyncio
import datetime
import json
import logging
import sqlite3
from typing import Dict, List, Optional, Tuple, Any

logger = logging.getLogger(__name__)


class LocalScheduler:
    """Manages local heating schedules and automates temperature transitions."""

    def __init__(self, api, db_path: str):
        self.api = api
        self.db_path = db_path
        self.task: Optional[asyncio.Task] = None
        self.is_running: bool = False
        # Track the last applied block per zone: zone_id -> (day_of_week, start_time, ...)
        self.last_applied_block: Dict[int, Tuple[Any, ...]] = {}

    async def start(self):
        """Start the background scheduler evaluation loop."""
        if self.is_running:
            return
        self.is_running = True
        self.task = asyncio.create_task(self._run_loop())
        logger.info("Local Schedule Engine started")

    async def stop(self):
        """Stop the background scheduler loop."""
        self.is_running = False
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("Local Schedule Engine stopped")

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS zone_manual_overrides (
                zone_id INTEGER PRIMARY KEY,
                override_type TEXT NOT NULL DEFAULT 'boost',
                target_temperature REAL NOT NULL,
                heating_mode INTEGER NOT NULL DEFAULT 1,
                expires_at TIMESTAMP,
                block_key_at_start TEXT,
                presence_aware BOOLEAN NOT NULL DEFAULT 1,
                presence_state_at_start TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        for stmt in (
            "ALTER TABLE zone_manual_overrides ADD COLUMN presence_aware BOOLEAN NOT NULL DEFAULT 1",
            "ALTER TABLE zone_manual_overrides ADD COLUMN presence_state_at_start TEXT",
            "ALTER TABLE local_schedules ADD COLUMN schedule_type TEXT NOT NULL DEFAULT 'home'",
            "ALTER TABLE zone_schedule_config ADD COLUMN away_schedule_enabled BOOLEAN NOT NULL DEFAULT 0",
        ):
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schedule_profiles (
                profile_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT,
                blocks_json TEXT NOT NULL DEFAULT '{}',
                is_active BOOLEAN NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        return conn

    def _active_block_signature(self, zone_id: int, now: Optional[datetime.datetime] = None) -> str:
        """Return stable signature string for the currently active schedule block."""
        blk = self.get_active_block(zone_id, now=now)
        if not blk:
            return ""
        return f"{blk['day_of_week']}:{blk['start_time']}:{blk['target_temperature']}"

    def _format_override_row(
        self, row: sqlite3.Row, now: datetime.datetime
    ) -> Optional[Dict[str, Any]]:
        """Format and validate a zone_manual_overrides row; returns None if expired."""
        exp_str = row["expires_at"]
        rem_secs = None
        if exp_str:
            try:
                exp_dt = datetime.datetime.fromisoformat(exp_str)
            except ValueError:
                return None
            if now >= exp_dt:
                return None
            rem_secs = max(1, int((exp_dt - now).total_seconds()))

        if row["override_type"] == "until_next_block":
            cur_sig = self._active_block_signature(row["zone_id"], now=now)
            if cur_sig != (row["block_key_at_start"] or ""):
                return None

        return {
            "zone_id": row["zone_id"],
            "active": True,
            "override_type": row["override_type"],
            "target_temperature": float(row["target_temperature"]),
            "heating_mode": int(row["heating_mode"]),
            "expires_at": exp_str,
            "remaining_seconds": rem_secs,
            "presence_aware": bool(row["presence_aware"]) if "presence_aware" in row.keys() else True,
            "presence_state_at_start": row["presence_state_at_start"] if "presence_state_at_start" in row.keys() else None,
        }

    def set_manual_override(
        self,
        zone_id: int,
        target_temperature: float,
        heating_mode: int = 1,
        override_type: str = "boost",
        duration_minutes: Optional[int] = None,
        now: Optional[datetime.datetime] = None,
        presence_aware: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Record a timed boost, until-next-block, or persistent manual override for a zone."""
        if now is None:
            now = datetime.datetime.now()
        exp_str = None
        if duration_minutes is not None and duration_minutes > 0:
            exp_dt = now + datetime.timedelta(minutes=int(duration_minutes))
            exp_str = exp_dt.isoformat(timespec="seconds")
        block_sig = self._active_block_signature(zone_id, now=now) if override_type == "until_next_block" else None

        skills = getattr(self.api, "skills_manager", None) if self.api else None
        if presence_aware is None:
            presence_aware = True
            if skills and hasattr(skills, "get_skill"):
                try:
                    aw_skill = skills.get_skill("away_mode")
                    if isinstance(aw_skill, dict) and isinstance(aw_skill.get("config"), dict):
                        presence_aware = bool(aw_skill["config"].get("clear_overrides_on_presence_change", True))
                except Exception:
                    pass

        presence_state = "home"
        if skills and hasattr(skills, "get_away_status"):
            try:
                aw = skills.get_away_status()
                if isinstance(aw, dict) and aw.get("is_away"):
                    presence_state = "away"
            except Exception:
                pass

        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_manual_overrides (
                    zone_id, override_type, target_temperature, heating_mode,
                    expires_at, block_key_at_start, presence_aware, presence_state_at_start
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(zone_id) DO UPDATE SET
                    override_type = excluded.override_type,
                    target_temperature = excluded.target_temperature,
                    heating_mode = excluded.heating_mode,
                    expires_at = excluded.expires_at,
                    block_key_at_start = excluded.block_key_at_start,
                    presence_aware = excluded.presence_aware,
                    presence_state_at_start = excluded.presence_state_at_start,
                    created_at = CURRENT_TIMESTAMP
                """,
                (
                    zone_id,
                    override_type,
                    float(target_temperature),
                    int(heating_mode),
                    exp_str,
                    block_sig,
                    1 if presence_aware else 0,
                    presence_state,
                ),
            )
            conn.commit()
            cur = conn.execute("SELECT * FROM zone_manual_overrides WHERE zone_id = ?", (zone_id,))
            row = cur.fetchone()
            return self._format_override_row(row, now) if row else {"zone_id": zone_id, "active": False}
        finally:
            conn.close()

    def clear_overrides_for_presence_change(self, new_presence: str) -> List[int]:
        """Clear presence-aware overrides created under a different Home/Away state."""
        conn = self._get_connection()
        cleared: List[int] = []
        try:
            rows = conn.execute(
                """
                SELECT zone_id, presence_state_at_start
                FROM zone_manual_overrides
                WHERE presence_aware = 1
                """
            ).fetchall()
            for r in rows:
                prev = r["presence_state_at_start"]
                if prev is None or prev != new_presence:
                    cleared.append(int(r["zone_id"]))
            if cleared:
                placeholders = ",".join("?" for _ in cleared)
                conn.execute(
                    f"DELETE FROM zone_manual_overrides WHERE zone_id IN ({placeholders})",
                    cleared,
                )
                conn.commit()
                for zid in cleared:
                    self.last_applied_block.pop(zid, None)
            return cleared
        finally:
            conn.close()

    def clear_manual_override(self, zone_id: int) -> bool:
        """Remove any manual/boost override for a zone."""
        conn = self._get_connection()
        try:
            cur = conn.execute("DELETE FROM zone_manual_overrides WHERE zone_id = ?", (zone_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def get_manual_override(
        self, zone_id: int, now: Optional[datetime.datetime] = None
    ) -> Optional[Dict[str, Any]]:
        """Return active override for a zone, auto-clearing and returning None if expired."""
        if now is None:
            now = datetime.datetime.now()
        conn = self._get_connection()
        try:
            cur = conn.execute("SELECT * FROM zone_manual_overrides WHERE zone_id = ?", (zone_id,))
            row = cur.fetchone()
            if not row:
                return None
            formatted = self._format_override_row(row, now)
            if formatted is None:
                conn.execute("DELETE FROM zone_manual_overrides WHERE zone_id = ?", (zone_id,))
                conn.commit()
                self.last_applied_block.pop(zone_id, None)
            return formatted
        finally:
            conn.close()

    def get_all_manual_overrides(
        self, now: Optional[datetime.datetime] = None
    ) -> Dict[int, Dict[str, Any]]:
        """Return active manual/boost overrides keyed by zone_id (pruning expired entries)."""
        if now is None:
            now = datetime.datetime.now()
        conn = self._get_connection()
        results: Dict[int, Dict[str, Any]] = {}
        expired_ids: List[int] = []
        try:
            for row in conn.execute("SELECT * FROM zone_manual_overrides").fetchall():
                formatted = self._format_override_row(row, now)
                if formatted is None:
                    expired_ids.append(row["zone_id"])
                    self.last_applied_block.pop(row["zone_id"], None)
                else:
                    results[row["zone_id"]] = formatted
            if expired_ids:
                conn.executemany(
                    "DELETE FROM zone_manual_overrides WHERE zone_id = ?",
                    [(zid,) for zid in expired_ids],
                )
                conn.commit()
            return results
        finally:
            conn.close()
        return conn

    def get_zone_schedule(self, zone_id: int, schedule_type: str = "home") -> Dict[str, Any]:
        """Retrieve the schedule and enabled status for a given zone ('home' or 'away')."""
        stype = (schedule_type or "home").strip().lower()
        if stype not in ("home", "away"):
            stype = "home"
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            # Fetch config
            cur.execute(
                "SELECT enabled, away_schedule_enabled, mode, updated_at FROM zone_schedule_config WHERE zone_id = ?",
                (zone_id,)
            )
            config_row = cur.fetchone()
            enabled = bool(config_row["enabled"]) if config_row else False
            away_sched_enabled = bool(config_row["away_schedule_enabled"]) if (config_row and "away_schedule_enabled" in config_row.keys()) else False
            mode = config_row["mode"] if config_row else "local"

            # Fetch blocks
            cur.execute(
                """
                SELECT id, zone_id, COALESCE(schedule_type, 'home') as schedule_type,
                       day_of_week, start_time, target_temperature
                FROM local_schedules
                WHERE zone_id = ? AND COALESCE(schedule_type, 'home') = ?
                ORDER BY day_of_week ASC, start_time ASC
                """,
                (zone_id, stype)
            )
            rows = cur.fetchall()
            blocks = [
                {
                    "id": row["id"],
                    "zone_id": row["zone_id"],
                    "schedule_type": row["schedule_type"],
                    "day_of_week": row["day_of_week"],
                    "start_time": row["start_time"],
                    "target_temperature": float(row["target_temperature"]),
                }
                for row in rows
            ]
        finally:
            conn.close()

        # Determine currently active block for preview
        active_block = self.get_active_block(zone_id, schedule_type=stype)

        return {
            "zone_id": zone_id,
            "schedule_type": stype,
            "enabled": enabled,
            "away_schedule_enabled": away_sched_enabled,
            "mode": mode,
            "blocks": blocks,
            "active_block": active_block,
        }

    def get_all_schedules(self) -> Dict[int, Dict[str, Any]]:
        """Retrieve schedule config and block counts for all zones."""
        configs = {}
        counts = {}
        away_counts = {}
        summary = {}

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT zone_id, enabled, away_schedule_enabled, mode FROM zone_schedule_config")
            configs = {
                row["zone_id"]: {
                    "enabled": bool(row["enabled"]),
                    "away_schedule_enabled": bool(row["away_schedule_enabled"]) if "away_schedule_enabled" in row.keys() else False,
                    "mode": row["mode"],
                }
                for row in cur.fetchall()
            }

            cur.execute("SELECT zone_id, COUNT(*) as count FROM local_schedules WHERE COALESCE(schedule_type, 'home') = 'home' GROUP BY zone_id")
            counts = {row["zone_id"]: row["count"] for row in cur.fetchall()}

            cur.execute("SELECT zone_id, COUNT(*) as count FROM local_schedules WHERE schedule_type = 'away' GROUP BY zone_id")
            away_counts = {row["zone_id"]: row["count"] for row in cur.fetchall()}

            cur.execute("SELECT zone_id, name FROM zones")
            for row in cur.fetchall():
                zid = row["zone_id"]
                cfg = configs.get(zid, {"enabled": False, "away_schedule_enabled": False, "mode": "local"})
                summary[zid] = {
                    "zone_id": zid,
                    "name": row["name"],
                    "enabled": cfg["enabled"],
                    "away_schedule_enabled": cfg.get("away_schedule_enabled", False),
                    "mode": cfg["mode"],
                    "block_count": counts.get(zid, 0),
                    "away_block_count": away_counts.get(zid, 0),
                }
        finally:
            conn.close()

        return summary

    def set_zone_away_schedule_enabled(self, zone_id: int, enabled: bool) -> Dict[str, Any]:
        """Toggle separate Away schedule usage on/off for a zone."""
        conn = self._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO zone_schedule_config (zone_id, away_schedule_enabled, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    away_schedule_enabled = excluded.away_schedule_enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, 1 if enabled else 0),
            )
            conn.commit()
        finally:
            conn.close()
        self.last_applied_block.pop(zone_id, None)
        return {"zone_id": zone_id, "away_schedule_enabled": enabled}

    def get_zone_away_target(
        self, zone_id: int, now: Optional[datetime.datetime] = None
    ) -> Optional[float]:
        """Return target temperature from zone's dedicated Away schedule if enabled & populated."""
        sched = self.get_zone_schedule(zone_id, schedule_type="away")
        if not sched.get("away_schedule_enabled") or not sched.get("blocks"):
            return None
        blk = self.get_active_block(zone_id, now=now, schedule_type="away")
        return float(blk["target_temperature"]) if blk else None

    def set_zone_enabled(self, zone_id: int, enabled: bool) -> Dict[str, Any]:
        """Toggle local schedule overrule on/off for a zone."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO zone_schedule_config (zone_id, enabled, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(zone_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (zone_id, 1 if enabled else 0)
            )
            conn.commit()
        finally:
            conn.close()

        # Clear tracked block so state changes apply immediately
        self.last_applied_block.pop(zone_id, None)
        logger.info(f"Local schedule for zone {zone_id} set to enabled={enabled}")

        return {"zone_id": zone_id, "enabled": enabled}

    def save_zone_schedule(
        self,
        zone_id: int,
        blocks: List[Dict[str, Any]],
        enabled: Optional[bool] = None,
        schedule_type: str = "home",
        away_schedule_enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Save schedule blocks ('home' or 'away') for a zone and optionally update enabled state."""
        stype = (schedule_type or "home").strip().lower()
        if stype not in ("home", "away"):
            stype = "home"
        conn = self._get_connection()
        try:
            cur = conn.cursor()

            if enabled is not None:
                cur.execute(
                    """
                    INSERT INTO zone_schedule_config (zone_id, enabled, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (zone_id, 1 if enabled else 0)
                )
            if away_schedule_enabled is not None:
                cur.execute(
                    """
                    INSERT INTO zone_schedule_config (zone_id, away_schedule_enabled, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        away_schedule_enabled = excluded.away_schedule_enabled,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (zone_id, 1 if away_schedule_enabled else 0)
                )

            # Replace existing blocks for this schedule_type
            cur.execute(
                "DELETE FROM local_schedules WHERE zone_id = ? AND COALESCE(schedule_type, 'home') = ?",
                (zone_id, stype),
            )

            for b in blocks:
                day = int(b.get("day_of_week", -1))
                time_str = str(b.get("start_time", "00:00")).strip()
                # Basic normalization of HH:MM
                parts = time_str.split(":")
                hh = int(parts[0])
                mm = int(parts[1]) if len(parts) > 1 else 0
                norm_time = f"{hh:02d}:{mm:02d}"

                temp = float(b.get("target_temperature", 20.0))
                temp = max(5.0, min(30.0, round(temp, 1)))

                cur.execute(
                    """
                    INSERT INTO local_schedules (zone_id, schedule_type, day_of_week, start_time, target_temperature)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (zone_id, stype, day, norm_time, temp)
                )

            conn.commit()
        finally:
            conn.close()

        # Invalidate last applied cache so new schedule is applied
        self.last_applied_block.pop(zone_id, None)
        logger.info(f"Saved {len(blocks)} local {stype} schedule blocks for zone {zone_id}")

        return self.get_zone_schedule(zone_id, schedule_type=stype)

    # ------------------------------------------------------------------
    # Named Schedule Profiles (multi-zone snapshots)
    # ------------------------------------------------------------------

    @staticmethod
    def _format_profile_row(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            snapshot = json.loads(row["blocks_json"] or "{}")
        except (ValueError, TypeError):
            snapshot = {}
        zone_count = len(snapshot)
        block_count = sum(
            len(v.get("blocks", [])) for v in snapshot.values() if isinstance(v, dict)
        )
        return {
            "profile_id": int(row["profile_id"]),
            "name": row["name"],
            "description": row["description"],
            "is_active": bool(row["is_active"]),
            "zone_count": zone_count,
            "block_count": block_count,
            "zones": snapshot,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_schedule_profiles(self) -> List[Dict[str, Any]]:
        """List all saved multi-zone schedule profiles."""
        conn = self._get_connection()
        try:
            rows = conn.execute(
                """
                SELECT profile_id, name, description, blocks_json, is_active, created_at, updated_at
                FROM schedule_profiles
                ORDER BY is_active DESC, name COLLATE NOCASE ASC
                """
            ).fetchall()
            return [self._format_profile_row(r) for r in rows]
        finally:
            conn.close()

    def get_active_schedule_profile(self) -> Optional[Dict[str, Any]]:
        """Return currently active schedule profile if one is active."""
        conn = self._get_connection()
        try:
            row = conn.execute(
                """
                SELECT profile_id, name, description, blocks_json, is_active, created_at, updated_at
                FROM schedule_profiles
                WHERE is_active = 1
                LIMIT 1
                """
            ).fetchone()
            return self._format_profile_row(row) if row else None
        finally:
            conn.close()

    def save_schedule_profile(
        self,
        name: str,
        description: Optional[str] = None,
        zone_ids: Optional[List[int]] = None,
        activate: bool = True,
    ) -> Dict[str, Any]:
        """Snapshot current schedules across all or selected zones as a named profile."""
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Profile name cannot be empty")

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if zone_ids is None:
                zrows = cur.execute("SELECT zone_id, name FROM zones ORDER BY zone_id ASC").fetchall()
                target_zids = [int(r["zone_id"]) for r in zrows]
            else:
                target_zids = [int(z) for z in zone_ids]

            snapshot: Dict[str, Any] = {}
            for zid in target_zids:
                sched = self.get_zone_schedule(zid)
                snapshot[str(zid)] = {
                    "enabled": bool(sched.get("enabled", False)),
                    "blocks": [
                        {
                            "day_of_week": int(b["day_of_week"]),
                            "start_time": str(b["start_time"]),
                            "target_temperature": float(b["target_temperature"]),
                        }
                        for b in sched.get("blocks", [])
                    ],
                }

            blocks_json = json.dumps(snapshot)
            if activate:
                cur.execute("UPDATE schedule_profiles SET is_active = 0")

            cur.execute(
                """
                INSERT INTO schedule_profiles (name, description, blocks_json, is_active, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(name) DO UPDATE SET
                    description = COALESCE(excluded.description, schedule_profiles.description),
                    blocks_json = excluded.blocks_json,
                    is_active = CASE WHEN ? = 1 THEN 1 ELSE schedule_profiles.is_active END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (clean_name, description, blocks_json, 1 if activate else 0, 1 if activate else 0),
            )
            conn.commit()
            row = cur.execute(
                """
                SELECT profile_id, name, description, blocks_json, is_active, created_at, updated_at
                FROM schedule_profiles
                WHERE name = ?
                """,
                (clean_name,),
            ).fetchone()
            return self._format_profile_row(row)
        finally:
            conn.close()

    def apply_schedule_profile(
        self,
        profile_id: Optional[int] = None,
        profile_name: Optional[str] = None,
        apply_enabled: bool = True,
    ) -> Dict[str, Any]:
        """Restore schedules from a named profile across its zones and mark it active."""
        conn = self._get_connection()
        try:
            if profile_id is not None:
                row = conn.execute(
                    "SELECT * FROM schedule_profiles WHERE profile_id = ?", (int(profile_id),)
                ).fetchone()
            elif profile_name is not None:
                row = conn.execute(
                    "SELECT * FROM schedule_profiles WHERE LOWER(name) = LOWER(?)",
                    (profile_name.strip(),),
                ).fetchone()
            else:
                raise ValueError("Provide profile_id or profile_name")

            if not row:
                raise ValueError("Schedule profile not found")

            profile = self._format_profile_row(row)
            pid = profile["profile_id"]
            conn.execute("UPDATE schedule_profiles SET is_active = 0")
            conn.execute(
                "UPDATE schedule_profiles SET is_active = 1, updated_at = CURRENT_TIMESTAMP WHERE profile_id = ?",
                (pid,),
            )
            conn.commit()
        finally:
            conn.close()

        applied_zones: List[int] = []
        for zid_str, zone_cfg in profile["zones"].items():
            if not isinstance(zone_cfg, dict):
                continue
            zid = int(zid_str)
            en = bool(zone_cfg.get("enabled", False)) if apply_enabled else None
            self.save_zone_schedule(zid, zone_cfg.get("blocks", []), enabled=en)
            applied_zones.append(zid)

        profile["is_active"] = True
        profile["applied_zones"] = applied_zones
        return profile

    def delete_schedule_profile(self, profile_id: int) -> bool:
        """Delete a named schedule profile."""
        conn = self._get_connection()
        try:
            cur = conn.execute("DELETE FROM schedule_profiles WHERE profile_id = ?", (int(profile_id),))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def get_active_block(
        self,
        zone_id: int,
        now: Optional[datetime.datetime] = None,
        schedule_type: str = "home",
    ) -> Optional[Dict[str, Any]]:
        """
        Determine which schedule block is active right now for a given zone ('home' or 'away').
        Handles wrapping around midnight to the prior day's last block if the current time
        is before the day's first scheduled block.
        """
        now = now or datetime.datetime.now()
        current_weekday = now.weekday()  # 0=Monday, ..., 6=Sunday
        current_time_str = now.strftime("%H:%M")
        stype = (schedule_type or "home").strip().lower()
        if stype not in ("home", "away"):
            stype = "home"

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, zone_id, day_of_week, start_time, target_temperature
                FROM local_schedules
                WHERE zone_id = ? AND COALESCE(schedule_type, 'home') = ?
                ORDER BY start_time ASC
                """,
                (zone_id, stype)
            )
            all_blocks = [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

        if not all_blocks:
            return None

        # Filter blocks applicable for today: specific day_of_week matches or all-days (-1)
        today_blocks = [
            b for b in all_blocks
            if b["day_of_week"] == current_weekday or b["day_of_week"] == -1
        ]

        # Prefer day-specific blocks if any exist for today
        day_specific = [b for b in today_blocks if b["day_of_week"] == current_weekday]
        active_today_pool = day_specific if day_specific else today_blocks
        active_today_pool.sort(key=lambda x: x["start_time"])

        # Find the latest block that has already started today
        candidate = None
        for b in active_today_pool:
            if b["start_time"] <= current_time_str:
                candidate = b
            else:
                break

        if candidate:
            return candidate

        # If current time is before the first block today, fall back to the last block of yesterday
        prev_weekday = (current_weekday - 1) % 7
        yesterday_blocks = [
            b for b in all_blocks
            if b["day_of_week"] == prev_weekday or b["day_of_week"] == -1
        ]
        prev_specific = [b for b in yesterday_blocks if b["day_of_week"] == prev_weekday]
        yesterday_pool = prev_specific if prev_specific else yesterday_blocks
        yesterday_pool.sort(key=lambda x: x["start_time"])

        if yesterday_pool:
            return yesterday_pool[-1]

        # Final fallback: return the last block of today's pool
        if active_today_pool:
            return active_today_pool[-1]

        return None

    def get_next_block(
        self,
        zone_id: int,
        now: Optional[datetime.datetime] = None,
        schedule_type: str = "home",
    ) -> Optional[Tuple[Dict[str, Any], int]]:
        """
        Find the next schedule block (today or first block tomorrow across midnight)
        after current time and return (block, minutes_until_start).
        """
        now = now or datetime.datetime.now()
        current_weekday = now.weekday()
        current_time_str = now.strftime("%H:%M")
        now_minutes = now.hour * 60 + now.minute
        stype = (schedule_type or "home").strip().lower()
        if stype not in ("home", "away"):
            stype = "home"

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, zone_id, day_of_week, start_time, target_temperature
                FROM local_schedules
                WHERE zone_id = ? AND COALESCE(schedule_type, 'home') = ?
                ORDER BY start_time ASC
                """,
                (zone_id, stype)
            )
            all_blocks = [dict(row) for row in cur.fetchall()]
        finally:
            conn.close()

        if not all_blocks:
            return None

        today_blocks = [
            b for b in all_blocks
            if b["day_of_week"] == current_weekday or b["day_of_week"] == -1
        ]
        day_specific = [b for b in today_blocks if b["day_of_week"] == current_weekday]
        pool = day_specific if day_specific else today_blocks
        pool.sort(key=lambda x: x["start_time"])

        for b in pool:
            if b["start_time"] > current_time_str:
                parts = b["start_time"].split(":")
                block_min = int(parts[0]) * 60 + int(parts[1])
                diff_min = block_min - now_minutes
                return b, diff_min

        # Wrap across midnight: check tomorrow's first block
        tomorrow_weekday = (current_weekday + 1) % 7
        tomorrow_blocks = [
            b for b in all_blocks
            if b["day_of_week"] == tomorrow_weekday or b["day_of_week"] == -1
        ]
        tomorrow_specific = [b for b in tomorrow_blocks if b["day_of_week"] == tomorrow_weekday]
        tomorrow_pool = tomorrow_specific if tomorrow_specific else tomorrow_blocks
        tomorrow_pool.sort(key=lambda x: x["start_time"])

        if tomorrow_pool:
            b = tomorrow_pool[0]
            parts = b["start_time"].split(":")
            block_min = int(parts[0]) * 60 + int(parts[1])
            diff_min = (1440 - now_minutes) + block_min
            return b, diff_min

        return None

    async def evaluate_zone(
        self,
        zone_id: int,
        force: bool = False,
        now: Optional[datetime.datetime] = None,
    ) -> Optional[float]:
        """
        Check and apply the scheduled temperature for a single zone if active and changed.
        Returns the applied temperature if a change was made, or None otherwise.
        """
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT enabled FROM zone_schedule_config WHERE zone_id = ?", (zone_id,))
            row = cur.fetchone()
            if not row or not row["enabled"]:
                return None
        finally:
            conn.close()

        # Check if Skills override schedule (Holiday Mode, Away Mode + Away Schedule + Per-Room Presence, Open Window, Valve Exercise)
        skills = getattr(self.api, "skills_manager", None)

        def _apply_local_ext_comp(raw_temp: Optional[float], desired_temp: float) -> Tuple[Optional[float], float]:
            if not skills or not hasattr(skills, "get_local_external_compensation"):
                return raw_temp, float(desired_temp)
            try:
                comp = skills.get_local_external_compensation(zone_id, raw_temp, float(desired_temp))
                if isinstance(comp, dict) and comp.get("active"):
                    eff_t = comp.get("effective_room_temp")
                    comp_t = comp.get("compensated_target")
                    out_t = float(comp_t) if isinstance(comp_t, (int, float)) and not isinstance(comp_t, bool) else float(desired_temp)
                    out_room = float(eff_t) if isinstance(eff_t, (int, float)) and not isinstance(eff_t, bool) else raw_temp
                    return out_room, out_t
            except Exception:
                pass
            return raw_temp, float(desired_temp)

        active_sched_type = "home"
        if skills:
            if hasattr(skills, "check_and_expire_holiday"):
                try:
                    if await skills.check_and_expire_holiday(now=now, skip_zone_id=zone_id):
                        force = True
                except Exception:
                    pass
            if hasattr(skills, "get_holiday_status"):
                try:
                    hol_status = skills.get_holiday_status(now=now)
                    if isinstance(hol_status, dict) and hol_status.get("enabled"):
                        return None
                except Exception:
                    pass

            used_presence_resolver = False
            if hasattr(skills, "resolve_zone_presence_behavior"):
                try:
                    behavior = skills.resolve_zone_presence_behavior(zone_id)
                    if isinstance(behavior, str) and behavior in (
                        "home_schedule", "away_or_setback", "unoccupied_setback"
                    ):
                        used_presence_resolver = True
                        if behavior == "unoccupied_setback":
                            rp = skills.get_zone_presence(zone_id)
                            sb_temp = rp.get("unoccupied_temp") if isinstance(rp, dict) else None
                            if sb_temp is None and hasattr(skills, "get_away_status"):
                                aw_st = skills.get_away_status()
                                sb_temp = aw_st.get("away_temp", 16.0) if isinstance(aw_st, dict) else 16.0
                            sb_key = ("presence", "unoccupied", float(sb_temp))
                            if force or self.last_applied_block.get(zone_id) != sb_key:
                                ok = await self.api.set_zone_temperature(zone_id, float(sb_temp))
                                if ok:
                                    self.last_applied_block[zone_id] = sb_key
                                    return float(sb_temp)
                            return None
                        elif behavior == "away_or_setback":
                            away_sched = self.get_zone_schedule(zone_id, schedule_type="away")
                            if away_sched.get("away_schedule_enabled") and away_sched.get("blocks"):
                                active_sched_type = "away"
                            else:
                                return None
                except Exception:
                    used_presence_resolver = False

            if not used_presence_resolver and hasattr(skills, "get_away_status"):
                try:
                    away_status = skills.get_away_status()
                    if isinstance(away_status, dict) and away_status.get("enabled") and away_status.get("is_away"):
                        return None
                except Exception:
                    pass

            if hasattr(skills, "window_saved_states") and isinstance(skills.window_saved_states, dict):
                if zone_id in skills.window_saved_states:
                    return None

            if hasattr(skills, "valve_exercise_active") and isinstance(skills.valve_exercise_active, dict):
                if zone_id in skills.valve_exercise_active:
                    return None

        # Respect active Boost / timed / until_next_block / manual overrides
        if self.get_manual_override(zone_id, now=now) is not None:
            return None

        if skills:
            # Check Early Start if next block is approaching
            if hasattr(skills, "check_early_start"):
                try:
                    early_enabled = (
                        not hasattr(skills, "is_skill_enabled")
                        or skills.is_skill_enabled("early_start", zone_id=zone_id)
                    )
                    next_info = self.get_next_block(zone_id, now=now, schedule_type=active_sched_type) if early_enabled else None
                    if next_info:
                        next_block, minutes_until = next_info
                        early_key = (
                            next_block["day_of_week"],
                            next_block["start_time"],
                            "early_start",
                            next_block["target_temperature"],
                        )
                        # Once Early Start has started preheating for this upcoming block, keep it
                        # latched until the block begins instead of falling back to the prior block
                        # on the next tick or aborting mid-preheat if sensor warmth shrinks deficit.
                        if not force and self.last_applied_block.get(zone_id) == early_key:
                            return None

                        zone_info = self.api.state_manager.zone_cache.get(zone_id, {}) if (self.api and hasattr(self.api, "state_manager") and self.api.state_manager) else {}
                        leader_id = zone_info.get("leader_device_id")
                        cur_state = self.api.state_manager.get_current_state(leader_id) if (leader_id and self.api and self.api.state_manager) else {}
                        current_temp = cur_state.get("current_temperature")
                        eff_temp_early, _ = _apply_local_ext_comp(current_temp, next_block["target_temperature"])
                        if eff_temp_early is not None:
                            preheat_temp = skills.check_early_start(
                                zone_id=zone_id,
                                current_temp=eff_temp_early,
                                next_block_temp=next_block["target_temperature"],
                                minutes_until_block=minutes_until,
                            )
                            if preheat_temp is not None:
                                _, preheat_eff = _apply_local_ext_comp(current_temp, preheat_temp)
                                early_key = (next_block["day_of_week"], next_block["start_time"], "early_start", preheat_eff)
                                if force or self.last_applied_block.get(zone_id) != early_key:
                                    logger.info(f"[LocalScheduler] Early Start: Preheating zone {zone_id} to {preheat_eff}°C")
                                    success = await self.api.set_zone_temperature(zone_id, preheat_eff)
                                    if success:
                                        self.last_applied_block[zone_id] = early_key
                                        return preheat_eff
                                return None
                except Exception as e:
                    logger.debug(f"[LocalScheduler] Early start check skipped: {e}")

        active_block = self.get_active_block(zone_id, now=now, schedule_type=active_sched_type)
        if not active_block:
            return None

        # Check Optimal Stop / Coast-in before a cooler upcoming block
        if skills and hasattr(skills, "check_optimal_stop"):
            try:
                next_info = self.get_next_block(zone_id, now=now, schedule_type=active_sched_type)
                if next_info:
                    next_block, minutes_until = next_info
                    opt_key_prefix = (next_block["day_of_week"], next_block["start_time"], "optimal_stop")
                    last_key = self.last_applied_block.get(zone_id)
                    if not force and isinstance(last_key, tuple) and len(last_key) >= 3 and last_key[:3] == opt_key_prefix:
                        return None
                    zone_info = self.api.state_manager.zone_cache.get(zone_id, {}) if (self.api and hasattr(self.api, "state_manager") and self.api.state_manager) else {}
                    leader_id = zone_info.get("leader_device_id")
                    cur_state = self.api.state_manager.get_current_state(leader_id) if (leader_id and self.api and self.api.state_manager) else {}
                    current_temp = cur_state.get("current_temperature")
                    eff_temp_opt, _ = _apply_local_ext_comp(current_temp, active_block["target_temperature"])
                    if eff_temp_opt is not None:
                        coast_temp = skills.check_optimal_stop(
                            zone_id=zone_id,
                            current_temp=float(eff_temp_opt),
                            current_target=float(active_block["target_temperature"]),
                            next_block_temp=float(next_block["target_temperature"]),
                            minutes_until_block=minutes_until,
                        )
                        if isinstance(coast_temp, (int, float)) and not isinstance(coast_temp, bool):
                            _, coast_eff = _apply_local_ext_comp(current_temp, float(coast_temp))
                            opt_key = (*opt_key_prefix, coast_eff)
                            if force or last_key != opt_key:
                                success = await self.api.set_zone_temperature(zone_id, coast_eff)
                                if success:
                                    self.last_applied_block[zone_id] = opt_key
                                    return coast_eff
                            return None
            except Exception as e:
                logger.debug(f"[LocalScheduler] Optimal stop check skipped: {e}")

        target_temp_eff = float(active_block["target_temperature"])
        op_boost_applied = 0.0
        if (
            skills
            and hasattr(skills, "get_zone_hygrothermal_status")
            and target_temp_eff >= 19.0
        ):
            try:
                hygro = skills.get_zone_hygrothermal_status(zone_id)
                if isinstance(hygro, dict) and hygro.get("operative_effective"):
                    zone_info = self.api.state_manager.zone_cache.get(zone_id, {}) if (self.api and hasattr(self.api, "state_manager") and self.api.state_manager) else {}
                    leader_id = zone_info.get("leader_device_id")
                    cur_s = self.api.state_manager.get_current_state(leader_id) if (leader_id and self.api and self.api.state_manager) else {}
                    if isinstance(cur_s, dict) and cur_s.get("current_temperature") is not None:
                        hygro = skills.update_zone_hygrothermal(
                            zone_id,
                            cur_s.get("current_temperature"),
                            cur_s.get("humidity"),
                        )
                    boost_v = hygro.get("operative_boost_c", 0.0) if isinstance(hygro, dict) else 0.0
                    if isinstance(boost_v, (int, float)) and not isinstance(boost_v, bool) and boost_v > 0:
                        op_boost_applied = float(boost_v)
                        target_temp_eff = round(min(30.0, target_temp_eff + op_boost_applied), 1)
            except Exception:
                pass

        # Apply 100% local Valve Target compensation if enabled for this zone
        if skills and hasattr(skills, "get_local_external_compensation"):
            try:
                zone_info = self.api.state_manager.zone_cache.get(zone_id, {}) if (self.api and hasattr(self.api, "state_manager") and self.api.state_manager) else {}
                leader_id = zone_info.get("leader_device_id")
                cur_s = self.api.state_manager.get_current_state(leader_id) if (leader_id and self.api and self.api.state_manager) else {}
                raw_t = cur_s.get("current_temperature") if isinstance(cur_s, dict) else None
                _, target_temp_eff = _apply_local_ext_comp(raw_t, target_temp_eff)
            except Exception:
                pass

        block_key = (
            active_sched_type,
            active_block["day_of_week"],
            active_block["start_time"],
            target_temp_eff
        )

        last_key = self.last_applied_block.get(zone_id)
        if force or last_key != block_key:
            target_temp = target_temp_eff
            logger.info(
                f"[LocalScheduler] Applying schedule for zone {zone_id}: {target_temp}°C "
                f"(block: start={active_block['start_time']}, day={active_block['day_of_week']})"
            )
            try:
                success = await self.api.set_zone_temperature(zone_id, target_temp)
                if success:
                    self.last_applied_block[zone_id] = block_key
                    return target_temp
                else:
                    logger.warning(f"[LocalScheduler] Failed to set zone temperature for zone {zone_id}")
            except Exception as e:
                logger.error(f"[LocalScheduler] Exception applying schedule for zone {zone_id}: {e}")

        return None

    async def evaluate_all(self, force: bool = False):
        """Evaluate all enabled zones."""
        skills = getattr(self.api, "skills_manager", None)
        if skills and hasattr(skills, "check_and_expire_holiday"):
            try:
                await skills.check_and_expire_holiday()
            except Exception as e:
                logger.debug(f"[LocalScheduler] Holiday check error: {e}")

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT zone_id FROM zone_schedule_config WHERE enabled = 1")
            enabled_zones = [row["zone_id"] for row in cur.fetchall()]
        finally:
            conn.close()

        for zid in enabled_zones:
            try:
                await self.evaluate_zone(zid, force=force)
            except Exception as e:
                logger.error(f"[LocalScheduler] Error evaluating zone {zid}: {e}")

        skills = getattr(self.api, "skills_manager", None)
        if skills and hasattr(skills, "check_and_run_valve_exercise"):
            try:
                await skills.check_and_run_valve_exercise()
            except Exception as e:
                logger.debug(f"[LocalScheduler] Valve exercise check error: {e}")
        if skills and hasattr(skills, "maybe_refresh_open_meteo"):
            try:
                await skills.maybe_refresh_open_meteo()
            except Exception as e:
                logger.debug(f"[LocalScheduler] Open-Meteo background refresh error: {e}")

    async def _run_loop(self):
        """Periodic evaluation loop."""
        logger.info("[LocalScheduler] Background loop active")
        # Run an initial evaluation shortly after startup
        await asyncio.sleep(5)
        while self.is_running:
            try:
                await self.evaluate_all()
            except Exception as e:
                logger.error(f"[LocalScheduler] Evaluation error in background loop: {e}")
            # Check every 25 seconds
            await asyncio.sleep(25)
