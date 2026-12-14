/**
 * Kraken Futures account log (read-only): where the money went — realized P&L, fees and funding —
 * to compare with the robot's journal.   node scripts/forex-bot.cjs kledger [sinceISO=2026-10-01]
 */

import { krakenFuturesAuthHeaders, nextKrakenFuturesNonce } from "@/lib/brokers/kraken-futures/sign";

type Row = Record<string, unknown>;
const num = (v: unknown): number => { const n = Number(v); return Number.isFinite(n) ? n : 0; };

async function page(params: Record<string, string>): Promise<Row[]> {
  const path = "/api/history/v3/account-log";
  const qs = new URLSearchParams(params).toString();
  let lastErr = "";
  for (const signed of [qs, ""]) {
    const res = await fetch(`https://futures.kraken.com${path}?${qs}`, { headers: krakenFuturesAuthHeaders(path, signed, nextKrakenFuturesNonce()), cache: "no-store" });
    const text = await res.text();
    if (res.ok) {
      const j = JSON.parse(text) as { logs?: Row[] };
      return j.logs ?? [];
    }
    lastErr = `${res.status} ${text.slice(0, 200)}`;
  }
  throw new Error(lastErr);
}

async function main(): Promise<void> {
  const since = Date.parse(process.argv[2] ?? "2026-10-01");
  const rows: Row[] = [];
  let before: number | undefined;
  for (let guard = 0; guard < 60; guard += 1) {
    const p: Record<string, string> = { count: "500", sort: "desc" };
    if (before) p.before = String(before);
    const got = await page(p);
    if (!got.length) break;
    rows.push(...got);
    const oldest = Math.min(...got.map((r) => Date.parse(String(r.date))));
    if (oldest <= since || got.length < 500) break;
    before = oldest - 1;
  }
  const inRange = rows.filter((r) => Date.parse(String(r.date)) >= since).sort((a, b) => Date.parse(String(a.date)) - Date.parse(String(b.date)));
  console.log(`apuntes: ${inRange.length} desde ${new Date(since).toISOString().slice(0, 10)}`);
  const byInfo = new Map<string, { n: number; delta: number; fee: number; pnl: number }>();
  const byMonth = new Map<string, { trades: number; pnl: number; fee: number; funding: number; other: number }>();
  for (const r of inRange) {
    const info = String(r.info ?? "?");
    const delta = num(r.new_balance) - num(r.old_balance);
    const a = byInfo.get(info) ?? { n: 0, delta: 0, fee: 0, pnl: 0 };
    a.n += 1; a.delta += delta; a.fee += num(r.fee); a.pnl += num(r.realized_pnl);
    byInfo.set(info, a);
    const m = String(r.date).slice(0, 7);
    const b = byMonth.get(m) ?? { trades: 0, pnl: 0, fee: 0, funding: 0, other: 0 };
    if (/trade|liquidation/i.test(info)) { b.trades += 1; b.pnl += num(r.realized_pnl); b.fee += num(r.fee); }
    else if (/funding/i.test(info)) b.funding += delta;
    else b.other += delta;
    byMonth.set(m, b);
  }
  console.log("tipo | apuntes | cambio de saldo | comisiones | P&L realizado");
  for (const [k, v] of byInfo) console.log(`${k} | ${v.n} | ${v.delta.toFixed(4)} | ${v.fee.toFixed(4)} | ${v.pnl.toFixed(4)}`);
  console.log("mes | ejecuciones | P&L realizado | comisiones | funding | otros (depósitos/transferencias/conversión)");
  for (const [k, v] of [...byMonth].sort()) console.log(`${k} | ${v.trades} | ${v.pnl.toFixed(3)} | ${v.fee.toFixed(3)} | ${v.funding.toFixed(3)} | ${v.other.toFixed(3)}`);
  const first = inRange[0]; const last = inRange[inRange.length - 1];
  if (first && last) console.log(`saldo: ${num(first.old_balance).toFixed(3)} (${String(first.date).slice(0, 10)}, ${first.asset}) → ${num(last.new_balance).toFixed(3)} (${String(last.date).slice(0, 10)}, ${last.asset})`);
  if (process.argv[3] === "rows") {
    for (const r of inRange) {
      if (!/trade|liquidation/i.test(String(r.info))) continue;
      console.log(`F|${r.date}|${r.contract ?? r.asset}|${num(r.realized_pnl)}|${num(r.fee)}|${r.trade_price ?? ""}|${r.info}`);
    }
  }
  const assets = [...new Set(inRange.map((r) => String(r.asset)))];
  console.log(`activos: ${assets.join(", ")}`);
}

main().then(() => process.exit(0)).catch((err) => {
  console.error("[kledger] error:", err instanceof Error ? err.message : err);
  process.exit(1);
});
