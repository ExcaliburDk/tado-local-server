from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient

from tado_local.cloud import TadoCloudAPI
from tado_local.database import ensure_schema_and_migrate
from tado_local.routes import create_app, register_routes
from tado_local.state import DeviceStateManager


def _create_cloud_test_db(db_path: str):
    ensure_schema_and_migrate(db_path)
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO tado_homes (tado_home_id, name, timezone, temperature_unit) VALUES (1, 'Home', 'Europe/Copenhagen', 'CELSIUS')"
    )
    conn.execute("INSERT INTO zones (tado_zone_id, tado_home_id, name, zone_type, order_id) VALUES (1, 1, 'Office', 'HEATING', 1)")
    conn.execute("INSERT INTO zones (tado_zone_id, tado_home_id, name, zone_type, order_id) VALUES (2, 1, 'Living', 'HEATING', 2)")
    conn.execute("INSERT INTO zones (tado_zone_id, tado_home_id, name, zone_type, order_id) VALUES (3, 1, 'Kitchen', 'HEATING', 3)")
    conn.execute("INSERT INTO zone_schedule_config (zone_id, enabled) VALUES (1, 1)")

    conn.execute("INSERT INTO devices (serial_number, aid, zone_id, tado_zone_id, device_type, model, name) VALUES ('IB1', 1, NULL, NULL, 'internet_bridge', 'IB01', 'Bridge')")
    conn.execute("INSERT INTO devices (serial_number, aid, zone_id, tado_zone_id, device_type, model, name) VALUES ('VA1', 2, 1, 1, 'radiator_valve', 'VA02', 'Office Valve')")
    conn.execute("INSERT INTO devices (serial_number, aid, zone_id, tado_zone_id, device_type, model, name) VALUES ('VA2', 3, 2, 2, 'radiator_valve', 'VA02', 'Living Valve')")
    conn.execute("INSERT INTO devices (serial_number, aid, zone_id, tado_zone_id, device_type, model, name) VALUES ('VA3', 4, 3, 3, 'radiator_valve', 'VA02', 'Kitchen Valve')")
    conn.commit()
    conn.close()


def test_cloud_sync_settings_persistence_and_budget(tmp_path):
    db_path = str(tmp_path / "cloud_sync.db")
    _create_cloud_test_db(db_path)

    mock_tado_api = SimpleNamespace(state_manager=DeviceStateManager(db_path))
    cloud = TadoCloudAPI(db_path, tado_api=mock_tado_api)

    # Defaults: 240 min dynamic, 24h static, fallback quota 100
    initial = cloud.calculate_sync_budget()
    assert initial["settings"]["dynamic_interval_minutes"] == 240
    assert initial["equipment"]["zone_count"] == 3
    assert initial["equipment"]["local_zones_count"] == 1
    assert initial["equipment"]["cloud_zones_count"] == 2
    assert initial["equipment"]["device_count"] == 4
    assert initial["equipment"]["thermostat_count"] == 3
    assert initial["quota"]["daily_quota"] == 100
    assert initial["quota"]["quota_source"] == "default_fallback"

    # Auto reserve = 2 cloud_zones * 2 + 4 devices + max(5, round(100 * 0.10)) = 18
    assert initial["calculation"]["auto_recommended_reserve_calls"] == 18
    assert initial["calculation"]["status"] == "safe"

    # Live rate limit from Tado (1000 calls/day), 15-min interval, states only (1 call/sync)
    cloud._update_rate_limit({
        "ratelimit-policy": '"perday";q=1000;w=86400',
        "ratelimit": '"perday";r=950;t=3600',
    })
    cloud.update_sync_settings(
        dynamic_interval_minutes=15,
        static_interval_hours=24,
        sync_devices_on_dynamic=False,
    )

    # Reload in a fresh instance to verify SQLite persistence
    cloud_reloaded = TadoCloudAPI(db_path, tado_api=mock_tado_api)
    cloud_reloaded.rate_limit = cloud.rate_limit
    budget = cloud_reloaded.calculate_sync_budget()
    assert budget["settings"]["dynamic_interval_minutes"] == 15
    assert budget["settings"]["sync_devices_on_dynamic"] is False
    assert budget["quota"]["daily_quota"] == 1000
    assert budget["calculation"]["calls_per_dynamic_sync"] == 1
    assert budget["calculation"]["static_calls_per_day"] == 3.0
    assert budget["calculation"]["configured_syncs_per_day"] == 96.0
    assert budget["calculation"]["configured_total_calls_per_day"] == 99.0
    assert budget["calculation"]["status"] == "safe"

    # Check exceeds_limit detection on low quota
    cloud_reloaded._update_rate_limit({
        "ratelimit-policy": '"perday";q=50;w=86400',
        "ratelimit": '"perday";r=40;t=3600',
    })
    over_budget = cloud_reloaded.calculate_sync_budget()
    assert over_budget["calculation"]["status"] == "exceeds_limit"


def test_cloud_sync_routes(tmp_path):
    db_path = str(tmp_path / "cloud_routes.db")
    _create_cloud_test_db(db_path)

    state_manager = DeviceStateManager(db_path)
    mock_api = Mock()
    mock_api.state_manager = state_manager
    mock_api.cloud_api = TadoCloudAPI(db_path, tado_api=mock_api)
    mock_api.cloud_api._update_rate_limit({
        "ratelimit-policy": '"perday";q=1000;w=86400',
        "ratelimit": '"perday";r=980;t=3600',
    })

    app = create_app()
    register_routes(app, lambda: mock_api)
    client = TestClient(app)

    res_get = client.get("/api/cloud/sync")
    assert res_get.status_code == 200
    assert res_get.json()["quota"]["daily_quota"] == 1000

    res_bad = client.post("/api/cloud/sync", json={"dynamic_interval_minutes": 1})
    assert res_bad.status_code == 422

    res_post = client.post(
        "/api/cloud/sync",
        json={
            "auto_sync_enabled": True,
            "dynamic_interval_minutes": 30,
            "static_interval_hours": 12,
            "sync_devices_on_dynamic": True,
            "calls_reserve": 50,
        },
    )
    assert res_post.status_code == 200
    body = res_post.json()
    assert body["settings"]["dynamic_interval_minutes"] == 30
    assert body["settings"]["static_interval_hours"] == 12
    assert body["settings"]["calls_reserve"] == 50
    assert body["calculation"]["effective_reserve_calls"] == 50
    assert body["calculation"]["configured_syncs_per_day"] == 48.0
    assert body["calculation"]["configured_total_calls_per_day"] == 100.0
    assert body["calculation"]["status"] == "safe"
