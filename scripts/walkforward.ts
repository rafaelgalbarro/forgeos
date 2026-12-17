/**
 * Walk-forward validation (owner 17/12, "medir antes de arriesgar"): every 40-list rule on every
 * instrument is chosen ONLY with data up to CUT and then judged on the months after CUT, which played
 * no part in choosing it. Same backtest, same exits, costs ×1.5 as stress.
 *   node scripts/forex-bot.cjs walkforward fx|crypto [CUT=2025-07-01 fx | 2025-12-01 crypto]
 * Writes .forgeos/walkforward-<market>.json and prints a summary + the selection.
 */

import fs from "node:fs";
import path from "node:path";
import { parseChartsCandles } from "@/lib/brokers/kraken-futures/charts";
import { fxBotDir } from "@/lib/forex-bot/journal";
import { mrSpecs } from "@/lib/forex-bot/meanrev";
import { mt5Candles, mt5Configured, mt5SymbolInfo } from "@/lib/forex-bot/mt5";
import { backtestF40, f40Ctx, f40Stats, F40_RULES, type F40Opts, type F40Tf, type F40Trade } from "@/lib/forex-bot/forum40";
import type { FxCandle } from "@/lib/forex-bot/types";

const ROOT = process.env.FORGEOS_ROOT || process.cwd();
const MARKET = (process.argv[2] ?? "fx").toLowerCase() === "crypto" ? "crypto" : "fx";
const CUT = Date.parse(process.argv[3] ?? (MARKET === "fx" ? "2025-07-01" : "2025-12-01")) / 1000;
const CRYPTO_COST = 0.0015;
const PER_H4: Record<string, number> = { H1: 4, H4: 1 };
const PER_D1: Record<string, number> = { H1: 24, H4: 6 };

type Cell = { trades: number; pf: number; meanR: number; totalR: number; h1: number; h2: number; stress: number };
type Row = { id: string; rule: string; instrument: string; tf: F40Tf; variant: string; is: Cell; oos: Cell; isPass: boolean; oosPass: boolean };

function cell(t: F40Trade[], st: F40Trade[], from: number, to: number): Cell {
  const mid = from + (to - from) / 2;
  const a = f40Stats(t);
  return {
    trades: a.trades, pf: a.pf, meanR: a.meanR, totalR: a.totalR,
    h1: f40Stats(t.filter((q) => q.entryTime < mid)).meanR,
    h2: f40Stats(t.filter((q) => q.entryTime >= mid)).meanR,
    stress: f40Stats(st).meanR,
  };
}

// in-sample gate = the one used to choose combinations until now; out-of-sample = must still earn
const MIN_IS = (tf: F40Tf) => (tf === "D1" ? 30 : 60);
const isPass = (c: Cell, tf: F40Tf) => c.trades >= MIN_IS(tf) && c.pf >= 1.15 && c.meanR >= 0.05 && c.h1 > 0 && c.h2 > 0 && c.stress > 0;
const oosPass = (c: Cell, tf: F40Tf) => c.trades >= (tf === "D1" ? 8 : 20) && c.pf >= 1.1 && c.meanR >= 0.05 && c.stress > 0;

