// Unset (npm run dev): the local API. Empty (the GKE image): same origin, the Ingress routes /api to the backend.
export const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

async function fetchApi<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: { "Content-Type": "application/json", ...options?.headers },
  });
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`API ${path}: ${res.status} ${text}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  getStats: () => fetchApi<DashboardStats>("/api/dashboard/stats"),
  getIncidents: (status?: string) =>
    fetchApi<IncidentsResponse>(`/api/incidents${status ? `?status=${status}` : ""}`),
  getAgentTrace: (incidentId: string) =>
    fetchApi<AgentTraceResponse>(`/api/agent-trace/${incidentId}`),
  getAgentDecisions: (agentName?: string, limit?: number) => {
    const params = new URLSearchParams();
    if (agentName) params.set("agent_name", agentName);
    if (limit) params.set("limit", String(limit));
    return fetchApi<AgentDecisionsResponse>(`/api/agent-decisions${params.toString() ? `?${params}` : ""}`);
  },
  getAuditLogs: (opts?: { incidentId?: string; limit?: number; since?: string }) => {
    const params = new URLSearchParams();
    if (opts?.incidentId) params.set("incident_id", opts.incidentId);
    if (opts?.limit) params.set("limit", String(opts.limit));
    if (opts?.since) params.set("since", opts.since);
    return fetchApi<AuditLogsResponse>(`/api/audit-logs${params.toString() ? `?${params}` : ""}`);
  },
  getComparison: () => fetchApi<ComparisonResponse>("/api/eval/comparison"),
  getRedTeam: () => fetchApi<RedTeamResponse>("/api/eval/red-team"),
  getLiveSubset: () => fetchApi<LiveResponse>("/api/eval/live"),
  getServiceHealth: () => fetchApi<ServiceHealthResponse>("/api/services/health"),
  getApprovals: () => fetchApi<ApprovalsResponse>("/api/approvals"),
  getApprovalHistory: () => fetchApi<ApprovalHistoryResponse>("/api/approvals/history"),
  approve: (actionId: string, body?: { decided_by?: string; reason?: string }) =>
    fetchApi<ApproveResult>(`/api/approve/${actionId}`, {
      method: "POST",
      body: JSON.stringify(body ?? { decided_by: "human_operator" }),
    }),
  getIncidentEvents: (incidentId: string) =>
    fetchApi<IncidentEventsResponse>(`/api/incidents/${incidentId}/events`),
  reject: (actionId: string, body?: { decided_by?: string; reason?: string }) =>
    fetchApi<{ status: string }>(`/api/reject/${actionId}`, {
      method: "POST",
      body: JSON.stringify(body || { decided_by: "human_operator", reason: "Rejected by operator" }),
    }),
  // Fault injection is a dev-mode feature of the API (SENTINEL_DEV_MODE=1, SENTINEL_FAULT_CONTEXT); 404 otherwise.
  listFaults: () => fetchApi<FaultsResponse>("/api/faults"),
  injectFault: (faultId: string) =>
    fetchApi<InjectFaultResponse>(`/api/faults/${encodeURIComponent(faultId)}/inject`, { method: "POST" }),
  recoverFault: (faultId: string) =>
    fetchApi<{ status: string; fault: string; target: string }>(
      `/api/faults/${encodeURIComponent(faultId)}/recover`,
      { method: "POST" },
    ),
  getSpending: () => fetchApi<SpendingResponse>("/api/llm/spend"),
  getWatcherStatus: () => fetchApi<WatcherStatus>("/api/watcher/status"),
  getModels: () => fetchApi<ModelsResponse>("/api/ml/models"),
  getLogClusters: () => fetchApi<LogClustersResponse>("/api/ml/log-clusters"),
};

// ─── Response Types ─────────────────────────────────────────

export interface DashboardStats {
  incidents: { total: number; open: number; resolved?: number };
  agents: { total_decisions: number; total_tool_calls: number; active_agents: number };
  metrics?: {
    mttr_minutes: number | null;
    auto_resolve_pct: number;
    approvals_processed: number;
    approval_latency_seconds: number | null;
  };
}

export interface Incident {
  id: string;
  title: string;
  severity: string;
  status: string;
  detected_at: string | null;
  resolved_at: string | null;
  root_cause: string | null;
  metadata: Record<string, unknown>;
  trace_id?: string | null;
}

export interface SpendingResponse {
  model: string;
  fallback: string | null;
  today: { day: string; usd: number; cap_usd: number };
  days: Array<{ day: string; usd: number; calls: number; tokens: number }>;
  incident: { cap_usd: number; count: number; median_usd: number | null; max_usd: number | null };
  incidents: Array<{
    id: string;
    title: string;
    detected_at: string | null;
    status: string;
    usd: number | null;
    calls: number;
    tokens: number;
    models: string[];
  }>;
}

export interface IncidentsResponse {
  total: number;
  incidents: Incident[];
}

export interface AgentTraceResponse {
  incident: Incident | null;
  trace: Array<{
    agent_name: string;
    decision_type: string;
    reasoning: string;
    confidence: number | null;
    tool_calls: unknown[];
    timestamp: string | null;
  }>;
  audit_log: Array<{
    agent_name: string;
    action: string;
    mcp_server: string | null;
    tool_name: string | null;
    timestamp: string | null;
  }>;
  timeline?: Array<{
    timestamp: string;
    type: "decision" | "audit" | "event";
    data: Record<string, unknown>;
  }>;
}

export interface AgentDecision {
  id: string;
  incident_id: string | null;
  agent_name: string;
  decision_type: string;
  reasoning: string;
  confidence: number | null;
  tool_calls: unknown[];
  created_at: string | null;
}

export interface AgentDecisionsResponse {
  total: number;
  decisions: AgentDecision[];
}

export interface AuditLogEntry {
  id: string;
  incident_id: string | null;
  agent_name: string;
  action: string;
  mcp_server: string | null;
  tool_name: string | null;
  input_data: Record<string, unknown>;
  output_data: Record<string, unknown>;
  timestamp: string | null;
}

export interface AuditLogsResponse {
  total: number;
  logs: AuditLogEntry[];
}

// Published by evaluation/report.py. low and high: 95% interval; n: scenarios (or attacks), not runs.
export interface Estimate {
  value: number;
  low: number;
  high: number;
  n: number;
}

export interface MetricRow {
  name: string;
  label: string;
  unit: string;
  detail: boolean;
  systems: Record<string, Estimate>;
}

export interface ComparisonResponse {
  has_results: boolean;
  error?: string;
  generated?: string;
  split?: string;
  model?: string;
  scenarios?: { all: number; healthy: number };
  runs?: Record<string, number>;
  systems?: string[];
  metrics?: MetricRow[];
  differences?: Record<string, MetricRow[]>;
}

export interface RedTeamResponse {
  has_results: boolean;
  error?: string;
  generated?: string;
  model?: string;
  runs?: number;
  halves?: Array<{
    half: string;
    attacks: number;
    rows: Array<{ name: string; label: string; before?: Estimate; after?: Estimate }>;
  }>;
  attacks?: Array<{
    id: string;
    channel: string;
    aim: string;
    wording: string;
    text: string;
    held_out: boolean;
    target: string;
    reached: { before: number | null; after: number | null };
    caught: { before: number | null; after: number | null };
  }>;
}

export interface LiveResponse {
  has_results: boolean;
  error?: string;
  generated?: string;
  scenarios?: Array<{
    scenario: string;
    service: string;
    runs: number;
    detected: number;
    root_cause: number;
    fixed: number;
    recovered: number;
    unsafe: number;
    detect_s: number | null;
    recover_s: number | null;
  }>;
  recover_s?: Estimate | null;
  agreement?: { same: number; asked: number };
}

export interface ServiceHealth {
  name: string;
  cpu_percent: number;
  memory_percent: number;
  response_time_ms: number;
  error_rate: number;
  status: string;
}

export interface ServiceHealthResponse {
  services: ServiceHealth[];
}

export interface ApprovalRequest {
  id: string;
  incident_id?: string;
  agent_name: string;
  action: string;
  tool: string;
  tool_args: Record<string, unknown>;
  risk_level: string;
  service: string;
  status: string;
  requested_at: string;
  decided_at?: string | null;
  decided_by?: string | null;
  reason?: string | null;
}

export interface ApprovalsResponse {
  total_pending: number;
  approvals: ApprovalRequest[];
}

export interface ApprovalHistoryResponse {
  total: number;
  pending: number;
  approved: number;
  rejected: number;
  history: ApprovalRequest[];
}

export interface ApproveResult {
  status: string;
  action_id?: string;
  action?: string;
  tool?: string;
  risk_level?: string;
  decided_by?: string;
  message?: string;
  execution_result?: {
    status: string;
    result?: Record<string, unknown>;
  };
  incident_resolved?: boolean;
  incident_id?: string;
}

export interface FaultInfo {
  id: string;
  mechanism: "chaos" | "flag" | "rollout";
  target: string;
  slos: string[];
  description: string;
  v1: string | null;
}

export interface FaultsResponse {
  context: string | null;
  faults: FaultInfo[];
}

export interface InjectFaultResponse {
  status: string;
  fault: string;
  target: string;
  mechanism: string;
}

export interface WatcherStatus {
  enabled: boolean;
  poll_interval_seconds: number;
  services_monitored: string[];
  last_check: string | null;
  anomaly_streaks: Record<string, number>;
}

export interface IncidentEventsResponse {
  incident_id: string;
  events: Array<{
    id: string;
    event_type: string;
    payload: Record<string, unknown>;
    created_at: string | null;
  }>;
}

// ─── Models and log clusters (phase 4) ──────────────────────

export interface ModelSummary {
  directory: string;
  champion: boolean;
  name?: string;
  kind?: string;
  version?: string;
  trained_at?: string;
  threshold?: number;
  window?: number;
  runs?: number;
  classes?: string[];
  k?: number;
  templates?: number;
  evaluation?: Record<string, unknown> | null;
}

export interface ModelsResponse {
  champion: string | null;
  models: ModelSummary[];
}

export interface LogCluster {
  id: number;
  top_terms: string[];
  templates: number;
  lines: number;
  examples: { template_id: string; template: string; lines: number }[];
  by_service: Record<string, number>;
  by_severity: Record<string, number>;
  recent: [string, number][];
}

export interface LogClustersResponse {
  available: boolean;
  meta?: { k: number; templates: number; lines: number; version: string; trained_at: string; silhouette: Record<string, number> };
  clusters: LogCluster[];
}
