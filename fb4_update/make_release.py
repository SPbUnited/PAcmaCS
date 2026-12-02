"""Makes a FB4 release for fb4_update: the runner's files and the STM32 firmware image, snapshotted.

    python3 fb4_update/make_release.py --runner ~/fb4-runner --firmware-repo ~/FootBot4_Firmware
    make fb4-release RUNNER=~/fb4-runner FWREPO=~/FootBot4_Firmware      # builds the firmware with PlatformIO
    make fb4-release RUNNER=~/fb4-runner FW=<firmware.bin>               # an image built elsewhere

With --firmware-repo the firmware is built first (pio run -e disco_f429zi, as the firmware's CI) in that checkout,
as it is (its branch, uncommitted changes too), and the release takes .pio/build/disco_f429zi/firmware.bin.
fb4_update (serviz, FB4 Updates) runs the same from the paths typed in the window.

fb4_releases/<release>/: manifest.json, files/<path> (what git has in the runner's checkout, with its submodule,
and the untracked files it doesn't ignore, as the working tree has them: uncommitted changes go too, the name says
-dirty; without the runner's release.json "exclude" prefixes) and firmware.bin. The robots' updater (fb4-updater,
its own repository) checks every path and hash of the manifest and takes its rules from the release's
release.json: change the manifest's format together with it.

Standard library only: runs on the host, where the checkouts are (the Docker container sees only PAcmaCS).
"""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable

RELEASES_DIR = Path(__file__).resolve().parents[1] / "fb4_releases"
RULES = "release.json"  # in the runner's checkout: what a release restarts, builds and leaves out (fb4-updater)
RELEASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
PIO_ENV = "disco_f429zi"  # the firmware's platformio.ini and CI (.github/workflows/release.yml)

# STM32F429ZI, as check_image of fb4-updater's stm32.py and fb4-runner's src/utils/flash_firmware.py
FLASH_BASE = 0x0800_0000
FLASH_SIZE = 2 * 1024 * 1024
RAM_RANGE = (0x2000_0000, 0x2003_0000)


def check_image(data: bytes) -> None:
    if not 8 <= len(data) <= FLASH_SIZE:
        raise ValueError(f"image size {len(data)} B is not plausible")
    sp, reset = struct.unpack_from("<II", data)
    if not RAM_RANGE[0] < sp <= RAM_RANGE[1]:
        raise ValueError(f"initial stack pointer 0x{sp:08x} is not in RAM")
    if not (FLASH_BASE <= reset < FLASH_BASE + len(data) and reset & 1):
        raise ValueError(f"reset vector 0x{reset:08x} is not a thumb address inside the image")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def pio_command() -> list[str]:
    for name in ("pio", "platformio"):
        if found := shutil.which(name):
            return [found]
    if importlib.util.find_spec("platformio") is not None:
        return [sys.executable, "-m", "platformio"]
    raise ValueError("PlatformIO is not installed here: pip install platformio")


def build_firmware(repo: Path, env: str = PIO_ENV, log: Callable[[str], None] = print) -> Path:
    """pio run in the firmware's checkout; its image, or ValueError with the end of the build's output."""
    if not (repo / "platformio.ini").is_file():
        raise ValueError(f"{repo}: no platformio.ini, not a firmware checkout")
    cmd = [*pio_command(), "run", "-e", env, "-d", str(repo)]
    log("$ " + " ".join(cmd))
    tail: deque[str] = deque(maxlen=3)
    errors: list[str] = []  # the compiler's and linker's, first ones: the rest often follow from them
    # the first build downloads the toolchain (internet) into ~/.platformio; later ones are offline
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                          text=True, errors="replace") as proc:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            log(line)
            if line:
                tail.append(line)
            if len(errors) < 3 and (": error:" in line or ": fatal error:" in line or "undefined reference" in line):
                errors.append(line)
    if proc.returncode != 0:
        raise ValueError(f"firmware build failed (pio exit {proc.returncode}): " + " | ".join(errors or tail))
    image = repo / ".pio" / "build" / env / "firmware.bin"
    if not image.is_file():
        raise ValueError(f"the firmware build made no {image}")
    return image


