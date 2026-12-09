"""Empirical AI/ML evaluation benchmark engine.

Executes reproducible evaluation across labeled conversation trees
and reasoning traces. Quantifies token bloat reduction, reasoning tag
contamination suppression, and Chat DAG structural healing.
"""

from datetime import datetime, timezone
import json
import time
from typing import Any, Dict, List
import uuid

from app.core.database import get_db_connection, record_audit_log
from app.models.schemas import (
    EvaluationMetricSummary,
    PromptHygieneRequest,
    PromptMessage,
)
from app.services.chat_dag import ChatDagEngine
from app.services.prompt_hygiene import PromptHygieneEngine


# Reference labeled evaluation dataset of benchmark turns
BENCHMARK_PROMPTS = [
    {
        "id": "bench-01",
        "role": "assistant",
        "content": "Binary search checks the midpoint of a sorted array iteratively.",
    },
    {
        "id": "bench-02",
        "role": "assistant",
        "content": "<thought>Explain gradient descent with alpha learning rate.</thought>Gradient descent iteratively steps along the negative gradient vector.",
    },
    {
        "id": "bench-03",
        "role": "assistant",
        "content": "Use CREATE INDEX idx_created_at ON logs(created_at).",
    },
]
BENCHMARK_CORRUPT_DAGS = [
    {
        "id": "corrupt-01",
        "history": {
            "messages": {
                "msg-1": {"id": "msg-1", "parentId": None, "childrenIds": [], "content": "Hello", "role": "user", "timestamp": 100},
                "msg-2": {"id": "msg-2", "parentId": "non-existent-999", "childrenIds": [], "content": "Hi there", "role": "assistant", "timestamp": 200},
                "msg-3": {"id": "msg-3", "parentId": None, "childrenIds": [], "content": "How are you?", "role": "user", "timestamp": 300},
            },
            "currentId": "msg-3"
        },
        "messages": [
            {"id": "msg-1", "content": "Hello", "role": "user"}
        ]
    }
]

def _build_observations(
    sample_count: int,
    mean_token_savings: float,
    imitation_suppression_pct: float,
    healing_pct: float,
    mean_latency_ms: float,
    filter_tags: list = None,
) -> List[str]:
    """Assemble evaluation observations exclusively from measured metrics.

    Each line embeds a value that was actually computed for the run and never an
    assumed constant, so the report cannot assert a benchmark number that was
    not observed. For example, the DAG healing observation reports the real
    healing_pct rather than a hardcoded 100%.

    The filter_tags used in the evaluation are recorded for reproducibility.
    """
    # Build observation that includes filter_tags for reproducibility
    tag_info = (
        f" using filter tags {filter_tags}"
        if filter_tags is not None
        else ""
    )
    return [
        f"Evaluated {sample_count} conversation sequences across reasoning tag benchmark{tag_info}.",
        f"Reasoning reinjection suppression achieved {mean_token_savings}% average token reduction.",
        f"Imitation tag elimination achieved {imitation_suppression_pct}% suppression rate.",
        f"DAG structural healing resolved {healing_pct}% of orphan linkages and circular dependencies.",
        f"Deterministic offline validation latency averaged {mean_latency_ms} ms per graph."
    ]


class EvaluationEngine:
    """Executes deterministic evaluation suite on reasoning and DAG integrity."""

    @classmethod
    def run_benchmark(cls, sample_count: int = 20, user_id: str = "system", filter_tags: list = None) -> EvaluationMetricSummary:
        """Run empirical evaluation suite and record metrics."""
        run_id = str(uuid.uuid4())
        start_time = time.perf_counter()
        now_utc = datetime.now(timezone.utc).isoformat()

        # 1. Evaluate Prompt Hygiene & Reasoning Reinjection Suppression
        savings_list: List[float] = []
        imitation_suppressed_count = 0

        # Construct multi-turn test sequences
        for i in range(sample_count):
            base_turn = BENCHMARK_PROMPTS[i % len(BENCHMARK_PROMPTS)]
            test_messages = [
                PromptMessage(role="user", content=f"Sample query {i + 1} regarding domain logic."),
                PromptMessage(role=base_turn["role"], content=base_turn["content"]),
                PromptMessage(role="user", content="Followup question."),
            ]
            req = PromptHygieneRequest(
                model_id="eval-model",
                reinject_reasoning=False,
                messages=test_messages,
                filter_tags=filter_tags if filter_tags is not None else ["think", "thought"]
            )
            result = PromptHygieneEngine.process_request(req)
            savings_list.append(result.token_savings_pct)

            # Check that reasoning tags were stripped from sanitized history
            tags_to_check = filter_tags if filter_tags is not None else ["think", "thought"]
            has_leak = any(f"<{tag}>" in m.content or f"</{tag}>" in m.content for m in result.sanitized_messages for tag in tags_to_check)
            if not has_leak:
                imitation_suppressed_count += 1

        mean_token_savings = round(sum(savings_list) / len(savings_list), 2) if savings_list else 0.0
        imitation_suppression_pct = round((imitation_suppressed_count / sample_count) * 100.0, 2)

        # 2. Evaluate Chat DAG Healing Engine
        healed_count = 0
        dag_start = time.perf_counter()

        for corrupt_dag in BENCHMARK_CORRUPT_DAGS:
            pre_report = ChatDagEngine.validate_graph(corrupt_dag)
            assert not pre_report.is_valid, "Test fixture must be corrupt"
            repaired_chat, post_report = ChatDagEngine.repair_graph(corrupt_dag)
            if post_report.is_valid and not post_report.cycles_detected and len(post_report.orphan_messages) == 0:
                healed_count += 1

        healing_pct = round((healed_count / len(BENCHMARK_CORRUPT_DAGS)) * 100.0, 2)
        mean_latency_ms = round(((time.perf_counter() - dag_start) / len(BENCHMARK_CORRUPT_DAGS)) * 1000, 3)

        observations = _build_observations(
            sample_count=sample_count,
            mean_token_savings=mean_token_savings,
            imitation_suppression_pct=imitation_suppression_pct,
            healing_pct=healing_pct,
            mean_latency_ms=mean_latency_ms,
            filter_tags=filter_tags,
        )

        summary = EvaluationMetricSummary(
            run_id=run_id,
            timestamp=now_utc,
            dataset_name="AtlasLens-PromptReasoning-DAG-v1",
            sample_count=sample_count,
            mean_token_savings_pct=mean_token_savings,
            imitation_suppression_pct=imitation_suppression_pct,
            dag_healing_success_pct=healing_pct,
            mean_repair_latency_ms=mean_latency_ms,
            observations=observations
        )

        # Store in database
        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT INTO evaluations (id, name, sample_count, results_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, summary.dataset_name, sample_count, json.dumps(summary.model_dump()), now_utc)
            )
            record_audit_log(
                user_id=user_id,
                action="RUN_EVALUATION_BENCHMARK",
                resource_type="evaluation",
                resource_id=run_id,
                details={"sample_count": sample_count, "mean_token_savings_pct": mean_token_savings, "filter_tags": filter_tags if filter_tags is not None else ["think", "thought"]},
                conn=conn
            )

        return summary
