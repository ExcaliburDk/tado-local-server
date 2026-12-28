import sqlite3

from tado_local.database import ensure_schema_and_migrate


def create_old_db(path: str):
    conn = sqlite3.connect(path)
    # Create minimal zones table without uuid
    conn.execute("""
    CREATE TABLE IF NOT EXISTS zones (
        zone_id INTEGER PRIMARY KEY AUTOINCREMENT,
        tado_zone_id INTEGER,
        tado_home_id INTEGER,
        name TEXT NOT NULL
    )
    """)
    # Insert sample rows
    conn.execute("INSERT INTO zones (tado_zone_id, tado_home_id, name) VALUES (?,?,?)", (101, 1, 'Living'))
    conn.execute("INSERT INTO zones (tado_zone_id, tado_home_id, name) VALUES (?,?,?)", (102, 1, 'Bedroom'))
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


def test_migration_adds_uuid_and_sets_user_version(tmp_path):
    db_file = str(tmp_path / "test_migrate.db")
    create_old_db(db_file)

    # Run migrator
    ensure_schema_and_migrate(db_file)

    conn = sqlite3.connect(db_file)
    cur = conn.execute("PRAGMA user_version")
    ver = cur.fetchone()[0]
    assert ver == 13

    # Check uuid and cloud_valve_position columns exist and populated
    cur = conn.execute("PRAGMA table_info(zones)")
    cols = [r[1] for r in cur.fetchall()]
    assert 'uuid' in cols
    assert 'cloud_valve_position' in cols
    assert 'cloud_valve_updated_at' in cols
    assert 'presence_mode' in cols
    assert 'guest_exempt' in cols
    assert 'radiator_watts' in cols

    cur = conn.execute("SELECT zone_id, uuid FROM zones ORDER BY zone_id")
    rows = cur.fetchall()
    assert len(rows) == 2
    for zone_id, uuid_val in rows:
        assert uuid_val is not None and len(uuid_val) > 0

    # Check local_schedules, schedule_profiles, zone_schedule_config, and skills tables exist
    cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    tables = [r[0] for r in cur.fetchall()]
    assert 'local_schedules' in tables
    assert 'zone_schedule_config' in tables
    assert 'schedule_profiles' in tables
    assert 'skills_config' in tables
    assert 'zone_skills_config' in tables
    assert 'zone_thermal_profiles' in tables
    assert 'zone_valve_exercise' in tables
    assert 'zone_external_sensors' in tables
    assert 'insight_history' in tables
    assert 'zone_hygrothermal_state' in tables
    assert 'energy_settings' in tables
    assert 'energy_meter_readings' in tables
    assert 'zone_ventilation_state' in tables

    cur = conn.execute("PRAGMA table_info(zone_manual_overrides)")
    ov_cols = [r[1] for r in cur.fetchall()]
    assert 'presence_aware' in ov_cols
    assert 'presence_state_at_start' in ov_cols

    cur = conn.execute("PRAGMA table_info(tado_cloud_settings)")
    cloud_cols = [r[1] for r in cur.fetchall()]
    assert 'auto_throttle_enabled' in cloud_cols
    assert 'learned_reset_time_utc' in cloud_cols

    cur = conn.execute("PRAGMA table_info(zone_external_sensors)")
    ext_cols = [r[1] for r in cur.fetchall()]
    assert 'last_external_temp' in ext_cols
    assert 'last_external_temp_at' in ext_cols

    conn.close()
