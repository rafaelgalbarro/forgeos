import { strategyScorecard, type ScoreRow } from "@/lib/investment/strategy-scorecard";

export const metadata = { title: "Estrategias", description: "Resultado real y simulado por estrategia" };
export const dynamic = "force-dynamic";

const fmt = (x: number, d = 2) => (x >= 0 ? "+" : "") + x.toFixed(d);
const tone = (x: number) => (x > 0 ? "#1f7a3a" : x < 0 ? "#b3261e" : "inherit");

function Table({ rows, venue }: { rows: ScoreRow[]; venue: string }) {
  const total = rows.reduce((s, r) => s + r.realAll.pnl, 0);
  const total7 = rows.reduce((s, r) => s + r.real7.pnl, 0);
  return (
    <section style={{ marginTop: 28 }}>
      <h2 style={{ fontSize: 18, margin: "0 0 6px" }}>{venue}</h2>
      <p style={{ margin: "0 0 10px", color: "#666" }}>
        Real: <b style={{ color: tone(total7) }}>{fmt(total7)} €</b> últimos 7 días · <b style={{ color: tone(total) }}>{fmt(total)} €</b> desde el inicio
      </p>
      <div style={{ overflowX: "auto" }}>
        <table style={{ borderCollapse: "collapse", width: "100%", fontSize: 13 }}>
          <thead>
            <tr style={{ textAlign: "left", borderBottom: "1px solid #ccc" }}>
              <th style={{ padding: "6px 8px" }}>Estrategia</th>
              <th style={{ padding: "6px 8px" }}>Par</th>
              <th style={{ padding: "6px 8px", textAlign: "right" }}>Real 7d</th>
              <th style={{ padding: "6px 8px", textAlign: "right" }}>Sim 7d (R)</th>
              <th style={{ padding: "6px 8px", textAlign: "right" }}>Real total</th>
              <th style={{ padding: "6px 8px", textAlign: "right" }}>Sim total</th>
              <th style={{ padding: "6px 8px" }}>Estado</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={`${r.strategy}|${r.instrument}`} style={{ borderBottom: "1px solid #eee" }}>
                <td style={{ padding: "5px 8px" }}>{r.strategy}</td>
                <td style={{ padding: "5px 8px" }}>{r.instrument}</td>
                <td style={{ padding: "5px 8px", textAlign: "right", color: tone(r.real7.pnl) }}>{r.real7.n ? `${fmt(r.real7.pnl)} € (${r.real7.n})` : "—"}</td>
                <td style={{ padding: "5px 8px", textAlign: "right", color: tone(r.sim7.r) }}>{r.sim7.n ? `${fmt(r.sim7.r, 1)} (${r.sim7.n})` : "—"}</td>
                <td style={{ padding: "5px 8px", textAlign: "right", color: tone(r.realAll.pnl) }}>{r.realAll.n ? `${fmt(r.realAll.pnl)} € · ${r.realAll.wins}/${r.realAll.n}` : "—"}</td>
                <td style={{ padding: "5px 8px", textAlign: "right", color: tone(r.simAll.r) }}>{r.simAll.n ? `${fmt(r.simAll.r, 1)} R · ${r.simAll.wins}/${r.simAll.n}` : "—"}</td>
                <td style={{ padding: "5px 8px", color: "#555" }}>{r.status}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export default function ScorecardPage() {
  const { generatedAt, rows } = strategyScorecard();
  return (
    <main style={{ maxWidth: 1200, margin: "0 auto", padding: "24px 16px" }}>
      <h1 style={{ fontSize: 24, margin: 0 }}>Resultado por estrategia</h1>
      <p style={{ color: "#666", marginTop: 6 }}>
        Real = dinero (€, ganadas/total). Sim = simulación (R). Kraken: neto según el registro de la cuenta. Actualizado {generatedAt.slice(0, 16).replace("T", " ")} UTC.
      </p>
      <Table venue="OANDA (forex, índices, oro)" rows={rows.filter((r) => r.venue === "OANDA")} />
      <Table venue="Kraken (futuros crypto)" rows={rows.filter((r) => r.venue === "Kraken")} />
    </main>
  );
}