def runner_files(repo: Path, exclude: list[str]) -> list[str]:
    out = subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--recurse-submodules"],
                         check=True, capture_output=True).stdout
    # and the new files git doesn't track yet (not the ignored ones): a module added and not committed goes too
    out += b"\0" + subprocess.run(["git", "-C", str(repo), "ls-files", "-z", "--others", "--exclude-standard"],
                                  check=True, capture_output=True).stdout
    paths = sorted({p.decode() for p in out.split(b"\0") if p})
    return [p for p in paths if not p.startswith(tuple(exclude)) and (repo / p).is_file()]


def entry(path: Path) -> dict:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"sha256": h.hexdigest(), "size": path.stat().st_size, "exec": os.access(path, os.X_OK)}


def firmware_name(image: Path) -> str:
    """<branch> <commit> of the firmware checkout the image was built in, else the file's name."""
    for parent in image.resolve().parents:
        if (parent / ".git").exists():
            branch, commit = git(parent, "rev-parse", "--abbrev-ref", "HEAD"), git(parent, "describe", "--always", "--dirty")
            if commit:
                return f"{branch} {commit}".strip()
    return image.name


def read_rules(runner: Path) -> dict:
    """The runner checkout's release.json; ValueError when the checkout can't make a release."""
    if not (runner / ".git").exists():
        raise ValueError(f"{runner}: not a git checkout of fb4-runner")
    try:
        rules = json.loads((runner / RULES).read_text())
    except (OSError, ValueError) as e:
        raise ValueError(f"{runner / RULES}: {e}: the robots' updater needs it")
    exclude = rules.get("exclude", []) if isinstance(rules, dict) else []
    if not isinstance(rules, dict) or rules.get("format") != 1 or not all(isinstance(e, str) for e in exclude):
        raise ValueError(f"{runner / RULES}: not format 1")
    return rules


def make_release(runner: Path, firmware: Path, name: str | None, fw_name: str | None, releases: Path,
                 log: Callable[[str], None] = lambda line: None) -> Path:
    rules = read_rules(runner)
    image = firmware.read_bytes()
    check_image(image)
    if name is None:
        base = f"r-{datetime.now():%Y%m%d-%H%M}-{git(runner, 'describe', '--always', '--dirty') or 'unknown'}"
        name = base
        for n in range(2, 100):  # made again within the minute
            if not (releases / name).exists():
                break
            name = f"{base}.{n}"
    if not RELEASE_ID.fullmatch(name):
        raise ValueError(f"bad release name {name!r}: letters, digits and ._+- only")
    target = releases / name
    if target.exists():
        raise ValueError(f"{target} exists")
    files = runner_files(runner, rules.get("exclude", []))
    log(f"{name}: {len(files)} files of {runner}, firmware {firmware}")
    tmp = releases / f".{name}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    (tmp / "files").mkdir(parents=True)
    for p in files:
        (tmp / "files" / p).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(runner / p, tmp / "files" / p)
    shutil.copyfile(firmware, tmp / "firmware.bin")
    manifest = {
        "release": name,
        "created": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
        "files": {p: entry(tmp / "files" / p) for p in files},
        "firmware": {**entry(tmp / "firmware.bin"), "exec": False, "name": fw_name or firmware_name(firmware),
                     "crc32": zlib.crc32(image)},
    }
    (tmp / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
    os.replace(tmp, target)
    return target


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runner", type=Path, required=True, help="the fb4-runner checkout")
    image = parser.add_mutually_exclusive_group(required=True)
    image.add_argument("--firmware", type=Path, help="the STM32 image (.bin)")
    image.add_argument("--firmware-repo", type=Path, help="the firmware's checkout: build it with PlatformIO")
    parser.add_argument("--pio-env", default=PIO_ENV, help=f"PlatformIO environment (default {PIO_ENV})")
    parser.add_argument("--name", help="the release's name (default r-<date>-<time>-<git describe of the runner>)")
    parser.add_argument("--firmware-name", help="default: <branch> <commit> of the image's git checkout")
    parser.add_argument("--releases", type=Path, default=RELEASES_DIR)
    args = parser.parse_args()
    try:
        read_rules(args.runner.expanduser())  # before the firmware's build: a minute for nothing else
        firmware = args.firmware or build_firmware(args.firmware_repo.expanduser(), args.pio_env)
        target = make_release(args.runner.expanduser(), firmware, args.name, args.firmware_name, args.releases)
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    manifest = json.loads((target / "manifest.json").read_text())
    print(f"{target}: {len(manifest['files'])} files, firmware {manifest['firmware']['name']} "
          f"(crc32 {manifest['firmware']['crc32']:08x})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
