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

"""FastAPI route handlers for Tado Local."""

import asyncio
import json
import logging
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

from fastapi import FastAPI, HTTPException, Depends, status
from pydantic import BaseModel, Field
from fastapi.responses import StreamingResponse, FileResponse, PlainTextResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles

from .__version__ import __version__
from .homekit_uuids import enhance_accessory_data

# Configure logging
logger = logging.getLogger(__name__)

# Security
security = HTTPBearer(auto_error=False)

# API key configuration (from environment variable)
# Multiple keys can be specified, space-separated
API_KEYS_RAW = os.environ.get('TADO_API_KEYS', '').strip()
API_KEYS = set(key.strip() for key in API_KEYS_RAW.split() if key.strip()) if API_KEYS_RAW else set()

MODE_LABELS = {
    0: "OFF",
    1: "HEAT",
    2: "COOL"
}

MIN_TARGET_TEMPERATURE = 5.0
MAX_TARGET_TEMPERATURE = 30.0


def get_api_key(credentials: Optional[HTTPAuthorizationCredentials] = Depends(security)) -> Optional[str]:
    """
    Validate API key from Authorization header.

    If API keys are configured (TADO_API_KEYS environment variable), checks Bearer token.
    If no API keys are configured, authentication is disabled (backward compatible).

    Returns:
        The validated API key, or None if authentication is disabled

    Raises:
        HTTPException 401 if authentication fails
    """
    # If no API keys configured, authentication is disabled
    if not API_KEYS:
        return None

    # API keys are configured, so authentication is required
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Check if the provided token matches any configured key
    if credentials.credentials not in API_KEYS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return credentials.credentials


def create_app():
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="Tado Local",
        description="Local REST API for Tado devices via HomeKit bridge",
        version=__version__
    )

    # Log authentication status
    if API_KEYS:
        logger.info(f"API authentication enabled ({len(API_KEYS)} key(s) configured)")
    else:
        logger.info("API authentication disabled (no TADO_API_KEYS configured)")

    # Mount static files
    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    return app


class PairingRequest(BaseModel):
    bridge_ip: str = Field(min_length=1, max_length=255)
    pin: str = Field(min_length=9, max_length=11)


class ScheduleBlockModel(BaseModel):
    id: Optional[int] = None
    day_of_week: int = Field(default=-1, ge=-1, le=6)
    start_time: str = Field(min_length=3, max_length=5)
    target_temperature: float = Field(ge=MIN_TARGET_TEMPERATURE, le=MAX_TARGET_TEMPERATURE)


class ScheduleSaveRequest(BaseModel):
    enabled: Optional[bool] = None
    schedule_type: str = "home"
    away_schedule_enabled: Optional[bool] = None
    blocks: List[ScheduleBlockModel] = []


class ScheduleToggleRequest(BaseModel):
    enabled: bool


class SkillToggleRequest(BaseModel):
    enabled: bool


class SkillConfigRequest(BaseModel):
    config: Dict[str, Any]


class AwayModeRequest(BaseModel):
    is_away: bool
    away_temp: Optional[float] = None


class HolidayModeRequest(BaseModel):
    enabled: bool
    holiday_temp: Optional[float] = Field(default=None, ge=5.0, le=25.0)
    return_at: Optional[str] = None
    clear_return_at: bool = False
    preheat_minutes: Optional[int] = Field(default=None, ge=0, le=360)


class EarlyStartZoneConfigRequest(BaseModel):
    max_preheat_minutes: Optional[int] = Field(default=None, ge=10, le=360)
    adaptive_enabled: Optional[bool] = None
    heating_rate_c_per_hour: Optional[float] = Field(default=None, ge=0.2, le=10.0)


class ZoneBoostRequest(BaseModel):
    temperature: float = Field(default=25.0, ge=MIN_TARGET_TEMPERATURE, le=MAX_TARGET_TEMPERATURE)
    duration_minutes: Optional[int] = Field(default=30, ge=1, le=1440)
    until_next_block: bool = False
    permanent: bool = False
    heating_mode: int = Field(default=1, ge=1, le=2)
    presence_aware: Optional[bool] = None


class ExternalSensorsConfigRequest(BaseModel):
    ext_window_enabled: Optional[bool] = None
    ext_window_sensor: Optional[str] = None
    window_open_delay_s: Optional[int] = Field(default=None, ge=0, le=300)
    window_close_delay_s: Optional[int] = Field(default=None, ge=0, le=300)
    window_max_timeout_m: Optional[int] = Field(default=None, ge=5, le=240)
    ext_temp_enabled: Optional[bool] = None
    ext_temp_sensor: Optional[str] = None
    temp_threshold_c: Optional[float] = Field(default=None, ge=0.1, le=5.0)
    temp_cooldown_m: Optional[int] = Field(default=None, ge=0, le=1440)
    apply_offset_to_cloud: Optional[bool] = None
    valve_control_mode: Optional[str] = None


class ZonePresenceRequest(BaseModel):
    presence_mode: Optional[str] = None
    guest_exempt: Optional[bool] = None
    unoccupied_temp: Optional[float] = Field(default=None, ge=5.0, le=25.0)
    clear_unoccupied_temp: bool = False


class GuestModeRequest(BaseModel):
    enabled: bool
    guest_zone_ids: Optional[List[int]] = None


class RestoreBackupRequest(BaseModel):
    backup_version: int = 1
    zones: Optional[List[Dict[str, Any]]] = None
    schedules: Optional[List[Dict[str, Any]]] = None
    schedule_profiles: Optional[List[Dict[str, Any]]] = None
    skills: Optional[Dict[str, Any]] = None
    thermal_profiles: Optional[List[Dict[str, Any]]] = None
    cloud_sync_settings: Optional[Dict[str, Any]] = None


class ExternalWindowEventRequest(BaseModel):
    is_open: bool
    sensor_name: Optional[str] = None
    skip_delay: bool = False


class ExternalTempReadingRequest(BaseModel):
    external_temp: float = Field(ge=-40.0, le=60.0)
    sensor_name: Optional[str] = None


class ZoneLimitsRequest(BaseModel):
    min_temp: Optional[float] = Field(default=None, ge=MIN_TARGET_TEMPERATURE, le=MAX_TARGET_TEMPERATURE)
    max_temp: Optional[float] = Field(default=None, ge=MIN_TARGET_TEMPERATURE, le=MAX_TARGET_TEMPERATURE)
    clear_min: bool = False
    clear_max: bool = False
    child_lock: Optional[bool] = None


class ScheduleProfileSaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: Optional[str] = None
    zone_ids: Optional[List[int]] = None
    activate: bool = True


class ScheduleProfileApplyRequest(BaseModel):
    profile_id: Optional[int] = None
    profile_name: Optional[str] = None
    apply_enabled: bool = True


class OutdoorWeatherRequest(BaseModel):
    outdoor_temp: Optional[float] = Field(default=None, ge=-60.0, le=60.0)
    outdoor_humidity: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    weather_source: Optional[str] = None
    latitude: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    longitude: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    wall_insulation_factor: Optional[float] = Field(default=None, ge=0.40, le=0.95)
    ventilation_ah_threshold: Optional[float] = Field(default=None, ge=0.1, le=10.0)
    operative_comfort_enabled: Optional[bool] = None
    fetch_now: bool = False


class HygrothermalConfigRequest(BaseModel):
    operative_comp_enabled: bool


class EnergyConfigRequest(BaseModel):
    unit_price: Optional[float] = Field(default=None, ge=0.0, le=1000.0)
    currency: Optional[str] = None
    energy_unit: Optional[str] = None
    kwh_per_m3: Optional[float] = Field(default=None, ge=5.0, le=20.0)
    calibration_factor: Optional[float] = Field(default=None, ge=0.25, le=4.0)
    boiler_efficiency: Optional[float] = Field(default=None, ge=0.50, le=1.15)


class ZoneEnergyWattsRequest(BaseModel):
    radiator_watts: int = Field(ge=100, le=15000)


class MeterReadingRequest(BaseModel):
    meter_value: float = Field(ge=0.0)


class VentilationConfigRequest(BaseModel):
    min_airing_minutes: Optional[int] = Field(default=None, ge=1, le=60)
    remind_after_hours: Optional[int] = Field(default=None, ge=4, le=168)


class VentilationMarkRequest(BaseModel):
    duration_minutes: int = Field(default=5, ge=1, le=240)


class CloudSyncSettingsRequest(BaseModel):
    auto_sync_enabled: Optional[bool] = None
    dynamic_interval_minutes: Optional[int] = Field(default=None, ge=5, le=1440)
    static_interval_hours: Optional[int] = Field(default=None, ge=1, le=168)
    sync_devices_on_dynamic: Optional[bool] = None
    calls_reserve: Optional[int] = Field(default=None, ge=0, le=50000)
    clear_calls_reserve: bool = False
    night_economy_enabled: Optional[bool] = None
    night_start: Optional[str] = None
    night_end: Optional[str] = None
    night_interval_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    auto_throttle_enabled: Optional[bool] = None
    throttle_reserve: Optional[int] = Field(default=None, ge=0, le=5000)
    pause_when_throttled: Optional[bool] = None


def _build_valve_fields(tado_api, zone_id: Optional[int], cur_heating: Optional[int], current_temp: Optional[float], target_temp: Optional[float], real_valve_position: Optional[int] = None) -> Dict[str, Any]:
    """Compute local estimated valve opening (%) and attach cached Cloud heatingPower (%)."""
    skills = getattr(tado_api, 'skills_manager', None)
    is_flushing = bool(
        skills and zone_id is not None and isinstance(getattr(skills, 'valve_exercise_active', None), dict)
        and zone_id in skills.valve_exercise_active
    )
    sm = getattr(tado_api, 'state_manager', None)
    estimator = getattr(sm, 'estimate_valve_position', None)
    if callable(estimator):
        est_pct = estimator(
            cur_heating,
            current_temp,
            target_temp,
            real_valve_position=real_valve_position,
            is_flushing=is_flushing,
        )
    else:
        est_pct = 100 if (is_flushing or cur_heating == 1) else 0

    zcache = getattr(sm, 'zone_cache', None) if sm else None
    zinfo = zcache.get(zone_id, {}) if (zone_id and isinstance(zcache, dict)) else {}
    return {
        'estimated_valve_position': est_pct,
        'cloud_valve_position': zinfo.get('cloud_valve_position'),
        'cloud_valve_updated_at': zinfo.get('cloud_valve_updated_at'),
    }


