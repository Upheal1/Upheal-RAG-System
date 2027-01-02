"""Regression tests for safety, auth and persistence bugs found in the audit."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch
from uuid import uuid4

import jwt
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from services.architect.pipeline import retrieve_candidates, run_architect_pipeline
from services.chat.schemas import ChatRequest
from services.chat.service import ChatService, ChatSessionNotFoundError
from services.director.evaluator import DirectorEvaluator, MutationTrigger
from services.gateway import orchestrator
from services.gateway.auth_middleware import (
    AuthenticatedUser,
    _decode_token,
    get_current_user,
)
from services.gateway.main import app, limiter, rate_limit_key
from services.knowledge_base.chroma_adapter import ChromaKnowledgeBase
from services.knowledge_base.stats import count_indexed_documents
from services.shared.schemas import RetrievalQuery, UserContext
from tests.fixtures.clinical_tasks import SAFETY_EDGE_CASE_TASKS, SAMPLE_TASKS

USER_ID = "3a6b4a4c-48cf-461e-8372-82462be57e6e"
KEY_ID = "11111111-2222-4333-8444-555555555555"


def full_answers(value: int = 1, q9: int = 0) -> dict:
    answers = {f"gad7_q{i}": value for i in range(1, 8)}
    answers.update({f"phq9_q{i}": value for i in range(1, 10)})
    answers["phq9_q9"] = q9
    return answers


@pytest.fixture
def kb():
    mock = MagicMock()
    mock.retrieve_tasks.side_effect = lambda q, u, top_k: [
        t.model_copy(deep=True) for t in SAMPLE_TASKS[:top_k]
    ]
    with patch.object(orchestrator, "_kb", mock):
        yield mock


@pytest.fixture
def persisted():
    with patch.object(orchestrator, "_spawn_persist") as spawn:
        yield spawn


@pytest.fixture
def client(kb, persisted):
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        user_id=USER_ID
    )
    limiter.enabled = False
    yield TestClient(app)
    limiter.enabled = True
    app.dependency_overrides.pop(get_current_user, None)


class TestCrisisGate:
    @pytest.mark.parametrize("path", ["/api/assess", "/api/roadmap"])
    @pytest.mark.parametrize(
        "body",
        [
            {"answers": full_answers(q9=1)},
            {"raw_forms_json": {"answers": full_answers(q9=3)}},
            {
                "answers": full_answers(),
                "raw_forms_json": {"risk_flags": {"suicidal": True}},
            },
            {"answers": full_answers(), "raw_forms_json": {"answers": {"phq9_q9": 2}}},
            {"answers": {"phq9_q9": 2}},  # incomplete form must not mask it
        ],
    )
    def test_reported_ideation_is_red(self, client, path, body):
        resp = client.post(path, json=body)
        assert resp.status_code == 200
        data = resp.json()
        assert data["safety_status"] == "RED"
        assert data["next_checkup_days"] == 1
        assert [t["task_id"] for t in data["suggested_tasks"]] == [
            "emergency_resources"
        ]
        assert data["days"] == []

    @pytest.mark.parametrize("locale", ["en", "ar"])
    def test_egyptian_numbers_are_shown(self, client, locale):
        body = {"answers": full_answers(q9=1), "locale": locale}
        data = client.post("/api/assess", json=body).json()
        task = data["suggested_tasks"][0]
        assert {h["number"] for h in task["metadata"]["hotlines"]} == {"123", "16328"}
        for number in ("123", "16328"):
            assert number in data["overview_paragraph"]
            assert number in task["content"]

    def test_flag_inside_list_payload(self, client):
        body = {
            "answers": full_answers(),
            "raw_forms_json": [{"risk_flags": {"suicidal": True}}],
        }
        assert client.post("/api/assess", json=body).json()["safety_status"] == "RED"

    def test_red_even_when_kb_is_down(self, client, kb):
        kb.retrieve_tasks.side_effect = RuntimeError("down")
        resp = client.post("/api/assess", json={"answers": full_answers(q9=1)})
        assert resp.json()["safety_status"] == "RED"

    @pytest.mark.parametrize("flag", [False, "false", None])
    def test_no_false_alarm(self, client, flag):
        body = {
            "answers": full_answers(),
            "raw_forms_json": {"risk_flags": {"suicidal": flag}},
        }
        assert client.post("/api/assess", json=body).json()["safety_status"] == "GREEN"

    def test_risky_passages_are_never_recommended(self):
        ctx = UserContext(user_id="u", timestamp="t", form_scores={"anxiety": 50})
        roadmap = run_architect_pipeline(
            ctx, [*SAFETY_EDGE_CASE_TASKS, *SAMPLE_TASKS], top_n=10
        )
        shown = roadmap.suggested_tasks + [d.task for d in roadmap.days]
        assert shown and not any(t.safety_risk for t in shown)


class TestAssessRequest:
    def test_nested_answers_are_scored(self, client):
        flat = client.post("/api/assess", json={"answers": full_answers(3)}).json()
        nested = client.post(
            "/api/assess", json={"raw_forms_json": {"answers": full_answers(3)}}
        ).json()
        assert nested["severity"]["anxiety"] == "Severe"
        for key in ("severity", "anxiety_probability", "depression_probability"):
            assert nested[key] == flat[key]

    @pytest.mark.parametrize("path", ["/api/assess", "/api/roadmap"])
    @pytest.mark.parametrize(
        "body", [{"answers": {"gad7_q1": 1}}, {"screen_time_minutes": "lots"}]
    )
    def test_bad_input_is_422(self, client, path, body):
        assert client.post(path, json=body).status_code == 422

    def test_plan_draws_on_more_than_top_n_tasks(self, client):
        data = client.post("/api/assess", json={"answers": full_answers()}).json()
        assert len(data["suggested_tasks"]) == 5
        assert len({d["task"]["task_id"] for d in data["days"]}) > 5


class TestAuth:
    def test_key_id_is_not_accepted_as_hmac_secret(self, monkeypatch):
        monkeypatch.setenv("SUPABASE_JWT_SECRET", KEY_ID)
        monkeypatch.delenv("ALLOW_UNVERIFIED_JWT", raising=False)
        forged = jwt.encode(
            {"sub": USER_ID, "exp": int(time.time()) + 60}, KEY_ID, algorithm="HS256"
        )
        with pytest.raises(HTTPException) as exc:
            _decode_token(forged)
        assert exc.value.status_code == 401

    def test_rate_limit_is_per_user(self):
        def key(user_id):
            request = MagicMock()
            request.state.user = AuthenticatedUser(user_id=user_id)
            return rate_limit_key(request)

        assert key("a") != key("b")

    def test_debug_endpoint_is_off_by_default(self, client):
        assert client.get("/debug/paths").status_code == 404


class TestPersistence:
    def _run(self, response):
        hooks = {}

        def make(table):
            hook = hooks.setdefault(table, MagicMock())
            hook.fetch_one.return_value = None
            hook.insert_row.return_value = {"id": "r1"}
            return hook

        with patch("services.shared.state.SupabaseSyncHook", side_effect=make):
            orchestrator._persist_assessment_to_supabase(
                USER_ID, response, full_answers(), 10, "ar"
            )
        return hooks

    def test_rows_use_the_jwt_user_id(self, kb, persisted):
        response = orchestrator.run_assessment_chain(USER_ID, {}, 0)
        hooks = self._run(response)
        for table in ("assessment_responses", "roadmaps"):
            assert hooks[table].insert_row.call_args[0][0]["user_id"] == USER_ID
        row = hooks["assessment_responses"].insert_row.call_args[0][0]
        assert row["locale"] == "ar"

    def test_crisis_is_recorded_without_an_active_roadmap(self, persisted):
        response = orchestrator.run_assessment_chain(
            USER_ID, {"answers": full_answers(q9=2)}, 0
        )
        persisted.assert_called_once()
        assert set(self._run(response)) == {"assessment_responses"}


class TestChat:
    def _service(self, owned: bool) -> ChatService:
        db = MagicMock()
        select = db.table.return_value.select.return_value
        select.eq.return_value.eq.return_value.execute.return_value.data = (
            [{"id": "s"}] if owned else []
        )
        select.eq.return_value.order.return_value.execute.return_value.data = []
        self.db = db
        return ChatService(supabase_client=db)

    def test_cannot_post_into_another_users_session(self):
        service = self._service(owned=False)
        with pytest.raises(ChatSessionNotFoundError):
            service.send_message(USER_ID, ChatRequest(session_id="s", message="hello"))
        self.db.table.return_value.insert.assert_not_called()

    def test_own_session_works(self):
        reply = self._service(owned=True).send_message(
            USER_ID, ChatRequest(session_id="s", message="hello")
        )
        assert reply.session_id == "s"
        assert "safety_status" not in reply.assistant_message.metadata

    @pytest.mark.parametrize(
        "message,expected",
        [("I want to die", "emergency number"), ("أريد أن أموت", "الطوارئ")],
    )
    def test_crisis_guidance_survives_storage_failure(self, message, expected):
        db = MagicMock()
        db.table.side_effect = RuntimeError("db down")
        reply = ChatService(supabase_client=db).send_message(
            USER_ID, ChatRequest(message=message)
        )
        assert reply.assistant_message.metadata["safety_status"] == "RED"
        assert expected in reply.assistant_message.content


class TestRetrievalAndDirector:
    def test_adapter_is_called_with_its_real_signature(self):
        kb = MagicMock(spec=ChromaKnowledgeBase)
        kb.is_healthy.return_value = True

        def retrieve(query: RetrievalQuery, user_context: UserContext, *, top_k=5):
            assert query.query_text and user_context.user_id == "u"
            return list(SAMPLE_TASKS[:top_k])

        kb.retrieve_tasks.side_effect = retrieve
        ctx = UserContext(user_id="u", timestamp="t", user_stats={"level": 5})
        assert retrieve_candidates(ctx, RetrievalQuery(), chroma_kb=kb)

    def test_quick_skips_raise_frustration_signal(self):
        db = MagicMock()
        rows = [{"interaction_type": "SKIPPED", "completion_time": None}] * 6
        query = db.table.return_value.select.return_value.eq.return_value
        query.gte.return_value.execute.return_value.data = rows
        result = DirectorEvaluator(db).evaluate_user(uuid4())
        assert MutationTrigger.FRUSTRATION_SIGNAL in {
            r.trigger for r in result.recommendations
        }

    def test_document_count_is_real(self, monkeypatch):
        monkeypatch.setenv("UPHEAL_CHROMA_COLLECTION", "clinical_rag_mini")
        assert count_indexed_documents("data/vector_db_mini") > 100
        monkeypatch.setenv("UPHEAL_CHROMA_COLLECTION", "missing")
        assert count_indexed_documents("data/vector_db_mini") == 0

    def test_status_without_supabase_asks_for_assessment(self, client, monkeypatch):
        monkeypatch.delenv("UPHEAL_SUPABASE_URL", raising=False)
        monkeypatch.delenv("UPHEAL_SUPABASE_KEY", raising=False)
        resp = client.get(f"/api/roadmap/{USER_ID}/status")
        assert resp.status_code == 200
        assert resp.json()["assessment_required"] is True
