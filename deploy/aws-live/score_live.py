"""Score CloudRAG X's incidents on a live AWS run against the ground truth written by kit.py.

    python score_live.py --api http://127.0.0.1:8000 --env-id <environment id> --ground-truth ground_truth.jsonl

Auth: set CLOUDRAGX_TOKEN, or CLOUDRAGX_EMAIL and CLOUDRAGX_PASSWORD (your local CloudRAG X login). Standard library
only, so it runs from any Python 3.10+.

A fault is matched to the first incident detected between its injection (minus 60 s) and 15 minutes after its
restore whose root or hypotheses name the faulty resource; if none does, to the first incident in that window. An
incident detected inside a control window, or outside every fault window, is a false alarm.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

LEAD = timedelta(seconds=60)
TAIL = timedelta(minutes=15)


def ts(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=datetime.now().astimezone().tzinfo)


def load_ground_truth(path: Path) -> tuple[list[dict], list[tuple[datetime, datetime]]]:
    faults: dict[str, dict] = {}
    controls = []
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r["event"] == "inject":
            faults[r["fault_id"]] = {**r, "restored_at": None}
        elif r["event"] == "restore":
            fid = r.get("fault_id") or next((k for k, f in reversed(faults.items())
                                             if f["fault"] == r["fault"] and not f["restored_at"]), None)
            if fid in faults:
                faults[fid]["restored_at"] = r["restored_at"]
        elif r["event"] == "control":
            controls.append((ts(r["start"]), ts(r["end"])))
    return list(faults.values()), controls


def window(f: dict) -> tuple[datetime, datetime]:
    start = ts(f["injected_at"])
    end = ts(f["restored_at"]) or (start + timedelta(hours=1))
    return start - LEAD, end + TAIL


def names_root(inc: dict, root: str, details: dict[str, dict]) -> bool:
    hyps = [h["node_key"] for h in details.get(inc["id"], {}).get("hypotheses", [])]
    return inc.get("root_node_key") == root or root in hyps


def match(faults: list[dict], incidents: list[dict], details: dict[str, dict]) -> list[dict]:
    """incidents: list rows (id, detected_at, root_node_key, fault_class); details: id -> incident detail."""
    out, used = [], set()
    for f in sorted(faults, key=lambda f: f["injected_at"]):
        lo, hi = window(f)
        cands = [i for i in sorted(incidents, key=lambda i: i["detected_at"])
                 if i["id"] not in used and lo <= ts(i["detected_at"]) <= hi]

        inc = next((i for i in cands if names_root(i, f["root"], details)), cands[0] if cands else None)
        row = {"fault": f["fault"], "fault_id": f["fault_id"], "root": f["root"], "injected_at": f["injected_at"],
               "detected": inc is not None}
        if inc is not None:
            used.add(inc["id"])
            d = details.get(inc["id"], {})
            hyps = sorted(d.get("hypotheses", []), key=lambda h: h["rank"])
            ranked = [h["node_key"] for h in hyps]
            options = sorted(d.get("options", []), key=lambda o: o["rank"])
            top = (options[0]["action"] if options else {}) or {}
            params = json.dumps(top.get("params", {}))
            row.update({
                "incident_id": inc["id"],
                "detection_delay_s": (ts(inc["detected_at"]) - ts(f["injected_at"])).total_seconds(),
                "predicted_root": inc.get("root_node_key"),
                "root_top1": inc.get("root_node_key") == f["root"],
                "root_top3": f["root"] in ranked[:3],
                "predicted_class": inc.get("fault_class"),
                "class_ok": inc.get("fault_class") == f["expected_class"],
                "recommended": top.get("id"),
                "fix_ok": (bool(f["valid_fixes"]) and top.get("id") in f["valid_fixes"] and f["root"] in params)
                if f["valid_fixes"] else None,
            })
        out.append(row)
    return out


def false_alarms(faults, controls, incidents) -> list[dict]:
    wins = [window(f) for f in faults]
    out = []
    for i in incidents:
        t = ts(i["detected_at"])
        in_control = any(a <= t <= b for a, b in controls)
        in_fault = any(a <= t <= b for a, b in wins)
        if in_control or not in_fault:
            out.append({"incident_id": i["id"], "detected_at": i["detected_at"], "root": i.get("root_node_key"),
                        "in_control_window": in_control})
    return out


def summarise(rows: list[dict], fas: list[dict]) -> dict:
    n = len(rows)
    det = [r for r in rows if r["detected"]]
    fix = [r for r in det if r.get("fix_ok") is not None]

    def frac(xs, key):
        return round(sum(bool(x.get(key)) for x in xs) / len(xs), 3) if xs else None

    delays = sorted(r["detection_delay_s"] for r in det)
    return {"faults": n, "detected": round(len(det) / n, 3) if n else None,
            "median_detection_delay_s": delays[len(delays) // 2] if delays else None,
            "root_top1": round(sum(bool(r.get("root_top1")) for r in rows) / n, 3) if n else None,
            "root_top3": round(sum(bool(r.get("root_top3")) for r in rows) / n, 3) if n else None,
            "class_ok": frac(det, "class_ok"), "fix_ok_where_scored": frac(fix, "fix_ok"),
            "false_alarms": len(fas), "false_alarms_in_control": sum(f["in_control_window"] for f in fas)}


def report_md(rows, fas, summary) -> str:
    lines = ["# CloudRAG X on live AWS", "", "> **LIVE AWS, one sandbox account.** Faults injected by deploy/aws-live/kit.py.", "",
             "| metric | value |", "|---|---|"] + [f"| {k} | {v} |" for k, v in summary.items()] + [
             "", "| fault | root | detected | delay s | predicted root | top-1 | top-3 | class | recommended | fix ok |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['fault']} | {r['root']} | {r['detected']} | {r.get('detection_delay_s', '')} | "
                     f"{r.get('predicted_root', '')} | {r.get('root_top1', '')} | {r.get('root_top3', '')} | "
                     f"{r.get('predicted_class', '')} | {r.get('recommended', '')} | {r.get('fix_ok', '')} |")
    if fas:
        lines += ["", "False alarms:", ""] + [f"- {f['detected_at']} {f['root']} (control window: "
                                               f"{f['in_control_window']})" for f in fas]
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------------------------------- HTTP
def _req(api: str, path: str, token: str | None = None, body: dict | None = None):
    req = urllib.request.Request(api.rstrip("/") + path, data=json.dumps(body).encode() if body else None,
                                 method="POST" if body else "GET", headers={"content-type": "application/json"})
    if token:
        req.add_header("authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def token_from_env(api: str) -> str:
    if os.getenv("CLOUDRAGX_TOKEN"):
        return os.environ["CLOUDRAGX_TOKEN"]
    email, pw = os.getenv("CLOUDRAGX_EMAIL"), os.getenv("CLOUDRAGX_PASSWORD")
    if not (email and pw):
        sys.exit("set CLOUDRAGX_TOKEN, or CLOUDRAGX_EMAIL and CLOUDRAGX_PASSWORD")
    return _req(api, "/api/v1/auth/login", body={"email": email, "password": pw})["access_token"]


def fetch(api: str, env_id: str, token: str) -> tuple[list[dict], dict[str, dict]]:
    incidents, offset = [], 0
    while True:
        page = _req(api, f"/api/v1/incidents?env_id={env_id}&limit=200&offset={offset}", token)
        items = page.get("items", page if isinstance(page, list) else [])
        incidents += items
        if len(items) < 200:
            break
        offset += 200
    details = {i["id"]: _req(api, f"/api/v1/incidents/{i['id']}", token) for i in incidents}
    return incidents, details


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    ap.add_argument("--env-id", required=True)
    ap.add_argument("--ground-truth", type=Path, default=Path("ground_truth.jsonl"))
    ap.add_argument("--out", type=Path, default=Path("live-results"))
    args = ap.parse_args()
    faults, controls = load_ground_truth(args.ground_truth)
    incidents, details = fetch(args.api, args.env_id, token_from_env(args.api))
    rows = match(faults, incidents, details)
    fas = false_alarms(faults, controls, incidents)
    summary = summarise(rows, fas)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "faults.json").write_text(json.dumps(rows, indent=2))
    (args.out / "false_alarms.json").write_text(json.dumps(fas, indent=2))
    (args.out / "report.md").write_text(report_md(rows, fas, summary), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"written to {args.out.resolve()}")


if __name__ == "__main__":
    main()
