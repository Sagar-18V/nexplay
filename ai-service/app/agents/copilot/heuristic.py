"""
The fake model's copilot answers (CI, tests, compose without a model): keyword planning and a
templated answer built from the same tool results and runbook excerpts a real model would see.
"""
import json
import re

UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
CODE = re.compile(r"`([a-z_]+)`")


def _call(tool, **kw):
    return {"tool": tool, "intent_id": None, "status": None, "limit": None, "window_minutes": None} | kw


def heuristic_plan(ctx: dict) -> dict:
    q = ctx["question"].lower()
    calls = []
    if m := UUID.search(ctx["question"]):
        calls.append(_call("get_payment", intent_id=m.group(0)))
    elif any(w in q for w in ("my failed", "recent fail", "failing", "why are payments failing", "last failed")):
        calls.append(_call("list_payments", status="FAILED", limit=10))
    if any(w in q for w in ("weight", "routing policy", "current routing")):
        calls.append(_call("get_routing_policy"))
    if any(w in q for w in ("success rate", "latency", "gateway performing", "gateway stats")):
        calls.append(_call("get_routing_stats", window_minutes=60))
    if "webhook" in q and any(w in q for w in ("fail", "missing", "not receiv")):
        calls.append(_call("list_failed_webhooks"))
    return {"tool_calls": calls[:3]}


def _rupees(paise) -> str:
    return f"₹{paise / 100:,.2f}" if isinstance(paise, int) else "?"


def heuristic_answer(ctx: dict) -> dict:
    lines, sources, codes = [], [], []
    for r in ctx["tool_results"]:
        if not r["ok"]:
            lines.append(f"I couldn't read {r['tool']}: {json.loads(r['result']).get('error')}.")
            continue
        data = json.loads(r["result"]) if not r["result"].endswith("(truncated)") else None
        sources.append(f"tool:{r['tool']}")
        if r["tool"] == "get_payment" and data:
            attempts = ", ".join(f"{t['gateway']} {t['status']}" + (f" ({t['failureReason']})" if t.get("failureReason") else "")
                                 for t in data.get("transactions", []))
            lines.append(f"Payment {data['id']} is {data['status']} for {_rupees(data.get('amount'))} "
                         f"via {data.get('method')}. Attempts: {attempts or 'none'}.")
            codes += [t["failureReason"].lower() for t in data.get("transactions", []) if t.get("failureReason")]
        elif r["tool"] == "list_payments" and data:
            items = data.get("items", [])
            reasons = [t.get("failureReason") for i in items for t in i.get("transactions", []) if t.get("failureReason")]
            lines.append(f"Found {len(items)} recent payments matching that filter"
                         + (f"; latest failure reasons: {', '.join(sorted(set(reasons)))}." if reasons else "."))
            codes += [r.lower() for r in reasons]
        elif r["tool"] == "get_routing_policy" and data:
            card = ", ".join(f"{w['gateway']} {w['weight']}" for w in data["weights"].get("CARD", []))
            lines.append(f"Routing policy version {data.get('version')} is active. CARD weights: {card}.")
        elif r["tool"] == "get_routing_stats" and data:
            busy = [c for c in data["cells"] if c["attempts"]]
            best = max(busy, key=lambda c: c["successRate"], default=None)
            lines.append(f"In the last {data['windowMinutes']} minutes, {sum(c['attempts'] for c in busy)} attempts"
                         + (f"; best cell {best['gateway']} {best['method']} at {best['successRate']:.0%}." if best else "."))
        elif r["tool"] == "list_failed_webhooks":
            items = data.get("items", data) if isinstance(data, dict) else data
            lines.append(f"{len(items or [])} webhook deliveries failed after all retries.")
    codes += [t for t in re.findall(r"[a-z]+_[a-z_]+", ctx["question"].lower())]   # "what does upi_timeout mean?"
    for code in dict.fromkeys(codes):
        for d in ctx["docs"]:
            bullets = [" ".join(b.split()) for b in re.split(r"(?m)^- ", d["text"])]   # re-join wrapped lines
            hit = next((b for b in bullets if b.startswith(f"`{code}`")), None)
            if hit:
                lines.append(hit.replace("`", ""))
                sources.append(d["id"])
                break
    if not lines and ctx["docs"]:
        top = ctx["docs"][0]
        lines.append(" ".join(re.split(r"(?<=[.!?])\s+", top["text"].replace("\n", " "))[:2]).replace("`", ""))
        sources.append(top["id"])
    if not lines:
        lines.append("I don't have information about that in the NexPay runbooks or your account data.")
    return {"answer": " ".join(lines), "sources": list(dict.fromkeys(sources))}
