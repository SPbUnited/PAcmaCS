"""FB4 diagnostics from the robots' telemetry: the fast part and the slow raspberry_status (about once a second)."""
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic, monotonic_ns

ROBOT_STATUS_ROOM = "robot_status_subscribers"
SECTIONS = frozenset({"load", "network", "temperature", "status", "ball"})
LOAD_FIELDS = ("cpu_percent", "memory_percent", "hailo_percent")
TEMPERATURE_FIELDS = ("rpi_temp", "hat_temp")
DRIVE_TEMPERATURE_FIELDS = ("pcb_temp", "motor_temp")
# raspberry_status.network: a NetworkInterface per physical interface, rates since the robot's previous sample
NETWORK_FIELDS = ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets")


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


def network_values(source):
    """The robot's traffic summed over its interfaces, or {} without any."""
    interfaces = source.get("network") if isinstance(source, dict) else None
    if not isinstance(interfaces, list):
        return {}
    totals = dict.fromkeys(NETWORK_FIELDS, 0.0)
    measured = False
    for interface in interfaces:
        values = pick(interface, NETWORK_FIELDS)
        for key, value in values.items():
            if type(value) in (int, float) and value >= 0:
                totals[key] += value
                measured = True
    return totals if measured else {}


@dataclass
class Feedback:
    last_seen: float
    strategy_at: float = float("-inf")
    strategy: dict = field(default_factory=dict)
    slow_at: float = float("-inf")
    slow_sample_id: str = ""
    slow: dict = field(default_factory=dict)


class RobotDiagnostics:
    def __init__(self, vision_feed):
        self.vision_feed = vision_feed
        self.feedback = {}
        self.lock = Lock()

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
                if key not in (*LOAD_FIELDS, *TEMPERATURE_FIELDS, "drives", "network")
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
            values = network_values(slow)
            if values:
                result["network"] = {"sample_id": slow_sample_id, "values": values}
        if "load" in sections:
            values = load_values(slow)
            if values:
                result["load"] = {"sample_id": slow_sample_id, "values": values}
        if "temperature" in sections and slow_sample_id:
            result["temperature"] = {
                "sample_id": slow_sample_id,
                "values": temperature_values(slow),
            }
        return result