def register_routes(app: FastAPI, get_tado_api, setup_state=None, start_pairing=None):
    """Register all API routes.

    Args:
        app: FastAPI application instance
        get_tado_api: Callable that returns the current TadoLocalAPI instance
    """

    @app.get("/", include_in_schema=False)
    async def root():
        """Serve the web UI."""
        static_dir = Path(__file__).parent / "static"
        index_file = static_dir / "index.html"

        if index_file.exists():
            return FileResponse(index_file, media_type="text/html")
        else:
            # Fallback to API info if web UI not found
            return {
                "service": "Tado Local",
                "description": "Local REST API for Tado devices via HomeKit bridge",
                "version": __version__,
                "documentation": "/docs",
                "api_info": "/api",
                "note": "Web UI not found. Install static/index.html or visit /api for API details"
            }

    @app.get("/setup/status", tags=["Setup"])
    async def setup_status():
        """Return first-run pairing status for the setup UI."""
        return setup_state or {"status": "ready", "message": "Pairing is already configured"}

    @app.post("/setup/pair", tags=["Setup"])
    async def setup_pair(request: PairingRequest):
        """Start HomeKit pairing without restarting the server."""
        if start_pairing is None:
            raise HTTPException(status_code=409, detail="Setup is not available")
        if setup_state and setup_state.get("status") == "pairing":
            raise HTTPException(status_code=409, detail="Pairing is already in progress")
        asyncio.create_task(start_pairing(request.bridge_ip.strip(), request.pin.strip()))
        return {"status": "pairing", "message": "Pairing started"}

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        """Serve favicon."""
        static_dir = Path(__file__).parent / "static"
        favicon_svg = static_dir / "favicon.svg"

        if favicon_svg.exists():
            return FileResponse(favicon_svg, media_type="image/svg+xml")
        else:
            raise HTTPException(status_code=404, detail="Favicon not found")

    @app.get("/robots.txt", include_in_schema=False)
    async def robots():
        """Serve robots.txt."""
        static_dir = Path(__file__).parent / "static"
        robots_file = static_dir / "robots.txt"

        if robots_file.exists():
            return FileResponse(robots_file, media_type="text/plain")
        else:
            # Fallback if file not found (make sure is sent as plain text not json)
            return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @app.get("/.well-known/{path:path}", include_in_schema=False)
    async def well_known(path: str):
        """Stub for .well-known requests to prevent 404 logs."""
        # Return 404 but gracefully (no need to log these)
        raise HTTPException(status_code=404, detail="Not found")

    @app.get("/api", tags=["Info"])
    async def api_info(api_key: Optional[str] = Depends(get_api_key)):
        """API root with diagnostics and navigation."""
        return {
            "service": "Tado Local",
            "description": "Local REST API for Tado devices via HomeKit bridge",
            "version": __version__,
            "documentation": "/docs",
            "web_ui": "/",
            "endpoints": {
                "status": "/status",
                "devices": "/devices",
                "zones": "/zones",
                "thermostats": "/thermostats",
                "events": "/events",
                "accessories": "/accessories",
                "refresh": "/refresh",
                "refresh_cloud": "/refresh/cloud"
            }
        }

    @app.get("/status", tags=["Status"])
    async def get_status(api_key: Optional[str] = Depends(get_api_key)):
        """Get overall system status."""
        tado_api = get_tado_api()
        if not tado_api or not tado_api.pairing:
            raise HTTPException(status_code=503, detail="Bridge not connected")

        try:
            # Test connection
            await tado_api.pairing.list_accessories_and_characteristics()

            devices = tado_api.state_manager.get_all_devices()

            suppressed_raw = getattr(tado_api, 'suppressed_writes', 0)
            suppressed_val = int(suppressed_raw) if isinstance(suppressed_raw, (int, float)) and not isinstance(suppressed_raw, bool) else 0

            status = {
                "status": "connected",
                "version": __version__,
                "bridge_connected": True,
                "last_update": tado_api.last_update,
                "cached_accessories": len(tado_api.accessories_cache),
                "tracked_devices": len(devices),
                "active_listeners": len(tado_api.event_listeners),
                "events_received": tado_api.change_tracker.get('events_received', 0),
                "polling_changes": tado_api.change_tracker.get('polling_changes', 0),
                "suppressed_writes": suppressed_val,
                "uptime": time.time() - (tado_api.last_update or time.time()),
                "timezone": os.environ.get("TZ") or (datetime.now().astimezone().tzname() or "UTC"),
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

            skills_mgr = getattr(tado_api, 'skills_manager', None)
            if skills_mgr and hasattr(skills_mgr, 'get_insights'):
                try:
                    ins = skills_mgr.get_insights()
                    if isinstance(ins, dict):
                        status["health_score"] = ins.get("health_score", 100)
                        status["active_insights"] = ins.get("total_active", 0)
                except Exception:
                    pass

            # Add cloud API status if available
            if hasattr(tado_api, 'cloud_api') and tado_api.cloud_api:
                cloud = tado_api.cloud_api
                cloud_status = {
                    "enabled": True,
                    "authenticated": cloud.is_authenticated(),
                    "home_id": cloud.home_id,
                }

                # Add token expiry info if authenticated
                if cloud.is_authenticated():
                    cloud_status["token_expires_at"] = cloud.token_expires_at
                    cloud_status["token_expires_in"] = int(cloud.token_expires_at - time.time()) if cloud.token_expires_at else None

                # Add rate limit info if available
                if cloud.rate_limit and cloud.rate_limit.granted_calls:
                    cloud_status["rate_limit"] = cloud.rate_limit.to_dict()

                if hasattr(cloud, "get_sync_settings"):
                    cloud_status["sync_settings"] = cloud.get_sync_settings()

                # Add authentication info if currently authenticating
                if cloud.is_authenticating and cloud.auth_verification_uri:
                    cloud_status["authentication_required"] = True
                    cloud_status["verification_uri"] = cloud.auth_verification_uri
                    cloud_status["user_code"] = cloud.auth_user_code
                    cloud_status["auth_expires_at"] = cloud.auth_expires_at
                    cloud_status["auth_expires_in"] = int(cloud.auth_expires_at - time.time()) if cloud.auth_expires_at else None
                    cloud_status["message"] = f"Visit {cloud.auth_verification_uri} to authenticate"
                elif not cloud.is_authenticated():
                    cloud_status["authentication_required"] = True
                    cloud_status["message"] = "Authentication will start automatically"

                status["cloud_api"] = cloud_status
            else:
                status["cloud_api"] = {
                    "enabled": False,
                    "authenticated": False
                }

            return status
        except Exception as e:
            return {
                "status": "error",
                "bridge_connected": False,
                "error": str(e)
            }

    @app.get("/accessories", tags=["HomeKit"])
    async def get_accessories(enhanced: bool = True, api_key: Optional[str] = Depends(get_api_key)):
        """
        Get all HomeKit accessories and their characteristics.

        Args:
            enhanced: If True, include human-readable names for UUIDs (default: True)
        """
        tado_api = get_tado_api()
        accessories = await tado_api.refresh_accessories()

        if enhanced:
            return {
                "accessories": enhance_accessory_data(accessories),
                "enhanced": True,
                "note": "UUIDs have been enhanced with human-readable names. Use ?enhanced=false for raw data."
            }
        else:
            return {
                "accessories": accessories,
                "enhanced": False
            }

    @app.get("/accessories/{accessory_id}", tags=["HomeKit"])
    async def get_accessory(accessory_id: int, enhanced: bool = True, api_key: Optional[str] = Depends(get_api_key)):
        """
        Get specific accessory by ID.

        Args:
            accessory_id: The HomeKit accessory ID
            enhanced: If True, include human-readable names for UUIDs (default: True)
        """
        tado_api = get_tado_api()
        if not tado_api.accessories_cache:
            await tado_api.refresh_accessories()

        accessories = tado_api.accessories_cache
        for accessory in accessories:
            if accessory.get('id') == accessory_id:
                if enhanced:
                    enhanced_accessories = enhance_accessory_data([accessory])
                    return {
                        "accessory": enhanced_accessories[0] if enhanced_accessories else accessory,
                        "enhanced": True
                    }
                else:
                    return {
                        "accessory": accessory,
                        "enhanced": False
                    }

        raise HTTPException(status_code=404, detail=f"Accessory {accessory_id} not found")

    @app.get("/thermostats", tags=["Thermostats"])
    async def get_thermostats(api_key: Optional[str] = Depends(get_api_key)):
        """
        Get all thermostat devices with standardized state.

        Returns temperature, humidity, mode, and heating status for each thermostat.
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        if not tado_api.accessories_cache:
            await tado_api.refresh_accessories()

        thermostats = []
        accessories = tado_api.accessories_cache

        for accessory in accessories:
            services = accessory.get('services', [])
            for service in services:
                if service.get('type').upper() == '0000004A-0000-1000-8000-0026BB765291':  # Thermostat service

                    device_id = accessory.get('id')
                    if not device_id:
                        continue

                    # Get device info from cache
                    device_info = tado_api.state_manager.device_info_cache.get(device_id, {})

                    # Build standardized state
                    state = tado_api.state_manager.get_current_state(device_id)
                    cur_temp_c = state.get('current_temperature')
                    target_temp_c = state.get('target_temperature')

                    # Determine battery_low from Cloud API (cached)
                    battery_state = device_info.get('battery_state')
                    battery_low = battery_state is not None and battery_state != 'NORMAL'

                    thermostat = {
                        'device_id': device_id,
                        'aid': accessory.get('aid'),
                        'serial_number': accessory.get('serial_number'),
                        'zone_name': device_info.get('zone_name'),
                        'zone_id': device_info.get('zone_id'),
                        'device_type': device_info.get('device_type'),
                        'is_zone_leader': device_info.get('is_zone_leader', False),
                        'min_temp': MIN_TARGET_TEMPERATURE,
                        'max_temp': MAX_TARGET_TEMPERATURE,
                        'state': {
                            'cur_temp_c': cur_temp_c,
                            'cur_temp_f': round(cur_temp_c * 9/5 + 32, 1) if cur_temp_c is not None else None,
                            'hum_perc': state.get('humidity'),
                            'target_temp_c': target_temp_c,
                            'target_temp_f': round(target_temp_c * 9/5 + 32, 1) if target_temp_c is not None else None,
                            'mode': state.get('target_heating_cooling_state', 0),
                            'cur_heating': state.get('current_heating_cooling_state'),
                            'valve_position': state.get('valve_position'),
                            **_build_valve_fields(
                                tado_api,
                                device_info.get('zone_id'),
                                state.get('current_heating_cooling_state'),
                                cur_temp_c,
                                target_temp_c,
                                state.get('valve_position'),
                            ),
                            'battery_low': battery_low,
                            'min_temp': MIN_TARGET_TEMPERATURE,
                            'max_temp': MAX_TARGET_TEMPERATURE,
                        }
                    }

                    thermostats.append(thermostat)

        return {"thermostats": thermostats, "count": len(thermostats)}

    @app.get("/thermostats/{thermostat_id}", tags=["Thermostats"])
    async def get_thermostat(thermostat_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Get specific thermostat by device ID with standardized state."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        if not tado_api.accessories_cache:
            await tado_api.refresh_accessories()

        # Find accessory by device ID
        accessory = None
        for acc in tado_api.accessories_cache:
            if acc.get('id') == thermostat_id:
                accessory = acc
                break

        if not accessory:
            raise HTTPException(status_code=404, detail=f"Device with ID {thermostat_id} not found")

        # Check if it's a thermostat
        is_thermostat = False
        for service in accessory.get('services', []):
            if service.get('type').upper() == '0000004A-0000-1000-8000-0026BB765291':
                is_thermostat = True
                break

        if not is_thermostat:
            raise HTTPException(status_code=400, detail=f"Device {thermostat_id} is not a thermostat")

        # Get device info from cache
        device_info = tado_api.state_manager.device_info_cache.get(thermostat_id, {})

        # Build standardized state
        state = tado_api.state_manager.get_current_state(thermostat_id)
        cur_temp_c = state.get('current_temperature')
        target_temp_c = state.get('target_temperature')

        # Determine battery_low from Cloud API (cached)
        battery_state = device_info.get('battery_state')
        battery_low = battery_state is not None and battery_state != 'NORMAL'

        thermostat = {
            'device_id': thermostat_id,
            'aid': accessory.get('aid'),
            'serial_number': accessory.get('serial_number'),
            'zone_name': device_info.get('zone_name'),
            'device_type': device_info.get('device_type'),
            'is_zone_leader': device_info.get('is_zone_leader'),
            'is_circuit_driver': device_info.get('is_circuit_driver'),
            'min_temp': MIN_TARGET_TEMPERATURE,
            'max_temp': MAX_TARGET_TEMPERATURE,
            'state': {
                'cur_temp_c': cur_temp_c,
                'cur_temp_f': round(cur_temp_c * 9/5 + 32, 1) if cur_temp_c is not None else None,
                'hum_perc': state.get('humidity'),
                'target_temp_c': target_temp_c,
                'target_temp_f': round(target_temp_c * 9/5 + 32, 1) if target_temp_c is not None else None,
                'mode': state.get('target_heating_cooling_state', 0),
                'cur_heating': state.get('current_heating_cooling_state'),
                'valve_position': state.get('valve_position'),
                **_build_valve_fields(
                    tado_api,
                    device_info.get('zone_id'),
                    state.get('current_heating_cooling_state'),
                    cur_temp_c,
                    target_temp_c,
                    state.get('valve_position'),
                ),
                'battery_low': battery_low,
                'min_temp': MIN_TARGET_TEMPERATURE,
                'max_temp': MAX_TARGET_TEMPERATURE,
            }
        }

        return thermostat

    @app.get("/zones", tags=["Zones"])
    async def get_zones(api_key: Optional[str] = Depends(get_api_key)):
        """
        Get all zones with aggregated state (no per-device details).

        Returns zone-level information:
        - Current temperature (°C and °F)
        - Current humidity (%)
        - Target temperature (°C and °F)
        - Mode (0=Off, 1=Heat, 2=Cool) - TargetHeatingCoolingState
        - Currently heating (0=Off, 1=Heating, 2=Cooling) - CurrentHeatingCoolingState

        Note: Mode values depend on device capabilities. Heating-only devices typically
        support 0 (Off) and 1 (Heat). Devices with cooling may support additional values.

        For individual device details, use /thermostats or /devices endpoints.

        Note: For zones where the leader is a circuit driver (e.g., RU02 controlling
        multiple rooms), the "cur_heating" status reflects the actual heating
        state from radiator valves in the zone, not the circuit driver state.
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        zones = []

        # Fetch local schedule statuses and manual overrides for all zones
        sched_summary = {}
        manual_overrides = {}
        scheduler = getattr(tado_api, 'scheduler', None)
        if scheduler and hasattr(scheduler, 'get_all_schedules'):
            try:
                res = scheduler.get_all_schedules()
                if isinstance(res, dict):
                    sched_summary = res
            except Exception as e:
                logger.debug(f"Could not fetch schedule summary: {e}")
        if scheduler and hasattr(scheduler, 'get_all_manual_overrides'):
            try:
                res = scheduler.get_all_manual_overrides()
                if isinstance(res, dict):
                    manual_overrides = res
            except Exception as e:
                logger.debug(f"Could not fetch manual overrides: {e}")

        # Fetch skills status if available
        skills = getattr(tado_api, 'skills_manager', None)
        away_status = None
        holiday_status = None
        open_windows = {}
        thermal_profiles = {}
        valve_statuses = {}
        zone_limits = {}
        heating_stats = {}
        ext_configs = {}
        hygrothermal_map = {}
        ventilation_map = {}
        energy_report = None
        if skills:
            if hasattr(skills, 'get_away_status'):
                try:
                    res = skills.get_away_status()
                    if isinstance(res, dict):
                        away_status = res
                except Exception:
                    pass
            if hasattr(skills, 'get_holiday_status'):
                try:
                    res = skills.get_holiday_status()
                    if isinstance(res, dict):
                        holiday_status = res
                except Exception:
                    pass
            if hasattr(skills, 'get_open_window_status'):
                try:
                    res = skills.get_open_window_status()
                    if isinstance(res, dict):
                        open_windows = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_thermal_profiles'):
                try:
                    res = skills.get_all_thermal_profiles()
                    if isinstance(res, dict):
                        thermal_profiles = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_valve_exercise_status'):
                try:
                    res = skills.get_all_valve_exercise_status()
                    if isinstance(res, dict):
                        valve_statuses = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_zone_limits'):
                try:
                    res = skills.get_all_zone_limits()
                    if isinstance(res, dict):
                        zone_limits = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_heating_stats'):
                try:
                    res = skills.get_all_heating_stats()
                    if isinstance(res, dict):
                        heating_stats = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_zone_external_configs'):
                try:
                    res = skills.get_all_zone_external_configs()
                    if isinstance(res, dict):
                        ext_configs = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_hygrothermal_status'):
                try:
                    res = skills.get_all_hygrothermal_status()
                    if isinstance(res, dict):
                        hygrothermal_map = res
                except Exception:
                    pass
            if hasattr(skills, 'get_all_ventilation_status'):
                try:
                    res = skills.get_all_ventilation_status()
                    if isinstance(res, dict):
                        ventilation_map = res
                except Exception:
                    pass
            if hasattr(skills, 'get_energy_report'):
                try:
                    res = skills.get_energy_report()
                    if isinstance(res, dict):
                        energy_report = res
                except Exception:
                    pass

        # Use cached zone info (no DB query)
        # Sort by order_id (treating None as 999, but 0 is valid), then by name
        for zone_id, zone_info in sorted(
                        tado_api.state_manager.zone_cache.items(),
                        key=lambda x: (999 if x[1].get('order_id') is None else x[1].get('order_id'), x[1].get('name'))
                ):
            name = zone_info['name']
            leader_device_id = zone_info['leader_device_id']
            order_id = zone_info['order_id']
            leader_serial = zone_info['leader_serial']
            leader_type = zone_info['leader_type']
            zone_type = zone_info['zone_type']
            is_circuit_driver = zone_info['is_circuit_driver']
            tado_zone_id = zone_info['tado_zone_id']
            window_open_time = zone_info['window_open_time']
            window_rest_time = zone_info['window_rest_time']

            # Get device count for this zone (quick loop through device cache)
            device_count = sum(
                    1 for dev_info in tado_api.state_manager.device_info_cache.values()
                    if dev_info.get('zone_id') == zone_id
                )

            # Get zone state from leader (with optimistic updates for UI responsiveness)
            # Note: Individual devices always show real state. Only zone aggregation uses optimistic state.
            zone_state = None
            if leader_device_id:
                zone_state = tado_api.state_manager.get_state_with_optimistic(leader_device_id)

            # If no leader state, try first device in zone
            if not zone_state:
                for dev_id, dev_info in tado_api.state_manager.device_info_cache.items():
                    if dev_info.get('zone_id') == zone_id:
                        zone_state = tado_api.state_manager.get_state_with_optimistic(dev_id)
                        break

            # Build zone summary state from zone leader:
            # - All values (temp, humidity, target_temp, mode) come from zone leader (with optimistic updates)
            # - Exception: cur_heating for circuit drivers with other devices uses radiator valve state
            if zone_state:
                current_temp = zone_state.get('current_temperature')
                humidity = zone_state.get('humidity')
                target_temp = zone_state.get('target_temperature')
                target_heating_cooling_state = zone_state.get('target_heating_cooling_state', 0)
                window_open = (zone_state.get('window') == 1)

                # Mode: Always from zone leader's target_heating_cooling_state (with optimistic updates)
                mode = target_heating_cooling_state

                # Currently heating: From zone leader, EXCEPT for circuit drivers with other devices
                cur_heating = 0
                if is_circuit_driver:
                    # Circuit driver - check if there are other devices (radiator valves) in zone
                    other_devices = [
                            dev_id for dev_id, dev_info in tado_api.state_manager.device_info_cache.items()
                            if dev_info.get('zone_id') == zone_id and not dev_info.get('is_circuit_driver')
                        ]

                    if other_devices:
                        # Circuit driver WITH other devices - use radiator valve heating state (real state)
                        for dev_id in other_devices:
                            dev_state = tado_api.state_manager.get_current_state(dev_id)
                            if dev_state and dev_state.get('current_heating_cooling_state') in (1, 2):
                                cur_heating = dev_state.get('current_heating_cooling_state')
                                break
                    else:
                        # Circuit driver ALONE in zone - use its own heating state
                        cur_heating = zone_state.get('current_heating_cooling_state')
                else:
                    # Regular zone leader (not circuit driver) - use its heating state
                    cur_heating = zone_state.get('current_heating_cooling_state')

                # Convert temperatures to Fahrenheit
                cur_temp_f = round(current_temp * 9/5 + 32, 1) if current_temp is not None else None
                target_temp_f = round(target_temp * 9/5 + 32, 1) if target_temp is not None else None

                state_summary = {
                    'cur_temp_c': current_temp,
                    'cur_temp_f': cur_temp_f,
                    'hum_perc': humidity,
                    'target_temp_c': target_temp,
                    'target_temp_f': target_temp_f,
                    'mode': mode,
                    'cur_heating': cur_heating,
                    'window_open': window_open,
                    **_build_valve_fields(
                        tado_api,
                        zone_id,
                        cur_heating,
                        current_temp,
                        target_temp,
                        zone_state.get('valve_position'),
                    ),
                }
            else:
                state_summary = {
                    'cur_temp_c': None,
                    'cur_temp_f': None,
                    'hum_perc': None,
                    'target_temp_c': None,
                    'target_temp_f': None,
                    'mode': 0,
                    'cur_heating': 0,
                    'window_open': None,
                    'estimated_valve_position': 0,
                    'cloud_valve_position': zone_info.get('cloud_valve_position'),
                    'cloud_valve_updated_at': zone_info.get('cloud_valve_updated_at'),
                }

            zone_sched = sched_summary.get(zone_id, {}) if isinstance(sched_summary, dict) else {}
            is_sched_enabled = bool(zone_sched.get('enabled', False)) if isinstance(zone_sched, dict) else False
            is_away_sched_enabled = bool(zone_sched.get('away_schedule_enabled', False)) if isinstance(zone_sched, dict) else False
            sched_blocks_count = int(zone_sched.get('block_count', 0)) if isinstance(zone_sched, dict) else 0
            away_sched_blocks_count = int(zone_sched.get('away_block_count', 0)) if isinstance(zone_sched, dict) else 0
            opt_active_map = getattr(skills, 'optimal_stop_active', None) if skills else None
            opt_active = opt_active_map.get(zone_id) if isinstance(opt_active_map, dict) else None

            air_comfort = None
            air_enabled = (
                skills is not None
                and hasattr(skills, 'is_skill_enabled')
                and skills.is_skill_enabled('air_comfort')
            )
            if air_enabled and hasattr(skills, 'evaluate_zone_air_comfort'):
                try:
                    raw_ac = skills.evaluate_zone_air_comfort(
                        state_summary.get('cur_temp_c'),
                        state_summary.get('hum_perc'),
                    )
                    air_comfort = raw_ac if isinstance(raw_ac, dict) else None
                except Exception:
                    air_comfort = None

            zones.append({
                'zone_id': zone_id,
                'name': name,
                'uuid': zone_info.get('uuid'),
                'leader_device_id': leader_device_id,
                'leader_serial': leader_serial,
                'leader_type': leader_type,
                'zone_type': zone_type,
                'tado_zone_id': tado_zone_id,
                'is_circuit_driver': bool(is_circuit_driver),
                'order_id': order_id,
                'device_count': device_count,
                'window_open_time': window_open_time,
                'window_rest_time': window_rest_time,
                'min_temp': MIN_TARGET_TEMPERATURE,
                'max_temp': MAX_TARGET_TEMPERATURE,
                'local_schedule_enabled': is_sched_enabled,
                'local_schedule_blocks': sched_blocks_count,
                'away_schedule_enabled': is_away_sched_enabled,
                'away_schedule_blocks': away_sched_blocks_count,
                'presence_mode': zone_info.get('presence_mode', 'follow_home'),
                'guest_exempt': bool(zone_info.get('guest_exempt', False)),
                'unoccupied_temp': zone_info.get('unoccupied_temp'),
                'optimal_stop': opt_active,
                'control_source': 'local' if is_sched_enabled else 'tado_cloud',
                'open_window_active': bool(open_windows.get(zone_id)) if isinstance(open_windows, dict) else False,
                'open_window_remaining': open_windows.get(zone_id, {}).get('remaining_seconds') if isinstance(open_windows, dict) and isinstance(open_windows.get(zone_id), dict) else None,
                'thermal_profile': thermal_profiles.get(zone_id) if isinstance(thermal_profiles, dict) else None,
                'valve_exercise': valve_statuses.get(zone_id) if isinstance(valve_statuses, dict) else None,
                'valve_exercise_active': bool(valve_statuses.get(zone_id, {}).get('is_exercising', False)) if isinstance(valve_statuses, dict) and isinstance(valve_statuses.get(zone_id), dict) else False,
                'manual_override': manual_overrides.get(zone_id) if isinstance(manual_overrides, dict) else None,
                'limits': zone_limits.get(zone_id) if isinstance(zone_limits, dict) else {'zone_id': zone_id, 'min_temp': None, 'max_temp': None, 'child_lock': False},
                'heating_stats': heating_stats.get(zone_id) if isinstance(heating_stats, dict) else {'today_minutes': 0, 'last_24h_minutes': 0, 'week_minutes': 0},
                'air_comfort': air_comfort,
                'hygrothermal': hygrothermal_map.get(zone_id) if isinstance(hygrothermal_map, dict) else None,
                'ventilation': ventilation_map.get(zone_id) if isinstance(ventilation_map, dict) else None,
                'radiator_watts': zone_info.get('radiator_watts', 1000),
                'energy': (energy_report.get('zones', {}).get(zone_id) if isinstance(energy_report, dict) and isinstance(energy_report.get('zones'), dict) else None),
                'external_sensors': ext_configs.get(zone_id) if isinstance(ext_configs, dict) else None,
                'offline': bool(
                    leader_device_id is not None
                    and isinstance(getattr(tado_api, 'offline_devices', None), dict)
                    and leader_device_id in tado_api.offline_devices
                ),
                'state': state_summary
            })

        # Get home info if cloud API is available and authenticated
        homes = []
        override_home_name = os.getenv('TADO_HOME_NAME') or os.getenv('HOME_NAME')
        if hasattr(tado_api, 'cloud_api') and tado_api.cloud_api and tado_api.cloud_api.is_authenticated():
            try:
                home_data = await tado_api.cloud_api.get_home_info()
                if home_data:
                    home_name = override_home_name if override_home_name else home_data.get('name')
                    homes.append({
                        'id': home_data.get('id'),
                        'name': home_name
                    })
            except Exception as e:
                logger.debug(f"Could not fetch home info: {e}")

        if not homes and override_home_name:
            homes.append({
                'id': 1,
                'name': override_home_name
            })

        # Add home_id reference to each zone (from first/only home for now)
        home_id = homes[0]['id'] if homes else None
        for zone in zones:
            zone['home_id'] = home_id

        raw_profile = (
            scheduler.get_active_schedule_profile()
            if (scheduler and hasattr(scheduler, 'get_active_schedule_profile'))
            else None
        )
        active_profile = raw_profile if isinstance(raw_profile, dict) else None
        raw_weather = (
            skills.get_weather_status()
            if (skills and hasattr(skills, 'get_weather_status'))
            else None
        )
        outdoor_weather = raw_weather if isinstance(raw_weather, dict) else None
        raw_guest = (
            skills.get_guest_status()
            if (skills and hasattr(skills, 'get_guest_status'))
            else None
        )
        guest_mode = raw_guest if isinstance(raw_guest, dict) else None
        raw_insights = (
            skills.get_insights()
            if (skills and hasattr(skills, 'get_insights'))
            else None
        )
        insights_summary = raw_insights if isinstance(raw_insights, dict) else None

        return {
            'homes': homes,
            'zones': zones,
            'count': len(zones),
            'away_mode': away_status,
            'holiday_mode': holiday_status,
            'guest_mode': guest_mode,
            'insights': insights_summary,
            'energy_summary': {k: v for k, v in energy_report.items() if k != 'zones'} if isinstance(energy_report, dict) else None,
            'active_schedule_profile': active_profile,
            'outdoor_weather': outdoor_weather,
        }

    @app.post("/zones/set", tags=["Zones"])
    async def set_all_zones(
                    heating_enabled: Optional[bool] = None,
                    persistant: Optional[bool] = False,
                    api_key: Optional[str] = Depends(get_api_key)
                ):
        """
        Set heating mode for all zones, with optional persistent cloud handling.

        Control a zone's heating via its leader device or via Cloud API for persistent control.

        Args:
            zone_id: Zone ID to control
            heating_enabled: Enable/disable heating mode (true/false) TRUE return to last know heating mode (heat/cool) FALSE turn off heating.
            persistant: If true, a Cloud API command will be sent to  enable/disable the SMART schedule for unlimited time.
                        This will cost a cloud API call and requires the cloud API to be enabled and authenticated.
                        If false, a temporary overlay will be applied that will automatically expire according the Tado App setting.

        Returns:
            Success status and applied values

        Notes:
            - Commands are sent to the zone's leader device
            - The leader propagates changes to other devices as needed
            - heating_enabled controls the heat/cool mode (OFF=0, HEAT=1/COOL=2 depending on last active mode)
            - if persistant is true, the SMART schedule will be enabled/disabled via Cloud API
              for unlimited time until manually changed again. This is useful for scenarios like
              "away mode" where you want to ensure the setting persists stop the SMART schedule from re-enabling heating.
              heating_enabled=true + persistant=true will enable the SMART schedule again.
              If persistant is false, a temporary overlay will be applied that will automatically expire
              according the Tado App setting.
        """

        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        if heating_enabled is None:
            raise HTTPException(status_code=400, detail="At heating mode should be given")

        conn = sqlite3.connect(tado_api.state_manager.db_path)
        cursor = conn.execute(
            """
            SELECT z.zone_id, z.name, z.tado_zone_id, z.leader_device_id, d.serial_number, z.zone_type
            FROM zones z
            LEFT JOIN devices d ON z.leader_device_id = d.device_id
            ORDER BY z.zone_id
            """
        )
        zones = cursor.fetchall()
        conn.close()

        if not zones:
            return {
                'success': True,
                'count': 0,
                'handling': 'noop',
                'zones': []
            }

        if persistant is True:
            cloud_api = getattr(tado_api, 'cloud_api', None)
            if not cloud_api:
                raise HTTPException(status_code=503, detail="Persistent mode requires cloud API to be enabled")
            if not cloud_api.is_authenticated():
                raise HTTPException(status_code=401, detail="Persistent mode requires cloud API authentication")

            missing_tado_zone_ids = [zone_name for _, zone_name, tado_zone_id, _, _, _ in zones if not tado_zone_id]
            if missing_tado_zone_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f"Zones missing tado_zone_id required for cloud control: {', '.join(missing_tado_zone_ids)}"
                )

            tado_zone_ids = [tado_zone_id for zi, n, tado_zone_id, ldi, sn, zt in zones]

            try:
                if heating_enabled:
                    cloud_result = await cloud_api._switch_zones_to_smartschedule(tado_zone_ids)
                else:
                    cloud_result = await cloud_api._switch_zones_persistant_off(tado_zone_ids)

                if cloud_result is None:
                    raise HTTPException(status_code=502, detail="Cloud API command failed")

                logger.info("All zones: smart-schedule=%s via Cloud API", heating_enabled)

                return {
                    'success': True,
                    'count': len(zones),
                    'handling': 'cloud_call',
                    'applied': {
                        'target_temperature': None,
                        'heating_enabled': heating_enabled
                    },
                    'zones': [
                        {
                            'zone_id': zone_id,
                            'zone_name': zone_name,
                            'tado_zone_id': tado_zone_id
                        }
                        for zone_id, zone_name, tado_zone_id, id, sn, zt_ in zones
                    ]
                }
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Failed persistent control for all zones: {e}")
                raise HTTPException(status_code=500, detail=f"Failed to set persistent cloud control for all zones: {str(e)}")

        if not tado_api.pairing:
            raise HTTPException(status_code=503, detail="Bridge not connected")

        char_updates = {
            'target_heating_cooling_state': None     # will be set per zone based on heating_enabled and zone type (HEATING vs AIR_CONDITIONING)
        }

        conn = sqlite3.connect(tado_api.state_manager.db_path)
        results = []
        errors = []
        for zone_id, zone_name, _, leader_device_id, leader_serial, zone_type in zones:
            # Fallback: if zone has no explicit leader, use first device in zone
            if not leader_device_id:
                cur = conn.execute(
                    "SELECT device_id, serial_number FROM devices WHERE zone_id = ? ORDER BY device_id LIMIT 1",
                    (zone_id,)
                )
                dev = cur.fetchone()
                if dev:
                    leader_device_id, leader_serial = dev
                    logger.warning(
                        "Zone %s ('%s') has no leader assigned; falling back to device %s (%s)",
                        zone_id, zone_name, leader_device_id, leader_serial
                    )
                else:
                    logger.warning("Zone %s ('%s') has no devices; skipping", zone_id, zone_name)
                    errors.append({'zone_id': zone_id, 'zone_name': zone_name, 'error': 'No devices in zone'})
                    continue

            if zone_type == 'HEATING' or heating_enabled is False:
                # 0 = OFF, 1 = HEAT (when heating_enabled is False always switch to OFF regardless of zone type)
                char_updates['target_heating_cooling_state'] = 1 if heating_enabled else 0
            else:
                # Zone type can be 'AIR_CONDITIONING' (or other none HEATING) so we need to kwown which mode to return to
                # get last mode from device_state_history if available, otherwise default to HEAT (0 = OFF, 1 = HEAT, 2 = COOL)
                char_updates['target_heating_cooling_state'] = tado_api.state_manager.get_last_active_heating_mode(leader_device_id)

            # Apply optimistic state for immediate UI feedback
            tado_api.state_manager.set_optimistic_state(
                leader_device_id,
                {'target_heating_cooling_state': char_updates['target_heating_cooling_state']}
            )

            try:
                await tado_api.set_device_characteristics(leader_device_id, char_updates)
                mode = MODE_LABELS.get(char_updates['target_heating_cooling_state'], f"UNKNOWN({char_updates['target_heating_cooling_state']})")
                logger.info("Zone %s (%s): heating mode=%s via local bridge", zone_id, zone_name, mode)
                results.append({
                    'success': True,
                    'zone_id': zone_id,
                    'zone_name': zone_name,
                    'leader_device_id': leader_device_id,
                    'leader_serial': leader_serial,
                    'mode': mode,
                    'applied': {'target_temperature': None, 'heating_enabled': heating_enabled}
                })
            except Exception as e:
                logger.error("Failed to control zone %s (%s): %s", zone_id, zone_name, e)
                errors.append({'zone_id': zone_id, 'zone_name': zone_name, 'error': str(e)})
        conn.close()

        return {
            'success': len(errors) == 0,
            'count': len(results),
            'error_count': len(errors),
            'handling': 'local_handling',
            'applied': {
                'target_temperature': None,
                'heating_enabled': heating_enabled
            },
            'zones': results,
            'errors': errors
        }

    @app.get("/zones/{zone_id}", tags=["Zones"])
    async def get_zone(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """
        Get zone level information

        Returns zone-level information:
        - Current temperature (°C and °F)
        - Current humidity (%)
        - Target temperature (°C and °F)
        - Mode (0=Off, 1=Heat) - TargetHeatingCoolingState
        - Currently heating (0=Off, 1=Heating, 2=Cooling) - CurrentHeatingCoolingState

        Note: Mode values depend on device capabilities. Heating-only devices typically
        support 0 (Off) and 1 (Heat). Devices with cooling may support additional values.

        For individual device details, use /thermostats or /devices endpoints.

        Note: For zones where the leader is a circuit driver (e.g., RU02 controlling
        multiple rooms), the "cur_heating" status reflects the actual heating
        state from radiator valves in the zone, not the circuit driver state.
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        zones = []

        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")

        # Use cached zone info (no DB query)
        # Sort by order_id (treating None as 999, but 0 is valid), then by name
        zone_info = tado_api.state_manager.zone_cache[zone_id]

        name = zone_info['name']
        leader_device_id = zone_info['leader_device_id']
        order_id = zone_info['order_id']
        leader_serial = zone_info['leader_serial']
        leader_type = zone_info['leader_type']
        zone_type = zone_info['zone_type']
        is_circuit_driver = zone_info['is_circuit_driver']
        tado_zone_id = zone_info['tado_zone_id']
        window_open_time = zone_info['window_open_time']
        window_rest_time = zone_info['window_rest_time']

        # Get device count for this zone (quick loop through device cache)
        device_count = sum(
                            1 for dev_info in tado_api.state_manager.device_info_cache.values()
                            if dev_info.get('zone_id') == zone_id
                        )

        # Get zone state from leader (with optimistic updates for UI responsiveness)
        # Note: Individual devices always show real state. Only zone aggregation uses optimistic state.
        zone_state = None
        if leader_device_id:
            zone_state = tado_api.state_manager.get_state_with_optimistic(leader_device_id)

        # If no leader state, try first device in zone
        if not zone_state:
            for dev_id, dev_info in tado_api.state_manager.device_info_cache.items():
                if dev_info.get('zone_id') == zone_id:
                    zone_state = tado_api.state_manager.get_state_with_optimistic(dev_id)
                    break

        # Build zone summary state from zone leader:
        # - All values (temp, humidity, target_temp, mode) come from zone leader (with optimistic updates)
        # - Exception: cur_heating for circuit drivers with other devices uses radiator valve state
        if zone_state:
            current_temp = zone_state.get('current_temperature')
            humidity = zone_state.get('humidity')
            target_temp = zone_state.get('target_temperature')
            target_heating_cooling_state = zone_state.get('target_heating_cooling_state', 0)
            window_open = (zone_state.get('window') == 1)

            # Mode: Always from zone leader's target_heating_cooling_state (with optimistic updates)
            mode = target_heating_cooling_state

            # Currently heating: From zone leader, EXCEPT for circuit drivers with other devices
            cur_heating = 0
            if is_circuit_driver:
                # Circuit driver - check if there are other devices (radiator valves) in zone
                other_devices = [
                        dev_id for dev_id, dev_info in tado_api.state_manager.device_info_cache.items()
                        if dev_info.get('zone_id') == zone_id and not dev_info.get('is_circuit_driver')
                    ]

                if other_devices:
                    # Circuit driver WITH other devices - use radiator valve heating state (real state)
                    for dev_id in other_devices:
                        dev_state = tado_api.state_manager.get_current_state(dev_id)
                        if dev_state and dev_state.get('current_heating_cooling_state') == 1:
                            cur_heating = 1
                            break
                else:
                    # Circuit driver ALONE in zone - use its own heating state
                    cur_heating = 1 if zone_state.get('current_heating_cooling_state') == 1 else 0
            else:
                # Regular zone leader (not circuit driver) - use its heating state
                cur_heating = 1 if zone_state.get('current_heating_cooling_state') == 1 else 0

            # Convert temperatures to Fahrenheit
            cur_temp_f = round(current_temp * 9/5 + 32, 1) if current_temp is not None else None
            target_temp_f = round(target_temp * 9/5 + 32, 1) if target_temp is not None else None

            state_summary = {
                'cur_temp_c': current_temp,
                'cur_temp_f': cur_temp_f,
                'hum_perc': humidity,
                'target_temp_c': target_temp,
                'target_temp_f': target_temp_f,
                'mode': mode,
                'cur_heating': cur_heating,
                'window_open': window_open,
                **_build_valve_fields(
                    tado_api,
                    zone_id,
                    cur_heating,
                    current_temp,
                    target_temp,
                    zone_state.get('valve_position'),
                ),
            }
        else:
            state_summary = {
                'cur_temp_c': None,
                'cur_temp_f': None,
                'hum_perc': None,
                'target_temp_c': None,
                'target_temp_f': None,
                'mode': 0,
                'cur_heating': 0,
                'window_open': None,
                'estimated_valve_position': 0,
                'cloud_valve_position': zone_info.get('cloud_valve_position'),
                'cloud_valve_updated_at': zone_info.get('cloud_valve_updated_at'),
            }

        is_sched_enabled = False
        sched_blocks_count = 0
        scheduler = getattr(tado_api, 'scheduler', None)
        if scheduler and hasattr(scheduler, 'get_zone_schedule'):
            try:
                res = scheduler.get_zone_schedule(zone_id)
                if isinstance(res, dict):
                    is_sched_enabled = bool(res.get('enabled', False))
                    blocks = res.get('blocks', [])
                    sched_blocks_count = len(blocks) if isinstance(blocks, list) else 0
            except Exception as e:
                logger.debug(f"Could not fetch schedule for zone {zone_id}: {e}")

        zone = {
            'zone_id': zone_id,
            'name': name,
            'uuid': zone_info.get('uuid'),
            'leader_device_id': leader_device_id,
            'leader_serial': leader_serial,
            'leader_type': leader_type,
            'zone_type': zone_type,
            'tado_zone_id': tado_zone_id,
            'is_circuit_driver': bool(is_circuit_driver),
            'order_id': order_id,
            'device_count': device_count,
            'window_open_time': window_open_time,
            'window_rest_time': window_rest_time,
            'min_temp': MIN_TARGET_TEMPERATURE,
            'max_temp': MAX_TARGET_TEMPERATURE,
            'local_schedule_enabled': is_sched_enabled,
            'local_schedule_blocks': sched_blocks_count,
            'control_source': 'local' if is_sched_enabled else 'tado_cloud',
            'state': state_summary
        }

        # Get home info if cloud API is available and authenticated
        homes = []
        override_home_name = os.getenv('TADO_HOME_NAME') or os.getenv('HOME_NAME')
        if hasattr(tado_api, 'cloud_api') and tado_api.cloud_api and tado_api.cloud_api.is_authenticated():
            try:
                home_data = await tado_api.cloud_api.get_home_info()
                if home_data:
                    home_name = override_home_name if override_home_name else home_data.get('name')
                    homes.append({
                        'id': home_data.get('id'),
                        'name': home_name
                    })
            except Exception as e:
                logger.debug(f"Could not fetch home info: {e}")

        if not homes and override_home_name:
            homes.append({
                'id': 1,
                'name': override_home_name
            })

        # Add home_id reference to each zone (from first/only home for now)
        home_id = homes[0]['id'] if homes else None
        for zone in zones:
            zone['home_id'] = home_id

        return {
            'home': homes[0] if homes else None,
            'zone': zone,
        }

    @app.post("/zones", tags=["Zones"])
    async def create_zone(
                    name: str,
                    leader_device_id: Optional[int] = None,
                    order_id: Optional[int] = None,
                    api_key: Optional[str] = Depends(get_api_key)
                ):
        """Create a new zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        conn = sqlite3.connect(tado_api.state_manager.db_path)
        cursor = conn.execute("""
            INSERT INTO zones (name, leader_device_id, order_id)
            VALUES (?, ?, ?)
        """, (name, leader_device_id, order_id))
        zone_id = cursor.lastrowid
        conn.commit()
        conn.close()

        # Reload device cache to pick up zone info
        tado_api.state_manager._load_device_cache()

        return {'zone_id': zone_id, 'name': name}

    @app.put("/zones/{zone_id}", tags=["Zones"])
    async def update_zone(
                zone_id: int,
                name: Optional[str] = None,
                leader_device_id: Optional[int] = None,
                order_id: Optional[int] = None,
                api_key: Optional[str] = Depends(get_api_key)
            ):
        """Update a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        updates = []
        params = []
        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if leader_device_id is not None:
            updates.append("leader_device_id = ?")
            params.append(leader_device_id)
        if order_id is not None:
            updates.append("order_id = ?")
            params.append(order_id)

        if not updates:
            raise HTTPException(status_code=400, detail="No updates provided")

        conn = sqlite3.connect(tado_api.state_manager.db_path)
        params.append(zone_id)
        conn.execute(f"UPDATE zones SET {', '.join(updates)} WHERE zone_id = ?", params)
        updated = (conn.total_changes > 0)
        conn.commit()
        conn.close()

        if not updated:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found or no changes made")

        # Reload device cache
        tado_api.state_manager._load_device_cache()

        return {'zone_id': zone_id, 'updated': updated}

    @app.post("/zones/{zone_id}/set", tags=["Zones"])
    async def set_zone(
                zone_id: int,
                temperature: Optional[float] = None,
                heating_enabled: Optional[bool] = None,
                no_implicit_mode: Optional[bool] = False,
                heating_mode: Optional[int] = None,
                persistant: Optional[bool] = False,
                persistent: Optional[bool] = None,
                duration_minutes: Optional[int] = None,
                until_next_block: Optional[bool] = False,
                presence_aware: Optional[bool] = None,
                skip_redundant: bool = False,
                api_key: Optional[str] = Depends(get_api_key)
             ):
        """
        Control a zone's heating via its leader device.

        Args:
            zone_id: Zone ID to control
            temperature: Target temperature in °C (-1, 0, or 5-30).
                        - -1 = resume schedule/auto mode (to last know heating mode HEAT/COOL without changing target temp)
                        - 0 = disable heating (without changing target temp)
                        - >= 5 = set temperature and enable heating
            heating_enabled: Enable/disable heating mode (true/false) TRUE return to last know heating mode (heat/cool) false turn off heating.
            heating_mode: 0=OFF, 1=HEAT, 2=COOL (if supported by devices in zone). Overrides heating_enabled if given.
            no_implicit_mode: If true, disable smart defaults (temperature values won't auto-enable/disable heating)
            persistant: If true, only valid for temperature=0 or temperature=-1 else ignored. If true, a Cloud API command will be sent to
                        enable/disable the SMART schedule for unlimited time. This will cost a cloud API call and requires the cloud API to be enabled and authenticated.
                        If false, a temporary overlay will be applied that will automatically expire according the Tado App setting.

        Returns:
            Success status and applied values

        Notes:
            - Smart defaults:
              - temperature = -1 implies heating_enabled=true (resume schedule)
              - temperature = 0 implies heating_enabled=false (off)
              - temperature >= 5°C <= 30°C implies heating_enabled=true
            - Explicitly set heating_enabled to override smart defaults
            - Commands are sent to the zone's leader device
            - The leader propagates changes to other devices as needed
            - heating_enabled controls the heat/cool mode (OFF=0, HEAT=1/COOL=2 depending on last active mode)
            - Both temperature=0 and temperature=-1 preserve the stored target temperature
            - This allows temporary on/off control without affecting your schedule
            - temperature=-1 is useful for automation: turn on without changing schedule (with persistant=true to stop temporaryoverlay stop and SMART schedule)
            - temperature=0 is useful for "away mode": turn off but remember setpoint (with persistant=true to set overlay forever until manually turned back on)
        """
        # Log the incoming request
        if persistent is not None:
            # Keep the historical misspelling for backwards compatibility while
            # accepting the correctly spelled parameter for new integrations.
            if persistant not in (False, persistent):
                raise HTTPException(status_code=400, detail="Use either persistent or persistant, not conflicting values")
            persistant = persistent

        logger.info(f"POST /zones/{zone_id}/set temperature={temperature} heating_enabled={heating_enabled} heating_mode={heating_mode} no_implicit_mode={no_implicit_mode} persistent={persistant}")

        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        if not tado_api.pairing:
            raise HTTPException(status_code=503, detail="Bridge not connected")

        # Validate temperature range first
        if temperature is not None:
            if temperature < -1.0 or temperature > MAX_TARGET_TEMPERATURE:
                raise HTTPException(status_code=400, detail="Temperature must be -1 (resume), 0 (off), or between 5 and 30°C")
            if temperature > 0 and temperature < MIN_TARGET_TEMPERATURE:
                raise HTTPException(status_code=400, detail="Temperature must be -1, 0, or between 5 and 30°C")

        if temperature is None and heating_enabled is None and heating_mode is None:
            raise HTTPException(status_code=400, detail="At least the temp or heating mode should be given")

        resolved_temperature = temperature
        if heating_mode is None:
            resolved_heating_enabled = heating_enabled
        else:
            resolved_heating_enabled = None

        if temperature == -1:
            if heating_enabled is False or heating_mode == 0:
                raise HTTPException(status_code=400, detail="Can not switch on and off heating with one call")
            resolved_temperature = None
            if heating_mode is None:
                resolved_heating_enabled = True
        elif temperature == 0:
            if heating_enabled is True or heating_mode in (1, 2):
                raise HTTPException(status_code=400, detail="Can not switch on and off heating with one call")
            resolved_temperature = None
            if heating_mode is None:
                resolved_heating_enabled = False
        elif temperature is not None and temperature >= MIN_TARGET_TEMPERATURE:
            if heating_enabled is None and heating_mode is None and no_implicit_mode is False:
                resolved_heating_enabled = True

        # Get zone info
        conn = sqlite3.connect(tado_api.state_manager.db_path)
        cursor = conn.execute("""
            SELECT z.name, z.leader_device_id, d.serial_number, z.tado_zone_id, z.zone_type
            FROM zones z
            LEFT JOIN devices d ON z.leader_device_id = d.device_id
            WHERE z.zone_id = ?
        """, (zone_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")

        zone_name, leader_device_id, leader_serial, tado_zone_id, zone_type = row

        if not leader_device_id:
            # No explicit leader assigned - fall back to the first device in the zone
            conn = sqlite3.connect(tado_api.state_manager.db_path)
            cur = conn.execute(
                """
                SELECT device_id, serial_number, name
                FROM devices
                WHERE zone_id = ?
                ORDER BY device_id
                LIMIT 1
                """,
                (zone_id,)
            )
            dev = cur.fetchone()
            conn.close()

            if dev:
                leader_device_id = dev[0]
                leader_serial = dev[1]
                logger.warning(
                    "Zone %s ('%s') has no leader assigned; falling back to device %s (%s)",
                    zone_id, zone_name, leader_device_id, leader_serial
                )
            else:
                raise HTTPException(status_code=400, detail=f"Zone '{zone_name}' has no leader device assigned")

        # Persistent handling only applies to on/off mode changes without temperature updates
        use_cloud_persistant_call = (
            persistant is True and
            resolved_temperature is None and
            resolved_heating_enabled is not None
        )

        if use_cloud_persistant_call:
            cloud_api = getattr(tado_api, 'cloud_api', None)
            if not cloud_api:
                raise HTTPException(status_code=503, detail="Persistent mode requires cloud API to be enabled")
            if not cloud_api.is_authenticated():
                raise HTTPException(status_code=401, detail="Persistent mode requires cloud API authentication")
            if not tado_zone_id:
                raise HTTPException(status_code=400, detail="Zone is missing tado_zone_id required for cloud control")

            try:
                if resolved_heating_enabled:
                    cloud_result = await cloud_api._switch_zones_to_smartschedule([tado_zone_id])
                else:
                    cloud_result = await cloud_api._switch_zones_persistant_off([tado_zone_id])

                if cloud_result is None:
                    raise HTTPException(status_code=502, detail="Cloud API command failed")

                logger.info(f"Zone {zone_id} ({zone_name}): smart-schedule={resolved_heating_enabled} via Cloud API")

                return {
                    'success': True,
                    'zone_id': zone_id,
                    'zone_name': zone_name,
                    'leader_device_id': leader_device_id,
                    'leader_serial': leader_serial,
                    'handling': 'cloud_call',
                    'applied': {
                        'target_temperature': resolved_temperature,
                        'heating_enabled': resolved_heating_enabled,
                        'persistant': use_cloud_persistant_call
                    }
                }
            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"Failed cloud control for zone {zone_id}: {e}")
                raise HTTPException(status_code=500, detail=f"Failed to set persistent cloud control: {str(e)}")

        # Clamp target temperature against per-zone min/max limits if configured
        skills = getattr(tado_api, 'skills_manager', None)
        if resolved_temperature is not None and skills and hasattr(skills, 'clamp_temperature_for_zone'):
            clamped_t, clamp_reason = skills.clamp_temperature_for_zone(zone_id, float(resolved_temperature))
            if clamp_reason:
                logger.info(f"Zone {zone_id} ({zone_name}): {resolved_temperature}°C {clamp_reason}")
                resolved_temperature = clamped_t

        # Build characteristic updates
        char_updates = {}

        if resolved_temperature is not None:
            char_updates['target_temperature'] = resolved_temperature

        if heating_mode is not None:
            # heating_mode overrides heating_enabled if given
            if zone_type == 'HEATING':
                if heating_mode in (0, 1):
                    char_updates['target_heating_cooling_state'] = heating_mode
                else:
                    raise HTTPException(status_code=400, detail="Invalid heating_mode value. Must be 0 (OFF) or 1 (HEAT)")
            elif heating_mode in (0, 1, 2):
                char_updates['target_heating_cooling_state'] = heating_mode
            else:
                raise HTTPException(status_code=400, detail="Invalid heating_mode value. Must be 0 (OFF), 1 (HEAT) or 2 (COOL)")
        else:
            if resolved_heating_enabled is not None:
                if zone_type == 'HEATING' or resolved_heating_enabled is False:
                    # 0 = OFF, 1 = HEAT, when resolved_heating_enabled is False always switch to OFF regardless of zone type
                    char_updates['target_heating_cooling_state'] = 1 if resolved_heating_enabled else 0
                else:
                    # Zone type can be 'AIR_CONDITIONING' (other none HEATING) so when need to kwown which mode to return to
                    # get last mode from device_state_history if available, otherwise default to HEAT (0 = OFF, 1 = HEAT, 2 = COOL)
                    char_updates['target_heating_cooling_state'] = tado_api.state_manager.get_last_active_heating_mode(leader_device_id)

        if not char_updates:
            raise HTTPException(status_code=400, detail="No control parameters provided")

        # Log what we're changing (single summary line)
        changes = []
        resolved_mode = None
        if 'target_temperature' in char_updates:
            changes.append(f"temperature={char_updates['target_temperature']}°C")
        if 'target_heating_cooling_state' in char_updates:
            resolved_mode = MODE_LABELS.get(
                char_updates['target_heating_cooling_state'],
                f"UNKNOWN({char_updates['target_heating_cooling_state']})"
            )
            changes.append(f"mode={resolved_mode}")
        logger.info(f"Zone {zone_id} ({zone_name}): {', '.join(changes)}")

        # Action Guard / Redundant-Suppress when caller opts in
        if (
            skip_redundant
            and temperature != -1
            and hasattr(tado_api, 'should_suppress_redundant_write')
            and tado_api.should_suppress_redundant_write(leader_device_id, char_updates) is True
        ):
            return {
                'success': True,
                'zone_id': zone_id,
                'zone_name': zone_name,
                'leader_device_id': leader_device_id,
                'leader_serial': leader_serial,
                'handling': 'suppressed_redundant',
                'applied': {
                    'target_temperature': resolved_temperature,
                    'heating_enabled': resolved_heating_enabled,
                    'heating_mode': resolved_mode,
                    'persistant': use_cloud_persistant_call
                }
            }

        # Apply optimistic state prediction for immediate UI feedback
        optimistic_state = {}
        if 'target_temperature' in char_updates:
            optimistic_state['target_temperature'] = char_updates['target_temperature']
        if 'target_heating_cooling_state' in char_updates:
            optimistic_state['target_heating_cooling_state'] = char_updates['target_heating_cooling_state']

        if optimistic_state:
            tado_api.state_manager.set_optimistic_state(leader_device_id, optimistic_state)
            logger.debug(
                "Zone %s: Applied optimistic state prediction: %s",
                zone_id, optimistic_state
            )

        # Set the characteristics on the leader device
        try:
            await tado_api.set_device_characteristics(leader_device_id, char_updates)

            # Update timed / until-next-block / resume overrides on local scheduler
            scheduler = getattr(tado_api, 'scheduler', None)
            override_info = None
            if scheduler:
                if temperature == -1 and hasattr(scheduler, 'clear_manual_override'):
                    scheduler.clear_manual_override(zone_id)
                    if hasattr(scheduler, 'evaluate_zone'):
                        await scheduler.evaluate_zone(zone_id, force=True)
                elif (until_next_block or (duration_minutes is not None and duration_minutes > 0)) and hasattr(scheduler, 'set_manual_override'):
                    eff_temp = resolved_temperature if resolved_temperature is not None else (
                        (tado_api.state_manager.get_current_state(leader_device_id) or {}).get('target_temperature') or 20.0
                    )
                    eff_mode = char_updates.get('target_heating_cooling_state', 1)
                    override_info = scheduler.set_manual_override(
                        zone_id=zone_id,
                        target_temperature=float(eff_temp),
                        heating_mode=int(eff_mode),
                        override_type='until_next_block' if until_next_block else 'timed',
                        duration_minutes=None if until_next_block else int(duration_minutes),
                        presence_aware=presence_aware,
                    )

            return {
                'success': True,
                'zone_id': zone_id,
                'zone_name': zone_name,
                'leader_device_id': leader_device_id,
                'leader_serial': leader_serial,
                'override': override_info,
                'applied': {
                    'target_temperature': resolved_temperature,
                    'heating_enabled': resolved_heating_enabled,
                    'heating_mode': resolved_mode,
                    'persistant': use_cloud_persistant_call
                }
            }

        except Exception as e:
            logger.error(f"Failed to control zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to set zone control: {str(e)}")

    @app.post("/zones/{zone_id}/windowtimeouts", tags=["Zones"])
    async def set_zone_window_timeouts(
                zone_id: int,
                window_open_time: Optional[int] = None,
                window_rest_time: Optional[int] = None,
                api_key: Optional[str] = Depends(get_api_key)
            ):
        """
        Set the open window timeout for a specific zone.
        Args:
            window_open_time: window open timeout in minutes (1-480, or -1 to reset to default: 30)
            window_rest_time: window rest timeout in minutes (1-480, or -1 to reset to default: 15)

        Returns:
            Success status and applied values
        """
        # Log the incoming request
        logger.info(f"POST /zones/{zone_id}/set window_open_time={window_open_time} window_rest_time={window_rest_time}")

        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        if not tado_api.pairing:
            raise HTTPException(status_code=503, detail="Bridge not connected")

        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")

        # Apply smart defaults
        if window_open_time is None and window_rest_time is None:
            raise HTTPException(status_code=400, detail="No control parameters provided")

        updates = []
        params = []

        if window_open_time is not None:
            if window_open_time < -1 or window_open_time > 480:
                raise HTTPException(status_code=400, detail="window_open_time must be between 1 and 480 minutes, or -1 to reset to default")
            updates.append("window_open_time = ?")
            params.append(int(window_open_time) if window_open_time > 0 else 30)

        if window_rest_time is not None:
            if window_rest_time < -1 or window_rest_time > 480:
                raise HTTPException(status_code=400, detail="window_rest_time must be between 1 and 480 minutes, or -1 to reset to default")
            updates.append("window_rest_time = ?")
            params.append(int(window_rest_time) if window_rest_time > 0 else 15)

        # Update the zone's window timeout settings in the database
        params.append(zone_id)
        conn = sqlite3.connect(tado_api.state_manager.db_path)
        conn.execute(f"UPDATE zones SET {', '.join(updates)} WHERE zone_id = ?", params)
        conn.commit()
        conn.close()

        # Reload zone cache
        tado_api.state_manager._load_zone_cache()

        return {'zone_id': zone_id, 'updated': True}

    @app.post("/zones/{zone_id}/identify", tags=["Zones"])
    async def identify_zone(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Trigger physical identify (blink display) for all devices in a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        try:
            results = await tado_api.identify_zone(zone_id)
            return {"status": "ok", "zone_id": zone_id, "devices": results}
        except Exception as e:
            logger.error(f"Error identifying zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    async def _apply_zone_boost(tado_api, zone_id: int, req: ZoneBoostRequest) -> Dict[str, Any]:
        """Helper to apply a timed boost or until-next-block override to a single zone."""
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")

        skills = getattr(tado_api, 'skills_manager', None)
        target_t = float(req.temperature)
        if skills and hasattr(skills, 'clamp_temperature_for_zone'):
            target_t, _ = skills.clamp_temperature_for_zone(zone_id, target_t)

        await tado_api.set_zone_temperature(zone_id, target_t, heating_enabled=True)
        scheduler = getattr(tado_api, 'scheduler', None)
        override_info = None
        if scheduler and hasattr(scheduler, 'set_manual_override'):
            if req.until_next_block:
                ov_type, dur = "until_next_block", None
            elif req.permanent:
                ov_type, dur = "manual", None
            else:
                ov_type, dur = "boost", (req.duration_minutes or 30)
            override_info = scheduler.set_manual_override(
                zone_id=zone_id,
                target_temperature=target_t,
                heating_mode=req.heating_mode,
                override_type=ov_type,
                duration_minutes=dur,
                presence_aware=req.presence_aware,
            )
        return {"success": True, "zone_id": zone_id, "temperature": target_t, "override": override_info}

    @app.post("/zones/boost", tags=["Zones"])
    async def boost_all_zones(req: ZoneBoostRequest, api_key: Optional[str] = Depends(get_api_key)):
        """Boost or apply a timed override to all heating zones."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if not tado_api.pairing:
            raise HTTPException(status_code=503, detail="Bridge not connected")
        results = []
        for zid, zinfo in tado_api.state_manager.zone_cache.items():
            if (zinfo.get('zone_type') or 'HEATING') == 'HEATING':
                results.append(await _apply_zone_boost(tado_api, zid, req))
        return {"success": True, "boosted_count": len(results), "results": results}

    @app.post("/zones/override/cancel", tags=["Zones"])
    async def cancel_all_zone_overrides(api_key: Optional[str] = Depends(get_api_key)):
        """Cancel all active manual/boost overrides and resume local schedules."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        scheduler = getattr(tado_api, 'scheduler', None)
        cancelled = []
        if scheduler and hasattr(scheduler, 'get_all_manual_overrides'):
            for zid in list(scheduler.get_all_manual_overrides().keys()):
                scheduler.clear_manual_override(zid)
                await scheduler.evaluate_zone(zid, force=True)
                cancelled.append(zid)
        return {"success": True, "cancelled_zones": cancelled}

    @app.post("/zones/{zone_id}/boost", tags=["Zones"])
    async def boost_zone(zone_id: int, req: ZoneBoostRequest, api_key: Optional[str] = Depends(get_api_key)):
        """Boost a zone or apply a timed / until-next-block override."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if not tado_api.pairing:
            raise HTTPException(status_code=503, detail="Bridge not connected")
        return await _apply_zone_boost(tado_api, zone_id, req)

    @app.post("/zones/{zone_id}/override/cancel", tags=["Zones"])
    async def cancel_zone_override(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Cancel active boost/override for a zone and immediately resume schedule."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        scheduler = getattr(tado_api, 'scheduler', None)
        cleared = False
        if scheduler and hasattr(scheduler, 'clear_manual_override'):
            cleared = scheduler.clear_manual_override(zone_id)
            await scheduler.evaluate_zone(zone_id, force=True)
        return {"success": True, "zone_id": zone_id, "cleared": cleared}

    @app.get("/zones/{zone_id}/limits", tags=["Zones"])
    async def get_zone_limits(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Get configured min/max temperature limits and child lock status for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_zone_limits'):
            return {"zone_id": zone_id, "min_temp": None, "max_temp": None, "child_lock": False}
        return skills.get_zone_limits(zone_id)

    @app.post("/zones/{zone_id}/limits", tags=["Zones"])
    async def update_zone_limits(zone_id: int, req: ZoneLimitsRequest, api_key: Optional[str] = Depends(get_api_key)):
        """Set per-zone min/max temperature limits and optional hardware child lock."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'set_zone_limits'):
            raise HTTPException(status_code=501, detail="Zone limits not supported")

        prev = skills.get_zone_limits(zone_id)
        try:
            updated = skills.set_zone_limits(
                zone_id,
                min_temp=req.min_temp,
                max_temp=req.max_temp,
                child_lock=req.child_lock,
                clear_min=req.clear_min,
                clear_max=req.clear_max,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # Clamp active zone target immediately if outside the new bounds
        zinfo = tado_api.state_manager.zone_cache.get(zone_id, {})
        leader_id = zinfo.get('leader_device_id')
        if leader_id and tado_api.pairing:
            cur_state = tado_api.state_manager.get_current_state(leader_id) or {}
            cur_target = cur_state.get('target_temperature')
            if cur_target is not None:
                await skills.enforce_zone_temperature_limits(zone_id, cur_target)

        # Apply hardware Child Lock via Tado Cloud API if toggled and Cloud is authenticated
        cloud_applied = None
        if req.child_lock is not None and req.child_lock != prev.get('child_lock'):
            cloud_api = getattr(tado_api, 'cloud_api', None)
            if cloud_api and cloud_api.is_authenticated() and hasattr(cloud_api, 'set_device_child_lock'):
                serials = [
                    dinfo.get('serial_number')
                    for dinfo in tado_api.state_manager.device_info_cache.values()
                    if dinfo.get('zone_id') == zone_id and dinfo.get('serial_number')
                ]
                results = [await cloud_api.set_device_child_lock(s, bool(req.child_lock)) for s in serials]
                cloud_applied = bool(results) and all(results)
            else:
                cloud_applied = False

        return {**updated, "cloud_child_lock_applied": cloud_applied}

    @app.get("/zones/{zone_id}/external", tags=["Zones"])
    async def get_zone_external_sensors(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Get opt-in external window/temperature sensor configuration for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_zone_external_config'):
            raise HTTPException(status_code=501, detail="External sensors not supported")
        return skills.get_zone_external_config(zone_id)

    @app.post("/zones/{zone_id}/external/config", tags=["Zones"])
    async def update_zone_external_sensors(
        zone_id: int,
        req: ExternalSensorsConfigRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Configure opt-in external window contact and room temperature sensor for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'set_zone_external_config'):
            raise HTTPException(status_code=501, detail="External sensors not supported")
        return skills.set_zone_external_config(
            zone_id,
            ext_window_enabled=req.ext_window_enabled,
            ext_window_sensor=req.ext_window_sensor,
            window_open_delay_s=req.window_open_delay_s,
            window_close_delay_s=req.window_close_delay_s,
            window_max_timeout_m=req.window_max_timeout_m,
            ext_temp_enabled=req.ext_temp_enabled,
            ext_temp_sensor=req.ext_temp_sensor,
            temp_threshold_c=req.temp_threshold_c,
            temp_cooldown_m=req.temp_cooldown_m,
            apply_offset_to_cloud=req.apply_offset_to_cloud,
            valve_control_mode=req.valve_control_mode,
        )

    @app.get("/zones/{zone_id}/presence", tags=["Zones"])
    async def get_zone_presence(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Get per-room presence override and Guest Mode exemption for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_zone_presence'):
            raise HTTPException(status_code=501, detail="Zone presence not supported")
        return skills.get_zone_presence(zone_id)

    @app.post("/zones/{zone_id}/presence", tags=["Zones"])
    async def set_zone_presence(
        zone_id: int,
        req: ZonePresenceRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Update per-room presence override ('follow_home', 'occupied', 'unoccupied') or guest exemption."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'set_zone_presence'):
            raise HTTPException(status_code=501, detail="Zone presence not supported")
        try:
            return await skills.set_zone_presence(
                zone_id,
                presence_mode=req.presence_mode,
                guest_exempt=req.guest_exempt,
                unoccupied_temp=req.unoccupied_temp,
                clear_unoccupied_temp=req.clear_unoccupied_temp,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/zones/{zone_id}/external/window", tags=["Zones"])
    async def report_zone_external_window(
        zone_id: int,
        req: ExternalWindowEventRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Handle opt-in external window/door contact open/close event for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'handle_external_window_event'):
            raise HTTPException(status_code=501, detail="External sensors not supported")
        return await skills.handle_external_window_event(
            zone_id,
            is_open=req.is_open,
            sensor_name=req.sensor_name,
            skip_delay=req.skip_delay,
        )

    @app.post("/zones/{zone_id}/external/temperature", tags=["Zones"])
    async def report_zone_external_temperature(
        zone_id: int,
        req: ExternalTempReadingRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Feed opt-in external room sensor reading to compute/write TRV temperature offset."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        if zone_id not in tado_api.state_manager.zone_cache:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'handle_external_temperature_reading'):
            raise HTTPException(status_code=501, detail="External sensors not supported")
        return await skills.handle_external_temperature_reading(
            zone_id,
            external_temp=req.external_temp,
            sensor_name=req.sensor_name,
        )

    @app.get("/zones/{zone_id}/schedule", tags=["Schedules"])
    async def get_zone_schedule(
        zone_id: int,
        schedule_type: str = "home",
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Get local schedule configuration and blocks ('home' or 'away') for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        scheduler = getattr(tado_api, 'scheduler', None)
        if not scheduler:
            raise HTTPException(status_code=503, detail="Local scheduler not available")
        try:
            return scheduler.get_zone_schedule(zone_id, schedule_type=schedule_type)
        except Exception as e:
            logger.error(f"Error getting schedule for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/zones/{zone_id}/schedule", tags=["Schedules"])
    async def save_zone_schedule(
        zone_id: int,
        request: ScheduleSaveRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Save local schedule blocks ('home' or 'away') and/or enabled state for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        scheduler = getattr(tado_api, 'scheduler', None)
        if not scheduler:
            raise HTTPException(status_code=503, detail="Local scheduler not available")
        try:
            blocks = [b.dict() for b in request.blocks]
            result = scheduler.save_zone_schedule(
                zone_id,
                blocks,
                enabled=request.enabled,
                schedule_type=request.schedule_type,
                away_schedule_enabled=request.away_schedule_enabled,
            )
            # If enabled, evaluate immediately so changes take effect
            if result.get("enabled"):
                await scheduler.evaluate_zone(zone_id, force=True)
            return result
        except Exception as e:
            logger.error(f"Error saving schedule for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/zones/{zone_id}/schedule/away/toggle", tags=["Schedules"])
    async def toggle_zone_away_schedule(
        zone_id: int,
        request: ScheduleToggleRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Toggle dedicated Away schedule on/off for a zone."""
        tado_api = get_tado_api()
        scheduler = getattr(tado_api, 'scheduler', None) if tado_api else None
        if not scheduler or not hasattr(scheduler, 'set_zone_away_schedule_enabled'):
            raise HTTPException(status_code=503, detail="Away schedule not available")
        res = scheduler.set_zone_away_schedule_enabled(zone_id, request.enabled)
        if hasattr(scheduler, 'evaluate_zone'):
            await scheduler.evaluate_zone(zone_id, force=True)
        return res

    @app.post("/zones/{zone_id}/schedule/toggle", tags=["Schedules"])
    async def toggle_zone_schedule(
        zone_id: int,
        request: ScheduleToggleRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Toggle local schedule overrule on/off for a zone."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        scheduler = getattr(tado_api, 'scheduler', None)
        if not scheduler:
            raise HTTPException(status_code=503, detail="Local scheduler not available")
        try:
            result = scheduler.set_zone_enabled(zone_id, request.enabled)
            if request.enabled:
                await scheduler.evaluate_zone(zone_id, force=True)
            return result
        except Exception as e:
            logger.error(f"Error toggling schedule for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/schedules", tags=["Schedules"])
    async def get_all_schedules(api_key: Optional[str] = Depends(get_api_key)):
        """Get summary of local schedules across all zones."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        scheduler = getattr(tado_api, 'scheduler', None)
        if not scheduler:
            raise HTTPException(status_code=503, detail="Local scheduler not available")
        try:
            return scheduler.get_all_schedules()
        except Exception as e:
            logger.error(f"Error getting all schedules: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/schedules/profiles", tags=["Schedules"])
    async def list_schedule_profiles(api_key: Optional[str] = Depends(get_api_key)):
        """List all saved multi-zone schedule profiles."""
        tado_api = get_tado_api()
        scheduler = getattr(tado_api, 'scheduler', None) if tado_api else None
        if not scheduler or not hasattr(scheduler, 'list_schedule_profiles'):
            raise HTTPException(status_code=503, detail="Schedule profiles not available")
        return {
            "profiles": scheduler.list_schedule_profiles(),
            "active_profile": scheduler.get_active_schedule_profile(),
        }

    @app.post("/api/schedules/profiles", tags=["Schedules"])
    async def save_schedule_profile(
        request: ScheduleProfileSaveRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Snapshot current schedules across all or selected zones as a named profile."""
        tado_api = get_tado_api()
        scheduler = getattr(tado_api, 'scheduler', None) if tado_api else None
        if not scheduler or not hasattr(scheduler, 'save_schedule_profile'):
            raise HTTPException(status_code=503, detail="Schedule profiles not available")
        try:
            return scheduler.save_schedule_profile(
                name=request.name,
                description=request.description,
                zone_ids=request.zone_ids,
                activate=request.activate,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    async def _apply_profile_and_evaluate(scheduler, profile_id=None, profile_name=None, apply_enabled=True):
        res = scheduler.apply_schedule_profile(
            profile_id=profile_id,
            profile_name=profile_name,
            apply_enabled=apply_enabled,
        )
        for zid in res.get("applied_zones", []):
            await scheduler.evaluate_zone(zid, force=True)
        return res

    @app.post("/api/schedules/profiles/apply", tags=["Schedules"])
    async def apply_schedule_profile_by_body(
        request: ScheduleProfileApplyRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Apply a named schedule profile by profile_id or profile_name."""
        tado_api = get_tado_api()
        scheduler = getattr(tado_api, 'scheduler', None) if tado_api else None
        if not scheduler or not hasattr(scheduler, 'apply_schedule_profile'):
            raise HTTPException(status_code=503, detail="Schedule profiles not available")
        try:
            return await _apply_profile_and_evaluate(
                scheduler,
                profile_id=request.profile_id,
                profile_name=request.profile_name,
                apply_enabled=request.apply_enabled,
            )
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.post("/api/schedules/profiles/{profile_id}/apply", tags=["Schedules"])
    async def apply_schedule_profile_by_id(
        profile_id: int,
        apply_enabled: bool = True,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Apply a saved schedule profile by profile ID."""
        tado_api = get_tado_api()
        scheduler = getattr(tado_api, 'scheduler', None) if tado_api else None
        if not scheduler or not hasattr(scheduler, 'apply_schedule_profile'):
            raise HTTPException(status_code=503, detail="Schedule profiles not available")
        try:
            return await _apply_profile_and_evaluate(
                scheduler, profile_id=profile_id, apply_enabled=apply_enabled
            )
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

    @app.delete("/api/schedules/profiles/{profile_id}", tags=["Schedules"])
    async def delete_schedule_profile(profile_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Delete a named schedule profile."""
        tado_api = get_tado_api()
        scheduler = getattr(tado_api, 'scheduler', None) if tado_api else None
        if not scheduler or not hasattr(scheduler, 'delete_schedule_profile'):
            raise HTTPException(status_code=503, detail="Schedule profiles not available")
        deleted = scheduler.delete_schedule_profile(profile_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Schedule profile not found")
        return {"deleted": True, "profile_id": profile_id}

    # -------------------------------------------------------------------------
    # Skills Endpoints
    # -------------------------------------------------------------------------

    @app.get("/api/skills", tags=["Skills"])
    async def get_skills_list(api_key: Optional[str] = Depends(get_api_key)):
        """Get status and configuration of all local Tado skills."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return {"skills": skills.get_skills()}
        except Exception as e:
            logger.error(f"Error getting skills: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/{skill_id}/toggle", tags=["Skills"])
    async def toggle_skill(
        skill_id: str,
        request: SkillToggleRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Toggle a skill on or off globally."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            if not request.enabled:
                if skill_id == "open_window":
                    for zid in list(getattr(skills, 'window_saved_states', {}).keys()):
                        await skills.restore_open_window(zid)
                elif skill_id == "away_mode" and skills.get_away_status().get("is_away"):
                    await skills.set_away_mode(False)
                elif skill_id == "valve_exercise":
                    batch_task = getattr(skills, 'valve_exercise_batch_task', None)
                    has_active = bool(getattr(skills, 'valve_exercise_active', None))
                    if has_active or (batch_task and not batch_task.done()):
                        await skills.cancel_valve_exercise()
                elif skill_id == "care_protect":
                    skills.heating_start_times.clear()

            return skills.set_skill_enabled(skill_id, request.enabled)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            logger.error(f"Error toggling skill {skill_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/{skill_id}/config", tags=["Skills"])
    async def update_skill_config(
        skill_id: str,
        request: SkillConfigRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Update configuration parameters for a skill."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return skills.update_skill_config(skill_id, request.config)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            logger.error(f"Error updating skill config {skill_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/away", tags=["Skills"])
    async def get_away_mode(api_key: Optional[str] = Depends(get_api_key)):
        """Get current Away Mode status."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return skills.get_away_status()
        except Exception as e:
            logger.error(f"Error getting away status: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/away", tags=["Skills"])
    async def set_away_mode(
        request: AwayModeRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Activate or deactivate Away Mode across all zones."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return await skills.set_away_mode(request.is_away, request.away_temp)
        except Exception as e:
            logger.error(f"Error setting away mode: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/holiday", tags=["Skills"])
    async def get_holiday_mode(api_key: Optional[str] = Depends(get_api_key)):
        """Get current Holiday Mode status and return time."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_holiday_status'):
            raise HTTPException(status_code=503, detail="Holiday mode not available")
        try:
            return skills.get_holiday_status()
        except Exception as e:
            logger.error(f"Error getting holiday status: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/holiday", tags=["Skills"])
    async def set_holiday_mode(
        request: HolidayModeRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Enable or disable Holiday Mode with optional return date/time."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'set_holiday_mode'):
            raise HTTPException(status_code=503, detail="Holiday mode not available")
        try:
            return await skills.set_holiday_mode(
                enabled=request.enabled,
                holiday_temp=request.holiday_temp,
                return_at=request.return_at,
                clear_return_at=request.clear_return_at,
                preheat_minutes=request.preheat_minutes,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error setting holiday mode: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/open_window", tags=["Skills"])
    async def get_active_open_windows(api_key: Optional[str] = Depends(get_api_key)):
        """Get all currently active open windows."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return {"active_windows": skills.get_open_window_status()}
        except Exception as e:
            logger.error(f"Error getting open windows: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/open_window/{zone_id}/cancel", tags=["Skills"])
    async def cancel_zone_open_window(
        zone_id: int,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Manually cancel open window mode and resume heating for a zone."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            await skills.restore_open_window(zone_id)
            return {"zone_id": zone_id, "status": "restored"}
        except Exception as e:
            logger.error(f"Error cancelling open window for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/air_comfort", tags=["Skills"])
    async def get_air_comfort(api_key: Optional[str] = Depends(get_api_key)):
        """Get air comfort and mold risk analysis for all zones."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return {"air_comfort": skills.get_all_air_comfort()}
        except Exception as e:
            logger.error(f"Error getting air comfort: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/diagnostics", tags=["Skills"])
    async def get_care_protect_diagnostics(api_key: Optional[str] = Depends(get_api_key)):
        """Get Care & Protect system diagnostics (heating anomalies and battery states)."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return skills.get_diagnostics()
        except Exception as e:
            logger.error(f"Error getting diagnostics: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/insights", tags=["Skills"])
    async def get_actionable_insights(api_key: Optional[str] = Depends(get_api_key)):
        """Get aggregated Actionable Insights, Health Score (0-100), and 4h staleness diagnostics."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_insights'):
            raise HTTPException(status_code=503, detail="Insights engine not available")
        return skills.get_insights()

    @app.get("/api/skills/guest", tags=["Skills"])
    async def get_guest_mode_status(api_key: Optional[str] = Depends(get_api_key)):
        """Get Guest Mode status and per-zone guest exemptions."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_guest_status'):
            raise HTTPException(status_code=503, detail="Guest mode not available")
        return skills.get_guest_status()

    @app.post("/api/skills/guest", tags=["Skills"])
    async def update_guest_mode(
        request: GuestModeRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Enable or disable Guest Mode (keeps exempted rooms warm even when Away)."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'set_guest_mode'):
            raise HTTPException(status_code=503, detail="Guest mode not available")
        return await skills.set_guest_mode(
            enabled=request.enabled,
            guest_zone_ids=request.guest_zone_ids,
        )

    @app.get("/api/skills/balancing", tags=["Skills"])
    async def get_hydraulic_balancing(api_key: Optional[str] = Depends(get_api_key)):
        """Get hydraulic radiator heating speed comparison across heating rooms."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_hydraulic_balance_report'):
            raise HTTPException(status_code=503, detail="Balancing report not available")
        return skills.get_hydraulic_balance_report()

    @app.get("/api/skills/weather", tags=["Skills"])
    async def get_outdoor_weather(api_key: Optional[str] = Depends(get_api_key)):
        """Get outdoor weather and wall physics settings for Air Comfort v2."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'get_weather_status'):
            raise HTTPException(status_code=503, detail="Weather settings not available")
        return skills.get_weather_status()

    @app.post("/api/skills/weather", tags=["Skills"])
    async def update_outdoor_weather(
        request: OutdoorWeatherRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Update outdoor weather telemetry, Open-Meteo coordinates, or wall physics settings."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills or not hasattr(skills, 'set_outdoor_weather'):
            raise HTTPException(status_code=503, detail="Weather settings not available")
        try:
            res = skills.set_outdoor_weather(
                outdoor_temp=request.outdoor_temp,
                outdoor_humidity=request.outdoor_humidity,
                weather_source=request.weather_source,
                latitude=request.latitude,
                longitude=request.longitude,
                wall_insulation_factor=request.wall_insulation_factor,
                ventilation_ah_threshold=request.ventilation_ah_threshold,
            )
            if request.operative_comfort_enabled is not None:
                skills.update_skill_config("air_comfort", {"operative_comfort_enabled": bool(request.operative_comfort_enabled)})
            if request.fetch_now:
                res = await skills.fetch_open_meteo_weather(
                    latitude=request.latitude, longitude=request.longitude
                )
            return res
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Error updating outdoor weather: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/zones/{zone_id}/hygrothermal", tags=["Skills"])
    async def set_zone_hygrothermal_config(
        zone_id: int,
        request: HygrothermalConfigRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Enable or disable per-zone cold-wall Operative Temperature (+0.5°C) boost."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'set_zone_operative_comp'):
            raise HTTPException(status_code=503, detail="Hygrothermal engine not available")
        return skills.set_zone_operative_comp(zone_id, request.operative_comp_enabled)

    @app.get("/api/energy", tags=["Skills"])
    async def get_energy_report(api_key: Optional[str] = Depends(get_api_key)):
        """Get estimated energy consumption (kWh/m3/cost), active Watt demand, and meter calibration."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'get_energy_report'):
            raise HTTPException(status_code=503, detail="Energy estimator not available")
        return skills.get_energy_report(cache_seconds=0.0)

    @app.post("/api/energy/config", tags=["Skills"])
    async def update_energy_config(
        request: EnergyConfigRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Update tariff unit price, currency, gas conversion, or boiler efficiency."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'update_energy_settings'):
            raise HTTPException(status_code=503, detail="Energy estimator not available")
        return skills.update_energy_settings(
            unit_price=request.unit_price,
            currency=request.currency,
            energy_unit=request.energy_unit,
            kwh_per_m3=request.kwh_per_m3,
            calibration_factor=request.calibration_factor,
            boiler_efficiency=request.boiler_efficiency,
        )

    @app.post("/api/energy/meter", tags=["Skills"])
    async def record_energy_meter_reading(
        request: MeterReadingRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Record a real utility meter reading to auto-calibrate energy estimates."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'add_meter_reading'):
            raise HTTPException(status_code=503, detail="Energy estimator not available")
        try:
            return skills.add_meter_reading(request.meter_value)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.post("/zones/{zone_id}/energy", tags=["Zones"])
    async def set_zone_radiator_watts(
        zone_id: int,
        request: ZoneEnergyWattsRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Configure nominal radiator wattage (W at dT50) for a heating zone."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'set_zone_radiator_watts'):
            raise HTTPException(status_code=503, detail="Energy estimator not available")
        return skills.set_zone_radiator_watts(zone_id, request.radiator_watts)

    @app.get("/api/ventilation", tags=["Skills"])
    async def get_ventilation_status(api_key: Optional[str] = Depends(get_api_key)):
        """Get air-exchange ('Sidst udluftet') tracking status across all zones."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'get_all_ventilation_status'):
            raise HTTPException(status_code=503, detail="Ventilation tracker not available")
        return {"zones": skills.get_all_ventilation_status()}

    @app.post("/zones/{zone_id}/ventilation/aired", tags=["Zones"])
    async def mark_zone_aired_out(
        zone_id: int,
        request: Optional[VentilationMarkRequest] = None,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Mark a room as aired out now and reset its ventilation reminder timer."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'mark_zone_aired'):
            raise HTTPException(status_code=503, detail="Ventilation tracker not available")
        dur = request.duration_minutes if request else 5
        return skills.mark_zone_aired(zone_id, duration_minutes=dur)

    @app.post("/zones/{zone_id}/ventilation/config", tags=["Zones"])
    async def update_zone_ventilation_config(
        zone_id: int,
        request: VentilationConfigRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Configure minimum airing minutes and reminder interval (hours) for a zone."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None) if tado_api else None
        if not skills or not hasattr(skills, 'set_zone_ventilation_config'):
            raise HTTPException(status_code=503, detail="Ventilation tracker not available")
        return skills.set_zone_ventilation_config(
            zone_id,
            min_airing_minutes=request.min_airing_minutes,
            remind_after_hours=request.remind_after_hours,
        )

    @app.get("/api/skills/early_start", tags=["Skills"])
    async def get_early_start_profiles(api_key: Optional[str] = Depends(get_api_key)):
        """Get adaptive Early Start thermal learning profiles for all zones."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return {
                "skill": skills.get_skill("early_start"),
                "profiles": skills.get_all_thermal_profiles(),
            }
        except Exception as e:
            logger.error(f"Error getting early start profiles: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/early_start/learn_history", tags=["Skills"])
    async def learn_all_early_start_history(
        zone_id: Optional[int] = None,
        days: int = 30,
        force: bool = True,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Analyze stored temperature history to learn heating speeds for all or a single zone."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            if force and zone_id is not None:
                skills.reset_zone_thermal_profile(zone_id)
            elif force and zone_id is None:
                for zid in list(skills.get_all_thermal_profiles().keys()):
                    skills.reset_zone_thermal_profile(zid)
            learned = skills.learn_from_history(zone_id=zone_id, days=days, force=force)
            return {
                "learned_sessions": learned,
                "profiles": skills.get_all_thermal_profiles(),
            }
        except Exception as e:
            logger.error(f"Error learning thermal history: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/early_start/{zone_id}", tags=["Skills"])
    async def get_zone_early_start_profile(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Get adaptive Early Start thermal learning profile for a specific zone."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return {"profile": skills.get_zone_thermal_profile(zone_id)}
        except Exception as e:
            logger.error(f"Error getting early start profile for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/early_start/{zone_id}", tags=["Skills"])
    async def update_zone_early_start_profile(
        zone_id: int,
        request: EarlyStartZoneConfigRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Update per-zone Early Start settings (max preheat, adaptive toggle, or rate calibration)."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            profile = skills.update_zone_thermal_config(
                zone_id=zone_id,
                max_preheat_minutes=request.max_preheat_minutes,
                adaptive_enabled=request.adaptive_enabled,
                heating_rate_c_per_hour=request.heating_rate_c_per_hour,
            )
            return {"profile": profile}
        except Exception as e:
            logger.error(f"Error updating early start profile for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/early_start/{zone_id}/reset", tags=["Skills"])
    async def reset_zone_early_start_profile(zone_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Reset learned thermal heating rate and samples for a zone."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            profile = skills.reset_zone_thermal_profile(zone_id)
            return {"profile": profile}
        except Exception as e:
            logger.error(f"Error resetting early start profile for zone {zone_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/skills/valve_exercise", tags=["Skills"])
    async def get_valve_exercise_status(api_key: Optional[str] = Depends(get_api_key)):
        """Get Valve Exercise (summer flush) status and inactivity counters across all zones."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            zones_status = skills.get_all_valve_exercise_status()
            any_active = any(v.get("is_exercising") for v in zones_status.values())
            return {
                "skill": skills.get_skill("valve_exercise"),
                "zones": zones_status,
                "any_active": any_active,
            }
        except Exception as e:
            logger.error(f"Error getting valve exercise status: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/valve_exercise/run", tags=["Skills"])
    async def run_valve_exercise(
        zone_id: Optional[int] = None,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Manually trigger a valve exercise flush for one zone or all heating zones."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return await skills.run_valve_exercise(zone_id=zone_id, trigger="manual")
        except Exception as e:
            logger.error(f"Error running valve exercise: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/api/skills/valve_exercise/cancel", tags=["Skills"])
    async def cancel_valve_exercise(
        zone_id: Optional[int] = None,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Cancel active/queued valve exercises and restore previous zone states."""
        tado_api = get_tado_api()
        skills = getattr(tado_api, 'skills_manager', None)
        if not skills:
            raise HTTPException(status_code=503, detail="Skills manager not available")
        try:
            return await skills.cancel_valve_exercise(zone_id=zone_id)
        except Exception as e:
            logger.error(f"Error cancelling valve exercise: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/devices", tags=["Devices"])
    async def get_devices(api_key: Optional[str] = Depends(get_api_key)):
        """
        Get all registered devices with standardized state.

        Returns all devices (thermostats, valves, bridges, etc.) with:
        - Device metadata (serial, type, zone)
        - Standardized state format
        - Battery status (for battery-powered devices)
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        all_devices = tado_api.state_manager.get_all_devices()

        devices = []
        for device_info in all_devices:
            device_id = device_info['device_id']
            state = tado_api.state_manager.get_current_state(device_id)

            # Build standardized state
            cur_temp_c = state.get('current_temperature')
            target_temp_c = state.get('target_temperature')

            # Determine battery_low from Cloud API (cached in device_info, no extra DB query)
            battery_state = device_info.get('battery_state')
            battery_low = battery_state is not None and battery_state != 'NORMAL'

            device = {
                'device_id': device_id,
                'serial_number': device_info.get('serial_number'),
                'aid': device_info.get('aid'),
                'zone_id': device_info.get('zone_id'),
                'zone_name': device_info.get('zone_name'),
                'device_type': device_info.get('device_type'),
                'model': device_info.get('model'),
                'name': device_info.get('name'),
                'firmware_version': device_info.get('firmware_version'),
                'is_zone_leader': device_info.get('is_zone_leader'),
                'is_circuit_driver': device_info.get('is_circuit_driver'),
                'state': {
                    'cur_temp_c': cur_temp_c,
                    'cur_temp_f': round(cur_temp_c * 9/5 + 32, 1) if cur_temp_c is not None else None,
                    'hum_perc': state.get('humidity'),
                    'target_temp_c': target_temp_c,
                    'target_temp_f': round(target_temp_c * 9/5 + 32, 1) if target_temp_c is not None else None,
                    'mode': state.get('target_heating_cooling_state', 0),
                    'cur_heating': state.get('current_heating_cooling_state'),
                    'valve_position': state.get('valve_position'),
                    **_build_valve_fields(
                        tado_api,
                        device_info.get('zone_id'),
                        state.get('current_heating_cooling_state'),
                        cur_temp_c,
                        target_temp_c,
                        state.get('valve_position'),
                    ),
                    'battery_low': battery_low,
                }
            }

            devices.append(device)

        return {
            "devices": devices,
            "count": len(devices)
        }

    @app.get("/devices/{device_id}", tags=["Devices"])
    async def get_device(device_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """
        Get specific device with standardized state by ID (database device_id).

        Args:
            device_id: Device ID (database ID)
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        all_devices = tado_api.state_manager.get_all_devices()
        device_info = next((d for d in all_devices if d['device_id'] == device_id), None)

        if not device_info:
            raise HTTPException(status_code=404, detail=f"Device {device_id} not found")

        state = tado_api.state_manager.get_current_state(device_id)

        # Build standardized state
        cur_temp_c = state.get('current_temperature')
        target_temp_c = state.get('target_temperature')

        # Determine battery_low from Cloud API (cached)
        battery_state = device_info.get('battery_state')
        battery_low = battery_state is not None and battery_state != 'NORMAL'

        device = {
            'device_id': device_id,
            'serial_number': device_info.get('serial_number'),
            'aid': device_info.get('aid'),
            'zone_id': device_info.get('zone_id'),
            'zone_name': device_info.get('zone_name'),
            'device_type': device_info.get('device_type'),
            'model': device_info.get('model'),
            'name': device_info.get('name'),
            'firmware_version': device_info.get('firmware_version'),
            'is_zone_leader': device_info.get('is_zone_leader'),
            'is_circuit_driver': device_info.get('is_circuit_driver'),
            'state': {
                'cur_temp_c': cur_temp_c,
                'cur_temp_f': round(cur_temp_c * 9/5 + 32, 1) if cur_temp_c is not None else None,
                'hum_perc': state.get('humidity'),
                'target_temp_c': target_temp_c,
                'target_temp_f': round(target_temp_c * 9/5 + 32, 1) if target_temp_c is not None else None,
                'mode': state.get('target_heating_cooling_state', 0),
                'cur_heating': state.get('current_heating_cooling_state'),
                'valve_position': state.get('valve_position'),
                **_build_valve_fields(
                    tado_api,
                    device_info.get('zone_id'),
                    state.get('current_heating_cooling_state'),
                    cur_temp_c,
                    target_temp_c,
                    state.get('valve_position'),
                ),
                'battery_low': battery_low,
            }
        }

        return device

    @app.get("/devices/{device_id}/history", tags=["Devices"])
    async def get_device_history(
        device_id: int,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        limit: int = 100,
        offset: int = 0,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """
        Get device state history.

        Args:
            device_id: Device ID
            start_time: Start timestamp (Unix epoch)
            end_time: End timestamp (Unix epoch)
            limit: Maximum number of records to return (default: 100)
            offset: Number of records to skip for pagination (default: 0)

        Returns:
            List of historical state snapshots with standardized state format.
            Each record contains a 'state' object (matching /devices format) and 'timestamp'.
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        history = tado_api.state_manager.get_device_history(
            device_id, start_time, end_time, limit, offset
        )

        return {
            "device_id": device_id,
            "history": history,
            "count": len(history),
            "limit": limit,
            "offset": offset
        }

    @app.post("/devices/{device_id}/set", tags=["Devices"])
    async def set_device(
        device_id: int,
        temperature: Optional[float] = None,
        heating_enabled: Optional[bool] = None,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """
        Standardized control endpoint for device heating.

        Args:
            device_id: Device ID to control
            temperature: Target temperature in °C (0-30).
                        - 0 = disable heating (implies heating_enabled=false)
                        - >= 5 = enable heating (implies heating_enabled=true unless explicitly set to false)
            heating_enabled: Enable/disable heating mode (true/false)

        Returns:
            Success status and applied values

        Notes:
            - Smart defaults:
              - temperature = 0 implies heating_enabled=false
              - temperature >= 5°C implies heating_enabled=true
            - Commands are forwarded to the device's zone leader
            - If device is not in a zone, direct control is attempted
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        # Get device's zone
        conn = sqlite3.connect(tado_api.state_manager.db_path)
        cursor = conn.execute("""
            SELECT d.zone_id, d.serial_number, d.name
            FROM devices d
            WHERE d.device_id = ?
        """, (device_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail=f"Device {device_id} not found")

        zone_id, serial, device_name = row

        if zone_id:
            # Forward to zone control
            logger.info(f"Device {device_id} ({device_name}): Forwarding control to zone {zone_id}")

            # Apply smart defaults
            if temperature is not None and heating_enabled is None:
                if temperature == 0:
                    heating_enabled = False
                elif temperature >= 5.0:
                    heating_enabled = True

            result = await set_zone(zone_id, temperature, heating_enabled)
            result['controlled_via'] = 'zone'
            result['device_id'] = device_id
            result['device_name'] = device_name
            return result
        else:
            raise HTTPException(status_code=400, detail=f"Device {device_id} is not assigned to a zone. Assign it to a zone first.")

    @app.put("/devices/{device_id}/zone", tags=["Devices"])
    async def assign_device_to_zone(device_id: int, zone_id: Optional[int] = None, api_key: Optional[str] = Depends(get_api_key)):
        """Assign a device to a zone (or remove from zone if zone_id is None)."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        conn = sqlite3.connect(tado_api.state_manager.db_path)
        conn.execute("UPDATE devices SET zone_id = ? WHERE device_id = ?", (zone_id, device_id))
        conn.commit()
        conn.close()

        # Reload device cache
        tado_api.state_manager._load_device_cache()

        return {'device_id': device_id, 'zone_id': zone_id, 'updated': True}

    @app.post("/devices/{device_id}/identify", tags=["Devices"])
    async def identify_device(device_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Trigger physical identify (blink display) for a specific device."""
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")
        try:
            success = await tado_api.identify_device(device_id)
            return {"status": "ok", "device_id": device_id, "identified": success}
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except Exception as e:
            logger.error(f"Error identifying device {device_id}: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/thermostats/{thermostat_id}/identify", tags=["Thermostats"])
    async def identify_thermostat(thermostat_id: int, api_key: Optional[str] = Depends(get_api_key)):
        """Trigger physical identify (blink display) for a specific thermostat (alias for device)."""
        return await identify_device(thermostat_id, api_key)

    @app.get("/thermostats/{thermostat_id}/history", tags=["Thermostats"])
    async def get_thermostat_history(
        thermostat_id: int,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        limit: int = 100,
        offset: int = 0,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """
        Get thermostat state history (forwarded to device history).

        Args:
            thermostat_id: Thermostat device ID
            start_time: Start timestamp (Unix epoch)
            end_time: End timestamp (Unix epoch)
            limit: Maximum number of records to return (default: 100)
            offset: Number of records to skip for pagination (default: 0)
        """
        # Forward to device history
        return await get_device_history(thermostat_id, start_time, end_time, limit, offset)

    @app.post("/thermostats/{thermostat_id}/set", tags=["Thermostats"])
    async def set_thermostat(
        thermostat_id: int,
        temperature: Optional[float] = None,
        heating_enabled: Optional[bool] = None,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """
        Standardized control endpoint for thermostat heating.

        Args:
            thermostat_id: Thermostat device ID to control
            temperature: Target temperature in °C (0-30).
                        - 0 = disable heating (implies heating_enabled=false)
                        - >= 5 = enable heating (implies heating_enabled=true unless explicitly set to false)
            heating_enabled: Enable/disable heating mode (true/false)

        Returns:
            Success status and applied values

        Notes:
            - Smart defaults:
              - temperature = 0 implies heating_enabled=false
              - temperature >= 5°C implies heating_enabled=true
            - Commands are forwarded to the device's zone leader
            - Alias for /devices/{id}/set with thermostat-specific naming
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        # Get device's zone
        conn = sqlite3.connect(tado_api.state_manager.db_path)
        cursor = conn.execute("""
            SELECT d.zone_id, d.serial_number, d.name
            FROM devices d
            WHERE d.device_id = ?
        """, (thermostat_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail=f"Device {thermostat_id} not found")

        zone_id, serial, device_name = row

        if zone_id:
            # Forward to zone control
            logger.info(f"Device {thermostat_id} ({device_name}): Forwarding control to zone {zone_id}")

            # Apply smart defaults
            if temperature is not None and heating_enabled is None:
                if temperature == 0:
                    heating_enabled = False
                elif temperature >= 5.0:
                    heating_enabled = True

            result = await set_zone(zone_id, temperature, heating_enabled)
            result['controlled_via'] = 'zone'
            result['device_id'] = thermostat_id
            result['device_name'] = device_name
            return result
        else:
            raise HTTPException(status_code=400, detail=f"Device {thermostat_id} is not assigned to a zone. Assign it to a zone first.")

    @app.get("/zones/{zone_id}/history", tags=["Zones"])
    async def get_zone_history(
        zone_id: int,
        start_time: Optional[float] = None,
        end_time: Optional[float] = None,
        limit: int = 100,
        offset: int = 0,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """
        Get zone state history via the zone's leader device.

        Args:
            zone_id: Zone ID
            start_time: Start timestamp (Unix epoch)
            end_time: End timestamp (Unix epoch)
            limit: Maximum number of records to return (default: 100)
            offset: Number of records to skip for pagination (default: 0)

        Notes:
            - Returns history from the zone's leader device
            - Leader device represents the canonical state for the zone
            - For circuit drivers (e.g., RU02) with radiator valves:
              * Temperature/humidity history is accurate (from circuit driver sensor)
              * Heating history shows circuit driver state (may indicate heating for entire circuit,
                not just this zone)
              * This is a known limitation: showing circuit-wide heating is better than showing none
        """
        tado_api = get_tado_api()
        if not tado_api:
            raise HTTPException(status_code=503, detail="API not initialized")

        # Get zone's leader device
        conn = sqlite3.connect(tado_api.state_manager.db_path)
        cursor = conn.execute("""
            SELECT z.name, z.leader_device_id
            FROM zones z
            WHERE z.zone_id = ?
        """, (zone_id,))
        row = cursor.fetchone()
        conn.close()

        if not row:
            raise HTTPException(status_code=404, detail=f"Zone {zone_id} not found")

        zone_name, leader_device_id = row

        if not leader_device_id:
            raise HTTPException(status_code=400, detail=f"Zone '{zone_name}' has no leader device assigned")

        # Get leader device history
        result = await get_device_history(leader_device_id, start_time, end_time, limit, offset)
        result['zone_id'] = zone_id
        result['zone_name'] = zone_name
        result['leader_device_id'] = leader_device_id

        return result

    @app.get("/events", tags=["Events"])
    async def get_events(refresh_interval: Optional[int] = None, types: Optional[str] = None, api_key: Optional[str] = Depends(get_api_key)):
        """
        Server-Sent Events (SSE) endpoint for real-time updates.

        Args:
            refresh_interval: Optional interval in seconds to send periodic refresh updates
                            even when state hasn't changed. Useful for clients like Domoticz
                            that need regular updates for statistics and "last seen" tracking.
                            Recommended: 300 (5 minutes). Default: None (only send on changes).
            types: Optional comma-separated list of event types to filter (e.g., "zone,device" or "zone").
                   If not specified, all event types are sent.

        Clients can maintain a persistent connection to receive live updates without polling.

        Event Types:

        1. Device State Change:
           {
               "type": "device",
               "device_id": 4,
               "serial": "RU1372921856",
               "zone_name": "Studeerkamer",
               "state": {
                   "cur_temp_c": 21.5,
                   "cur_temp_f": 70.7,
                   "hum_perc": 55,
                   "target_temp_c": 21.0,
                   "target_temp_f": 69.8,
                   "mode": 1,
                   "cur_heating": 1,
                   "valve_position": 45,
                   "battery_low": false
               },
               "timestamp": 1730477890.123
           }

        2. Zone State Change:
           {
               "type": "zone",
               "zone_id": 4,
               "zone_name": "Studeerkamer",
               "state": {
                   "cur_temp_c": 21.5,
                   "cur_temp_f": 70.7,
                   "hum_perc": 55,
                   "target_temp_c": 21.0,
                   "target_temp_f": 69.8,
                   "mode": 1,
                   "cur_heating": 1
               },
               "timestamp": 1730477890.123
           }

        3. Keepalive (every 90 seconds for connections without refresh_interval):
           {
               "type": "keepalive",
               "timestamp": 1730477890.123
           }

        Note: Connections with refresh_interval don't receive keepalives - refresh events
        act as keepalives. This reduces unnecessary traffic for clients like Domoticz.

        State Field Reference:
            mode: 0=Off, 1=Heat, 2=Cool, 3=Auto (TargetHeatingCoolingState)
            cur_heating: 0=not heating, 1=actively heating 2=actively cooling (CurrentHeatingCoolingState)
            battery_low: true if Cloud API battery_state != "NORMAL" (cached, no DB queries)
            Temperatures provided in both Celsius (_c) and Fahrenheit (_f)

        Usage Example:
            const eventSource = new EventSource('/events');
            eventSource.onmessage = (event) => {
                const data = JSON.parse(event.data);

                if (data.type === 'zone') {
                    // Update zone UI
                    updateZone(data.zone_id, data.state);
                } else if (data.type === 'device') {
                    // Update device UI (if showing device details)
                    updateDevice(data.device_id, data.state);
                }
            };
        """
        tado_api = get_tado_api()

        # Parse types filter
        allowed_types = set()
        if types:
            allowed_types = set(t.strip().lower() for t in types.split(','))

        async def event_publisher():
            # Create a queue for this client
            client_queue = asyncio.Queue()
            tado_api.event_listeners.append(client_queue)

            last_refresh = time.time() if refresh_interval else None
            last_keepalive = time.time()
            keepalive_interval = 90  # 90 seconds - works with most proxies/firewalls

            try:
                while True:
                    # Calculate timeout based on refresh_interval
                    if refresh_interval and last_refresh:
                        time_since_refresh = time.time() - last_refresh
                        timeout = max(1, refresh_interval - time_since_refresh)
                    else:
                        # Use keepalive interval when no refresh (for browsers)
                        time_since_keepalive = time.time() - last_keepalive
                        timeout = max(1, keepalive_interval - time_since_keepalive)

                    # Wait for events
                    try:
                        event_data = await asyncio.wait_for(client_queue.get(), timeout=timeout)

                        # Check for shutdown signal
                        if event_data is None:
                            logger.debug("SSE stream received shutdown signal")
                            break

                        # Filter by event type if types filter is specified
                        if allowed_types:
                            # Parse event to check type
                            try:
                                event_obj = json.loads(event_data.replace('data: ', '').strip())
                                event_type = event_obj.get('type', '')
                                if event_type not in allowed_types:
                                    continue  # Skip this event
                            except Exception as e:
                                logger.debug(f"Parsing fails, send it anyway ({e})")
                                pass  # If parsing fails, send it anyway

                        yield event_data

                        # Reset refresh timer on any event
                        if refresh_interval:
                            last_refresh = time.time()
                        else:
                            last_keepalive = time.time()

                    except asyncio.TimeoutError:
                        # Check if we should send a refresh update
                        # When refresh_interval is set, timeout aligns with it, so we always refresh on timeout
                        if refresh_interval:
                            # Send refresh updates for all zones (if zone type is allowed or no filter)
                            if not allowed_types or 'zone' in allowed_types:
                                conn = sqlite3.connect(tado_api.state_manager.db_path)
                                cursor = conn.execute("""
                                    SELECT zone_id, name
                                    FROM zones
                                    WHERE zone_id IS NOT NULL
                                    ORDER BY zone_id
                                """)
                                zones = cursor.fetchall()
                                conn.close()

                                for zone_id, zone_name in zones:
                                    # Get zone info
                                    zone_info = tado_api.state_manager.zone_cache.get(zone_id)
                                    if not zone_info:
                                        continue

                                    leader_device_id = zone_info['leader_device_id']

                                    # Get zone state from leader or first device (with optimistic overrides)
                                    zone_state = None
                                    if leader_device_id:
                                        zone_state = tado_api.state_manager.get_state_with_optimistic(leader_device_id)

                                    # If no leader state, try first device in zone
                                    if not zone_state:
                                        for dev_id, dev_info in tado_api.state_manager.device_info_cache.items():
                                            if dev_info.get('zone_id') == zone_id:
                                                zone_state = tado_api.state_manager.get_state_with_optimistic(dev_id)
                                                break

                                    if zone_state:
                                        # Build simplified state for SSE
                                        state = {
                                            'cur_temp_c': zone_state.get('current_temperature'),
                                            'hum_perc': zone_state.get('humidity'),
                                            'target_temp_c': zone_state.get('target_temperature'),
                                            'mode': zone_state.get('target_heating_cooling_state', 0),
                                            'cur_heating': zone_state.get('current_heating_cooling_state', 0),
                                            'battery_low': zone_state.get('battery_low', False)
                                        }

                                        # Include stable uuid for the zone if available so clients can use it
                                        zone_uuid = zone_info.get('uuid') if zone_info else None
                                        if zone_uuid:
                                            state['uuid'] = zone_uuid

                                        event_obj = {
                                            'type': 'zone',
                                            'zone_id': zone_id,
                                            'zone_name': zone_name,
                                            'state': state,
                                            'timestamp': time.time(),
                                            'refresh': True
                                        }
                                        yield f"data: {json.dumps(event_obj)}\n\n"

                            # Send refresh updates for devices (all devices) if device type is allowed
                            if not allowed_types or 'device' in allowed_types:
                                # Get all devices (let clients filter for leaders/non-leaders)
                                # Note: Devices use real state only - optimistic updates only apply to zones
                                for device_id, device_info in tado_api.state_manager.device_info_cache.items():
                                    device_state = tado_api.state_manager.get_current_state(device_id)

                                    if device_state:
                                        zone_id = device_info.get('zone_id')
                                        zone_info = tado_api.state_manager.zone_cache.get(zone_id) if zone_id else None
                                        zone_name = zone_info.get('name') if zone_info else f'Zone {zone_id}' if zone_id else 'Unknown'

                                        # Build simplified state for SSE
                                        state = {
                                            'cur_temp_c': device_state.get('current_temperature'),
                                            'hum_perc': device_state.get('humidity'),
                                            'battery_low': device_state.get('battery_low', False)
                                        }

                                        serial = device_info.get('serial_number', '')

                                        event_obj = {
                                            'type': 'device',
                                            'device_id': device_id,
                                            'zone_id': zone_id,
                                            'zone_name': zone_name,
                                            'serial_number': serial,
                                            'state': state,
                                            'timestamp': time.time(),
                                            'refresh': True
                                        }
                                        yield f"data: {json.dumps(event_obj)}\n\n"

                            last_refresh = time.time()
                        else:
                            # Only send keepalive if we're not doing refreshes
                            # (refresh events already act as keepalives)
                            if time.time() - last_keepalive >= keepalive_interval:
                                keepalive_obj = {'type': 'keepalive', 'timestamp': time.time()}
                                yield f"data: {json.dumps(keepalive_obj)}\n\n"
                                last_keepalive = time.time()

            except asyncio.CancelledError:
                logger.debug("SSE stream cancelled")
                pass
            finally:
                # Remove this client's queue
                if client_queue in tado_api.event_listeners:
                    tado_api.event_listeners.remove(client_queue)

        return StreamingResponse(
            event_publisher(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Content-Type": "text/event-stream"
            }
        )

    @app.post("/refresh", tags=["Admin"])
    async def refresh_data(api_key: Optional[str] = Depends(get_api_key)):
        """Manually refresh accessories data from HomeKit bridge."""
        tado_api = get_tado_api()
        return await tado_api.refresh_accessories()

    @app.post("/refresh/cloud", tags=["Admin"])
    async def refresh_cloud_data(battery_only: bool = True, api_key: Optional[str] = Depends(get_api_key)):
        """
        Manually refresh data from Tado Cloud API.

        Args:
            battery_only: If true, only refresh battery/status data (fast).
                         If false, refresh all data including config (slower).
                         Defaults to true to minimize cloud API calls.

        Returns:
            Summary of refreshed data

        This bypasses the cache and fetches fresh data from Tado's servers.
        Useful when you need immediate battery status updates or after making
        changes in the Tado app.
        """
        tado_api = get_tado_api()

        if not hasattr(tado_api, 'cloud_api') or not tado_api.cloud_api:
            raise HTTPException(status_code=503, detail="Cloud API not available")

        cloud_api = tado_api.cloud_api

        if not cloud_api.is_authenticated():
            raise HTTPException(status_code=401, detail="Not authenticated with Tado Cloud API")

        try:
            # Import sync module
            from .sync import TadoCloudSync
            sync = TadoCloudSync(tado_api.state_manager.db_path)

            result = {}

            if battery_only:
                # Fast refresh: battery and status data only
                logger.info("Refreshing battery/status data from cloud...")
                zone_states = await cloud_api.get_zone_states(force_refresh=True)
                devices = await cloud_api.get_device_list(force_refresh=True)

                if devices:
                    result['devices_synced'] = len(devices)
                    logger.info(f"Synced {len(devices)} devices (battery status)")

                # Sync to database
                await sync.sync_all(
                        cloud_api,
                        home_data=False,  # Skip
                        zones_data=False,  # Skip
                        zone_states_data=zone_states,
                        devices_data=devices
                    )

                result['refreshed'] = ['battery_status', 'device_status']
            else:
                # Full refresh: all data
                logger.info("Refreshing all cloud data...")
                home_info = await cloud_api.get_home_info(force_refresh=True)
                zones = await cloud_api.get_zones(force_refresh=True)
                zone_states = await cloud_api.get_zone_states(force_refresh=True)
                devices = await cloud_api.get_device_list(force_refresh=True)

                if home_info:
                    result['home_name'] = home_info.get('name')
                if zones:
                    result['zones_synced'] = len(zones)
                if devices:
                    result['devices_synced'] = len(devices)

                # Sync to database
                await sync.sync_all(
                        cloud_api,
                        home_data=home_info,
                        zones_data=zones,
                        zone_states_data=zone_states,
                        devices_data=devices
                    )

                result['refreshed'] = ['home_info', 'zones', 'battery_status', 'device_status']

            # Reload both device and zone caches to pick up changes
            tado_api.state_manager._load_device_cache()
            tado_api.state_manager._load_zone_cache()

            result['success'] = True
            result['timestamp'] = time.time()
            return result

        except Exception as e:
            logger.error(f"Error refreshing cloud data: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to refresh cloud data: {str(e)}")

    @app.get("/api/cloud/sync", tags=["Admin"])
    async def get_cloud_sync_settings(api_key: Optional[str] = Depends(get_api_key)):
        """Get Tado Cloud sync schedule settings, rate limit, equipment counts, and daily call budget."""
        tado_api = get_tado_api()
        cloud_api = getattr(tado_api, 'cloud_api', None) if tado_api else None
        if not cloud_api or not hasattr(cloud_api, 'calculate_sync_budget'):
            raise HTTPException(status_code=503, detail="Cloud API sync settings not available")
        return cloud_api.calculate_sync_budget()

    @app.post("/api/cloud/sync", tags=["Admin"])
    async def update_cloud_sync_settings(
        request: CloudSyncSettingsRequest,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Update Tado Cloud sync frequency and reserve settings, returning updated budget calculation."""
        tado_api = get_tado_api()
        cloud_api = getattr(tado_api, 'cloud_api', None) if tado_api else None
        if not cloud_api or not hasattr(cloud_api, 'update_sync_settings'):
            raise HTTPException(status_code=503, detail="Cloud API sync settings not available")
        try:
            cloud_api.update_sync_settings(
                auto_sync_enabled=request.auto_sync_enabled,
                dynamic_interval_minutes=request.dynamic_interval_minutes,
                static_interval_hours=request.static_interval_hours,
                sync_devices_on_dynamic=request.sync_devices_on_dynamic,
                calls_reserve=request.calls_reserve,
                clear_calls_reserve=request.clear_calls_reserve,
                night_economy_enabled=request.night_economy_enabled,
                night_start=request.night_start,
                night_end=request.night_end,
                night_interval_minutes=request.night_interval_minutes,
                auto_throttle_enabled=request.auto_throttle_enabled,
                throttle_reserve=request.throttle_reserve,
                pause_when_throttled=request.pause_when_throttled,
            )
            return cloud_api.calculate_sync_budget()
        except Exception as e:
            logger.error(f"Error updating cloud sync settings: {e}")
            raise HTTPException(status_code=500, detail=str(e))

    @app.get("/api/backup", tags=["Admin"])
    async def export_backup(api_key: Optional[str] = Depends(get_api_key)):
        """Export full server configuration, schedules, profiles, skills, and thermal tuning as JSON."""
        tado_api = get_tado_api()
        if not tado_api or not getattr(tado_api, 'state_manager', None):
            raise HTTPException(status_code=503, detail="API not initialized")

        db_path = tado_api.state_manager.db_path
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            zones_rows = [dict(r) for r in conn.execute(
                """
                SELECT zone_id, tado_zone_id, name, zone_type, window_open_time, window_rest_time,
                       presence_mode, guest_exempt, unoccupied_temp, radiator_watts
                FROM zones ORDER BY zone_id ASC
                """
            ).fetchall()]
            limits_map = {
                int(r["zone_id"]): {
                    "min_temp": r["min_temp"],
                    "max_temp": r["max_temp"],
                    "child_lock": bool(r["child_lock"]),
                }
                for r in conn.execute("SELECT * FROM zone_temperature_limits").fetchall()
            }
            ext_map = {
                int(r["zone_id"]): {
                    k: r[k] for k in r.keys() if k != "updated_at"
                }
                for r in conn.execute("SELECT * FROM zone_external_sensors").fetchall()
            }
            for zr in zones_rows:
                zid = int(zr["zone_id"])
                zr["limits"] = limits_map.get(zid)
                zr["external_sensors"] = ext_map.get(zid)

            sched_cfg = {
                int(r["zone_id"]): dict(r)
                for r in conn.execute("SELECT * FROM zone_schedule_config").fetchall()
            }
            sched_blocks: Dict[int, Dict[str, List[Dict[str, Any]]]] = {}
            for r in conn.execute(
                "SELECT zone_id, COALESCE(schedule_type, 'home') as schedule_type, day_of_week, start_time, target_temperature FROM local_schedules ORDER BY zone_id, schedule_type, day_of_week, start_time"
            ).fetchall():
                zid = int(r["zone_id"])
                stype = r["schedule_type"]
                sched_blocks.setdefault(zid, {}).setdefault(stype, []).append({
                    "day_of_week": int(r["day_of_week"]),
                    "start_time": r["start_time"],
                    "target_temperature": float(r["target_temperature"]),
                })

            schedules_export = []
            for zid in sorted(set(sched_cfg.keys()) | set(sched_blocks.keys()) | {int(z["zone_id"]) for z in zones_rows}):
                cfg = sched_cfg.get(zid, {})
                schedules_export.append({
                    "zone_id": zid,
                    "enabled": bool(cfg.get("enabled", False)),
                    "away_schedule_enabled": bool(cfg.get("away_schedule_enabled", False)),
                    "home_blocks": sched_blocks.get(zid, {}).get("home", []),
                    "away_blocks": sched_blocks.get(zid, {}).get("away", []),
                })

            profiles = [
                {
                    "name": r["name"],
                    "description": r["description"],
                    "is_active": bool(r["is_active"]),
                    "zones": json.loads(r["blocks_json"] or "{}"),
                }
                for r in conn.execute("SELECT name, description, blocks_json, is_active FROM schedule_profiles").fetchall()
            ]
            skills_export = {
                r["skill_id"]: {
                    "enabled": bool(r["enabled"]),
                    "config": json.loads(r["config_json"] or "{}"),
                }
                for r in conn.execute("SELECT skill_id, enabled, config_json FROM skills_config").fetchall()
            }
            thermal = [dict(r) for r in conn.execute("SELECT * FROM zone_thermal_profiles").fetchall()]
            cloud_row = conn.execute("SELECT * FROM tado_cloud_settings WHERE id = 1").fetchone()
            cloud_settings = dict(cloud_row) if cloud_row else None
        finally:
            conn.close()

        return {
            "backup_version": 1,
            "exported_at": datetime.now().isoformat(timespec="seconds"),
            "server_version": __version__,
            "zones": zones_rows,
            "schedules": schedules_export,
            "schedule_profiles": profiles,
            "skills": skills_export,
            "thermal_profiles": thermal,
            "cloud_sync_settings": cloud_settings,
        }

    @app.post("/api/restore", tags=["Admin"])
    async def restore_backup(
        request: RestoreBackupRequest,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Restore server configuration, schedules, profiles, skills, and zone settings from JSON backup."""
        tado_api = get_tado_api()
        if not tado_api or not getattr(tado_api, 'state_manager', None):
            raise HTTPException(status_code=503, detail="API not initialized")

        db_path = tado_api.state_manager.db_path
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        counts = {"zones": 0, "schedules": 0, "profiles": 0, "skills": 0, "thermal_profiles": 0}
        try:
            existing_zids = {int(r["zone_id"]) for r in conn.execute("SELECT zone_id FROM zones").fetchall()}
            conn.execute("BEGIN IMMEDIATE")

            for z in (request.zones or []):
                zid = z.get("zone_id")
                if zid is None or int(zid) not in existing_zids:
                    continue
                zid = int(zid)
                conn.execute(
                    """
                    UPDATE zones SET
                        window_open_time = COALESCE(?, window_open_time),
                        window_rest_time = COALESCE(?, window_rest_time),
                        presence_mode = COALESCE(?, presence_mode),
                        guest_exempt = COALESCE(?, guest_exempt),
                        unoccupied_temp = ?,
                        radiator_watts = COALESCE(?, radiator_watts),
                        updated_at = CURRENT_TIMESTAMP
                    WHERE zone_id = ?
                    """,
                    (
                        z.get("window_open_time"),
                        z.get("window_rest_time"),
                        z.get("presence_mode"),
                        (1 if z["guest_exempt"] else 0) if "guest_exempt" in z else None,
                        z.get("unoccupied_temp"),
                        z.get("radiator_watts"),
                        zid,
                    ),
                )
                lim = z.get("limits")
                if isinstance(lim, dict):
                    conn.execute(
                        """
                        INSERT INTO zone_temperature_limits (zone_id, min_temp, max_temp, child_lock, updated_at)
                        VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(zone_id) DO UPDATE SET
                            min_temp = excluded.min_temp, max_temp = excluded.max_temp,
                            child_lock = excluded.child_lock, updated_at = CURRENT_TIMESTAMP
                        """,
                        (zid, lim.get("min_temp"), lim.get("max_temp"), 1 if lim.get("child_lock") else 0),
                    )
                ext = z.get("external_sensors")
                if isinstance(ext, dict):
                    conn.execute(
                        """
                        INSERT INTO zone_external_sensors (
                            zone_id, ext_window_enabled, ext_window_sensor,
                            window_open_delay_s, window_close_delay_s, window_max_timeout_m,
                            ext_temp_enabled, ext_temp_sensor, temp_threshold_c,
                            temp_cooldown_m, apply_offset_to_cloud, valve_control_mode, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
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
                            zid,
                            1 if ext.get("ext_window_enabled") else 0,
                            ext.get("ext_window_sensor"),
                            int(ext.get("window_open_delay_s", 0)),
                            int(ext.get("window_close_delay_s", 0)),
                            int(ext.get("window_max_timeout_m", 30)),
                            1 if ext.get("ext_temp_enabled") else 0,
                            ext.get("ext_temp_sensor"),
                            float(ext.get("temp_threshold_c", 0.5)),
                            int(ext.get("temp_cooldown_m", 5)),
                            1 if ext.get("apply_offset_to_cloud") else 0,
                            ext.get("valve_control_mode") or "offset",
                        ),
                    )
                counts["zones"] += 1

            for sc in (request.schedules or []):
                zid = sc.get("zone_id")
                if zid is None or int(zid) not in existing_zids:
                    continue
                zid = int(zid)
                conn.execute(
                    """
                    INSERT INTO zone_schedule_config (zone_id, enabled, away_schedule_enabled, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        away_schedule_enabled = excluded.away_schedule_enabled,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (zid, 1 if sc.get("enabled") else 0, 1 if sc.get("away_schedule_enabled") else 0),
                )
                for stype, key in (("home", "home_blocks"), ("away", "away_blocks")):
                    if key not in sc:
                        continue
                    conn.execute(
                        "DELETE FROM local_schedules WHERE zone_id = ? AND COALESCE(schedule_type, 'home') = ?",
                        (zid, stype),
                    )
                    for b in (sc.get(key) or []):
                        conn.execute(
                            "INSERT INTO local_schedules (zone_id, schedule_type, day_of_week, start_time, target_temperature) VALUES (?, ?, ?, ?, ?)",
                            (zid, stype, int(b.get("day_of_week", -1)), str(b.get("start_time", "00:00")), float(b.get("target_temperature", 20.0))),
                        )
                counts["schedules"] += 1

            for prof in (request.schedule_profiles or []):
                name = str(prof.get("name") or "").strip()
                if not name:
                    continue
                conn.execute(
                    """
                    INSERT INTO schedule_profiles (name, description, blocks_json, is_active, updated_at)
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(name) DO UPDATE SET
                        description = excluded.description,
                        blocks_json = excluded.blocks_json,
                        is_active = excluded.is_active,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (name, prof.get("description"), json.dumps(prof.get("zones") or {}), 1 if prof.get("is_active") else 0),
                )
                counts["profiles"] += 1

            for sid, scfg in (request.skills or {}).items():
                if not isinstance(scfg, dict):
                    continue
                conn.execute(
                    """
                    INSERT INTO skills_config (skill_id, enabled, config_json, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(skill_id) DO UPDATE SET
                        enabled = excluded.enabled,
                        config_json = excluded.config_json,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (str(sid), 1 if scfg.get("enabled") else 0, json.dumps(scfg.get("config") or {})),
                )
                counts["skills"] += 1

            for tp in (request.thermal_profiles or []):
                zid = tp.get("zone_id")
                if zid is None or int(zid) not in existing_zids:
                    continue
                conn.execute(
                    """
                    INSERT INTO zone_thermal_profiles (
                        zone_id, heating_rate_c_per_hour, sample_count, last_learned_rate,
                        cooling_rate_c_per_hour, cooling_sample_count, max_preheat_minutes, adaptive_enabled, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        heating_rate_c_per_hour = excluded.heating_rate_c_per_hour,
                        sample_count = excluded.sample_count,
                        last_learned_rate = excluded.last_learned_rate,
                        cooling_rate_c_per_hour = excluded.cooling_rate_c_per_hour,
                        cooling_sample_count = excluded.cooling_sample_count,
                        max_preheat_minutes = excluded.max_preheat_minutes,
                        adaptive_enabled = excluded.adaptive_enabled,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        int(zid),
                        float(tp.get("heating_rate_c_per_hour", 1.5)),
                        int(tp.get("sample_count", 0)),
                        tp.get("last_learned_rate"),
                        float(tp.get("cooling_rate_c_per_hour", 0.5)),
                        int(tp.get("cooling_sample_count", 0)),
                        int(tp.get("max_preheat_minutes", 120)),
                        1 if tp.get("adaptive_enabled", True) else 0,
                    ),
                )
                counts["thermal_profiles"] += 1

            conn.commit()
        except Exception as e:
            conn.rollback()
            raise HTTPException(status_code=400, detail=f"Restore failed: {e}")
        finally:
            conn.close()

        tado_api.state_manager._load_zone_cache()
        scheduler = getattr(tado_api, 'scheduler', None)
        if scheduler and hasattr(scheduler, 'last_applied_block'):
            scheduler.last_applied_block.clear()
            if hasattr(scheduler, 'evaluate_all'):
                await scheduler.evaluate_all(force=True)

        return {"success": True, "restored": counts}

    @app.get("/api/export/history", tags=["Admin"])
    async def export_history(
        format: str = "csv",
        zone_id: Optional[int] = None,
        hours: int = 24,
        api_key: Optional[str] = Depends(get_api_key),
    ):
        """Export historical temperature/humidity/valve state records as CSV or JSON."""
        import csv
        import io
        from datetime import timedelta

        tado_api = get_tado_api()
        if not tado_api or not getattr(tado_api, 'state_manager', None):
            raise HTTPException(status_code=503, detail="API not initialized")

        hours_clamped = max(1, min(8760, int(hours)))
        cutoff = (datetime.now() - timedelta(hours=hours_clamped)).strftime("%Y%m%d%H%M%S")
        conn = sqlite3.connect(tado_api.state_manager.db_path)
        conn.row_factory = sqlite3.Row
        try:
            params: List[Any] = [cutoff]
            where_extra = ""
            if zone_id is not None:
                where_extra = " AND d.zone_id = ?"
                params.append(int(zone_id))
            rows = [dict(r) for r in conn.execute(
                f"""
                SELECT h.timestamp_bucket, d.zone_id, z.name as zone_name, h.device_id,
                       d.serial_number, h.current_temperature, h.target_temperature,
                       h.humidity, h.current_heating_cooling_state, h.target_heating_cooling_state,
                       h.valve_position, h.window
                FROM device_state_history h
                JOIN devices d ON h.device_id = d.device_id
                LEFT JOIN zones z ON d.zone_id = z.zone_id
                WHERE h.timestamp_bucket >= ? {where_extra}
                ORDER BY h.timestamp_bucket ASC
                """,
                params,
            ).fetchall()]
        finally:
            conn.close()

        fmt = (format or "csv").strip().lower()
        if fmt == "json":
            return {"count": len(rows), "hours": hours_clamped, "rows": rows}

        buf = io.StringIO()
        fieldnames = [
            "timestamp_bucket", "zone_id", "zone_name", "device_id", "serial_number",
            "current_temperature", "target_temperature", "humidity",
            "current_heating_cooling_state", "target_heating_cooling_state",
            "valve_position", "window",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        return PlainTextResponse(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="tado_local_history_{hours_clamped}h.csv"'},
        )

    @app.get("/metrics", tags=["Admin"], include_in_schema=True)
    async def prometheus_metrics():
        """Expose Prometheus-compatible plain-text metrics for scraping."""
        tado_api = get_tado_api()
        if not tado_api or not getattr(tado_api, 'state_manager', None):
            return PlainTextResponse("tado_local_up 0\n", media_type="text/plain; version=0.0.4; charset=utf-8")

        def _esc(val: str) -> str:
            return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")

        lines = [
            "# HELP tado_local_up Whether Tado Local server API is initialized",
            "# TYPE tado_local_up gauge",
            "tado_local_up 1",
            "# HELP tado_local_bridge_connected Whether HomeKit bridge pairing is active",
            "# TYPE tado_local_bridge_connected gauge",
            f"tado_local_bridge_connected {1 if getattr(tado_api, 'pairing', None) else 0}",
        ]
        suppressed = getattr(tado_api, 'suppressed_writes', 0)
        sup_val = int(suppressed) if isinstance(suppressed, (int, float)) and not isinstance(suppressed, bool) else 0
        lines.extend([
            "# HELP tado_local_suppressed_writes_total Redundant writes prevented by Action Guard",
            "# TYPE tado_local_suppressed_writes_total counter",
            f"tado_local_suppressed_writes_total {sup_val}",
        ])

        skills = getattr(tado_api, 'skills_manager', None)
        if skills:
            if hasattr(skills, 'get_away_status'):
                aw = skills.get_away_status()
                if isinstance(aw, dict):
                    lines.extend([
                        "# HELP tado_local_away_mode Whether Away mode is active (1=away)",
                        "# TYPE tado_local_away_mode gauge",
                        f"tado_local_away_mode {1 if aw.get('is_away') else 0}",
                        "# HELP tado_local_guest_mode Whether Guest mode is active (1=on)",
                        "# TYPE tado_local_guest_mode gauge",
                        f"tado_local_guest_mode {1 if aw.get('guest_mode') else 0}",
                    ])
            if hasattr(skills, 'get_insights'):
                ins = skills.get_insights()
                if isinstance(ins, dict):
                    lines.extend([
                        "# HELP tado_local_health_score Composite 0-100 home health score",
                        "# TYPE tado_local_health_score gauge",
                        f"tado_local_health_score {ins.get('health_score', 100)}",
                        "# HELP tado_local_active_insights_total Active actionable insights",
                        "# TYPE tado_local_active_insights_total gauge",
                        f"tado_local_active_insights_total {ins.get('total_active', 0)}",
                    ])

            if hasattr(skills, 'get_energy_report'):
                er = skills.get_energy_report()
                if isinstance(er, dict):
                    lines.extend([
                        "# HELP tado_local_active_heat_demand_watts Current active heating demand across zones",
                        "# TYPE tado_local_active_heat_demand_watts gauge",
                        f"tado_local_active_heat_demand_watts {er.get('active_watts', 0)}",
                        "# HELP tado_local_energy_today_kwh Estimated heating energy consumed today",
                        "# TYPE tado_local_energy_today_kwh gauge",
                        f"tado_local_energy_today_kwh {er.get('today_kwh', 0.0)}",
                    ])
            hygro_all = skills.get_all_hygrothermal_status() if hasattr(skills, 'get_all_hygrothermal_status') else {}
            vent_all = skills.get_all_ventilation_status() if hasattr(skills, 'get_all_ventilation_status') else {}
        else:
            hygro_all = {}
            vent_all = {}

        lines.extend([
            "# HELP tado_local_zone_current_temperature_celsius Current room temperature",
            "# TYPE tado_local_zone_current_temperature_celsius gauge",
            "# HELP tado_local_zone_target_temperature_celsius Target room temperature",
            "# TYPE tado_local_zone_target_temperature_celsius gauge",
            "# HELP tado_local_zone_humidity_percent Current relative humidity",
            "# TYPE tado_local_zone_humidity_percent gauge",
            "# HELP tado_local_zone_heating_active Heating active state (1=heating,0=idle)",
            "# TYPE tado_local_zone_heating_active gauge",
            "# HELP tado_local_zone_valve_opening_percent Estimated or reported valve opening percentage",
            "# TYPE tado_local_zone_valve_opening_percent gauge",
            "# HELP tado_local_vtt_mold_index Dynamic VTT mould growth index (0-6)",
            "# TYPE tado_local_vtt_mold_index gauge",
            "# HELP tado_local_ventilation_hours_since_aired Hours since zone was last aired out",
            "# TYPE tado_local_ventilation_hours_since_aired gauge",
        ])

        sm = tado_api.state_manager
        for zid, zinfo in sorted(sm.zone_cache.items()):
            zname = _esc(zinfo.get('name', f'Zone {zid}'))
            lid = zinfo.get('leader_device_id')
            st = sm.get_state_with_optimistic(lid) if lid else {}
            if not isinstance(st, dict):
                st = {}
            labels = f'zone_id="{zid}",zone="{zname}"'
            if st.get('current_temperature') is not None:
                lines.append(f"tado_local_zone_current_temperature_celsius{{{labels}}} {float(st['current_temperature'])}")
            if st.get('target_temperature') is not None:
                lines.append(f"tado_local_zone_target_temperature_celsius{{{labels}}} {float(st['target_temperature'])}")
            if st.get('humidity') is not None:
                lines.append(f"tado_local_zone_humidity_percent{{{labels}}} {float(st['humidity'])}")
            cur_h = st.get('current_heating_cooling_state') or 0
            lines.append(f"tado_local_zone_heating_active{{{labels}}} {1 if cur_h == 1 else 0}")
            vfields = _build_valve_fields(tado_api, zid, cur_h, st.get('current_temperature'), st.get('target_temperature'), st.get('valve_position'))
            lines.append(f"tado_local_zone_valve_opening_percent{{{labels}}} {vfields['estimated_valve_position']}")
            hz = hygro_all.get(zid) if isinstance(hygro_all, dict) else None
            if isinstance(hz, dict):
                lines.append(f"tado_local_vtt_mold_index{{{labels}}} {hz.get('vtt_index', 0.0)}")
            vz = vent_all.get(zid) if isinstance(vent_all, dict) else None
            if isinstance(vz, dict) and vz.get('hours_since_aired') is not None:
                lines.append(f"tado_local_ventilation_hours_since_aired{{{labels}}} {vz['hours_since_aired']}")

        cloud = getattr(tado_api, 'cloud_api', None)
        if cloud and getattr(cloud, 'rate_limit', None) and getattr(cloud.rate_limit, 'granted_calls', None):
            lines.extend([
                "# HELP tado_local_cloud_api_quota_limit Daily Tado Cloud API quota limit",
                "# TYPE tado_local_cloud_api_quota_limit gauge",
                f"tado_local_cloud_api_quota_limit {cloud.rate_limit.granted_calls}",
                "# HELP tado_local_cloud_api_quota_remaining Remaining Tado Cloud API calls",
                "# TYPE tado_local_cloud_api_quota_remaining gauge",
                f"tado_local_cloud_api_quota_remaining {cloud.rate_limit.remaining_calls or 0}",
            ])

        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get("/purgehistory/info", tags=["Admin"])
    async def get_history_status(api_key: Optional[str] = Depends(get_api_key)):
        """Get history records status, number of records, files size and oldest record."""

        tado_api = get_tado_api()
        return tado_api.state_manager.get_device_history_status_info(tado_api.cloud_api.purge_history_days)

    @app.post("/purgehistory/now", tags=["Admin"])
    async def purge_history_data(
        days: Optional[int] = None,
        api_key: Optional[str] = Depends(get_api_key)
    ):
        """Manually clean database from old history records."""

        tado_api = get_tado_api()
        if days is None:
            if tado_api.cloud_api.purge_history_days is not None:
                days = tado_api.cloud_api.purge_history_days
            else:
                days = 365  # Default to keeping 1 year of history OR from command line argument

        if not isinstance(days, int):
            raise HTTPException(status_code=400, detail="Days must be an integer")

        if days < 7:
            raise HTTPException(status_code=400, detail="Days must be greater than or equal to 7")

        return tado_api.state_manager.purge_device_history(days)

    return app
