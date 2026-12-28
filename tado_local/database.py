#
# Copyright 2025 The TadoLocal and AmpScm contributors.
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

"""Database schema for Tado Local."""

DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS pairings (
    id INTEGER PRIMARY KEY,
    bridge_ip TEXT UNIQUE,
    pairing_data TEXT
);

CREATE TABLE IF NOT EXISTS controller_identity (
    id INTEGER PRIMARY KEY,
    controller_id TEXT UNIQUE,
    private_key BLOB,
    public_key BLOB,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS pairing_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bridge_ip TEXT,
    controller_id TEXT,
    session_state TEXT,
    part1_salt BLOB,
    part1_public_key BLOB,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (controller_id) REFERENCES controller_identity(controller_id)
);

CREATE TABLE IF NOT EXISTS tado_homes (
    tado_home_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    timezone TEXT,
    temperature_unit TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS zones (
    zone_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tado_zone_id INTEGER,
    tado_home_id INTEGER,
    name TEXT NOT NULL,
    zone_type TEXT,
    leader_device_id INTEGER,
    order_id INTEGER,
    window_open_time INTEGER NOT NULL DEFAULT 30,
    window_rest_time INTEGER NOT NULL DEFAULT 15,
    cloud_valve_position INTEGER,
    cloud_valve_updated_at TIMESTAMP,
    presence_mode TEXT NOT NULL DEFAULT 'follow_home',
    presence_updated_at TIMESTAMP,
    guest_exempt BOOLEAN NOT NULL DEFAULT 0,
    unoccupied_temp REAL,
    radiator_watts INTEGER NOT NULL DEFAULT 1000,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (tado_home_id) REFERENCES tado_homes(tado_home_id) ON DELETE CASCADE,
    FOREIGN KEY (leader_device_id) REFERENCES devices(device_id) ON DELETE SET NULL,
    UNIQUE(tado_home_id, tado_zone_id)
);

CREATE INDEX IF NOT EXISTS idx_zones_order ON zones(order_id);
CREATE INDEX IF NOT EXISTS idx_zones_tado ON zones(tado_home_id, tado_zone_id);

CREATE TABLE IF NOT EXISTS devices (
    device_id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial_number TEXT UNIQUE NOT NULL,
    aid INTEGER,
    zone_id INTEGER,
    tado_zone_id INTEGER,
    device_type TEXT,
    name TEXT,
    model TEXT,
    manufacturer TEXT,
    battery_state TEXT,
    firmware_version TEXT,
    is_zone_leader BOOLEAN DEFAULT 0,
    is_circuit_driver BOOLEAN DEFAULT 0,
    is_zone_driver BOOLEAN DEFAULT 0,
    duties TEXT,
    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_devices_serial ON devices(serial_number);
CREATE INDEX IF NOT EXISTS idx_devices_zone ON devices(zone_id);
CREATE INDEX IF NOT EXISTS idx_devices_tado_zone ON devices(tado_zone_id);

CREATE TABLE IF NOT EXISTS device_state_history (
    device_id INTEGER NOT NULL,
    timestamp_bucket TEXT NOT NULL,
    current_temperature REAL,
    target_temperature REAL,
    current_heating_cooling_state INTEGER,
    target_heating_cooling_state INTEGER,
    heating_threshold_temperature REAL,
    cooling_threshold_temperature REAL,
    temperature_display_units INTEGER,
    battery_level INTEGER,
    status_low_battery INTEGER,
    humidity REAL,
    target_humidity REAL,
    active_state INTEGER,
    valve_position INTEGER,
    window INTEGER,
    window_lastupdate TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (device_id, timestamp_bucket),
    FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_history_device_time ON device_state_history(device_id, timestamp_bucket DESC);
"""

HOMEKIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS homekit_cache (
    homekit_id TEXT PRIMARY KEY,
    config_num INTEGER NOT NULL,
    accessories TEXT NOT NULL,
    broadcast_key TEXT,
    state_num INTEGER,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

CLOUD_SCHEMA = """
CREATE TABLE IF NOT EXISTS tado_cloud_tokens (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    access_token TEXT,
    refresh_token TEXT,
    token_type TEXT,
    expires_at REAL,
    home_id INTEGER,
    scope TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tado_cloud_cache (
    home_id INTEGER NOT NULL,
    endpoint TEXT NOT NULL,
    response_data TEXT NOT NULL,
    etag TEXT,
    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,
    PRIMARY KEY (home_id, endpoint)
);

CREATE INDEX IF NOT EXISTS idx_cloud_cache_expiry ON tado_cloud_cache(home_id, expires_at);

CREATE TABLE IF NOT EXISTS tado_cloud_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    auto_sync_enabled BOOLEAN NOT NULL DEFAULT 1,
    dynamic_interval_minutes INTEGER NOT NULL DEFAULT 240,
    static_interval_hours INTEGER NOT NULL DEFAULT 24,
    sync_devices_on_dynamic BOOLEAN NOT NULL DEFAULT 1,
    calls_reserve INTEGER,
    night_economy_enabled BOOLEAN NOT NULL DEFAULT 0,
    night_start TEXT NOT NULL DEFAULT '23:00',
    night_end TEXT NOT NULL DEFAULT '06:00',
    night_interval_minutes INTEGER NOT NULL DEFAULT 0,
    auto_throttle_enabled BOOLEAN NOT NULL DEFAULT 1,
    throttle_reserve INTEGER NOT NULL DEFAULT 20,
    pause_when_throttled BOOLEAN NOT NULL DEFAULT 0,
    learned_reset_time_utc TEXT,
    last_observed_remaining INTEGER,
    last_reset_detected_at TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

SCHEDULE_SCHEMA = """
CREATE TABLE IF NOT EXISTS local_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id INTEGER NOT NULL,
    schedule_type TEXT NOT NULL DEFAULT 'home',
    day_of_week INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    target_temperature REAL NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_schedules_zone ON local_schedules(zone_id, day_of_week, start_time);
CREATE INDEX IF NOT EXISTS idx_schedules_zone_type ON local_schedules(zone_id, schedule_type, day_of_week, start_time);

CREATE TABLE IF NOT EXISTS zone_schedule_config (
    zone_id INTEGER PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT 0,
    away_schedule_enabled BOOLEAN NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'local',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS schedule_profiles (
    profile_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT,
    blocks_json TEXT NOT NULL DEFAULT '{}',
    is_active BOOLEAN NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""

SKILLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS skills_config (
    skill_id TEXT PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS zone_skills_config (
    zone_id INTEGER NOT NULL,
    skill_id TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (zone_id, skill_id),
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS zone_thermal_profiles (
    zone_id INTEGER PRIMARY KEY,
    heating_rate_c_per_hour REAL NOT NULL DEFAULT 1.5,
    sample_count INTEGER NOT NULL DEFAULT 0,
    last_learned_rate REAL,
    cooling_rate_c_per_hour REAL NOT NULL DEFAULT 0.5,
    cooling_sample_count INTEGER NOT NULL DEFAULT 0,
    max_preheat_minutes INTEGER NOT NULL DEFAULT 120,
    adaptive_enabled BOOLEAN NOT NULL DEFAULT 1,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS zone_valve_exercise (
    zone_id INTEGER PRIMARY KEY,
    last_active_heating_at TIMESTAMP,
    last_exercised_at TIMESTAMP,
    exercise_count INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS zone_manual_overrides (
    zone_id INTEGER PRIMARY KEY,
    override_type TEXT NOT NULL DEFAULT 'boost',
    target_temperature REAL NOT NULL,
    heating_mode INTEGER NOT NULL DEFAULT 1,
    expires_at TIMESTAMP,
    block_key_at_start TEXT,
    presence_aware BOOLEAN NOT NULL DEFAULT 1,
    presence_state_at_start TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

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
    last_external_temp REAL,
    last_external_temp_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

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
);

CREATE TABLE IF NOT EXISTS zone_hygrothermal_state (
    zone_id INTEGER PRIMARY KEY,
    vtt_index REAL NOT NULL DEFAULT 0.0,
    vtt_dry_hours REAL NOT NULL DEFAULT 0.0,
    last_rh_surf REAL,
    last_wall_temp REAL,
    last_updated_ts REAL,
    operative_comp_enabled BOOLEAN NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS energy_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    unit_price REAL NOT NULL DEFAULT 1.5,
    currency TEXT NOT NULL DEFAULT 'DKK',
    energy_unit TEXT NOT NULL DEFAULT 'kWh',
    kwh_per_m3 REAL NOT NULL DEFAULT 10.5,
    calibration_factor REAL NOT NULL DEFAULT 1.0,
    boiler_efficiency REAL NOT NULL DEFAULT 0.90,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS energy_meter_readings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reading_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    meter_value REAL NOT NULL,
    energy_unit TEXT NOT NULL DEFAULT 'kWh',
    estimated_kwh_cumulative REAL NOT NULL DEFAULT 0.0,
    applied_factor REAL
);

CREATE TABLE IF NOT EXISTS zone_ventilation_state (
    zone_id INTEGER PRIMARY KEY,
    last_aired_at TIMESTAMP,
    last_aired_duration_minutes INTEGER NOT NULL DEFAULT 0,
    aired_count_today INTEGER NOT NULL DEFAULT 0,
    aired_count_date TEXT,
    min_airing_minutes INTEGER NOT NULL DEFAULT 3,
    remind_after_hours INTEGER NOT NULL DEFAULT 24,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS zone_temperature_limits (
    zone_id INTEGER PRIMARY KEY,
    min_temp REAL,
    max_temp REAL,
    child_lock BOOLEAN NOT NULL DEFAULT 0,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (zone_id) REFERENCES zones(zone_id) ON DELETE CASCADE
);
"""


def ensure_schema_and_migrate(db_path: str):
    """Ensure all schemas exist and run DB migrations using PRAGMA user_version.

    Creates core schemas (DB_SCHEMA, HOMEKIT_SCHEMA, CLOUD_SCHEMA) and applies
    incremental migrations. Currently migration to user_version 2 adds a stable
    uuid column to the `zones` table and populates it with generated UUIDs.
    """
    import sqlite3
    import uuid as _uuid
    # Supported schema version for this codebase. If the database reports a
    # higher user_version we should refuse to start to avoid silent data loss
    # or incompatible assumptions.
    SUPPORTED_SCHEMA_VERSION = 13

    # Open connection and check current schema version before applying changes
    conn = sqlite3.connect(db_path)
    try:
        cur_v = conn.execute("PRAGMA user_version").fetchone()
        current_user_version = cur_v[0] if cur_v else 0
        if current_user_version > SUPPORTED_SCHEMA_VERSION:
            raise RuntimeError(f"Database schema version ({current_user_version}) is newer than supported ({SUPPORTED_SCHEMA_VERSION})")
    except Exception:
        # If the user cannot even query PRAGMA user_version we will surface
        # the error via the normal exception flow below when attempting to
        # apply schemas/migrations.
        pass

    def _apply_script_tolerant(conn, script: str):
        # Execute script statement-by-statement and ignore statements that fail
        # due to schema differences (e.g., index creation referencing missing columns).
        for stmt in [s.strip() for s in script.split(';') if s.strip()]:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                # Tolerate missing columns/indexes on older DBs; we'll re-attempt later.
                continue

    # Try applying base schemas tolerant to older DBs; re-run after migrations
    _apply_script_tolerant(conn, DB_SCHEMA)
    _apply_script_tolerant(conn, HOMEKIT_SCHEMA)
    _apply_script_tolerant(conn, CLOUD_SCHEMA)
    _apply_script_tolerant(conn, SCHEDULE_SCHEMA)

    cursor = conn.execute("PRAGMA user_version")
    row = cursor.fetchone()
    current_version = row[0] if row else 0

    # Migration to version 2: add uuid column to zones and populate stable uuids
    if current_version < 2:
        try:
            # Use explicit transaction to ensure atomic migration
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("ALTER TABLE zones ADD COLUMN uuid TEXT")
            except Exception:
                # Column may already exist depending on prior runs
                pass

            # Populate uuid for existing rows where null
            cur = conn.execute("SELECT zone_id, uuid FROM zones")
            for zone_id, existing in cur.fetchall():
                if not existing:
                    new_uuid = str(_uuid.uuid4())
                    conn.execute("UPDATE zones SET uuid = ? WHERE zone_id = ?", (new_uuid, zone_id))

            conn.execute("PRAGMA user_version = 2")
            current_version = 2
            conn.commit()
        except Exception:
            # Rollback any partial changes on error
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 3: add window detection columns to zones for new window detection features;
    # these can be added without data backfill so we can just add and move on
    if current_version < 3:
        try:
            # Use explicit transaction to ensure atomic migration
            conn.execute("BEGIN IMMEDIATE")
            try:
                # SQLite throws "duplicate column name" if it already exists, so we can just attempt to add and ignore if it fails
                conn.execute("ALTER TABLE 'device_state_history' ADD COLUMN 'window' INTEGER NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE 'device_state_history' ADD COLUMN 'window_lastupdate' TIMESTAMP")
                conn.execute("ALTER TABLE 'zones' ADD COLUMN 'window_open_time' INTEGER NOT NULL DEFAULT 30")
                conn.execute("ALTER TABLE 'zones' ADD COLUMN 'window_rest_time' INTEGER NOT NULL DEFAULT 15")
            except Exception:
                # Column may already exist depending on prior runs
                pass

            conn.execute("PRAGMA user_version = 3")
            current_version = 3
            conn.commit()
        except Exception:
            # Rollback any partial changes on error
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 4: local schedule engine tables
    if current_version < 4:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply_script_tolerant(conn, SCHEDULE_SCHEMA)
            conn.execute("PRAGMA user_version = 4")
            current_version = 4
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 5: skills configuration tables
    if current_version < 5:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            conn.execute("PRAGMA user_version = 5")
            current_version = 5
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 6: adaptive early start thermal learning profiles
    if current_version < 6:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            conn.execute("PRAGMA user_version = 6")
            current_version = 6
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 7: valve exercise / summer flush tracking
    if current_version < 7:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            conn.execute("PRAGMA user_version = 7")
            current_version = 7
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 8: cloud valve opening percentage columns on zones
    if current_version < 8:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in (
                "ALTER TABLE zones ADD COLUMN cloud_valve_position INTEGER",
                "ALTER TABLE zones ADD COLUMN cloud_valve_updated_at TIMESTAMP",
            ):
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
            conn.execute("PRAGMA user_version = 8")
            current_version = 8
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 9: schedule_profiles table + cloud auto-throttle & reset learning columns
    if current_version < 9:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply_script_tolerant(conn, SCHEDULE_SCHEMA)
            for stmt in (
                "ALTER TABLE tado_cloud_settings ADD COLUMN auto_throttle_enabled BOOLEAN NOT NULL DEFAULT 1",
                "ALTER TABLE tado_cloud_settings ADD COLUMN throttle_reserve INTEGER NOT NULL DEFAULT 20",
                "ALTER TABLE tado_cloud_settings ADD COLUMN pause_when_throttled BOOLEAN NOT NULL DEFAULT 0",
                "ALTER TABLE tado_cloud_settings ADD COLUMN learned_reset_time_utc TEXT",
                "ALTER TABLE tado_cloud_settings ADD COLUMN last_observed_remaining INTEGER",
                "ALTER TABLE tado_cloud_settings ADD COLUMN last_reset_detected_at TEXT",
            ):
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
            conn.execute("PRAGMA user_version = 9")
            current_version = 9
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 10: presence-aware overrides + opt-in external sensors table
    if current_version < 10:
        try:
            conn.execute("BEGIN IMMEDIATE")
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            for stmt in (
                "ALTER TABLE zone_manual_overrides ADD COLUMN presence_aware BOOLEAN NOT NULL DEFAULT 1",
                "ALTER TABLE zone_manual_overrides ADD COLUMN presence_state_at_start TEXT",
            ):
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
            conn.execute("PRAGMA user_version = 10")
            current_version = 10
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 11: Tier 1 features (away schedules, zone presence/guest, cooling rate, valve target mode, insight history)
    if current_version < 11:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in (
                "ALTER TABLE zones ADD COLUMN presence_mode TEXT NOT NULL DEFAULT 'follow_home'",
                "ALTER TABLE zones ADD COLUMN presence_updated_at TIMESTAMP",
                "ALTER TABLE zones ADD COLUMN guest_exempt BOOLEAN NOT NULL DEFAULT 0",
                "ALTER TABLE zones ADD COLUMN unoccupied_temp REAL",
                "ALTER TABLE local_schedules ADD COLUMN schedule_type TEXT NOT NULL DEFAULT 'home'",
                "ALTER TABLE zone_schedule_config ADD COLUMN away_schedule_enabled BOOLEAN NOT NULL DEFAULT 0",
                "ALTER TABLE zone_thermal_profiles ADD COLUMN cooling_rate_c_per_hour REAL NOT NULL DEFAULT 0.5",
                "ALTER TABLE zone_thermal_profiles ADD COLUMN cooling_sample_count INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE zone_external_sensors ADD COLUMN valve_control_mode TEXT NOT NULL DEFAULT 'offset'",
                "ALTER TABLE zone_external_sensors ADD COLUMN valve_target_c REAL",
            ):
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
            _apply_script_tolerant(conn, SCHEDULE_SCHEMA)
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            conn.execute("PRAGMA user_version = 11")
            current_version = 11
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 12: Tier 2 (VTT Mould/Operative Temp, Energy Estimation, Ventilation Tracker)
    if current_version < 12:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in (
                "ALTER TABLE zones ADD COLUMN radiator_watts INTEGER NOT NULL DEFAULT 1000",
            ):
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            conn.execute("PRAGMA user_version = 12")
            current_version = 12
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    # Migration to version 13: External sensor last temperature tracking
    if current_version < 13:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for stmt in (
                "ALTER TABLE zone_external_sensors ADD COLUMN last_external_temp REAL",
                "ALTER TABLE zone_external_sensors ADD COLUMN last_external_temp_at TIMESTAMP",
            ):
                try:
                    conn.execute(stmt)
                except Exception:
                    pass
            _apply_script_tolerant(conn, SKILLS_SCHEMA)
            conn.execute("PRAGMA user_version = 13")
            current_version = 13
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    conn.close()

    # Ensure all schema scripts applied now that migrations are done
    conn = sqlite3.connect(db_path)
    _apply_script_tolerant(conn, DB_SCHEMA)
    _apply_script_tolerant(conn, HOMEKIT_SCHEMA)
    _apply_script_tolerant(conn, CLOUD_SCHEMA)
    _apply_script_tolerant(conn, SCHEDULE_SCHEMA)
    _apply_script_tolerant(conn, SKILLS_SCHEMA)
    conn.commit()
    conn.close()
