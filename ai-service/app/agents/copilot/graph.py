"""
The payments copilot as a LangGraph pipeline:

    retrieve (RAG over runbooks) ──► plan (LLM picks ≤3 read-only tools) ──► tools
        ──► enrich (retrieve again for decline codes found in the data) ──► answer (LLM)

  * retrieval runs first and the plan sees the doc titles, so "what does upi_timeout mean?"
    needs no tool call at all;
  * the model chooses tools, code runs them: arguments are validated, and every call uses the
    merchant's own token, so the copilot can't see another tenant's data or change anything;
  * the question rarely names the decline code ("why did X fail?"), the data does: enrich
    looks up each failure reason the tools returned, so the answer can explain it;
  * the answer must cite its sources; citations that weren't in the context are dropped.
A planning failure degrades to "docs only" instead of failing the question.
"""
import json
import re
import time
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agents.copilot.prompts import (
    ANSWER_SCHEMA, ANSWER_SCHEMA_NAME, ANSWER_SYSTEM, PLAN_SCHEMA, PLAN_SCHEMA_NAME, PLAN_SYSTEM, answer_prompt,
    plan_prompt,
)
from app.agents.copilot.tools import MerchantTools
from app.llm import LLM, LLMError
from app.rag.index import VectorIndex

MAX_TOOL_CALLS = 3
MAX_ENRICH_CODES = 4
FAILURE_REASON = re.compile(r'"failureReason":\s*"([A-Za-z_]{3,40})"')


class CopilotState(TypedDict, total=False):
    question: str
    history: list[dict]
    token: str
    docs: list[dict]
    plan: list[dict]
    plan_error: str | None
    tool_results: list[Any]
    answer: dict
    error: str | None
    llm_calls: list[dict]


def build_copilot_graph(llm: LLM, index: VectorIndex, tools: MerchantTools, *, top_k: int = 4):
    async def retrieve(state: CopilotState) -> CopilotState:
        try:
            hits = await index.search(state["question"], k=top_k)
        except LLMError as exc:          # embeddings down: answer from live data alone
            return {"docs": [], "llm_calls": [{"step": "retrieve", "error": str(exc)}]}
        return {"docs": [{"id": h.chunk.id, "title": h.chunk.title, "text": h.chunk.text,
                          "score": round(h.score, 3)} for h in hits], "llm_calls": []}

    async def plan(state: CopilotState) -> CopilotState:
        ctx = {"question": state["question"], "history": state["history"], "docs": state["docs"]}
        started = time.perf_counter()
        try:
            result = await llm.complete_json(system=PLAN_SYSTEM, user=plan_prompt(state["question"], state["docs"],
                                                                                  state["history"]),
                                             schema=PLAN_SCHEMA, schema_name=PLAN_SCHEMA_NAME, context=ctx)
        except LLMError as exc:
            return {"plan": [], "plan_error": str(exc),
                    "llm_calls": state["llm_calls"] + [{"step": "plan", "error": str(exc)}]}
        calls = [c for c in result.data.get("tool_calls", []) if isinstance(c, dict)][:MAX_TOOL_CALLS]
        return {"plan": calls, "llm_calls": state["llm_calls"] + [{
            "step": "plan", "cached": result.cached, "ms": round((time.perf_counter() - started) * 1000)}]}

    async def run_tools(state: CopilotState) -> CopilotState:
        results = []
        for call in state["plan"]:
            args = {k: v for k, v in call.items() if k != "tool"}
            results.append(await tools.run(state["token"], str(call.get("tool")), args))
        return {"tool_results": results}

    async def enrich(state: CopilotState) -> CopilotState:
        codes: list[str] = []
        for r in state["tool_results"]:
            if r.ok:
                codes += [c.lower() for c in FAILURE_REASON.findall(json.dumps(r.data, default=str))]
        docs = list(state["docs"])
        seen = {d["id"] for d in docs}
        for code in list(dict.fromkeys(codes))[:MAX_ENRICH_CODES]:
            try:
                hits = await index.search(f"{code} decline code meaning", k=1)
            except LLMError:
                break
            for h in hits:
                if h.chunk.id not in seen:
                    seen.add(h.chunk.id)
                    docs.append({"id": h.chunk.id, "title": h.chunk.title, "text": h.chunk.text,
                                 "score": round(h.score, 3)})
        return {"docs": docs}

    async def answer(state: CopilotState) -> CopilotState:
        tool_view = [r.for_prompt() for r in state["tool_results"]]
        ctx = {"question": state["question"], "history": state["history"], "docs": state["docs"],
               "tool_results": tool_view}
        started = time.perf_counter()
        try:
            result = await llm.complete_json(
                system=ANSWER_SYSTEM, user=answer_prompt(state["question"], state["docs"], tool_view, state["history"]),
                schema=ANSWER_SCHEMA, schema_name=ANSWER_SCHEMA_NAME, context=ctx)
        except LLMError as exc:
            return {"error": f"The model couldn't answer: {exc}",
                    "llm_calls": state["llm_calls"] + [{"step": "answer", "error": str(exc)}]}
        return {"answer": result.data, "llm_calls": state["llm_calls"] + [{
            "step": "answer", "cached": result.cached, "ms": round((time.perf_counter() - started) * 1000)}]}

    g = StateGraph(CopilotState)
    g.add_node("retrieve", retrieve)
    g.add_node("plan", plan)
    g.add_node("tools", run_tools)
    g.add_node("enrich", enrich)
    g.add_node("answer", answer)
    g.add_edge(START, "retrieve")
    g.add_edge("retrieve", "plan")
    g.add_edge("plan", "tools")
    g.add_edge("tools", "enrich")
    g.add_edge("enrich", "answer")
    g.add_edge("answer", END)
    return g.compile()


async def ask_copilot(graph, *, question: str, history: list[dict], token: str) -> dict:
    started = time.perf_counter()
    final: CopilotState = await graph.ainvoke({"question": question, "history": history, "token": token})
    docs = {d["id"]: d for d in final.get("docs", [])}
    tool_names = {f"tool:{r.tool}" for r in final.get("tool_results", []) if r.ok}
    answer = final.get("answer") or {}
    cited = [s for s in answer.get("sources", []) if isinstance(s, str) and (s in docs or s in tool_names)]
    return {
        "answer": answer.get("answer") if not final.get("error") else None,
        "error": final.get("error"),
        "sources": [{"type": "doc", "id": s, "title": docs[s]["title"]} if s in docs else {"type": "tool", "name": s[5:]}
                    for s in dict.fromkeys(cited)],
        "toolCalls": [{"tool": r.tool, "args": r.args, "ok": r.ok, "cached": r.cached, "error": r.error}
                      for r in final.get("tool_results", [])],
        "retrieved": [{"id": d["id"], "score": d["score"]} for d in final.get("docs", [])],
        "llmCalls": final.get("llm_calls", []),
        "durationMs": round((time.perf_counter() - started) * 1000),
    }
