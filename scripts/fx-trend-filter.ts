/**
 * Study 14/12: would a higher-timeframe trend filter (EMA50 of H4 / D1) have improved the 40-list
 * combinations? Same backtest, same exits; the filter only removes entries against the trend.
 *   node scripts/forex-bot.cjs trendfilter [fromISO=2026-10-23]
 * Prints, per combination and per timeframe: whole history and the "forward" part since fromISO.
 */

import fs from "node:fs";
import path from "node:path";
import { fxBotDir } from "@/lib/forex-bot/journal";
import { mrSpecs } from "@/lib/forex-bot/meanrev";
import { mt5Candles, mt5Configured, mt5SymbolInfo } from "@/lib/forex-bot/mt5";
import { backtestF40, f40Ctx, f40Stats, F40_RULES, type F40Opts, type F40Result, type F40Tf, type F40Trade } from "@/lib/forex-bot/forum40";
import type { FxCandle } from "@/lib/forex-bot/types";

const WANT: Record<F40Tf, number> = { M15: 25000, M30: 25000, H1: 30000, H4: 8000, D1: 2600 };
const PER_H: Record<F40Tf, number> = { M15: 16, M30: 8, H1: 4, H4: 1, D1: 0 }; // bars per H4
const PER_D: Record<F40Tf, number> = { M15: 96, M30: 48, H1: 24, H4: 6, D1: 1 };
const EXTRA: Record<string, string[]> = { SILVER: ["XAGUSD", "SILVER"], UK100: ["UK100"], JP225: ["JP225", "JPN225"], FR40: ["FR40", "FRA40"], AUS200: ["AUS200", "AU200"], US30: ["US30"], OIL: ["WTI", "USOIL", "XTIUSD"] };

async function history(symbols: string[], tf: F40Tf, minSpread: number): Promise<{ bars: FxCandle[]; spread: number }> {
  for (const base of symbols) {
    for (let attempt = 0; attempt < 6; attempt += 1) {
      try {
        const bars = await mt5Candles(base, tf, WANT[tf]);
        if (bars.length < 500) break;
        const info = await mt5SymbolInfo(base).catch(() => null);
        const live = info?.bid && info?.ask ? info.ask - info.bid : 0;
        return { bars, spread: Math.max(minSpread, live) };
      } catch (err) {
        if (!/fetch failed|ECONNREFUSED|aborted|timeout/i.test(String(err))) break;
        await new Promise((r) => setTimeout(r, 30_000));
      }
    }
  }
  return { bars: [], spread: minSpread };
}

type Agg = { n: number; r: number };
const add = (a: Agg, t: F40Trade[]) => { a.n += t.length; a.r += t.reduce((s, q) => s + q.r, 0); };

async function main(): Promise<void> {
  if (!mt5Configured()) throw new Error("MT5 no configurado");
  const from = Date.parse(process.argv[2] ?? "2026-10-23") / 1000;
  const rows = (JSON.parse(fs.readFileSync(path.join(fxBotDir(), "forum40-latest.json"), "utf8")) as { results: F40Result[] }).results
    .filter((r) => r.liveEligible);
  const specs = new Map(mrSpecs().map((s) => [s.instrument, s]));
  const variants: Array<{ id: string; opts: (tf: F40Tf) => F40Opts | null }> = [
    { id: "base", opts: () => ({}) },
    { id: "EMA50_H4", opts: (tf) => (PER_H[tf] ? { trendLen: 50, trendTf: PER_H[tf] } : null) },
    { id: "EMA50_D1", opts: (tf) => (tf !== "D1" ? { trendLen: 50, trendTf: PER_D[tf] } : null) },
    { id: "EMA200_D1", opts: (tf) => (tf !== "D1" ? { trendLen: 200, trendTf: PER_D[tf] } : null) },
  ];
  const byTf = new Map<string, Agg>();
  const keyAgg = (k: string) => { const a = byTf.get(k) ?? { n: 0, r: 0 }; byTf.set(k, a); return a; };
  const groups = new Map<string, F40Result[]>();
  for (const r of rows) { const k = `${r.instrument}|${r.tf}`; groups.set(k, [...(groups.get(k) ?? []), r]); }
  for (const [k, rs] of groups) {
    const [inst, tf] = k.split("|") as [string, F40Tf];
    const sp = specs.get(inst);
    const got = await history(sp?.symbols ?? EXTRA[inst] ?? [inst.replace("_", "")], tf, sp?.spread ?? 0);
    if (!got.bars.length) { console.log(`# ${k}: sin historia`); continue; }
    let bars = got.bars;
    if (tf === "M15" || tf === "M30") {
      const last = bars[bars.length - 1]!;
      const h = Math.round((last.time + (tf === "M15" ? 900 : 1800) - Date.now() / 1000) / 3600);
      if (Math.abs(h) <= 4 && h) bars = bars.map((b) => ({ ...b, time: b.time - h * 3600 }));
    }
    const ctx = f40Ctx(bars);
    for (const r of rs) {
      const rule = F40_RULES.find((q) => q.id === r.rule);
      if (!rule) continue;
      const cells: string[] = [];
      for (const v of variants) {
        const o = v.opts(tf);
        if (!o) { cells.push(`${v.id}=—`); continue; }
        const t = backtestF40(rule, bars, tf, got.spread, got.spread, ctx, o);
        const fwd = t.filter((q) => q.entryTime >= from);
        const s = f40Stats(t); const f = f40Stats(fwd);
        add(keyAgg(`${tf}|${v.id}|todo`), t); add(keyAgg(`${tf}|${v.id}|desde`), fwd);
        add(keyAgg(`TOTAL|${v.id}|todo`), t); add(keyAgg(`TOTAL|${v.id}|desde`), fwd);
        cells.push(`${v.id}=${s.trades}op/${s.meanR.toFixed(3)}R · desde ${f.trades}op/${(f.meanR * f.trades).toFixed(1)}R`);
      }
      console.log(`C|${r.id}|${r.locked ? "real" : "sim"}|${cells.join("|")}`);
    }
  }
  console.log("\nmarco|variante|periodo|ops|R total|R medio");
  for (const [k, a] of [...byTf].sort()) console.log(`S|${k}|${a.n}|${a.r.toFixed(1)}|${a.n ? (a.r / a.n).toFixed(3) : "0"}`);
}

main().then(() => process.exit(0)).catch((err) => {
  console.error("[filtro] error:", err instanceof Error ? err.message : err);
  process.exit(1);
});
