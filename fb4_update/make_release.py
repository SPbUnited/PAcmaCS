"""Makes FB4 releases for fb4_update: the runner's files and the STM32 firmware image, from git.

A release is a commit of fb4-runner tagged fb4-r<N>-<YYMMDD> (fb4-r1..fb4-r3: before the date was in the name): the
runner's code with firmware/firmware.bin (the image that goes to the robots) and firmware/firmware.json (where it was
built from). Any computer makes the same release of a tag, byte for byte, without building the firmware: the robots
updated from another computer show the same versions and download and flash nothing anew.

    make fb4-release [RUNNER=~/fb4-runner] [FWREPO=~/FootBot4_Firmware] [MSG="fix: .."]  a new release (fb4_update: Build)
    make fb4-release REF=fb4-r4-261208                                    that release again (fb4_update: Rebuild)
    make fb4-release URGENT=1 [FWREPO=..]                                 an urgent release of the working trees

A new release:
1. the runner's checkout is on a branch with an upstream, not behind it; with FWREPO the firmware's checkout too, on
   FIRMWARE_BRANCH (--firmware-branch "" for any): another branch has no UART control from the RPi, the robot stands
   and its updater rolls the release back;
2. the firmware's uncommitted changes are committed (all of them but the ignored files, MSG or "release: uncommitted
   changes"), it is built there (pio run -e disco_f429zi, as its CI), and its image goes to the runner's firmware/
   when its sha256 differs from the one there (the build is reproducible: the same commit gives the same bytes);
3. the runner's uncommitted changes and the new firmware/ are committed in one commit; a submodule with its own
   uncommitted changes stops the release: commit them in the submodule first;
4. HEAD is tagged fb4-r<N>-<YYMMDD> (its tag when it has one), N one more than the newest tag's;
5. fb4_releases/<tag>/ is made from the tag's tree (git, not the working tree; with the submodules at their commits);
6. the firmware's commit is pushed to its branch, the runner's commit and tag at once (git push --atomic). A push that
   fails (no network, the remote moved on) doesn't stop the release: push it later (fb4_update: Push, or this
   command again).

An urgent release takes the working trees as they are (uncommitted changes, any branch, behind or not, the firmware of
FWREPO built as it is) and commits, tags and pushes nothing: fb4-urgent-<YYMMDD>-<HHMM>, "urgent" in its manifest. It
is on this computer only. The image is still checked (check_image) and a firmware that doesn't compile is no release.

fb4_releases/<release>/: manifest.json, files/<path> (without the runner's release.json "exclude" prefixes, so
without firmware/) and firmware.bin. The robots' updater (fb4-updater, its own repository) checks every path and hash
of the manifest and takes its rules from the release's release.json: change the manifest's format together with it.

Standard library and git only; PlatformIO for the firmware's build.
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
import tempfile
import zlib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

RELEASES_DIR = Path(__file__).resolve().parents[1] / "fb4_releases"
RULES = "release.json"  # in the runner's checkout: what a release restarts, builds and leaves out (fb4-updater)
FIRMWARE_BIN = "firmware/firmware.bin"  # in the runner's checkout: the image of its releases
FIRMWARE_INFO = "firmware/firmware.json"  # where it was built from
RELEASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
TAG = re.compile(r"fb4-r([0-9]+)(?:-[0-9]{6})?")  # fb4-r<N>-<YYMMDD>; fb4-r1..fb4-r3 were made without the date
URGENT_PREFIX = "fb4-urgent-"  # + <YYMMDD>-<HHMM>: an urgent release of the working trees, never in git
# The firmware with the RPi's UART control: on another branch (main) the runner gets no telemetry frames, the robot
# stands and its updater rolls the release back
FIRMWARE_BRANCH = "fb4/uart-canfuoco"
PIO_ENV = "disco_f429zi"  # the firmware's platformio.ini and CI (.github/workflows/release.yml)

# STM32F429ZI, as check_image of fb4-updater's stm32.py and fb4-runner's src/utils/flash_firmware.py
FLASH_BASE = 0x0800_0000
FLASH_SIZE = 2 * 1024 * 1024
RAM_RANGE = (0x2000_0000, 0x2003_0000)

Log = Callable[[str], None]


class ReleaseError(ValueError):
    pass


@dataclass
class Made:
    name: str
    path: Path
    tag: Optional[str] = None  # None for an urgent release
    pushed: Optional[bool] = None  # None: nothing to push (an urgent release)
    urgent: bool = False
    notes: list[str] = field(default_factory=list)  # what the window shows with the result


def check_image(data: bytes) -> None:
    if not 8 <= len(data) <= FLASH_SIZE:
        raise ReleaseError(f"firmware image size {len(data)} B is not plausible")
    sp, reset = struct.unpack_from("<II", data)
    if not RAM_RANGE[0] < sp <= RAM_RANGE[1]:
        raise ReleaseError(f"firmware: initial stack pointer 0x{sp:08x} is not in RAM")
    if not (FLASH_BASE <= reset < FLASH_BASE + len(data) and reset & 1):
        raise ReleaseError(f"firmware: reset vector 0x{reset:08x} is not a thumb address inside the image")


def git(repo: Path, *args: str, env: Optional[dict] = None) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env={**os.environ, **env} if env else None)
    if done.returncode != 0:  # the lines that say what's wrong, not git's advice around them
        lines = [line.strip() for line in done.stderr.splitlines() if line.strip()]
        said = [line for line in lines if line.startswith(("fatal:", "error:", "!"))] or lines[-1:]
        raise ReleaseError(f"git {args[0]} in {repo}: {' '.join(said[:2]) or done.returncode}")
    return done.stdout.rstrip()  # not the start: git status --porcelain begins with a space


def git_maybe(repo: Path, *args: str) -> Optional[str]:
    try:
        return git(repo, *args)
    except ReleaseError:
        return None


def dirty(repo: Path) -> list[str]:
    """Uncommitted changes and untracked files (not the ignored ones), as git status --porcelain."""
    return [line for line in git(repo, "status", "--porcelain").splitlines() if line]


def dirty_submodules(repo: Path) -> list[str]:
    """Submodules with uncommitted changes of their own: the repository's commit can't take them."""
    paths = (git_maybe(repo, "config", "-f", ".gitmodules", "--get-regexp", r"\.path$") or "").splitlines()
    return [path for line in paths if (path := line.split(" ", 1)[-1]) and (repo / path / ".git").exists()
            and dirty(repo / path)]


def commit_all(repo: Path, subject: str, log: Log, body: str = "") -> bool:
    """All uncommitted changes of the checkout but the ignored files, in one commit; False when there were none."""
    if not dirty(repo):
        return False
    if subs := dirty_submodules(repo):
        raise ReleaseError(f"{repo}: the submodule {', '.join(subs)} has uncommitted changes of its own: commit them "
                           "there first, or make an urgent release")
    git(repo, "add", "--all")
    files = git(repo, "diff", "--cached", "--name-only").splitlines()
    if not files:
        return False
    listed = "\n".join(f"- {f}" for f in files[:30]) + (f"\n- and {len(files) - 30} more" if len(files) > 30 else "")
    git(repo, "commit", "--quiet", "-m", subject, "-m", (body + "\n\n" if body else "") + listed)
    log(f"committed in {repo}: {subject}")
    for f in files:
        log(f"  {f}")
    return True


def behind(repo: Path, remote: str, remote_branch: str) -> int:
    if git_maybe(repo, "rev-parse", "--verify", "-q", f"{remote}/{remote_branch}") is None:
        return 0
    return int(git(repo, "rev-list", "--count", f"HEAD..{remote}/{remote_branch}") or 0)


def upstream(repo: Path) -> tuple[str, str, str]:
    """(branch, remote, remote branch) of the checkout; ReleaseError when it's on no branch or has no upstream."""
    branch = git_maybe(repo, "symbolic-ref", "--short", "-q", "HEAD")
    if not branch:
        raise ReleaseError(f"{repo} is on no branch (detached HEAD): check out the branch to release from")
    remote = git_maybe(repo, "config", f"branch.{branch}.remote")
    merge = git_maybe(repo, "config", f"branch.{branch}.merge")
    if not remote or not merge:
        raise ReleaseError(f"{repo}: {branch} has no upstream: git push -u origin {branch}")
    return branch, remote, merge.removeprefix("refs/heads/")


