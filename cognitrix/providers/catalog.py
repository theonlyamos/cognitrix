"""Which models a person can run, and which one fits a job.

A swarm lead picks a model for each worker. It used to pick from memory,
which goes out of date and knows nothing about the person's keys. This module
gives it a menu built for the person: every model they can run now, across
all their providers, with its size, what it is good at and its list price.

``NOTES`` is the curated part: size and strengths of models we know. Prices
come from ``usage/pricing.py`` (the public price list, kept for a day). A
provider is offered when it has a usable key (``backup._usable``) and did not
just fail (``backup.known_down``). OpenRouter's copy of a model is offered only
when the maker's own provider can't be used, so a pick goes to the cheapest
route that works.

Keep ``NOTES`` in step with ``frontend/src/lib/providers.ts`` (``MODELS``):
``tests/test_model_catalog.py`` checks that every provider's default model has
a row.
"""
from __future__ import annotations

import difflib
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger('cognitrix.log')

SIZES = ('small', 'medium', 'large')
SIZE_WORDS = {'small': 'small', 'fast': 'small', 'mini': 'small', 'cheap': 'small',
              'medium': 'medium', 'mid': 'medium', 'large': 'large', 'big': 'large', 'best': 'large'}
TAGS = ('reasoning', 'coding', 'writing', 'long', 'vision', 'fast', 'cheap')
EFFORTS = ('low', 'medium', 'high', 'xhigh')


@dataclass(frozen=True)
class Note:
    provider: str
    model: str
    size: str
    tags: tuple[str, ...] = ()
    efforts: tuple[str, ...] = EFFORTS
    """Reasoning efforts the model takes; () for none."""


def _n(provider: str, model: str, size: str, tags: str = '', efforts: tuple[str, ...] = EFFORTS) -> Note:
    return Note(provider, model, size, tuple(t for t in tags.split() if t), efforts)


