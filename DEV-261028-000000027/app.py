"""
SFSCM Temperature Simulator + Dashboard
---------------------------------------
Run:
    pip install paho-mqtt
    python app.py

Open:
    http://localhost:5000

Optional MQTT/mTLS:
    Put DEV-260923-000000001.crt, DEV-260923-000000001.key and sfscm.pem
    beside this file, then set MQTT_ENABLED=1 (Linux/macOS) or
    set MQTT_ENABLED=1 (Windows CMD) before starting.

The simulator keeps the telemetry structure from the supplied device script.
Temperature and humidity ranges are configurable from the dashboard. Each sensor
generates fresh random readings every configured simulation interval.
"""

import json
import os
import random
import ssl
import threading
import time
from datetime import datetime

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None


# ---------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------
DEVICE_ID = os.getenv("DEVICE_ID", "DEV-261028-000000027")
MQTT_HOST = os.getenv("MQTT_HOST", "sfscm.net")
MQTT_PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_ENABLED = os.getenv("MQTT_ENABLED", "1").lower() in ("1", "true", "yes")

CERT_FILE = os.getenv("MQTT_CERT", f"{DEVICE_ID}.crt")
KEY_FILE = os.getenv("MQTT_KEY", f"{DEVICE_ID}.key")
CA_FILE = os.getenv("MQTT_CA", "sfscm.pem")

TELEMETRY_TOPIC = f"device/{DEVICE_ID}/telemetry"
ATTRIBUTE_TOPIC = f"device/{DEVICE_ID}/attribute/downlink"
REQUEST_TOPIC = f"device/{DEVICE_ID}/attribute/uplink"

# Low-cost heating configuration. Prices and HVAC curves are received from Cloud.
DEFAULT_GAS_COST = 3.52  # cent/kWh, as specified in the supplied algorithm
OAT_SENSOR_ID = 1
# Latest SOP configuration received from Cloud via MQTT downlink.
sop_data = {
    "values": {},
    "timestamp": None,
    "received_at": None,
}

low_cost_data = {
    "electricity_cost": None,
    "gas_cost": DEFAULT_GAS_COST,
    "electricity_mode": None,
    "gas_mode": None,
    "energy_interval": None,
    "tou_period": None,
    "season": None,
    "hvac_curves": {},
    "last_heating_source": None,
    "result": None,
    "last_command_status": "Waiting for valid energy prices and HVAC curves",
}

lock = threading.RLock()
mqtt_client = None
mqtt_connected = False
mqtt_status = "Initializing MQTT connection..." if MQTT_ENABLED else "MQTT disabled"
running = True

state = {
    "interval": 5,
    "ranges": {"temp_min": 23.0, "temp_max": 28.0, "hum_min": 60.0, "hum_max": 90.0},
    "sensors": [
        {"id": 1, "temp": 25.0, "hum": 70.0, "rssi": -75, "bat": 85, "type": "outdoor", "floor": "0"},
        {"id": 2, "temp": 24.0, "hum": 65.0, "rssi": -78, "bat": 82, "type": "indoor", "floor": "1"},
        {"id": 3, "temp": 24.5, "hum": 60.0, "rssi": -72, "bat": 90, "type": "indoor", "floor": "5"},
        {"id": 4, "temp": 23.5, "hum": 58.0, "rssi": -80, "bat": 76, "type": "indoor", "floor": "10"},
        {"id": 5, "temp": 26.0, "hum": 68.0, "rssi": -70, "bat": 92, "type": "indoor", "floor": "rooftop"},
    ],
    "hvac": {
        "thermostats1": {"setpoint": 26.0, "hum": 96.0, "temp": 22.0, "op_mode": "heating"},
        "thermostats2": {"setpoint": 28.0, "hum": 96.0, "temp": 23.0, "op_mode": "heating"},
        "mau": {"hum": 60.0, "temp": 29.0},
        "heat_pump": "OFF",
        "gas_furnace": "OFF",
        "is_connected": True,
    },
    "onboard_sensor": {"temp": 25.0, "hum": 60.0},
    "network": {"active": "wifi", "status": {"ip": "192.168.96.69", "SSID": "SFSCWIFI", "signal": -60}},
    "power": {"source": "battery", "bat_level": 90},
    "error_code": 0,
    "operation_mode": {
        "mode": "CLOUD",
        "operation": {
            "operating_mode": "LOW_COST",
            "duration": 240,
            "source": "HP_HEAT",
            "running_time": 0,
            "initiated_by": "SFSC",
            "winter_setpoint": 21,
            "summer_setpoint": 24,
            "balance_point": 14,
            "building_design_heating_load": 1465,
        },
    },
    "last_publish": None,
    "last_payload": None,
    "publish_count": 0,
    "simulator_running": True,
}


