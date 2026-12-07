import json
from multiprocessing import Lock
import time
from typing import Optional
from flask import Flask, render_template
from flask_socketio import SocketIO, join_room, leave_room

from blue_green_storage import BGStore
from robot_camera import register_robot_camera
from robot_diagnostics import LOAD_FIELDS, ROBOT_STATUS_ROOM, RobotDiagnostics

from argparse import ArgumentParser
import yaml
import zmq
from google.protobuf import json_format
from google.protobuf.message import DecodeError

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[3] / "control_decoder"))
from decoder.robot_control_proto import telemetry_pb2

parser = ArgumentParser()
parser.add_argument("--config", default="config.yml")
args = parser.parse_args()

config = yaml.safe_load(open(args.config))

if config["ether"]["api_version"] != 3:
    raise Exception("Only Ether v3 is supported")

app = Flask(
    __name__,
    template_folder="static",
)
app.config["SECRET_KEY"] = "secret!"
sio = SocketIO(app, cors_allowed_origins="*")
register_robot_camera(app, sio.async_mode)

version = "version unknown"
import os

if os.environ.get("VERSION"):
    version = "v" + os.environ.get("VERSION").replace('"', "")


import zmq

sprite_store = BGStore()
telemetry_store = BGStore()

visibility = {}
layer_heigh: dict[str, float] = {}

feed_lock = Lock()
last_feed_update = time.time()

geometry_lock = Lock()
geometry_data: Optional[dict] = None
geometry_data_updated: bool = True

context = zmq.Context()
s_signals = context.socket(zmq.PUB)
s_signals.connect(config["ether"]["s_signals_sub_url"])

def update_layer(layer_name: str, data):
    if layer_name not in layer_heigh:
        height = 1
        if "height" in data:
            height = data["height"]
            
        used_heights = set()
        for _, h in layer_heigh.items():
            used_heights.add(h)

        while height in used_heights:
            height += 0.001
        layer_heigh.update({layer_name: height})

    else:
        data["height"] = layer_heigh[layer_name]

    sprite_store.write({layer_name: data})
    if layer_name not in visibility:
        visibility[layer_name] = data["is_visible"]
    else:
        data["is_visible"] = visibility[layer_name]

    if layer_name == "vision_feed":
        if len(data["data"]) > 1:
            with feed_lock:
                global last_feed_update
                last_feed_update = time.time()

def diagnostics_vision_feed():
    with feed_lock:
        if time.time() - last_feed_update >= 3:
            return ()
    return sprite_store.fetch().get("vision_feed", {}).get("data") or ()


robot_diagnostics = RobotDiagnostics(diagnostics_vision_feed)


def update_telemetry_data(data):
    telemetry_store.write(data)

def update_geometry_data(data):
    with geometry_lock:
        global geometry_data, geometry_data_updated
        if geometry_data != data:
            geometry_data = data
            geometry_data_updated = True

def _move_layer(layer_name: str, direction: str):
    if layer_name not in layer_heigh:
        print('Wrong command "move_layer": unknown layer', layer_name)
        return

    layers = []
    for name, h in layer_heigh.items():
        layers.append((name, float(h)))

    if not layers:
        return

    layers.sort(key=lambda x: x[1])  # по возрастанию height

    index = None
    for i, (name, _) in enumerate(layers):
        if name == layer_name:
            index = i
            break

    if direction == "up":
        if index == 0:
            return
        other_index = index - 1
    elif direction == "down":
        if index == len(layers) - 1:
            return
        other_index = index + 1
    else:
        return

    name1, h1 = layers[index]
    name2, h2 = layers[other_index]

    layer_heigh[name1] = h2
    layer_heigh[name2] = h1

    current_sprites = sprite_store.fetch()
    for name in (name1, name2):
        layer_data = current_sprites.get(name)
        if layer_data is not None:
            layer_data["height"] = layer_heigh[name]
            sprite_store.write({name: layer_data})


@app.route("/")
def index():
    return render_template("index.html")


# SocketIO events
@sio.on("connect")
def connect():
    print(f"Client connected")
    if geometry_data is not None:
        sio.emit("update_geometry", geometry_data)
    sio.emit("update_version", version)


@sio.on("disconnect")
def disconnect():
    print(f"Client disconnected")


