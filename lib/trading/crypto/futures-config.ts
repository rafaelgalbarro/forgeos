/**
 * Kraken Futures venue config — defaults keep spot path unchanged.
 */

import "server-only";

import { readCryptoEnvLocal } from "@/lib/trading/crypto/live-strategies";

export type CryptoVenue = "spot" | "futures";

export function getCryptoVenue(): CryptoVenue {
  const raw =
    readCryptoEnvLocal("CRYPTO_VENUE") ?? process.env.CRYPTO_VENUE ?? "spot";
  const v = raw.trim().toLowerCase();
  return v === "futures" ? "futures" : "spot";
}

export function isCryptoFuturesVenue(): boolean {
  return getCryptoVenue() === "futures";
}

/** Hard cap 2× even if env requests more. Default 1×. */
export function futuresMaxLeverage(): number {
  const n = Number(
    readCryptoEnvLocal("FUTURES_MAX_LEVERAGE") ??
      process.env.FUTURES_MAX_LEVERAGE ??
      1,
  );
  if (!Number.isFinite(n) || n <= 0) return 1;
  return Math.min(2, Math.max(1, n));
}

/** Default true — simulated entries with real prices/fees. */
export function futuresShadowMode(): boolean {
  const raw =
    readCryptoEnvLocal("FUTURES_SHADOW_MODE") ??
    process.env.FUTURES_SHADOW_MODE ??
    "true";
  const v = raw.trim().toLowerCase();
  if (["0", "false", "no", "off"].includes(v)) return false;
  return true;
}

/** Empty default → no live futures strategies (all shadow). */
export function parseFuturesLiveStrategiesList(): Set<string> {
  const raw =
    readCryptoEnvLocal("FUTURES_LIVE_STRATEGIES") ??
    process.env.FUTURES_LIVE_STRATEGIES ??
    "";
  const out = new Set<string>();
  if (!raw.trim()) return out;
  for (const part of raw.split(",")) {
    const id = part.trim().toUpperCase();
    if (id) out.add(id);
  }
  return out;
}

/** Owner decision (27-10-2026): forum strategies trade real money from the first minute. */
export function futuresExtraLive(): boolean {
  const raw = readCryptoEnvLocal("FUTURES_EXTRA_LIVE") ?? process.env.FUTURES_EXTRA_LIVE ?? "true";
  return !["0", "false", "no", "off"].includes(raw.trim().toLowerCase());
}

const EXTRA_IDS = new Set(["BTC_SEASONAL_22UTC", "RSI2_TREND_1H", "RSI2_TREND_15M", "FUNDING_REVERSAL_1H"]);

export function isFuturesExtraStrategy(strategyId: string): boolean {
  // C40_*: validated + locked rules of the owner's 40-list (crypto-forum40-latest.json)
  return EXTRA_IDS.has(strategyId.trim().toUpperCase()) || /^C40_/i.test(strategyId.trim());
}

/** Strategies the owner sent back to shadow (FUTURES_EXTRA_DISABLED=RSI2_TREND_15M,…). */
export function futuresDisabledStrategies(): Set<string> {
  const raw = readCryptoEnvLocal("FUTURES_EXTRA_DISABLED") ?? process.env.FUTURES_EXTRA_DISABLED ?? "";
  return new Set(raw.toUpperCase().split(/[,\s]+/).filter(Boolean));
}

function envList(key: string): Set<string> {
  const raw = readCryptoEnvLocal(key) ?? process.env[key] ?? "";
  return new Set(raw.toUpperCase().split(/[,\s]+/).filter(Boolean));
}

/** 23/12: when set, real money ONLY for these ids (exact); everything else stays in simulation. */
export function futuresLiveOnly(): Set<string> {
  return envList("FUTURES_LIVE_ONLY");
}

/** Strategies the owner confirmed one by one: no long warm-up (see futuresForwardGate). */
export function isFuturesOwnerConfirmed(strategyId: string): boolean {
  return envList("FUTURES_OWNER_CONFIRMED").has(strategyId.trim().toUpperCase());
}

export function isFuturesStrategyLive(strategyId: string): boolean {
  const only = futuresLiveOnly();
  if (only.size && !only.has(strategyId.trim().toUpperCase())) return false;
  const list = parseFuturesLiveStrategiesList();
  // entries are prefixes too ("RSI2_TREND" = RSI2_TREND_15M and RSI2_TREND_1H): the remote flag is capped at 60 chars
  const sid = strategyId.trim().toUpperCase();
  for (const d of futuresDisabledStrategies()) if (d.length >= 4 && sid.startsWith(d)) return false;
  if (futuresExtraLive() && isFuturesExtraStrategy(strategyId)) return true;
  return list.has(strategyId.trim().toUpperCase());
}

/** Futures daily max loss uses separate capital baseline (flex balance). */
export function futuresDailyMaxLossPct(): number {
  return 0.03;
}

/** Use demo-futures.kraken.com (see KRAKEN_FUTURES_USE_DEMO). */
export function futuresUseDemoEndpoint(): boolean {
  const raw =
    readCryptoEnvLocal("KRAKEN_FUTURES_USE_DEMO") ??
    process.env.KRAKEN_FUTURES_USE_DEMO ??
    "";
  return ["1", "true", "yes", "on"].includes(raw.trim().toLowerCase());
}
