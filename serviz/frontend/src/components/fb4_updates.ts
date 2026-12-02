import type Component from "../loadComponents";
import { bus, sendMessage } from "../socketManager";
import "./fb4_updates.css";

// The FB4 robots' versions (raspberry_status from their runner, about once a second) and their updates through
// PAcmaCS fb4_update (fb4_update/main.py): it serves the selected release of fb4_releases/ and drives the robots'
// fb4-updater. The versions are the fields 11..16 of RaspberryStatus. Build makes a release there: the firmware is
// built with PlatformIO in its checkout, then the release of the runner's checkout with it (make_release.py).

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
  firmware?: string;
  running?: boolean;
  ok?: boolean;
  result?: string;
  time?: number;
  log?: string[];
}

interface ReleaseInfo {
  name: string;
  created?: string;
  files?: number;
  firmware?: string;
  firmware_crc?: number;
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
        <label>Firmware <input name="firmware" placeholder="~/FootBot4_Firmware" spellcheck="false"
          aria-label="FootBot4_Firmware checkout"></label>
        <button type="submit">Build release</button>
      </form>
      <p class="fb4-updates__build-status"></p>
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
    const buildButton = buildForm.querySelector("button")!;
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
    let edited = false; // the paths typed here are kept over the ones fb4_update remembers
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
      if (!edited) {
        if (document.activeElement !== runnerInput) runnerInput.value = build.runner ?? "";
        if (document.activeElement !== firmwareInput) firmwareInput.value = build.firmware ?? "";
      }
      const running = build.running === true || buildRequested;
      buildButton.disabled = running;
      buildButton.textContent = running ? "Building…" : "Build release";
      const log = build.log ?? [];
      buildLog.hidden = log.length === 0;
      if (build.running) {
        buildStatus.textContent = `Building: ${log[log.length - 1] ?? ""}`;
        buildStatus.className = "fb4-updates__build-status fb4-updates__job--running";
      } else if (build.result) {
        buildStatus.textContent = build.result;
        buildStatus.className = `fb4-updates__build-status fb4-updates__job--${build.ok ? "ok" : "failed"}`;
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
        releaseSelect.replaceChildren(...options.map((name) => new Option(name || "Select a release…", name)));
        releaseSelect.options[0].disabled = true;
      }
      if (document.activeElement !== releaseSelect) releaseSelect.value = selected ?? "";
      const info = releases.find((r) => r.name === selected);
      releaseInfo.textContent = info
        ? `Serving ${info.name}: ${info.files ?? "?"} files, firmware ${info.firmware ?? "?"} (${crc(info.firmware_crc)})`
          + (info.created ? `, made ${info.created}` : "")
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
        cell(row, versions.release ?? "not on the releases", "fb4-updates__name");
        const firmware = versions.firmware ? `${versions.firmware} (${crc(versions.firmware_crc)})` : "";
        cell(row, firmware, "fb4-updates__name");
        const detector = versions.detector_release && versions.detector_release !== versions.release
          ? versions.detector_release : (versions.detector_release ? "same" : "");
        cell(row, detector, "fb4-updates__name");
        cell(row, versions.previous_release ?? "", "fb4-updates__name");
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

    for (const input of [runnerInput, firmwareInput]) input.addEventListener("input", () => { edited = true; });
    buildForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const runner = runnerInput.value.trim();
      const firmware = firmwareInput.value.trim();
      if (!runner || !firmware) {
        buildStatus.textContent = "Type the checkouts of fb4-runner and of the firmware";
        buildStatus.className = "fb4-updates__build-status fb4-updates__job--failed";
        return;
      }
      buildRequested = true;
      edited = false;
      sendMessage("send_signal", { fb4_update: { action: "build", runner, firmware } });
      render();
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
      const ids = [...checked].sort((a, b) => a - b);
      const names = ids.map((id) => `fb4-${String(id).padStart(2, "0")}`).join(", ");
      if (ids.length && window.confirm(`Install ${selected} on ${names}? Their runner stops for the update.`)) {
        command("update", ids);
      }
    });

    bus.on("update_robot_status", handleTelemetry);
    bus.on("fb4_update", handleUpdates);
    sendMessage("send_signal", { fb4_update: { action: "list" } });
    const tick = window.setInterval(scheduleRender, 1_000);
    render();

    return () => {
      bus.off("update_robot_status", handleTelemetry);
      bus.off("fb4_update", handleUpdates);
      window.clearInterval(tick);
      window.clearTimeout(renderTimer);
    };
  },
};

export default Fb4Updates;
