import type Component from "../loadComponents";
import { socket } from "../socketManager";
import { CHART_SAMPLE_INTERVAL_MS, DiagnosticsChart } from "./robot_diagnostics/chart";
import { networkRates, readNetworkSnapshot, type NetworkSnapshot } from "./robot_diagnostics/network";
import { batteryPercent, fields, number, ROBOT_COUNT, robotId, type Fields, type Team } from "./robot_diagnostics/telemetry";
import "./robot_diagnostics.css";

const SECTIONS = ["load", "temperature", "network", "status", "ball"] as const;
type Section = typeof SECTIONS[number];
const POLL_TIMEOUT_MS = 2_500;
const LIVE_POLL_INTERVAL_MS = 100;

const NETWORK_SERIES = {
  bytes: [
    { key: "rx_bytes", label: "Received", color: "#72b7ff" },
    { key: "tx_bytes", label: "Sent", color: "#f4bd6a" },
  ],
  packets: [
    { key: "rx_packets", label: "Received", color: "#72b7ff" },
    { key: "tx_packets", label: "Sent", color: "#f4bd6a" },
  ],
};
const LOAD_SERIES = [
  { key: "cpu_percent", label: "CPU", color: "#72b7ff" },
  { key: "hailo_percent", label: "Hailo NPU", color: "#f4bd6a" },
  { key: "memory_percent", label: "RAM", color: "#7addba" },
];
const TEMPERATURE_SERIES = [
  { key: "rpi_temp", label: "Raspberry Pi", color: "#72b7ff" },
  { key: "hat_temp", label: "Hailo HAT", color: "#f4bd6a" },
  ...["#61ddb6", "#95c97b", "#b2e976", "#5db69e"].map((color, i) => ({
    key: `pcb${i}`, label: `Drive ${i + 1} PCB`, color,
  })),
  ...["#f38e8d", "#d794e9", "#bdb0ff", "#ec78b0"].map((color, i) => ({
    key: `motor${i}`, label: `Drive ${i + 1} motor`, color,
  })),
];

const statusLabels: Record<string, string> = {
  robot_id: "Robot ID",
  vision: "Vision",
  feedback: "Feedback",
  last_feedback_s: "Last feedback (s)",
  ball_in: "Front ball sensor",
  ball_deep: "Deep ball sensor",
  kicker_voltage: "Kicker voltage (V)",
  ball_position: "Ball position (m)",
  power_voltage: "Battery (V)",
  battery_percent: "Battery (%)",
  detect_fps: "Detection (FPS)",
  detect_delay: "Detection delay",
  rpi_temp: "Raspberry Pi (°C)",
  hat_temp: "Hailo HAT (°C)",
  cpu_percent: "CPU (%)",
  memory_percent: "RAM (%)",
  hailo_percent: "Hailo NPU (%)",
  memory_used_mib: "RAM used (MiB)",
  memory_total_mib: "RAM total (MiB)",
  drives: "Drives",
  pcb_temp: "PCB (°C)",
  motor_temp: "Motor (°C)",
  supply_voltage: "Supply voltage (V)",
  drive_pcb_temp: "Drive boards 1–4 (°C)",
  drive_motor_temp: "Drive motors 1–4 (°C)",
  coefficients_crc: "Controller coefficients CRC",
};

function display(value: unknown): string {
  if (value == null) return "—";
  if (typeof value === "boolean") return value ? "On" : "Off";
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(display).join(" / ");
  const numeric = number(value);
  if (numeric === null) return "—";
  return Number.isInteger(numeric) ? String(numeric) : numeric.toFixed(3);
}

function readingRows(values: Fields, labels: Record<string, string>): [string, unknown][] {
  return Object.entries(values).flatMap(([key, value]) => {
    const label = labels[key] ?? key.replaceAll("_", " ");
    if (key === "drives" && Array.isArray(value)) {
      return value.flatMap((drive, i) => readingRows(fields(drive), labels)
        .map(([name, reading]): [string, unknown] => [`Drive ${i + 1} · ${name}`, reading]));
    }
    if (Object.keys(fields(value)).length) {
      return readingRows(fields(value), labels)
        .map(([name, reading]): [string, unknown] => [`${label} · ${name}`, reading]);
    }
    return [[label, value]];
  });
}

