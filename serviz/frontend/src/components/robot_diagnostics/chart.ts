export const CHART_SAMPLE_INTERVAL_MS = 1_000;
const DEFAULT_WINDOW_MS = 60_000;
const MAX_SAMPLE_GAP_MS = 2.5 * CHART_SAMPLE_INTERVAL_MS;

export interface Series {
  key: string;
  label: string;
  color: string;
}

type ChartUnit = "%" | "°C" | "B/s" | "pkt/s";

function formatRate(value: number, unit: "B/s" | "pkt/s") {
  let scaled = value;
  let label: string = unit;
  if (unit === "B/s") {
    const units = ["B/s", "KiB/s", "MiB/s", "GiB/s", "TiB/s"];
    let i = 0;
    while (scaled >= 1024 && i < units.length - 1) {
      scaled /= 1024;
      i++;
    }
    label = units[i];
  }
  return `${Number(scaled.toPrecision(3))} ${label}`;
}

interface Sample {
  at: number;
  values: Record<string, number | null>;
}

export class DiagnosticsChart {
  private samples: Sample[] = [];
  private readonly canvas: HTMLCanvasElement;
  private readonly values = new Map<string, HTMLSpanElement>();
  private readonly legend: HTMLUListElement;
  private readonly resize: ResizeObserver;

  constructor(
    element: HTMLElement,
    private series: Series[],
    private unit: ChartUnit,
  ) {
    this.canvas = element.querySelector("canvas")!;
    this.legend = element.querySelector("ul")!;
    this.updateLegend();
    this.resize = new ResizeObserver(() => this.refresh());
    this.resize.observe(this.canvas);
  }

  setMetric(series: Series[], unit: ChartUnit) {
    this.series = series;
    this.unit = unit;
    this.updateLegend();
    this.refresh();
  }

  private updateLegend() {
    this.values.clear();
    this.legend.replaceChildren();
    for (const { key, label, color } of this.series) {
      const item = document.createElement("li");
      const swatch = document.createElement("span");
      swatch.className = "fb4-diagnostics__swatch";
      swatch.style.background = color;
      const value = document.createElement("span");
      value.className = "fb4-diagnostics__value";
      value.textContent = "—";
      const name = document.createElement("span");
      name.className = "fb4-diagnostics__legend-label";
      name.textContent = label;
      item.append(swatch, name, value);
      this.legend.append(item);
      this.values.set(key, value);
    }
  }

  add(at: number, values: Record<string, number | null>) {
    this.samples.push({ at, values });
    this.refresh(at);
  }

  // Samples use the monotonic performance.now() clock, also used to advance
  // the time axis when the robot is silent.
  refresh(now = performance.now()) {
    const cutoff = now - DEFAULT_WINDOW_MS;
    let expired = 0;
    while (expired < this.samples.length && this.samples[expired].at < cutoff) expired++;
    if (expired) this.samples.splice(0, expired);
    const latest = this.samples.at(-1)?.values;
    for (const [key, output] of this.values) {
      const value = latest?.[key];
      if (value == null) output.textContent = "—";
      else if (this.unit === "%" || this.unit === "°C") {
        output.textContent = `${value.toFixed(1)}${this.unit === "%" ? "%" : " °C"}`;
      } else {
        output.textContent = formatRate(value, this.unit);
      }
    }
    this.draw(now);
  }

  clear() {
    this.samples = [];
    this.refresh();
  }

  destroy() {
    this.resize.disconnect();
  }

