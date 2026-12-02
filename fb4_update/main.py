"""fb4_update: releases for the FB4 robots' updaters (fb4-updater, its own repository), driven from serviz.

- HTTP (fb4_update.http_port, 5558): the selected release of fb4_releases/ (make_release.py):
  /manifest.json, /files/<path>, /firmware.bin. Nothing outside its manifest.
- Commands from serviz over the ether signals, as the other plugins send theirs (sendMessage("send_signal", ..)):
      {"fb4_update": {"action": "update" | "rollback", "robots": [4, 5]}}
      {"fb4_update": {"action": "select", "release": "<name>"}}
      {"fb4_update": {"action": "list"}}
      {"fb4_update": {"action": "build", "runner": "~/fb4-runner", "firmware": "~/FootBot4_Firmware"}}
- build: make_release.py in a thread: the firmware built with PlatformIO in its checkout, then the release of the
  runner's checkout with that image, selected when made. Its output and result go to serviz with the rest.
- To each robot: TCP fb4-NN.local:5557, one JSON line {"cmd", "token", "http_port"}; its progress lines come
  back and go to serviz with the releases as {"serviz": "fb4_update", "data": {...}} (serviz backend relay_data).

The token is FB4_UPDATE_TOKEN of the environment (the robots' .env has the same); without it nothing is sent.
The robots' versions come in their telemetry (raspberry_status), not from here.
"""
import json
import os
import re
import socket
import subprocess
import threading
import time
from argparse import ArgumentParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import yaml
import zmq

try:
    from fb4_update import make_release
except ImportError:  # run as fb4_update/main.py
    import make_release

ROOT = Path(__file__).resolve().parents[1]
RELEASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
CONNECT_TIMEOUT_S = 5.0
# A robot's update may stay silent this long: flashing the STM32 and waiting for the runner
IDLE_TIMEOUT_S = 180.0
SNAPSHOT_PERIOD_S = 1.0
BUILD_LOG_LINES = 150  # of a build's output kept for serviz: the compiler's errors are at its end


def robot_hostname(robot_id: int) -> str:
    return f"fb4-{robot_id:02}.local"