def fetch(repo: Path, remote: str, log: Log) -> bool:
    try:
        git(repo, "fetch", "--tags", "--quiet", remote)
        return True
    except ReleaseError as e:
        log(f"can't fetch {remote} of {repo} (offline?), going on with what is known: {e}")
        return False


def https_url(url: str) -> str:
    m = re.fullmatch(r"git@([^:]+):(.+?)(\.git)?", url)
    return f"https://{m.group(1)}/{m.group(2)}" if m else url.removesuffix(".git")


def pio_command() -> list[str]:
    for name in ("pio", "platformio"):
        if found := shutil.which(name):
            return [found]
    if importlib.util.find_spec("platformio") is not None:
        return [sys.executable, "-m", "platformio"]
    raise ReleaseError("PlatformIO is not installed here: pip install platformio")


def build_firmware(repo: Path, log: Log, env: str = PIO_ENV) -> Path:
    """pio run in the firmware's checkout; its image, or ReleaseError with the compiler's first errors."""
    if not (repo / "platformio.ini").is_file():
        raise ReleaseError(f"{repo}: no platformio.ini, not a firmware checkout")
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
        raise ReleaseError(f"firmware build failed (pio exit {proc.returncode}): " + " | ".join(errors or tail))
    image = repo / ".pio" / "build" / env / "firmware.bin"
    if not image.is_file():
        raise ReleaseError(f"the firmware build made no {image}")
    return image


