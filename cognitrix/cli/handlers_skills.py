"""CLI handlers for the `cognitrix skills` subcommand."""

import asyncio
import sys
from pathlib import Path

from rich import print as rprint
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from cognitrix.skills.manager import get_skill_manager
from cognitrix.skills.models import SkillEventType
from cognitrix.skills.parser import SkillParseError, SkillParser
from cognitrix.tools.utils import trusted_local_execution

console = Console()


async def _trusted_cli_skill_events(executor, manifest, arguments):
    with trusted_local_execution():
        async for event in executor.execute(
            manifest, arguments, interface='cli'
        ):
            yield event


def manage_skills(args):
    """Entry point for `cognitrix skills` subcommand."""
    asyncio.run(_manage_skills_async(args))


async def _manage_skills_async(args):
    """Async handler for skill management commands."""
    manager = get_skill_manager()

    # Ensure skills are discovered
    await manager.discover_all()

    if args.validate:
        await _validate_skill(args.validate)
    elif args.show:
        await _show_skill(manager, args.show)
    elif args.create:
        await _create_skill(manager, args)
    elif args.install:
        await _install_skill(manager, args.install)
    elif args.remove:
        await _remove_skill(manager, args.remove)
    elif args.run:
        # Parse --arg key=value arguments into a dict
        skill_args_dict = {}
        if hasattr(args, 'skill_args') and args.skill_args:
            for arg in args.skill_args:
                if '=' in arg:
                    key, value = arg.split('=', 1)
                    skill_args_dict[key] = value

        # Build arguments list - combine name (if it looks like a file path) and positional args
        positional_args = []
        if args.name and args.name not in [args.run]:
            # args.name is the first positional arg (could be a file path or skill arg)
            positional_args.append(args.name)
        if hasattr(args, 'args') and args.args:
            positional_args.extend(args.args)

        # Determine arguments: dict takes priority, then positional args as list
        if skill_args_dict:
            arguments = skill_args_dict
        elif positional_args:
            arguments = positional_args
        else:
            arguments = ''

        ok = await _run_skill(manager, args.run, arguments,
                              provider=getattr(args, 'provider', '') or '', model=getattr(args, 'model', '') or '')
        if not ok:
            sys.exit(1)
    elif args.search:
        await _search_skills(manager, args.search)
    elif args.list or not args.name:
        await _list_skills(manager)
    elif args.name:
        await _show_skill(manager, args.name)


async def _list_skills(manager):
    """List all installed skills."""
    skills = await manager.list_skills()

    if not skills:
        rprint("[yellow]No skills installed.[/yellow]")
        rprint("Install skills with: cognitrix skills --install <path|url|name>")
        rprint("Create a new skill: cognitrix skills --create")
        return

    table = Table(title="Installed Skills", show_lines=True)
    table.add_column("Name", style="cyan", min_width=20)
    table.add_column("Description", style="white", max_width=60)
    table.add_column("Category", style="green")
    table.add_column("Version", style="dim")
    table.add_column("Scope", style="yellow")

    for skill in skills:
        scope = "project" if skill.source_path and '.agents' in str(skill.source_path) and not str(skill.source_path).startswith(str(Path.home())) else "global"
        if skill.source_path and 'builtin' in str(skill.source_path):
            scope = "built-in"
        table.add_row(
            f"/{skill.name}",
            skill.description[:60] + ("..." if len(skill.description) > 60 else ""),
            skill.category,
            skill.version,
            scope,
        )

    console.print(table)


async def _show_skill(manager, name: str):
    """Show details of a specific skill."""
    skill = await manager.get_skill(name)
    if not skill:
        rprint(f"[red]Skill '{name}' not found.[/red]")
        return

    # Metadata panel
    meta = f"""[cyan]Name:[/cyan] /{skill.name}
[cyan]Description:[/cyan] {skill.description}
[cyan]Version:[/cyan] {skill.version}
[cyan]Author:[/cyan] {skill.author or '(none)'}
[cyan]Category:[/cyan] {skill.category}
[cyan]Tags:[/cyan] {', '.join(skill.tags) if skill.tags else '(none)'}
[cyan]User Invocable:[/cyan] {skill.user_invocable}
[cyan]Model Invocable:[/cyan] {not skill.disable_model_invocation}
[cyan]Context:[/cyan] {skill.context or 'same'}
[cyan]Allowed Tools:[/cyan] {', '.join(skill.allowed_tools) if skill.allowed_tools else 'all'}
[cyan]Safety:[/cyan] risk={skill.safety.risk_level.value}, approval={skill.safety.requires_approval}
[cyan]Source:[/cyan] {skill.source_path or skill.source_url or '(unknown)'}"""

    console.print(Panel(meta, title=f"Skill: {skill.name}", border_style="cyan"))

    if skill.argument_hint:
        rprint(f"\n[green]Usage:[/green] /{skill.name} {skill.argument_hint}")

    if skill.body:
        console.print(Panel(skill.body, title="Instructions", border_style="dim"))


async def _create_skill(manager, args):
    """Interactive skill creation wizard."""
    rprint("[bold cyan]Create a New Skill[/bold cyan]\n")

    name = Prompt.ask("Skill name (lowercase, hyphens)", default="my-skill")
    description = Prompt.ask("Description (what it does & when to use)")
    category = Prompt.ask("Category", default="general")

    scope = Prompt.ask(
        "Scope",
        choices=["global", "project"],
        default="global",
    )
    project_scope = scope == "project"

    rprint("\n[dim]Enter the skill instructions (markdown). Type 'END' on a new line when done:[/dim]")
    body_lines = []
    while True:
        line = input()
        if line.strip() == 'END':
            break
        body_lines.append(line)
    body = '\n'.join(body_lines)

    try:
        manifest = await manager.create_skill(
            name=name,
            description=description,
            body=body,
            category=category,
            project_scope=project_scope,
        )
        rprint(f"\n[green]✓ Skill '{manifest.name}' created at {manifest.source_path}[/green]")
    except Exception as e:
        rprint(f"\n[red]✗ Failed to create skill: {e}[/red]")


