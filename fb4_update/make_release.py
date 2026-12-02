"""Makes FB4 releases for fb4_update: the runner's files and the STM32 firmware image, from git.

A release is a commit of fb4-runner tagged fb4-r<N>: the runner's code with firmware/firmware.bin (the image that
goes to the robots) and firmware/firmware.json (where it was built from). Any computer makes the same release of a
tag, byte for byte, without building the firmware: the robots updated from another computer show the same versions
and download and flash nothing anew.

    make fb4-release [RUNNER=~/fb4-runner] [FWREPO=~/FootBot4_Firmware]   a new release (fb4_update: Build)
    make fb4-release REF=fb4-r3                                          that release again (fb4_update: Rebuild)
    make fb4-release TEST=1 [FWREPO=..]                                  a test release of the working trees

A new release:
1. the runner's checkout is on a branch with an upstream, without uncommitted changes, not behind its upstream;
2. with FWREPO the firmware is built there (pio run -e disco_f429zi, as its CI): its checkout without uncommitted
   changes, its commit pushed (firmware.json names it). Without FWREPO the runner's firmware/ stays as it is;
3. a new image goes to firmware/ and is committed ("release: firmware <branch> <commit>");
4. HEAD is tagged fb4-r<N> (its tag when it has one) and pushed with the branch at once (git push --atomic). A
   failed push (no network) doesn't stop the release: push it later (fb4_update: Push, or this command again);
5. fb4_releases/<tag>/ is made from the tag's tree (git, not the working tree; with the submodules at their commits).

A test release takes the working trees as they are (uncommitted changes, an image of FWREPO built as it is) and
commits, tags and pushes nothing: test-<git describe>-<hash of its manifest>.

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
from pathlib import Path
from typing import Callable, Optional

RELEASES_DIR = Path(__file__).resolve().parents[1] / "fb4_releases"
RULES = "release.json"  # in the runner's checkout: what a release restarts, builds and leaves out (fb4-updater)
FIRMWARE_BIN = "firmware/firmware.bin"  # in the runner's checkout: the image of its releases
FIRMWARE_INFO = "firmware/firmware.json"  # where it was built from
RELEASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
TAG = re.compile(r"fb4-r([0-9]+)")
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
    tag: Optional[str] = None  # None for a test release
    pushed: Optional[bool] = None  # None: nothing to push (a test release)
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
    changed = " +changes" if dirty(repo) else ""  # only in a test release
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


def write_release(src: Path, files: list[str], image: bytes, fw_name: str, name: Optional[str], commit: Optional[str],
                  releases: Path, log: Log) -> tuple[str, Path]:
    """fb4_releases/<name>/ (name None: test-<describe>-<hash of the manifest>); the same one is kept."""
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
        if name is None:
            digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:8]
            name = f"test-{git_maybe(src, 'describe', '--tags', '--always', '--dirty') or 'unknown'}-{digest}"
        if not RELEASE_ID.fullmatch(name):
            raise ReleaseError(f"bad release name {name!r}: letters, digits and ._+- only")
        manifest = {"release": name, **manifest}
        target = releases / name
        if (target / "manifest.json").is_file():
            if json.loads((target / "manifest.json").read_text()) == manifest:
                log(f"{name} is in {releases} already")
                return name, target
            raise ReleaseError(f"{target} exists with other files: remove it")
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
        shutil.rmtree(target, ignore_errors=True)  # a broken one
        os.replace(tmp, target)
        log(f"{name}: {len(files)} files, firmware {fw_name}")
        return name, target
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def release_tags(runner: Path) -> list[str]:
    """fb4-r<N> tags of the runner, newest first."""
    tags = [t for t in (git_maybe(runner, "tag", "--list", "fb4-r*") or "").split() if TAG.fullmatch(t)]
    return sorted(tags, key=lambda t: int(TAG.fullmatch(t).group(1)), reverse=True)


def push(runner: Path, tag: str, log: Log) -> tuple[bool, str]:
    """The tag and its commit to the upstream branch of the checkout, both or none (--atomic)."""
    try:
        branch, remote, remote_branch = upstream(runner)
        commit = git(runner, "rev-parse", f"{tag}^{{commit}}")
        git(runner, "push", "--atomic", "--quiet", remote, f"{commit}:refs/heads/{remote_branch}", f"refs/tags/{tag}")
        log(f"pushed {tag} and {branch} to {remote}/{remote_branch}")
        return True, ""
    except ReleaseError as e:
        error = str(e)
        if "already exists" in error or "rejected" in error and "tags/" in error:
            error += f" — {tag} was made elsewhere too: git tag -d {tag}, git pull, build again"
        log(f"not pushed: {error}")
        return False, error


def new_release(runner: Path, firmware_repo: Optional[Path], releases: Path, log: Log) -> Made:
    check_runner(runner)
    branch, remote, remote_branch = upstream(runner)
    if changes := dirty(runner):
        raise ReleaseError(f"{runner} has uncommitted changes ({', '.join(c[3:] for c in changes[:5])}): commit "
                           "them, or make a test release")
    online = fetch(runner, remote, log)
    behind = int(git(runner, "rev-list", "--count", f"HEAD..{remote}/{remote_branch}") or 0) \
        if git_maybe(runner, "rev-parse", "--verify", "-q", f"{remote}/{remote_branch}") else 0
    if behind:
        raise ReleaseError(f"{branch} is {behind} commits behind {remote}/{remote_branch}: git pull first")
    notes = [] if online else ["origin wasn't reachable: the tag may clash with one made elsewhere"]

    if firmware_repo is not None:
        if changes := dirty(firmware_repo):
            raise ReleaseError(f"{firmware_repo} has uncommitted changes ({', '.join(c[3:] for c in changes[:5])}): "
                               "commit and push them, or make a test release")
        fw_branch = git_maybe(firmware_repo, "symbolic-ref", "--short", "-q", "HEAD")
        fetch(firmware_repo, git_maybe(firmware_repo, "config", f"branch.{fw_branch}.remote") or "origin", log)
        if not git(firmware_repo, "branch", "--remotes", "--contains", "HEAD"):
            raise ReleaseError(f"the firmware's commit {git(firmware_repo, 'rev-parse', '--short', 'HEAD')} isn't "
                               f"pushed: firmware.json would name a commit nobody else has (git push in "
                               f"{firmware_repo})")
        image = build_firmware(firmware_repo, log).read_bytes()
        check_image(image)
        info = firmware_info(firmware_repo, image)
        old = None
        try:
            old = json.loads((runner / FIRMWARE_INFO).read_text())
        except (OSError, ValueError):
            pass
        if old == info:
            log(f"firmware {info['name']}: the same as in {FIRMWARE_BIN}")
        else:
            (runner / FIRMWARE_BIN).parent.mkdir(exist_ok=True)
            (runner / FIRMWARE_BIN).write_bytes(image)
            (runner / FIRMWARE_INFO).write_text(json.dumps(info, indent=1) + "\n")
            git(runner, "add", FIRMWARE_BIN, FIRMWARE_INFO)
            git(runner, "commit", "--quiet", "-m", f"release: firmware {info['name']}",
                "-m", f"{info['repo']}/commit/{info['commit']}, crc32 {info['crc32']:08x}")
            log(f"committed firmware {info['name']} to {branch}")
            notes.append(f"firmware {info['name']} committed")

    commit = git(runner, "rev-parse", "HEAD")
    tag = next((t for t in release_tags(runner) if git(runner, "rev-parse", f"{t}^{{commit}}") == commit), None)
    if tag is None:
        tags = release_tags(runner)
        tag = f"fb4-r{int(TAG.fullmatch(tags[0]).group(1)) + 1 if tags else 1}"
        _, info = read_firmware(runner)
        git(runner, "tag", "-a", tag, "-m", f"FB4 release {tag}: firmware {info.get('name')}")
        log(f"tagged {git(runner, 'rev-parse', '--short', 'HEAD')} {tag}")
    else:
        log(f"HEAD is {tag} already")
    made = rebuild(runner, tag, releases, log, fetch_first=False)
    made.pushed, error = push(runner, tag, log)
    made.notes = notes + ([] if made.pushed else [f"NOT pushed: {error}"])
    return made


def rebuild(runner: Path, tag: str, releases: Path, log: Log, fetch_first: bool = True) -> Made:
    """The release of a tag, from git: the same on any computer."""
    if not (runner / ".git").exists():
        raise ReleaseError(f"{runner}: not a git checkout of fb4-runner")
    if not TAG.fullmatch(tag):
        raise ReleaseError(f"{tag!r} is not a release tag (fb4-r<N>)")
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


def test_release(runner: Path, firmware_repo: Optional[Path], releases: Path, log: Log) -> Made:
    """The working trees as they are; nothing is committed, tagged or pushed."""
    check_runner(runner)
    if firmware_repo is not None:
        image = build_firmware(firmware_repo, log).read_bytes()
        check_image(image)
        fw_name = firmware_info(firmware_repo, image)["name"]
    else:
        image, info = read_firmware(runner)
        fw_name = str(info.get("name"))
    rules = read_rules(runner)
    name, path = write_release(runner, working_files(runner, rules.get("exclude", [])), image, fw_name, None, None,
                               releases, log)
    return Made(name, path, notes=["test release: nothing committed or pushed"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runner", type=Path, default=Path("~/fb4-runner"), help="the fb4-runner checkout")
    parser.add_argument("--firmware-repo", type=Path,
                        help="the firmware's checkout: build it with PlatformIO for the release; "
                             "without it the runner's firmware/ stays")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="a test release of the working trees: no commit, no push")
    mode.add_argument("--ref", help="make the release of this tag (fb4-r<N>) again, no firmware build")
    parser.add_argument("--releases", type=Path, default=RELEASES_DIR)
    args = parser.parse_args()
    runner = args.runner.expanduser()
    firmware = args.firmware_repo.expanduser() if args.firmware_repo else None
    try:
        if args.ref:
            made = rebuild(runner, args.ref, args.releases, print)
        elif args.test:
            made = test_release(runner, firmware, args.releases, print)
        else:
            made = new_release(runner, firmware, args.releases, print)
    except (OSError, ReleaseError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{made.path}" + "".join(f"; {n}" for n in made.notes))
    return 0 if made.pushed is not False else 2


if __name__ == "__main__":
    sys.exit(main())
