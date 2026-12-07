import { fields } from "./telemetry";

const COUNTERS = ["rx_bytes", "tx_bytes", "rx_packets", "tx_packets"] as const;
type Counter = typeof COUNTERS[number];
type Counters = Record<Counter, bigint>;

export interface NetworkSnapshot {
  bootId: string;
  timeMs: number;
  interfaces: Map<string, Counters>;
}

function readCounter(value: unknown): bigint | null {
  if (typeof value !== "string" || !/^[0-9]{1,20}$/.test(value)) return null;
  const parsed = BigInt(value);
  return parsed < (1n << 64n) ? parsed : null;
}

export function readNetworkSnapshot(raw: unknown): NetworkSnapshot | null {
  const { boot_id, time_ms, interfaces } = fields(raw);
  if (typeof boot_id !== "string" || !boot_id ||
      typeof time_ms !== "number" || !Number.isSafeInteger(time_ms) || time_ms < 0) return null;
  const counters = new Map<string, Counters>();
  for (const [name, values] of Object.entries(fields(interfaces))) {
    const source = fields(values);
    const rx_bytes = readCounter(source.rx_bytes);
    const tx_bytes = readCounter(source.tx_bytes);
    const rx_packets = readCounter(source.rx_packets);
    const tx_packets = readCounter(source.tx_packets);
    if (rx_bytes === null || tx_bytes === null || rx_packets === null || tx_packets === null) continue;
    counters.set(name, { rx_bytes, tx_bytes, rx_packets, tx_packets });
  }
  return counters.size ? { bootId: boot_id, timeMs: time_ms, interfaces: counters } : null;
}

export function networkRates(previous: NetworkSnapshot | null, current: NetworkSnapshot): Record<Counter, number> | null {
  if (!previous || previous.bootId !== current.bootId) return null;
  const seconds = (current.timeMs - previous.timeMs) / 1000;
  if (seconds <= 0 || seconds > 4) return null;

  const totals = { rx_bytes: 0n, tx_bytes: 0n, rx_packets: 0n, tx_packets: 0n };
  let measured = false;
  for (const [name, currentCounters] of current.interfaces) {
    const before = previous.interfaces.get(name);
    if (!before || COUNTERS.some(key => currentCounters[key] < before[key])) continue;
    for (const key of COUNTERS) totals[key] += currentCounters[key] - before[key];
    measured = true;
  }
  if (!measured) return null;
  return {
    rx_bytes: Number(totals.rx_bytes) / seconds,
    tx_bytes: Number(totals.tx_bytes) / seconds,
    rx_packets: Number(totals.rx_packets) / seconds,
    tx_packets: Number(totals.tx_packets) / seconds,
  };
}