@sio.on("watch_robot_status")
def watch_robot_status(enabled):
    if enabled is True:
        join_room(ROBOT_STATUS_ROOM)
    elif enabled is False:
        leave_room(ROBOT_STATUS_ROOM)


@sio.on("poll_robot_diagnostics")
def poll_robot_diagnostics(request_data):
    return robot_diagnostics.poll(request_data)


@sio.on("updated_ui_state")
def update_ui_state(data):
    pass


@sio.on("send_signal")
def send_signal(data):
    s_signals.send_json(data)


@sio.on("clear_layers")
def clear_layers(data):
    visibility.clear()
    layer_heigh.clear()
    sprite_store.clear()


@sio.on("clear_telemetry")
def clear_telemetry(data):
    telemetry_store.clear()

@sio.on("toggle_layer_visibility")
def toggle_layer_visibility(key):
    visibility[key] = not visibility[key]

@sio.on("move_layer_up")
def move_layer_up(layer_name):
    _move_layer(layer_name, "up")


@sio.on("move_layer_down")
def move_layer_down(layer_name):
    _move_layer(layer_name, "down")


def update_sprites():
    print("Update sprites enter")

    context = zmq.Context()
    s_draw = context.socket(zmq.SUB)
    s_draw.connect(config["ether"]["s_draw_pub_url"])
    s_draw.setsockopt_string(zmq.SUBSCRIBE, "")

    print("Draw socket setup as SUB at ", config["ether"]["s_draw_pub_url"])

    while True:
        sio.sleep(0.01)

        for _ in range(100):
            try:
                message = s_draw.recv_json(flags=zmq.NOBLOCK)
                for key, value in message.items():
                    update_layer(key, value)
                    pass
            except zmq.ZMQError as e:
                if e.errno == zmq.EAGAIN:
                    break
                else:
                    raise

        sprite_store.switch()


def update_telemetry():
    print("Update telemetry enter")

    context = zmq.Context()

    s_telemetry = context.socket(zmq.SUB)
    s_telemetry.connect(config["ether"]["s_telemetry_pub_url"])
    s_telemetry.setsockopt_string(zmq.SUBSCRIBE, "")

    print("Telemetry socket setup as SUB at ", config["ether"]["s_telemetry_pub_url"])

    while True:
        sio.sleep(0.01)

        for _ in range(100):
            try:
                message = s_telemetry.recv_json(flags=zmq.NOBLOCK)
                update_telemetry_data(message)
            except zmq.ZMQError as e:
                if e.errno == zmq.EAGAIN:
                    break
                else:
                    raise
            except json.JSONDecodeError as e:
                print("Bad JSON in telemetry:", e)
                continue

        telemetry_store.switch()


def update_robot_status():
    print("Update robot status enter")

    context = zmq.Context()

    s_robot_status = context.socket(zmq.SUB)
    s_robot_status.connect(config["control_decoder"]["s_telemetry_fan_url"])
    s_robot_status.setsockopt_string(zmq.SUBSCRIBE, "")

    print("Robot status socket setup at ", config["control_decoder"]["s_telemetry_fan_url"])

    # The stream carries one RobotTelemetry per packet, possibly at a high rate;
    # forward only the newest packet of each robot, at most every ROBOT_STATUS_EMIT_INTERVAL
    ROBOT_STATUS_EMIT_INTERVAL = 0.1
    latest: dict[int, dict] = {}
    last_emit = 0.0

    while True:
        sio.sleep(0.01)

        for _ in range(100):
            try:
                data = s_robot_status.recv(flags=zmq.NOBLOCK)
                telemetry = telemetry_pb2.RobotTelemetry()
                telemetry.ParseFromString(data)
                message = json_format.MessageToDict(
                    telemetry, preserving_proto_field_name=True
                )
                # The runner sends raspberry_status only about once a second, in a single
                # packet: keep its fields when a newer packet without them replaces it
                message["robot_id"] = telemetry.robot_id
                robot_diagnostics.record(telemetry.robot_id, message)
                previous = latest.get(telemetry.robot_id, {})
                raspberry = {
                    **previous.get("raspberry_status", {}),
                    **message.get("raspberry_status", {}),
                }
                if raspberry:
                    # Utilization and network traffic are only consumed by the diagnostics charts.
                    message["raspberry_status"] = {
                        key: value for key, value in raspberry.items()
                        if key not in (*LOAD_FIELDS, "network")
                    }
                latest[telemetry.robot_id] = message
            except DecodeError as e:
                print("Bad robot telemetry protobuf:", e)
            except zmq.ZMQError as e:
                if e.errno == zmq.EAGAIN:
                    break
                else:
                    raise

        now = time.time()
        if latest and now - last_emit >= ROBOT_STATUS_EMIT_INTERVAL:
            sio.emit("update_robot_status", list(latest.values()), to=ROBOT_STATUS_ROOM)
            latest = {}
            last_emit = now


