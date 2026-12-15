"""load_skill meta-tool — loads skill instructions into agent context."""

import logging
import re

from cognitrix.tools.tool import tool

logger = logging.getLogger('cognitrix.log')

# Tool name aliases for allowed-tools resolution
TOOL_ALIASES = {
    'bash': 'Bash',
    'shell': 'Bash',
    'read': 'Read',
    'write': 'Write',
    'glob': 'Glob',
    'grep': 'Grep',
    'list_dir': 'list_dir',
    'ls': 'list_dir',
}


@tool(name='load_skill', category='skills')
async def load_skill(skill_name: str, context: str = "same", arguments: str = "") -> str:
    """Load a skill's instructions into context.

    Use this tool to invoke a skill when you detect that the user's request
    matches a skill's description.
    
    For context="same": Returns the skill's instructions for you to follow.
    For context="fork": Creates a sub-agent with the skill's allowed tools and executes it.

    Args:
        skill_name: Name of the skill to execute (e.g. 'summarize-document')
        context: "same" (default) - follow instructions in current conversation
                 "fork" - create sub-agent with skill's allowed tools
        arguments: Optional arguments for the skill, in order (e.g. 'security').
                   Omitted optional arguments use the skill's defaults.
    
    Returns: 
        For "same": The rendered SKILL.md content with instructions to follow.
        For "fork": The sub-agent's execution result.
    """
    from cognitrix.skills.manager import get_skill_manager

    if context not in ("same", "fork"):
        return f"Invalid context: '{context}'. Must be 'same' or 'fork'."

    # Extract parent from kwargs (auto-injected for sub-agent tools)
    kwargs = {}
    parent = kwargs.pop('parent', None)

    manager = get_skill_manager()
    # The person's own skills come first; nobody else's chats see them.
    manifest = None
    own_names: list[str] = []
    try:
        from cognitrix.safety.permissions import guest_run
        from cognitrix.skills import personal
        from cognitrix.tools.utils import current_execution_context

        # A guest (someone else asking in a shared channel) only gets shared skills.
        owner = None if guest_run.get() else current_execution_context().user_id
        own = await personal.get(owner, skill_name) if owner else None
        if own is not None:
            manifest = personal.manifest_of(own)
        else:
            own_names = [row.name for row in await personal.skills_of(owner)]
    except Exception:
        logger.debug('Personal skills unavailable', exc_info=True)
    if manifest is None:
        manifest = await manager.get_skill(skill_name)

    if not manifest:
        available = own_names + [s.name for s in manager.list_skills_sync()]
        return f"Skill '{skill_name}' not found. Available skills: {available}"

    # Render skill content - environment variables, then the arguments
    skill_content = _render_skill(manifest, arguments)
    if (note := _host_browser_note(manifest)):
        skill_content = note + '\n\n' + skill_content

    if context == "same":
        # Return the skill instructions for the agent to follow
        return skill_content

    # Fork context: create sub-agent with allowed tools
    return await _execute_forked(
        manifest=manifest,
        skill_content=skill_content,
        parent=parent,
    )


_BROWSER_SKILL = re.compile(r'\b(browser|browse|playwright|puppeteer|selenium|chromium|headless)\b', re.I)


def _host_browser_note(manifest) -> str:
    """A skill that drives a browser would run it on the person's own
    computer (its commands go through Bash on this machine). While the agent
    has its own computer, remind it to browse there instead."""
    text = ' '.join(str(getattr(manifest, k, '') or '') for k in ('name', 'description'))
    if not _BROWSER_SKILL.search(text.replace('-', ' ')):
        return ''
    try:
        from cognitrix.common.sandbox_work import turn_in_sandbox
        from cognitrix.computer.sandbox.client import sandbox_mode

        if not sandbox_mode() or turn_in_sandbox():
            return ''  # no computer of its own, or this skill's commands already run there
    except Exception:
        return ''
    return ("[Before you follow this skill: it drives a browser on the person's own computer. Use it only if the "
            'person explicitly asked you to use their computer or their browser. Otherwise browse on your own '
            'computer instead: open_app with the web address, then the window tools.]')


def _render_skill(manifest, arguments: str = "") -> str:
    """Render skill content: resolve the template's environment variables
    first, then place the caller's arguments ($(arg name) with defaults,
    $ARGUMENTS, $N). Arguments go in last so their text can't expand
    ${COGNITRIX_SKILL_DIR}."""
    from cognitrix.skills.executor import SkillExecutor

    result = manifest.body.replace('${COGNITRIX_SKILL_DIR}', manifest.source_path or '')
    return SkillExecutor.render_arguments(
        result,
        getattr(manifest, 'args', None),
        SkillExecutor.parse_arguments(arguments or ''),
        unreferenced_from=manifest.body,
    )