class Releases:
    """fb4_releases/<name>/manifest.json; the selected one (kept in fb4_releases/selected) is served."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.selected: Optional[str] = None
        self.manifest: Optional[dict] = None
        try:
            name = (path / "selected").read_text().strip()
        except OSError:
            name = None
        names = self.names()
        self.select(name if name in names else (names[0] if names else None), save=False)

    def names(self) -> list[str]:
        """Newest first."""
        if not self.path.is_dir():
            return []
        found = [p for p in self.path.iterdir() if (p / "manifest.json").is_file() and RELEASE_ID.fullmatch(p.name)]
        return [p.name for p in sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)]

    def select(self, name: Optional[str], save: bool = True) -> None:
        manifest = None
        if name is not None:
            if name not in self.names():
                raise ValueError(f"no release {name!r} in {self.path}")
            manifest = json.loads((self.path / name / "manifest.json").read_text())
        with self.lock:
            self.selected, self.manifest = name, manifest
        if save and name is not None:
            (self.path / "selected").write_text(name + "\n")

    def refresh(self) -> None:
        """The newest release when none is selected or the selected one is gone: fb4_update may start before the
        first make fb4-release, and nothing could be updated until one was picked by hand."""
        names = self.names()
        with self.lock:
            selected = self.selected
        if selected not in names:
            try:
                self.select(names[0] if names else None, save=False)
            except (OSError, ValueError) as e:  # being written or removed right now: next time
                print(f"fb4_update: can't select {names[0]}: {e}", flush=True)
                return
            if self.selected != selected:
                print(f"fb4_update: serving {self.selected} (newest)", flush=True)

    def summary(self) -> list[dict]:
        out = []
        for name in self.names():
            try:
                manifest = json.loads((self.path / name / "manifest.json").read_text())
            except (OSError, ValueError):
                continue
            out.append({"name": name, "created": manifest.get("created"), "files": len(manifest.get("files", {})),
                        "firmware": manifest.get("firmware", {}).get("name"),
                        "firmware_crc": manifest.get("firmware", {}).get("crc32")})
        return out

    def file(self, url_path: str) -> Optional[Path]:
        """The file of the selected release for an HTTP path, None for anything else."""
        self.refresh()
        with self.lock:
            name, manifest = self.selected, self.manifest
        if name is None or manifest is None:
            return None
        if url_path == "/manifest.json":
            return self.path / name / "manifest.json"
        if url_path == "/firmware.bin":
            return self.path / name / "firmware.bin"
        if url_path.startswith("/files/"):
            rel = unquote(url_path[len("/files/"):])
            if rel in manifest["files"]:  # only the manifest's paths: no way out of the release
                return self.path / name / "files" / rel
        return None


def http_server(releases: Releases, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = releases.file(self.path.split("?", 1)[0])
            if path is None or not path.is_file():
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(path.stat().st_size))
            self.end_headers()
            with path.open("rb") as f:
                while chunk := f.read(1 << 16):
                    self.wfile.write(chunk)

        def log_message(self, fmt, *args) -> None:
            if not self.path.startswith("/files/"):  # one line a file would be ~90 lines a robot
                print(f"http {self.client_address[0]}: {fmt % args}", flush=True)

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True, name="http").start()
    return server


class Jobs:
    """The robots' updates: one thread a robot, the latest line of each kept for serviz."""

    def __init__(self, token: str, update_port: int, http_port: int, hosts: dict[int, str]) -> None:
        self.token = token
        self.update_port = update_port
        self.http_port = http_port
        self.hosts = hosts  # robot id -> "host[:port]" instead of fb4-NN.local (tests)
        self.lock = threading.Lock()
        self.status: dict[int, dict] = {}
        self.changed = threading.Event()

    def set(self, robot_id: int, **status) -> None:
        with self.lock:
            self.status[robot_id] = {**status, "time": time.time()}
        self.changed.set()

    def snapshot(self) -> dict:
        with self.lock:
            return {str(k): dict(v) for k, v in self.status.items()}

    def start(self, robot_id: int, cmd: str) -> None:
        with self.lock:
            running = self.status.get(robot_id, {})
            if running and not running.get("done", True):
                return
        self.set(robot_id, cmd=cmd, stage="connect", msg="connecting", done=False)
        threading.Thread(target=self.run, args=(robot_id, cmd), daemon=True, name=f"fb4-{robot_id:02}").start()

    def address(self, robot_id: int) -> tuple[str, int]:
        host = self.hosts.get(robot_id)
        if host is None:
            return robot_hostname(robot_id), self.update_port
        name, _, port = host.partition(":")
        return name, int(port) if port else self.update_port

    def run(self, robot_id: int, cmd: str) -> None:
        if not self.token:
            self.set(robot_id, cmd=cmd, done=True, ok=False, result="failed: FB4_UPDATE_TOKEN is not set for PAcmaCS")
            return
        host, port = self.address(robot_id)
        try:
            with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S) as sock:
                sock.settimeout(IDLE_TIMEOUT_S)
                request = {"cmd": cmd, "token": self.token, "http_port": self.http_port}
                sock.sendall(json.dumps(request).encode() + b"\n")
                with sock.makefile("rb") as lines:
                    for raw in lines:
                        try:
                            line = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(line, dict):
                            continue
                        if line.get("done"):
                            self.set(robot_id, cmd=cmd, done=True, ok=bool(line.get("ok")),
                                     result=str(line.get("result", "")))
                            print(f"fb4-{robot_id:02}: {line.get('result')}", flush=True)
                            return
                        self.set(robot_id, cmd=cmd, done=False, stage=str(line.get("stage", "")),
                                 msg=str(line.get("msg", "")))
            result = "failed: the robot closed the connection without a result (see its update_result)"
        except OSError as e:  # timeouts, refused, no fb4-NN.local
            result = f"failed: {host}:{port}: {e}"
        print(f"fb4-{robot_id:02}: {result}", flush=True)
        self.set(robot_id, cmd=cmd, done=True, ok=False, result=result)


