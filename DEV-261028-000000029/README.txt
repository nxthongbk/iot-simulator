SFSCM Sensor Simulator V7

Files:
- app.py
- templates/index.html

Install:
  pip install paho-mqtt

Place the device certificate, private key and CA certificate beside app.py
(or configure MQTT_CERT, MQTT_KEY and MQTT_CA). Configure DEVICE_ID,
MQTT_HOST and MQTT_PORT as needed, then run:
  python app.py

Low-cost heating:
- Requests energy_rate, season and hvac from Cloud on MQTT attribute/uplink.
- Subscribes to device/<DEVICE_ID>/attribute/downlink.
- Uses Sensor 1 temperature as OAT.
- Calculates A = eCOP / gas_efficiency_decimal.
- Calculates B = electricity_price / gas_price.
- A > B: recommends HP_HEAT; A < B: recommends FURNACE_HEAT.
- Sends a CONFIG command when the recommendation changes.
- Includes the latest calculation in telemetry under "low_cost".
