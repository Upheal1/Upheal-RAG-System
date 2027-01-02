import asyncio
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Type, TypeVar, Union

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.middleware.base import BaseHTTPMiddleware

from services.gateway.auth_middleware import AuthenticatedUser, get_current_user

from services.assessment.core import (
    detect_crisis_signal,
    infer_answers_dict,
    validate_phq9_gad7_answers,
)
from services.gateway.orchestrator import run_assessment_chain
from services.gateway.schemas import RoadmapRequest, RoadmapResponse
from services.shared.env_validation import validate_env
from services.shared.logging import get_logger
from services.shared.schemas import (
    AssessGatewayResponse,
    ScreenTimeData,
    ScreenTimeInsights,
)
from services.assessment.router import router as assessment_router
from services.knowledge_base.router import router as kb_router
from services.knowledge_base.stats import count_indexed_documents
from services.architect.router import router as architect_router
from services.ingestion.router import router as ingestion_router
from services.auditor.router import router as auditor_router
from services.telemetry.router import router as telemetry_router
from services.chat.router import router as chat_router
from services.journal.router import router as journal_router
from services.roadmap.router import router as roadmap_router


logger = get_logger(__name__)


def rate_limit_key(request: Request) -> str:
    """
    Limit per user, not per IP: behind Render's proxy all clients share one IP.

    The limit runs after `get_current_user` has verified the token.
    """
    user = getattr(request.state, "user", None)
    return f"user:{user.user_id}" if user else get_remote_address(request)


limiter = Limiter(key_func=rate_limit_key)

app = FastAPI(
    title="Upheal Microservices Gateway",
    version="0.1.0",
    description="In-process microservices scaffolding (gateway orchestrates domain modules).",
)

# Parameterized CORS — allow all in dev, restrict in production via ALLOWED_ORIGINS env var
ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.state.limiter = limiter

REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "55"))


class TimeoutMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, timeout_seconds: int = REQUEST_TIMEOUT_SECONDS):
        super().__init__(app)
        self.timeout_seconds = timeout_seconds

    async def dispatch(self, request: Request, call_next):
        try:
            return await asyncio.wait_for(
                call_next(request), timeout=self.timeout_seconds
            )
        except asyncio.TimeoutError:
            return JSONResponse(
                status_code=504,
                content={
                    "detail": (
                        "Request timed out after "
                        f"{self.timeout_seconds}s. "
                        "The server is under heavy load or a "
                        "component is hanging."
                    )
                },
            )


app.add_middleware(TimeoutMiddleware, timeout_seconds=REQUEST_TIMEOUT_SECONDS)


@app.on_event("startup")
async def startup_event():
    validate_env()
    logger.info("startup.model.preload.begin")
    try:
        from services.knowledge_base.chroma_adapter import ChromaKnowledgeBase

        kb = ChromaKnowledgeBase()
        if hasattr(kb, "_ensure_loaded"):
            kb._ensure_loaded()
        logger.info("startup.model.preload.complete")
    except Exception as e:
        logger.warning(
            "startup.model.preload.failed",
            error=str(e),
        )


class AssessRequest(BaseModel):
    """
    Gateway request for `POST /api/assess`.

    - `user_id` (optional): ignored; the verified JWT decides who the caller is.
    - `raw_forms_json`: optional wrapper dict or list. Prefer
      `{"answers": {"gad7_q1": 0..3, ...}, "risk_flags": {"suicidal": false}}`.
      A flat dict whose keys look like GAD/PHQ question ids is treated as answers.
    - `answers`: optional; merged into `raw_forms_json` as `answers` when provided
      (supports legacy clients that send top-level `answers` only).
    - `screen_time_minutes`: drives sigmoid R_app in `UserContext.app_exposure_ratios`.
    - `screenTimeData`: rich per-app screen time from Flutter. When provided,
      `screen_time_minutes` is derived from `totalMinutes` and the parser computes
      `social_ratio` / `productivity_ratio` for enhanced `r_app`.
    """

    user_id: Optional[str] = None
    session_id: Optional[str] = None
    locale: str = "en"
    raw_forms_json: Union[Dict[str, Any], List[Dict[str, Any]]] = Field(
        default_factory=dict
    )
    screen_time_minutes: float = 0.0
    screenTimeData: Optional[ScreenTimeData] = None
    answers: Optional[Dict[str, int]] = None


