import type { Estimate } from "@/lib/api";

export function formatValue(value: number, unit: string): string {
  if (unit === "%") return `${Math.round(value * 100)}%`;
  if (value === 0) return unit === "s" ? "0 s" : unit === "$" ? "$0" : "0";
  if (unit === "$") return `$${value.toFixed(4)}`;
  if (unit === "s") return `${Math.round(value)} s`;
  return Math.abs(value) >= 100 ? Math.round(value).toLocaleString() : value.toFixed(2);
}

/** A measured value with its 95% interval; a rate also as a mark on a 0–100% scale. */
export function EstimateCell({ estimate, unit }: { estimate?: Estimate; unit: string }) {
  if (!estimate) return <span className="text-muted-foreground">–</span>;
  const { value, low, high } = estimate;
  return (
    <div className="min-w-[132px] tabular-nums">
      <span className="font-semibold">{formatValue(value, unit)}</span>{" "}
      <span className="text-[12px] text-muted-foreground">
        {formatValue(low, unit)} to {formatValue(high, unit)}
      </span>
      {unit === "%" && (
        <div className="relative mt-1.5 h-1 rounded bg-muted" aria-hidden>
          <div
            className="absolute h-1 rounded bg-primary/40"
            style={{ left: `${low * 100}%`, width: `${Math.max(1, (high - low) * 100)}%` }}
          />
          <div
            className="absolute -top-[3px] h-2.5 w-[3px] rounded bg-primary"
            style={{ left: `min(${value * 100}%, calc(100% - 3px))` }}
          />
        </div>
      )}
    </div>
  );
}