  private draw(now: number) {
    const { canvas, samples, unit } = this;
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const ctx = canvas.getContext("2d");
    if (!ctx || !width || !height) return;

    const dpr = window.devicePixelRatio || 1;
    const pixelWidth = Math.max(1, Math.round(width * dpr));
    const pixelHeight = Math.max(1, Math.round(height * dpr));
    if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
    if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
    ctx.setTransform(pixelWidth / width, 0, 0, pixelHeight / height, 0, 0);
    ctx.clearRect(0, 0, width, height);
    if (width < 70 || height < 60) return;

    let min = unit === "°C" ? 20 : 0;
    let max = unit === "%" ? 100 : unit === "°C" ? 80 : 0;
    if (unit !== "%") {
      for (const sample of samples) {
        for (const { key } of this.series) {
          const value = sample.values[key];
          if (value == null) continue;
          if (unit === "°C") {
            min = Math.min(min, Math.floor(value / 10) * 10);
            max = Math.max(max, Math.ceil(value / 10) * 10);
          } else {
            max = Math.max(max, value);
          }
        }
      }
    }
    if (max === 0) max = 1;
    const formatY = (value: number) => unit === "%" || unit === "°C"
      ? `${Math.round(value)}${unit === "%" ? "%" : "°"}` : formatRate(value, unit);
    const fontSize = width < 220 ? 10 : 11;
    ctx.font = `${fontSize}px system-ui, sans-serif`;
    const yTicks = height < 100 ? 2 : 4;
    const tickValues = Array.from({ length: yTicks + 1 }, (_, i) => min + (max - min) * i / yTicks);
    const left = Math.ceil(Math.max(...tickValues.map(value => ctx.measureText(formatY(value)).width))) + 8;
    const right = width - 7;
    const top = fontSize;
    const bottom = height - fontSize - 12;
    if (right <= left || bottom <= top) return;
    const y = (value: number) => bottom - (value - min) / (max - min) * (bottom - top);
    const x = (at: number) => right - (now - at) / DEFAULT_WINDOW_MS * (right - left);
    const ago = (duration: number) => `−${Math.round(duration / 1_000)} s`;
    ctx.fillStyle = "#a5b1c0";
    ctx.strokeStyle = "#344152";
    ctx.textBaseline = "middle";
    ctx.textAlign = "right";
    ctx.beginPath();
    for (const value of tickValues) {
      const row = y(value);
      ctx.moveTo(left, row);
      ctx.lineTo(right, row);
      ctx.fillText(formatY(value), left - 5, row);
    }
    ctx.stroke();

    const startLabel = ago(DEFAULT_WINDOW_MS);
    const middleLabel = ago(DEFAULT_WINDOW_MS / 2);
    const endLabel = "Now";
    const startWidth = ctx.measureText(startLabel).width;
    const middleWidth = ctx.measureText(middleLabel).width;
    const endWidth = ctx.measureText(endLabel).width;
    const plotWidth = right - left;
    if (plotWidth >= startWidth + endWidth + 8) {
      ctx.textAlign = "left";
      ctx.fillText(startLabel, left, bottom + 12);
      if (plotWidth / 2 >= Math.max(startWidth, endWidth) + middleWidth / 2 + 5) {
        ctx.textAlign = "center";
        ctx.fillText(middleLabel, (left + right) / 2, bottom + 12);
      }
    }
    ctx.textAlign = "right";
    ctx.fillText(endLabel, right, bottom + 12);

    ctx.save();
    ctx.beginPath();
    ctx.rect(left - 2, top - 3, right - left + 4, bottom - top + 6);
    ctx.clip();
    for (const { key, color } of this.series) {
      ctx.beginPath();
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.lineWidth = 1.7;
      let previousAt: number | undefined;
      let lastPoint: [number, number] | undefined;
      const segmentStarts: [number, number][] = [];
      for (const { at, values } of samples) {
        const value = values[key];
        if (value == null) {
          previousAt = undefined;
          continue;
        }
        lastPoint = [x(at), y(value)];
        if (previousAt !== undefined && at - previousAt <= MAX_SAMPLE_GAP_MS) ctx.lineTo(...lastPoint);
        else {
          ctx.moveTo(...lastPoint);
          segmentStarts.push(lastPoint);
        }
        previousAt = at;
      }
      ctx.stroke();
      // Isolated measurements and the starts of disconnected segments must
      // remain visible even when there is no line to another point.
      if (previousAt !== undefined && lastPoint && segmentStarts.at(-1) !== lastPoint) {
        segmentStarts.push(lastPoint);
      }
      for (const point of segmentStarts) {
        ctx.beginPath();
        ctx.arc(...point, 2.3, 0, 2 * Math.PI);
        ctx.fill();
      }
    }
    ctx.restore();
  }
}