def build_telemetry():
    """Generate a fresh temperature and humidity reading for every sensor."""
    with lock:
        ranges = state["ranges"]
        sensors = []
        for sensor in state["sensors"]:
            item = dict(sensor)
            item["temp"] = round(float(sensor["temp"]), 1)
            item["hum"] = round(float(sensor["hum"]), 1)
            sensors.append(item)

        hvac = {
            "thermostats1": dict(state["hvac"]["thermostats1"]),
            "thermostats2": dict(state["hvac"]["thermostats2"]),
            "mau": dict(state["hvac"]["mau"]),
            "heat_pump": state["hvac"]["heat_pump"],
            "gas_furnace": state["hvac"]["gas_furnace"],
            "is_connected": state["hvac"]["is_connected"],
        }
        onboard_sensor = {
            "temp": round(random.uniform(23.0, 28.0), 1),
            "hum": round(random.uniform(50.0, 70.0), 1),
        }
        state["onboard_sensor"] = onboard_sensor
        payload = {
            "lora_sensors": sensors,
            "hvac": hvac,
            "onboard_sensor": onboard_sensor,
            "network": dict(state["network"]),
            "power": dict(state["power"]),
            "error_code": int(state["error_code"]),
            "operation_mode": {
                "mode": state["operation_mode"]["mode"],
                "operation": dict(state["operation_mode"].get("operation", {})),
            },
        }
    low_cost_result = calculate_low_cost()
    if low_cost_result is not None:
        payload["low_cost"] = low_cost_result
        if low_cost_result.get("heating_source") == "HP_HEAT":
            payload["hvac"]["heat_pump"] = "ON"
            payload["hvac"]["gas_furnace"] = "OFF"
        elif low_cost_result.get("heating_source") == "FURNACE_HEAT":
            payload["hvac"]["heat_pump"] = "OFF"
            payload["hvac"]["gas_furnace"] = "ON"
    return payload


def on_connect(client, userdata, flags, rc, properties=None):
    global mqtt_connected, mqtt_status
    mqtt_connected = (rc == 0)
    mqtt_status = "Connected" if mqtt_connected else f"Connect failed (rc={rc})"
    print("[MQTT]", mqtt_status)
    if mqtt_connected:
        try:
            client.subscribe(ATTRIBUTE_TOPIC, qos=1)
            print("[MQTT] Subscribed:", ATTRIBUTE_TOPIC)
        except Exception as exc:
            print("[MQTT] Subscribe failed:", exc)


def on_disconnect(client, userdata, *args):
    global mqtt_connected, mqtt_status
    mqtt_connected = False
    mqtt_status = "Disconnected — retrying connection..."
    print("[MQTT]", mqtt_status)


def on_connect_fail(client, userdata):
    global mqtt_connected, mqtt_status
    mqtt_connected = False
    mqtt_status = f"Connection failed — retrying {MQTT_HOST}:{MQTT_PORT}"
    print("[MQTT]", mqtt_status)


def connect_mqtt():
    """Start the MQTT network loop and keep reconnecting automatically."""
    global mqtt_client, mqtt_status
    if not MQTT_ENABLED:
        mqtt_status = "MQTT disabled (dashboard simulation only)"
        return
    if mqtt is None:
        mqtt_status = "Missing dependency: install paho-mqtt"
        print("[MQTT]", mqtt_status)
        return

    missing = [f for f in (CERT_FILE, KEY_FILE, CA_FILE) if not os.path.isfile(f)]
    if missing:
        mqtt_status = "Missing certificate file(s): " + ", ".join(missing)
        print("[MQTT]", mqtt_status)
        return

    # Do not create multiple MQTT clients if start is requested more than once.
    if mqtt_client is not None:
        if mqtt_connected:
            mqtt_status = "Connected"
        return

    try:
        # Callback API VERSION1 supports both paho-mqtt 1.x and 2.x.
        try:
            mqtt_client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
                client_id=DEVICE_ID,
            )
        except (AttributeError, TypeError):
            mqtt_client = mqtt.Client(client_id=DEVICE_ID)

        mqtt_client.tls_set(
            ca_certs=CA_FILE,
            certfile=CERT_FILE,
            keyfile=KEY_FILE,
            cert_reqs=ssl.CERT_REQUIRED,
            tls_version=ssl.PROTOCOL_TLS_CLIENT,
        )
        mqtt_client.tls_insecure_set(False)
        mqtt_client.on_connect = on_connect
        mqtt_client.on_disconnect = on_disconnect
        mqtt_client.on_message = mqtt_on_message
        if hasattr(mqtt_client, "on_connect_fail"):
            mqtt_client.on_connect_fail = on_connect_fail

        mqtt_status = f"Connecting to {MQTT_HOST}:{MQTT_PORT}..."
        mqtt_connected = False
        # connect_async + loop_start allows automatic retries after startup failures
        # and unexpected broker disconnects.
        mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
        mqtt_client.loop_start()
        print("[MQTT]", mqtt_status)
    except Exception as exc:
        mqtt_connected = False
        mqtt_status = f"MQTT error: {exc}"
        print("[MQTT]", mqtt_status)



