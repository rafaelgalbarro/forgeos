import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { forwardGate, killSwitchState, ownerConfirmed } from "../killswitch";
import type { FxTrade } from "../types";

const t = (r: number, i: number, mode = "shadow", strategy = "F35_SARDAR_DE30_H1"): FxTrade =>
  ({ id: `${i}`, strategy, instrument: "DE30", side: "long", units: 0, entry: 1, stop: 0, takeProfit: 2, mode, openedAt: new Date(1e12 + i * 1e6).toISOString(), closedAt: new Date(1e12 + i * 1e6 + 1).toISOString(), rMultiple: r }) as unknown as FxTrade;

describe("owner-confirmed strategies", () => {
  beforeEach(() => { process.env.FX_FWD_MIN_TRADES = "30"; process.env.FX_FWD_WINDOW = "30"; process.env.FX_OWNER_CONFIRMED = "F35_SARDAR_DE30_H1"; });
  afterEach(() => { delete process.env.FX_FWD_MIN_TRADES; delete process.env.FX_FWD_WINDOW; delete process.env.FX_OWNER_CONFIRMED; });

  it("matches exact ids only", () => {
    expect(ownerConfirmed("A_H1,B_H4", "a_h1")).toBe(true);
    expect(ownerConfirmed("F35_SARDAR", "F35_SARDAR_DE30_H1")).toBe(false);
    expect(ownerConfirmed("", "A_H1")).toBe(false);
  });
  it("opens the confirmed one and leaves the others in warm-up", () => {
    const mk = (s: string) => Array.from({ length: 15 }, (_, i) => t(1, i, "shadow", s));
    expect(forwardGate(mk("F35_SARDAR_DE30_H1"), "F35_SARDAR_DE30_H1").ok).toBe(true);
    expect(forwardGate(mk("F04_KUMO_USDJPY_H1"), "F04_KUMO_USDJPY_H1").ok).toBe(false);
  });
  it("closes again when its record turns negative, and the kill switch still acts", () => {
    expect(forwardGate(Array.from({ length: 6 }, (_, i) => t(-1, i)), "F35_SARDAR_DE30_H1").ok).toBe(false);
    expect(killSwitchState([t(2.5, 1), t(-1, 2, "live"), t(-1, 3, "live"), t(-1, 4, "live")], "F35_SARDAR_DE30_H1").demoted).toBe(true);
  });
});