function updateReadings(list: HTMLDListElement, values: Fields, labels: Record<string, string>) {
  const fragment = document.createDocumentFragment();
  for (const [label, value] of readingRows(values, labels)) {
    const term = document.createElement("dt");
    const reading = document.createElement("dd");
    term.textContent = label;
    reading.textContent = display(value);
    fragment.append(term, reading);
  }
  list.replaceChildren(fragment);
}

function robotName(id: number): string {
  return `FB4-${String(id).padStart(2, "0")}`;
}

function initialTeam(): Team {
  try {
    return localStorage.getItem("robotStatusTeamColor") === "yellow" ? "yellow" : "blue";
  } catch {
    return "blue";
  }
}

const RobotDiagnostics: Component = {
  name: "FB4 Diagnostics",
  factory: ({ element }) => {
    const panel = document.createElement("section");
    panel.className = "fb4-diagnostics";
    panel.innerHTML = `
      <div class="fb4-diagnostics__controls">
        <label>Robot <select name="robot" aria-label="Robot"></select></label>
        <label>Team <select name="team" aria-label="Team"><option value="blue">Blue</option><option value="yellow">Yellow</option></select></label>
      </div>
      <div class="fb4-diagnostics__controls fb4-diagnostics__sections">
        <label><input name="load" type="checkbox" checked disabled> Utilization</label>
        <label><input name="temperature" type="checkbox" checked disabled> Temperatures</label>
        <label><input name="network" type="checkbox" checked disabled> Network</label>
        <label><input name="status" type="checkbox" checked disabled> Robot status</label>
        <label><input name="ball" type="checkbox" checked disabled> Ball detection</label>
        <label><input name="camera" type="checkbox" disabled> Camera</label>
      </div>
      <div class="fb4-diagnostics__graphs" hidden>
        <section data-section="load" hidden>
          <h3>Utilization</h3>
          <ul aria-label="Current utilization"></ul>
          <canvas role="img" aria-label="CPU, Hailo NPU, and RAM utilization history"></canvas>
        </section>
        <section data-section="temperature" hidden>
          <h3>Temperatures</h3>
          <ul aria-label="Current temperatures"></ul>
          <canvas role="img" aria-label="Raspberry Pi, Hailo HAT, and drive temperature history"></canvas>
        </section>
        <section data-section="network" hidden>
          <div class="fb4-diagnostics__chart-heading">
            <h3>Network activity</h3>
            <select name="network-mode" aria-label="Network activity unit">
              <option value="bytes">Bytes/s</option>
              <option value="packets">Packets/s</option>
            </select>
          </div>
          <p class="fb4-diagnostics__network-status" data-network-status role="status" hidden></p>
          <ul aria-label="Current network activity"></ul>
          <canvas role="img" aria-label="Received and sent network traffic history"></canvas>
        </section>
      </div>
      <p class="fb4-diagnostics__status" data-camera-status role="status" hidden></p>
      <img class="fb4-diagnostics__preview" alt="Robot camera with ball detection" hidden>
      <div class="fb4-diagnostics__readings" hidden>
        <section data-section="status" hidden><h3>Robot status</h3><dl data-readings="status"></dl></section>
        <section data-section="ball" hidden><h3>Ball detection</h3><dl data-readings="ball"></dl></section>
      </div>
    `;
    element.append(panel);

    const robot = panel.querySelector<HTMLSelectElement>('select[name="robot"]')!;
    const team = panel.querySelector<HTMLSelectElement>('select[name="team"]')!;
    const camera = panel.querySelector<HTMLInputElement>('input[name="camera"]')!;
    const cameraStatus = panel.querySelector<HTMLParagraphElement>("[data-camera-status]")!;
    const preview = panel.querySelector("img")!;
    const graphs = panel.querySelector<HTMLDivElement>(".fb4-diagnostics__graphs")!;
    const readings = panel.querySelector<HTMLDivElement>(".fb4-diagnostics__readings")!;
    const slow = panel.querySelector<HTMLDListElement>("[data-readings=status]")!;
    const ball = panel.querySelector<HTMLDListElement>("[data-readings=ball]")!;
    const networkMode = panel.querySelector<HTMLSelectElement>('select[name="network-mode"]')!;
    const networkStatus = panel.querySelector<HTMLParagraphElement>("[data-network-status]")!;
    const cards = new Map(SECTIONS.map(section => [
      section, panel.querySelector<HTMLElement>('[data-section="' + section + '"]')!,
    ]));
    const switches = new Map(SECTIONS.map(section => [
      section, panel.querySelector<HTMLInputElement>('input[name="' + section + '"]')!,
    ]));
    const load = new DiagnosticsChart(cards.get("load")!, LOAD_SERIES, "%");
    const temperatures = new DiagnosticsChart(cards.get("temperature")!, TEMPERATURE_SERIES, "°C");
    const network = new DiagnosticsChart(cards.get("network")!, NETWORK_SERIES.bytes, "B/s");
    const charts = { load, temperature: temperatures, network };

    let previousNetwork: NetworkSnapshot | null = null;
    const slowSamples = new Map<string, string>();
    const pollTimers = new Set<number>();
    let generation = 0;
    let currentPlan = "";
    let suspended = false;
    let videoRobot: number | undefined;
    team.value = initialTeam();
    robot.append(new Option("Select robot…", ""));
    for (let id = 0; id < ROBOT_COUNT; id++) robot.append(new Option(robotName(id), String(id)));

    function selectedId() {
      return robot.value === "" ? undefined : robotId(Number(robot.value));
    }

    function showNetworkStatus(message: string) {
      networkStatus.textContent = message;
      networkStatus.hidden = message === "";
    }

    function renderStatus(id: number, status: Fields) {
      const raspberry = { ...fields(status.raspberry) };
      const voltage = number(raspberry.battery_voltage) ?? number(raspberry.power_voltage);
      delete raspberry.battery_voltage;
      updateReadings(slow, {
        robot_id: id,
        vision: status.vision === true,
        feedback: status.feedback === true,
        last_feedback_s: number(status.last_feedback_s),
        ...fields(status.strategy),
        ...raspberry,
        power_voltage: voltage,
        battery_percent: batteryPercent(voltage),
      }, statusLabels);
    }

    function renderBall(ballData: Fields) {
      const position = fields(ballData.ball_position);
      updateReadings(ball, {
        ball_position: { x: number(position.x), y: number(position.y) },
      }, statusLabels);
    }

    function renderSlowSample(section: "load" | "temperature", sample: Fields, now: number) {
      if (typeof sample.sample_id !== "string" || slowSamples.get(section) === sample.sample_id) return;
      slowSamples.set(section, sample.sample_id);
      const values = fields(sample.values);
      if (section === "load") {
        load.add(now, Object.fromEntries(LOAD_SERIES.map(({ key }) => [key, number(values[key])])));
        return;
      }
      const temps: Record<string, number | null> = {
        rpi_temp: number(values.rpi_temp),
        hat_temp: number(values.hat_temp),
      };
      const drives = Array.isArray(values.drives) ? values.drives : [];
      for (let i = 0; i < 4; i++) {
        const drive = fields(drives[i]);
        temps["pcb" + i] = number(drive.pcb_temp);
        temps["motor" + i] = number(drive.motor_temp);
      }
      temperatures.add(now, temps);
    }

    function renderNetwork(raw: unknown, now: number) {
      const snapshot = readNetworkSnapshot(raw);
      const rates = snapshot ? networkRates(previousNetwork, snapshot) : null;
      if (rates) network.add(now, rates);
      else if (previousNetwork) network.add(now, {});
      previousNetwork = snapshot;
      showNetworkStatus(!snapshot ? "Network telemetry unavailable." : rates ? "" : "Waiting for a second sample…");
    }

    async function poll(id: number, chosen: Section[], selectedTeam: Team, version: number, interval: number) {
      const start = performance.now();
      let data: Fields = {};
      try {
        data = fields(await socket.timeout(POLL_TIMEOUT_MS).emitWithAck("poll_robot_diagnostics", {
          robot_id: id, sections: chosen, team: selectedTeam,
        }));
      } catch {
        // The socket may disappear between the visibility check and the request.
      }
      if (version !== generation) return;
      const now = performance.now();
      if (data.robot_id !== id) data = {};
      for (const section of chosen) {
        if (section === "status") renderStatus(id, fields(data.status));
        else if (section === "ball") renderBall(fields(data.ball));
        else if (section === "network") renderNetwork(data.network, now);
        else renderSlowSample(section, fields(data[section]), now);
      }
      const timer = window.setTimeout(() => {
        pollTimers.delete(timer);
        void poll(id, chosen, selectedTeam, version, interval);
      }, Math.max(0, interval - (now - start)));
      pollTimers.add(timer);
    }

    function stopVideo() {
      videoRobot = undefined;
      preview.hidden = true;
      preview.removeAttribute("src");
      cameraStatus.hidden = true;
    }

    function syncVideo(id: number | undefined) {
      if (id === undefined) {
        if (videoRobot !== undefined) stopVideo();
        return;
      }
      if (videoRobot === id) return;
      stopVideo();
      videoRobot = id;
      cameraStatus.textContent = "Connecting to camera…";
      cameraStatus.hidden = false;
      preview.src = new URL("/api/robots/" + id + "/camera", socket.io.uri).href;
    }

    function sync() {
      const id = selectedId();
      const shown = !suspended && !document.hidden && panel.getClientRects().length > 0;
      const chosen = SECTIONS.filter(section => switches.get(section)!.checked);
      for (const [section, checkbox] of switches) {
        checkbox.disabled = id === undefined;
        cards.get(section)!.hidden = id === undefined || !checkbox.checked;
      }
      graphs.hidden = id === undefined || !chosen.some(section => section in charts);
      readings.hidden = id === undefined || !chosen.some(section => section === "status" || section === "ball");
      camera.disabled = id === undefined;
      if (!shown) cameraStatus.hidden = true;
      syncVideo(shown && camera.checked ? id : undefined);

      const selectedTeam = team.value as Team;
      const plan = id !== undefined && shown && socket.connected && chosen.length
        ? JSON.stringify([id, chosen, chosen.includes("status") ? selectedTeam : ""])
        : "";
      if (plan === currentPlan) return;
      currentPlan = plan;
      const version = ++generation;
      for (const timer of pollTimers) window.clearTimeout(timer);
      pollTimers.clear();
      if (!plan || !chosen.includes("network")) previousNetwork = null;
      if (id === undefined || !plan) return;
      const chartSections = chosen.filter(section => section in charts);
      const liveSections = chosen.filter(section => section === "status" || section === "ball");
      if (chartSections.length) void poll(id, chartSections, selectedTeam, version, CHART_SAMPLE_INTERVAL_MS);
      if (liveSections.length) void poll(id, liveSections, selectedTeam, version, LIVE_POLL_INTERVAL_MS);
    }

    robot.addEventListener("change", () => {
      camera.checked = false;
      stopVideo();
      previousNetwork = null;
      slowSamples.clear();
      for (const chart of Object.values(charts)) chart.clear();
      slow.replaceChildren();
      ball.replaceChildren();
      showNetworkStatus("");
      sync();
    });
    team.addEventListener("change", sync);
    for (const checkbox of switches.values()) checkbox.addEventListener("change", sync);
    networkMode.addEventListener("change", () => {
      const packets = networkMode.value === "packets";
      network.setMetric(packets ? NETWORK_SERIES.packets : NETWORK_SERIES.bytes, packets ? "pkt/s" : "B/s");
    });
    camera.addEventListener("change", () => {
      if (!camera.checked) stopVideo();
      sync();
    });
    preview.addEventListener("load", () => {
      if (videoRobot !== undefined) {
        preview.hidden = false;
        cameraStatus.hidden = true;
      }
    });
    preview.addEventListener("error", () => {
      if (videoRobot !== undefined) {
        stopVideo();
        camera.checked = false;
        cameraStatus.textContent = "Camera stream unavailable.";
        cameraStatus.hidden = false;
      }
    });

    const tick = window.setInterval(() => {
      const now = performance.now();
      for (const [section, chart] of Object.entries(charts)) {
        if (!graphs.hidden && !cards.get(section as Section)!.hidden &&
            !document.hidden && panel.getClientRects().length) chart.refresh(now);
      }
    }, CHART_SAMPLE_INTERVAL_MS);
    const visibility = new ResizeObserver(sync);
    visibility.observe(panel);
    document.addEventListener("visibilitychange", sync);
    socket.on("connect", sync);
    socket.on("disconnect", sync);
    const pause = () => { suspended = true; sync(); };
    const resume = () => { suspended = false; sync(); };
    window.addEventListener("pagehide", pause);
    window.addEventListener("pageshow", resume);
    sync();

    return () => {
      pause();
      visibility.disconnect();
      document.removeEventListener("visibilitychange", sync);
      socket.off("connect", sync);
      socket.off("disconnect", sync);
      window.removeEventListener("pagehide", pause);
      window.removeEventListener("pageshow", resume);
      window.clearInterval(tick);
      for (const chart of Object.values(charts)) chart.destroy();
    };
  },
};

export default RobotDiagnostics;