def get_energy_snapshot():
    """Return a JSON-safe view of prices, curves and the latest calculation."""
    with lock:
        return {
            "electricity_cost": low_cost_data["electricity_cost"],
            "gas_cost": low_cost_data["gas_cost"],
            "electricity_mode": low_cost_data["electricity_mode"],
            "gas_mode": low_cost_data["gas_mode"],
            "energy_interval": low_cost_data["energy_interval"],
            "tou_period": low_cost_data["tou_period"],
            "season": low_cost_data["season"],
            "result": dict(low_cost_data["result"]) if low_cost_data["result"] else None,
            "last_command_status": low_cost_data["last_command_status"],
            "curves_ready": bool(low_cost_data["hvac_curves"].get("ELECTRIC") and low_cost_data["hvac_curves"].get("GAS")),
        }


def get_sop_snapshot():
    with lock:
        return {
            "values": {key: dict(value) for key, value in sop_data["values"].items()},
            "timestamp": sop_data["timestamp"],
            "received_at": sop_data["received_at"],
        }


def request_sop_from_cloud():
    """Request the current SOP configuration using the existing REQUEST uplink."""
    if not MQTT_ENABLED or mqtt_client is None or not mqtt_connected:
        raise RuntimeError(f"MQTT is not connected: {mqtt_status}")

    request_payload = {
        "type": "REQUEST",
        "timestamp": int(time.time()),
        "data": {"type": "sop"},
    }
    info = mqtt_client.publish(REQUEST_TOPIC, json.dumps(request_payload), qos=1)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise RuntimeError(f"SOP request publish failed (rc={info.rc})")
    print("[MQTT] SOP REQUEST sent:", json.dumps(request_payload))
    return "SOP request sent to Cloud"


def safe_float(value):
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def interpolate_curve(curve, oat, value_key):
    if not curve or oat is None:
        return None
    points = []
    for item in curve:
        x = safe_float(item.get("oat"))
        y = safe_float(item.get(value_key))
        if x is not None and y is not None:
            points.append((x, y))
    if not points:
        return None
    points.sort(key=lambda point: point[0])
    if oat <= points[0][0]:
        return points[0][1]
    if oat >= points[-1][0]:
        return points[-1][1]
    for (x1, y1), (x2, y2) in zip(points, points[1:]):
        if x1 <= oat <= x2:
            if x2 == x1:
                return y1
            return y1 + (oat - x1) * (y2 - y1) / (x2 - x1)
    return None


def process_operation_mode_command(operation_mode):
    """Apply an operation_mode command received from Cloud."""
    if not isinstance(operation_mode, dict):
        return False

    requested_mode = str(operation_mode.get("mode", "")).upper()
    allowed_modes = {"CLOUD", "LOCAL_AUTO", "LOCAL_MANUAL"}
    if requested_mode not in allowed_modes:
        print(f"[OPERATION MODE] Ignored invalid mode: {requested_mode!r}")
        return False

    incoming_operation = operation_mode.get("operation", {})
    if not isinstance(incoming_operation, dict):
        incoming_operation = {}

    allowed_operating_modes = {"LOW_COST", "LOW_EMISSION", "MANUAL"}
    with lock:
        current_operation = dict(state["operation_mode"].get("operation", {}))

    # Keep existing values when a command does not include optional settings.
    updated_operation = current_operation
    operating_mode = incoming_operation.get("operating_mode")
    if operating_mode is not None:
        operating_mode = str(operating_mode).upper()
        if operating_mode not in allowed_operating_modes:
            print(f"[OPERATION MODE] Ignored invalid operating_mode: {operating_mode!r}")
            return False
        updated_operation["operating_mode"] = operating_mode

    string_fields = ("source", "initiated_by")
    numeric_fields = (
        "duration", "running_time", "winter_setpoint", "summer_setpoint",
        "balance_point", "building_design_heating_load",
    )

    for field in string_fields:
        if incoming_operation.get(field) is not None:
            updated_operation[field] = str(incoming_operation[field])

    for field in numeric_fields:
        if incoming_operation.get(field) is not None:
            value = safe_float(incoming_operation[field])
            if value is None:
                print(f"[OPERATION MODE] Invalid numeric field {field}: {incoming_operation[field]!r}")
                return False
            updated_operation[field] = int(value) if value.is_integer() else value

    with lock:
        state["operation_mode"] = {
            "mode": requested_mode,
            "operation": updated_operation,
        }

    print("[OPERATION MODE] Applied Cloud command:",
          json.dumps(state["operation_mode"], ensure_ascii=False))
    return True


