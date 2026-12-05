"""Bounded investigation: deterministic playbook (default) or an LLM agent over the same tools.

Guarantees in both modes:
* every tool call is recorded as a step with args, result and produced evidence ids;
* the agent cannot invent tool outputs - results come only from executed tools;
* the final report may cite only evidence ids that exist (checked before saving);
* step / time limits are enforced.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from cloudragx.analyzers.rca import confidence_margin
from cloudragx.core.ids import utcnow
from cloudragx.db.models import Evidence, Investigation, InvestigationStep
from cloudragx.investigator.tools import InvestigationContext, ToolResult, call_tool, tool_schemas


@dataclass
class Budget:
    max_steps: int = 12
    max_seconds: float = 60.0


class Recorder:
    def __init__(self, ctx: InvestigationContext, inv: Investigation):
        self.ctx, self.inv, self.seq = ctx, inv, 0
        self.evidence_ids: list[str] = []

    def run(self, tool: str, args: dict, thought: str = "") -> tuple[ToolResult | None, InvestigationStep]:
        self.seq += 1
        t0 = time.perf_counter()
        step = InvestigationStep(investigation_id=self.inv.id, seq=self.seq, tool=tool, args=args, thought=thought)
        res = None
        try:
            res = call_tool(self.ctx, tool, args)
            ids = []
            for ev in res.evidence:
                row = Evidence(incident_id=self.ctx.incident_id, kind=ev.kind, node_key=ev.node, summary=ev.summary,
                               data=_jsonable(ev.data), source=ev.source, origin=ev.origin, ts=ev.ts or self.ctx.now)
                self.ctx.session.add(row)
                self.ctx.session.flush()
                ids.append(row.id)
            self.evidence_ids += ids
            step.result = _truncate(_jsonable(res.data))
            step.evidence_ids = ids
        except Exception as e:  # tool failures are recorded, never hidden
            step.error = f"{type(e).__name__}: {e}"
        step.duration_ms = round((time.perf_counter() - t0) * 1000, 2)
        self.ctx.session.add(step)
        self.ctx.session.flush()
        self.inv.steps_used = self.seq
        return res, step


def _jsonable(x):
    return json.loads(json.dumps(x, default=str))


def _truncate(d: dict, limit: int = 12000) -> dict:
    s = json.dumps(d, default=str)
    if len(s) <= limit:
        return d
    return {"truncated": True, "preview": s[:limit]}


# ---------------------------------------------------------------------------- deterministic playbook
def run_deterministic(ctx: InvestigationContext, inv: Investigation, budget: Budget) -> dict:
    rec = Recorder(ctx, inv)
    t0 = time.monotonic()
    rec.run("incident_context", {}, "Establish which services are anomalous and when each started.")
    rec.run("list_changes", {"minutes": 30}, "Look for deploys/config changes shortly before the first symptom.")
    rec.run("rank_root_causes", {}, "Combine temporal precedence, dependency graph and change evidence.")
    for h in ctx.hypotheses[:2]:
        if rec.seq >= budget.max_steps - 3 or time.monotonic() - t0 > budget.max_seconds:
            break
        rec.run("search_logs", {"node": h.node, "severity": "WARN"}, f"Check for new error patterns on {h.node}.")
        metric = next(iter(ctx.symptoms[h.node].metrics), "error_rate") if h.node in ctx.symptoms else "error_rate"
        rec.run("query_metrics", {"node": h.node, "metric": metric}, f"Confirm the {metric} shift on {h.node}.")
    rec.run("trace_breakdown", {"minutes": 5}, "Which call edges got slower or started failing?")
    if ctx.hypotheses:
        top = ctx.hypotheses[0]
        rec.run("blast_radius", {"node": top.node}, f"Who depends on {top.node} and is already affected?")
        rec.run("search_runbooks", {"query": f"{top.fault_class.replace('_', ' ')} {graph_kind(ctx, top.node)}"},
                "Retrieve runbooks for the suspected failure mode.")
    stopped = "playbook complete"
    if rec.seq >= budget.max_steps:
        stopped = "step budget reached"
    return build_report(ctx, rec, "deterministic", stopped)


def graph_kind(ctx, node):
    return ctx.graph.node(node).get("kind", "")


def build_report(ctx: InvestigationContext, rec: Recorder, mode: str, stopped: str, narrative: str = "",
                 cited: list[str] | None = None) -> dict:
    hyps = ctx.hypotheses
    margin = confidence_margin(hyps)
    if not hyps:
        uncertainty = "No hypothesis could be formed from the available evidence."
    elif margin < 0.06:
        uncertainty = (f"Low confidence: {hyps[0].node} and {hyps[1].node} score within {margin:.3f}; "
                       "run the listed tests before acting on a single cause.")
    elif hyps[0].score < 0.35:
        uncertainty = "Moderate confidence: top hypothesis has weak absolute support."
    else:
        uncertainty = "Ranking is clear, but it is evidence-consistent, not proven, until remediation confirms it."
    valid = set(rec.evidence_ids)
    cited_ok = [c for c in (cited or []) if c in valid]
    rejected = [c for c in (cited or []) if c not in valid]
    top = hyps[0] if hyps else None
    return {
        "mode": mode,
        "stopped_reason": stopped,
        "summary": narrative or (top.description + "." if top else "Insufficient evidence for a diagnosis."),
        "top": {"node": top.node, "fault_class": top.fault_class, "score": top.score, "margin": round(margin, 4)} if top else None,
        "uncertainty": uncertainty,
        "evidence_ids": rec.evidence_ids,
        "cited_evidence_ids": cited_ok,
        "rejected_citations": rejected,
        "blast_radius": {k: ctx.blast[k] for k in ("origin", "observed_count", "predicted_count", "critical")} if ctx.blast else None,
        "runbooks": [{"title": r["title"], "citation": r["citation"], "chunk_id": r["chunk_id"]} for r in ctx.runbooks],
        "next_tests": top.tests if top else [],
        "language_note": "Hypotheses describe evidence-consistent explanations; causality is confirmed only by intervention.",
    }


# ---------------------------------------------------------------------------- LLM agent
SYSTEM_PROMPT = """You are CloudRAG X's incident investigator, an SRE working a live incident.
You can only learn about the system through the provided read-only tools. Never state a fact you did not get from a tool result.

