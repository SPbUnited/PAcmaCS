import type Component from "../loadComponents";
import { bus, sendMessage, watchRobotStatus } from "../socketManager";
import "./fb4_updates.css";

// The FB4 robots' versions (raspberry_status from their runner, about once a second) and their updates through
// PAcmaCS fb4_update (fb4_update/main.py): it serves the selected release of fb4_releases/ and drives the robots'
// fb4-updater. The versions are the fields 11..16 of RaspberryStatus. Build makes a release there (make_release.py):
// uncommitted changes committed (Message), the firmware built with PlatformIO if its checkout is typed and its image
// committed to the runner's firmware/ when it differs, the runner's commit tagged fb4-r<N>-<YYMMDD> and pushed if it
// can be; Deploy does that and installs it on the ticked robots; Urgent deploy installs the working trees as they are
// (no check, commit or push: fb4-urgent-<YYMMDD>-<HHMM>, marked red); Rebuild makes a tag's release again.

const ROBOT_COUNT = 16;

type Fields = Record<string, unknown>;

function fields(value: unknown): Fields {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Fields : {};
}

function number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

// update_robot_status of the serviz backend: a list of RobotTelemetry as dicts, the newest of each robot
function readRobotTelemetry(value: unknown): { id: number; raspberry: Fields }[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    const data = fields(item);
    const id = data.robot_id;
    if (typeof id !== "number" || !Number.isInteger(id) || id < 0 || id >= ROBOT_COUNT) return [];
    return [{ id, raspberry: fields(data.raspberry_status) }];
  });
}

const SEEN_TIMEOUT_MS = 5_000; // a robot without telemetry this long is listed only while it has an update
const RESULT_SHOWN_S = 60; // and for this long after its update ended: "connection refused" of a robot that is off

interface Versions {
  release?: string;
  previous_release?: string;
  firmware?: string;
  firmware_crc?: number;
  detector_release?: string;
  update_result?: string;
}

interface Robot {
  versions: Versions;
  lastSeen: number;
}

interface Job {
  cmd?: string;
  stage?: string;
  msg?: string;
  done?: boolean;
  ok?: boolean;
  result?: string;
  time?: number;
}

interface Build {
  runner?: string;
  firmware_dir?: string; // the firmware's checkout last typed
  firmware_branch?: string; // the branch a new release's firmware must be on
  running?: string; // "build", "deploy", "urgent deploy", "rebuild fb4-r3", "push fb4-r3"; "" when idle
  ok?: boolean;
  result?: string;
  time?: number;
  unpushed?: string | null; // the tag of the last new release whose push failed
  tags?: string[]; // fb4-r<N>-<YYMMDD> of the runner, newest first
  firmware?: string; // the runner's firmware/firmware.json
  log?: string[];
}

interface ReleaseInfo {
  name: string;
  commit?: string;
  created?: string;
  files?: number;
  firmware?: string;
  firmware_crc?: number;
  urgent?: boolean;
}

// An urgent release (make_release.py URGENT_PREFIX): the working trees of one computer, in no git
function isUrgent(name: string | undefined): boolean {
  return name?.startsWith("fb4-urgent-") ?? false;
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value !== "" ? value : undefined;
}

function readVersions(raspberry: Fields): Versions {
  return {
    release: text(raspberry.release),
    previous_release: text(raspberry.previous_release),
    firmware: text(raspberry.firmware),
    firmware_crc: number(raspberry.firmware_crc) ?? undefined,
    detector_release: text(raspberry.detector_release),
    update_result: text(raspberry.update_result),
  };
}

function crc(value: number | undefined): string {
  return value === undefined ? "" : value.toString(16).padStart(8, "0");
}

function cell(row: HTMLTableRowElement, content: string | Node, className = "") {
  const td = row.insertCell();
  if (className) td.className = className;
  td.append(content);
  return td;
}