def publish_operation_mode_confirmation(command_timestamp=None):
    """Publish the applied operation_mode state to the attribute uplink topic."""
    if not MQTT_ENABLED or mqtt_client is None or not mqtt_connected:
        raise RuntimeError(f"MQTT is not connected: {mqtt_status}")

    with lock:
        confirmed_operation_mode = {
            "mode": state["operation_mode"]["mode"],
            "operation": dict(state["operation_mode"].get("operation", {})),
        }

    confirmation_payload = {
        "type": "CONFIRM",
        "timestamp": int(time.time()),
        "data": {
            "operation_mode": confirmed_operation_mode,
        },
    }
    if command_timestamp is not None:
        confirmation_payload["command_timestamp"] = command_timestamp

    payload_text = json.dumps(confirmation_payload, separators=(",", ":"))
    info = mqtt_client.publish(REQUEST_TOPIC, payload_text, qos=1)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise RuntimeError(f"Operation mode confirmation publish failed (rc={info.rc})")

    print(f"[OPERATION MODE] Confirmation sent | {REQUEST_TOPIC} | {payload_text}")
    return confirmation_payload


def process_downlink(payload):
    """Consume operation-mode commands and Cloud energy/SOP updates."""
    if not isinstance(payload, dict):
        return
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        return

    # Apply COMMAND operation_mode and confirm the applied state on attribute/uplink.
    if str(payload.get("type", "")).upper() == "COMMAND":
        operation_mode = data.get("operation_mode")
        if isinstance(operation_mode, dict):
            command_applied = process_operation_mode_command(operation_mode)
            if command_applied:
                try:
                    publish_operation_mode_confirmation(payload.get("timestamp"))
                except Exception as exc:
                    print(f"[OPERATION MODE] Confirmation publish failed: {exc}")

    # Cloud replies to REQUEST with: {"type":"REQUEST","data":{"sop":{...}}}
    sop = data.get("sop")
    if isinstance(sop, dict):
        valid_sop = {}
        for key, config in sop.items():
            if isinstance(config, dict):
                valid_sop[str(key)] = {
                    "enabled": bool(config.get("enabled", False)),
                    "value": config.get("value"),
                }
        with lock:
            sop_data["values"] = valid_sop
            sop_data["timestamp"] = payload.get("timestamp")
            sop_data["received_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print("[SOP] Configuration updated:", json.dumps(valid_sop, ensure_ascii=False))

    energy_rate = data.get("energy_rate")
    if isinstance(energy_rate, dict):
        electricity_price = safe_float(energy_rate.get("electricity_price"))
        gas_price = safe_float(energy_rate.get("gas_price"))
        with lock:
            if electricity_price is not None and electricity_price > 0:
                low_cost_data["electricity_cost"] = electricity_price
            if gas_price is not None and gas_price > 0:
                low_cost_data["gas_cost"] = gas_price
            for source_key, target_key in (
                ("electricity_mode", "electricity_mode"),
                ("gas_mode", "gas_mode"),
                ("interval", "energy_interval"),
                ("tou_period", "tou_period"),
            ):
                if energy_rate.get(source_key) is not None:
                    low_cost_data[target_key] = energy_rate[source_key]

    if data.get("season") is not None:
        with lock:
            low_cost_data["season"] = data["season"]

    hvac = data.get("hvac")
    if isinstance(hvac, dict):
        curves = {}
        electric = hvac.get("ELECTRIC")
        gas = hvac.get("GAS")
        if isinstance(electric, list) and electric:
            curves["ELECTRIC"] = {"performance_curve": electric}
        if isinstance(gas, list) and gas:
            item = gas[0]
            curves["GAS"] = {
                "min_oat": safe_float(item.get("min_oat")),
                "max_oat": safe_float(item.get("max_oat")),
                "maximum_heating_capacity": safe_float(item.get("maximum_heating_capacity")),
                "efficiency": safe_float(item.get("efficiency")),
            }
        if curves:
            with lock:
                low_cost_data["hvac_curves"].update(curves)

    if any(key in data for key in ("energy_rate", "season", "hvac")):
        calculate_low_cost()


def publish_heating_source_config(heating_source):
    """Send a CONFIG command upstream when the recommended source changes."""
    if not MQTT_ENABLED or mqtt_client is None or not mqtt_connected:
        with lock:
            low_cost_data["last_command_status"] = "MQTT disconnected — source command not sent"
        return False

    config_payload = {
        "type": "CONFIG",
        "timestamp": int(time.time()),
        "data": {
            "operation_mode": {
                "mode": "LOCAL",
                "operation": {
                    "operating_mode": "LOW_COST",
                    "duration": 240,
                    "source": heating_source,
                    "running_time": 180,
                    "initiated_by": "SFSC",
                },
            }
        },
    }
    try:
        info = mqtt_client.publish(REQUEST_TOPIC, json.dumps(config_payload), qos=1)
        if info.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"MQTT publish rc={info.rc}")
        with lock:
            low_cost_data["last_command_status"] = f"Source command sent: {heating_source}"
        print("[LOW-COST] CONFIG sent:", json.dumps(config_payload))
        return True
    except Exception as exc:
        with lock:
            low_cost_data["last_command_status"] = f"Source command failed: {exc}"
        return False