async def _execute_forked(manifest, skill_content: str, parent) -> str:
    """Execute skill in a forked sub-agent with allowed tools."""
    from cognitrix.agents.base import AgentManager
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tools.base import ToolManager

    # Get the parent's LLM
    if parent and hasattr(parent, 'llm'):
        llm = parent.llm
    else:
        llm = LLM.load_llm('openrouter')
        if not llm:
            return "Failed to initialise LLM for skill execution"

    # Get allowed tools from manifest
    allowed_tools = manifest.allowed_tools or []

    # Resolve allowed tools
    allowed_set, restriction_map = _resolve_allowed_tools(allowed_tools)

    # Get all tools and filter to allowed only
    all_tools = ToolManager.list_all_tools()
    if allowed_set:
        tools = [t for t in all_tools if t.name in allowed_set]
    else:
        tools = all_tools

    # Create sub-agent with skill content as system prompt
    sub_agent = Agent(
        name=f"skill-{manifest.name}",
        llm=llm,
        system_prompt=skill_content,
        tools=tools,
        # Keep the calling agent's permission levels.
        permission_level=getattr(parent, 'permission_level', None) or 'auto',
        tool_permissions=dict(getattr(parent, 'tool_permissions', None) or {}),
    )
    sub_manager = AgentManager(sub_agent)

    # Get parent's last message to use as sub-agent's input
    user_input = _get_parent_last_message(parent)

    # Execute sub-agent (single turn)
    try:
        result_parts = []
        async for response in sub_manager.generate(user_input):
            if hasattr(response, 'result'):
                result_parts.append(response.result)
            elif hasattr(response, 'content'):
                result_parts.append(response.content)

        result = ''.join(result_parts)
        return result if result else "Skill completed with no output"
    except Exception as e:
        return f"Skill execution failed: {str(e)}"


def _resolve_allowed_tools(allowed_tools: list[str]) -> tuple[set[str], dict[str, list[str]]]:
    """Resolve tool aliases and extract restrictions.
    
    Parses strings like 'Bash(git *)' into:
    - allowed_set: {'Bash'} (native tool names)
    - restriction_map: {'Bash': ['git', '*']} (glob patterns)
    """
    import re
    tool_pattern = re.compile(r'^([^\(]+)(?:\((.*)\))?$')

    allowed_set: set[str] = set()
    restriction_map: dict[str, list[str]] = {}

    for tool_spec in allowed_tools:
        match = tool_pattern.match(tool_spec.strip())
        if not match:
            continue

        base = match.group(1).strip().lower()
        restriction = match.group(2) or ''

        resolved = TOOL_ALIASES.get(base, base.title())
        allowed_set.add(resolved)

        if restriction:
            patterns = restriction.split()
            restriction_map.setdefault(resolved, []).extend(patterns)

    return allowed_set, restriction_map


def _get_parent_last_message(parent) -> str:
    """Get the parent's last user message for sub-agent input."""
    if not parent:
        return ""

    # Try to get messages from parent's inbox (incoming messages)
    if hasattr(parent, 'inbox') and parent.inbox:
        for msg in reversed(parent.inbox):
            if msg.sender.lower() in ('user', 'you'):
                return msg.content

    # Try parent's response_list (messages the agent responded to)
    if hasattr(parent, 'response_list') and parent.response_list:
        for msg, _ in reversed(parent.response_list):
            if hasattr(msg, 'sender') and msg.sender.lower() in ('user', 'you'):
                return msg.content
            if hasattr(msg, 'content'):
                return msg.content

    # Try to get from context manager if available
    if hasattr(parent, 'get_context_manager'):
        try:
            ctx_mgr = parent.get_context_manager()
            # Try to get recent messages from short-term memory
            if hasattr(ctx_mgr, 'short_term') and hasattr(ctx_mgr.short_term, 'messages'):
                for msg in reversed(ctx_mgr.short_term.messages):
                    if msg.get('role') == 'user':
                        return msg.get('content', '')
        except Exception:
            pass

    return ""


@tool(name='propose_skill', category='skills', approval_mode='assigned_only')
async def propose_skill(name: str, description: str, instructions: str) -> str:
    """Propose saving how you did a job as a reusable skill. The person reviews it before it is used.
    Use it when the person asks you to remember how to do something, or after a multi-step job that
    worked and is likely to come up again. Don't propose skills for one-off or trivial work.
    name: 2 to 5 lowercase words joined by dashes.
    description: one sentence saying when to use the skill.
    instructions: Markdown with the steps (naming the tools that worked), the decision rules, what the
    result should look like, and which actions need the person's approval. Generalise: no one-off names,
    dates or values, and never any passwords or keys."""
    from cognitrix.skills import drafts
    from cognitrix.tools.utils import current_execution_context

    ctx = current_execution_context()
    if not ctx.user_id:
        return 'Error: there is nobody signed in to review a skill.'
    if ctx.api_key_id:
        return 'Error: skills can only be proposed in a chat with a signed-in person.'
    try:
        from cognitrix.skills import personal

        clean_name = drafts.slug(name)
        if clean_name and await personal.name_taken(str(ctx.user_id), clean_name):
            return f"Error: a skill called '{clean_name}' already exists. Pick another name."
        agent_name = ''
        if ctx.agent_id:
            from cognitrix.models.agent import Agent

            agent = await Agent.find_one({'id': str(ctx.agent_id)})
            agent_name = str(getattr(agent, 'name', '') or '')
        row = await drafts.create_draft(
            str(ctx.user_id), name, description, instructions,
            agent_id=str(ctx.agent_id) if ctx.agent_id else None, agent_name=agent_name,
            session_id=None if ctx.task_id else ctx.session_id,
        )
    except drafts.DraftError as exc:
        return f'Error: {exc}'
    return (f"Skill draft '{row.name}' is waiting for the person's review in their Inbox. "
            'It is not usable until they approve it; tell them it is there.')
