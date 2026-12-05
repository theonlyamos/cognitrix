
import pytest
from pydantic import ValidationError


def test_task_run_step_coerces_legacy_result_and_projects_legacy_plan_entry():
    from cognitrix.tasks.results import StepResult
    from cognitrix.tasks.step import TaskRunStep, TaskRunStepStatus

    step = TaskRunStep(
        run_id="run-1",
        step_index=2,
        title="Write report",
        description="Prepare the final report",
        expected_output="Markdown",
        verification_criteria="Contains findings",
        agent_name="Researcher",
        dependencies=None,
        status=TaskRunStepStatus.DONE,
        attempts=2,
        result="legacy step result",
        gate="passed",
        runtime_snapshot=None,
    )

    assert isinstance(step.result, StepResult)
    assert step.result.text == "legacy step result"
    assert step.dependencies == []
    assert step.runtime_snapshot is None
    assert step.to_plan_entry() == {
        "index": 2,
        "title": "Write report",
        "description": "Prepare the final report",
        "expected_output": "Markdown",
        "verification_criteria": "Contains findings",
        "agent_name": "Researcher",
        "dependencies": [],
        "status": "done",
        "attempts": 2,
        "result": "legacy step result",
        "gate": "passed",
    }


def test_task_run_step_typed_result_round_trips_through_model_dump():
    from cognitrix.tasks.results import StepResult
    from cognitrix.tasks.runtime import AgentRuntimeSnapshot, LLMRuntimeSnapshot
    from cognitrix.tasks.step import TaskRunStep

    snapshot = AgentRuntimeSnapshot(
        agent_id="agent-1",
        name="Researcher",
        system_prompt="Research carefully.",
        llm=LLMRuntimeSnapshot(provider="test", model="test-model"),
        tool_names=("Search",),
        tool_schemas=({
            "type": "function",
            "function": {
                "name": "Search",
                "description": "Search for relevant sources",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                },
            },
        },),
    )

    step = TaskRunStep(
        run_id="run-1",
        step_index=0,
        title="Collect",
        description="Collect data",
        result={
            "text": "collected",
            "artifacts": [{"id": "file-1", "mime_type": "text/csv"}],
            "structured_data": {"rows": 3},
            "citations": [{"url": "https://example.test/data"}],
            "warnings": ["one row omitted"],
            "usage": {"prompt_tokens": 5, "completion_tokens": 4},
        },
        runtime_snapshot=snapshot,
    )

    restored = TaskRunStep(**step.model_dump(mode="json"))

    assert isinstance(restored.result, StepResult)
    assert restored.result.structured_data == {"rows": 3}
    assert restored.result.artifacts[0]["id"] == "file-1"
    assert restored.runtime_snapshot == snapshot


def test_runtime_snapshot_rejects_secret_and_client_fields():
    from cognitrix.tasks.runtime import LLMRuntimeSnapshot

    with pytest.raises(ValidationError):
        LLMRuntimeSnapshot(provider="test", model="m", api_key="secret")
    with pytest.raises(ValidationError):
        LLMRuntimeSnapshot(provider="test", model="m", client=object())


def test_required_tools_preserves_unknown_empty_and_exact_allowlist():
    from cognitrix.tasks.step import TaskRunStep

    unknown = TaskRunStep(run_id="r", step_index=0, title="a", required_tools=None)
    none = TaskRunStep(run_id="r", step_index=1, title="b", required_tools=[])
    exact = TaskRunStep(
        run_id="r", step_index=2, title="c", required_tools=["Search", "Write File"]
    )

    assert unknown.required_tools is None
    assert none.required_tools == []
    assert exact.required_tools == ["Search", "Write File"]