def calculate_low_cost():
    """Apply the supplied A=eCOP/gEff and B=electricity/gas cost comparison."""
    with lock:
        electricity_cost = low_cost_data["electricity_cost"]
        gas_cost = low_cost_data["gas_cost"]
        curves = dict(low_cost_data["hvac_curves"])
        last_source = low_cost_data["last_heating_source"]
        season = low_cost_data["season"]
        tou_period = low_cost_data["tou_period"]
        oat_sensor = next((s for s in state["sensors"] if s["id"] == OAT_SENSOR_ID), None)
        oat = safe_float(oat_sensor.get("temp")) if oat_sensor else None

    def waiting(reason):
        result = {
            "mode": "LOW_COST", "status": "waiting", "reason": reason,
            "oat": oat, "electricity_cost": electricity_cost,
            "gas_cost": gas_cost, "tou_period": tou_period, "season": season,
            "heating_source": None,
        }
        with lock:
            low_cost_data["result"] = result
        return result

    if oat is None:
        return waiting("Waiting for outdoor temperature from Sensor 1")
    if electricity_cost is None or gas_cost is None:
        return waiting("Waiting for electricity price from Cloud")
    if electricity_cost <= 0 or gas_cost <= 0:
        return waiting("Invalid energy prices")
    electric = curves.get("ELECTRIC")
    gas = curves.get("GAS")
    if not electric or not gas:
        return waiting("Waiting for HVAC performance curves from Cloud")

    ecop = interpolate_curve(electric.get("performance_curve", []), oat, "cop")
    gas_eff_value = safe_float(gas.get("efficiency"))
    min_oat, max_oat = gas.get("min_oat"), gas.get("max_oat")
    if min_oat is not None and oat < min_oat:
        return waiting("Outdoor temperature is below the gas furnace operating range")
    if max_oat is not None and oat > max_oat:
        return waiting("Outdoor temperature is above the gas furnace operating range")
    if ecop is None or gas_eff_value is None:
        return waiting("Unable to calculate equipment efficiency")

    # Cloud may send efficiency as fraction (0.80 = 80%)
    # or percentage (80 = 80%). Normalize to a 0..1 fraction.
    gas_eff = gas_eff_value if 0 < gas_eff_value <= 1 else gas_eff_value / 100.0

    if ecop <= 0 or not 0 < gas_eff <= 1:
        return waiting("Invalid equipment efficiency")

    ratio_a = ecop / gas_eff
    ratio_b = electricity_cost / gas_cost
    if ratio_a > ratio_b:
        heating_source = "HP_HEAT"
        reason = "Electric heat pump has the lower operating cost"
    elif ratio_a < ratio_b:
        heating_source = "FURNACE_HEAT"
        reason = "Gas furnace has the lower operating cost"
    else:
        heating_source = last_source
        reason = "Equal operating cost — keep the previous source"

    result = {
        "mode": "LOW_COST", "status": "calculated",
        "oat": round(oat, 1), "ecop": round(ecop, 3),
        "gas_efficiency": round(gas_eff * 100.0, 2),
        "gas_eff": round(gas_eff, 4),
        "efficiency_ratio": round(ratio_a, 3),
        "tariff_ratio": round(ratio_b, 3),
        "electricity_cost": electricity_cost, "gas_cost": gas_cost,
        "tou_period": tou_period, "season": season,
        "heating_source": heating_source, "reason": reason,
    }
    with lock:
        low_cost_data["result"] = result
        should_send = heating_source != last_source
    if should_send and publish_heating_source_config(heating_source):
        with lock:
            low_cost_data["last_heating_source"] = heating_source
    return result


