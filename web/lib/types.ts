export type Env = {
  aws_cost_estimate?: { metrics_per_poll: number; polls_per_month: number; usd_per_month: number };
  id: string;
  name: string;
  mode: string;
  mutability: string;
  last_error?: string | null;
  multicloud?: { clouds: string[]; resources: Record<string, number>; cross_cloud_edges: number; errors: Record<string, string> };
  config?: { aws?: { region: string; profile?: string | null; actions_profile?: string | null; terraform?: boolean } } & Record<string, unknown>;
  scenario_id: string;
  seed: number;
  auto_remediate: boolean;
  status: string;
  sim_time: string | null;
  running: boolean;
  tick: number | null;
  ticks_per_second: number | null;
  duration_ticks: number | null;
  scenario: { id: string; title: string; description: string; onset_tick: number; has_fault: boolean } | null;
};

export type Incident = {
  id: string;
  env_id: string;
  title: string;
  status: string;
  severity: string;
  onset: string;
  detected_at: string;
  updated_at: string;
  resolved_at: string | null;
  root_node_key: string | null;
  fault_class: string | null;
  affected: string[];
  summary: string;
  attempts: number;
  confirmed_root_key: string | null;
  details?: Record<string, unknown>;
};

export type Evidence = { id: string; kind: string; node_key: string | null; summary: string; source: string; origin: string; ts: string; data: Record<string, unknown> };

export type Hypothesis = {
  id: string;
  rank: number;
  node_key: string;
  fault_class: string;
  score: number;
  components: Record<string, number>;
  description: string;
  supporting: string[];
  contradicting: string[];
  tests: string[];
  status: string;
};

export type PlanOption = {
  id: string;
  rank: number;
  action: { id: string; params: Record<string, unknown> };
  expected: { improvement?: number; interval?: number[]; time_to_recover_s?: number | null; durable?: boolean; rationale?: string[]; curve?: { t_s: number; deficit: number }[]; note?: string };
  utility: number;
  risk: number;
  cost_delta_per_hour: number;
  reversible: boolean;
  level: number;
  policy: { decision?: string; level?: number; reasons?: string[] };
  status: string;
};

export type LedgerEvent = { id: number; type: string; actor: string; payload: Record<string, unknown>; sim_time: string | null; created_at: string; incident_id: string | null; env_id: string | null };
