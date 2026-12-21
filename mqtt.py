import collections
from datetime import datetime
import json
import math
import os
import re
import threading
import time

import paho.mqtt.client as mqtt

from units import convert_f_to_c, convert_c_to_k, convert_mps_to_mph
from meteorological import dew_point, heat_index, wind_chill, frost_point, cloudbase

TOPIC_PREFIX = "mqtt-wx"
TOPIC_LIGHTNING_COUNT = f"{TOPIC_PREFIX}/lightning_count"
TOPIC_RAIN_24H = f"{TOPIC_PREFIX}/rain_24h"

RAIN_WINDOW_SECONDS = 24 * 60 * 60
MIGRATION_TIMEOUT_SECONDS = 5
RECONNECT_MIN_DELAY_SECONDS = 1
RECONNECT_MAX_DELAY_SECONDS = 60

NON_FINITE_TOKEN = re.compile(r'(?<=[:\[,])(\s*)[-+]?(?:nan|inf(?:inity)?)(?=\s*[,}\]])', re.IGNORECASE)


def parse_payload(payload):
    """Parse a JSON object payload, mapping NaN and Infinity (any case) to None. Return None if the payload is not a JSON object."""
    try:
        data = json.loads(payload, parse_constant=lambda _: None)
    except json.JSONDecodeError:
        try:
            data = json.loads(NON_FINITE_TOKEN.sub(r'\1null', payload), parse_constant=lambda _: None)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    return data