const Fb4Updates: Component = {
  name: "FB4 Updates",
  menuOrder: 50,
  factory: ({ element }) => {
    const panel = document.createElement("section");
    panel.className = "fb4-updates";
    panel.innerHTML = `
      <form class="fb4-updates__build">
        <label>Runner <input name="runner" placeholder="~/fb4-runner" spellcheck="false"
          aria-label="fb4-runner checkout"></label>
        <label>Firmware <input name="firmware" placeholder="empty: the runner's firmware/" spellcheck="false"
          aria-label="FootBot4_Firmware checkout to build, empty to keep the runner's firmware"></label>
        <label class="fb4-updates__message">Message <input name="message" placeholder="release: uncommitted changes"
          aria-label="Commit message for the uncommitted changes"></label>
        <button type="submit" value="build">Build release</button>
        <button type="submit" value="deploy">Deploy to ticked</button>
        <button type="submit" value="urgent" class="fb4-updates__urgent-button">Urgent deploy</button>
      </form>
      <form class="fb4-updates__rebuild">
        <span class="fb4-updates__firmware"></span>
        <label>Tag <select name="tag" aria-label="Release tag to make again"></select></label>
        <button type="submit">Rebuild</button>
      </form>
      <p class="fb4-updates__build-status"></p>
      <button type="button" class="fb4-updates__push" hidden></button>
      <details class="fb4-updates__build-log"><summary>Build output</summary><pre></pre></details>
      <form class="fb4-updates__controls">
        <label>Release <select name="release" aria-label="Release to install"></select></label>
        <button type="submit" disabled>Update selected</button>
      </form>
      <p class="fb4-updates__release"></p>
      <table class="fb4-updates__robots">
        <thead><tr>
          <th><input type="checkbox" name="all" aria-label="Select all robots"></th>
          <th>Robot</th><th>Release</th><th>Firmware</th><th>Detector</th><th>Previous</th><th>Update</th><th></th>
        </tr></thead>
        <tbody></tbody>
      </table>
      <p class="fb4-updates__empty">No FB4 telemetry yet. Robots appear here when their runner sends it.</p>
    `;
    element.append(panel);

    const buildForm = panel.querySelector<HTMLFormElement>(".fb4-updates__build")!;
    const runnerInput = buildForm.elements.namedItem("runner") as HTMLInputElement;
    const firmwareInput = buildForm.elements.namedItem("firmware") as HTMLInputElement;
    const messageInput = buildForm.elements.namedItem("message") as HTMLInputElement;
    const buildButton = buildForm.querySelector<HTMLButtonElement>("button[value=build]")!;
    const deployButton = buildForm.querySelector<HTMLButtonElement>("button[value=deploy]")!;
    const urgentButton = buildForm.querySelector<HTMLButtonElement>("button[value=urgent]")!;
    const rebuildForm = panel.querySelector<HTMLFormElement>(".fb4-updates__rebuild")!;
    const tagSelect = rebuildForm.elements.namedItem("tag") as HTMLSelectElement;
    const rebuildButton = rebuildForm.querySelector("button")!;
    const runnerFirmware = panel.querySelector<HTMLSpanElement>(".fb4-updates__firmware")!;
    const pushButton = panel.querySelector<HTMLButtonElement>(".fb4-updates__push")!;
    const buildStatus = panel.querySelector<HTMLParagraphElement>(".fb4-updates__build-status")!;
    const buildLog = panel.querySelector<HTMLDetailsElement>(".fb4-updates__build-log")!;
    const buildPre = buildLog.querySelector("pre")!;
    const form = panel.querySelector<HTMLFormElement>(".fb4-updates__controls")!;
    const releaseSelect = form.elements.namedItem("release") as HTMLSelectElement;
    const updateButton = form.querySelector("button")!;
    const releaseInfo = panel.querySelector<HTMLParagraphElement>(".fb4-updates__release")!;
    const all = panel.querySelector<HTMLInputElement>("input[name=all]")!;
    const tbody = panel.querySelector("tbody")!;
    const empty = panel.querySelector<HTMLParagraphElement>(".fb4-updates__empty")!;

    const robots = new Map<number, Robot>();
    const checked = new Set<number>();
    let jobs: Record<string, Job> = {};
    let releases: ReleaseInfo[] = [];
    let selected: string | null = null;
    let build: Build = {};
    let buildRequested = false; // until fb4_update reports the build running: no second click
    let edited = false; // the runner's path typed here is kept over the one fb4_update remembers
    let firmwareEdited = false; // the same for the firmware's checkout
    let shownFailure: number | undefined; // the failed build whose output was opened
    let renderTimer: number | undefined;

    function scheduleRender() {
      renderTimer ??= window.setTimeout(render, 100);
    }

    function listed(now: number): number[] {
      const ids = new Set<number>();
      for (const [id, robot] of robots) if (now - robot.lastSeen < SEEN_TIMEOUT_MS) ids.add(id);
      const nowS = Date.now() / 1000;
      for (const [id, job] of Object.entries(jobs)) {
        const recent = job.time !== undefined && nowS - job.time < RESULT_SHOWN_S;
        if (!job.done || recent || checked.has(Number(id))) ids.add(Number(id));
      }
      return [...ids].filter((id) => id >= 0 && id < ROBOT_COUNT).sort((a, b) => a - b);
    }

    function robotsTicked(): number[] {
      return [...checked].sort((a, b) => a - b);
    }

    function robotNames(ids: number[]): string {
      return ids.map((id) => `fb4-${String(id).padStart(2, "0")}`).join(", ");
    }

    function command(action: string, ids: number[]) {
      sendMessage("send_signal", { fb4_update: { action, robots: ids } });
    }

    function jobText(job: Job | undefined, versions: Versions): { text: string; state: string } {
      if (job && !job.done) return { text: `${job.cmd} · ${job.stage}: ${job.msg ?? ""}`, state: "running" };
      if (job?.result) return { text: job.result, state: job.ok ? "ok" : "failed" };
      if (versions.update_result) {
        const ok = versions.update_result.startsWith("ok") || versions.update_result.startsWith("installed");
        return { text: versions.update_result, state: ok ? "" : "failed" };
      }
      return { text: "", state: "" };
    }

    function renderBuild() {
      if (!edited && document.activeElement !== runnerInput) runnerInput.value = build.runner ?? "";
      if (!firmwareEdited && document.activeElement !== firmwareInput) firmwareInput.value = build.firmware_dir ?? "";
      const running = Boolean(build.running) || buildRequested;
      const ticked = robotsTicked();
      buildButton.disabled = running;
      buildButton.textContent = build.running === "build" ? "Building…" : "Build release";
      buildButton.title = "Commit what isn't committed (Message), build the firmware (if its checkout is typed), "
        + "tag fb4-r<N>-<YYMMDD>, push if it can and serve the release; robots aren't touched";
      deployButton.disabled = running || ticked.length === 0;
      deployButton.textContent = build.running === "deploy" ? "Deploying…" : "Deploy to ticked";
      deployButton.title = ticked.length === 0 ? "Tick the robots to install it on"
        : `As Build release, then install it on ${robotNames(ticked)}`;
      urgentButton.disabled = running || ticked.length === 0;
      urgentButton.textContent = build.running === "urgent deploy" ? "Deploying…" : "Urgent deploy";
      urgentButton.title = ticked.length === 0 ? "Tick the robots to install it on"
        : `The working trees as they are on ${robotNames(ticked)}: no check, commit or push`;
      const tags = build.tags ?? [];
      if ([...tagSelect.options].map((o) => o.value).join("\n") !== tags.join("\n")) {
        const keep = tagSelect.value;
        tagSelect.replaceChildren(...tags.map((tag) => new Option(tag, tag)));
        if (tags.includes(keep)) tagSelect.value = keep;
      }
      rebuildButton.disabled = running || tags.length === 0;
      rebuildButton.textContent = build.running?.startsWith("rebuild") ? "Rebuilding…" : "Rebuild";
      rebuildButton.title = "Make this tag's release again (a release made on another computer): no firmware build";
      runnerFirmware.textContent = build.firmware ? `Runner's firmware: ${build.firmware}` : "";
      pushButton.hidden = !build.unpushed;
      pushButton.disabled = running;
      pushButton.textContent = build.running?.startsWith("push") ? "Pushing…" : `Push ${build.unpushed ?? ""}`;

      const log = build.log ?? [];
      buildLog.hidden = log.length === 0;
      if (build.running) {
        buildStatus.textContent = `${build.running}: ${log[log.length - 1] ?? ""}`;
        buildStatus.className = "fb4-updates__build-status fb4-updates__job--running";
      } else if (build.result) {
        buildStatus.textContent = build.result;
        const state = !build.ok ? "failed" : build.unpushed ? "warn" : "ok";
        buildStatus.className = `fb4-updates__build-status fb4-updates__job--${state}`;
        if (!build.ok && build.time !== shownFailure) {
          shownFailure = build.time;
          buildLog.open = true; // the compiler's errors
        }
      } else {
        buildStatus.textContent = "";
      }
      const joined = log.join("\n");
      if (buildPre.textContent !== joined) {
        const atEnd = buildPre.scrollTop + buildPre.clientHeight >= buildPre.scrollHeight - 4;
        buildPre.textContent = joined;
        if (atEnd) buildPre.scrollTop = buildPre.scrollHeight;
      }
    }

    function render() {
      window.clearTimeout(renderTimer);
      renderTimer = undefined;
      const now = performance.now();
      renderBuild();

      // "" while fb4_update serves nothing: else the select would show its first release as if it were served
      const options = ["", ...releases.map((r) => r.name)];
      if ([...releaseSelect.options].map((o) => o.value).join("\n") !== options.join("\n")) {
        releaseSelect.replaceChildren(...options.map((name) =>
          new Option(name ? (isUrgent(name) ? `${name} (URGENT)` : name) : "Select a release…", name)));
        releaseSelect.options[0].disabled = true;
      }
      if (document.activeElement !== releaseSelect) releaseSelect.value = selected ?? "";
      const info = releases.find((r) => r.name === selected);
      const urgentServed = info !== undefined && (info.urgent === true || isUrgent(info.name));
      releaseInfo.classList.toggle("fb4-updates__urgent", urgentServed);
      releaseInfo.textContent = info
        ? `Serving ${info.name}: ${info.files ?? "?"} files, firmware ${info.firmware ?? "?"} (${crc(info.firmware_crc)})`
          + (info.commit ? `, commit ${info.commit.slice(0, 7)}` : info.created ? `, made ${info.created}` : "")
          + (urgentServed ? " — URGENT: the working trees of this computer, not committed or pushed"
            : info.name.startsWith("test-") ? " — a test release of this computer" : "")
        : releases.length
          ? "fb4_update serves no release: select one"
          : "No release in fb4_releases/: build one above";

      const ids = listed(now);
      for (const id of [...checked]) if (!ids.includes(id)) checked.delete(id);
      empty.hidden = ids.length > 0;
      all.checked = ids.length > 0 && ids.every((id) => checked.has(id));
      updateButton.disabled = checked.size === 0 || selected === null;
      updateButton.title = selected === null ? "No release is served: select one"
        : checked.size === 0 ? "Tick the robots to update" : `Install ${selected} on the ticked robots`;

      tbody.replaceChildren();
      for (const id of ids) {
        const robot = robots.get(id);
        const versions = robot?.versions ?? {};
        const job = jobs[String(id)];
        const running = job !== undefined && !job.done;
        const row = tbody.insertRow();
        row.classList.toggle("fb4-updates__stale", !robot || now - robot.lastSeen >= SEEN_TIMEOUT_MS);
        row.classList.toggle("fb4-updates__outdated", selected !== null && versions.release !== selected);

        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = checked.has(id);
        box.setAttribute("aria-label", `Select robot ${id}`);
        box.addEventListener("change", () => {
          if (box.checked) checked.add(id);
          else checked.delete(id);
          render(); // now: the Update button is enabled for the very next click
        });
        cell(row, box);
        cell(row, `fb4-${String(id).padStart(2, "0")}`);
        cell(row, versions.release ?? "not on the releases",
          `fb4-updates__name${isUrgent(versions.release) ? " fb4-updates__urgent" : ""}`);
        const firmware = versions.firmware ? `${versions.firmware} (${crc(versions.firmware_crc)})` : "";
        cell(row, firmware, "fb4-updates__name");
        const detector = versions.detector_release && versions.detector_release !== versions.release
          ? versions.detector_release : (versions.detector_release ? "same" : "");
        cell(row, detector, "fb4-updates__name");
        cell(row, versions.previous_release ?? "",
          `fb4-updates__name${isUrgent(versions.previous_release) ? " fb4-updates__urgent" : ""}`);
        const state = jobText(job, versions);
        cell(row, state.text, `fb4-updates__job ${state.state ? `fb4-updates__job--${state.state}` : ""}`);

        const rollback = document.createElement("button");
        rollback.type = "button";
        rollback.textContent = "Roll back";
        rollback.disabled = running || !versions.previous_release;
        rollback.title = versions.previous_release ? `Back to ${versions.previous_release}` : "No previous release";
        rollback.addEventListener("click", () => {
          if (window.confirm(`Roll fb4-${String(id).padStart(2, "0")} back to ${versions.previous_release}?`)) {
            command("rollback", [id]);
          }
        });
        cell(row, rollback);
      }
    }

    function handleTelemetry(raw: unknown) {
      const now = performance.now();
      for (const telemetry of readRobotTelemetry(raw)) {
        const robot = robots.get(telemetry.id) ?? { versions: {}, lastSeen: now };
        robot.lastSeen = now;
        // raspberry_status comes in about one packet a second: keep the versions between them
        if (Object.keys(telemetry.raspberry).length > 0) robot.versions = readVersions(telemetry.raspberry);
        robots.set(telemetry.id, robot);
      }
      scheduleRender();
    }

    function handleUpdates(raw: unknown) {
      const data = fields(raw);
      releases = Array.isArray(data.releases) ? data.releases.map(fields).filter((r) => text(r.name)) as unknown as ReleaseInfo[] : [];
      selected = text(data.selected) ?? null;
      jobs = fields(data.jobs) as Record<string, Job>;
      const nextBuild = fields(data.build) as Build;
      if (nextBuild.running || nextBuild.time !== build.time) buildRequested = false;
      build = nextBuild;
      scheduleRender();
    }

    runnerInput.addEventListener("input", () => { edited = true; });
    firmwareInput.addEventListener("input", () => { firmwareEdited = true; });

    function buildCommand(action: string, extra: Record<string, unknown>): boolean {
      const runner = runnerInput.value.trim();
      if (!runner) {
        buildStatus.textContent = "Type the checkout of fb4-runner";
        buildStatus.className = "fb4-updates__build-status fb4-updates__job--failed";
        return false;
      }
      buildRequested = true;
      edited = false;
      firmwareEdited = false;
      sendMessage("send_signal", { fb4_update: { action, runner, ...extra } });
      render();
      return true;
    }

    buildForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const which = (event.submitter as HTMLButtonElement | null)?.value ?? "build";
      const firmware = firmwareInput.value.trim();
      const message = messageInput.value.trim();
      const robots = robotsTicked();
      if (which === "urgent") {
        const sure = window.confirm(`URGENT deploy to ${robotNames(robots)}: the working trees of this computer as they`
          + ` are${firmware ? `, the firmware of ${firmware} built as it is` : ""}. No check of branches or of the`
          + " firmware's branch, nothing committed, tagged or pushed: the release is on this computer only. Go?");
        if (sure) buildCommand("deploy", { firmware, urgent: true, robots });
        return;
      }
      const what = `commit what isn't committed${message ? ` ("${message}")` : ""}, `
        + `${firmware ? `build the firmware in ${firmware}, ` : ""}tag fb4-r<N>-<date>, push if it can`;
      if (which === "deploy") {
        if (window.confirm(`Deploy: ${what}, then install on ${robotNames(robots)}? Their runner stops for the update.`)) {
          buildCommand("deploy", { firmware, message, robots });
        }
      } else if (window.confirm(`Make a release: ${what}?`)) {
        buildCommand("build", { firmware, message });
      }
    });
    rebuildForm.addEventListener("submit", (event) => {
      event.preventDefault();
      if (tagSelect.value) buildCommand("rebuild", { tag: tagSelect.value });
    });
    pushButton.addEventListener("click", () => {
      if (build.unpushed) buildCommand("push", { tag: build.unpushed });
    });
    releaseSelect.addEventListener("change", () => {
      sendMessage("send_signal", { fb4_update: { action: "select", release: releaseSelect.value } });
    });
    all.addEventListener("change", () => {
      const ids = listed(performance.now());
      if (all.checked) ids.forEach((id) => checked.add(id));
      else checked.clear();
      render();
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const ids = robotsTicked();
      const names = robotNames(ids);
      const urgentNote = isUrgent(selected ?? undefined) ? " It is an URGENT release (not in git)." : "";
      if (ids.length && window.confirm(`Install ${selected} on ${names}?${urgentNote} Their runner stops for the update.`)) {
        command("update", ids);
      }
    });

    const stopWatchingRobotStatus = watchRobotStatus(handleTelemetry);
    bus.on("fb4_update", handleUpdates);
    sendMessage("send_signal", { fb4_update: { action: "list" } });
    const tick = window.setInterval(scheduleRender, 1_000);
    render();

    return () => {
      stopWatchingRobotStatus();
      bus.off("fb4_update", handleUpdates);
      window.clearInterval(tick);
      window.clearTimeout(renderTimer);
    };
  },
};

export default Fb4Updates;