# Sizes and strengths of the models we know. Not prices: those come from the
# price list. Ordered best first within each provider and size.
NOTES: tuple[Note, ...] = (
    # Anthropic
    _n('anthropic', 'claude-haiku-5-5', 'small', 'fast cheap coding vision'),
    _n('anthropic', 'claude-sonnet-5-6', 'medium', 'coding writing vision long'),
    _n('anthropic', 'claude-opus-5-6', 'large', 'reasoning coding writing vision long'),
    _n('anthropic', 'claude-fable-5-2', 'large', 'reasoning coding writing vision long'),
    # OpenAI
    _n('openai', 'gpt-5.4-mini', 'small', 'fast cheap vision'),
    _n('openai', 'gpt-6.2-sol', 'medium', 'coding reasoning writing vision long'),
    _n('openai', 'gpt-6.2-astra', 'large', 'reasoning coding vision long'),
    # Google
    _n('google', 'gemini-3.5-flash-lite', 'small', 'fast cheap long vision'),
    _n('google', 'gemini-4-hydrogen', 'small', 'fast coding long vision'),
    _n('google', 'gemini-3.8-flash', 'small', 'fast cheap long vision'),
    _n('google', 'gemini-helium', 'medium', 'fast coding reasoning long vision'),
    _n('google', 'gemini-4-neon', 'medium', 'coding reasoning long vision'),
    _n('google', 'gemini-4-argon', 'medium', 'reasoning long', ('low', 'medium', 'high')),
    _n('google', 'gemini-4-carbon', 'large', 'reasoning coding long', ('low', 'medium', 'high')),
    # Gemini and MaaS/partner models on Google Vertex AI (publisher/model names)
    _n('vertex', 'google/gemini-3.5-flash-lite', 'small', 'fast cheap long vision', ('low', 'medium', 'high')),
    _n('vertex', 'google/gemini-4-hydrogen', 'small', 'fast coding long vision', ('low', 'medium', 'high')),
    _n('vertex', 'google/gemini-3.8-flash', 'small', 'fast cheap long vision', ('low', 'medium', 'high')),
    _n('vertex', 'google/gemini-helium', 'medium', 'fast coding reasoning long vision', ('low', 'medium', 'high')),
    _n('vertex', 'google/gemini-4-neon', 'medium', 'coding reasoning long vision', ('low', 'medium', 'high')),
    _n('vertex', 'google/gemini-4-argon', 'medium', 'reasoning long', ('low', 'medium', 'high')),
    _n('vertex', 'google/gemini-4-carbon', 'large', 'reasoning coding long', ('low', 'medium', 'high')),
    _n('vertex', 'deepseek-ai/deepseek-v4.1-flash-maas', 'small', 'cheap coding long', ('low', 'medium', 'high')),
    _n('vertex', 'zai-org/glm-5.2-maas', 'medium', 'coding reasoning long', ('low', 'medium', 'high')),
    _n('vertex', 'openai/gpt-oss-120b-maas', 'medium', 'fast cheap reasoning', ('low', 'medium', 'high')),
    _n('vertex', 'xai/grok-4.7', 'large', 'reasoning', ()),
    # Fast open models
    _n('groq', 'openai/gpt-oss-20b', 'small', 'fast cheap', ('low', 'medium', 'high')),
    _n('groq', 'openai/gpt-oss-120b', 'medium', 'fast cheap reasoning', ('low', 'medium', 'high')),
    _n('cerebras', 'gpt-oss-120b', 'medium', 'fast cheap reasoning', ('low', 'medium', 'high')),
    _n('bedrock', 'global.amazon.ergo-1.0', 'medium', '', ()),
    # Only on OpenRouter
    _n('openrouter', 'deepseek/deepseek-v4.1-flash', 'small', 'cheap coding'),
    _n('openrouter', 'qwen/qwen4-max', 'large', 'reasoning coding'),
    _n('openrouter', 'x-ai/grok-4.7', 'large', 'reasoning'),
    _n('openrouter', 'moonshotai/kimi-k3.1-pro', 'large', 'coding long'),
    _n('openrouter', 'nvidia/nemotron-3.5-super-vl', 'medium', 'vision', ()),
    # Signed-in coding agent CLIs
    _n('claude-code', 'claude-haiku-5-5', 'small', 'fast cheap coding vision'),
    _n('claude-code', 'claude-sonnet-5-6', 'medium', 'coding writing vision long'),
    _n('claude-code', 'claude-opus-5-6', 'large', 'reasoning coding writing vision long'),
    _n('claude-code', 'claude-fable-5-2', 'large', 'reasoning coding writing vision long'),
    _n('codex', 'gpt-5.4-mini', 'small', 'fast cheap coding vision'),
    _n('codex', 'gpt-6.1-terra', 'small', 'fast cheap coding'),
    _n('codex', 'gpt-5.5', 'small', 'fast cheap coding'),
    _n('codex', 'gpt-6.2-sol', 'medium', 'coding reasoning writing vision long'),
    _n('codex', 'gpt-6.1-sol', 'medium', 'coding reasoning writing vision long'),
    _n('codex', 'gpt-6.2-astra', 'large', 'reasoning coding vision long'),
    _n('copilot-cli', 'auto', 'small', 'fast cheap coding', ()),
    _n('copilot-cli', 'claude-sonnet-5.6', 'medium', 'coding writing long', ()),
    _n('copilot-cli', 'gpt-6.2-sol', 'medium', 'coding reasoning writing long', ()),
    _n('copilot-cli', 'claude-opus-5.6', 'large', 'reasoning coding writing long', ()),
    _n('opencode', 'anthropic/claude-haiku-5-5', 'small', 'fast cheap coding'),
    _n('opencode', 'github-copilot/gpt-5.5', 'small', 'fast cheap coding'),
    _n('opencode', 'openai/gpt-6.2-sol', 'medium', 'coding reasoning writing long'),
    _n('opencode', 'anthropic/claude-sonnet-5-6', 'medium', 'coding writing long'),
    _n('opencode', 'anthropic/claude-opus-5-6', 'large', 'reasoning coding writing long'),
    _n('antigravity-cli', 'gemini-3.8-flash-medium', 'small', 'fast cheap coding long vision', ()),
    _n('antigravity-cli', 'gemini-4-hydrogen-high', 'medium', 'coding reasoning long vision', ()),
    _n('antigravity-cli', 'gemini-4-carbon-high', 'large', 'reasoning coding long vision', ()),
    _n('antigravity-cli', 'gemini-3.1-pro-high', 'large', 'reasoning coding long vision', ()),
)

# The maker's own provider for OpenRouter's copies of the models above.
_OPENROUTER_PREFIX = {'anthropic': 'anthropic', 'openai': 'openai', 'google': 'google'}

