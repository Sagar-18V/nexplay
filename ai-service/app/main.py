"""
NexPay AI service. A separate FastAPI process so model latency, model dependencies and model
failures never sit in the payment path: the Payments API works the same with this down.

  GET  /health                           provider, model, cache backend and hit/miss counters
  POST /v1/agents/routing/runs           run the routing-policy agent now (ADMIN)
                                         body: {"windowMinutes": 60, "dryRun": false}
  GET  /v1/agents/routing/runs           the last 20 runs, newest first (ADMIN)
  POST /v1/copilot/ask                   payments copilot (any signed-in merchant)
                                         body: {"question": "...", "history": [{"role", "content"}]}

The caller's dashboard JWT is checked against NexPay (/v1/auth/me) and must be an ADMIN.
The agent acts with the service's own agent key (routing:read + routing:propose), so it can
propose but never approve: approval stays in NexPay, with a human.
"""
import asyncio
import logging
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agents.copilot.graph import ask_copilot, build_copilot_graph
from app.agents.copilot.tools import MerchantTools
from app.agents.routing.graph import RoutingLimits, build_routing_graph, run_routing_agent
from app.cache import build_cache
from app.config import Settings, get_settings
from app.llm import build_embedder, build_llm
from app.rag.index import VectorIndex, load_chunks
from app.nexpay import NexPayAgent, NexPayError

log = logging.getLogger("ai.service")


class RunRequest(BaseModel):
    windowMinutes: int = Field(60, ge=1, le=10080)
    dryRun: bool = False


class Turn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=2000)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    history: list[Turn] = Field(default_factory=list, max_length=6)


class Runtime:
    """Everything the routes need, built once at startup (and replaced wholesale in tests)."""

    def __init__(self, settings: Settings, *, llm=None, nexpay=None, cache=None, embedder=None,
                 merchant_tools=None):
        self.settings = settings
        self.cache = cache or build_cache(settings.redis_url, settings.cache_prefix)
        self.llm = llm or build_llm(settings, self.cache)
        self.nexpay = nexpay or NexPayAgent(settings.nexpay_api_url, settings.nexpay_agent_key, self.cache,
                                            policy_ttl_s=settings.policy_cache_ttl_s,
                                            stats_ttl_s=settings.stats_cache_ttl_s,
                                            auth_ttl_s=settings.auth_cache_ttl_s)
        limits = RoutingLimits(max_step=settings.routing_max_step, min_samples=settings.routing_min_samples,
                               healthy_success_rate=settings.routing_healthy_success_rate,
                               max_llm_attempts=settings.routing_max_llm_attempts)
        self.routing_graph = build_routing_graph(self.llm, self.nexpay, limits)
        self.embedder = embedder or build_embedder(settings, self.cache)
        self.index = VectorIndex(self.embedder, load_chunks())
        self.merchant_tools = merchant_tools or MerchantTools(settings.nexpay_api_url, self.cache,
                                                              settings.copilot_data_ttl_s)
        self.copilot_graph = build_copilot_graph(self.llm, self.index, self.merchant_tools)
        self.routing_lock = asyncio.Lock()
        self.routing_runs: deque[dict] = deque(maxlen=20)
        self._ticker: asyncio.Task | None = None

    async def run_routing(self, *, window_minutes: int, dry_run: bool, trigger: str) -> dict:
        if self.routing_lock.locked():
            raise HTTPException(409, "A routing-agent run is already in progress")
        async with self.routing_lock:
            report = await run_routing_agent(self.routing_graph, window_minutes=window_minutes, dry_run=dry_run)
        report = {"startedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "trigger": trigger, **report}
        self.routing_runs.appendleft(report)
        log.info("routing agent run: %s (%s)", report["outcome"], report["detail"])
        return report

    def start_ticker(self) -> None:
        interval = self.settings.routing_agent_interval_s
        if interval <= 0:
            return

        async def tick():
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.run_routing(window_minutes=self.settings.routing_window_minutes, dry_run=False,
                                           trigger="schedule")
                except HTTPException:
                    pass                      # a manual run is in progress; try next tick
                except Exception:             # noqa: BLE001 - a bad run must not kill the timer
                    log.exception("scheduled routing-agent run failed")
        self._ticker = asyncio.create_task(tick())

    async def aclose(self) -> None:
        if self._ticker:
            self._ticker.cancel()
        await self.llm.aclose()
        await self.nexpay.aclose()
        await self.embedder.aclose()
        await self.merchant_tools.aclose()
        await self.cache.close()


def create_app(runtime_factory=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = runtime_factory() if runtime_factory else Runtime(get_settings())
        app.state.runtime = runtime
        runtime.start_ticker()
        yield
        await runtime.aclose()

    app = FastAPI(title="NexPay AI service", version="0.1.0", lifespan=lifespan)
    origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"],
                           allow_headers=["Authorization", "Content-Type"])

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        # Same envelope as the Payments API, so the dashboard handles both alike.
        return JSONResponse({"success": False, "message": exc.detail}, status_code=exc.status_code)

    def rt(request: Request) -> Runtime:
        return request.app.state.runtime

    async def require_merchant(request: Request, authorization: str | None = Header(None)) -> dict:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Authorization header missing")
        token = authorization[len("Bearer "):].strip()
        try:
            merchant = await rt(request).nexpay.merchant_for_token(token)
        except NexPayError as exc:
            raise HTTPException(401 if exc.status in (401, 403) else 503, exc.message) from None
        return {**merchant, "_token": token}

    async def require_admin(merchant: dict = Depends(require_merchant)) -> dict:
        if merchant.get("role") != "ADMIN":
            raise HTTPException(403, "Only an ADMIN can run the routing agent")
        return merchant

    @app.get("/health")
    async def health(request: Request):
        r = rt(request)
        return {"success": True, "data": {
            "status": "ok", "llm": {"provider": r.llm.provider, "model": r.llm.model},
            "embeddings": {"provider": r.embedder.provider, "model": r.embedder.model, "chunks": len(r.index.chunks)},
            "agentKeyConfigured": r.nexpay.has_key, "cache": r.cache.snapshot()}}

    @app.post("/v1/agents/routing/runs")
    async def run_routing(body: RunRequest, request: Request, _: dict = Depends(require_admin)):
        report = await rt(request).run_routing(window_minutes=body.windowMinutes, dry_run=body.dryRun,
                                               trigger="manual")
        return {"success": True, "data": report}

    @app.get("/v1/agents/routing/runs")
    async def list_routing_runs(request: Request, _: dict = Depends(require_admin)):
        return {"success": True, "data": list(rt(request).routing_runs)}

    @app.post("/v1/copilot/ask")
    async def copilot_ask(body: AskRequest, request: Request, merchant: dict = Depends(require_merchant)):
        r = rt(request)
        if await r.cache.hit_limit("ratelimit:copilot", merchant["id"], limit=r.settings.copilot_rate_limit_per_min,
                                   window_s=60):
            raise HTTPException(429, f"Copilot limit is {r.settings.copilot_rate_limit_per_min} questions a minute")
        result = await ask_copilot(r.copilot_graph, question=body.question.strip(),
                                   history=[t.model_dump() for t in body.history], token=merchant["_token"])
        return {"success": True, "data": result}

    return app


app = create_app()
