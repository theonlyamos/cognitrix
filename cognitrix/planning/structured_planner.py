"""Structured task planning with Pydantic validation."""

import json
import logging

from pydantic import ValidationError

from cognitrix.agents.base import Agent
from cognitrix.models.tool import Tool
from cognitrix.prompts.planning import (
    PLANNING_SYSTEM_PROMPT,
    PLANNING_USER_TEMPLATE,
    Step,
    TaskPlan,
    get_budget_info,
    get_constraints_info,
)
from cognitrix.providers.base import LLM

logger = logging.getLogger('cognitrix.log')


class PlanningError(Exception):
    """Planning generation error."""
    pass


class StructuredPlanner:
    """Generates structured, validated plans using LLM."""

    def __init__(self, llm: LLM):
        self.llm = llm

    async def create_plan(
        self,
        task: str,
        available_agents: list[Agent],
        available_tools: list[Tool],
        budget: float = None,
        constraints: list[str] = None,
        always_available: list[str] | None = None,
    ) -> TaskPlan:
        """
        Generate a structured plan for a task.
        
        Args:
            task: Description of the task
            available_agents: List of agents that can be assigned
            available_tools: List of tools available
            budget: Optional budget constraint
            constraints: Optional list of constraints
            
        Returns:
            Validated TaskPlan
            
        Raises:
            PlanningError: If plan generation fails after retries
        """
        # Build prompt with budget and constraints
        budget_info = get_budget_info(budget)
        constraints_info = get_constraints_info(constraints or [])

        prompt = PLANNING_USER_TEMPLATE.format(
            task=task,
            agents=self._format_agents(available_agents),
            tools=self._format_tools(available_tools),
            budget_info=budget_info,
            constraints=constraints_info
        )

        messages = [
            {'role': 'system', 'content': PLANNING_SYSTEM_PROMPT},
            {'role': 'user', 'content': prompt}
        ]

        planner_llm = self.llm
        if planner_llm is not None and not getattr(planner_llm, 'is_headless_harness', False):
            from cognitrix.providers import harness, side

            provider = str(getattr(planner_llm, 'provider', '') or '').strip().lower()
            if harness.is_harness(provider):
                key = harness.harness_key(provider)
                if key in harness.HEADLESS_HARNESSES:
                    model = side.harness_model_for_tier(
                        key, tier='flagship', source_model=str(getattr(planner_llm, 'model', '') or ''),
                    )
                    planner_llm = side.HeadlessHarnessLLM(
                        provider=key,
                        model=model,
                        tier='flagship',
                        strict_tool_free=(key in harness.STRICT_TOOL_FREE_HARNESSES),
                        response_format={'type': 'json_object'},
                    )

        # Generate with retry for valid JSON
        for attempt in range(3):
            if attempt:
                from cognitrix.tasks.accounting import current_task_accounting

                accounting = current_task_accounting()
                if accounting is not None:
                    await accounting.consume_retry()
            try:
                # Generate plan with JSON response format forced
                response = await planner_llm(messages, stream=False, response_format={"type": "json_object"})

                # Extract response text
                if hasattr(response, 'llm_response'):
                    response_text = response.llm_response
                else:
                    # Handle generator/iterator
                    response_text = ""
                    async for chunk in response:
                        if hasattr(chunk, 'current_chunk'):
                            response_text += chunk.current_chunk
                        elif isinstance(chunk, str):
                            response_text += chunk

                # Parse JSON from response
                plan = self._parse_plan_response(response_text)

            except (json.JSONDecodeError, ValidationError, PlanningError) as e:
                logger.warning(f"Plan parsing failed (attempt {attempt + 1}): {e}")

                if attempt == 2:
                    # Use fallback plan instead of crashing
                    logger.warning("Plan parsing failed after 3 attempts, using fallback plan")
                    return self._create_fallback_plan(task)

                # Add error feedback to prompt
                response_text = response_text if 'response_text' in locals() else ""
                messages.append({
                    'role': 'assistant',
                    'content': response_text
                })
                messages.append({
                    'role': 'user',
                    'content': f"The previous response was invalid: {e}. You MUST return ONLY valid JSON starting with {{ and ending with }}. No markdown, no explanations."
                })
                continue

            # Capability validation is not a formatting problem.  Retrying the
            # same planner and eventually returning a tool-free fallback would
            # silently change the requested task, so surface it immediately.
            # Tools every step gets anyway are not something to plan around;
            # a plan that names one is still a good plan.
            given = {str(name) for name in (always_available or [])}
            if given:
                for step in plan.steps:
                    step.required_tools = [t for t in step.required_tools if t not in given]
            self._validate_references(plan, available_agents, available_tools)
            logger.info(f"Generated plan with {len(plan.steps)} steps")
            return plan

        # Fallback if loop completes without returning
        return self._create_fallback_plan(task)

    def _parse_plan_response(self, response_text: str) -> TaskPlan:
        """Extract and parse JSON from LLM response."""
        import re

        # Try to extract JSON from markdown code blocks
        json_patterns = [
            r'```json\s*(.*?)\s*```',  # Markdown JSON block
            r'```\s*(.*?)\s*```',       # Generic code block
            r'(\{.*\})',                 # Raw JSON object
        ]

        for pattern in json_patterns:
            match = re.search(pattern, response_text, re.DOTALL)
            if match:
                json_str = match.group(1)
                try:
                    data = json.loads(json_str)
                    return TaskPlan(**data)
                except (json.JSONDecodeError, ValidationError):
                    continue

        # Try parsing entire response as JSON
        try:
            data = json.loads(response_text)
            return TaskPlan(**data)
        except (json.JSONDecodeError, ValidationError):
            pass

        raise PlanningError(f"Could not extract valid JSON from response: {response_text[:200]}...")

    def _validate_references(
        self,
        plan: TaskPlan,
        available_agents: list[Agent],
        available_tools: list[Tool]
    ):
        """Validate that plan references existing agents and tools."""
        agents_by_name = {a.name: a for a in available_agents}
        tool_names = {t.name for t in available_tools}

        for step in plan.steps:
            # Validate agent reference
            if step.assigned_agent != "auto" and step.assigned_agent not in agents_by_name:
                logger.warning(f"Step {step.step_number} references unknown agent: {step.assigned_agent}")
                step.assigned_agent = "auto"

            unknown = [tool for tool in step.required_tools if tool not in tool_names]
            if unknown:
                raise PlanningError(
                    f"Step {step.step_number} requires unavailable exact tool name(s): "
                    + ", ".join(unknown)
                )

            if not step.required_tools:
                continue
            capable = [
                agent for agent in available_agents
                if bool(agent.llm.supports_tool_use)
                and set(step.required_tools).issubset(
                    {tool.name for tool in (agent.tools or [])}
                )
            ]
            assigned = agents_by_name.get(step.assigned_agent)
            if assigned not in capable:
                if not capable:
                    raise PlanningError(
                        f"Step {step.step_number} has no agent capable of exact tool set: "
                        + ", ".join(step.required_tools)
                    )
                step.assigned_agent = capable[0].name

    def _create_fallback_plan(self, task: str) -> TaskPlan:
        """Create a simple plan when JSON parsing fails."""
        logger.info(f"Creating fallback plan for task: {task[:50]}...")

        return TaskPlan(
            steps=[
                Step(
                    step_number=1,
                    title="Research & Complete Task",
                    description=task,
                    expected_output="Complete analysis deliverable",
                    assigned_agent="auto",
                    required_tools=[],
                    dependencies=[],
                    verification_criteria="Task completed successfully with all requested information"
                )
            ],
            # Read compatibility only; omitted from TaskPlan's advertised
            # schema and from every planner request.
            fallback_strategy="Single-step execution - research and complete the task",
        )

    def _format_agents(self, agents: list[Agent]) -> str:
        """Format agent list for prompt."""
        lines = []
        for agent in agents:
            tools = [t.name for t in agent.tools]
            lines.append(f"- {agent.name}: {agent.system_prompt[:100]}... Tools: {tools}")
        return "\n".join(lines)

    def _format_tools(self, tools: list[Tool]) -> str:
        """Format tool list for prompt."""
        lines = []
        for tool in tools:
            lines.append(f"- {tool.name}: {tool.description}")
        return "\n".join(lines)

    def get_execution_order(self, plan: TaskPlan) -> list[list[Step]]:
        """
        Convert plan to execution batches respecting dependencies.
        
        Returns:
            List of batches where steps in each batch can execute in parallel
        """
        completed = set()
        batches = []
        steps_by_num = {s.step_number: s for s in plan.steps}

        while len(completed) < len(plan.steps):
            # Find steps ready to execute
            ready = [
                s for s in plan.steps
                if s.step_number not in completed
                and all(d in completed for d in s.dependencies)
            ]

            if not ready:
                incomplete = [s.step_number for s in plan.steps if s.step_number not in completed]
                raise PlanningError(f"Circular dependency or stuck plan. Incomplete: {incomplete}")

            batches.append(ready)
            completed.update(s.step_number for s in ready)

        return batches

    def estimate_total_duration(self, plan: TaskPlan) -> str:
        """Estimate total task duration based on steps."""
        duration_map = {'short': 1, 'medium': 2, 'long': 3}

        # Calculate based on execution batches
        batches = self.get_execution_order(plan)
        total_units = sum(
            max(duration_map.get(getattr(s, "estimated_duration", "medium"), 2) for s in batch)
            for batch in batches
        )

        if total_units <= 3:
            return "short"
        elif total_units <= 8:
            return "medium"
        else:
            return "long"