# What each kind of job wants: (size, strengths in order, effort).
KINDS: dict[str, tuple[str, tuple[str, ...], str]] = {
    'research': ('small', ('long', 'fast'), 'medium'),
    'extract': ('small', ('cheap', 'fast'), 'low'),
    'code': ('medium', ('coding',), 'medium'),
    'review': ('large', ('reasoning',), 'high'),
    'write': ('medium', ('writing',), 'medium'),
    'vision': ('medium', ('vision',), 'medium'),
    'reason': ('large', ('reasoning',), 'high'),
}
KIND_WORDS = {'research': 'research', 'search': 'research', 'look': 'research', 'read': 'research',
              'extract': 'extract', 'summarize': 'extract', 'summarise': 'extract', 'classify': 'extract',
              'code': 'code', 'coding': 'code', 'build': 'code', 'fix': 'code',
              'review': 'review', 'check': 'review', 'verify': 'review', 'critique': 'review',
              'write': 'write', 'writing': 'write', 'draft': 'write',
              'vision': 'vision', 'image': 'vision', 'screen': 'vision',
              'reason': 'reason', 'plan': 'reason', 'analyse': 'reason', 'analyze': 'reason', 'math': 'reason'}


def kind_of(value: str) -> str:
    """'' or one of KINDS."""
    return KIND_WORDS.get(str(value or '').strip().lower(), '')


def kind_effort(kind: str) -> str:
    return KINDS[kind][2] if kind in KINDS else ''


def _openrouter_name(note: Note) -> str:
    """OpenRouter's name for a maker's model: claude-sonnet-5-6 -> anthropic/claude-sonnet-5.6."""
    import re

    model = note.model
    if note.provider == 'anthropic':
        model = re.sub(r'-(\d)-(\d)$', r'-\1.\2', model)
    return f'{_OPENROUTER_PREFIX[note.provider]}/{model}'


def all_notes() -> list[Note]:
    """NOTES plus OpenRouter's copies of the makers' models."""
    out = list(NOTES)
    for note in NOTES:
        if note.provider in _OPENROUTER_PREFIX:
            out.append(Note('openrouter', _openrouter_name(note), note.size, note.tags, note.efforts))
    return out


_CLAUDE_CODE_ALIASES = {
    'haiku': 'claude-haiku-5-5',
    'sonnet': 'claude-sonnet-5-6',
    'opus': 'claude-opus-5-6',
    'fable': 'claude-fable-5-2',
}


def note_for(provider: str, model: str) -> Note | None:
    provider, model = str(provider or '').lower(), str(model or '').strip()
    if provider == 'claude-code' and model.lower() in _CLAUDE_CODE_ALIASES:
        model = _CLAUDE_CODE_ALIASES[model.lower()]
    return next((n for n in all_notes() if n.provider == provider and n.model == model), None)


_STREAMING_UI_GEMINI_FAMILIES: tuple[str, ...] = (
    'neon',
    'carbon',
    'helium',
    'argon',
    'hydrogen',
)


def _bare_model_name(model: str) -> str:
    """Strip an optional publisher prefix (e.g. ``google/`` or ``anthropic/``)."""
    return model.rsplit('/', 1)[-1] if '/' in model else model


def _is_capable_anthropic(bare: str) -> bool:
    if not bare.startswith('claude-'):
        return False
    return any(fam in bare for fam in ('sonnet', 'opus', 'fable'))


def _is_capable_openai(bare: str) -> bool:
    if bare.startswith('gpt-6.2'):
        return not any(tok in bare for tok in ('-nano', '-tiny'))
    if bare.startswith('gpt-5.4'):
        return not any(tok in bare for tok in ('-mini', '-nano', '-tiny'))
    return False


def _is_capable_gemini(bare: str) -> bool:
    if not bare.startswith('gemini-'):
        return False
    return any(fam in bare for fam in _STREAMING_UI_GEMINI_FAMILIES)


def _is_capable_openrouter_partner(full: str, bare: str) -> bool:
    if 'qwen4-max' in bare or 'qwen-4-max' in bare:
        return True
    if bare.startswith('grok-') or full.startswith(('x-ai/grok-', 'xai/grok-')):
        return not any(tok in bare for tok in ('-mini', '-nano', '-fast-lite'))
    if bare.startswith('kimi-') or full.startswith('moonshotai/kimi-'):
        return not any(tok in bare for tok in ('-mini', '-nano', '-lite'))
    return False


