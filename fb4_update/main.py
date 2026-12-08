"""fb4_update: releases for the FB4 robots' updaters (fb4-updater, its own repository), driven from serviz.

- HTTP (fb4_update.http_port, 5558): the selected release of fb4_releases/ (make_release.py):
  /manifest.json, /files/<path>, /firmware.bin. Nothing outside its manifest.
- Commands from serviz over the ether signals, as the other plugins send theirs (sendMessage("send_signal", ..)):
      {"fb4_update": {"action": "update" | "rollback", "robots": [4, 5]}}
      {"fb4_update": {"action": "select", "release": "<name>"}}
      {"fb4_update": {"action": "list"}}
      {"fb4_update": {"action": "build" | "deploy", "runner": "~/fb4-runner", "firmware": "~/FootBot4_Firmware" | "",
                      "message": "fix: ..", "urgent": false, "robots": [4]}}
      {"fb4_update": {"action": "rebuild" | "push", "runner": "~/fb4-runner", "tag": "fb4-r4-261208"}}
- build, deploy, rebuild, push: make_release.py in a thread (a new release: uncommitted changes committed, the
  firmware built if its checkout is given and committed to the runner when its image differs, tagged
  fb4-r<N>-<YYMMDD>, pushed if it can be; an urgent one of the working trees without any check, commit or push; a
  tag's again), selected when made. deploy then updates its robots with it; nothing when the build failed. The
  output and result go to serviz with the rest.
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
from typing import Callable, Optional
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
            out.append({"name": name, "commit": manifest.get("commit"), "created": manifest.get("created"),
                        "urgent": manifest.get("urgent") is True,
                        "files": len(manifest.get("files", {})),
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
    """Release builds (make_release.py) one at a time from serviz: a new release (and its deploy), an urgent one, a
    tag's again, and the push of one that couldn't be pushed. The checkouts typed there are kept for the next time."""

    def __init__(self, releases: Releases, runner: str, firmware: str, firmware_branch: str,
                 deploy: Callable[[list[int]], None], changed: threading.Event) -> None:
        self.releases = releases
        self.deploy = deploy  # the robots' update with the release just made and served
        self.changed = changed
        self.saved = releases.path / "build.json"
        self.lock = threading.Lock()
        self.runner, self.firmware_dir, self.firmware_branch = runner, firmware, firmware_branch
        try:
            saved = json.loads(self.saved.read_text())
            if isinstance(saved.get("runner"), str) and saved["runner"]:
                self.runner = saved["runner"]
            if isinstance(saved.get("firmware"), str):
                self.firmware_dir = saved["firmware"]
        except (OSError, ValueError, AttributeError):
            pass
        self.running = ""  # what runs: "build", "deploy", "urgent deploy", "rebuild fb4-r3", "push fb4-r3"
        self.done: Optional[dict] = None  # {"ok", "result", "time"} of the last one
        self.unpushed: Optional[str] = None  # the tag of the last new release when its push failed
        self.log: list[str] = []
        self.tags: list[str] = []
        self.firmware = ""  # the name in the runner's firmware/firmware.json
        self.refresh()

    def path(self) -> Path:
        return Path(self.runner).expanduser()

    def firmware_path(self) -> Optional[Path]:
        return Path(self.firmware_dir).expanduser() if self.firmware_dir.strip() else None

    def refresh(self) -> None:
        """The runner's release tags and firmware for the window."""
        tags = make_release.release_tags(self.path())
        try:
            firmware = str(json.loads((self.path() / make_release.FIRMWARE_INFO).read_text()).get("name", ""))
        except (OSError, ValueError, AttributeError):
            firmware = ""
        with self.lock:
            self.tags, self.firmware = tags, firmware

    def snapshot(self) -> dict:
        with self.lock:
            return {"runner": self.runner, "firmware_dir": self.firmware_dir, "firmware_branch": self.firmware_branch,
                    "running": self.running, **(self.done or {}), "unpushed": self.unpushed, "tags": list(self.tags),
                    "firmware": self.firmware, "log": list(self.log)}

    def say(self, line: str) -> None:
        with self.lock:
            self.log.append(line)
            del self.log[:-BUILD_LOG_LINES]

    def finish(self, ok: bool, result: str) -> None:
        print(f"fb4_update: {result}", flush=True)
        self.say(result)
        with self.lock:
            self.running, self.done = "", {"ok": ok, "result": result, "time": time.time()}
        self.refresh()
        self.changed.set()

    def start(self, command: dict) -> None:
        """{"action": "build" | "deploy" | "rebuild" | "push", "runner", "firmware", "message", "urgent", "robots",
        "tag"} from serviz."""
        action, runner = command.get("action"), command.get("runner")
        firmware, tag, message = command.get("firmware") or "", command.get("tag") or "", command.get("message") or ""
        urgent = command.get("urgent") is True
        robots = [r for r in command.get("robots") or [] if isinstance(r, int) and 0 <= r < 16]
        building = action in ("build", "deploy")
        problem = None
        if not isinstance(runner, str) or not runner.strip() or not isinstance(firmware, str) \
                or not isinstance(tag, str) or not isinstance(message, str):
            problem = f"{action}: the runner's checkout is needed"
        elif not building and not tag:
            problem = f"{action}: the tag is needed"
        elif action == "deploy" and not robots:
            problem = "deploy: tick the robots to install it on"
        if problem:
            with self.lock:
                if not self.running:
                    self.done = {"ok": False, "result": problem, "time": time.time()}
            self.changed.set()
            return
        with self.lock:
            if self.running:
                return
            self.running = (f"{'urgent ' if urgent else ''}{action}" if building else f"{action} {tag}")
            self.done, self.log, self.runner = None, [], runner.strip()
            if building:
                self.firmware_dir = firmware.strip()
        try:
            self.releases.path.mkdir(parents=True, exist_ok=True)
            self.saved.write_text(json.dumps({"runner": self.runner, "firmware": self.firmware_dir}) + "\n")
        except OSError as e:
            self.say(f"can't keep the checkouts' paths in {self.saved}: {e}")
        self.changed.set()
        target = {"build": lambda: self.build(message, urgent, []),
                  "deploy": lambda: self.build(message, urgent, robots),
                  "rebuild": lambda: self.rebuild(tag), "push": lambda: self.push(tag)}[action]
        threading.Thread(target=self.guarded, args=(target,), daemon=True, name=action).start()

    def guarded(self, target: Callable[[], None]) -> None:
        try:
            target()
        except (OSError, make_release.ReleaseError, subprocess.CalledProcessError) as e:
            self.finish(False, f"failed: {e}")
        except Exception as e:  # anything else of a build must not take fb4_update down
            self.finish(False, f"failed: {type(e).__name__}: {e}")

    def serve(self, made: "make_release.Made") -> str:
        self.releases.select(made.name)
        return f"made {made.name}, served now" + "".join(f"; {note}" for note in made.notes)

    def build(self, message: str, urgent: bool, robots: list[int]) -> None:
        """A release, served; then, for a deploy, installed on the robots (a release that isn't pushed too)."""
        if urgent:
            made = make_release.urgent_release(self.path(), self.firmware_path(), self.releases.path, self.say)
        else:
            made = make_release.new_release(self.path(), self.firmware_path(), self.releases.path, self.say, message,
                                            self.firmware_branch)
            with self.lock:
                self.unpushed = None if made.pushed else made.tag
        result = self.serve(made)
        if robots:
            self.deploy(robots)
            result += "; installing on " + ", ".join(f"fb4-{r:02}" for r in robots)
        self.finish(True, result)

    def rebuild(self, tag: str) -> None:
        self.finish(True, self.serve(make_release.rebuild(self.path(), tag, self.releases.path, self.say)))

    def push(self, tag: str) -> None:
        ok, error = make_release.push(self.path(), tag, self.say, self.firmware_path())
        if ok:
            with self.lock:
                if self.unpushed == tag:
                    self.unpushed = None
        self.finish(ok, f"pushed {tag}" if ok else f"{tag} NOT pushed: {error}")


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
    builder = Builder(releases, str(own.get("runner_dir", "~/fb4-runner")), str(own.get("firmware_dir") or ""),
                      str(own.get("firmware_branch", make_release.FIRMWARE_BRANCH) or ""),
                      lambda robots: [jobs.start(robot_id, "update") for robot_id in robots], jobs.changed)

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
                elif action in ("build", "deploy", "rebuild", "push"):
                    builder.start(command)
                elif action == "list":
                    builder.refresh()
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
