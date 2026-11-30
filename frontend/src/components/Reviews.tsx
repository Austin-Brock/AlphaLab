import { useState } from "react";

import type { Review } from "../api";
import { day, money, monthYear, percent, quantity, signedMoney, tone } from "../format";
import type { Loaded } from "../useDashboard";
import { SidePill } from "./Orders";
import { RichText } from "./RichText";
import { Section } from "./Section";

type Kind = Review["period_type"];

const KINDS: { kind: Kind; label: string }[] = [
  { kind: "week", label: "Weekly" },
  { kind: "month", label: "Monthly" },
];

const PILL = { up: "pill-up", down: "pill-down", flat: "pill-muted" };

/** The AI's own look back over each finished week and month: the numbers, then the story. */
export function Reviews({ reviews }: { reviews: Loaded<Review[]> }) {
  const [kind, setKind] = useState<Kind>("week");
  return (
    <Section
      title="Reviews"
      aside={
        <div className="toggle" role="group" aria-label="Review period">
          {KINDS.map((k) => (
            <button key={k.kind} className="ghost" aria-pressed={kind === k.kind} onClick={() => setKind(k.kind)}>
              {k.label}
            </button>
          ))}
        </div>
      }
      state={reviews}
    >
      {(all) => {
        const list = all.filter((r) => r.period_type === kind);
        return list.length === 0 ? (
          <p className="muted">
            No {kind === "week" ? "weekly" : "monthly"} review yet. One is written by the first daily run after each{" "}
            {kind} the AI traded in has ended.
          </p>
        ) : (
          <ol className="runs">
            {list.map((review, i) => (
              <ReviewCard key={review.id} review={review} open={i === 0} />
            ))}
          </ol>
        );
      }}
    </Section>
  );
}

function ReviewCard({ review, open }: { review: Review; open: boolean }) {
  const s = review.stats;
  const title =
    review.period_type === "week"
      ? `Week of ${day(review.period_start)} – ${day(review.period_end)}`
      : monthYear(review.period_start);
  const buys = s.trades.filter((t) => t.side === "BUY").length;
  const sells = s.trades.length - buys;
  const ahead =
    s.return_pct !== undefined && s.benchmark_return_pct !== undefined
      ? s.return_pct - s.benchmark_return_pct
      : undefined;
  return (
    <li className="run review">
      <details open={open}>
        <summary className="run-head">
          <strong>{title}</strong>
          {s.return_pct !== undefined && (
            <span className={`pill ${PILL[tone(s.return_pct)]}`}>{percent(s.return_pct / 100, { signed: true })}</span>
          )}
          {s.benchmark_return_pct !== undefined && (
            <span className="muted">
              {s.benchmark} {percent(s.benchmark_return_pct / 100, { signed: true })}
            </span>
          )}
          <span className="muted">
            {s.trades.length} {s.trades.length === 1 ? "trade" : "trades"}
          </span>
        </summary>

        <div className="review-body">
          <div className="stats">
            {s.return_pct !== undefined && s.start_value !== undefined && s.end_value !== undefined && (
              <Stat
                label="Portfolio"
                value={percent(s.return_pct / 100, { signed: true })}
                detail={`${money(s.start_value, { whole: true })} → ${money(s.end_value, { whole: true })}`}
                tone={tone(s.return_pct)}
              />
            )}
            {s.benchmark_return_pct !== undefined && (
              <Stat
                label={`Just holding ${s.benchmark}`}
                value={percent(s.benchmark_return_pct / 100, { signed: true })}
                detail={
                  ahead === undefined || Math.abs(ahead) < 0.005
                    ? "Level with the AI"
                    : `AI ${ahead > 0 ? "ahead" : "behind"} by ${Math.abs(ahead).toFixed(2)} points`
                }
              />
            )}
            <Stat label="Trades" value={String(s.trades.length)} detail={`${buys} bought · ${sells} sold`} />
            <Stat
              label="Profit locked in by selling"
              value={sells ? signedMoney(s.realized_gain) : "—"}
              detail={sells ? "Sale price against average price paid" : "Nothing sold"}
              tone={sells ? tone(s.realized_gain) : undefined}
            />
          </div>

          <RichText text={review.narrative} />

          <p className="muted small">
            {[
              s.opened.length > 0 && `New positions: ${s.opened.join(", ")}`,
              s.closed.length > 0 && `Sold out of: ${s.closed.join(", ")}`,
              s.rejected.length > 0 &&
                `${s.rejected.length} ${s.rejected.length === 1 ? "order" : "orders"} blocked by the risk rules`,
              `${s.sessions.completed} daily ${s.sessions.completed === 1 ? "session" : "sessions"}` +
                (s.sessions.failed ? `, ${s.sessions.failed} failed` : ""),
            ]
              .filter(Boolean)
              .join(" · ")}
          </p>

          {s.trades.length > 0 && (
            <details className="review-trades">
              <summary>Every trade in this {review.period_type}</summary>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Date</th>
                      <th>Symbol</th>
                      <th>Side</th>
                      <th className="num">Shares</th>
                      <th className="num">Price</th>
                      <th className="num">Value</th>
                      <th className="num">Profit on sale</th>
                    </tr>
                  </thead>
                  <tbody>
                    {s.trades.map((t, i) => (
                      <tr key={i}>
                        <td className="nowrap">{day(t.date)}</td>
                        <td className="symbol">{t.symbol}</td>
                        <td>
                          <SidePill side={t.side} />
                        </td>
                        <td className="num">{quantity(t.quantity)}</td>
                        <td className="num">{money(t.price)}</td>
                        <td className="num">{money(t.amount)}</td>
                        <td className={`num ${t.realized_gain === undefined ? "" : tone(t.realized_gain)}`}>
                          {t.realized_gain === undefined ? "—" : signedMoney(t.realized_gain)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </details>
          )}
        </div>
      </details>
    </li>
  );
}

function Stat({ label, value, detail, tone }: { label: string; value: string; detail?: string; tone?: string }) {
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className={`stat-value ${tone ?? ""}`}>{value}</div>
      {detail && <div className="stat-detail">{detail}</div>}
    </div>
  );
}