def firmware_info(repo: Path, image: bytes) -> dict:
    """firmware.json for an image built in the firmware's checkout."""
    branch = git_maybe(repo, "symbolic-ref", "--short", "-q", "HEAD") or "detached"
    commit = git(repo, "rev-parse", "HEAD")
    remote = git_maybe(repo, "config", f"branch.{branch}.remote") or "origin"
    changed = " +changes" if dirty(repo) else ""  # only in an urgent release
    return {"repo": https_url(git_maybe(repo, "remote", "get-url", remote) or str(repo)), "branch": branch,
            "commit": commit, "name": f"{branch} {commit[:7]}{changed}", "sha256": hashlib.sha256(image).hexdigest(),
            "size": len(image), "crc32": zlib.crc32(image)}


def read_rules(tree: Path) -> dict:
    """release.json of a runner's tree; ReleaseError when it can't make a release."""
    try:
        rules = json.loads((tree / RULES).read_text())
    except (OSError, ValueError) as e:
        raise ReleaseError(f"{tree / RULES}: {e}: the robots' updater needs it")
    exclude = rules.get("exclude", []) if isinstance(rules, dict) else []
    if not isinstance(rules, dict) or rules.get("format") != 1 or not all(isinstance(e, str) for e in exclude):
        raise ReleaseError(f"{tree / RULES}: not format 1")
    return rules


def check_runner(runner: Path) -> None:
    if not (runner / ".git").exists():
        raise ReleaseError(f"{runner}: not a git checkout of fb4-runner")
    read_rules(runner)


def read_firmware(tree: Path) -> tuple[bytes, dict]:
    """firmware/ of a runner's tree: the image and its firmware.json, checked against each other."""
    try:
        image = (tree / FIRMWARE_BIN).read_bytes()
        info = json.loads((tree / FIRMWARE_INFO).read_text())
    except (OSError, ValueError) as e:
        raise ReleaseError(f"the runner has no usable {FIRMWARE_BIN} and {FIRMWARE_INFO}: {e}")
    check_image(image)
    if not isinstance(info, dict) or info.get("sha256") != hashlib.sha256(image).hexdigest():
        raise ReleaseError(f"{FIRMWARE_INFO} doesn't describe {FIRMWARE_BIN} (sha256)")
    return image, info


def export(runner: Path, commit: str, dst: Path) -> None:
    """The commit's tree with its submodules at their commits into dst, by git (not the working tree)."""
    def checkout(repo: Path, rev: str, prefix: Path) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}  # the checkout's own index stays as it is
            git(repo, "read-tree", rev, env=index)
            git(repo, "checkout-index", "--all", f"--prefix={prefix}/", env=index)

    checkout(runner, commit, dst)
    for line in git(runner, "ls-tree", "-r", "-z", commit).split("\0"):
        if line.startswith("160000 "):
            meta, path = line.split("\t", 1)
            sub_commit = meta.split()[2]
            if git_maybe(runner / path, "cat-file", "-e", f"{sub_commit}^{{commit}}") is None:
                raise ReleaseError(f"the submodule {path} has no {sub_commit[:7]}: git submodule update --init")
            checkout(runner / path, sub_commit, dst / path)


def tree_files(tree: Path, exclude: list[str]) -> list[str]:
    paths = []
    for root, dirs, files in os.walk(tree):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in files:
            rel = (Path(root) / name).relative_to(tree).as_posix()
            if not rel.startswith(tuple(exclude)) and (tree / rel).is_file():
                paths.append(rel)
    return sorted(paths)


