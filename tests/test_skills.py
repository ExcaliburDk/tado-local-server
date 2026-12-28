"""Unit tests for Tado Local Skills Engine."""

import pytest
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from tado_local.database import ensure_schema_and_migrate
from tado_local.skills import (
    SkillsManager,
    SKILL_OPEN_WINDOW,
    SKILL_AWAY_MODE,
    SKILL_EARLY_START,
    SKILL_AIR_COMFORT,
    SKILL_CARE_PROTECT,
    SKILL_VALVE_EXERCISE,
)


@pytest.fixture
def skills_db(tmp_path):
    db_file = str(tmp_path / "test_skills.db")
    ensure_schema_and_migrate(db_file)
    return db_file


@pytest.fixture
def mock_api(skills_db):
    api = AsyncMock()
    api.db_path = skills_db
    api.set_zone_temperature = AsyncMock(return_value=True)
    api.broadcast_event = AsyncMock()
    api.scheduler = None

    # Mock state manager
    state_mgr = MagicMock()
    state_mgr.zone_cache = {
        1: {"zone_id": 1, "name": "Living Room", "leader_device_id": 10},
        2: {"zone_id": 2, "name": "Bedroom", "leader_device_id": 20},
    }
    state_mgr.get_current_state = MagicMock(return_value={
        "target_temperature": 21.0,
        "current_temperature": 19.5,
        "target_heating_cooling_state": 1,
        "current_heating_cooling_state": 0,
        "humidity": 55.0,
        "window": 0,
    })
    state_mgr.get_all_devices = MagicMock(return_value=[
        {"device_id": 10, "name": "Living Thermostat", "zone_name": "Living Room"},
        {"device_id": 20, "name": "Bed Thermostat", "zone_name": "Bedroom"},
    ])
    state_mgr.update_device_window_status = MagicMock()

    api.state_manager = state_mgr
    return api