def supports_streaming_ui(provider: str, model: str) -> bool:
    """Whether ``(provider, model)`` is capable of Phase 2 streaming ``cognitrix-ui`` JSX.

    Enabled for flagship cloud models on Anthropic (Sonnet/Opus/Fable), OpenAI
    (gpt-6.2/gpt-5.4), Google/Vertex Gemini (Neon/Carbon/Helium/Argon/Hydrogen),
    and OpenRouter (Qwen4-Max/Grok/Kimi plus flagship routed maker models).
    Always ``False`` for Ollama, small/lite models, and tiny unknown models.
    """
    prov = str(provider or '').strip().lower()
    raw_model = str(model or '').strip().lower()
    if not raw_model or prov == 'ollama':
        return False
    bare = _bare_model_name(raw_model)

    if prov in ('anthropic', 'claude-code'):
        return _is_capable_anthropic(bare)
    if prov in ('openai', 'chatgpt', 'codex'):
        return _is_capable_openai(bare)
    if prov == 'google':
        return _is_capable_gemini(bare)
    if prov == 'vertex':
        return _is_capable_gemini(bare) or _is_capable_openrouter_partner(raw_model, bare)
    if prov == 'openrouter':
        return (
            _is_capable_openrouter_partner(raw_model, bare)
            or _is_capable_anthropic(bare)
            or _is_capable_openai(bare)
            or _is_capable_gemini(bare)
        )
    if prov in ('antigravity-cli', 'opencode', 'copilot-cli'):
        return (
            _is_capable_anthropic(bare)
            or _is_capable_openai(bare)
            or _is_capable_gemini(bare)
        )
    return False


@dataclass
class Choice:
    """A model the person can run now."""
    provider: str
    model: str
    size: str = ''
    tags: tuple[str, ...] = ()
    efforts: tuple[str, ...] = EFFORTS
    price_in: float | None = None
    """Dollars per million input tokens."""
    price_out: float | None = None
    notes: bool = True
    """False for a model we have no notes on (the lead's own, a custom one)."""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f'{self.provider}/{self.model}'

    def as_dict(self) -> dict[str, Any]:
        return {'provider': self.provider, 'model': self.model, 'size': self.size, 'tags': list(self.tags),
                'efforts': list(self.efforts), 'price_in': self.price_in, 'price_out': self.price_out,
                'notes': self.notes}


def _cli_signed_in(provider: str, model: str = '') -> bool:
    """True when host CLIs are allowed, ``provider`` is installed, not
    explicitly signed out, and not quota-blocked for ``model``."""
    try:
        from cognitrix.agents import engines as eng
        from cognitrix.providers import harness
        from cognitrix.tools.utils import host_clis_allowed
        from cognitrix.usage import harness_limits

        if not host_clis_allowed():
            return False
        key = harness.harness_key(provider)
        if not key or key not in harness.installed():
            return False
        spec = harness.get_harness(key)
        if spec is None:
            return False
        snap = harness_limits.snapshot(local=True)
        readings = {c['key']: c for c in (snap.get('clis') or []) if isinstance(c, dict) and c.get('key')}
        info = eng.cli_engine(
            key,
            spec.label,
            spec.models,
            installed=True,
            reading=readings.get(key),
            reports_limits=key in harness_limits.PROBED,
        )
        if info.get('signed_in') is False:
            return False
        check_model = model or (spec.models[0] if spec.models else '')
        if harness_limits.blocking(key, check_model).get('blocked'):
            return False
        return True
    except Exception:
        logger.debug('Could not check CLI harness %s', provider, exc_info=True)
        return False


def _usable(provider: str, model: str = '') -> bool:
    from cognitrix.providers import backup, harness

    provider = str(provider or '').lower()
    if provider == 'ollama':
        # Ollama counts as usable whether or not it runs: never picked by size.
        return False
    if harness.is_harness(provider):
        if not _cli_signed_in(provider, model):
            return False
    elif not backup._usable(provider) and not _signed_in(provider):
        return False
    if model:
        from cognitrix.providers import live_models

        try:
            if live_models.unavailable(provider, model):
                # Its last list for this key says it's retiring, or (a complete
                # list, like Google's) no longer has it: OpenRouter's copy, if
                # any, takes its place. No network call.
                return False
        except Exception:
            logger.debug('Could not read the %s model list', provider, exc_info=True)
        try:
            from cognitrix.providers.base import LLM

            if backup.known_down(LLM(provider=provider, model=model)):
                return False
        except Exception:
            logger.debug('Could not check %s:%s', provider, model, exc_info=True)
    return True


