export const ROBOT_COUNT = 16;
export type Team = "blue" | "yellow";
export type Fields = Record<string, unknown>;

export function robotId(value: unknown): number | undefined {
  if (typeof value === "number" && Number.isInteger(value) && value >= 0 && value < ROBOT_COUNT) {
    return value;
  }
}

export function fields(value: unknown): Fields {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Fields : {};
}

export function number(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

export function batteryPercent(voltage: number | null): number | null {
  if (voltage === null) return null;
  return Math.round(Math.min(100, Math.max(0, (voltage - 19.8) / (25.2 - 19.8) * 100)));
}