Work like this:
1. Get the incident context and recent changes.
2. Call rank_root_causes to get the statistical ranking, then gather evidence that supports or contradicts the top candidates (logs, metrics, traces, dependencies).
3. Check the blast radius of your leading hypothesis and look for a relevant runbook.
4. When you have enough evidence, or you have used most of your step budget, stop calling tools and reply with ONLY a JSON object:
{"summary": "<3-5 sentences>", "top_node": "<service>", "fault_class": "<class>", "cited_evidence_ids": ["<ids from tool results>"], "open_questions": ["..."]}

Use "consistent with" language. An association is not proof of causation; say what would confirm it.
Evidence ids appear in tool results under "evidence_ids". Cite only those."""


def run_llm(ctx: InvestigationContext, inv: Investigation, budget: Budget, api_key: str | None, model: str) -> dict:
    import anthropic

    client = anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
    rec = Recorder(ctx, inv)
    tools = tool_schemas()
    messages: list = [{"role": "user", "content": f"Incident {ctx.incident_id} opened at {ctx.onset.isoformat()}. "
                                                   f"Investigate it. Step budget: {budget.max_steps} tool calls."}]
    t0 = time.monotonic()
    final_text = ""
    stopped = "agent finished"
    over_budget = False
    while True:
        if not over_budget and (rec.seq >= budget.max_steps or time.monotonic() - t0 > budget.max_seconds):
            over_budget = True
            stopped = "budget reached"
            messages.append({"role": "user", "content": "Budget reached. Do not call more tools. "
                                                        "Reply now with the final JSON object only."})
        tools_arg = tools
        resp = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            messages=messages,
            tools=tools_arg,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if resp.stop_reason == "refusal":
            stopped = "model refused"
            break
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason != "tool_use" or over_budget:
            final_text = "".join(b.text for b in resp.content if b.type == "text")
            break
        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            res, step = rec.run(block.name, dict(block.input or {}), thought="(llm)")
            if step.error:
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True, "content": step.error})
            else:
                payload = {"result": step.result, "evidence_ids": step.evidence_ids}
                results.append({"type": "tool_result", "tool_use_id": block.id,
                                "content": json.dumps(payload, default=str)[:20000]})
        messages.append({"role": "user", "content": results})
    # the statistical ranking must exist even if the agent never asked for it
    if not ctx.hypotheses:
        rec.run("rank_root_causes", {}, "(system) ensure ranking exists")
    parsed = _parse_json(final_text)
    return build_report(ctx, rec, "llm", stopped, narrative=parsed.get("summary", final_text[:1500]),
                        cited=parsed.get("cited_evidence_ids", [])) | {
        "agent_top_node": parsed.get("top_node"), "agent_fault_class": parsed.get("fault_class"),
        "open_questions": parsed.get("open_questions", []), "model": model}


def _parse_json(text: str) -> dict:
    text = text.strip()
    s, e = text.find("{"), text.rfind("}")
    if s == -1 or e == -1:
        return {}
    try:
        return json.loads(text[s:e + 1])
    except json.JSONDecodeError:
        return {}


def investigate(ctx: InvestigationContext, *, use_llm: bool, api_key: str | None, model: str,
                budget: Budget | None = None) -> tuple[Investigation, dict]:
    budget = budget or Budget()
    mode = "llm" if use_llm else "deterministic"
    inv = Investigation(incident_id=ctx.incident_id, mode=mode, budget={"max_steps": budget.max_steps,
                                                                         "max_seconds": budget.max_seconds})
    ctx.session.add(inv)
    ctx.session.flush()
    try:
        report = run_llm(ctx, inv, budget, api_key, model) if use_llm else run_deterministic(ctx, inv, budget)
        inv.status = "completed"
    except Exception as e:
        inv.error = f"{type(e).__name__}: {e}"
        if use_llm:  # deterministic fallback keeps the loop working without the provider
            inv.mode = "llm->deterministic"
            report = run_deterministic(ctx, inv, budget) | {"llm_error": inv.error}
            inv.status = "completed"
        else:
            inv.status = "failed"
            report = {"summary": "investigation failed", "error": inv.error}
    inv.finished_at = utcnow()
    inv.report = _jsonable(report)
    return inv, report
