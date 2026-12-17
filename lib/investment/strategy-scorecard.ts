/**
 * Strategy scorecard (owner 17/12): real and simulated results per strategy for OANDA (forex bot
 * journal) and Kraken Futures (crypto journal, net as booked by the exchange where available).
 */

import "server-only";

import { loadFxTrades } from "@/lib/forex-bot/journal";
import { forwardGate, killSwitchState } from "@/lib/forex-bot/killswitch";
import { readCryptoJournal } from "@/lib/trading/crypto/journal-crypto";

export type ScoreRow = {
  venue: "OANDA" | "Kraken";
  strategy: string;
  instrument: string;
  real7: { n: number; pnl: number; r: number };
  sim7: { n: number; r: number };
  realAll: { n: number; wins: number; pnl: number; r: number };
  simAll: { n: number; wins: number; r: number };
  status: string;
};

const DAY = 86400_000;

export function strategyScorecard(): { generatedAt: string; rows: ScoreRow[] } {
  const now = Date.now();
  const rows = new Map<string, ScoreRow>();
  const get = (venue: ScoreRow["venue"], strategy: string, instrument: string) => {
    const k = `${venue}|${strategy}|${instrument}`;
    let r = rows.get(k);
    if (!r) {
      r = { venue, strategy, instrument, real7: { n: 0, pnl: 0, r: 0 }, sim7: { n: 0, r: 0 }, realAll: { n: 0, wins: 0, pnl: 0, r: 0 }, simAll: { n: 0, wins: 0, r: 0 }, status: "" };
      rows.set(k, r);
    }
    return r;
  };

  const fx = loadFxTrades();
  for (const t of fx) {
    if (!t.closedAt || t.rMultiple == null) continue;
    const row = get("OANDA", t.strategy, t.instrument);
    const recent = now - Date.parse(t.closedAt) < 7 * DAY;
    const r = Number(t.rMultiple) || 0;
    if (t.mode === "shadow") {
      row.simAll.n += 1; row.simAll.r += r; if (r > 0) row.simAll.wins += 1;
      if (recent) { row.sim7.n += 1; row.sim7.r += r; }
    } else {
      const p = Number(t.pnl) || 0;
      row.realAll.n += 1; row.realAll.r += r; row.realAll.pnl += p; if (r > 0) row.realAll.wins += 1;
      if (recent) { row.real7.n += 1; row.real7.r += r; row.real7.pnl += p; }
    }
  }
  for (const row of rows.values()) {
    if (row.venue !== "OANDA") continue;
    const fg = forwardGate(fx, row.strategy, row.instrument);
    const ks = killSwitchState(fx, row.strategy);
    row.status = ks.demoted ? `freno: ${ks.reason ?? ""}` : fg.ok ? "puede ir a real" : `simulación (${fg.reason ?? ""})`;
  }

  // Kraken Futures: last record per trade, closed legs only
  const last = new Map<string, ReturnType<typeof readCryptoJournal>[number]>();
  for (const t of readCryptoJournal(40_000)) {
    if ((t as { venue?: string }).venue !== "futures" || !t.exitReason || t.exitReason === "ENTRY_NOT_FILLED" || t.netPnlEur == null) continue;
    last.set(`${t.shadow ? "S" : "L"}|${t.strategy}|${t.pair}|${t.at}`, t);
  }
  for (const t of last.values()) {
    const side = (t as { positionSide?: string }).positionSide ?? (t.side === "SELL" ? "short" : "long");
    const row = get("Kraken", `${t.strategy} (${side})`, t.pair);
    const recent = now - Date.parse(t.at) < 7 * DAY;
    const r = Number(t.rMultiple) || 0;
    const p = Number(t.netPnlEur) || 0;
    if (t.shadow) {
      row.simAll.n += 1; row.simAll.r += r; if (p > 0) row.simAll.wins += 1;
      if (recent) { row.sim7.n += 1; row.sim7.r += r; }
    } else {
      row.realAll.n += 1; row.realAll.r += r; row.realAll.pnl += p; if (p > 0) row.realAll.wins += 1;
      if (recent) { row.real7.n += 1; row.real7.r += r; row.real7.pnl += p; }
    }
  }
  for (const row of rows.values()) if (row.venue === "Kraken") row.status = "simulación (Kraken en pausa)";

  const out = [...rows.values()].sort((a, b) => a.venue.localeCompare(b.venue) || (b.realAll.n + b.simAll.n) - (a.realAll.n + a.simAll.n));
  return { generatedAt: new Date(now).toISOString(), rows: out };
}
