"use client";

import { useEffect, useState } from "react";
import { Line, LineChart, ResponsiveContainer, Tooltip } from "recharts";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { api, type LogClustersResponse, type ModelSummary, type ModelsResponse } from "@/lib/api";

const card = "shadow-[0_1px_2px_rgba(0,0,0,0.05)] border-[#E5E7EB]";

// The headline numbers of each kind of model's evaluation, as the trainers write them (ml/train/).
function headline(m: ModelSummary): string[] {
  const e = (m.evaluation ?? {}) as Record<string, number | string | null | undefined>;
  const pct = (v: unknown) => (typeof v === "number" ? `${Math.round(v * 100)}%` : "–");
  switch (m.kind) {
    case "iforest":
    case "lstm":
      return [
        `detects ${pct(e.detection_rate)} of ${e.runs ?? "?"} fault runs`,
        `median ${e.median_delay_min ?? "–"} min to detect`,
        `${e.false_alarms_per_day ?? "–"} false alarms / service-day`,
      ];
    case "incident_type":
      return [
        `run accuracy ${pct(e.run_accuracy)} (majority class ${pct(e.majority_minute_accuracy)})`,
        `macro F1 ${e.minute_macro_f1 ?? "–"} over ${e.runs ?? "?"} runs`,
      ];
    case "recovery":
      return [`MAE ${e.mae_s ?? "–"} s (median guess ${e.median_baseline_mae_s ?? "–"} s)`, `${e.scenarios ?? "?"} scenarios`];
    case "log_clusters":
      return [`k = ${m.k}`, `${m.templates} templates`];
    default:
      return [];
  }
}

export default function ModelsPage() {
  const [models, setModels] = useState<ModelsResponse | null>(null);
  const [clusters, setClusters] = useState<LogClustersResponse | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    Promise.all([api.getModels().then(setModels), api.getLogClusters().then(setClusters)])
      .catch(() => {})
      .finally(() => setLoading(false));
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[400px] text-muted-foreground text-[15px]">
        Loading...
      </div>
    );
  }

  return (
    <div className="space-y-8">
      <h1 className="text-page-title">Models</h1>

      <Card className={card}>
        <CardHeader>
          <CardTitle>Trained models</CardTitle>
        </CardHeader>
        <CardContent className="p-5 space-y-3">
          {(models?.models ?? []).length === 0 && (
            <p className="text-[15px] text-muted-foreground">No trained models in this deployment.</p>
          )}
          {(models?.models ?? []).map((m) => (
            <div key={m.directory} className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b last:border-0 pb-3">
              <span className="font-medium text-[15px] w-36">{m.directory}</span>
              {m.champion && <Badge className="bg-emerald-600 hover:bg-emerald-600">champion</Badge>}
              <span className="text-[13px] text-muted-foreground">
                {m.kind} · version {m.version ?? "–"}
                {m.threshold !== undefined ? ` · threshold ${m.threshold.toFixed(3)}` : ""}
              </span>
              <span className="text-[13px] basis-full">{headline(m).join(" · ")}</span>
            </div>
          ))}
        </CardContent>
      </Card>

      <div className="space-y-3">
        <h2 className="text-[17px] font-semibold">Log clusters</h2>
        {!clusters?.available ? (
          <p className="text-[15px] text-muted-foreground">No log clusters yet: they come from the training pipeline.</p>
        ) : (
          <>
            <p className="text-[13px] text-muted-foreground">
              k-means over TF-IDF of {clusters.meta?.templates} Drain3 templates ({clusters.meta?.lines.toLocaleString()} log
              lines), k = {clusters.meta?.k}, version {clusters.meta?.version}.
            </p>
            <div className="grid gap-4 md:grid-cols-2">
              {clusters.clusters.map((c) => {
                const services = Object.entries(c.by_service);
                const top = Math.max(1, ...services.map(([, n]) => n));
                return (
                  <Card key={c.id} className={card}>
                    <CardHeader className="pb-2">
                      <CardTitle className="flex flex-wrap items-center gap-1.5 text-[15px]">
                        {c.top_terms.map((t) => (
                          <Badge key={t} variant="secondary">
                            {t}
                          </Badge>
                        ))}
                        <span className="ml-auto text-[13px] font-normal text-muted-foreground">
                          {c.lines.toLocaleString()} lines · {c.templates} templates
                        </span>
                      </CardTitle>
                    </CardHeader>
                    <CardContent className="space-y-3 p-5 pt-0">
                      <div className="h-12">
                        <ResponsiveContainer width="100%" height="100%">
                          <LineChart data={c.recent.map(([ts, n]) => ({ ts: ts.slice(11, 16), n }))}>
                            <Tooltip formatter={(v) => [v, "lines"]} labelFormatter={(l) => `${l} UTC`} />
                            <Line type="monotone" dataKey="n" stroke="currentColor" dot={false} strokeWidth={1.5} />
                          </LineChart>
                        </ResponsiveContainer>
                      </div>
                      <div className="space-y-1">
                        {services.slice(0, 5).map(([service, n]) => (
                          <div key={service} className="flex items-center gap-2 text-[13px]">
                            <span className="w-28 truncate">{service}</span>
                            <div className="h-2 rounded bg-primary/70" style={{ width: `${(n / top) * 60}%` }} />
                            <span className="text-muted-foreground">{n.toLocaleString()}</span>
                          </div>
                        ))}
                      </div>
                      <ul className="space-y-1">
                        {c.examples.map((e) => (
                          <li key={e.template_id} className="font-mono text-[12px] text-muted-foreground truncate" title={e.template}>
                            {e.template}
                          </li>
                        ))}
                      </ul>
                    </CardContent>
                  </Card>
                );
              })}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
