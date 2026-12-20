"use client";

import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { api, type EvalStatusResponse, type EvalReportResponse } from "@/lib/api";

export default function EvaluationsPage() {
  const [status, setStatus] = useState<EvalStatusResponse | null>(null);
  const [report, setReport] = useState<EvalReportResponse | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    Promise.all([
      api.getEvalStatus().catch(() => null),
      api.getEvalReport().catch(() => null),
    ])
      .then(([s, r]) => {
        setStatus(s ?? null);
        setReport(r ?? null);
      })
      .finally(() => setLoading(false));
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[400px] text-muted-foreground text-[15px]">
        Loading...
      </div>
    );
  }

  const hasResults = status?.has_results ?? false;
  const scenarios = status?.scenarios ?? [];
  const overallScore = status?.overall_score ?? 0;
  const timestamp = status?.timestamp;
  const scenariosRun = status?.scenarios_run ?? 0;

  return (
    <div className="space-y-8">
      <h1 className="text-page-title">Evaluations</h1>

      {!hasResults && (
        <Card className="border-amber-500/30 bg-amber-950/10">
          <CardContent className="p-6">
            <p className="text-amber-200 font-medium">
              {status?.message ?? status?.error ?? "No live evaluation has been run yet."}
            </p>
            <p className="text-sm text-muted-foreground mt-2 font-mono">
              Run: <code className="bg-slate-800 px-1.5 py-0.5 rounded">docker exec sentinel-backend python -m evaluation.live_eval</code>
            </p>
          </CardContent>
        </Card>
      )}

      {hasResults && (
        <>
          <div className="grid gap-6 md:grid-cols-2">
            <Card>
              <CardHeader>
                <CardTitle>Latest Live Eval</CardTitle>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="flex items-center gap-4 flex-wrap">
                  <div className="text-3xl font-bold">
                    {(overallScore * 100).toFixed(0)}%
                  </div>
                  <Badge variant="secondary">
                    {scenariosRun} scenarios
                  </Badge>
                  {timestamp && (
                    <span className="text-sm text-muted-foreground">
                      {new Date(timestamp).toLocaleString()}
                    </span>
                  )}
                </div>
                {status?.model && (
                  <p className="text-sm text-muted-foreground">Model: {status.model}</p>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle>Scenario Results</CardTitle>
              </CardHeader>
              <CardContent>
                <div className="space-y-3">
                  {scenarios.map((s, i) => (
                    <div
                      key={i}
                      className="flex items-center justify-between p-3 rounded-lg border border-border bg-card/50"
                    >
                      <div>
                        <p className="font-medium text-sm">{s.scenario}</p>
                        <p className="text-xs text-muted-foreground">{s.target}</p>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="text-sm font-semibold">
                          {((s.score ?? 0) * 100).toFixed(0)}%
                        </span>
                        <Badge variant={s.resolution_status === "resolved" ? "default" : "secondary"} className="text-xs">
                          {s.resolution_status ?? "—"}
                        </Badge>
                      </div>
                    </div>
                  ))}
                </div>
              </CardContent>
            </Card>
          </div>

          {report?.has_report && report?.content && (
            <Card>
              <CardHeader>
                <CardTitle>Evaluation Report</CardTitle>
              </CardHeader>
              <CardContent>
                <pre className="text-sm text-muted-foreground whitespace-pre-wrap font-sans max-h-[480px] overflow-y-auto rounded-lg bg-slate-900/50 p-4 border border-border">
                  {report.content}
                </pre>
              </CardContent>
            </Card>
          )}
        </>
      )}
    </div>
  );
}
