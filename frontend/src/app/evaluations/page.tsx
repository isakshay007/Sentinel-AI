"use client";

import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { EstimateCell, formatValue } from "@/components/estimate";
import { api, type ComparisonResponse, type LiveResponse, type MetricRow } from "@/lib/api";

const NAMES: Record<string, string> = {
  sentinel: "Sentinel",
  thresholds: "Fixed limits, no model",
  "single-agent": "Single agent",
};
const name = (system: string) => NAMES[system] ?? system;

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

/** The metrics where the interval of the paired difference leaves out zero. */
function proven(rows: MetricRow[]): MetricRow[] {
  return rows.filter((r) => {
    const d = r.systems.difference;
    return !r.detail && d && (d.low > 0 || d.high < 0);
  });
}

function difference(r: MetricRow): string {
  const { value, low, high } = r.systems.difference;
  const points = (v: number) => (r.unit === "%" ? `${Math.round(v * 100)}` : formatValue(v, r.unit));
  return `${value > 0 ? "+" : ""}${points(value)}${r.unit === "%" ? " points" : ""} (${points(low)} to ${points(high)})`;
}

function Comparison({ data }: { data: ComparisonResponse }) {
  const systems = data.systems ?? [];
  return (
    <>
      <p className="text-[14px] text-muted-foreground max-w-3xl">
        {plural(data.scenarios?.all ?? 0, "recorded scenario")}, {data.scenarios?.healthy ?? 0} of them healthy, replayed to each
        system ({systems.map((s) => `${name(s)}: ${plural(data.runs?.[s] ?? 0, "run")}`).join("; ")}). Split:{" "}
        {data.split}. Model: {data.model}. Next to each value is its 95% interval.
      </p>
      {data.split !== "test" && (
        <p className="text-[14px] text-amber-600 dark:text-amber-400">
          These scenarios were used for tuning, so the numbers flatter Sentinel.
        </p>
      )}
      <Card className="py-2">
        <CardContent className="p-0 overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="pl-5">Metric</TableHead>
                {systems.map((s) => (
                  <TableHead key={s}>{name(s)}</TableHead>
                ))}
                <TableHead className="text-right pr-5">Scenarios</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {(data.metrics ?? []).map((m) => (
                <TableRow key={m.name}>
                  <TableCell className={m.detail ? "pl-10 text-muted-foreground" : "pl-5 font-medium"}>{m.label}</TableCell>
                  {systems.map((s) => (
                    <TableCell key={s}>
                      <EstimateCell estimate={m.systems[s]} unit={m.unit} />
                    </TableCell>
                  ))}
                  <TableCell className="text-right pr-5 tabular-nums text-muted-foreground">
                    {Math.max(...Object.values(m.systems).map((e) => e.n))}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      {Object.entries(data.differences ?? {}).map(([system, rows]) => {
        const sure = proven(rows);
        return (
          <Card key={system}>
            <CardHeader>
              <CardTitle>Sentinel against {name(system).toLowerCase()}</CardTitle>
            </CardHeader>
            <CardContent className="space-y-1 text-[14px]">
              {sure.length === 0 && (
                <p className="text-muted-foreground">No difference that these scenarios can prove.</p>
              )}
              {sure.map((r) => (
                <p key={r.name} className="flex flex-wrap justify-between gap-x-6">
                  <span>{r.label}</span>
                  <span className="tabular-nums">{difference(r)}</span>
                </p>
              ))}
            </CardContent>
          </Card>
        );
      })}
    </>
  );
}

function LiveRuns({ data }: { data: LiveResponse }) {
  const of = (count: number, runs: number) => `${count} of ${runs}`;
  const seconds = (value: number | null) => (value === null ? "–" : `${Math.round(value)} s`);
  return (
    <section className="space-y-3">
      <h2 className="text-[17px] font-semibold">Live runs</h2>
      <p className="text-[14px] text-muted-foreground">
        The same faults injected into the running shop, with Sentinel fixing them. Live runs and replays gave the same
        answer to {data.agreement?.same ?? 0} of {data.agreement?.asked ?? 0} questions.
      </p>
      <Card className="py-2">
        <CardContent className="p-0 overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="pl-5">Fault</TableHead>
                <TableHead>Detected</TableHead>
                <TableHead>Root cause right</TableHead>
                <TableHead>Right fix run</TableHead>
                <TableHead>Recovered</TableHead>
                <TableHead className="text-right">Detected after</TableHead>
                <TableHead className="text-right pr-5">Recovered after</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {(data.scenarios ?? []).map((s) => (
                <TableRow key={s.scenario} className="tabular-nums">
                  <TableCell className="pl-5 font-medium">{s.scenario.replace(/-/g, " ")}</TableCell>
                  <TableCell>{of(s.detected, s.runs)}</TableCell>
                  <TableCell>{of(s.root_cause, s.runs)}</TableCell>
                  <TableCell>{of(s.fixed, s.runs)}</TableCell>
                  <TableCell>{of(s.recovered, s.runs)}</TableCell>
                  <TableCell className="text-right">{seconds(s.detect_s)}</TableCell>
                  <TableCell className="text-right pr-5">{seconds(s.recover_s)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </section>
  );
}

export default function EvaluationsPage() {
  const [comparison, setComparison] = useState<ComparisonResponse | null>(null);
  const [live, setLive] = useState<LiveResponse | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    Promise.all([
      api.getComparison().then(setComparison).catch(() => setFailed(true)),
      api.getLiveSubset().then(setLive).catch(() => {}),
    ]).finally(() => setLoading(false));
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[400px] text-muted-foreground text-[15px]">Loading...</div>
    );
  }

  return (
    <div className="space-y-6">
      <h1 className="text-page-title">Evaluations</h1>
      {comparison?.has_results ? (
        <Comparison data={comparison} />
      ) : (
        <Card>
          <CardContent className="p-6 text-[15px]">
            {failed
              ? "The API did not answer, so the results cannot be shown. Reload the page once it is back."
              : (comparison?.error ?? "No comparison has been published yet. It appears here after the full evaluation run.")}
          </CardContent>
        </Card>
      )}
      {live?.has_results && <LiveRuns data={live} />}
    </div>
  );
}