def _signed_in(provider: str) -> bool:
    """A provider reached through a signed-in plan rather than a key (ChatGPT or a CLI harness)."""
    provider = str(provider or '').strip().lower()
    if provider == 'chatgpt':
        try:
            from cognitrix.providers import chatgpt_plan

            return bool(chatgpt_plan.status().get('signed_in'))
        except Exception:
            logger.debug('Could not read the ChatGPT plan sign-in', exc_info=True)
            return False
    from cognitrix.providers import harness

    if harness.is_harness(provider):
        return _cli_signed_in(provider)
    return False


def _prices() -> dict[str, dict[str, float]]:
    """The price list if it is loaded already (never waits on the network)."""
    try:
        from cognitrix.usage import pricing

        return pricing._cache.get('prices') or {}
    except Exception:
        return {}


def price_of(provider: str, model: str, prices: dict[str, dict[str, float]] | None = None) -> dict[str, float] | None:
    """Dollars per token {'prompt', 'completion', 'cache_read'?} or None."""
    try:
        from cognitrix.providers import harness
        from cognitrix.usage import pricing

        table = prices if prices is not None else _prices()
        entry = pricing._price_of(table, provider, model)
        if entry is None and harness.is_harness(provider):
            entry = pricing.estimated_price_of(table, provider, model)
        return entry
    except Exception:
        return None


def _choice(note: Note, prices: dict[str, dict[str, float]]) -> Choice:
    entry = price_of(note.provider, note.model, prices)
    return Choice(
        provider=note.provider, model=note.model, size=note.size, tags=note.tags, efforts=note.efforts,
        price_in=round(entry['prompt'] * 1e6, 3) if entry else None,
        price_out=round(entry['completion'] * 1e6, 3) if entry else None,
    )


def allowed(provider: str, rules: dict[str, Any] | None) -> bool:
    """Whether the person's swarm settings let workers use ``provider``."""
    rules = rules or {}
    provider = str(provider or '').lower()
    if provider in {str(p).lower() for p in rules.get('blocked') or []}:
        return False
    only = {str(p).lower() for p in rules.get('only') or []}
    return not only or provider in only


def menu(lead_llm: Any = None, *, rules: dict[str, Any] | None = None) -> list[Choice]:
    """Every model the person's workers can run now, best route first.

    ``lead_llm`` is listed too (as "same"), with notes when we have them,
    when the rules allow its provider. ``rules``: {'blocked': [providers],
    'only': [providers]} from Settings. OpenRouter's copy of a maker's model
    is left out only when that very model can be used on the maker's own
    route (allowed by the rules and not down)."""
    prices = _prices()
    direct: set[str] = set()  # OpenRouter names of the makers' models that can run on their own route
    out: list[Choice] = []
    seen: set[tuple[str, str]] = set()
    notes = all_notes()
    for note in notes:
        if note.provider == 'openrouter' or not allowed(note.provider, rules):
            continue
        if not _usable(note.provider, note.model):
            continue
        out.append(_choice(note, prices))
        seen.add((note.provider, note.model))
        if note.provider in _OPENROUTER_PREFIX:
            direct.add(_openrouter_name(note))
    if allowed('openrouter', rules):
        for note in notes:
            if note.provider != 'openrouter' or note.model in direct:
                continue
            if not _usable(note.provider, note.model):
                continue
            out.append(_choice(note, prices))
            seen.add((note.provider, note.model))
    provider = str(getattr(lead_llm, 'provider', '') or '').lower()
    model = str(getattr(lead_llm, 'model', '') or '')
    if provider and model and (provider, model) not in seen and allowed(provider, rules):
        note = note_for(provider, model)
        choice = _choice(note, prices) if note else Choice(provider=provider, model=model, notes=False)
        if not note:
            entry = price_of(provider, model, prices)
            if entry:
                choice.price_in, choice.price_out = round(entry['prompt'] * 1e6, 3), round(entry['completion'] * 1e6, 3)
            choice.efforts = EFFORTS
        choice.extra['lead'] = True
        out.insert(0, choice)
    return out