class MQTTClient:

    def __init__(self,
                 mqtt_host,
                 mqtt_username,
                 mqtt_password,
                 input_topic_weather,
                 input_topic_indoor,
                 input_topic_lightning,
                 input_topic_light,
                 input_topic_pressure,
                 input_topic_particle_sensor,
                 input_topic_co2,
                 output_topic,
                 state_file):
        self.output_data = {}
        self.previous_output_data = {}

        self.mqtt_host = mqtt_host
        self.input_topic_weather = input_topic_weather
        self.input_topic_co2 = input_topic_co2
        self.input_topic_indoor = input_topic_indoor
        self.input_topic_lightning = input_topic_lightning
        self.input_topic_light = input_topic_light
        self.input_topic_pressure = input_topic_pressure
        self.input_topic_particle_sensor = input_topic_particle_sensor
        self.output_topic = output_topic

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.username_pw_set(mqtt_username, mqtt_password)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect
        self.client.on_connect_fail = self.on_connect_fail
        self.client.reconnect_delay_set(RECONNECT_MIN_DELAY_SECONDS, RECONNECT_MAX_DELAY_SECONDS)

        self.total_lightning_strikes = 0

        self.rain = -1
        self.rain_events = collections.deque()

        self.state_file = state_file
        self.state_lock = threading.Lock()
        self.migrating = False
        self.migrated_topics = set()
        self.migration_timer = None
        self.load_state()

    def load_state(self):
        try:
            with open(self.state_file) as f:
                state = json.load(f)
        except FileNotFoundError:
            if not os.access(os.path.dirname(os.path.abspath(self.state_file)), os.W_OK):
                raise PermissionError(f"State file directory for {self.state_file} is not writable")
            print(f"No state file at {self.state_file}, migrating from retained topics")
            self.migrating = True
            return
        self.rain_events = collections.deque((ts, delta) for ts, delta in state.get("rain_events", []))
        self.rain = state.get("rain_mm", -1)
        self.total_lightning_strikes = state.get("lightning_count", 0)
        self.prune_rain_events(time.time())
        self.output_data["rain"] = self.rain_total()

    def save_state(self):
        state = {
            "rain_events": list(self.rain_events),
            "rain_mm": self.rain,
            "lightning_count": self.total_lightning_strikes,
        }
        tmp_file = f"{self.state_file}.tmp"
        with open(tmp_file, "w") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, self.state_file)
        dir_fd = os.open(os.path.dirname(os.path.abspath(self.state_file)), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def publish_state(self):
        self.client.publish(TOPIC_LIGHTNING_COUNT, str(self.total_lightning_strikes), retain=True)
        self.client.publish(TOPIC_RAIN_24H, json.dumps(list(self.rain_events)), retain=True)

    def prune_rain_events(self, now):
        pruned = False
        while self.rain_events and now - self.rain_events[0][0] >= RAIN_WINDOW_SECONDS:
            self.rain_events.popleft()
            pruned = True
        return pruned

    def rain_total(self):
        return round(sum(d for _, d in self.rain_events), 2)

    def migrate_message(self, topic, payload):
        if topic == TOPIC_LIGHTNING_COUNT:
            try:
                self.total_lightning_strikes = max(self.total_lightning_strikes, int(payload))
            except ValueError:
                pass
        elif topic == TOPIC_RAIN_24H:
            try:
                self.rain_events = collections.deque((ts, delta) for ts, delta in json.loads(payload))
                self.prune_rain_events(time.time())
                self.output_data["rain"] = self.rain_total()
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
        self.migrated_topics.add(topic)

    def finish_migration(self):
        with self.state_lock:
            if not self.migrating:
                return
            self.migrating = False
            if self.migration_timer is not None:
                self.migration_timer.cancel()
            self.save_state()
        print(f"Migrated state to {self.state_file}: {self.total_lightning_strikes} lightning strikes, {len(self.rain_events)} rain events")
        self.client.unsubscribe(TOPIC_LIGHTNING_COUNT)
        self.client.unsubscribe(TOPIC_RAIN_24H)
        self.publish_state()
        self.subscribe_inputs(self.client)

    def subscribe_inputs(self, client):
        client.subscribe(self.input_topic_weather)
        client.subscribe(self.input_topic_indoor)
        client.subscribe(self.input_topic_lightning)
        client.subscribe(self.input_topic_light)
        client.subscribe(self.input_topic_pressure)
        client.subscribe(self.input_topic_particle_sensor)
        client.subscribe(self.input_topic_co2)

    def start(self):
        self.client.connect_async(self.mqtt_host, 1883, 60)
        self.client.loop_forever(retry_first_connection=True)

    def stop(self):
        self.client.disconnect()

    # Define the on_message function for the MQTT client
    def on_message(self, client, userdata, message):
        # Get the message payload as a JSON string
        try:
            payload = message.payload.decode('utf-8')
        except UnicodeDecodeError:
            print(f"Warning: skipping non-UTF-8 payload on {message.topic}")
            return
        self.previous_output_data = self.output_data.copy()

        if message.topic in (TOPIC_LIGHTNING_COUNT, TOPIC_RAIN_24H):
            with self.state_lock:
                if not self.migrating or not message.retain:
                    return
                self.migrate_message(message.topic, payload)
                migrated = len(self.migrated_topics) == 2
            if migrated:
                self.finish_migration()
            return

        if self.migrating:
            return

        # Convert the JSON string to a Python dictionary
        data = parse_payload(payload)
        if data is None:
            print(f"Warning: skipping invalid JSON payload on {message.topic}: {payload[:200]!r}")
            return

        # Determine which input topic the message came from and update the output data accordingly
        if message.topic == self.input_topic_weather:
            if "battery_ok" in data and data["battery_ok"] is not None:
                self.output_data["outTempBatteryStatus"] = 0 if data["battery_ok"] else 1
            if "temperature_F" in data and data["temperature_F"] is not None:
                self.output_data["outTemp"] = round(convert_f_to_c(data["temperature_F"]), 1)
            if "humidity" in data and data["humidity"] is not None:
                self.output_data["outHumidity"] = data["humidity"]
            if "wind_dir_deg" in data and data["wind_dir_deg"] is not None:
                self.output_data["windDir"] = data["wind_dir_deg"]
            if "wind_avg_m_s" in data and data["wind_avg_m_s"] is not None:
                self.output_data["windSpeed"] = data["wind_avg_m_s"]
            if "wind_max_m_s" in data and data["wind_max_m_s"] is not None:
                self.output_data["windGust"] = data["wind_max_m_s"]
            uv = data.get("uvi")
            if uv is None:
                uv = data.get("uv")
            if uv is not None:
                self.output_data["UV"] = uv / 10
            if "rssi" in data and data["rssi"] is not None:
                self.output_data["outRSSI"] = data["rssi"]
            if "snr" in data and data["snr"] is not None:
                self.output_data["outSNR"] = data["snr"]
            if "noise" in data and data["noise"] is not None:
                self.output_data["outNoise"] = data["noise"]
            # self.output_data["luminosity"] = data["light_lux"]
            if "light_lux" in data and data["light_lux"] is not None:
                self.output_data["radiation"] = data["light_lux"]/126.7

            if "humidity" in data and "temperature_F" in data and data["humidity"] is not None and data["temperature_F"] is not None:
                self.output_data["heatindex"] = round(convert_f_to_c(
                    heat_index(data["temperature_F"], data["humidity"])
                ), 1)
            if "wind_avg_m_s" in data and "temperature_F" in data and data["wind_avg_m_s"] is not None and data["temperature_F"] is not None:
                wc, shouldWC = wind_chill(data["temperature_F"], convert_mps_to_mph(data["wind_avg_m_s"]))
                if shouldWC:
                    self.output_data["windchill"] = round(convert_f_to_c(wc), 1)
                else:
                    if "windchill" in self.output_data:
                        self.output_data.pop("windchill")
            if "temperature_F" in data and "humidity" in data and data["temperature_F"] is not None and data["humidity"] is not None:
                self.output_data["dewpoint"] = round(convert_f_to_c(dew_point(data["temperature_F"], data["humidity"])), 1)
            if "dewpoint" in self.output_data and "outTemp" in self.output_data and self.output_data["dewpoint"] is not None and self.output_data["outTemp"] is not None:
                self.output_data["frostpoint"] = round(
                    convert_f_to_c(frost_point(
                        convert_c_to_k(self.output_data["outTemp"]),
                        convert_c_to_k(self.output_data["dewpoint"]))
                    ), 1)

            if "outTemp" in self.output_data and "dewpoint" in self.output_data and self.output_data["outTemp"] is not None and self.output_data["dewpoint"] is not None:
                # We add a flat 9ft to the cloudbase calculation to account for the height of the sensor
                # We also add the field elevation of 363.2 meters
                self.output_data["cloudbase"] = round(cloudbase(self.output_data["outTemp"], self.output_data["dewpoint"]) + 2.7432 + 363.2, 1)

            # Accumulate 24h rolling rain total
            if "rain_mm" in data and data["rain_mm"] is not None:
                now = time.time()
                previous_rain = self.rain
                if self.rain == -1:
                    # First reading — establish baseline, no delta yet
                    self.rain = data["rain_mm"]
                elif self.rain < data["rain_mm"]:
                    # Rain increased — record the delta
                    delta = data["rain_mm"] - self.rain
                    self.rain = data["rain_mm"]
                    self.rain_events.append((now, delta))
                elif self.rain > data["rain_mm"]:
                    # Rain counter reset — re-establish baseline
                    self.rain = data["rain_mm"]
                # else: no change, nothing to record

                # Prune events older than 24h
                pruned = self.prune_rain_events(now)

                self.output_data["rain"] = self.rain_total()

                if pruned or self.rain != previous_rain:
                    self.save_state()
                    client.publish(TOPIC_RAIN_24H, json.dumps(list(self.rain_events)), retain=True)
        elif message.topic == self.input_topic_indoor:
            # The indoor unit sometimes reports a negative temperature
            # The indoor unit sometimes reports a humidity much lower than the previous reading
            # Ignore these values
            temperature = data.get("temperature")
            humidity = data.get("humidity")
            if temperature is None or humidity is None:
                return
            if temperature < 0 or temperature > 50 or humidity < 0 or humidity > 100:
                return

            self.output_data["inTemp"] = round(temperature, 1)
            self.output_data["inHumidity"] = humidity
            if "tvoc" in data and data["tvoc"] is not None:
                self.output_data["tvoc"] = round(data["tvoc"] * 0.001, 4)

        elif message.topic == self.input_topic_particle_sensor:
            if "pm10" in data and data["pm10"] is not None:
                self.output_data["pm1_0"] = round(data["pm10"], 2)
            if "pm25" in data and data["pm25"] is not None:
                self.output_data["pm2_5"] = round(data["pm25"], 2)

        elif message.topic == self.input_topic_lightning:
            if "presence" in data and data["presence"] is False:
                if "lightning_energy" in self.output_data:
                    self.output_data.pop("lightning_energy")
                if "lightning_distance" in self.output_data:
                    self.output_data.pop("lightning_distance")
                return
            self.total_lightning_strikes += 1
            self.output_data["lightning_strike_count"] = self.total_lightning_strikes
            self.save_state()
            self.client.publish(TOPIC_LIGHTNING_COUNT, str(self.total_lightning_strikes), retain=True)
            if "energy" in data and data["energy"] is not None:
                self.output_data["lightning_energy"] = data["energy"]
                # The AS3935 sensor reports the distance at arbitrary km intervals
                # Fix that by using the energy value to calculate the distance
                if data["energy"] > 0:
                    self.output_data["lightning_distance"] = round(2100 / math.sqrt(data["energy"]), 1)

        elif message.topic == self.input_topic_light:
            if "lux" in data and data["lux"] is not None:
                self.output_data["luminosity"] = data["lux"]

        elif message.topic == self.input_topic_pressure:
            # self.output_data["outTemp"] = round(data["temperature"], 1)
            if "pressure" in data and data["pressure"] is not None:
                self.output_data["barometer"] = round(data["pressure"], 2)

        elif message.topic == self.input_topic_co2:
            if "co2" in data and data["co2"] is not None:
                self.output_data["co2"] = data["co2"]

        if self.sanity_check(self.output_data, self.previous_output_data):
            self.output_data["dateTime"] = time.mktime(datetime.now().astimezone().timetuple())
            # Publish the updated output data as a JSON string on the output topic
            client.publish(self.output_topic, json.dumps(self.output_data))

    def sanity_check(self, data, prev_data):
        # Check that the values are within the expected range
        if "outTemp" in data and (data["outTemp"] < -50 or data["outTemp"] > 150 or abs(data["outTemp"]-prev_data.get("outTemp", data["outTemp"])) > 30):
            return False
        if "outHumidity" in data and (data["outHumidity"] < 0 or data["outHumidity"] > 100 or abs(data["outHumidity"]-prev_data.get("outHumidity", data["outHumidity"])) > 30):
            return False
        if "windDir" in data and (data["windDir"] < 0 or data["windDir"] > 360):
            return False
        if "windSpeed" in data and (data["windSpeed"] < 0 or data["windSpeed"] > 200):
            return False
        if "windGust" in data and (data["windGust"] < 0 or data["windGust"] > 200):
            return False
        if "heatindex" in data and (data["heatindex"] < -50 or data["heatindex"] > 150):
            return False
        if "windchill" in data and (data["windchill"] < -50 or data["windchill"] > 150):
            return False
        if "dewpoint" in data and (data["dewpoint"] < -50 or data["dewpoint"] > 150):
            return False
        if "frostpoint" in data and (data["frostpoint"] < -50 or data["frostpoint"] > 150):
            return False
        if "inTemp" in data and (data["inTemp"] < -50 or data["inTemp"] > 150 or abs(data["inTemp"]-prev_data.get("inTemp", data["inTemp"])) > 30):
            return False
        if "inHumidity" in data and (data["inHumidity"] < 0 or data["inHumidity"] > 100 or abs(data["inHumidity"]-prev_data.get("inHumidity", data["inHumidity"])) > 30):
            return False
        return True

    # Define the on_connect function for the MQTT client
    def on_connect(self, client, userdata, flags, reason_code, properties):
        print("Connected with result code "+str(reason_code))
        if reason_code.is_failure:
            return
        with self.state_lock:
            if self.migrating:
                client.subscribe(TOPIC_LIGHTNING_COUNT)
                client.subscribe(TOPIC_RAIN_24H)
                if self.migration_timer is None:
                    self.migration_timer = threading.Timer(MIGRATION_TIMEOUT_SECONDS, self.finish_migration)
                    self.migration_timer.daemon = True
                    self.migration_timer.start()
                return
        self.publish_state()
        # Subscribe to the input topics
        self.subscribe_inputs(client)

    # Define the on_disconnect function for the MQTT client
    def on_disconnect(self, client, userdata, flags, reason_code, properties):
        if reason_code != 0:
            print(f"Disconnected from MQTT broker ({reason_code}), reconnecting")

    def on_connect_fail(self, client, userdata):
        print(f"Could not connect to MQTT broker at {self.mqtt_host}, retrying")