def working_files(runner: Path, exclude: list[str]) -> list[str]:
    """A test release: what git has in the checkout (with its submodule) and the untracked files it doesn't ignore,
    as the working tree has them."""
    out = subprocess.run(["git", "-C", str(runner), "ls-files", "-z", "--recurse-submodules"],
                         check=True, capture_output=True).stdout
    out += b"\0" + subprocess.run(["git", "-C", str(runner), "ls-files", "-z", "--others", "--exclude-standard"],
                                  check=True, capture_output=True).stdout
    paths = sorted({p.decode() for p in out.split(b"\0") if p})
    return [p for p in paths if not p.startswith(tuple(exclude)) and (runner / p).is_file()]


def entry(path: Path) -> dict:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return {"sha256": h.hexdigest(), "size": path.stat().st_size, "exec": os.access(path, os.X_OK)}


def write_release(src: Path, files: list[str], image: bytes, fw_name: str, name: str, commit: Optional[str],
                  releases: Path, log: Log, urgent: bool = False) -> tuple[str, Path]:
    """fb4_releases/<name>/; the same one is kept. An urgent one whose name is taken by another gets -2, -3, .."""
    releases.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".make-", dir=releases))
    try:
        for p in files:
            (tmp / "files" / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src / p, tmp / "files" / p)
        (tmp / "firmware.bin").write_bytes(image)
        manifest = {"files": {p: entry(tmp / "files" / p) for p in files},
                    "firmware": {**entry(tmp / "firmware.bin"), "exec": False, "name": fw_name,
                                 "crc32": zlib.crc32(image)}}
        if commit:
            manifest["commit"] = commit
        if urgent:
            manifest["urgent"] = True
        base = name
        for n in range(2, 100):
            if not RELEASE_ID.fullmatch(name):
                raise ReleaseError(f"bad release name {name!r}: letters, digits and ._+- only")
            target = releases / name
            if not (target / "manifest.json").is_file():
                break
            if json.loads((target / "manifest.json").read_text()) == {"release": name, **manifest}:
                log(f"{name} is in {releases} already")
                return name, target
            if not urgent:
                raise ReleaseError(f"{target} exists with other files: remove it")
            name = f"{base}-{n}"
        manifest = {"release": name, **manifest}
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
        shutil.rmtree(target, ignore_errors=True)  # a broken one
        os.replace(tmp, target)
        log(f"{name}: {len(files)} files, firmware {fw_name}")
        return name, target
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def release_tags(runner: Path) -> list[str]:
    """fb4-r<N>[-<YYMMDD>] tags of the runner, newest first."""
    tags = [t for t in (git_maybe(runner, "tag", "--list", "fb4-r*") or "").split() if TAG.fullmatch(t)]
    return sorted(tags, key=lambda t: (int(TAG.fullmatch(t).group(1)), t), reverse=True)


def next_tag(runner: Path, now: datetime) -> str:
    tags = release_tags(runner)
    number = int(TAG.fullmatch(tags[0]).group(1)) + 1 if tags else 1
    return f"fb4-r{number}-{now:%y%m%d}"


def push_firmware(firmware_repo: Path, commit: str, branch: str, log: Log) -> tuple[bool, str]:
    """The firmware's commit (named in firmware.json) to its branch, unless a remote branch has it already."""
    try:
        if git_maybe(firmware_repo, "cat-file", "-e", f"{commit}^{{commit}}") is None:
            return False, f"the firmware's commit {commit[:7]} isn't in {firmware_repo}"
        if git(firmware_repo, "branch", "--remotes", "--contains", commit):
            return True, ""
        remote = git_maybe(firmware_repo, "config", f"branch.{branch}.remote") or "origin"
        merge = git_maybe(firmware_repo, "config", f"branch.{branch}.merge") or f"refs/heads/{branch}"
        git(firmware_repo, "push", "--quiet", remote, f"{commit}:{merge}")
        log(f"pushed the firmware's {commit[:7]} to {remote}/{merge.removeprefix('refs/heads/')}")
        return True, ""
    except ReleaseError as e:
        log(f"firmware not pushed: {e}")
        return False, f"firmware: {e}"