async function fxHistory(symbols: string[], tf: F40Tf, minSpread: number): Promise<{ bars: FxCandle[]; spread: number }> {
  const WANT: Record<string, number> = { H1: 40000, H4: 10000, D1: 3000 };
  for (const base of symbols) {
    for (let attempt = 0; attempt < 6; attempt += 1) {
      try {
        const bars = await mt5Candles(base, tf, WANT[tf]!);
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

async function krakenH1(symbol: string, days: number): Promise<FxCandle[]> {
  const out = new Map<number, FxCandle>();
  const now = Math.floor(Date.now() / 1000);
  let from = now - days * 86400;
  for (let guard = 0; guard < 120 && from < now - 3600; guard += 1) {
    const res = await fetch(`https://futures.kraken.com/api/charts/v1/trade/${symbol}/1h?from=${from}&to=${Math.min(now, from + 2000 * 3600)}`, { signal: AbortSignal.timeout(30_000) }).catch(() => null);
    if (!res || !res.ok) break;
    const rows = parseChartsCandles(await res.json());
    if (!rows.length) { from += 2000 * 3600; continue; }
    for (const r of rows) { const t = Math.floor(Date.parse(r.time) / 1000); out.set(t, { time: t, open: r.open, high: r.high, low: r.low, close: r.close, volume: r.volume }); }
    from = Math.max(from + 3600, Math.floor(Date.parse(rows[rows.length - 1]!.time) / 1000) + 3600);
    await new Promise((r) => setTimeout(r, 250));
  }
  return [...out.values()].sort((a, b) => a.time - b.time);
}

function to4h(b: readonly FxCandle[]): FxCandle[] {
  const out: FxCandle[] = [];
  for (const x of b) {
    const slot = Math.floor(x.time / 14400) * 14400;
    const last = out[out.length - 1];
    if (last && last.time === slot) { last.high = Math.max(last.high, x.high); last.low = Math.min(last.low, x.low); last.close = x.close; last.volume += x.volume; }
    else out.push({ ...x, time: slot });
  }
  return out;
}

async function main(): Promise<void> {
  const sets: Array<{ instrument: string; tf: F40Tf; bars: FxCandle[]; spread: number }> = [];
  if (MARKET === "fx") {
    if (!mt5Configured()) throw new Error("MT5 no configurado");
    const insts = new Map<string, { symbols: string[]; spread: number }>();
    for (const s of mrSpecs()) insts.set(s.instrument, { symbols: s.symbols, spread: s.spread });
    for (const p of ["GBP_NZD", "GBP_CAD", "NZD_CAD", "NZD_CHF", "CAD_CHF", "AUD_CHF", "EUR_NZD"]) if (!insts.has(p)) insts.set(p, { symbols: [p.replace("_", "")], spread: 0 });
    for (const [i, s] of [["SILVER", ["XAGUSD", "SILVER"]], ["UK100", ["UK100"]], ["JP225", ["JP225", "JPN225"]], ["US30", ["US30"]]] as Array<[string, string[]]>) if (!insts.has(i)) insts.set(i, { symbols: s, spread: 0 });
    for (const [inst, m] of insts) {
      for (const tf of ["H1", "H4", "D1"] as F40Tf[]) {
        const got = await fxHistory(m.symbols, tf, m.spread);
        if (got.bars.length && got.bars[0]!.time < CUT - 200 * 86400) sets.push({ instrument: inst, tf, bars: got.bars, spread: got.spread });
        else console.log(`# ${inst} ${tf}: historia insuficiente (${got.bars.length})`);
      }
    }
  } else {
    const SYMBOLS = ["PF_XBTUSD", "PF_ETHUSD", "PF_SOLUSD", "PF_XRPUSD", "PF_ADAUSD", "PF_LINKUSD", "PF_DOGEUSD", "PF_AVAXUSD", "PF_LTCUSD", "PF_DOTUSD", "PF_SUIUSD", "PF_NEARUSD", "PF_BCHUSD", "PF_UNIUSD", "PF_AAVEUSD", "PF_ATOMUSD", "PF_FILUSD", "PF_APTUSD", "PF_ARBUSD", "PF_OPUSD", "PF_INJUSD", "PF_TRXUSD", "PF_ETCUSD", "PF_XLMUSD"];
    for (const s of SYMBOLS) {
      const h1 = await krakenH1(s, 1100);
      if (!h1.length || h1[0]!.time > CUT - 200 * 86400) { console.log(`# ${s}: historia insuficiente`); continue; }
      sets.push({ instrument: s, tf: "H1", bars: h1, spread: 1 });
      sets.push({ instrument: s, tf: "H4", bars: to4h(h1), spread: 1 });
    }
  }
  const variants: Array<{ id: string; opts: (tf: F40Tf) => F40Opts }> = [
    { id: "base", opts: () => ({}) },
    { id: "tendencia", opts: (tf) => (tf === "H1" ? { trendLen: 50, trendTf: PER_D1.H1 } : tf === "H4" ? { trendLen: 50, trendTf: PER_H4.H4 } : { trendLen: 50, trendTf: 1 }) },
  ];
  const rows: Row[] = [];
  for (const s of sets) {
    const ctx = f40Ctx(s.bars);
    const from = s.bars[0]!.time; const to = s.bars[s.bars.length - 1]!.time;
    for (const rule of F40_RULES) {
      for (const v of variants) {
        const extra: F40Opts = MARKET === "crypto" ? { costPct: CRYPTO_COST, noWeekend: true } : {};
        const o = { ...v.opts(s.tf), ...extra };
        const t = backtestF40(rule, s.bars, s.tf, s.spread, s.spread, ctx, o);
        const st = backtestF40(rule, s.bars, s.tf, s.spread, s.spread * 1.5, ctx, o);
        const isC = cell(t.filter((q) => q.entryTime < CUT), st.filter((q) => q.entryTime < CUT), from, CUT);
        const oosC = cell(t.filter((q) => q.entryTime >= CUT), st.filter((q) => q.entryTime >= CUT), CUT, to);
        const id = `${rule.id}_${s.instrument.replace("_", "")}_${s.tf}`;
        rows.push({ id, rule: rule.id, instrument: s.instrument, tf: s.tf, variant: v.id, is: isC, oos: oosC, isPass: isPass(isC, s.tf), oosPass: oosPass(oosC, s.tf) });
      }
    }
    console.log(`# ${s.instrument} ${s.tf}: ${s.bars.length} velas`);
  }
  fs.writeFileSync(path.join(ROOT, ".forgeos", `walkforward-${MARKET}.json`), JSON.stringify({ generatedAt: new Date().toISOString(), cut: new Date(CUT * 1000).toISOString(), rows }, null, 2));

  // summary: does passing the in-sample gate predict the out-of-sample result?
  for (const v of variants) {
    const vr = rows.filter((r) => r.variant === v.id);
    const chosen = vr.filter((r) => r.isPass); const rest = vr.filter((r) => !r.isPass && r.is.trades >= 20);
    const pos = (xs: Row[]) => xs.filter((r) => r.oos.trades >= 8 && r.oos.meanR > 0).length;
    const meanOos = (xs: Row[]) => { const n = xs.reduce((s, r) => s + r.oos.trades, 0); return n ? xs.reduce((s, r) => s + r.oos.totalR, 0) / n : 0; };
    console.log(`S|${v.id}|pruebas ${vr.length}|elegidas en muestra ${chosen.length}|de ellas positivas fuera ${pos(chosen)} (${chosen.length ? Math.round((100 * pos(chosen)) / chosen.length) : 0}%)|R medio fuera elegidas ${meanOos(chosen).toFixed(3)}|no elegidas positivas fuera ${rest.length ? Math.round((100 * pos(rest)) / rest.length) : 0}%|R medio fuera no elegidas ${meanOos(rest).toFixed(3)}|pasan ambas ${chosen.filter((r) => r.oosPass).length}`);
  }
  const both = rows.filter((r) => r.isPass && r.oosPass)
    .sort((a, b) => b.oos.meanR * Math.sqrt(b.oos.trades) - a.oos.meanR * Math.sqrt(a.oos.trades));
  for (const r of both.slice(0, 40)) {
    console.log(`P|${r.id}|${r.variant}|dentro ${r.is.trades}op ${r.is.meanR.toFixed(3)}R PF${r.is.pf.toFixed(2)}|fuera ${r.oos.trades}op ${r.oos.meanR.toFixed(3)}R PF${r.oos.pf.toFixed(2)} estrés ${r.oos.stress.toFixed(3)} mitades ${r.oos.h1.toFixed(2)}/${r.oos.h2.toFixed(2)}`);
  }
}

main().then(() => process.exit(0)).catch((err) => {
  console.error("[walkforward] error:", err instanceof Error ? err.message : err);
  process.exit(1);
});
