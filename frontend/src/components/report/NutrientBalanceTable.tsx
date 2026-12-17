"use client";

// N25: the evaluation's Nutrient Balance as Requirement · Supply · Balance, so
// a farmer sees how big a gap is, not just its sign. Rows come from the
// backend (nutrient_balance.rows) in display order.
import { formatBalance } from "@/components/report/parts";
import { COLORS } from "@/lib/colors";
import type { NutrientBalanceRow } from "@/lib/api-client/models";

// Parameter names and units arrive as English text. The known ones are listed
// here so i18n:check keeps a translation for each; anything else is shown as
// the backend sent it.
const BALANCE_TEXT: Record<string, string> = {
  "Dry Matter Intake": "Dry Matter Intake",
  "Net Energy Lactation (NEL)": "Net Energy Lactation (NEL)",
  "Metabolizable Energy (ME)": "Metabolizable Energy (ME)",
  "Metabolizable Protein (MP)": "Metabolizable Protein (MP)",
  "Calcium (absorbable)": "Calcium (absorbable)",
  "Phosphorus (absorbable)": "Phosphorus (absorbable)",
  "kg/d": "kg/d",
  "g/d": "g/d",
  "Mcal/d": "Mcal/d",
};

// Name column takes the rest of the width and wraps; numbers never wrap, so
// all four columns fit a 360-px phone without sideways scrolling.
const GRID = "minmax(0, 1fr) auto auto auto";
const amount = (v: number | null) =>
  v == null ? "—" : (Math.round(v * 100) / 100 || 0).toFixed(2);

export default function NutrientBalanceTable({
  rows,
  t,
}: {
  rows: NutrientBalanceRow[];
  t: (source: string) => string;
}) {
  const text = (s: string) => t(BALANCE_TEXT[s] ?? s);
  const head = "text-xs font-bold text-right";
  return (
    <div role="table" aria-label={t("Nutrient Balance")} className="text-sm">
      <div
        role="row"
        className="grid gap-x-3 pb-2 border-b"
        style={{ gridTemplateColumns: GRID, borderColor: COLORS.americanDiamond }}
      >
        <span
          role="columnheader"
          className="text-xs font-bold"
          style={{ color: COLORS.darkSilver }}
        >
          {t("Parameter")}
        </span>
        <span role="columnheader" className={head} style={{ color: COLORS.darkSilver }}>
          {t("Requirement")}
        </span>
        <span role="columnheader" className={head} style={{ color: COLORS.darkSilver }}>
          {t("Supply")}
        </span>
        <span role="columnheader" className={head} style={{ color: COLORS.darkSilver }}>
          {t("Balance")}
        </span>
      </div>
      {rows.map((row) => {
        const balance = row.balance == null ? null : formatBalance(row.balance);
        return (
          <div
            key={row.key}
            role="row"
            className="grid gap-x-3 items-center py-2.5 border-b last:border-0"
            style={{ gridTemplateColumns: GRID, borderColor: COLORS.americanDiamond }}
          >
            <span role="cell" className="min-w-0">
              <span className="block font-bold" style={{ color: COLORS.raisinBlack }}>
                {text(row.parameter)}
              </span>
              <span className="block text-xs" style={{ color: COLORS.darkSilver }}>
                {text(row.unit)}
              </span>
            </span>
            <span
              role="cell"
              className="text-right whitespace-nowrap tabular-nums"
              style={{ color: COLORS.raisinBlack }}
            >
              {amount(row.requirement)}
            </span>
            <span
              role="cell"
              className="text-right whitespace-nowrap tabular-nums"
              style={{ color: COLORS.raisinBlack }}
            >
              {amount(row.supply)}
            </span>
            <span
              role="cell"
              className="text-right whitespace-nowrap tabular-nums font-bold"
              style={{ color: balance?.color ?? COLORS.darkSilver }}
            >
              {balance?.text ?? "—"}
            </span>
          </div>
        );
      })}
    </div>
  );
}