def push(runner: Path, tag: str, log: Log, firmware_repo: Optional[Path] = None) -> tuple[bool, str]:
    """The firmware's commit of the tag (with its checkout), then the tag and its commit to the upstream branch of
    the runner's checkout, both or none (--atomic). Each is tried: one failing doesn't keep the other back."""
    errors = []
    if firmware_repo is not None:
        try:
            info = json.loads(git(runner, "show", f"{tag}:{FIRMWARE_INFO}"))
            ok, error = push_firmware(firmware_repo, str(info["commit"]), str(info.get("branch", "")), log)
            if not ok:
                errors.append(error)
        except (ReleaseError, ValueError, KeyError, TypeError) as e:
            errors.append(f"firmware: no {FIRMWARE_INFO} in {tag}: {e}")
    try:
        branch, remote, remote_branch = upstream(runner)
        commit = git(runner, "rev-parse", f"{tag}^{{commit}}")
        git(runner, "push", "--atomic", "--quiet", remote, f"{commit}:refs/heads/{remote_branch}", f"refs/tags/{tag}")
        log(f"pushed {tag} and {branch} to {remote}/{remote_branch}")
    except ReleaseError as e:
        error = str(e)
        if "already exists" in error or "rejected" in error and "tags/" in error:
            error += f" — {tag} was made elsewhere too: git tag -d {tag}, git pull, build again"
        elif "rejected" in error or "fetch first" in error or "non-fast-forward" in error:
            error += " — the branch moved on: git pull, then Push (or build again)"
        log(f"not pushed: {error}")
        errors.append(error)
    return not errors, "; ".join(errors)


def new_release(runner: Path, firmware_repo: Optional[Path], releases: Path, log: Log, message: str = "",
                firmware_branch: str = FIRMWARE_BRANCH, now: Optional[datetime] = None) -> Made:
    now = now or datetime.now()
    message = " ".join(message.split())  # one line: it's a commit's subject
    check_runner(runner)
    branch, remote, remote_branch = upstream(runner)
    online = fetch(runner, remote, log)
    if n := behind(runner, remote, remote_branch):
        raise ReleaseError(f"{branch} is {n} commits behind {remote}/{remote_branch}: git pull first (or an urgent "
                           "release)")
    notes = [] if online else ["origin wasn't reachable: the tag may clash with one made elsewhere"]
    if subs := dirty_submodules(runner):  # before the firmware's commit: the release would stop after it
        raise ReleaseError(f"{runner}: the submodule {', '.join(subs)} has uncommitted changes of its own: commit "
                           "them there first, or make an urgent release")

    firmware_changed = None  # the new firmware's name when it goes to firmware/
    if firmware_repo is not None:
        fw_branch, fw_remote, fw_remote_branch = upstream(firmware_repo)
        if firmware_branch and fw_branch != firmware_branch:
            raise ReleaseError(f"{firmware_repo} is on {fw_branch}, the robots need {firmware_branch} (UART control "
                               f"from the RPi): git checkout {firmware_branch}, or an urgent release")
        fetch(firmware_repo, fw_remote, log)
        if n := behind(firmware_repo, fw_remote, fw_remote_branch):
            raise ReleaseError(f"{firmware_repo}: {fw_branch} is {n} commits behind {fw_remote}/{fw_remote_branch}: "
                               "git pull first (or an urgent release)")
        if commit_all(firmware_repo, message or "release: uncommitted changes", log,
                      "Committed by the FB4 release build (PAcmaCS make_release) with the files below."):
            notes.append("the firmware's changes committed")
        image = build_firmware(firmware_repo, log).read_bytes()
        check_image(image)
        info = firmware_info(firmware_repo, image)
        try:
            old = (runner / FIRMWARE_BIN).read_bytes()
        except OSError:
            old = None
        if old == image:
            log(f"firmware {info['name']}: the same image as in {FIRMWARE_BIN}, kept")
        else:
            (runner / FIRMWARE_BIN).parent.mkdir(exist_ok=True)
            (runner / FIRMWARE_BIN).write_bytes(image)
            (runner / FIRMWARE_INFO).write_text(json.dumps(info, indent=1) + "\n")
            firmware_changed = info
            notes.append(f"firmware {info['name']} committed")

    runner_changes = [c[3:] for c in dirty(runner) if not c[3:].startswith("firmware/")]
    if firmware_changed and not runner_changes:
        subject = message or f"release: firmware {firmware_changed['name']}"
    else:
        subject = message or "release: uncommitted changes" + (
            f" and firmware {firmware_changed['name']}" if firmware_changed else "")
    body = (f"firmware {firmware_changed['repo']}/commit/{firmware_changed['commit']}, crc32 "
            f"{firmware_changed['crc32']:08x}" if firmware_changed else "")
    if commit_all(runner, subject, log, body) and runner_changes:
        notes.append("the runner's changes committed")

    commit = git(runner, "rev-parse", "HEAD")
    tag = next((t for t in release_tags(runner) if git(runner, "rev-parse", f"{t}^{{commit}}") == commit), None)
    if tag is None:
        tag = next_tag(runner, now)
        _, info = read_firmware(runner)
        git(runner, "tag", "-a", tag, "-m", f"FB4 release {tag}: firmware {info.get('name')}")
        log(f"tagged {git(runner, 'rev-parse', '--short', 'HEAD')} {tag}")
    else:
        log(f"HEAD is {tag} already")
    made = rebuild(runner, tag, releases, log, fetch_first=False)
    made.pushed, error = push(runner, tag, log, firmware_repo)
    made.notes = notes + ([] if made.pushed else [f"NOT pushed: {error}"])
    return made


