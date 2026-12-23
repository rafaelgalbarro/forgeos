/**
 * Live kill switch: a confirmed strategy is sent back to simulation (no real orders) when its
 * REAL results diverge clearly from the backtest:
 *   - 4 consecutive real losses, or
 *   - cumulative real result ≤ −4 R over its last 8 real trades.
 * It comes back automatically when its SIMULATED trades since the demotion add up to ≥ +2 R
 * (it keeps trading in simulation meanwhile). Pure: works on the trade journal.
 */

import fs from "node:fs";
import path from "node:path";
import { fxBotDir } from "./journal";
import type { FxTrade } from "./types";

// 02/12: faster demotion (3 losses / −3 R) — revival is now also subject to forwardGate()
export const KILL = { maxConsecutiveLosses: 3, window: 8, minWindowR: -3, revivalR: 2 } as const;

export function killSwitchState(trades: readonly FxTrade[], strategy: string): { demoted: boolean; reason: string | null; since: string | null } {
  const real = trades.filter((t) => t.strategy === strategy && t.mode !== "shadow" && t.closedAt && t.rMultiple != null)
    .sort((a, b) => Date.parse(a.closedAt!) - Date.parse(b.closedAt!));
  if (!real.length) return { demoted: false, reason: null, since: null };
  let consec = 0;
  for (let i = real.length - 1; i >= 0 && real[i]!.rMultiple! <= 0; i -= 1) consec += 1;
  const lastW = real.slice(-KILL.window);
  const sumW = lastW.reduce((s, t) => s + t.rMultiple!, 0);
  let reason: string | null = null;
  if (consec >= KILL.maxConsecutiveLosses) reason = `${consec} pérdidas reales seguidas`;
  else if (lastW.length >= 4 && sumW <= KILL.minWindowR) reason = `${sumW.toFixed(1)} R en las últimas ${lastW.length} reales`;
  if (!reason) return { demoted: false, reason: null, since: null };
  const since = real[real.length - 1]!.closedAt!;
  // Revival: simulated trades after the demotion point
  const simR = trades.filter((t) => t.strategy === strategy && t.mode === "shadow" && t.closedAt && Date.parse(t.openedAt) > Date.parse(since) && t.rMultiple != null)
    .reduce((s, t) => s + t.rMultiple!, 0);
  if (simR >= KILL.revivalR) return { demoted: false, reason: null, since };
  return { demoted: true, reason, since };
}

export const OWNER_MIN_TRADES = 5;

/** Exact id match against a comma list ("A,B"): never a prefix, so one confirmation opens one strategy. */
export function ownerConfirmed(list: string | null | undefined, id: string): boolean {
  return (list ?? "").toUpperCase().split(/[,\s]+/).filter(Boolean).includes(id.trim().toUpperCase());
}

/**
 * Forward gate (review 02/12): the backtest picks the best of ~1,200 combinations, so part of each
 * edge is luck. Real money now also needs the combination's OWN forward record (real + simulated
 * trades after it was chosen) to agree: at least FX_FWD_MIN_TRADES (5) closed trades and a positive
 * sum over its last FX_FWD_WINDOW (12). Until then it runs in simulation ("rodaje") — it never stops
 * generating trades, so it earns its way back automatically.
 */
export function forwardGate(trades: readonly FxTrade[], strategy: string, instrument?: string): { ok: boolean; reason: string | null; n: number; sumR: number } {
  // 23/12: strategies the owner confirmed one by one (FX_OWNER_CONFIRMED) skip the long warm-up, but
  // their own record must stay positive from the 5th trade on, and the kill switch still applies.
  const confirmed = ownerConfirmed(process.env.FX_OWNER_CONFIRMED, strategy);
  const cfgMin = Math.max(0, Number(process.env.FX_FWD_MIN_TRADES ?? "5") || 0);
  const minN = confirmed ? Math.min(cfgMin, OWNER_MIN_TRADES) : cfgMin;
  const win = Math.max(3, Number(process.env.FX_FWD_WINDOW ?? "12") || 12);
  if (minN === 0) return { ok: true, reason: null, n: 0, sumR: 0 };
  const recs = trades
    .filter((t) => t.strategy === strategy && (!instrument || t.instrument === instrument) && t.closedAt && t.rMultiple != null && t.exitReason !== "MANUAL")
    .sort((a, b) => Date.parse(a.closedAt!) - Date.parse(b.closedAt!));
  const last = recs.slice(-win);
  const sumR = last.reduce((s, t) => s + t.rMultiple!, 0);
  if (confirmed && recs.length < minN) return { ok: true, reason: null, n: recs.length, sumR };
  if (recs.length < minN) return { ok: false, reason: `rodaje ${recs.length}/${minN} ops`, n: recs.length, sumR };
  if (sumR <= 0) return { ok: false, reason: `${sumR.toFixed(1)} R en sus últimas ${last.length}`, n: recs.length, sumR };
  return { ok: true, reason: null, n: recs.length, sumR };
}

/** Real money only on timeframes ≥ FX_REAL_MIN_TF (default H1). Owner decision 14/12. */
export function fxTfAllowedReal(tf: string): boolean {
  const order = ["M5", "M15", "M30", "H1", "H4", "D1"];
  const min = (process.env.FX_REAL_MIN_TF ?? "H1").trim().toUpperCase();
  const i = order.indexOf(String(tf).toUpperCase());
  const m = order.indexOf(min);
  return i < 0 || m < 0 ? true : i >= m;
}

/**
 * Walk-forward selection (owner 17/12): when .forgeos/forex-bot/wf-selected.json exists, real money
 * only for the strategy ids it lists (chosen with data up to the cut, confirmed on the months after).
 * Every other strategy keeps running in simulation. FX_WF_GATE=false turns the gate off.
 */
let wfCache: { at: number; ids: Set<string> | null } | null = null;
export function wfAllowedReal(id: string): boolean {
  if ((process.env.FX_WF_GATE ?? "true").toLowerCase() === "false") return true;
  if (!wfCache || Date.now() - wfCache.at > 60_000) {
    let ids: Set<string> | null = null;
    try {
      const p = path.join(fxBotDir(), "wf-selected.json");
      const j = JSON.parse(fs.readFileSync(p, "utf8")) as { ids?: string[] };
      ids = new Set((j.ids ?? []).map((x) => x.toUpperCase()));
    } catch {
      ids = null;
    }
    wfCache = { at: Date.now(), ids };
  }
  return wfCache.ids == null ? true : wfCache.ids.has(id.toUpperCase());
}
