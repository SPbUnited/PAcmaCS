"""On-demand FB4 diagnostics plus a snapshot of the existing robot feedback."""
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
import json
from threading import Lock
from time import monotonic, monotonic_ns

ROBOT_DIAGNOSTICS_PORT = 5010
ROBOT_STATUS_ROOM = "robot_status_subscribers"
ROBOT_SECTIONS = frozenset({"load", "network"})
SECTIONS = ROBOT_SECTIONS | {"temperature", "status", "ball"}
LOAD_FIELDS = ("cpu_percent", "memory_percent", "hailo_percent")
TEMPERATURE_FIELDS = ("rpi_temp", "hat_temp")
DRIVE_TEMPERATURE_FIELDS = ("pcb_temp", "motor_temp")
MAX_RESPONSE_BYTES = 16_384


def pick(source, keys):
    if not isinstance(source, dict):
        return {}
    return {key: source[key] for key in keys if key in source}


def load_values(source):
    return {
        key: value for key, value in pick(source, LOAD_FIELDS).items()
        if type(value) in (int, float) and 0 <= value <= 100
    }


def temperature_values(source):
    values = pick(source, TEMPERATURE_FIELDS)
    drives = source.get("drives") if isinstance(source, dict) else None
    if isinstance(drives, list):
        values["drives"] = [pick(drive, DRIVE_TEMPERATURE_FIELDS) for drive in drives[:4]]
    return values


def read_robot_diagnostics(robot_id, sections):
    connection = HTTPConnection(
        f"fb4-{robot_id:02d}.local", ROBOT_DIAGNOSTICS_PORT, timeout=0.7
    )
    try:
        connection.request("GET", "/diagnostics?sections=" + ",".join(sorted(sections)))
        response = connection.getresponse()
        if response.status != 200:
            return None
        payload = response.read(MAX_RESPONSE_BYTES + 1)
        if len(payload) > MAX_RESPONSE_BYTES:
            return None
        value = json.loads(payload)
        return value if isinstance(value, dict) else None
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        connection.close()


@dataclass
class Feedback:
    last_seen: float
    strategy_at: float = float("-inf")
    strategy: dict = field(default_factory=dict)
    slow_at: float = float("-inf")
    slow_sample_id: str = ""
    slow: dict = field(default_factory=dict)


class RobotDiagnostics:
    def __init__(self, async_mode, vision_feed):
        self.vision_feed = vision_feed
        self.feedback = {}
        self.retry_after = {}
        self.lock = Lock()
        self.fetch = read_robot_diagnostics
        if async_mode == "eventlet":
            from eventlet import tpool

            self.fetch = lambda robot_id, sections: tpool.execute(
                read_robot_diagnostics, robot_id, sections
            )
        elif async_mode.startswith("gevent"):
            from gevent import get_hub

            self.fetch = lambda robot_id, sections: get_hub().threadpool.apply(
                read_robot_diagnostics, (robot_id, sections)
            )

    def record(self, robot_id, message):
        if not 0 <= robot_id < 16:
            return
        now = monotonic()
        with self.lock:
            entry = self.feedback.get(robot_id)
            if entry is None:
                entry = self.feedback[robot_id] = Feedback(now)
            entry.last_seen = now
            if "strategy_telemetry" in message:
                entry.strategy_at = now
                entry.strategy = message["strategy_telemetry"]
            if "raspberry_status" in message:
                entry.slow_at = now
                entry.slow_sample_id = str(monotonic_ns())
                entry.slow = message["raspberry_status"]

    def poll(self, request_data):
        if not isinstance(request_data, dict):
            return {}
        robot_id = request_data.get("robot_id")
        requested = request_data.get("sections")
        if type(robot_id) is not int or not 0 <= robot_id < 16:
            return {}
        if (
            not isinstance(requested, list)
            or not 1 <= len(requested) <= len(SECTIONS)
            or any(not isinstance(section, str) or section not in SECTIONS for section in requested)
        ):
            return {}
        sections = set(requested)
        on_robot = sections & ROBOT_SECTIONS
        remote = None
        now = monotonic()
        if on_robot and now >= self.retry_after.get(robot_id, 0):
            remote = self.fetch(robot_id, on_robot)
            if remote is None:
                self.retry_after[robot_id] = monotonic() + 5
        now = monotonic()
        with self.lock:
            entry = self.feedback.get(robot_id)
            seen = entry.last_seen if entry else None
            strategy = entry.strategy if entry and now - entry.strategy_at < 2 else {}
            slow = entry.slow if entry and now - entry.slow_at < 3 else {}
            slow_sample_id = entry.slow_sample_id if slow else ""

        result = {"robot_id": robot_id}
        if "status" in sections:
            team = "yel" if request_data.get("team") == "yellow" else "blu"
            status_fields = {
                key: value for key, value in slow.items()
                if key not in (*LOAD_FIELDS, *TEMPERATURE_FIELDS, "drives")
            }
            drives = slow.get("drives")
            if isinstance(drives, list):
                drive_status = [
                    {key: value for key, value in drive.items() if key not in DRIVE_TEMPERATURE_FIELDS}
                    for drive in drives
                ]
                if any(drive_status):
                    status_fields["drives"] = drive_status
            result["status"] = {
                "vision": any(
                    isinstance(sprite, dict)
                    and sprite.get("type") == f"robot_{team}" and sprite.get("robot_id") == robot_id
                    for sprite in self.vision_feed()
                ),
                "feedback": seen is not None and now - seen < 2,
                "last_feedback_s": round(now - seen, 1) if seen is not None else None,
                "strategy": {key: value for key, value in strategy.items() if key != "ball_position"},
                "raspberry": status_fields,
            }
        if "ball" in sections:
            result["ball"] = pick(strategy, ("ball_position",))
        if "network" in sections:
            network = remote.get("network") if remote is not None else None
            result["network"] = pick(network, ("boot_id", "time_ms", "interfaces"))
        if "load" in sections:
            values = load_values(remote.get("load") if remote is not None else slow)
            if values:
                sample_id = str(monotonic_ns()) if remote is not None else slow_sample_id
                result["load"] = {"sample_id": sample_id, "values": values}
        if "temperature" in sections and slow_sample_id:
            result["temperature"] = {
                "sample_id": slow_sample_id,
                "values": temperature_values(slow),
            }
        return result