async def _install_skill(manager, source: str):
    """Install a skill from path, URL, or registry name."""
    rprint(f"[cyan]Installing skill from: {source}[/cyan]")

    manifest = await manager.install_skill(source)
    if manifest:
        rprint(f"[green]✓ Installed '{manifest.name}' v{manifest.version}[/green]")
    else:
        rprint(f"[red]✗ Failed to install from '{source}'[/red]")


async def _remove_skill(manager, name: str):
    """Remove an installed skill."""
    if Confirm.ask(f"Remove skill '{name}'?"):
        removed = await manager.remove_skill(name)
        if removed:
            rprint(f"[green]✓ Removed '{name}'[/green]")
        else:
            rprint(f"[red]✗ Skill '{name}' not found[/red]")


def _skill_provider(provider: str = '') -> str:
    """--provider, else the app's default provider if it has a key, else the
    first provider with a saved key, else an installed usable CLI harness."""
    if provider:
        return provider
    from cognitrix.cli.main_assistant import _first_usable_cli
    from cognitrix.config import settings
    from cognitrix.providers import harness
    from cognitrix.providers.saved_keys import saved_providers

    default = (settings.ai_provider or '').lower()
    saved = saved_providers()
    if default and (
        default in saved
        or settings.get_api_key(default)
        or (harness.is_harness(default) and harness.find_program(default))
    ):
        return default
    for name in ('anthropic', 'openai', 'google', 'openrouter', 'groq'):
        if name in saved or settings.get_api_key(name):
            return name
    cli = _first_usable_cli()
    if cli:
        return cli
    return default or 'openrouter'


async def _run_skill(manager, name: str, arguments: str | list | dict, provider: str = '', model: str = '') -> bool:
    """Run a skill directly from the CLI with streaming output."""
    from cognitrix.agents.base import AgentManager
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.skills.executor import SkillExecutor
    from cognitrix.tools.base import ToolManager

    manifest = await manager.get_skill(name)
    if not manifest:
        rprint(f"[red]Skill '{name}' not found.[/red]")
        return False

    # Initialize LLM
    provider = _skill_provider(provider)
    llm = LLM.load_llm({'provider': provider, **({'model': model} if model else {})})
    if not llm:
        rprint(f"[red]Couldn't load the {provider} model. Save a key with: cognitrix keys set {provider}[/red]")
        return False

    # Get tools - include all for skill execution
    tools = ToolManager.list_all_tools()
    agent = Agent(name="skill-runner", llm=llm, system_prompt="You are a skill execution agent.", tools=tools)
    agent_manager = AgentManager(agent)
    executor = SkillExecutor(agent_manager=agent_manager, llm=llm)

    rprint(f"\n[bold cyan]Executing skill: {manifest.name}[/bold cyan]")
    rprint("-" * 40)

    failed = False
    async for event in _trusted_cli_skill_events(executor, manifest, arguments):
        if event.type == SkillEventType.SKILL_START:
            pass
        elif event.type == SkillEventType.SKILL_CONTEXT_INJECTED:
            if event.data and event.data.get('has_dynamic_context'):
                rprint("[dim]Dynamic context injected[/dim]")
        elif event.type == SkillEventType.SKILL_PROMPT_SENT:
            ctx = event.data.get('context', 'same') if event.data else 'same'
            rprint(f"[dim]Prompt sent (context: {ctx})[/dim]\n")
        elif event.type == SkillEventType.SKILL_PROGRESS:
            if event.data:
                print(event.data, end="", flush=True)
        elif event.type == SkillEventType.SKILL_COMPLETE:
            rprint(f"\n\n{'-' * 40}")
            rprint("[green]Skill completed[/green]")
        elif event.type == SkillEventType.SKILL_ERROR:
            error_msg = str(event.data).encode('ascii', 'replace').decode('ascii')
            rprint(f"\n[red]Error: {error_msg}[/red]")
            failed = True
    return not failed


async def _validate_skill(path: str):
    """Validate a SKILL.md file."""
    parser = SkillParser()
    manager = get_skill_manager()

    skill_path = Path(path)
    if not skill_path.exists():
        rprint(f"[red]File not found: {path}[/red]")
        return

    try:
        manifest = parser.parse_file(skill_path)
        errors = manager.validate_skill(manifest)

        if errors:
            rprint(f"[yellow]⚠ Validation warnings for '{manifest.name}':[/yellow]")
            for error in errors:
                rprint(f"  [yellow]• {error}[/yellow]")
        else:
            rprint(f"[green]✓ Valid skill: '{manifest.name}'[/green]")
            rprint(f"  Description: {manifest.description[:80]}")
            rprint(f"  Steps: {len(manifest.body.splitlines())} instruction lines")

    except SkillParseError as e:
        rprint(f"[red]✗ Parse error: {e}[/red]")


async def _search_skills(manager, query: str):
    """Search for skills."""
    results = await manager.search_skills(query)

    if not results:
        rprint(f"[yellow]No skills found matching '{query}'[/yellow]")
        return

    table = Table(title=f"Search Results: '{query}'")
    table.add_column("Name", style="cyan")
    table.add_column("Description", style="white", max_width=50)
    table.add_column("Category", style="green")

    for skill in results:
        table.add_row(
            f"/{skill.name}",
            skill.description[:50],
            skill.category,
        )

    console.print(table)