class TestSkillsManager:
    """Test suite for SkillsManager operations."""

    def test_default_skills_seeded(self, skills_db):
        mgr = SkillsManager(skills_db)
        skills = mgr.get_skills()

        assert SKILL_OPEN_WINDOW in skills
        assert SKILL_AWAY_MODE in skills
        assert SKILL_EARLY_START in skills
        assert SKILL_AIR_COMFORT in skills
        assert SKILL_CARE_PROTECT in skills

        # Check default enabled
        assert skills[SKILL_OPEN_WINDOW]["enabled"] is True
        assert skills[SKILL_AWAY_MODE]["enabled"] is True

    def test_set_skill_enabled(self, skills_db):
        mgr = SkillsManager(skills_db)
        res = mgr.set_skill_enabled(SKILL_OPEN_WINDOW, False)
        assert res["enabled"] is False
        assert mgr.is_skill_enabled(SKILL_OPEN_WINDOW) is False

        res = mgr.set_skill_enabled(SKILL_OPEN_WINDOW, True)
        assert res["enabled"] is True
        assert mgr.is_skill_enabled(SKILL_OPEN_WINDOW) is True

    def test_update_skill_config(self, skills_db):
        mgr = SkillsManager(skills_db)
        res = mgr.update_skill_config(SKILL_AWAY_MODE, {"away_temp": 14.5})
        assert res["config"]["away_temp"] == 14.5

    @pytest.mark.asyncio
    async def test_away_mode_toggle(self, skills_db, mock_api):
        mgr = SkillsManager(skills_db, api=mock_api)

        # Activate away mode
        status = await mgr.set_away_mode(True, away_temp=15.0)
        assert status["is_away"] is True
        assert status["away_temp"] == 15.0
        assert mock_api.set_zone_temperature.call_count == 2
        mock_api.set_zone_temperature.assert_any_call(1, 15.0, heating_enabled=True)
        mock_api.set_zone_temperature.assert_any_call(2, 15.0, heating_enabled=True)

        # Deactivate away mode
        status = await mgr.set_away_mode(False)
        assert status["is_away"] is False

    @pytest.mark.asyncio
    async def test_open_window_trigger_and_restore(self, skills_db, mock_api):
        mgr = SkillsManager(skills_db, api=mock_api)
        device_info = {"zone_id": 1, "zone_name": "Living Room", "window_open_time": 15}

        # Trigger open window
        await mgr.trigger_open_window(zone_id=1, device_id=10, device_info=device_info)
        assert 1 in mgr.window_saved_states
        mock_api.set_zone_temperature.assert_called_with(1, 5.0, heating_enabled=False)
        mock_api.state_manager.update_device_window_status.assert_called_with(10, 1)

        # Active windows status
        active = mgr.get_open_window_status()
        assert 1 in active
        assert active[1]["duration_minutes"] == 15

        # Restore open window
        await mgr.restore_open_window(zone_id=1)
        assert 1 not in mgr.window_saved_states
        mock_api.state_manager.update_device_window_status.assert_called_with(10, 2)

    def test_early_start_calculation(self, skills_db):
        mgr = SkillsManager(skills_db)

        # Deficit is 2.0°C (21 - 19), 20 min until block <= 30 min lookahead -> Should preheat
        preheat = mgr.check_early_start(zone_id=1, current_temp=19.0, next_block_temp=21.0, minutes_until_block=20)
        assert preheat == 21.0

        # Minutes until block (45) > lookahead (30) -> Should NOT preheat yet
        preheat_far = mgr.check_early_start(zone_id=1, current_temp=19.0, next_block_temp=21.0, minutes_until_block=45)
        assert preheat_far is None

        # Deficit < 0.5°C -> Should NOT preheat
        preheat_small = mgr.check_early_start(zone_id=1, current_temp=20.8, next_block_temp=21.0, minutes_until_block=15)
        assert preheat_small is None

    def test_air_comfort_and_mold_risk(self, skills_db):
        mgr = SkillsManager(skills_db)

        # High humidity test
        res_high = mgr.evaluate_zone_air_comfort(temp=20.0, humidity=75.0)
        assert res_high["mold_risk"] == "high"
        assert res_high["recommendation"] == "ventilate"
        assert res_high["dew_point"] is not None

        # Normal humidity test
        res_norm = mgr.evaluate_zone_air_comfort(temp=21.0, humidity=48.0)
        assert res_norm["mold_risk"] == "low"
        assert res_norm["recommendation"] == "optimal"

        # Dry air test
        res_dry = mgr.evaluate_zone_air_comfort(temp=22.0, humidity=25.0)
        assert res_dry["recommendation"] == "too_dry"

        # Custom mold_risk_humidity threshold respected
        mgr.update_skill_config(SKILL_AIR_COMFORT, {"mold_risk_humidity": 75.0})
        res_custom = mgr.evaluate_zone_air_comfort(temp=21.0, humidity=73.0)
        assert res_custom is not None
        assert res_custom["mold_risk"] == "moderate"

        # Disabled skill suppresses air comfort evaluation
        mgr.set_skill_enabled(SKILL_AIR_COMFORT, False)
        assert mgr.evaluate_zone_air_comfort(temp=20.0, humidity=80.0) is None

    def test_care_and_protect_diagnostics(self, skills_db, mock_api):
        mgr = SkillsManager(skills_db, api=mock_api)

        # Normal condition
        diag = mgr.get_diagnostics()
        assert diag["status"] == "ok"
        assert len(diag["anomalies"]) == 0

        # Inject low battery device
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "battery_state": "LOW",
            "battery_level": 10,
        })
        diag_warn = mgr.get_diagnostics()
        assert diag_warn["status"] == "warning"
        assert len(diag_warn["anomalies"]) >= 1

        # Disabled skill suppresses diagnostics and stall tracking
        mgr.check_heating_stall(1, cur_heating=1, current_temp=19.0)
        assert 1 in mgr.heating_start_times
        mgr.set_skill_enabled(SKILL_CARE_PROTECT, False)
        mgr.check_heating_stall(1, cur_heating=1, current_temp=19.0)
        assert 1 not in mgr.heating_start_times
        diag_off = mgr.get_diagnostics()
        assert diag_off["status"] == "disabled"
        assert diag_off["anomalies"] == []

        # Re-enabled skill honors custom low_battery_threshold
        mgr.set_skill_enabled(SKILL_CARE_PROTECT, True)
        mgr.update_skill_config(SKILL_CARE_PROTECT, {"low_battery_threshold": 25})
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "battery_state": "NORMAL",
            "battery_level": 20,
        })
        diag_custom = mgr.get_diagnostics()
        assert diag_custom["status"] == "warning"
        assert len(diag_custom["low_batteries"]) >= 1

    def test_adaptive_thermal_learning_realtime(self, skills_db):
        mgr = SkillsManager(skills_db)

        # Insert zone row for foreign key satisfaction
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name) VALUES (1, 'Living Room')")
        conn.commit()
        conn.close()

        # Session 1: heats 18.0 -> 21.0 in 60 minutes -> 3.0 °C/h
        t0 = 1000000.0
        mgr.record_thermal_sample(1, cur_heating=1, current_temp=18.0, target_temp=21.0, now=t0)
        mgr.record_thermal_sample(1, cur_heating=1, current_temp=19.5, target_temp=21.0, now=t0 + 1800)
        res = mgr.record_thermal_sample(1, cur_heating=1, current_temp=21.0, target_temp=21.0, now=t0 + 3600)
        assert res == 3.0

        prof = mgr.get_zone_thermal_profile(1)
        assert prof["sample_count"] == 1
        assert prof["heating_rate_c_per_hour"] == 3.0

        # Session 2: heats 19.0 -> 20.0 in 30 minutes (2.0 °C/h), then heating stops
        t1 = t0 + 7200
        mgr.record_thermal_sample(1, cur_heating=1, current_temp=19.0, target_temp=21.0, now=t1)
        mgr.record_thermal_sample(1, cur_heating=1, current_temp=20.0, target_temp=21.0, now=t1 + 1800)
        res2 = mgr.record_thermal_sample(1, cur_heating=0, current_temp=20.0, target_temp=21.0, now=t1 + 1860)
        assert res2 == 2.0

        prof2 = mgr.get_zone_thermal_profile(1)
        assert prof2["sample_count"] == 2
        # EMA with alpha=0.4 when sample_count < 3: 0.6*3.0 + 0.4*2.0 = 2.6
        assert prof2["heating_rate_c_per_hour"] == 2.6

        # Adaptive preheat check: deficit 2.5°C / 2.6°C/h * 60 + 5 buffer = 63 min
        assert mgr.check_early_start(1, current_temp=18.5, next_block_temp=21.0, minutes_until_block=60) == 21.0
        assert mgr.check_early_start(1, current_temp=18.5, next_block_temp=21.0, minutes_until_block=75) is None

    def test_adaptive_learning_ignores_open_window(self, skills_db):
        mgr = SkillsManager(skills_db)
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name) VALUES (1, 'Living Room')")
        conn.commit()
        conn.close()

        t0 = 1000000.0
        mgr.record_thermal_sample(1, cur_heating=1, current_temp=18.0, target_temp=21.0, now=t0)
        mgr.window_saved_states[1] = {"target_temperature": 21.0}
        mgr.record_thermal_sample(1, cur_heating=1, current_temp=19.0, target_temp=21.0, now=t0 + 1800)
        assert 1 not in mgr.thermal_sessions
        assert mgr.get_zone_thermal_profile(1)["sample_count"] == 0

    def test_learn_from_history_and_reset(self, skills_db):
        mgr = SkillsManager(skills_db)
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (1, 'Kitchen', 10)")
        conn.execute(
            "INSERT INTO devices (device_id, serial_number, aid, zone_id, device_type, name) VALUES (10, 'SN1', 1, 1, 'VA02', 'Kitchen TRV')"
        )
        # Simulate 1.0°C rise in 30 minutes (2.0 °C/h)
        conn.execute(
            "INSERT INTO device_state_history (device_id, timestamp_bucket, current_temperature, target_temperature, current_heating_cooling_state, window) VALUES (10, '20261125060000', 19.0, 20.0, 1, 0)"
        )
        conn.execute(
            "INSERT INTO device_state_history (device_id, timestamp_bucket, current_temperature, target_temperature, current_heating_cooling_state, window) VALUES (10, '20261125061500', 19.5, 20.0, 1, 0)"
        )
        conn.execute(
            "INSERT INTO device_state_history (device_id, timestamp_bucket, current_temperature, target_temperature, current_heating_cooling_state, window) VALUES (10, '20261125063000', 20.0, 20.0, 1, 0)"
        )
        conn.commit()
        conn.close()

        learned = mgr.learn_from_history(zone_id=1, days=None)
        assert learned == 1
        prof = mgr.get_zone_thermal_profile(1)
        assert prof["sample_count"] == 1
        assert prof["heating_rate_c_per_hour"] == 2.0

        # Switch to fixed mode disables adaptive preheat lookahead
        mgr.update_zone_thermal_config(1, adaptive_enabled=False, max_preheat_minutes=90)
        assert mgr.check_early_start(1, current_temp=18.0, next_block_temp=20.0, minutes_until_block=45) is None

        # Reset clears samples
        reset_prof = mgr.reset_zone_thermal_profile(1)
        assert reset_prof["sample_count"] == 0
        assert reset_prof["heating_rate_c_per_hour"] == 1.5

    @pytest.mark.asyncio
    async def test_valve_exercise_inactivity_and_flush(self, skills_db, mock_api):
        import datetime
        mgr = SkillsManager(skills_db, api=mock_api)
        skills = mgr.get_skills()
        assert SKILL_VALVE_EXERCISE in skills

        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, zone_type, leader_device_id) VALUES (1, 'Living Room', 'HEATING', 10)")
        conn.execute("INSERT INTO zones (zone_id, name, zone_type, leader_device_id) VALUES (2, 'Bedroom', 'HEATING', 20)")
        conn.commit()
        conn.close()

        # Simulate zone 1 heated 20 days ago, zone 2 heated yesterday
        now_dt = datetime.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        old_ts = (now_dt - datetime.timedelta(days=20)).timestamp()
        recent_ts = (now_dt - datetime.timedelta(days=1)).timestamp()
        mgr.record_valve_activity(1, timestamp=old_ts)
        mgr.record_valve_activity(2, timestamp=recent_ts)

        st1 = mgr.get_zone_valve_status(1, now=now_dt)
        st2 = mgr.get_zone_valve_status(2, now=now_dt)
        assert st1["days_inactive"] == 20
        assert st1["needs_exercise"] is True
        assert st2["days_inactive"] == 1
        assert st2["needs_exercise"] is False

        # Wrong hour does not trigger scheduled flush
        wrong_hour_dt = now_dt.replace(hour=10)
        assert await mgr.check_and_run_valve_exercise(now=wrong_hour_dt) == []

        # Set state saved values (OFF mode, 18°C) and exercise zone 1 manually
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "target_temperature": 18.0,
            "target_heating_cooling_state": 0,
        })
        mock_api.scheduler = None

        res = await mgr.exercise_zone(1, duration_minutes=5, exercise_temp=28.0, trigger="manual", wait=False)
        assert res["status"] == "started"
        assert 1 in mgr.valve_exercise_active
        mock_api.set_zone_temperature.assert_called_with(1, 28.0, heating_enabled=True)

        # Complete/restore valve exercise
        await mgr.restore_valve_exercise(1, completed=True)
        assert 1 not in mgr.valve_exercise_active
        mock_api.set_zone_temperature.assert_called_with(1, 18.0, heating_enabled=False)

        after = mgr.get_zone_valve_status(1, now=now_dt)
        assert after["exercise_count"] == 1
        assert after["needs_exercise"] is False

    def test_estimate_valve_position(self):
        from tado_local.state import DeviceStateManager

        # Closed / not heating
        assert DeviceStateManager.estimate_valve_position(0, 20.0, 21.0) == 0
        # Flushing forces 100%
        assert DeviceStateManager.estimate_valve_position(0, 22.0, 20.0, is_flushing=True) == 100
        # Real HomeKit valve_position overrides estimate
        assert DeviceStateManager.estimate_valve_position(1, 20.0, 21.0, real_valve_position=42) == 42
        # Maintaining at target while heating active -> 20%
        assert DeviceStateManager.estimate_valve_position(1, 21.0, 21.0) == 20
        # 1.0°C deficit -> 60%
        assert DeviceStateManager.estimate_valve_position(1, 20.0, 21.0) == 60
        # >= 2.0°C deficit -> 100%
        assert DeviceStateManager.estimate_valve_position(1, 18.5, 21.0) == 100

    @pytest.mark.asyncio
    async def test_scheduler_early_start_does_not_oscillate(self, skills_db, mock_api):
        """Regression test: Early Start must not revert to prior block on subsequent ticks."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mgr = SkillsManager(skills_db, api=mock_api)
        mock_api.skills_manager = mgr

        scheduler = LocalScheduler(mock_api, skills_db)
        scheduler.save_zone_schedule(
            zone_id=1,
            blocks=[
                {"day_of_week": -1, "start_time": "05:00", "target_temperature": 19.0},
                {"day_of_week": -1, "start_time": "07:00", "target_temperature": 21.0},
            ],
            enabled=True,
        )

        # Simulate 06:35 with room at 19.5°C (within 30m default lookahead, deficit 1.5°C)
        t1 = datetime.datetime(2026, 12, 26, 6, 35, 0)
        res1 = await scheduler.evaluate_zone(1, now=t1)
        assert res1 == 21.0
        mock_api.set_zone_temperature.assert_awaited_once_with(1, 21.0)

        # Next 25s tick: must NOT revert to 19.0°C
        mock_api.set_zone_temperature.reset_mock()
        t2 = datetime.datetime(2026, 12, 26, 6, 35, 25)
        res2 = await scheduler.evaluate_zone(1, now=t2)
        assert res2 is None
        mock_api.set_zone_temperature.assert_not_awaited()

        # Even if radiator warmth temporarily reduces deficit below min_temp_deficit (20.7°C),
        # keep Early Start latched until 07:00 block starts
        mock_api.state_manager.get_current_state = MagicMock(return_value={"current_temperature": 20.7})
        t3 = datetime.datetime(2026, 12, 26, 6, 40, 0)
        res3 = await scheduler.evaluate_zone(1, now=t3)
        assert res3 is None
        mock_api.set_zone_temperature.assert_not_awaited()

        # At 07:00 block start, transition cleanly to the 07:00 active block
        t4 = datetime.datetime(2026, 12, 26, 7, 0, 0)
        res4 = await scheduler.evaluate_zone(1, now=t4)
        assert res4 == 21.0
        mock_api.set_zone_temperature.assert_awaited_once_with(1, 21.0)

    @pytest.mark.asyncio
    async def test_manual_boost_and_expiry_restores_schedule(self, skills_db, mock_api):
        """Timed boost override prevents scheduler overwrites until expiry, then restores schedule."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mock_api.skills_manager = None
        scheduler = LocalScheduler(mock_api, skills_db)
        scheduler.save_zone_schedule(
            zone_id=1,
            blocks=[
                {"day_of_week": -1, "start_time": "07:00", "target_temperature": 18.0},
                {"day_of_week": -1, "start_time": "15:00", "target_temperature": 21.0},
            ],
            enabled=True,
        )

        t_start = datetime.datetime(2026, 12, 26, 10, 0, 0)
        # Apply schedule initially (18.0°C)
        assert await scheduler.evaluate_zone(1, now=t_start) == 18.0

        # Start 30m Boost to 25.0°C
        ov = scheduler.set_manual_override(1, target_temperature=25.0, duration_minutes=30, override_type="boost", now=t_start)
        assert ov["active"] is True
        assert ov["remaining_seconds"] == 1800

        # During boost (10:15), scheduler must not overwrite boost
        mock_api.set_zone_temperature.reset_mock()
        assert await scheduler.evaluate_zone(1, now=t_start + datetime.timedelta(minutes=15)) is None
        mock_api.set_zone_temperature.assert_not_awaited()

        # After expiry (10:31), override clears and restores 18.0°C schedule block
        res_after = await scheduler.evaluate_zone(1, now=t_start + datetime.timedelta(minutes=31))
        assert res_after == 18.0
        mock_api.set_zone_temperature.assert_awaited_once_with(1, 18.0)
        assert scheduler.get_manual_override(1, now=t_start + datetime.timedelta(minutes=31)) is None

    @pytest.mark.asyncio
    async def test_until_next_block_override_resumes_at_block_change(self, skills_db, mock_api):
        """Until-next-block override holds until schedule transitions to the next block."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mock_api.skills_manager = None
        scheduler = LocalScheduler(mock_api, skills_db)
        scheduler.save_zone_schedule(
            zone_id=1,
            blocks=[
                {"day_of_week": -1, "start_time": "07:00", "target_temperature": 18.0},
                {"day_of_week": -1, "start_time": "15:00", "target_temperature": 21.0},
            ],
            enabled=True,
        )

        t_morning = datetime.datetime(2026, 12, 26, 10, 0, 0)
        ov = scheduler.set_manual_override(1, target_temperature=22.5, override_type="until_next_block", now=t_morning)
        assert ov["active"] is True

        # Still inside 07:00 block at 12:00 -> stays overridden
        assert await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 26, 12, 0, 0)) is None

        # At 15:00 block transition -> override expires and 21.0°C block applies
        mock_api.set_zone_temperature.reset_mock()
        res = await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 26, 15, 0, 0))
        assert res == 21.0
        mock_api.set_zone_temperature.assert_awaited_once_with(1, 21.0)

    @pytest.mark.asyncio
    async def test_zone_temperature_limits_clamp_and_enforce(self, skills_db, mock_api):
        """Per-zone min/max temperature limits clamp API values and push back physical dials."""
        mgr = SkillsManager(skills_db, api=mock_api)
        saved = mgr.set_zone_limits(1, min_temp=16.0, max_temp=22.0, child_lock=True)
        assert saved["min_temp"] == 16.0
        assert saved["max_temp"] == 22.0
        assert saved["child_lock"] is True

        with pytest.raises(ValueError):
            mgr.set_zone_limits(1, min_temp=24.0, max_temp=20.0)

        assert mgr.clamp_temperature_for_zone(1, 25.0) == (22.0, "clamped to zone maximum (22.0°C)")
        assert mgr.clamp_temperature_for_zone(1, 14.0) == (16.0, "clamped to zone minimum (16.0°C)")
        assert mgr.clamp_temperature_for_zone(1, 20.0) == (20.0, None)

        enforced = await mgr.enforce_zone_temperature_limits(1, 25.0)
        assert enforced == 22.0
        mock_api.set_zone_temperature.assert_awaited_once_with(1, 22.0)

    def test_heating_stats_aggregation_from_history(self, skills_db, mock_api):
        """Heating stats helper aggregates today and 7d heating minutes from device_state_history."""
        import datetime
        import sqlite3

        mgr = SkillsManager(skills_db, api=mock_api)
        now = datetime.datetime(2026, 12, 26, 12, 0, 0)
        samples = [
            (datetime.datetime(2026, 12, 25, 20, 0, 0), 1),   # yesterday heated 30m -> off at 20:30
            (datetime.datetime(2026, 12, 25, 20, 30, 0), 0),
            (datetime.datetime(2026, 12, 26, 9, 0, 0), 1),    # today heated 45m -> off at 09:45
            (datetime.datetime(2026, 12, 26, 9, 45, 0), 0),
        ]
        conn = sqlite3.connect(skills_db)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS device_state_history (
                device_id INTEGER NOT NULL,
                timestamp_bucket TEXT NOT NULL,
                current_heating_cooling_state INTEGER,
                PRIMARY KEY (device_id, timestamp_bucket)
            )
            """
        )
        for dt, st in samples:
            conn.execute(
                "INSERT INTO device_state_history (device_id, timestamp_bucket, current_heating_cooling_state) VALUES (10, ?, ?)",
                (dt.strftime("%Y%m%d%H%M%S"), st),
            )
        conn.commit()
        conn.close()

        stats = mgr.get_all_heating_stats(now=now)
        assert stats[1]["today_minutes"] == 45
        assert stats[1]["last_24h_minutes"] == 75
        assert stats[1]["week_minutes"] == 75

    @pytest.mark.asyncio
    async def test_holiday_mode_setback_and_auto_return(self, skills_db, mock_api):
        """Holiday mode sets frost setback and auto-resumes schedules before return_at."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mgr = SkillsManager(skills_db, api=mock_api)
        mock_api.skills_manager = mgr
        scheduler = LocalScheduler(mock_api, skills_db)
        mock_api.scheduler = scheduler
        scheduler.save_zone_schedule(
            zone_id=1,
            blocks=[{"day_of_week": -1, "start_time": "07:00", "target_temperature": 21.0}],
            enabled=True,
        )

        ret = "2026-12-28T16:00:00"
        res = await mgr.set_holiday_mode(True, holiday_temp=14.5, return_at=ret, preheat_minutes=60)
        assert res["enabled"] is True
        assert res["holiday_temp"] == 14.5
        assert mock_api.set_zone_temperature.await_count >= 1

        # While still in holiday before resume window (14:00), scheduler stays paused
        mock_api.set_zone_temperature.reset_mock()
        assert await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 28, 14, 0, 0)) is None
        mock_api.set_zone_temperature.assert_not_awaited()

        # At 15:05 (within 60m preheat window before 16:00 return), holiday ends & schedule resumes
        applied = await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 28, 15, 5, 0))
        assert applied == 21.0
        assert mgr.get_holiday_status()["enabled"] is False

    def test_cloud_night_economy_window_and_budget(self, skills_db, mock_api):
        """Night Economy window handles overnight wrap and adjusts daily API call budget."""
        import datetime
        from tado_local.cloud import TadoCloudAPI

        cloud = TadoCloudAPI(skills_db, tado_api=mock_api)
        cloud.update_sync_settings(
            auto_sync_enabled=True,
            dynamic_interval_minutes=60,
            static_interval_hours=24,
            sync_devices_on_dynamic=False,
            night_economy_enabled=True,
            night_start="23:00",
            night_end="06:00",
            night_interval_minutes=0,
        )

        assert cloud.is_in_night_economy_window(datetime.datetime(2026, 12, 26, 23, 30)) is True
        assert cloud.is_in_night_economy_window(datetime.datetime(2026, 12, 26, 2, 15)) is True
        assert cloud.is_in_night_economy_window(datetime.datetime(2026, 12, 26, 14, 0)) is False

        budget = cloud.calculate_sync_budget()
        # 17 daytime hours at 60m interval = 17 syncs/day instead of 24
        assert budget["calculation"]["night_hours"] == 7.0
        assert budget["calculation"]["configured_syncs_per_day"] == 17.0

    @pytest.mark.asyncio
    async def test_offline_trv_recovery_reapplies_schedule(self, skills_db):
        """When an offline device starts responding again, scheduler re-applies its zone target."""
        from tado_local.api import TadoLocalAPI

        api = TadoLocalAPI(skills_db)
        api.state_manager.device_info_cache = {10: {"device_id": 10, "zone_id": 1, "name": "Living Thermostat"}}
        api.state_manager.zone_cache = {1: {"zone_id": 1, "name": "Living Room", "leader_device_id": 10}}
        api.scheduler.get_zone_schedule = MagicMock(return_value={"zone_id": 1, "enabled": True, "blocks": []})
        api.scheduler.evaluate_zone = AsyncMock(return_value=21.0)

        api.mark_device_offline(10, reason="null value", min_misses=2)
        assert 10 not in api.offline_devices
        api.mark_device_offline(10, reason="null value", min_misses=2)
        assert 10 in api.offline_devices

        await api._recover_device_if_needed(10, zone_id=1)
        assert 10 not in api.offline_devices
        api.scheduler.evaluate_zone.assert_awaited_once_with(1, force=True)

    def test_version_numbers_consistent(self):
        """Ensure __version__.py, pyproject.toml, and HA config.yaml match."""
        import re
        from pathlib import Path
        from tado_local.__version__ import __version__

        root = Path(__file__).resolve().parent.parent
        pyproject_text = (root / "pyproject.toml").read_text(encoding="utf-8")
        ha_path = root / "home-assistant" / "config.yaml"
        ha_config_text = ha_path.read_text(encoding="utf-8")

        m_py = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_text, re.MULTILINE)
        m_ha = re.search(r'^version:\s*"([^"]+)"', ha_config_text, re.MULTILINE)
        assert m_py is not None, "version missing in pyproject.toml"
        assert m_ha is not None, "version missing in home-assistant/config.yaml"
        assert __version__ == m_py.group(1) == m_ha.group(1)

    @pytest.mark.asyncio
    async def test_schedule_profiles_save_apply_delete(self, skills_db, mock_api):
        """Named schedule profiles snapshot, switch multi-zone blocks, and delete cleanly."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mock_api.skills_manager = None
        scheduler = LocalScheduler(mock_api, skills_db)
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name) VALUES (1, 'Living Room')")
        conn.execute("INSERT INTO zones (zone_id, name) VALUES (2, 'Bedroom')")
        conn.commit()
        conn.close()

        scheduler.save_zone_schedule(
            1, [{"day_of_week": -1, "start_time": "06:00", "target_temperature": 21.0}], True
        )
        scheduler.save_zone_schedule(
            2, [{"day_of_week": -1, "start_time": "06:00", "target_temperature": 18.0}], True
        )
        p1 = scheduler.save_schedule_profile("Normal Winter", description="Everyday")
        assert p1["is_active"] is True
        assert p1["zone_count"] == 2

        scheduler.save_zone_schedule(
            1, [{"day_of_week": -1, "start_time": "06:00", "target_temperature": 16.0}], False
        )
        p2 = scheduler.save_schedule_profile("Summer Standby")
        assert p2["is_active"] is True
        assert scheduler.get_active_schedule_profile()["name"] == "Summer Standby"

        applied = scheduler.apply_schedule_profile(profile_name="Normal Winter")
        assert applied["is_active"] is True
        assert set(applied["applied_zones"]) == {1, 2}
        assert scheduler.get_zone_schedule(1)["enabled"] is True
        assert scheduler.get_zone_schedule(1)["blocks"][0]["target_temperature"] == 21.0
        res = await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 27, 10, 0))
        assert res == 21.0

        assert scheduler.delete_schedule_profile(p2["profile_id"]) is True
        assert len(scheduler.list_schedule_profiles()) == 1

    def test_hydraulic_balance_report(self, skills_db, mock_api):
        """Balancing analyzer compares heating rates vs house median across rooms."""
        mock_api.state_manager.zone_cache = {
            1: {"zone_id": 1, "name": "Office", "zone_type": "HEATING", "leader_device_id": 10},
            2: {"zone_id": 2, "name": "Living Room", "zone_type": "HEATING", "leader_device_id": 20},
            3: {"zone_id": 3, "name": "Hallway", "zone_type": "HEATING", "leader_device_id": 30},
        }
        mgr = SkillsManager(skills_db, api=mock_api)
        conn = sqlite3.connect(skills_db)
        for zid, name in ((1, "Office"), (2, "Living Room"), (3, "Hallway")):
            conn.execute("INSERT INTO zones (zone_id, name) VALUES (?, ?)", (zid, name))
        conn.execute(
            "INSERT INTO zone_thermal_profiles (zone_id, heating_rate_c_per_hour, sample_count) "
            "VALUES (1, 3.0, 5), (2, 1.5, 5), (3, 0.8, 5)"
        )
        conn.commit()
        conn.close()

        report = mgr.get_hydraulic_balance_report()
        assert report["median_rate_c_per_hour"] == 1.5
        assert report["summary"]["fast_flow"] == 1
        assert report["summary"]["balanced"] == 1
        assert report["summary"]["slow_flow"] == 1
        assert report["balance_score"] is not None
        statuses = {z["name"]: z["status"] for z in report["zones"]}
        assert statuses == {
            "Office": "fast_flow",
            "Living Room": "balanced",
            "Hallway": "slow_flow",
        }

    def test_air_comfort_v2_cold_wall_and_ventilation(self, skills_db):
        """Air Comfort v2 computes AH ventilation delta and ISO 13788 cold-wall risk."""
        mgr = SkillsManager(skills_db)
        mgr.set_outdoor_weather(
            outdoor_temp=-2.0,
            outdoor_humidity=85.0,
            wall_insulation_factor=0.65,
            ventilation_ah_threshold=1.0,
        )

        # Warm damp room (20°C, 65% RH) with -2°C outside: surface is ~12.3°C -> >88% surf RH
        res = mgr.evaluate_zone_air_comfort(temp=20.0, humidity=65.0)
        assert res is not None
        assert res["indoor_ah_g_m3"] > res["outdoor_ah_g_m3"]
        assert res["ventilation_advisable"] is True
        assert res["wall_surface_temp"] is not None
        assert res["wall_condensation_risk"] is True
        assert res["mold_risk"] == "high"

    def test_cloud_auto_throttle_and_reset_learning(self, skills_db, mock_api):
        """Cloud API learns daily quota reset time and enforces reserve auto-throttle."""
        import datetime
        from tado_local.cloud import TadoCloudAPI

        cloud = TadoCloudAPI(skills_db, tado_api=mock_api)
        cloud.update_sync_settings(auto_throttle_enabled=True, throttle_reserve=20)

        t1 = datetime.datetime(2026, 12, 27, 10, 50, 0)
        cloud._update_rate_limit(
            {"ratelimit-policy": '"perday";q=100;w=86400', "ratelimit": '"perday";r=15;t=1200'},
            now_utc=t1,
        )
        assert cloud.is_quota_throttled() is True

        t2 = datetime.datetime(2026, 12, 27, 11, 10, 0)
        cloud._update_rate_limit(
            {"ratelimit-policy": '"perday";q=100;w=86400', "ratelimit": '"perday";r=99;t=86300'},
            now_utc=t2,
        )
        assert cloud.is_quota_throttled() is False
        assert cloud.learned_reset_time_utc == "11:10"
        assert cloud.last_reset_detected_at is not None
        budget = cloud.calculate_sync_budget()
        assert budget["quota"]["learned_reset_time_utc"] == "11:10"
        assert budget["quota"]["is_throttled"] is False

    @pytest.mark.asyncio
    async def test_weather_compensated_early_start_and_auto_refresh(self, skills_db):
        """Cold outdoor weather lengthens preheat lead time and Open-Meteo auto-refreshes."""
        import datetime
        from unittest.mock import patch

        mgr = SkillsManager(skills_db)
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name) VALUES (1, 'Living Room')")
        conn.execute(
            "INSERT INTO zone_thermal_profiles "
            "(zone_id, heating_rate_c_per_hour, sample_count, max_preheat_minutes) "
            "VALUES (1, 2.0, 5, 180)"
        )
        conn.commit()
        conn.close()

        # Mild weather (12°C): 2.0°C deficit / 2.0 °C/h = 60m + 5m buffer = 65m
        mgr.set_outdoor_weather(outdoor_temp=12.0, outdoor_humidity=60.0)
        mild = mgr.calculate_preheat_info(1, current_temp=19.0, next_block_temp=21.0)
        assert mild["weather_factor"] == 1.0
        assert mild["lookahead_minutes"] == 65

        # Freezing (-5°C): factor = 1 + (10 - (-5)) * 0.02 = 1.3 -> 78 + 5 = 83m
        mgr.set_outdoor_weather(outdoor_temp=-5.0, outdoor_humidity=80.0)
        cold = mgr.calculate_preheat_info(1, current_temp=19.0, next_block_temp=21.0)
        assert cold["weather_factor"] == 1.3
        assert cold["lookahead_minutes"] == 83

        # Stale Open-Meteo triggers background refresh once stale (>60m)
        mgr.set_outdoor_weather(weather_source="open_meteo", latitude=55.67, longitude=12.56)
        mgr.update_skill_config(
            SKILL_AIR_COMFORT, {"outdoor_updated_at": "2026-12-27T07:00:00"}
        )
        with patch.object(
            mgr, "fetch_open_meteo_weather", AsyncMock(return_value={"outdoor_temp": 1.0})
        ) as m_fetch:
            res = await mgr.maybe_refresh_open_meteo(
                now=datetime.datetime(2026, 12, 27, 9, 0, 0)
            )
            assert res == {"outdoor_temp": 1.0}
            m_fetch.assert_awaited_once()

    def test_overshoot_and_short_cycling_analysis(self, skills_db, mock_api):
        """Analyze 7d history for overshoot events and <15m heating short cycles."""
        import datetime

        mgr = SkillsManager(skills_db, api=mock_api)
        now = datetime.datetime.now().replace(minute=0, second=0, microsecond=0)
        conn = sqlite3.connect(skills_db)
        rows = []
        base = now - datetime.timedelta(hours=10)
        for i in range(6):
            t_on = base + datetime.timedelta(hours=i)
            t_off = t_on + datetime.timedelta(minutes=8)  # 8m < 15m -> short cycle
            start_temp = 19.5
            end_temp = 21.6 if i < 3 else 20.2  # 3 separate cycles overshoot >= 20.0 + 0.8
            rows.append((10, t_on.strftime("%Y%m%d%H%M%S"), start_temp, 20.0, 1))
            rows.append((10, t_off.strftime("%Y%m%d%H%M%S"), end_temp, 20.0, 0))
        conn.executemany(
            "INSERT INTO device_state_history "
            "(device_id, timestamp_bucket, current_temperature, "
            "target_temperature, current_heating_cooling_state) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
        conn.close()

        dyn = mgr.analyze_heating_dynamics(days=7, now=now)
        assert dyn[1]["short_cycles"] == 6
        assert dyn[1]["overshoot_events"] == 3
        assert dyn[1]["max_overshoot_c"] == 1.6

        diag = mgr.get_diagnostics()
        issues = " ".join(a["issue"] for a in diag["anomalies"])
        assert "overshoot" in issues.lower()
        assert "short-cycling" in issues.lower()

    @pytest.mark.asyncio
    async def test_presence_aware_overrides_cleared_on_away_change(self, skills_db, mock_api):
        """Presence-aware overrides are cleared automatically when toggling Home <-> Away."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mgr = SkillsManager(skills_db, api=mock_api)
        mock_api.skills_manager = mgr
        scheduler = LocalScheduler(mock_api, skills_db)
        mock_api.scheduler = scheduler

        # Set a presence-aware override while Home
        ov = scheduler.set_manual_override(
            1, target_temperature=23.5, duration_minutes=120, now=datetime.datetime(2026, 12, 27, 9, 0)
        )
        assert ov["presence_aware"] is True
        assert ov["presence_state_at_start"] == "home"

        # Switching to Away clears Home override cleanly
        await mgr.set_away_mode(True, away_temp=16.0)
        assert scheduler.get_manual_override(1, now=datetime.datetime(2026, 12, 27, 9, 5)) is None

    @pytest.mark.asyncio
    async def test_opt_in_external_window_and_temp_sensors(self, skills_db, mock_api):
        """External window & temp calibration stay inactive unless explicitly opted in."""
        mgr = SkillsManager(skills_db, api=mock_api)

        # Disabled by default
        res_win_off = await mgr.handle_external_window_event(1, is_open=True, skip_delay=True)
        assert res_win_off["handled"] is False
        assert res_win_off["reason"] == "external_window_disabled"

        res_tmp_off = await mgr.handle_external_temperature_reading(1, external_temp=18.0)
        assert res_tmp_off["handled"] is False
        assert res_tmp_off["reason"] == "external_temp_disabled"

        # Enable external window contact + open/close restores heating cleanly
        mgr.set_zone_external_config(
            1, ext_window_enabled=True, ext_window_sensor="binary_sensor.win"
        )
        res_open = await mgr.handle_external_window_event(1, is_open=True, skip_delay=True)
        assert res_open["handled"] is True
        assert 1 in mgr.window_saved_states

        # Temperature calibration pauses while window is open
        mgr.set_zone_external_config(1, ext_temp_enabled=True, temp_threshold_c=0.5)
        res_paused = await mgr.handle_external_temperature_reading(1, external_temp=18.0)
        assert res_paused["reason"] == "window_open"

        # Close window -> calibrates local offset (ext 18.0 - trv 19.5 = -1.5°C)
        res_close = await mgr.handle_external_window_event(1, is_open=False, skip_delay=True)
        assert res_close["handled"] is True
        assert 1 not in mgr.window_saved_states

        res_cal = await mgr.handle_external_temperature_reading(1, external_temp=18.0)
        assert res_cal["handled"] is True
        assert res_cal["recommended_offset"] == -1.5

    @pytest.mark.asyncio
    async def test_optimal_stop_coasting_and_cooling_rate(self, skills_db, mock_api):
        """Optimal Stop switches early to a cooler block when room cooling rate keeps comfort."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mgr = SkillsManager(skills_db, api=mock_api)
        scheduler = LocalScheduler(mock_api, skills_db)
        mock_api.scheduler = scheduler
        mock_api.skills_manager = mgr

        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (1, 'Living Room', 10)")
        conn.execute(
            "INSERT INTO zone_thermal_profiles (zone_id, cooling_rate_c_per_hour, cooling_sample_count) VALUES (1, 0.4, 3)"
        )
        conn.commit()
        conn.close()

        # Room is already at 21.0°C (target 21.0 -> 18.0 at 21:30); at 21:10 (20m left),
        # estimated drop = 0.4 * (20/60) = 0.13°C <= 0.2°C tolerance -> coast!
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "current_temperature": 21.0,
            "target_temperature": 21.0,
            "target_heating_cooling_state": 1,
            "current_heating_cooling_state": 1,
            "humidity": 50.0,
            "window": 0,
        })
        scheduler.save_zone_schedule(
            1,
            [
                {"day_of_week": -1, "start_time": "07:00", "target_temperature": 21.0},
                {"day_of_week": -1, "start_time": "21:30", "target_temperature": 18.0},
            ],
            enabled=True,
        )
        now = datetime.datetime(2026, 12, 27, 21, 10)
        res = await scheduler.evaluate_zone(1, now=now)
        assert res == 18.0
        assert 1 in mgr.optimal_stop_active
        assert mgr.optimal_stop_active[1]["minutes_saved"] == 20
        mock_api.set_zone_temperature.assert_awaited_once_with(1, 18.0)

        # Next tick inside coast window stays latched without re-sending
        mock_api.set_zone_temperature.reset_mock()
        res2 = await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 27, 21, 12))
        assert res2 is None
        mock_api.set_zone_temperature.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_smart_valve_target_mode_local_homekit(self, skills_db, mock_api):
        """Valve Target mode compensates over local HomeKit without writing TRV offset to Cloud."""
        mgr = SkillsManager(skills_db, api=mock_api)
        mgr.set_zone_external_config(
            1,
            ext_temp_enabled=True,
            ext_temp_sensor="sensor.living_room_temp",
            temp_threshold_c=0.5,
            temp_cooldown_m=0,
            valve_control_mode="valve_target",
        )
        # Desired room target 21.0, TRV reads 19.5, external room sensor reads 17.5 -> gap 3.5 -> 23.0°C
        res = await mgr.handle_external_temperature_reading(1, external_temp=17.5)
        assert res["handled"] is True
        assert res["mode"] == "valve_target"
        assert res["desired_target"] == 21.0
        assert res["valve_target"] == 23.0
        assert res["cloud_written"] is False
        mock_api.set_zone_temperature.assert_awaited_with(1, 23.0, heating_enabled=True)

    @pytest.mark.asyncio
    async def test_away_schedule_per_room_presence_and_guest_mode(self, skills_db, mock_api):
        """Separate Away schedule, per-room Occupied/Unoccupied presence, and Guest Mode interact cleanly."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mgr = SkillsManager(skills_db, api=mock_api)
        scheduler = LocalScheduler(mock_api, skills_db)
        mock_api.scheduler = scheduler
        mock_api.skills_manager = mgr

        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (1, 'Living Room', 10)")
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (2, 'Guest Bedroom', 20)")
        conn.commit()
        conn.close()

        scheduler.save_zone_schedule(1, [{"day_of_week": -1, "start_time": "07:00", "target_temperature": 21.0}], enabled=True, schedule_type="home")
        scheduler.save_zone_schedule(1, [{"day_of_week": -1, "start_time": "07:00", "target_temperature": 17.5}], schedule_type="away", away_schedule_enabled=True)
        scheduler.save_zone_schedule(2, [{"day_of_week": -1, "start_time": "07:00", "target_temperature": 20.5}], enabled=True, schedule_type="home")

        # Mark zone 2 as guest exempt and enable Guest Mode while Away
        await mgr.set_zone_presence(2, guest_exempt=True)
        await mgr.set_guest_mode(True)
        await mgr.set_away_mode(True, away_temp=15.0)

        now = datetime.datetime(2026, 12, 27, 10, 0)
        # Zone 1 follows its Away Schedule (17.5°C instead of flat 15.0°C)
        mock_api.set_zone_temperature.reset_mock()
        applied1 = await scheduler.evaluate_zone(1, force=True, now=now)
        assert applied1 == 17.5

        # Zone 2 stays on its Home Schedule (20.5°C) because Guest Mode + guest_exempt is active
        applied2 = await scheduler.evaluate_zone(2, force=True, now=now)
        assert applied2 == 20.5

        # Per-room 'unoccupied' overrides Home mode cleanly
        await mgr.set_away_mode(False)
        await mgr.set_zone_presence(1, presence_mode="unoccupied", unoccupied_temp=15.5)
        applied_unocc = await scheduler.evaluate_zone(1, force=True, now=now)
        assert applied_unocc == 15.5

    def test_actionable_insights_health_score_staleness_and_escalation(self, skills_db, mock_api):
        """Insights compute 0-100 Health Score, enforce 4h staleness guard, and escalate persistent issues."""
        import datetime

        # Force zone 1 device offline -> 4h staleness / offline guard + low battery
        mock_api.offline_devices = {10: 1000.0}
        mock_api.state_manager.get_all_devices = MagicMock(return_value=[
            {"device_id": 10, "name": "Living Thermostat", "zone_id": 1, "zone_name": "Living Room"},
        ])
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "target_temperature": 21.0,
            "current_temperature": 19.5,
            "target_heating_cooling_state": 1,
            "current_heating_cooling_state": 0,
            "humidity": 80.0,
            "battery_level": 10,
            "battery_state": "LOW",
        })

        mgr = SkillsManager(skills_db, api=mock_api)
        t0 = datetime.datetime(2026, 12, 20, 10, 0)
        res1 = mgr.get_insights(now=t0)
        assert res1["total_active"] >= 3  # battery_low, device_stale, mold_risk
        assert 0 <= res1["health_score"] < 100
        assert any(i["insight_type"] == "device_stale" for i in res1["insights"])
        assert any(i["insight_type"] == "mold_risk" for i in res1["insights"])

        # Simulate 4 days passing -> mold_risk and device_stale auto-escalate to critical
        t4 = t0 + datetime.timedelta(days=4)
        res2 = mgr.get_insights(now=t4)
        stale_ins = next(i for i in res2["insights"] if i["insight_type"] == "device_stale")
        assert stale_ins["severity"] == "critical"
        assert stale_ins["escalated"] is True
        assert res2["health_score"] <= res1["health_score"]

    def test_action_guard_redundant_suppress(self, skills_db):
        """Action Guard suppresses redundant writes when confirmed state matches and is fresh."""
        import time
        from tado_local.api import TadoLocalAPI

        api = TadoLocalAPI(skills_db)
        api.state_manager.current_state[10] = {
            "target_temperature": 21.0,
            "target_heating_cooling_state": 1,
            "last_update": time.time(),
        }
        assert api.should_suppress_redundant_write(10, {"target_temperature": 21.0, "target_heating_cooling_state": 1}) is True
        assert api.suppressed_writes == 1
        assert api.should_suppress_redundant_write(10, {"target_temperature": 22.0, "target_heating_cooling_state": 1}) is False
        assert api.suppressed_writes == 1

    @pytest.mark.asyncio
    async def test_vtt_mold_index_and_operative_temp_boost(self, skills_db, mock_api):
        """VTT Mould Index resists brief shower spikes, grows on sustained cold-wall dampness, and T_op boosts +0.5C."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        mgr = SkillsManager(skills_db, api=mock_api)
        mgr.set_outdoor_weather(outdoor_temp=-2.0, outdoor_humidity=85.0, wall_insulation_factor=0.60)
        mgr.set_zone_operative_comp(1, True)

        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (1, 'Bathroom', 10)")
        conn.commit()
        conn.close()

        t0 = 1_700_000_000.0
        # Brief spike (20 min): virtually zero VTT growth
        s0 = mgr.update_zone_hygrothermal(1, 20.0, 90.0, now_ts=t0)
        s1 = mgr.update_zone_hygrothermal(1, 20.0, 90.0, now_ts=t0 + 1200)
        assert s1["vtt_index"] < 0.05
        assert s1["operative_temp"] is not None and s1["operative_temp"] < 20.0
        assert s1["operative_boost_c"] == 0.5

        # Sustained damp cold wall over 6 days climbs significantly
        ts = t0 + 1200
        for _ in range(24):
            ts += 6 * 3600
            s_sust = mgr.update_zone_hygrothermal(1, 18.0, 78.0, now_ts=ts)
        assert s_sust["vtt_index"] >= 1.0
        assert s_sust["vtt_risk"] in ("moderate", "high", "critical")

        # Scheduler applies T_op +0.5C cold-wall boost cleanly
        scheduler = LocalScheduler(mock_api, skills_db)
        mock_api.scheduler = scheduler
        mock_api.skills_manager = mgr
        scheduler.save_zone_schedule(1, [{"day_of_week": -1, "start_time": "07:00", "target_temperature": 21.0}], enabled=True)
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "current_temperature": 20.0,
            "target_temperature": 20.0,
            "humidity": 65.0,
            "target_heating_cooling_state": 1,
            "current_heating_cooling_state": 1,
        })
        applied = await scheduler.evaluate_zone(1, now=datetime.datetime(2026, 12, 27, 12, 0))
        assert applied == 21.5

    def test_energy_consumption_and_meter_calibration(self, skills_db, mock_api):
        """Energy report aggregates kWh/cost/Watts from valve history and auto-calibrates via 2 meter readings."""
        import datetime

        now = datetime.datetime(2026, 12, 27, 12, 0)
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id, zone_type, radiator_watts) VALUES (1, 'Living Room', 10, 'HEATING', 2000)")
        conn.execute("INSERT INTO devices (device_id, serial_number, zone_id) VALUES (10, 'VA10', 1)")
        # 2 hours of 100% valve opening today (sampled hourly <= max_gap 60m) -> 2000W * 2h / 0.9 eff = ~4.44 kWh raw
        t_start = (now - datetime.timedelta(hours=2)).strftime("%Y%m%d%H%M%S")
        t_mid = (now - datetime.timedelta(hours=1)).strftime("%Y%m%d%H%M%S")
        t_end = now.strftime("%Y%m%d%H%M%S")
        conn.execute(
            "INSERT INTO device_state_history (device_id, timestamp_bucket, current_heating_cooling_state, valve_position) VALUES (10, ?, 1, 100)",
            (t_start,),
        )
        conn.execute(
            "INSERT INTO device_state_history (device_id, timestamp_bucket, current_heating_cooling_state, valve_position) VALUES (10, ?, 1, 100)",
            (t_mid,),
        )
        conn.execute(
            "INSERT INTO device_state_history (device_id, timestamp_bucket, current_heating_cooling_state, valve_position) VALUES (10, ?, 0, 0)",
            (t_end,),
        )
        conn.commit()
        conn.close()

        mock_api.state_manager.zone_cache = {
            1: {"zone_id": 1, "name": "Living Room", "leader_device_id": 10, "zone_type": "HEATING", "radiator_watts": 2000}
        }
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "current_heating_cooling_state": 1,
            "current_temperature": 19.0,
            "target_temperature": 21.0,
            "valve_position": 50,
        })
        mock_api.state_manager.estimate_valve_position = MagicMock(return_value=50)

        mgr = SkillsManager(skills_db, api=mock_api)
        mgr.update_energy_settings(unit_price=2.0, currency="DKK", energy_unit="kWh")
        rep = mgr.get_energy_report(now=now, cache_seconds=0.0)
        assert rep["active_watts"] == 1000
        assert rep["today_kwh"] > 3.0
        assert rep["today_cost"] > 6.0

        # Calibrate via 2 meter readings
        mgr.add_meter_reading(100.0)
        cal = mgr.add_meter_reading(105.0)
        assert cal["calibration_factor"] == 1.0  # est delta was 0 between immediate calls

    @pytest.mark.asyncio
    async def test_ventilation_tracker_airing_and_overdue(self, skills_db, mock_api):
        """Ventilation tracker records >=3m window airings, resets counter daily, and flags overdue rooms."""
        import datetime

        mgr = SkillsManager(skills_db, api=mock_api)
        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (1, 'Living Room', 10)")
        conn.commit()
        conn.close()

        # Under 3 min does not count
        assert mgr.maybe_record_window_airing(1, 2) is None
        # >= 3 min marks room aired
        t0 = datetime.datetime(2026, 12, 27, 9, 0)
        st = mgr.maybe_record_window_airing(1, 4, now=t0)
        assert st["aired_count_today"] == 1
        assert st["status"] == "fresh"

        # After 25h -> overdue
        later = mgr.get_zone_ventilation_status(1, now=t0 + datetime.timedelta(hours=25))
        assert later["status"] == "overdue"
        assert later["ventilation_needed"] is True

    @pytest.mark.asyncio
    async def test_v252_full_thermal_reset_and_local_scheduler_ext_compensation(self, skills_db, mock_api):
        """v2.5.2 resets both heating+cooling stats and preserves local valve_target compensation in LocalScheduler."""
        import datetime
        from tado_local.scheduler import LocalScheduler

        conn = sqlite3.connect(skills_db)
        conn.execute("INSERT INTO zones (zone_id, name, leader_device_id) VALUES (7, 'Bathroom', 9)")
        conn.execute(
            "INSERT INTO zone_thermal_profiles (zone_id, heating_rate_c_per_hour, sample_count, cooling_rate_c_per_hour, cooling_sample_count) VALUES (7, 2.2, 5, 0.42, 71)"
        )
        conn.commit()
        conn.close()

        mock_api.state_manager.zone_cache[7] = {"zone_id": 7, "name": "Bathroom", "leader_device_id": 9}
        mock_api.state_manager.get_current_state = MagicMock(return_value={
            "current_temperature": 20.8,
            "target_temperature": 21.0,
            "humidity": 63.0,
        })

        mgr = SkillsManager(skills_db, api=mock_api)
        reset_prof = mgr.reset_zone_thermal_profile(7)
        assert reset_prof["sample_count"] == 0
        assert reset_prof["cooling_sample_count"] == 0
        assert reset_prof["cooling_rate_c_per_hour"] == 0.5

        scheduler = LocalScheduler(mock_api, skills_db)
        mock_api.scheduler = scheduler
        mock_api.skills_manager = mgr
        scheduler.save_zone_schedule(
            7,
            [{"day_of_week": -1, "start_time": "07:00", "target_temperature": 21.0}],
            enabled=True,
        )
        mgr.set_zone_external_config(
            7,
            ext_temp_enabled=True,
            ext_temp_sensor="sensor.sensor_h_and_t_bathroom_temperature",
            temp_threshold_c=0.4,
            temp_cooldown_m=0,
            apply_offset_to_cloud=False,
            valve_control_mode="valve_target",
        )
        await mgr.handle_external_temperature_reading(7, external_temp=19.6)
        cfg = mgr.get_zone_external_config(7)
        assert cfg["last_external_temp"] == 19.6

        applied = await scheduler.evaluate_zone(7, force=True, now=datetime.datetime(2026, 12, 28, 18, 0))
        assert applied == 22.0  # TRV 20.8 + (21.0 - 19.6 = 1.4) = 22.2 -> 22.0°C locally