class HealthResponse(BaseModel):
    status: str
    knowledge_base_healthy: bool
    knowledge_base_documents: int


# Pydantic v2 on newer Python versions can require an explicit rebuild for
# runtime validation in FastAPI dependency solving.
try:  # pragma: no cover
    AssessRequest.model_rebuild()
    AssessGatewayResponse.model_rebuild()
    RoadmapRequest.model_rebuild()
    RoadmapResponse.model_rebuild()
except Exception:
    pass


@app.get("/health", response_model=HealthResponse, tags=["gateway"])
@app.head("/health", include_in_schema=False)
def health_check() -> HealthResponse:
    """Lightweight health check that doesn't load heavy models."""
    import os
    import os.path

    from services.shared.pathing import resolve_chroma_path

    # Resolve ChromaDB path in a deployment-agnostic way
    chroma_path = resolve_chroma_path()

    # Simple path-based health check (no model loading)
    kb_healthy = False
    doc_count = 0

    try:
        if chroma_path.startswith("http://") or chroma_path.startswith("https://"):
            # For HTTP ChromaDB, assume healthy if URL is set
            kb_healthy = True
        else:
            # For local path, check if directory exists and has chroma.sqlite3
            path_exists = os.path.exists(chroma_path)
            is_dir = os.path.isdir(chroma_path) if path_exists else False
            if path_exists and is_dir:
                doc_count = count_indexed_documents(chroma_path)
                kb_healthy = doc_count > 0
    except Exception:
        pass

    return HealthResponse(
        status="ok",
        knowledge_base_healthy=kb_healthy,
        knowledge_base_documents=doc_count,
    )


@app.get("/debug/paths", tags=["debug"])
def debug_paths():
    """Debug endpoint to check file paths in the container."""
    if os.getenv("ENABLE_DEBUG_ENDPOINTS", "").lower() not in {"1", "true", "yes"}:
        raise HTTPException(status_code=404, detail="Not Found")

    chroma_path = os.environ.get("UPHEAL_CHROMA_PATH", "./data/vector_db_mini")
    result = {
        "chroma_path_env": chroma_path,
        "cwd": os.getcwd(),
        "path_exists": os.path.exists(chroma_path),
        "is_dir": os.path.isdir(chroma_path) if os.path.exists(chroma_path) else False,
        "sqlite_exists": os.path.exists(os.path.join(chroma_path, "chroma.sqlite3"))
        if os.path.exists(chroma_path)
        else False,
        "data_dir_exists": os.path.exists("./data"),
        "data_dir_contents": os.listdir("./data") if os.path.exists("./data") else [],
    }
    if os.path.exists(chroma_path) and os.path.isdir(chroma_path):
        try:
            result["chroma_dir_contents"] = os.listdir(chroma_path)
        except Exception as e:
            result["chroma_dir_error"] = str(e)
    return result


RequestModel = TypeVar("RequestModel", bound=BaseModel)


def _parse_request(model: Type[RequestModel], payload: Dict[str, Any]) -> RequestModel:
    """Validate the body, reporting a malformed one as 422 rather than 500."""
    try:
        return model.model_validate(payload)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail=e.errors(
                include_url=False, include_context=False, include_input=False
            ),
        )


def _merge_answers(raw_forms: Any, answers: Optional[Dict[str, int]]) -> Any:
    """Fold top-level `answers` into `raw_forms_json`, keeping any crisis signal."""
    if answers is None:
        return raw_forms
    merged = {**(raw_forms if isinstance(raw_forms, dict) else {}), "answers": answers}
    if detect_crisis_signal(raw_forms):
        merged["risk_flags"] = {"suicidal": True}
    return merged


