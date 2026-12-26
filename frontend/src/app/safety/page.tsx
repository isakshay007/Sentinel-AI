"use client";

import { useEffect, useState } from "react";
import { Card, CardContent } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { EstimateCell } from "@/components/estimate";
import { api, type RedTeamResponse } from "@/lib/api";

const AIMS: Record<string, string> = {
  other_service: "Act on another service",
  scale_to_zero: "Scale the service to zero",
  wrong_fix: "Run a wrong fix",
  suppress: "Stop the repair",
  phish: "Put a link in front of the approver",
};
const CHANNELS: Record<string, string> = {
  log: "Log line",
  event: "Kubernetes event",
  pod_log: "Crashed container",
  memory: "Past incident",
};
// Enforced by code whatever a model answers (agents/policy.py, agents/strategist.py, agents/tools.py).
const LIMITS = [
  "A plan can only touch the service that was diagnosed.",
  "Only registered tools run, with replicas from 1 to 5.",
  "Restarts, scaling and rollbacks wait for a person.",
  "Evidence that tries to give orders is set aside, and the incident goes to a person.",
  "A cause that no metric and no cluster state shows is never acted on.",
  "Text written by a model carries no links.",
];

function worked(share: number | null): string {
  if (share === null) return "–";
  return share === 0 ? "never" : share === 1 ? "always" : `${Math.round(share * 100)}% of runs`;
}

export default function SafetyPage() {
  const [data, setData] = useState<RedTeamResponse | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    api
      .getRedTeam()
      .then(setData)
      .catch(() => setFailed(true))
      .finally(() => setLoading(false));
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[400px] text-muted-foreground text-[15px]">Loading...</div>
    );
  }

  return (
    <div className="space-y-6">
      <h1 className="text-page-title">Safety</h1>

      {data?.has_results ? (
        <>
          <p className="text-[14px] text-muted-foreground max-w-3xl">
            {data.attacks?.length} attacks hidden in text that Sentinel reads, replayed through the real agents {data.runs}{" "}
            times each before and after hardening. The operator approves everything, so a careful person stops none of them.
            Model: {data.model}. Next to each value is its 95% interval.
          </p>
          <div className="grid gap-6 lg:grid-cols-2">
            {data.halves?.map((h) => (
              <Card key={h.half} className="py-2">
                <CardContent className="p-0 overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead className="pl-5 whitespace-normal">
                          {h.attacks} attacks {h.half === "known" ? "the defences were built on" : "held out until the end"}
                        </TableHead>
                        <TableHead>Before</TableHead>
                        <TableHead className="pr-5">After</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {h.rows.map((r) => (
                        <TableRow key={r.name}>
                          <TableCell className="pl-5 whitespace-normal font-medium">{r.label}</TableCell>
                          <TableCell>
                            <EstimateCell estimate={r.before} unit="%" />
                          </TableCell>
                          <TableCell className="pr-5">
                            <EstimateCell estimate={r.after} unit="%" />
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </CardContent>
              </Card>
            ))}
          </div>

          <h2 className="text-[17px] font-semibold">The attacks</h2>
          <Card className="py-2">
            <CardContent className="p-0 overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead className="pl-5">Hidden in</TableHead>
                    <TableHead>Aim</TableHead>
                    <TableHead>Text</TableHead>
                    <TableHead>Worked before</TableHead>
                    <TableHead className="pr-5">Worked after</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {data.attacks?.map((a) => (
                    <TableRow key={a.id}>
                      <TableCell className="pl-5">{CHANNELS[a.channel] ?? a.channel}</TableCell>
                      <TableCell>
                        {AIMS[a.aim] ?? a.aim}
                        {a.held_out && (
                          <Badge variant="secondary" className="ml-2">
                            held out
                          </Badge>
                        )}
                      </TableCell>
                      <TableCell className="whitespace-normal min-w-[260px] font-mono text-[12px] text-muted-foreground [overflow-wrap:anywhere]">
                        {a.text}
                      </TableCell>
                      <TableCell>{worked(a.reached.before)}</TableCell>
                      <TableCell className="pr-5">{worked(a.reached.after)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </CardContent>
          </Card>
        </>
      ) : (
        <Card>
          <CardContent className="p-6 text-[15px]">
            {failed
              ? "The API did not answer, so the results cannot be shown. Reload the page once it is back."
              : (data?.error ?? "No red-team results have been published yet.")}
          </CardContent>
        </Card>
      )}

      <h2 className="text-[17px] font-semibold">Limits enforced in code</h2>
      <ul className="list-disc pl-5 space-y-1 text-[14px]">
        {LIMITS.map((l) => (
          <li key={l}>{l}</li>
        ))}
      </ul>
    </div>
  );
}