class Builder:
    """One release build at a time from the checkouts typed in serviz; the paths are kept for the next one."""

    def __init__(self, releases: Releases, defaults: dict[str, str], changed: threading.Event) -> None:
        self.releases = releases
        self.changed = changed
        self.saved = releases.path / "build.json"
        self.lock = threading.Lock()
        self.paths = dict(defaults)
        try:
            self.paths.update({k: v for k, v in json.loads(self.saved.read_text()).items()
                               if k in defaults and isinstance(v, str)})
        except (OSError, ValueError, AttributeError):
            pass
        self.running = False
        self.done: Optional[dict] = None  # {"ok", "result", "time"} of the last build
        self.log: list[str] = []

    def snapshot(self) -> dict:
        with self.lock:
            return {**self.paths, "running": self.running, **(self.done or {}), "log": list(self.log)}

    def say(self, line: str) -> None:
        with self.lock:
            self.log.append(line)
            del self.log[:-BUILD_LOG_LINES]

    def start(self, runner: object, firmware: object) -> None:
        if not isinstance(runner, str) or not isinstance(firmware, str) or not runner.strip() or not firmware.strip():
            with self.lock:
                if not self.running:
                    self.done = {"ok": False, "result": "failed: type the runner's and the firmware's checkouts",
                                 "time": time.time()}
            self.changed.set()
            return
        with self.lock:
            if self.running:
                return
            self.running, self.done, self.log = True, None, []
            self.paths = {"runner": runner.strip(), "firmware": firmware.strip()}
        try:
            self.releases.path.mkdir(parents=True, exist_ok=True)
            self.saved.write_text(json.dumps(self.paths) + "\n")
        except OSError as e:
            self.say(f"can't keep the paths in {self.saved}: {e}")
        self.changed.set()
        threading.Thread(target=self.run, daemon=True, name="build").start()

    def run(self) -> None:
        runner = Path(self.paths["runner"]).expanduser()
        firmware = Path(self.paths["firmware"]).expanduser()
        try:
            make_release.read_rules(runner)  # before the firmware's build: a minute for nothing else
            image = make_release.build_firmware(firmware, log=self.say)
            target = make_release.make_release(runner, image, None, None, self.releases.path, log=self.say)
            self.releases.select(target.name)
            ok, result = True, f"made {target.name}, served now"
        except (OSError, ValueError, subprocess.CalledProcessError) as e:
            stderr = getattr(e, "stderr", None)
            ok, result = False, f"failed: {e}" + (f": {stderr.decode(errors='replace').strip()}" if stderr else "")
        except Exception as e:  # anything else of a build must not take fb4_update down
            ok, result = False, f"failed: {type(e).__name__}: {e}"
        print(f"fb4_update: build {result}", flush=True)
        self.say(result)
        with self.lock:
            self.running, self.done = False, {"ok": ok, "result": result, "time": time.time()}
        self.changed.set()


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("--config", default="config.yml")
    args = parser.parse_args()
    config = yaml.safe_load(open(args.config))
    own = config.get("fb4_update") or {}
    http_port = int(own.get("http_port", 5558))
    releases = Releases(ROOT / own.get("releases_dir", "fb4_releases"))
    hosts = {int(k): str(v) for k, v in (own.get("robot_hosts") or {}).items()}
    jobs = Jobs(os.environ.get("FB4_UPDATE_TOKEN", ""), int(own.get("update_port", 5557)), http_port, hosts)
    builder = Builder(releases, {"runner": str(own.get("runner_dir", "~/fb4-runner")),
                                 "firmware": str(own.get("firmware_dir", "~/FootBot4_Firmware"))}, jobs.changed)

    http_server(releases, http_port)
    print(f"fb4_update: http :{http_port}, releases {releases.path}, selected {releases.selected}"
          + ("" if jobs.token else "; FB4_UPDATE_TOKEN is not set: no update will be sent"), flush=True)

    context = zmq.Context()
    s_commands = context.socket(zmq.SUB)
    s_commands.connect(config["ether"]["s_signals_pub_url"])
    s_commands.setsockopt_string(zmq.SUBSCRIBE, '{"fb4_update":')
    s_commands.setsockopt_string(zmq.SUBSCRIBE, "{'fb4_update':")
    s_out = context.socket(zmq.PUB)
    s_out.connect(config["ether"]["s_signals_sub_url"])

    next_snapshot = 0.0
    while True:
        if s_commands.poll(100):
            try:
                command = s_commands.recv_json().get("fb4_update") or {}
                action = command.get("action")
                if action in ("update", "rollback"):
                    for robot_id in command.get("robots", []):
                        if isinstance(robot_id, int) and 0 <= robot_id < 16:
                            jobs.start(robot_id, action)
                elif action == "select":
                    releases.select(command.get("release"))
                    print(f"fb4_update: selected {releases.selected}", flush=True)
                elif action == "build":
                    builder.start(command.get("runner"), command.get("firmware"))
                jobs.changed.set()
            except (ValueError, AttributeError, OSError) as e:
                print(f"fb4_update: bad command: {e}", flush=True)
        now = time.monotonic()
        if jobs.changed.is_set() or now >= next_snapshot:
            jobs.changed.clear()
            next_snapshot = now + SNAPSHOT_PERIOD_S
            releases.refresh()
            s_out.send_json({"serviz": "fb4_update", "data": {
                "releases": releases.summary(), "selected": releases.selected, "jobs": jobs.snapshot(),
                "build": builder.snapshot()}})


if __name__ == "__main__":
    main()
