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
DEVICE_ID = os.getenv("DEVICE_ID", "DEV-260923-000000001")
MQTT_HOST = os.getenv("MQTT_HOST", "sfscm.net")
MQTT_PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_ENABLED = os.getenv("MQTT_ENABLED", "0").lower() in ("1", "true", "yes")

CERT_FILE = os.getenv("MQTT_CERT", f"{DEVICE_ID}.crt")
KEY_FILE = os.getenv("MQTT_KEY", f"{DEVICE_ID}.key")
CA_FILE = os.getenv("MQTT_CA", "sfscm.pem")

TELEMETRY_TOPIC = f"device/{DEVICE_ID}/telemetry"
ATTRIBUTE_TOPIC = f"device/{DEVICE_ID}/attribute/downlink"

lock = threading.RLock()
mqtt_client = None
mqtt_connected = False
mqtt_status = "MQTT disabled"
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
    "thermostats": {
        "thermostats1": {"setpoint": 70, "humidity": 45, "temperature": 71.0, "op_mode": "cooling"},
        "thermostats2": {"setpoint": 70, "humidity": 50, "temperature": 69.0, "op_mode": "heating"},
    },
    "heatpump": "OFF",
    "gas_furnace": "OFF",
    "network": {"active": "wifi", "status": {"ip": "192.168.96.69", "SSID": "SFSCWIFI", "signal": -60}},
    "power": {"source": "battery", "bat_level": 90},
    "error_code": 0,
    "operation_mode": {
        "mode": "local_manual",
        "operation": {
            "heat_source": "HEATPUMP",
            "return_to_cloud_after_min": 240,
            "time_remaining_min": 120,
            "initiated_by": "Admin",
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

        t1 = dict(state["thermostats"]["thermostats1"])
        t2 = dict(state["thermostats"]["thermostats2"])
        payload = {
            "lora_sensors": sensors,
            "hvac": {
                "thermostats1": t1,
                "thermostats2": t2,
                "heatpump": state["heatpump"],
                "gas_furnace": state["gas_furnace"],
            },
            "network": dict(state["network"]),
            "power": dict(state["power"]),
            "error_code": int(state["error_code"]),
            "operation_mode": dict(state["operation_mode"]),
        }
    return payload


def on_connect(client, userdata, flags, rc, properties=None):
    global mqtt_connected, mqtt_status
    mqtt_connected = (rc == 0)
    mqtt_status = "Connected" if mqtt_connected else f"Connect failed (rc={rc})"
    print("[MQTT]", mqtt_status)


def on_disconnect(client, userdata, *args):
    global mqtt_connected, mqtt_status
    mqtt_connected = False
    mqtt_status = "Disconnected"
    print("[MQTT] Disconnected")


def connect_mqtt():
    global mqtt_client, mqtt_status
    if not MQTT_ENABLED:
        mqtt_status = "MQTT disabled (dashboard simulation only)"
        return
    if mqtt is None:
        mqtt_status = "Missing dependency: install paho-mqtt"
        return
    missing = [f for f in (CERT_FILE, KEY_FILE, CA_FILE) if not os.path.isfile(f)]
    if missing:
        mqtt_status = "Missing certificate file(s): " + ", ".join(missing)
        print("[MQTT]", mqtt_status)
        return

    try:
        # Callback API VERSION1 keeps compatibility with paho-mqtt 1.x and 2.x.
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
        mqtt_client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
        mqtt_client.loop_start()
        mqtt_status = f"Connecting to {MQTT_HOST}:{MQTT_PORT}"
    except Exception as exc:
        mqtt_status = f"MQTT error: {exc}"
        print("[MQTT]", mqtt_status)


def publish_loop():
    global mqtt_status
    while running:
        with lock:
            is_running = state["simulator_running"]
            interval = max(1, min(3600, int(state["interval"])))
        if is_running:
            payload = build_telemetry()
            payload_text = json.dumps(payload, separators=(",", ":"))
            if MQTT_ENABLED and mqtt_client and mqtt_connected:
                try:
                    result = mqtt_client.publish(TELEMETRY_TOPIC, payload_text, qos=1)
                    if result.rc == mqtt.MQTT_ERR_SUCCESS:
                        status = "Published"
                    else:
                        status = f"Publish failed (rc={result.rc})"
                except Exception as exc:
                    status = f"Publish error: {exc}"
            elif MQTT_ENABLED:
                status = mqtt_status
            else:
                status = "Simulation only — MQTT disabled"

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
            "thermostats": {
                key: dict(value) for key, value in state["thermostats"].items()
            },
            "heatpump": state["heatpump"],
            "gas_furnace": state["gas_furnace"],
            "interval": state["interval"],
            "operation_mode": dict(state["operation_mode"]),
            "last_publish": state["last_publish"],
            "last_payload": state["last_payload"],
            "publish_count": state["publish_count"],
            "simulator_running": state["simulator_running"],
            "mqtt_status": mqtt_status,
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
            if path == "/api/sensors":
                data = self.read_json()
                save_sensor_readings(data)
                self.send_json({"ok": True, "message": "Sensor readings saved"})
                return

            if path == "/api/publish":
                message = publish_current_telemetry()
                self.send_json({"ok": True, "message": message})
                return

            if path == "/api/start":
                with lock:
                    state["simulator_running"] = True
                self.send_json({"ok": True, "message": "Simulator started"})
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