def _reject_invalid_scales(raw_payload: Any) -> None:
    """
    Raise 422 for incomplete or out-of-range GAD-7/PHQ-9 answers.

    A crisis signal takes precedence: that user must get emergency guidance, not a
    form error.
    """
    if not detect_crisis_signal(raw_payload):
        validate_phq9_gad7_answers(infer_answers_dict(raw_payload) or {})


@app.post("/api/assess", response_model=AssessGatewayResponse, tags=["assessment"])
@limiter.limit("10/minute")
def assess(
    payload: Dict[str, Any],
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AssessGatewayResponse:
    try:
        req = _parse_request(AssessRequest, payload)
        raw_payload = _merge_answers(req.raw_forms_json, req.answers)
        _reject_invalid_scales(raw_payload)

        effective_screen_time = req.screen_time_minutes
        if req.screenTimeData is not None and req.screenTimeData.totalMinutes > 0:
            effective_screen_time = req.screenTimeData.totalMinutes

        return run_assessment_chain(
            user_id=user.user_id,
            raw_payload=raw_payload,
            screen_time_minutes=effective_screen_time,
            locale=req.locale,
            session_id=req.session_id,
            answers=req.answers,
            screen_time_data=req.screenTimeData,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Assessment failed")
        raise HTTPException(status_code=500, detail=f"Assessment failed: {e}")


@app.post("/api/roadmap", response_model=RoadmapResponse, tags=["roadmap"])
def generate_roadmap(
    payload: Dict[str, Any],
    user: AuthenticatedUser = Depends(get_current_user),
) -> RoadmapResponse:
    """
    Generate a personalized clinical roadmap.

    Returns a clean `FinalRoadmap` response without legacy clinical fields.
    This is the modern API contract for new clients.
    """
    try:
        req = _parse_request(RoadmapRequest, payload)
        raw_payload = _merge_answers(req.raw_forms_json, req.answers)
        _reject_invalid_scales(raw_payload)

        effective_screen_time = req.screen_time_minutes
        if req.screenTimeData is not None and req.screenTimeData.totalMinutes > 0:
            effective_screen_time = req.screenTimeData.totalMinutes

        chain_response = run_assessment_chain(
            user_id=user.user_id,
            raw_payload=raw_payload,
            screen_time_minutes=effective_screen_time,
            locale=req.locale,
            session_id=req.session_id,
            answers=req.answers,
            top_n=req.top_n,
            screen_time_data=req.screenTimeData,
        )

        road_screen_insights = None
        if chain_response.screen_time_insights is not None:
            road_screen_insights = chain_response.screen_time_insights

        roadmap = RoadmapResponse(
            user_id=chain_response.user_id,
            overview_paragraph=chain_response.overview_paragraph,
            suggested_tasks=chain_response.suggested_tasks[: req.top_n],
            safety_status=chain_response.safety_status,
            next_checkup_days=chain_response.next_checkup_days,
            generated_at=chain_response.timestamp,
            session_id=chain_response.session_id,
            screen_time_insights=road_screen_insights,
            days=getattr(chain_response, "days", []),
            total_days=getattr(chain_response, "total_days", 90),
            assessment_required=getattr(chain_response, "assessment_required", False),
        )
        return roadmap
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Roadmap generation failed")
        raise HTTPException(status_code=500, detail=f"Roadmap generation failed: {e}")


# Domain routers (primarily for /health endpoints).
app.include_router(assessment_router, prefix="/assessment", tags=["assessment"])
app.include_router(ingestion_router, prefix="/ingestion", tags=["ingestion"])
app.include_router(kb_router, prefix="/knowledge_base", tags=["knowledge_base"])
app.include_router(architect_router, prefix="/architect", tags=["architect"])
app.include_router(auditor_router, prefix="/auditor", tags=["auditor"])
app.include_router(telemetry_router, prefix="/api", tags=["telemetry"])
app.include_router(chat_router, prefix="/api", tags=["chat"])
app.include_router(journal_router, prefix="/api", tags=["journal"])
app.include_router(roadmap_router, prefix="/api/roadmap", tags=["roadmap"])


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000, reload=False)
