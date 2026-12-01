"""Coordinator for EasyTouch Wi-Fi MQTT communication.

Transport: AWS IoT Core MQTT (port 8883, mutual TLS).

Protocol:
  - Both publish and subscribe use topic: "EasyTouch <serial>"
  - App → device: JSON with "Type" field
  - Device → app: JSON with Type="Response" and RT field

Session flow:
  1. Connect with TLS client certificate
  2. Subscribe to "EasyTouch <serial>"
  3. Request Get Config for zones 0-3
  4. Poll Get Status every MQTT_POLL_INTERVAL_S seconds

paho-mqtt runs its network loop in a background thread (loop_start).
Callbacks bridge to the HA event loop via hass.loop.call_soon_threadsafe.
Commands are published directly from the HA event loop (paho publish is thread-safe).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import ssl
import tempfile
import time
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

_STORAGE_VERSION = 1

from .const import (
    CONF_CA_PEM,
    CONF_CLIENT_CERT,
    CONF_CLIENT_KEY,
    CONF_MQTT_ENDPOINT,
    CONF_SERIAL,
    CONFIG_REQUEST_DELAY_S,
    DEBOUNCE_DELAY_S,
    DEFAULT_MAX_TEMP,
    DEFAULT_MIN_TEMP,
    DEVICE_TO_HA_MODE,
    DOMAIN,
    FAN_FIELD_AUTO,
    FAN_FIELD_COOL,
    FAN_FIELD_ELECTRIC,
    FAN_FIELD_FAN_ONLY,
    FAN_FIELD_GAS,
    FAN_VALUE_TO_HA,
    GAS_MODES,
    HA_FAN_TO_VALUE,
    HA_TO_DEVICE_DEFAULT,
    HEAT_TYPE_PRESETS,
    IDX_AMBIENT_TEMP,
    IDX_AUTO_COOL_SP,
    IDX_AUTO_FAN_SPEED,
    IDX_AUTO_HEAT_SP,
    IDX_COOL_FAN_SPEED,
    IDX_COOL_SP,
    IDX_DRY_SP,
    IDX_ELECTRIC_FAN_SPEED,
    IDX_FAULT,
    IDX_FAN_ONLY_SPEED,
    IDX_GAS_FAN_SPEED,
    IDX_HEAT_SP,
    IDX_MODE,
    IDX_STATUS_FLAGS,
    MQTT_POLL_INTERVAL_S,
    MQTT_PORT,
    MQTT_TOPIC_FORMAT,
    PRM_FLAG_AWS_CONNECTED,
    PRM_FLAG_SYSTEM_POWER,
    PRM_FLAG_WIFI_CONNECTED,
    FLAG_CYCLE_ACTIVE,
    FLAG_IS_COOLING,
    FLAG_IS_HEATING,
    RECONNECT_BACKOFF_BASE_S,
    RECONNECT_BACKOFF_CAP_S,
    RECONNECT_MAX_FAILURES,
    STALE_TIMEOUT_S,
    STATUS_SUPPRESS_S,
)
from .models import ThermostatState, ZoneConfig, ZoneState

_LOGGER = logging.getLogger(__name__)


def _fan_field_for_mode(mode_num: int) -> str:
    """Return the JSON fan-field name for the given device mode number."""
    if mode_num in (5, 7, 12):   # heat_pump, heat_strip, electric_heat
        return FAN_FIELD_ELECTRIC
    if mode_num in (3, 4, 13):   # heat, furnace, gas_heat
        return FAN_FIELD_GAS
    return FAN_FIELD_COOL


def _build_ssl_context(client_cert: str, client_key: str) -> ssl.SSLContext:
    """Build a mutual-TLS SSL context using the system CA bundle.

    The system CA bundle (which includes Amazon Root CA 1) is used for server
    verification. Client cert/key are written to temporary files and deleted
    immediately after loading.
    """
    ctx = ssl.create_default_context()

    tmp_cert = tmp_key = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
            f.write(client_cert)
            tmp_cert = f.name
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as f:
            f.write(client_key)
            tmp_key = f.name
        ctx.load_cert_chain(tmp_cert, tmp_key)
    finally:
        for p in (tmp_cert, tmp_key):
            if p and os.path.exists(p):
                os.unlink(p)

    return ctx


class EasyTouchMQTTCoordinator(DataUpdateCoordinator[ThermostatState | None]):
    """Coordinate MQTT communication with one EasyTouch thermostat."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.unique_id}",
            update_interval=None,  # push-based
        )
        self.entry = entry
        self._serial: str = entry.data[CONF_SERIAL]
        self._topic: str = MQTT_TOPIC_FORMAT.format(serial=self._serial)
        self._ca_pem: str = entry.data[CONF_CA_PEM]
        self._client_cert: str = entry.data[CONF_CLIENT_CERT]
        self._client_key: str = entry.data[CONF_CLIENT_KEY]
        self._endpoint: str = entry.data[CONF_MQTT_ENDPOINT]

        # paho client (created in async_start)
        self._mqtt = None
        self._connected = False

        # Zone configuration and live state
        self.zone_configs: dict[int, ZoneConfig] = {}
        self.thermostat_state: ThermostatState | None = None

        # Device info populated from status responses
        self.serial_number: str | None = None
        self.firmware_version: str | None = None
        self.device_type: str | None = None
        self.config_index: str | None = None
        self.device_model: str | None = None

        # Persistent config storage
        self._store: Store = Store(hass, _STORAGE_VERSION, f"{DOMAIN}_{self._serial}")

        # Lifecycle
        self._poll_task: asyncio.Task | None = None
        self._config_done = False
        self._connected_event = asyncio.Event()
        self._consecutive_failures = 0
        self._last_data_time: float = 0.0

        # Post-command suppression
        self._suppress_until: float = 0.0

        # Debounce tasks (temperature/fan)
        self._debounce_tasks: dict[str, asyncio.Task] = {}

    # ──────────────────────────────────────────────────────────────────────────
    # Public state helpers
    # ──────────────────────────────────────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def data_healthy(self) -> bool:
        if self._last_data_time == 0.0:
            return False
        return (time.monotonic() - self._last_data_time) < STALE_TIMEOUT_S

    def is_status_suppressed(self) -> bool:
        return time.monotonic() < self._suppress_until

    def suppress_status(self, seconds: float = STATUS_SUPPRESS_S) -> None:
        self._suppress_until = time.monotonic() + seconds

    def get_available_hvac_modes(self, zone: int) -> list[str]:
        """Return HA HVAC modes available for a zone (from MAV bitmask)."""
        cfg = self.zone_configs.get(zone)
        if cfg is None or cfg.available_modes_mask == 0:
            return ["off", "heat", "cool", "auto", "fan_only", "dry"]
        mav = cfg.available_modes_mask
        modes = ["off"]
        seen: set[str] = {"off"}
        for bit in range(16):
            if mav & (1 << bit):
                ha = DEVICE_TO_HA_MODE.get(bit)
                if ha and ha not in seen:
                    modes.append(ha)
                    seen.add(ha)
        return modes

    def get_available_presets(self, zone: int) -> list[str]:
        """Return heat-source preset names available for a zone."""
        cfg = self.zone_configs.get(zone)
        if cfg is None or cfg.available_modes_mask == 0:
            # Device didn't return MAV in Config response (common for CI=131 units
            # and any device not configured via BLE). Fall back to all presets so
            # heat-source selection remains accessible, matching the all-modes
            # fallback in get_available_hvac_modes().
            return list(HEAT_TYPE_PRESETS.keys())
        mav = cfg.available_modes_mask
        return [
            name
            for name, mode_num in HEAT_TYPE_PRESETS.items()
            if mav & (1 << mode_num)
        ]

    def get_available_fan_modes(self, zone: int, mode_num: int) -> list[str]:
        """Return HA fan modes available for a zone/mode combo."""
        if mode_num in GAS_MODES:
            # "off" = the furnace does not control the AC fan (Z_sts[11] == 0)
            return ["off", "auto", "Cycled Low", "Cycled High"]
        return ["auto", "low", "high", "Cycled Low", "Cycled High"]

    # ──────────────────────────────────────────────────────────────────────────
    # Config persistence
    # ──────────────────────────────────────────────────────────────────────────

    async def async_load_stored_config(self) -> None:
        """Load persisted zone config. Checks entry.options first (no I/O needed),
        then falls back to the HA Store for migration from older installs."""
        # Primary path: entry.options is part of core.config_entries, already in
        # memory when async_setup_entry is called — no disk read required.
        zone_opts = self.entry.options.get("zone_configs", {})
        if zone_opts:
            self._load_zones_from_dict(zone_opts)
            active = [z for z, c in self.zone_configs.items() if c.available_modes_mask != 0]
            if active:
                self._config_done = True
                _LOGGER.info(
                    "EasyTouch %s loaded config from entry options: zones=%s",
                    self._serial, active,
                )
                return

        # Fallback: HA Store (migration for data saved by older code).
        # Store.async_load() can return None during early HA startup even when the
        # file exists; entry.options is now the canonical location going forward.
        data = await self._store.async_load()
        _LOGGER.debug("EasyTouch %s store.async_load() returned: %r", self._serial, data)
        if not data:
            _LOGGER.debug(
                "EasyTouch %s no stored config found — will fetch from device", self._serial
            )
            return
        self._load_zones_from_dict(data.get("zone_configs", {}))
        active = [z for z, c in self.zone_configs.items() if c.available_modes_mask != 0]
        if active:
            self._config_done = True
            _LOGGER.info(
                "EasyTouch %s loaded config from store (migrating to entry options): zones=%s",
                self._serial, active,
            )
            # Migrate to entry.options so future startups skip the Store read.
            await self.async_save_stored_config()

    def _load_zones_from_dict(self, zones: dict) -> None:
        """Populate zone_configs from a serialised zone dict."""
        for zone_str, cfg_data in zones.items():
            zone = int(zone_str)
            self.zone_configs[zone] = ZoneConfig(
                zone=zone,
                available_modes_mask=cfg_data.get("mav", 0),
                min_cool_sp=cfg_data.get("min_cool_sp", DEFAULT_MIN_TEMP),
                max_cool_sp=cfg_data.get("max_cool_sp", DEFAULT_MAX_TEMP),
                min_heat_sp=cfg_data.get("min_heat_sp", DEFAULT_MIN_TEMP),
                max_heat_sp=cfg_data.get("max_heat_sp", DEFAULT_MAX_TEMP),
            )

    async def async_save_stored_config(self) -> None:
        """Persist current zone config to entry.options and the HA Store."""
        zones = {
            str(zone): {
                "mav": cfg.available_modes_mask,
                "min_cool_sp": cfg.min_cool_sp,
                "max_cool_sp": cfg.max_cool_sp,
                "min_heat_sp": cfg.min_heat_sp,
                "max_heat_sp": cfg.max_heat_sp,
            }
            for zone, cfg in self.zone_configs.items()
            if cfg.available_modes_mask != 0
        }
        if not zones:
            return
        # entry.options is written to core.config_entries — always loaded at startup.
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, "zone_configs": zones},
        )
        await self._store.async_save({"zone_configs": zones})

    async def async_refresh_config(self) -> None:
        """Clear stored config and request a fresh Get Config from the device.

        Use this after a thermostat hardware swap or feature reconfiguration.
        """
        self._config_done = False
        self.zone_configs.clear()
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={k: v for k, v in self.entry.options.items() if k != "zone_configs"},
        )
        await self._store.async_save({})
        if self._connected:
            _LOGGER.info("EasyTouch %s requesting fresh Get Config", self._serial)
            self._publish(json.dumps({"Type": "Get Config"}))
        else:
            _LOGGER.warning(
                "EasyTouch %s: refresh_config called while disconnected — "
                "will request on next connect",
                self._serial,
            )

    # ──────────────────────────────────────────────────────────────────────────
    # Command API (called from HA event loop)
    # ──────────────────────────────────────────────────────────────────────────

    async def async_set_hvac_mode(self, zone: int, ha_mode: str) -> None:
        mode_num = HA_TO_DEVICE_DEFAULT.get(ha_mode, 0)
        if ha_mode == "heat":
            presets = self.get_available_presets(zone)
            if presets:
                first_mode = HEAT_TYPE_PRESETS.get(presets[0])
                if first_mode is not None:
                    mode_num = first_mode
        power = 0 if ha_mode == "off" else 1
        self.send_change({"zone": zone, "power": power, "mode": mode_num})
        self.suppress_status()

    async def async_set_preset_mode(self, zone: int, preset: str) -> None:
        mode_num = HEAT_TYPE_PRESETS.get(preset)
        if mode_num is None:
            _LOGGER.warning("EasyTouch %s unknown preset: %s", self._serial, preset)
            return
        self.send_change({"zone": zone, "power": 1, "mode": mode_num})
        self.suppress_status()

    async def async_set_temperature(
        self, zone: int, temp: float, mode_num: int
    ) -> None:
        ha_mode = DEVICE_TO_HA_MODE.get(mode_num, "off")
        field = {"cool": "cool_sp", "heat": "heat_sp", "dry": "dry_sp"}.get(ha_mode)
        if field is None:
            return
        self.send_change({"zone": zone, field: int(temp)})
        self.suppress_status()

    async def async_set_temperature_high(self, zone: int, temp: float) -> None:
        self.send_change({"zone": zone, "autoCool_sp": int(temp)})
        self.suppress_status()

    async def async_set_temperature_low(self, zone: int, temp: float) -> None:
        self.send_change({"zone": zone, "autoHeat_sp": int(temp)})
        self.suppress_status()

    async def async_set_fan_mode(self, zone: int, ha_fan: str, mode_num: int) -> None:
        fan_value = HA_FAN_TO_VALUE.get(ha_fan, 128)
        ha_mode = DEVICE_TO_HA_MODE.get(mode_num, "off")
        field_map = {
            "fan_only": FAN_FIELD_FAN_ONLY,
            "cool": FAN_FIELD_COOL,
            "heat": _fan_field_for_mode(mode_num),
            "auto": FAN_FIELD_AUTO,
        }
        field = field_map.get(ha_mode)
        if field is None:
            return
        self.send_change({"zone": zone, field: fan_value})
        self.suppress_status()

    async def async_reboot(self) -> None:
        self.send_change({"zone": 0, "reset": "OK"})
        self.suppress_status(10.0)

    def schedule_debounce(
        self,
        key: str,
        coro_factory: Callable[[], Any],
        delay: float = DEBOUNCE_DELAY_S,
    ) -> None:
        """Cancel any pending debounce for key and schedule a new one."""
        old = self._debounce_tasks.pop(key, None)
        if old and not old.done():
            old.cancel()

        async def _run() -> None:
            await asyncio.sleep(delay)
            try:
                await coro_factory()
            except Exception as exc:
                _LOGGER.debug("EasyTouch %s debounce task error: %s", self._serial, exc)

        self._debounce_tasks[key] = self.entry.async_create_background_task(
            self.hass, _run(), f"easytouch_wifi_debounce_{key}"
        )

    def send_change(self, changes: dict) -> None:
        """Publish a Change command immediately (thread-safe)."""
        payload = json.dumps({"Type": "Change", "Changes": changes}, separators=(",", ":"))
        _LOGGER.info("EasyTouch %s publishing command: %.120s", self._serial, payload)
        self._publish(payload)

    def publish_json(self, obj: dict) -> None:
        """Publish an arbitrary JSON object to the device topic (thread-safe)."""
        payload = json.dumps(obj, separators=(",", ":"))
        _LOGGER.info("EasyTouch %s publishing command: %.200s", self._serial, payload)
        self._publish(payload)

    def _publish(self, payload: str) -> None:
        """Publish a JSON payload to the device topic (thread-safe)."""
        if self._mqtt is not None and self._connected:
            self._mqtt.publish(self._topic, payload, qos=0)
        else:
            _LOGGER.debug("EasyTouch %s cannot publish — not connected", self._serial)

    # ──────────────────────────────────────────────────────────────────────────
    # Connection lifecycle
    # ──────────────────────────────────────────────────────────────────────────

    async def async_start(self) -> None:
        """Set up MQTT client and begin polling. Called once at entry setup."""
        self._loop = self.hass.loop

        try:
            await self.hass.async_add_executor_job(self._setup_mqtt_client)
        except Exception as exc:
            _LOGGER.error("EasyTouch %s failed to build SSL context: %s", self._serial, exc)
            return

        try:
            await self.hass.async_add_executor_job(self._connect_sync)
        except Exception as exc:
            _LOGGER.error("EasyTouch %s initial MQTT connect failed: %s", self._serial, exc)
            self._schedule_reconnect(RECONNECT_BACKOFF_BASE_S)
            return

        # Start the poll loop (runs forever until async_disconnect)
        self._poll_task = self.entry.async_create_background_task(
            self.hass, self._poll_loop(), "easytouch_wifi_poll"
        )

    async def async_disconnect(self) -> None:
        """Clean up MQTT client and stop the poll loop."""
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
        self._poll_task = None

        for task in self._debounce_tasks.values():
            if not task.done():
                task.cancel()
        self._debounce_tasks.clear()

        if self._mqtt is not None:
            try:
                self._mqtt.loop_stop()
                self._mqtt.disconnect()
            except Exception:
                pass
            self._mqtt = None
        self._connected = False

    def _setup_mqtt_client(self) -> None:
        """Create and configure the paho MQTT client."""
        import paho.mqtt.client as mqtt

        client_id = f"ha_easytouch_{self._serial}"
        self._mqtt = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
        )
        self._mqtt.on_connect = self._on_connect_cb
        self._mqtt.on_message = self._on_message_cb
        self._mqtt.on_disconnect = self._on_disconnect_cb
        self._mqtt.reconnect_delay_set(
            min_delay=RECONNECT_BACKOFF_BASE_S,
            max_delay=RECONNECT_BACKOFF_CAP_S,
        )

        ssl_ctx = _build_ssl_context(self._client_cert, self._client_key)
        self._mqtt.tls_set_context(ssl_ctx)

    def _connect_sync(self) -> None:
        """Blocking MQTT connect + start network thread. Runs in executor."""
        _LOGGER.debug("EasyTouch %s connecting to %s:%d", self._serial, self._endpoint, MQTT_PORT)
        self._mqtt.connect(self._endpoint, MQTT_PORT, keepalive=60)
        self._mqtt.loop_start()

    # ──────────────────────────────────────────────────────────────────────────
    # paho callbacks (run in paho network thread — bridge to HA loop)
    # ──────────────────────────────────────────────────────────────────────────

    def _on_connect_cb(self, client, userdata, connect_flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            _LOGGER.error(
                "EasyTouch %s MQTT connect failed: %s", self._serial, reason_code
            )
            return

        _LOGGER.info("EasyTouch %s connected to MQTT broker", self._serial)
        client.subscribe(self._topic)
        client.subscribe(self._topic + "/#")
        _LOGGER.debug("EasyTouch %s subscribed to %s and %s/#", self._serial, self._topic, self._topic)

        # Signal HA event loop — Get Config is sent from _on_connected_ha
        # with an async delay so it runs on the HA event loop rather than
        # blocking the paho network thread.
        self._loop.call_soon_threadsafe(self._on_connected_ha)

    def _on_message_cb(self, client, userdata, msg) -> None:
        try:
            payload = msg.payload.decode("utf-8")
            obj = json.loads(payload)
        except Exception as exc:
            _LOGGER.warning("EasyTouch %s failed to parse MQTT message: %s", self._serial, exc)
            return
        rtype = obj.get("Type", "")
        rt = obj.get("RT", "")
        if (rtype == "Response" and rt == "Config") or rtype == "Config":
            _LOGGER.debug("EasyTouch %s paho-rx Config: %s", self._serial, obj)
        self._loop.call_soon_threadsafe(self._handle_json, msg.topic, obj)

    def _on_disconnect_cb(self, client, userdata, disconnect_flags, reason_code, properties=None) -> None:
        _LOGGER.debug(
            "EasyTouch %s MQTT disconnected: %s", self._serial, reason_code
        )
        self._loop.call_soon_threadsafe(self._on_disconnected_ha)

    # ──────────────────────────────────────────────────────────────────────────
    # HA-loop callbacks (safe to access HA state)
    # ──────────────────────────────────────────────────────────────────────────

    @callback
    def _on_connected_ha(self) -> None:
        self._connected = True
        self._consecutive_failures = 0
        if not self._config_done:
            self.entry.async_create_background_task(
                self.hass, self._request_config(), "easytouch_wifi_config_request"
            )
        self._connected_event.set()
        # If we already had state, restore it (entities were unavailable during disconnect)
        if self.thermostat_state is not None:
            self.async_set_updated_data(self.thermostat_state)

    @callback
    def _on_disconnected_ha(self) -> None:
        self._connected = False
        self._connected_event.clear()
        # Mark entities unavailable
        self.async_set_updated_data(None)

    async def _request_config(self) -> None:
        """Send a zoneless Get Config after a short delay.

        Runs on the HA event loop so it doesn't block the paho network thread.
        The 1s delay gives AWS IoT time to register the subscription before the
        Config response (~1s RTT) arrives back.
        """
        await asyncio.sleep(1.0)
        if not self._config_done and self._connected:
            _LOGGER.debug("EasyTouch %s requesting Get Config", self._serial)
            self._publish(json.dumps({"Type": "Get Config"}))

    # ──────────────────────────────────────────────────────────────────────────
    # Poll loop
    # ──────────────────────────────────────────────────────────────────────────

    def _build_status_request(self, include_location: bool = False) -> dict:
        """Build a Get Status payload.

        TM (Unix timestamp) is always included. LAT/LON/DST are included only
        when include_location=True — on first connect and once per hour — so
        the device gets fresh weather coordinates without redundant data every poll.
        Format matches Android app (sendStatusRequest): LAT/LON as 5-decimal strings.
        """
        now_utc = datetime.now(ZoneInfo("UTC"))
        msg: dict = {"Type": "Get Status", "Zone": 0, "TM": int(now_utc.timestamp())}
        if include_location:
            lat = self.hass.config.latitude
            lon = self.hass.config.longitude
            if lat is not None and lon is not None:
                tz = ZoneInfo(self.hass.config.time_zone)
                dst = datetime.now(tz).dst()
                dst_minutes = int(dst.total_seconds() / 60) if dst else 0
                msg["LAT"] = f"{lat:.5f}"
                msg["LON"] = f"{lon:.5f}"
                msg["DST"] = dst_minutes
        return msg

    async def _poll_loop(self) -> None:
        """Send periodic Get Status requests. Runs for the life of the connection."""
        # Wait for initial MQTT connection (with timeout)
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=30.0)
        except asyncio.TimeoutError:
            _LOGGER.error(
                "EasyTouch %s: timed out waiting for MQTT connection", self._serial
            )
            return

        # Give config responses a moment to arrive before first status poll
        await asyncio.sleep(CONFIG_REQUEST_DELAY_S * 4)

        # Send location on first poll, then every hour (3600s / 10s interval = 360 polls).
        location_interval = max(1, round(3600 / MQTT_POLL_INTERVAL_S))
        poll_count = 0

        while True:
            try:
                await asyncio.sleep(MQTT_POLL_INTERVAL_S)
            except asyncio.CancelledError:
                return

            if self._connected:
                if not self._config_done and (poll_count % location_interval) == 0:
                    # Retry Get Config once per hour. The device ignores repeated
                    # requests from the same MQTT client ID, so high-frequency retries
                    # are pointless — this catches the rare case where the device is
                    # fresh and ready to respond after a cooldown.
                    _LOGGER.debug(
                        "EasyTouch %s config not yet received — retrying Get Config",
                        self._serial,
                    )
                    self._publish(json.dumps({"Type": "Get Config"}))
                include_loc = (poll_count % location_interval) == 0
                self._publish(json.dumps(self._build_status_request(include_loc)))
                poll_count += 1

    # ──────────────────────────────────────────────────────────────────────────
    # Reconnect (for initial connect failure — paho handles subsequent reconnects)
    # ──────────────────────────────────────────────────────────────────────────

    def _schedule_reconnect(self, delay: float) -> None:
        if self._consecutive_failures >= RECONNECT_MAX_FAILURES:
            _LOGGER.error(
                "EasyTouch %s: giving up after %d failures. Reload to retry.",
                self._serial, self._consecutive_failures,
            )
            return
        self.entry.async_create_background_task(
            self.hass, self._reconnect_after(delay), "easytouch_wifi_reconnect"
        )

    async def _reconnect_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._consecutive_failures += 1
        try:
            if self._mqtt is None:
                self._setup_mqtt_client()
            await self.hass.async_add_executor_job(self._connect_sync)
            if self._poll_task is None or self._poll_task.done():
                self._poll_task = self.entry.async_create_background_task(
                    self.hass, self._poll_loop(), "easytouch_wifi_poll"
                )
        except Exception as exc:
            backoff = min(
                RECONNECT_BACKOFF_BASE_S * (2 ** min(self._consecutive_failures, 10)),
                RECONNECT_BACKOFF_CAP_S,
            )
            _LOGGER.warning("EasyTouch %s reconnect failed: %s — retry in %.0fs", self._serial, exc, backoff)
            self._schedule_reconnect(backoff)

    # ──────────────────────────────────────────────────────────────────────────
    # Message handling (HA event loop)
    # ──────────────────────────────────────────────────────────────────────────

    @callback
    def _handle_json(self, topic: str, obj: dict) -> None:
        _LOGGER.debug("EasyTouch %s rx: %s", self._serial, obj)
        rtype = obj.get("Type", "")
        rt = obj.get("RT", "")

        if (rtype == "Response" and rt == "Config") or rtype == "Config":
            self._parse_config(obj)
        elif (rtype == "Response" and rt == "Status") or rtype == "Status":
            self._parse_status(obj)
        elif rt == "OK":
            _LOGGER.info("EasyTouch %s acknowledged command", self._serial)
        elif "Change" in rtype:
            _LOGGER.debug("EasyTouch %s change message topic=%s payload=%s", self._serial, topic, obj)
        elif rtype in ("Get Status", "Get Config", "Get Schedule", "ExtraData"):
            pass
        else:
            _LOGGER.debug("EasyTouch %s unhandled message topic=%s Type=%r RT=%r payload=%s", self._serial, topic, rtype, rt, obj)

    # ──────────────────────────────────────────────────────────────────────────
    # Config parsing
    # ──────────────────────────────────────────────────────────────────────────

    @callback
    def _parse_config(self, obj: dict) -> None:
        # Config response may wrap the zone data in a nested "CFG" object,
        # or the CFG field may be a JSON string — handle both.
        raw_cfg = obj.get("CFG")
        if raw_cfg is None:
            _LOGGER.debug("EasyTouch %s no CFG in config response", self._serial)
            return

        cfg = raw_cfg
        if isinstance(cfg, str):
            try:
                cfg = json.loads(cfg)
            except json.JSONDecodeError:
                _LOGGER.warning("EasyTouch %s could not parse CFG string: %.80s", self._serial, raw_cfg)
                return

        # Single-zone response: CFG dict has Zone/MAV/FA/SPL directly
        if "Zone" in cfg:
            self._store_zone_config(cfg)
        else:
            # Multi-zone response: CFG has keys "zone0", "zone1", …
            for key, zone_cfg in cfg.items():
                if key.startswith("zone") and isinstance(zone_cfg, dict):
                    self._store_zone_config(zone_cfg)

        # Mark config done once we've seen at least one valid zone and persist
        active = [z for z, c in self.zone_configs.items() if c.available_modes_mask != 0]
        if active and not self._config_done:
            self._config_done = True
            _LOGGER.info(
                "EasyTouch %s config done. Active zones: %s", self._serial, active
            )
        if active:
            self.hass.async_create_task(self.async_save_stored_config())

    def _store_zone_config(self, cfg: dict) -> None:
        zone = int(cfg.get("Zone", 0))
        mav = int(cfg.get("MAV", 0))
        spl = cfg.get("SPL", [])
        min_cool = spl[0] if len(spl) > 0 else DEFAULT_MIN_TEMP
        max_cool = spl[1] if len(spl) > 1 else DEFAULT_MAX_TEMP
        min_heat = spl[2] if len(spl) > 2 else DEFAULT_MIN_TEMP
        max_heat = spl[3] if len(spl) > 3 else DEFAULT_MAX_TEMP

        self.zone_configs[zone] = ZoneConfig(
            zone=zone,
            available_modes_mask=mav,
            min_cool_sp=min_cool,
            max_cool_sp=max_cool,
            min_heat_sp=min_heat,
            max_heat_sp=max_heat,
        )
        _LOGGER.info(
            "EasyTouch %s zone %d config: MAV=0x%X, cool=%d-%d°F, heat=%d-%d°F",
            self._serial, zone, mav, min_cool, max_cool, min_heat, max_heat,
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Status parsing
    # ──────────────────────────────────────────────────────────────────────────

    @callback
    def _parse_status(self, obj: dict) -> None:
        self._last_data_time = time.monotonic()
        self._update_device_info(obj)

        z_sts = obj.get("Z_sts")
        if not z_sts:
            _LOGGER.warning("EasyTouch %s no Z_sts in status response", self._serial)
            return

        prm = obj.get("PRM", [])
        prm_flags = int(prm[1]) if len(prm) > 1 else 0
        system_power        = bool(prm_flags & PRM_FLAG_SYSTEM_POWER)
        device_wifi         = bool(prm_flags & PRM_FLAG_WIFI_CONNECTED)
        device_aws          = bool(prm_flags & PRM_FLAG_AWS_CONNECTED)
        alert_low  = int(obj.get("alertLL", 40))
        alert_high = int(obj.get("alertUL", 110))

        zones: dict[int, ZoneState] = {}
        for key, arr in z_sts.items():
            try:
                zone_num = int(key)
            except (ValueError, TypeError):
                continue
            if not isinstance(arr, list) or len(arr) < 12:
                _LOGGER.warning("EasyTouch %s invalid Z_sts data for zone %s", self._serial, key)
                continue

            def _i(idx: int) -> int:
                return int(arr[idx]) if idx < len(arr) else 0

            flags = _i(IDX_STATUS_FLAGS)
            zones[zone_num] = ZoneState(
                zone=zone_num,
                ambient_temp=_i(IDX_AMBIENT_TEMP),
                cool_sp=_i(IDX_COOL_SP),
                heat_sp=_i(IDX_HEAT_SP),
                auto_cool_sp=_i(IDX_AUTO_COOL_SP),
                auto_heat_sp=_i(IDX_AUTO_HEAT_SP),
                dry_sp=_i(IDX_DRY_SP),
                mode_num=_i(IDX_MODE) & 0x0F,  # mask upper nibble per protocol
                fan_only_speed=_i(IDX_FAN_ONLY_SPEED),
                cool_fan_speed=_i(IDX_COOL_FAN_SPEED),
                electric_fan_speed=_i(IDX_ELECTRIC_FAN_SPEED),
                auto_fan_speed=_i(IDX_AUTO_FAN_SPEED),
                gas_fan_speed=_i(IDX_GAS_FAN_SPEED),
                fault=_i(IDX_FAULT),
                cycle_active=bool(flags & FLAG_CYCLE_ACTIVE),
                is_cooling=bool(flags & FLAG_IS_COOLING),
                is_heating=bool(flags & FLAG_IS_HEATING),
            )

        available_zones = sorted(zones.keys())

        # Bootstrap zone configs from the CI field if the full Config response has
        # not arrived yet. CI is present in every status message and encodes the
        # device's capability class: bit 7 = valid, bit 0 = cool, bit 1 = heat.
        # This keeps HVAC mode options correct across restarts even when storage
        # is unavailable, using the same MAV values returned by the real Config
        # response (CI=129→MAV=6, CI=131→MAV=3126, confirmed from device data).
        # Zones with a proper Config-derived config are left untouched.
        #
        # Some units never answer Get Config (observed on firmware 1.0.7.0), so this
        # bootstrap can be the only source of capabilities. Two additions keep it
        # from hiding heat modes:
        #   * CI=133 (bit 2, not bit 1) was observed on a unit running Furnace with
        #     a heat pump, so bit 2 is also treated as heat capable.
        #   * Whatever mode the zone is currently running is always allowed, so the
        #     entity can never report a mode that is missing from its own mode list.
        if not self._config_done:
            ci = obj.get("CI")
            if ci is not None and (ci & 0x80):  # bit 7 = valid/configured
                mav = 0
                if ci & 0x01:  # cool capable
                    mav |= (1 << 1) | (1 << 2)                           # fan_only, cool
                if ci & 0x06:  # heat capable (bit 1, or bit 2 seen on CI=133)
                    mav |= (1 << 4) | (1 << 5) | (1 << 10) | (1 << 11)  # furnace, heat_pump, auto+hp, auto+furnace
                if mav:
                    for zone_num in available_zones:
                        if zone_num not in self.zone_configs:
                            zone_mav = mav
                            mode_num = zones[zone_num].mode_num
                            if mode_num:
                                zone_mav |= 1 << mode_num
                            self.zone_configs[zone_num] = ZoneConfig(
                                zone=zone_num,
                                available_modes_mask=zone_mav,
                                min_cool_sp=DEFAULT_MIN_TEMP,
                                max_cool_sp=DEFAULT_MAX_TEMP,
                                min_heat_sp=DEFAULT_MIN_TEMP,
                                max_heat_sp=DEFAULT_MAX_TEMP,
                            )

        if self.is_status_suppressed():
            _LOGGER.debug("EasyTouch %s status suppressed (command in progress)", self._serial)
            return

        self.thermostat_state = ThermostatState(
            available_zones=available_zones,
            zones=zones,
            system_power=system_power,
            serial_number=self.serial_number,
            firmware_version=self.firmware_version,
            device_type=self.device_type,
            config_index=self.config_index,
            model_number=self.device_model,
            alert_low=alert_low,
            alert_high=alert_high,
            device_wifi_connected=device_wifi,
            device_aws_connected=device_aws,
        )
        self.async_set_updated_data(self.thermostat_state)

    @callback
    def _update_device_info(self, obj: dict) -> None:
        sn = obj.get("SN")
        if sn and not self.serial_number:
            self.serial_number = str(sn)
            if len(self.serial_number) >= 3 and not self.device_model:
                self.device_model = self.serial_number[:3]
        rev = obj.get("REV")
        if rev and not self.firmware_version:
            self.firmware_version = str(rev)
        tt = obj.get("TT")
        if tt and not self.device_type:
            self.device_type = str(tt)
        ci = obj.get("CI")
        if ci is not None and not self.config_index:
            self.config_index = str(ci)

    # ──────────────────────────────────────────────────────────────────────────
    # DataUpdateCoordinator hook (push-based; no-op)
    # ──────────────────────────────────────────────────────────────────────────

    async def _async_update_data(self) -> ThermostatState | None:
        return self.thermostat_state
