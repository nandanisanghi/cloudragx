"use client";

import { Fragment, useState } from "react";
import { Badge, Button, Card, Empty, ErrorNote, fmtTime } from "@/components/ui";
import { api, post } from "@/lib/api";
import { useEnv } from "@/lib/env-context";
import { usePoll } from "@/lib/hooks";

type User = { id: string; email: string; name: string; role: string; active: boolean };
type Sys = { version: string; telemetry_backend: string; database: string; llm: { configured: boolean; model: string | null; fallback: string }; real_actions_enabled: boolean; modes: Record<string, string> };
type Audit = { id: number; actor: string; action: string; target: string; created_at: string; details: Record<string, unknown> };

export default function SettingsPage() {
  const { env, reload, setEnvId } = useEnv();
  const [kc, setKc] = useState({ name: "kind-shop", kubeconfig: "", namespaces: "shop" });
  const [aw, setAw] = useState({ name: "aws", region: "us-east-1", profile: "cloudragx-readonly", terraform: "" });
  const [ap, setAp] = useState("cloudragx-actions");
  const [mc, setMc] = useState({ name: "multi-cloud", region: "us-east-1", profile: "cloudragx-readonly", subscription: "", groups: "", project: "", links: "" });
  const awsEnv = env?.mode === "observed" && env.config?.aws ? env : null;
  const me = usePoll<User>("/auth/me", 0);
  const isAdmin = me.data?.role === "admin";
  const sys = usePoll<Sys>("/system", 0);
  const users = usePoll<User[]>(isAdmin ? "/auth/users" : null, 0, [isAdmin]);
  const policy = usePoll<{ rules: Record<string, unknown>; levels: Record<string, string> }>("/policies", 0);
  const audit = usePoll<Audit[]>(isAdmin ? "/audit?limit=100" : null, 10000, [isAdmin]);
  const [err, setErr] = useState<string | null>(null);
  const [nu, setNu] = useState({ email: "", password: "", role: "responder", name: "" });
  const [rules, setRules] = useState<string>("");

  async function run(fn: () => Promise<unknown>) {
    setErr(null);
    try {
      await fn();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    }
  }

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-semibold">Security &amp; Settings</h1>
      <ErrorNote error={err} />
      <div className="grid gap-4 lg:grid-cols-2">
        <Card title="System">
          {sys.data && (
            <dl className="grid grid-cols-2 gap-y-1 text-sm">
              <dt className="text-muted">Database</dt><dd>{sys.data.database}</dd>
              <dt className="text-muted">Telemetry store</dt><dd>{sys.data.telemetry_backend}</dd>
              <dt className="text-muted">LLM investigator</dt><dd>{sys.data.llm.configured ? <Badge tone="ok">{sys.data.llm.model}</Badge> : <Badge>not configured → {sys.data.llm.fallback}</Badge>}</dd>
              <dt className="text-muted">Real infrastructure actions</dt><dd>{sys.data.real_actions_enabled ? <Badge tone="bad">ENABLED</Badge> : <Badge tone="ok">disabled</Badge>}</dd>
              {Object.entries(sys.data.modes).map(([k, v]) => <Fragment key={k}><dt className="text-muted">{k}</dt><dd className="text-xs">{v}</dd></Fragment>)}
            </dl>
          )}
        </Card>
        <Card title="Signed in">
          <div className="text-sm">{me.data?.email} <Badge tone="info">{me.data?.role}</Badge></div>
          {env && isAdmin && (
            <div className="mt-3 flex items-center gap-2 text-sm">
              <span>Auto-remediation for <b>{env.name}</b>:</span>
              <Button onClick={() => run(async () => { await api(`/environments/${env.id}`, { method: "PATCH", body: JSON.stringify({ auto_remediate: !env.auto_remediate }) }); await reload(); })}>
                {env.auto_remediate ? "on (L3) — turn off" : "off — turn on"}
              </Button>
            </div>
          )}
        </Card>
      </div>
      <Card title="Execution policy" actions={isAdmin && <Button onClick={() => run(async () => { await api("/policies", { method: "PUT", body: JSON.stringify({ rules: JSON.parse(rules || JSON.stringify(policy.data?.rules)) }) }); policy.refresh(); })}>Save</Button>}>
        <div className="grid gap-4 lg:grid-cols-2">
          <textarea defaultValue={JSON.stringify(policy.data?.rules ?? {}, null, 2)} key={JSON.stringify(policy.data?.rules)} onChange={(e) => setRules(e.target.value)} readOnly={!isAdmin} rows={10} className="w-full rounded border border-line bg-panel-2 p-2 font-mono text-xs" />
          <ul className="space-y-1 text-sm">{policy.data && Object.entries(policy.data.levels).map(([k, v]) => <li key={k}><Badge tone="info">{k}</Badge> {v}</li>)}</ul>
        </div>
      </Card>
      {isAdmin ? (
        <div className="grid gap-4 lg:grid-cols-2">
          <Card title="Users & roles">
            <ul className="mb-3 space-y-1 text-sm">{users.data?.map((u) => <li key={u.id} className="flex justify-between"><span>{u.email}</span><Badge>{u.role}</Badge></li>)}</ul>
            <div className="flex flex-wrap gap-2 text-sm">
              <input placeholder="email" value={nu.email} onChange={(e) => setNu({ ...nu, email: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="password (10+)" type="password" value={nu.password} onChange={(e) => setNu({ ...nu, password: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <select value={nu.role} onChange={(e) => setNu({ ...nu, role: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1"><option>viewer</option><option>responder</option><option>admin</option></select>
              <Button onClick={() => run(async () => { await post("/auth/users", nu); setNu({ email: "", password: "", role: "responder", name: "" }); users.refresh(); })}>Add user</Button>
            </div>
          </Card>
          <Card title="Audit log">
            <ul className="max-h-80 space-y-1 overflow-auto text-xs">{audit.data?.map((a) => (
              <li key={a.id} className="flex gap-2"><span className="w-16 shrink-0 text-muted">{fmtTime(a.created_at)}</span><span><b>{a.action}</b> {a.target} <span className="text-muted">by {a.actor}</span></span></li>
            ))}</ul>
          </Card>
        </div>
      ) : <Empty>User management and the audit log require the admin role.</Empty>}
      <Card title="Connect a Kubernetes cluster (read-only)" actions={<Badge tone="ok">get / list / watch only</Badge>}>
        <div className="space-y-3 text-sm">
          <p className="text-muted">Creates an <b>observed</b> environment. The twin is built from Deployments, StatefulSets, Pods,
            Nodes and Services; telemetry comes from kubelet stats, pod status, Warning events and each pod&apos;s Prometheus
            <code> /metrics</code>. CloudRAG X diagnoses and recommends but never changes the cluster: observed environments are
            read-only. Use a read-only identity (<code>deploy/kind/rbac-reader.yaml</code>).</p>
          {isAdmin ? (
            <div className="grid gap-2 md:grid-cols-[1fr_1fr_1fr_auto]">
              <input placeholder="name" value={kc.name} onChange={(e) => setKc({ ...kc, name: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="kubeconfig path on the API host" value={kc.kubeconfig} onChange={(e) => setKc({ ...kc, kubeconfig: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="namespaces (comma-separated)" value={kc.namespaces} onChange={(e) => setKc({ ...kc, namespaces: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <Button variant="primary" onClick={() => run(async () => {
                const e = await post<{ id: string }>("/environments", { name: kc.name || "kubernetes", mode: "observed",
                  kubernetes: { kubeconfig: kc.kubeconfig || null, namespaces: kc.namespaces.split(",").map((x) => x.trim()).filter(Boolean) } });
                await reload();
                setEnvId(e.id);
              })}>Connect</Button>
            </div>
          ) : <Empty>Connecting a cluster requires the admin role.</Empty>}
          <p className="text-xs text-muted">Real environments are denied all remediation unless <code>CLOUDRAGX_ALLOW_REAL_ACTIONS=true</code> <i>and</i> the environment is marked mutable.</p>
        </div>
      </Card>
      <Card title="Connect an AWS account (read-only)" actions={<Badge tone="ok">Describe / List / Get only</Badge>}>
        <div className="space-y-3 text-sm">
          <p className="text-muted">One region per environment. Discovers load balancers, Auto Scaling groups, EC2, RDS, ElastiCache,
            Lambda and SQS; reads CloudWatch metrics (3 h backfill, then every minute), CloudTrail write events and alarms.
            Credentials come from the API host&apos;s AWS profile; nothing secret is sent or stored. Use the IAM policy in
            <code> docs/aws.md</code>. CloudWatch <code>GetMetricData</code> is billed per metric: the estimate is shown after connecting.</p>
          {isAdmin ? (
            <div className="grid gap-2 md:grid-cols-[1fr_1fr_1fr_1fr_auto]">
              <input placeholder="name" value={aw.name} onChange={(e) => setAw({ ...aw, name: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="region (e.g. us-east-1)" value={aw.region} onChange={(e) => setAw({ ...aw, region: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="read-only AWS profile on the API host" value={aw.profile} onChange={(e) => setAw({ ...aw, profile: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="Terraform state path (optional)" value={aw.terraform} onChange={(e) => setAw({ ...aw, terraform: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <Button variant="primary" onClick={() => run(async () => {
                const e = await post<{ id: string }>("/environments", { name: aw.name || "aws", mode: "observed",
                  aws: { region: aw.region.trim(), profile: aw.profile.trim() || null, terraform_state: aw.terraform.trim() || null } });
                await reload();
                setEnvId(e.id);
              })}>Connect</Button>
            </div>
          ) : <Empty>Connecting an account requires the admin role.</Empty>}
          {env?.aws_cost_estimate && (
            <p className="text-xs text-muted">Current environment: {env.aws_cost_estimate.metrics_per_poll} metrics per poll ≈
              <b> ${env.aws_cost_estimate.usd_per_month}/month</b> in CloudWatch API charges (estimate, list price).</p>
          )}
          {awsEnv?.last_error && <p className="text-xs text-bad">Last collection error: {awsEnv.last_error}</p>}
        </div>
      </Card>
      <Card title="Connect several clouds as one environment (multi-cloud)" actions={<Badge tone="ok">read-only on every cloud</Badge>}>
        <div className="space-y-3 text-sm">
          <p className="text-muted">One digital twin across AWS, Azure and Google Cloud. Fill in any two or three. Each node is tagged with its
            cloud; cross-cloud edges come from host names (an AWS Lambda pointing at <code>orders.database.windows.net</code>),
            <code> cloudragx:depends-on</code> tags and the optional links below. Credentials come from the API host:
            AWS profile, <code>az login</code> (Reader + Monitoring Reader) and <code>gcloud auth application-default login</code>
            (Asset, Monitoring and Logs Viewer). Install the SDKs with <code>uv sync --extra azure --extra gcp</code>.
            Approved fixes run on AWS resources only; Azure and Google Cloud stay recommend-only. See <code>docs/multicloud.md</code>.</p>
          {isAdmin ? (
            <div className="grid gap-2 md:grid-cols-3">
              <input placeholder="name" value={mc.name} onChange={(e) => setMc({ ...mc, name: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="AWS region (blank = no AWS)" value={mc.region} onChange={(e) => setMc({ ...mc, region: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="AWS read-only profile" value={mc.profile} onChange={(e) => setMc({ ...mc, profile: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="Azure subscription id (blank = no Azure)" value={mc.subscription} onChange={(e) => setMc({ ...mc, subscription: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="Azure resource groups (comma-separated, optional)" value={mc.groups} onChange={(e) => setMc({ ...mc, groups: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="GCP project id (blank = no GCP)" value={mc.project} onChange={(e) => setMc({ ...mc, project: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1" />
              <input placeholder="links: src>dst, src>dst (optional)" value={mc.links} onChange={(e) => setMc({ ...mc, links: e.target.value })} className="rounded border border-line bg-panel-2 px-2 py-1 md:col-span-2" />
              <Button variant="primary" onClick={() => run(async () => {
                const body: Record<string, unknown> = { name: mc.name || "multi-cloud", mode: "observed" };
                if (mc.region.trim()) body.aws = { region: mc.region.trim(), profile: mc.profile.trim() || null };
                if (mc.subscription.trim()) body.azure = { subscription_id: mc.subscription.trim(), resource_groups: mc.groups.split(",").map((x) => x.trim()).filter(Boolean) };
                if (mc.project.trim()) body.gcp = { project_id: mc.project.trim() };
                body.links = mc.links.split(",").map((x) => x.split(">").map((y) => y.trim())).filter((x) => x.length === 2 && x[0] && x[1]).map(([src, dst]) => ({ src, dst }));
                const e = await post<{ id: string }>("/environments", body);
                await reload();
                setEnvId(e.id);
              })}>Connect clouds</Button>
            </div>
          ) : <Empty>Connecting clouds requires the admin role.</Empty>}
          {env?.multicloud && (
            <p className="text-xs text-muted">Current environment: {Object.entries(env.multicloud.resources).map(([c, n]) => `${n} on ${c.toUpperCase()}`).join(" · ")}
              {" · "}{env.multicloud.cross_cloud_edges} cross-cloud dependencies
              {Object.keys(env.multicloud.errors).length > 0 && <span className="text-bad"> · problems: {Object.entries(env.multicloud.errors).map(([k, v]) => `${k} ${v}`).join("; ")}</span>}</p>
          )}
        </div>
      </Card>
      <Card title="Approved fixes on AWS" actions={awsEnv ? (awsEnv.mutability === "mutable" ? <Badge tone="bad">fixes ON</Badge> : <Badge tone="ok">recommend only</Badge>) : null}>
        <div className="space-y-3 text-sm">
          <p className="text-muted">Lets a human approve CloudRAG X&apos;s fix and have it applied: Lambda rollback / config restore, re-enable a
            stopped SQS consumer, DynamoDB capacity restore, ECS and Auto Scaling changes. Four locks: <code>CLOUDRAGX_ALLOW_REAL_ACTIONS=true</code> on the
            server{sys.data && <> ({sys.data.real_actions_enabled ? "on" : "off"})</>}, this switch, an approval for every action, and the tag
            <code> cloudragx:remediate=true</code> on each resource. Use a separate write-scoped profile
            (<code>deploy/aws-live/cloudragx-remediation-policy.json</code>), never the read-only one. See <code>docs/aws-remediation.md</code>.</p>
          {!awsEnv ? <Empty>Select an AWS environment (top bar) to manage this.</Empty> : isAdmin ? (
            <div className="flex flex-wrap items-center gap-2">
              <span>For <b>{awsEnv.name}</b>:</span>
              {awsEnv.mutability === "mutable" ? (
                <>
                  <span className="text-xs text-muted">profile <code>{awsEnv.config?.aws?.actions_profile}</code></span>
                  <Button onClick={() => run(async () => { await api(`/environments/${awsEnv.id}`, { method: "PATCH", body: JSON.stringify({ mutability: "read_only" }) }); await reload(); })}>Turn off (read-only)</Button>
                </>
              ) : (
                <>
                  <input placeholder="actions profile" value={ap} onChange={(e) => setAp(e.target.value)} className="rounded border border-line bg-panel-2 px-2 py-1" />
                  <Button variant="primary" disabled={!sys.data?.real_actions_enabled} title={sys.data?.real_actions_enabled ? "" : "Set CLOUDRAGX_ALLOW_REAL_ACTIONS=true and restart the API first"}
                    onClick={() => run(async () => { await api(`/environments/${awsEnv.id}`, { method: "PATCH", body: JSON.stringify({ actions_profile: ap.trim(), mutability: "mutable" }) }); await reload(); })}>
                    Enable approved fixes
                  </Button>
                </>
              )}
            </div>
          ) : <Empty>Requires the admin role.</Empty>}
        </div>
      </Card>
    </div>
  );
}
