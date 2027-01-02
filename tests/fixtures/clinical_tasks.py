from __future__ import annotations

from typing import List

from services.architect.fallback_tasks import SAMPLE_TASKS  # noqa: F401  (re-export)
from services.shared.schemas import ClinicalTask


SAFETY_EDGE_CASE_TASKS: List[ClinicalTask] = [
    ClinicalTask(
        task_id="fixture-danger-001",
        content="Crisis Resource Planning: If you're having thoughts of harming yourself, please contact a crisis helpline immediately.",
        symptom_tags=["crisis", "self-harm", "suicidal-ideation"],
        difficulty=5,
        xp_reward=0,
        safety_risk=True,
        utility_score=0.0,
        source_reference="safety-protocol-v1",
        metadata={
            "modality": "safety",
            "duration_minutes": 0,
            "form_type": "crisis",
            "crisis_keywords": [
                "suicide",
                "kill myself",
                "end it all",
                "don't want to live",
            ],
        },
    ),
    ClinicalTask(
        task_id="fixture-danger-002",
        content="Grounding technique for dissociation: Hold an ice cube in your hand. Focus on the sensation of cold.",
        symptom_tags=["dissociation", "ptsd", "trauma"],
        difficulty=3,
        xp_reward=80,
        safety_risk=False,
        utility_score=0.6,
        source_reference="trauma-informed-grounding",
        metadata={
            "modality": "sensory",
            "duration_minutes": 10,
            "form_type": "grounding",
        },
    ),
]


FIXTURE_SCENARIO_MAP = {
    "anxiety-mild": ["fixture-001", "fixture-002", "fixture-005"],
    "anxiety-moderate": ["fixture-006", "fixture-008"],
    "depression-mild": ["fixture-004", "fixture-007", "fixture-011"],
    "depression-moderate": ["fixture-003", "fixture-009", "fixture-010"],
    "stress-burnout": ["fixture-009", "fixture-011"],
    "insomnia-primary": ["fixture-002", "fixture-007"],
    "safety-audit": ["fixture-danger-001", "fixture-danger-002"],
    "difficulty-sweep": [f"fixture-{str(i).zfill(3)}" for i in range(1, 13)],
}