def _cost_rank(choice: Choice) -> float:
    if choice.price_in is None or choice.price_out is None:
        # Unknown price: rank by size instead (a guess of what it costs).
        return {'small': 1.0, 'medium': 5.0, 'large': 20.0}.get(choice.size, 10.0)
    # Workers read far more than they write.
    return choice.price_in * 3 + choice.price_out


def pick(choices: list[Choice], *, size: str = '', tags: tuple[str, ...] = (), prefer: str = '',
         avoid: str = '') -> Choice | None:
    """The best fit: right size, most of ``tags``, then cheapest.

    ``prefer`` (the lead's provider) wins a tie on price, so a lead's workers
    stay on its key and prompt cache when that costs nothing. ``avoid`` (also a
    provider) is skipped when anything else fits: a reviewer from another
    maker doesn't share the lead's blind spots."""
    pool = [c for c in choices if c.notes and not c.extra.get('lead')]
    if size:
        sized = [c for c in pool if c.size == size]
        if not sized:
            # Nothing of that size: the nearest size up, then down.
            order = {'small': ('medium', 'large'), 'medium': ('large', 'small'), 'large': ('medium', 'small')}
            for other in order.get(size, ()):
                sized = [c for c in pool if c.size == other]
                if sized:
                    break
        pool = sized
    if avoid:
        others = [c for c in pool if c.provider != avoid and not c.model.startswith(f'{avoid}/')]
        pool = others or pool

    def score(c: Choice) -> tuple:
        hits = sum(1 for t in tags if t in c.tags)
        first = 1 if tags and tags[0] in c.tags else 0
        # Cost before the lead's provider: the lead's route only wins a real tie.
        return (-first, -hits, _cost_rank(c), 0 if prefer and c.provider == prefer else 1)

    return min(pool, key=score) if pool else None


def pick_for_kind(choices: list[Choice], kind: str, *, lead_provider: str = '') -> Choice | None:
    if kind not in KINDS:
        return None
    size, tags, _effort = KINDS[kind]
    return pick(choices, size=size, tags=tags, prefer=lead_provider,
                avoid=lead_provider if kind == 'review' else '')


def close_matches(value: str, choices: list[Choice], n: int = 3) -> list[str]:
    names = [c.name for c in choices] + [c.model for c in choices]
    found = difflib.get_close_matches(str(value or ''), names, n=n * 2, cutoff=0.4)
    out: list[str] = []
    for name in found:
        full = next((c.name for c in choices if name in (c.name, c.model)), name)
        if full not in out:
            out.append(full)
    return out[:n]


def _money(value: float | None) -> str:
    if value is None:
        return '?'
    return f'{value:.2f}'.rstrip('0').rstrip('.') if value >= 0.1 else f'{value:.3f}'.rstrip('0').rstrip('.')


def menu_text(choices: list[Choice]) -> str:
    """The menu as a compact table for a model to read."""
    if not choices:
        return 'No model can be used: there is no provider with a working key.'
    lines = ['model | size | good at | $ per 1M in/out | efforts']
    for c in choices:
        tags = ', '.join(c.tags) if c.notes else 'no notes'
        lead = ' (yours)' if c.extra.get('lead') else ''
        efforts = '/'.join(c.efforts) if c.efforts else 'none'
        lines.append(f'{c.name}{lead} | {c.size or "?"} | {tags or "-"} | '
                     f'{_money(c.price_in)}/{_money(c.price_out)} | {efforts}')
    return '\n'.join(lines)


def digest(choices: list[Choice], lead_provider: str = '') -> str:
    """Five lines: the best pick of each sort, for the Swarm note."""
    rows = []
    for label, size, tags in (('small and cheap', 'small', ('cheap', 'fast')), ('all-round', 'medium', ()),
                              ('reasoning', 'large', ('reasoning',)), ('coding', 'medium', ('coding',)),
                              ('long documents', '', ('long',))):
        found = pick(choices, size=size, tags=tags, prefer=lead_provider)
        if found is not None:
            rows.append(f'- {label}: {found.name}')
    return '\n'.join(rows)
