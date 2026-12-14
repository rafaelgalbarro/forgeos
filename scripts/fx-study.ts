/**
 * Study of the OANDA trades (owner 14/12): configured strategies + every closed trade with how far it
 * went in favour / against before closing (MFE / MAE in R, from M5 bars). Read-only.
 *   node scripts/forex-bot.cjs study [days=90]
 * Output lines:  CFG|... (configuration)  and  T|... (trades), pipe-separated.
 */

import { activeExtraStrategies } from "@/lib/forex-bot/engine-extra";
import { forwardGate, killSwitchState } from "@/lib/forex-bot/killswitch";
import { loadFxTrades, loadPairChoices } from "@/lib/forex-bot/journal";
import { mt5Candles, mt5Configured } from "@/lib/forex-bot/mt5";
import type { FxCandle, FxTrade } from "@/lib/forex-bot/types";

async function m5(instrument: string): Promise<FxCandle[]> {
  for (let attempt = 0; attempt < 6; attempt += 1) {
    try {
      const bars = await mt5Candles(instrument, "M5", 30000);
      const last = bars[bars.length - 1];
      if (!last) return [];
      // broker-server time → UTC (whole hours, estimated from the last bar)
      const h = Math.round((last.time + 300 - Date.now() / 1000) / 3600);
      const off = Math.abs(h) <= 4 ? h * 3600 : 0;
      return off ? bars.map((b) => ({ ...b, time: b.time - off })) : bars;
    } catch (err) {
      if (!/fetch failed|ECONNREFUSED|aborted|timeout/i.test(String(err))) return [];
      await new Promise((r) => setTimeout(r, 30_000));
    }
  }
  return [];
}

function excursion(t: FxTrade, bars: readonly FxCandle[]): { mfeR: number | null; maeR: number | null } {
  const risk = Math.abs(t.entry - t.stop);
  if (!(risk > 0) || !t.closedAt) return { mfeR: null, maeR: null };
  const a = Date.parse(t.openedAt) / 1000; const b = Date.parse(t.closedAt) / 1000;
  const win = bars.filter((x) => x.time + 300 > a && x.time < b);
  if (!win.length) return { mfeR: null, maeR: null };
  const hi = Math.max(...win.map((x) => x.high)); const lo = Math.min(...win.map((x) => x.low));
  const long = t.side === "long";
  return { mfeR: ((long ? hi - t.entry : t.entry - lo) / risk), maeR: ((long ? t.entry - lo : hi - t.entry) / risk) };
}

async function main(): Promise<void> {
  const days = Math.max(7, Number(process.argv[2] ?? 90) || 90);
  const trades = loadFxTrades();
  // configuration
  for (const a of activeExtraStrategies(true)) {
    const fg = forwardGate(trades, a.id, a.instrument);
    const ks = killSwitchState(trades, a.id);
    console.log(`CFG|${a.kind}|${a.id}|${a.instrument}|${a.tf}|${a.name}|${a.real ? "real" : "sim"}|${fg.ok ? "ok" : "bloq"}:${fg.reason ?? ""}|${ks.demoted ? "freno:" + (ks.reason ?? "") : ""}`);
  }
  for (const c of loadPairChoices()?.choices ?? []) {
    if (!c.spec) continue;
    console.log(`CFG|PAIR|${c.spec.id}|${c.instrument}|${c.spec.tf}|${c.description ?? ""}|${c.liveEligible && c.locked ? "real" : "sim"}||`);
  }
  // trades
  const since = new Date(Date.now() - days * 86400_000).toISOString();
  const closed = trades.filter((t) => t.closedAt && (t.mode !== "shadow" || t.closedAt >= since));
  const insts = [...new Set(closed.map((t) => t.instrument))];
  const bars = new Map<string, FxCandle[]>();
  if (mt5Configured()) for (const i of insts) bars.set(i, await m5(i).catch(() => []));
  for (const t of closed) {
    const ex = excursion(t, bars.get(t.instrument) ?? []);
    const hold = t.closedAt ? Math.round((Date.parse(t.closedAt) - Date.parse(t.openedAt)) / 60000) : "";
    console.log(`T|${t.mode === "shadow" ? "sim" : "REAL"}|${t.strategy}|${t.instrument}|${t.side}|${t.openedAt}|${t.closedAt}|${t.entry}|${t.stop}|${t.takeProfit}|${t.exit ?? ""}|${t.exitReason ?? ""}|${t.pnl ?? ""}|${t.rMultiple ?? ""}|${ex.mfeR?.toFixed(2) ?? ""}|${ex.maeR?.toFixed(2) ?? ""}|${hold}`);
  }
}

main().then(() => process.exit(0)).catch((err) => {
  console.error("[estudio] error:", err instanceof Error ? err.message : err);
  process.exit(1);
});