def update_geometry():
    print("Update geometry enter")

    context = zmq.Context()

    s_geometry = context.socket(zmq.SUB)
    s_geometry.connect(config["ether"]["s_geometry_pub_url"])
    s_geometry.setsockopt_string(zmq.SUBSCRIBE, "")

    print("Geometry socket setup as SUB at ", config["ether"]["s_geometry_pub_url"])

    while True:
        sio.sleep(0.01)

        for _ in range(100):
            try:
                message = s_geometry.recv_json(flags=zmq.NOBLOCK)
                update_geometry_data(message)
            except zmq.ZMQError as e:
                if e.errno == zmq.EAGAIN:
                    break
                else:
                    raise


def relay_data(sio: SocketIO):
    print("Data relay enter")

    context = zmq.Context()

    s_signals = context.socket(zmq.SUB)
    s_signals.connect(config["ether"]["s_signals_pub_url"])
    s_signals.setsockopt_string(zmq.SUBSCRIBE, '{"serviz":')
    s_signals.setsockopt_string(zmq.SUBSCRIBE, "{'serviz':")

    while True:
        sio.sleep(0.01)

        for _ in range(100):
            try:
                message = s_signals.recv_json(flags=zmq.NOBLOCK)
                # print("Signal received: ", message)
                sio.emit(message["serviz"], message["data"])
            except zmq.ZMQError as e:
                if e.errno == zmq.EAGAIN:
                    break
                else:
                    raise
        
        global last_feed_update
        sprites_data = sprite_store.fetch()
        for layer_name, is_visible in visibility.items():
            layer = sprites_data.get(layer_name)
            if layer is not None:
                layer["is_visible"] = is_visible

            
        sprites_data["_time_from_update"] = time.time() - last_feed_update
        sio.emit("update_sprites", sprites_data)

        sio.emit("update_telemetry", telemetry_store.fetch())
        
        global geometry_data_updated, geometry_data
        if geometry_data_updated:
            sio.emit("update_geometry", geometry_data)
            geometry_data_updated = False

        # clear svg
        with sprite_store.write_lock:
            store = sprite_store.store[sprite_store.get_write_color()]

            for layer in store.values():
                items = layer.get("data")
                if not isinstance(items, list):
                    continue

                for item in items:
                    if item.get("type") == "svg":
                        layer["data"] = []
                        break



def update_status_board():
    print("Update status_board enter")

    context = zmq.Context()

    s_game_controller = context.socket(zmq.SUB)
    s_game_controller.connect(config["ether"]["s_signals_pub_url"])
    s_game_controller.setsockopt_string(zmq.SUBSCRIBE, '{"serviz": "update_status_board"')
    s_game_controller.setsockopt_string(zmq.SUBSCRIBE, "{'serviz': 'update_status_board'")

    print("Status board socket setup at ", config["ether"]["s_signals_pub_url"])

    while True:
        sio.sleep(0.01)

        for _ in range(100):
            try:
                message = s_game_controller.recv_json(flags=zmq.NOBLOCK)
                if message.get("serviz") == "update_status_board":
                    sio.emit("update_status_board", message["data"])
            except zmq.ZMQError as e:
                if e.errno == zmq.EAGAIN:
                    break
                else:
                    raise


# Run the app
if __name__ == "__main__":
    sio.sleep(1)
    print("Starting server")
    
    sio.start_background_task(
        target=lambda: update_sprites()
    )
    sio.start_background_task(
        target=lambda: update_telemetry()
    )
    sio.start_background_task(
        target=lambda: update_robot_status()
    )
    sio.start_background_task(
        target=lambda: update_geometry()
    )
    sio.start_background_task(target=lambda: update_status_board())
    sio.start_background_task(target=lambda: relay_data(sio))
    sio.run(
        app, host="0.0.0.0", port=8100, debug=False, allow_unsafe_werkzeug=True
    )