def mqtt_on_message(client, userdata, msg):
    try:
        payload = json.loads(msg.payload.decode("utf-8"))
        print("[MQTT DOWNLINK]", msg.topic, json.dumps(payload, ensure_ascii=False))
        process_downlink(payload)
    except Exception as exc:
        print("[MQTT] Downlink processing error:", exc)


def publish_loop():
    global mqtt_status
    last_request_time = 0
    request_types = ("energy_rate", "season", "hvac", "sop")
    while running:
        now = time.time()
        if mqtt_connected and now - last_request_time >= 60:
            for request_type in request_types:
                request_payload = {
                    "type": "REQUEST",
                    "timestamp": int(now),
                    "data": {"type": request_type},
                }
                try:
                    mqtt_client.publish(REQUEST_TOPIC, json.dumps(request_payload), qos=1)
                except Exception as exc:
                    print(f"[MQTT] Request {request_type} failed: {exc}")
            last_request_time = now
        with lock:
            is_running = state["simulator_running"]
            interval = max(1, min(3600, int(state["interval"])))
        if is_running:
            payload = build_telemetry()
            payload_text = json.dumps(payload, separators=(",", ":"))
            published = False
            if MQTT_ENABLED and mqtt_client and mqtt_connected:
                try:
                    result = mqtt_client.publish(TELEMETRY_TOPIC, payload_text, qos=1)
                    if result.rc == mqtt.MQTT_ERR_SUCCESS:
                        status = "Published"
                        published = True
                    else:
                        status = f"Publish failed (rc={result.rc})"
                except Exception as exc:
                    status = f"Publish error: {exc}"
            elif MQTT_ENABLED:
                status = mqtt_status
            else:
                status = "Simulation only — MQTT disabled"

            if published:
                with lock:
                    state["last_publish"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    state["last_payload"] = payload
                    state["publish_count"] += 1
            print(f"[SIM] {status} | {TELEMETRY_TOPIC} | {payload_text}")
        time.sleep(interval)


# ---------------------------------------------------------------------
# HTTP Dashboard (standard library, concurrent request handling)
# ---------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(BASE_DIR, "templates", "index.html")


def get_state_snapshot():
    with lock:
        return {
            "sensors": [dict(sensor) for sensor in state["sensors"]],
            "ranges": dict(state["ranges"]),
            "hvac": {
                "thermostats1": dict(state["hvac"]["thermostats1"]),
                "thermostats2": dict(state["hvac"]["thermostats2"]),
                "mau": dict(state["hvac"]["mau"]),
                "heat_pump": state["hvac"]["heat_pump"],
                "gas_furnace": state["hvac"]["gas_furnace"],
                "is_connected": state["hvac"]["is_connected"],
            },
            "onboard_sensor": dict(state["onboard_sensor"]),
            "interval": state["interval"],
            "operation_mode": {
                "mode": state["operation_mode"]["mode"],
                "operation": dict(state["operation_mode"].get("operation", {})),
            },
            "last_publish": state["last_publish"],
            "last_payload": state["last_payload"],
            "publish_count": state["publish_count"],
            "simulator_running": state["simulator_running"],
            "mqtt_status": mqtt_status,
            "mqtt_connected": mqtt_connected,
            "mqtt_host": MQTT_HOST,
            "mqtt_port": MQTT_PORT,
            "energy": get_energy_snapshot(),
            "sop": get_sop_snapshot(),
        }


def save_sensor_readings(data):
    incoming = data.get("sensors", [])
    if len(incoming) != 5:
        raise ValueError("Please provide readings for all 5 sensors")

    # Validate all readings first, then update state atomically.
    validated = []
    seen_ids = set()
    for item in incoming:
        sensor_id = int(item["id"])
        temp = round(float(item["temp"]), 1)
        hum = round(float(item["hum"]), 1)
        if sensor_id not in range(1, 6) or sensor_id in seen_ids:
            raise ValueError(f"Invalid or duplicate sensor ID: {sensor_id}")
        if not -40 <= temp <= 100:
            raise ValueError(f"Sensor {sensor_id}: temperature must be between -40 and 100 °C")
        if not 0 <= hum <= 100:
            raise ValueError(f"Sensor {sensor_id}: humidity must be between 0 and 100 %RH")
        validated.append((sensor_id, temp, hum))
        seen_ids.add(sensor_id)

    with lock:
        for sensor_id, temp, hum in validated:
            sensor = next(s for s in state["sensors"] if s["id"] == sensor_id)
            sensor["temp"] = temp
            sensor["hum"] = hum


def save_hvac_settings(data):
    """Validate and update HVAC values edited from the dashboard."""
    hvac = data.get("hvac", {})
    validated = {}
    for key in ("thermostats1", "thermostats2"):
        item = hvac.get(key, {})
        values = {}
        for field in ("setpoint", "hum", "temp"):
            value = round(float(item[field]), 1)
            if field == "hum" and not 0 <= value <= 100:
                raise ValueError(f"{key}.{field} must be between 0 and 100")
            if field in ("setpoint", "temp") and not -40 <= value <= 100:
                raise ValueError(f"{key}.{field} must be between -40 and 100")
            values[field] = value
        mode = str(item.get("op_mode", "heating")).lower()
        if mode not in ("heating", "cooling", "off", "auto"):
            raise ValueError(f"Invalid {key} operation mode")
        values["op_mode"] = mode
        validated[key] = values

    mau = hvac.get("mau", {})
    mau_hum = round(float(mau["hum"]), 1)
    mau_temp = round(float(mau["temp"]), 1)
    if not 0 <= mau_hum <= 100 or not -40 <= mau_temp <= 100:
        raise ValueError("MAU humidity must be 0-100 and temperature -40 to 100")
    validated["mau"] = {"hum": mau_hum, "temp": mau_temp}

    for field in ("heat_pump", "gas_furnace"):
        value = str(hvac.get(field, "OFF")).upper()
        if value not in ("ON", "OFF"):
            raise ValueError(f"{field} must be ON or OFF")
        validated[field] = value
    validated["is_connected"] = bool(hvac.get("is_connected", True))

    with lock:
        state["hvac"].update(validated)


def set_manual_hvac_mode(hvac_mode, operation_mode_mode):
    """Apply dashboard HVAC/control-mode selections and report them to Cloud."""
    hvac_mode = str(hvac_mode or "").strip().lower()
    if hvac_mode not in ("heating", "cooling"):
        raise ValueError("HVAC mode must be heating or cooling")

    operation_mode_mode = str(operation_mode_mode or "").strip().upper()
    allowed_modes = {"CLOUD", "LOCAL_AUTO", "LOCAL_MANUAL"}
    if operation_mode_mode not in allowed_modes:
        raise ValueError("operation_mode.mode must be CLOUD, LOCAL_AUTO, or LOCAL_MANUAL")

    with lock:
        # Keep the selected thermostat modes synchronized with the dashboard mode.
        state["hvac"]["thermostats1"]["op_mode"] = hvac_mode
        state["hvac"]["thermostats2"]["op_mode"] = hvac_mode

        if hvac_mode == "cooling":
            source = "COOLING"
        elif state["hvac"].get("gas_furnace") == "ON" and state["hvac"].get("heat_pump") != "ON":
            source = "FURNACE_HEAT"
        else:
            source = "HP_HEAT"

        current = dict(state["operation_mode"].get("operation", {}))
        current.update({
            "source": source,
            "initiated_by": "SFSC",
        })
        state["operation_mode"] = {"mode": operation_mode_mode, "operation": current}
        confirmed = {
            "mode": state["operation_mode"]["mode"],
            "operation": dict(state["operation_mode"]["operation"]),
        }

    if not MQTT_ENABLED or mqtt_client is None or not mqtt_connected:
        raise RuntimeError(f"Operation mode updated locally, but MQTT uplink was not sent: {mqtt_status}")

    message = {
        "type": "CONFIG",
        "timestamp": int(time.time()),
        "data": {"operation_mode": confirmed},
    }
    payload_text = json.dumps(message, separators=(",", ":"))
    info = mqtt_client.publish(REQUEST_TOPIC, payload_text, qos=1)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise RuntimeError(f"Operation mode uplink failed (rc={info.rc})")

    print(f"[OPERATION MODE] Uplink sent | {REQUEST_TOPIC} | {payload_text}")
    return {
        "ok": True,
        "message": f"{operation_mode_mode} / {hvac_mode.title()} applied and operation_mode sent to Cloud",
        "operation_mode": confirmed,
    }


def publish_current_telemetry():
    payload = build_telemetry()
    payload_text = json.dumps(payload, separators=(",", ":"))

    if MQTT_ENABLED and mqtt_client and mqtt_connected:
        result = mqtt_client.publish(TELEMETRY_TOPIC, payload_text, qos=1)
        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            raise RuntimeError(f"MQTT publish failed (rc={result.rc})")
        message = "Telemetry published to MQTT"
    elif MQTT_ENABLED:
        raise RuntimeError(f"MQTT is not connected: {mqtt_status}")
    else:
        message = "Telemetry generated (MQTT disabled)"

    if MQTT_ENABLED and mqtt_client and mqtt_connected:
        with lock:
            state["last_publish"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            state["last_payload"] = payload
            state["publish_count"] += 1

    print(f"[SIM] {TELEMETRY_TOPIC} | {payload_text}")
    return message


class SimulatorRequestHandler(BaseHTTPRequestHandler):
    server_version = "SFSCM-Simulator/1.0"

    def log_message(self, fmt, *args):
        print("[HTTP]", self.address_string(), "-", fmt % args)

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                raise ValueError("Invalid request body size")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid JSON request body") from exc

    def do_GET(self):
        path = urlparse(self.path).path

        if path == "/":
            try:
                with open(HTML_FILE, "r", encoding="utf-8") as file:
                    html = file.read()
                html = html.replace("{{device_id}}", DEVICE_ID)
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError as exc:
                self.send_json({"error": f"Unable to load dashboard: {exc}"}, 500)
            return

        if path == "/api/state":
            self.send_json(get_state_snapshot())
            return

        self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path

        try:
            if path == "/api/operation-mode":
                data = self.read_json()
                result = set_manual_hvac_mode(data.get("hvac_mode"), data.get("operation_mode_mode"))
                self.send_json(result)
                return

            if path == "/api/apply":
                data = self.read_json()
                save_sensor_readings(data)
                save_hvac_settings(data)
                calculate_low_cost()
                self.send_json({"ok": True, "message": "Sensor and HVAC settings saved"})
                return

            if path == "/api/sensors":
                data = self.read_json()
                save_sensor_readings(data)
                self.send_json({"ok": True, "message": "Sensor readings saved"})
                return

            if path == "/api/publish":
                message = publish_current_telemetry()
                self.send_json({"ok": True, "message": message})
                return

            if path == "/api/hvac":
                data = self.read_json()
                save_hvac_settings(data)
                self.send_json({"ok": True, "message": "HVAC settings saved"})
                return

            if path == "/api/sop/request":
                message = request_sop_from_cloud()
                self.send_json({"ok": True, "message": message})
                return

            if path == "/api/start":
                with lock:
                    state["simulator_running"] = True
                if MQTT_ENABLED and mqtt_client is None:
                    connect_mqtt()
                self.send_json({"ok": True, "message": "Simulator started; MQTT connection is being established"})
                return

            if path == "/api/stop":
                with lock:
                    state["simulator_running"] = False
                self.send_json({"ok": True, "message": "Simulator stopped"})
                return

            self.send_json({"error": "Not found"}, 404)

        except (ValueError, KeyError, TypeError) as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"ok": False, "error": str(exc)}, 503)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


def main():
    global running

    connect_mqtt()
    threading.Thread(target=publish_loop, daemon=True, name="telemetry-publisher").start()

    server = ThreadingHTTPServer(("0.0.0.0", 5000), SimulatorRequestHandler)
    server.daemon_threads = True

    print("SFSCM Sensor Simulator is running")
    print("Dashboard: http://localhost:5000")
    print(f"Device ID: {DEVICE_ID}")
    print(f"Telemetry topic: {TELEMETRY_TOPIC}")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping simulator...")
    finally:
        running = False
        server.shutdown()
        server.server_close()
        if mqtt_client:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()


if __name__ == "__main__":
    main()