def rebuild(runner: Path, tag: str, releases: Path, log: Log, fetch_first: bool = True) -> Made:
    """The release of a tag, from git: the same on any computer."""
    if not (runner / ".git").exists():
        raise ReleaseError(f"{runner}: not a git checkout of fb4-runner")
    if not TAG.fullmatch(tag):
        raise ReleaseError(f"{tag!r} is not a release tag (fb4-r<N>-<YYMMDD>)")
    if fetch_first:
        fetch(runner, git_maybe(runner, "config", "remote.pushDefault") or "origin", log)
    commit = git_maybe(runner, "rev-parse", "--verify", "-q", f"{tag}^{{commit}}")
    if not commit:
        raise ReleaseError(f"no tag {tag} in {runner} (git fetch --tags)")
    with tempfile.TemporaryDirectory(prefix="fb4-release-") as tmp:
        tree = Path(tmp)
        export(runner, commit, tree)
        rules = read_rules(tree)
        image, info = read_firmware(tree)
        name, path = write_release(tree, tree_files(tree, rules.get("exclude", [])), image, str(info.get("name")),
                                   tag, commit, releases, log)
    return Made(name, path, tag)


def urgent_release(runner: Path, firmware_repo: Optional[Path], releases: Path, log: Log,
                   now: Optional[datetime] = None) -> Made:
    """The working trees as they are: no checks of branches, upstreams or uncommitted changes; nothing is committed,
    tagged or pushed. Only a firmware that compiles and passes check_image."""
    now = now or datetime.now()
    check_runner(runner)
    if firmware_repo is not None:
        image = build_firmware(firmware_repo, log).read_bytes()
        check_image(image)
        fw_name = firmware_info(firmware_repo, image)["name"]
    else:
        image, info = read_firmware(runner)
        fw_name = str(info.get("name"))
    rules = read_rules(runner)
    name, path = write_release(runner, working_files(runner, rules.get("exclude", [])), image, fw_name,
                               f"{URGENT_PREFIX}{now:%y%m%d-%H%M}", None, releases, log, urgent=True)
    log(f"URGENT release {name}: the working trees of this computer, nothing committed or pushed")
    return Made(name, path, urgent=True, notes=["URGENT: the working trees, nothing committed or pushed"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runner", type=Path, default=Path("~/fb4-runner"), help="the fb4-runner checkout")
    parser.add_argument("--firmware-repo", type=Path,
                        help="the firmware's checkout: build it with PlatformIO for the release; "
                             "without it the runner's firmware/ stays")
    parser.add_argument("--firmware-branch", default=FIRMWARE_BRANCH,
                        help=f"the branch the firmware's checkout must be on (default {FIRMWARE_BRANCH}; \"\": any)")
    parser.add_argument("--message", default="", help="the subject of the commits of uncommitted changes")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--urgent", action="store_true",
                      help="an urgent release of the working trees: no checks, no commit, no push")
    mode.add_argument("--ref", help="make the release of this tag (fb4-r<N>-<YYMMDD>) again, no firmware build")
    parser.add_argument("--releases", type=Path, default=RELEASES_DIR)
    args = parser.parse_args()
    runner = args.runner.expanduser()
    firmware = args.firmware_repo.expanduser() if args.firmware_repo else None
    try:
        if args.ref:
            made = rebuild(runner, args.ref, args.releases, print)
        elif args.urgent:
            made = urgent_release(runner, firmware, args.releases, print)
        else:
            made = new_release(runner, firmware, args.releases, print, args.message, args.firmware_branch)
    except (OSError, ReleaseError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{made.path}" + "".join(f"; {n}" for n in made.notes))
    return 0 if made.pushed is not False else 2


if __name__ == "__main__":
    sys.exit(main())
