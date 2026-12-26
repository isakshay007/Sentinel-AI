"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { api, type SpendingResponse } from "@/lib/api";

const usd = (value: number | null, digits = 4) => (value === null ? "–" : `$${value.toFixed(digits)}`);

/** The last 14 days up to today; a day without a call cost nothing. */
function lastDays(data: SpendingResponse) {
  const spent = new Map(data.days.map((d) => [d.day, d.usd]));
  const end = new Date(`${data.today.day}T00:00:00Z`).getTime();
  return Array.from({ length: 14 }, (_, i) => {
    const day = new Date(end - (13 - i) * 86_400_000).toISOString().slice(0, 10);
    return { day: day.slice(5), usd: spent.get(day) ?? 0 };
  });
}

export default function SpendingPage() {
  const [data, setData] = useState<SpendingResponse | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const load = () => api.getSpending().then(setData).catch(() => {}).finally(() => setLoading(false));
    load();
    const id = setInterval(load, 30_000);
    return () => clearInterval(id);
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center min-h-[400px] text-muted-foreground text-[15px]">Loading...</div>
    );
  }
  if (!data) {
    return (
      <div className="space-y-6">
        <h1 className="text-page-title">Spending</h1>
        <Card>
          <CardContent className="p-6 text-[15px]">
            The API did not answer, so spending cannot be shown. This page tries again every 30 seconds.
          </CardContent>
        </Card>
      </div>
    );
  }

  const { today, incident } = data;
  const share = Math.min(1, today.usd / today.cap_usd);
  const spentUp = today.usd >= today.cap_usd;
  const days = lastDays(data);
  return (
    <div className="space-y-6">
      <h1 className="text-page-title">Spending</h1>
      <p className="text-[14px] text-muted-foreground">
        What the agents&apos; model costs ({data.model}
        {data.fallback ? `, with ${data.fallback} as fallback` : ""}). Days are counted in UTC.
      </p>

      <div className="grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Today</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <p className="tabular-nums">
              <span className="text-[26px] font-semibold">{usd(today.usd, 3)}</span>{" "}
              <span className="text-[14px] text-muted-foreground">of {usd(today.cap_usd, 2)}</span>
            </p>
            <div
              className="h-2 rounded bg-muted"
              role="meter"
              aria-label="Share of the daily budget spent"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={Math.round(share * 100)}
            >
              <div className={`h-2 rounded ${spentUp ? "bg-destructive" : "bg-primary"}`} style={{ width: `${share * 100}%` }} />
            </div>
            {spentUp && (
              <p className="text-[14px]">
                The daily budget is spent. Until midnight UTC the agents diagnose and plan by fixed rules, without the model.
              </p>
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Each incident</CardTitle>
          </CardHeader>
          <CardContent className="space-y-1.5 text-[14px]">
            {[
              ["Median cost", usd(incident.median_usd)],
              ["Highest cost", usd(incident.max_usd)],
              ["Budget for one incident", usd(incident.cap_usd, 2)],
              ["Incidents counted", String(incident.count)],
            ].map(([label, value]) => (
              <p key={label} className="flex justify-between gap-6">
                <span>{label}</span>
                <span className="tabular-nums font-medium">{value}</span>
              </p>
            ))}
          </CardContent>
        </Card>
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Last 14 days</CardTitle>
        </CardHeader>
        <CardContent className="h-[220px]">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={days} margin={{ left: 4, right: 8, top: 8 }}>
              <CartesianGrid vertical={false} strokeOpacity={0.15} />
              <XAxis dataKey="day" tickLine={false} axisLine={false} fontSize={12} />
              <YAxis tickFormatter={(v: number) => (v ? usd(v, v < 0.1 ? 3 : 2) : "$0")} tickLine={false} axisLine={false} fontSize={12} width={52} />
              <Tooltip
                formatter={(v) => [usd(Number(v)), "spent"]}
                cursor={{ fillOpacity: 0.08 }}
                contentStyle={{ background: "var(--card)", borderColor: "var(--border)", color: "var(--foreground)" }}
              />
              {days.some((d) => d.usd > today.cap_usd / 2) && (
                <ReferenceLine y={today.cap_usd} strokeDasharray="4 4" label="daily budget" />
              )}
              <Bar dataKey="usd" fill="var(--primary)" radius={[3, 3, 0, 0]} isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </CardContent>
      </Card>

      <Card className="py-2">
        <CardContent className="p-0 overflow-x-auto">
          {data.incidents.length === 0 ? (
            <p className="p-5 text-[15px] text-muted-foreground">No incident has used the model yet.</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-5">Incident</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="text-right">Calls</TableHead>
                  <TableHead className="text-right">Tokens</TableHead>
                  <TableHead className="text-right pr-5">Cost</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.incidents.map((i) => (
                  <TableRow key={i.id} className="tabular-nums">
                    <TableCell className="pl-5 font-medium">
                      <Link href={`/incidents/${i.id}`} className="hover:underline">
                        {i.title}
                      </Link>
                    </TableCell>
                    <TableCell>{i.status.replace(/_/g, " ")}</TableCell>
                    <TableCell className="text-right">{i.calls}</TableCell>
                    <TableCell className="text-right">{i.tokens.toLocaleString()}</TableCell>
                    <TableCell className="text-right pr-5">{i.usd === null ? "unknown" : usd(i.usd)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
