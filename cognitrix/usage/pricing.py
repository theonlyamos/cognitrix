"""Model prices for the usage page.

Prices come from OpenRouter's public model list, which carries the list price
of nearly every hosted model, and are kept in the app folder for a day so the
page does not wait on the network. The request sends nothing about the person
or what they used. Turn "Look up model prices" off in Settings to stop the lookup; the
page then shows tokens without a cost. A model that is not in the list (a
local model's own name, a private deployment) has no cost either, apart from
Ollama, which runs on the person's own machine and is counted as free.

``list_cost`` answers a second question: what the same use would cost at API
list prices. Plan use (a ChatGPT plan, Claude Code, Codex and the other coding
agent CLIs) is paid by the plan, so its ``cost`` is 0 or unknown, but its list
price shows what the plan covered.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

from cognitrix.app_settings import get as app_setting

logger = logging.getLogger('cognitrix.log')

SOURCE_URL = 'https://openrouter.ai/api/v1/models'
MAX_AGE = 24 * 60 * 60
RETRY_AFTER = 15 * 60

_cache: dict[str, Any] = {'at': 0.0, 'prices': {}, 'failed_at': 0.0}
_lock = asyncio.Lock()

# Gemini on Vertex AI is billed at Gemini's own list price.
_PREFIX = {'openai': 'openai', 'anthropic': 'anthropic', 'google': 'google', 'gemini': 'google', 'vertex': 'google',
           'xai': 'x-ai', 'mistral': 'mistralai', 'deepseek': 'deepseek'}


def lookup_enabled() -> bool:
    return app_setting('COGNITRIX_PRICE_LOOKUP', '1').strip().lower() not in ('0', 'false', 'off', 'no')


def _cache_file():
    from cognitrix.config import settings
    return settings.workdir / 'model_prices.json'


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def parse(payload: Any) -> dict[str, dict[str, float]]:
    """OpenRouter's model list -> {model id: price per token}."""
    prices: dict[str, dict[str, float]] = {}
    for item in (payload or {}).get('data') or []:
        model_id = str(item.get('id') or '').lower()
        pricing = item.get('pricing') or {}
        prompt, completion = _number(pricing.get('prompt')), _number(pricing.get('completion'))
        if not model_id or prompt is None or completion is None:
            continue
        entry = {'prompt': prompt, 'completion': completion}
        for source, name in (('input_cache_read', 'cache_read'), ('input_cache_write', 'cache_write')):
            value = _number(pricing.get(source))
            if value is not None:
                entry[name] = value
        prices[model_id] = entry
    return prices


async def _fetch() -> dict[str, dict[str, float]]:
    import httpx

    async with httpx.AsyncClient(timeout=8) as client:
        response = await client.get(SOURCE_URL)
        response.raise_for_status()
        return parse(response.json())


async def load() -> dict[str, dict[str, float]]:
    """Current prices, from memory, the saved copy or the network. {} if none."""
    if not lookup_enabled():
        return {}
    now = time.time()
    if _cache['prices'] and now - _cache['at'] < MAX_AGE:
        return _cache['prices']
    async with _lock:
        if _cache['prices'] and now - _cache['at'] < MAX_AGE:
            return _cache['prices']
        saved: dict[str, Any] = {}
        try:
            saved = json.loads(_cache_file().read_text(encoding='utf-8'))
        except (OSError, ValueError):
            saved = {}
        if saved.get('prices') and now - float(saved.get('at') or 0) < MAX_AGE:
            _cache.update(at=float(saved['at']), prices=saved['prices'])
            return _cache['prices']
        if now - _cache['failed_at'] > RETRY_AFTER:
            try:
                prices = await _fetch()
                if prices:
                    _cache.update(at=now, prices=prices)
                    try:
                        _cache_file().write_text(json.dumps({'at': now, 'prices': prices}), encoding='utf-8')
                    except OSError:
                        pass
                    return prices
            except Exception as exc:
                logger.warning('Could not fetch model prices: %s', exc)
            _cache['failed_at'] = now
        # An old copy beats no prices at all.
        if saved.get('prices'):
            _cache.update(at=now - MAX_AGE + RETRY_AFTER, prices=saved['prices'])
        return _cache['prices']


# Bedrock inference profiles: `global.` routes anywhere at the list price; a
# geographic profile (`us.`, `eu.`, ...) keeps requests in that area and costs
# 10% more.
_BEDROCK_PROFILE = re.compile(r'^(global|us|us-gov|eu|apac|jp|au|ca)\.')
BEDROCK_GEO_MARKUP = 1.10


def _bedrock_name(model: str) -> str:
    """`us.amazon.ergo-1.0` -> `amazon/ergo-1.0`, the name the price list uses."""
    name = _BEDROCK_PROFILE.sub('', model).split(':')[0]
    vendor, _, rest = name.partition('.')
    return f'{vendor}/{rest}' if rest else ''


def _name_variants(name: str) -> list[str]:
    """``name`` plus dashed->dotted version and undated snapshot forms."""
    names = [name]
    # Anthropic writes versions with dashes (claude-opus-5-6), the list with a dot.
    dotted = re.sub(r'-(\d)-(\d)(?=$|-)', r'-\1.\2', name)
    if dotted != name:
        names.append(dotted)
    # Dated snapshots (…-20260101, …-2026-01-01) cost what the undated name costs.
    for item in list(names):
        undated = re.sub(r'-(\d{8}|\d{4}-\d{2}-\d{2})$', '', item)
        if undated != item:
            for candidate in (undated, re.sub(r'-(\d)-(\d)(?=$|-)', r'-\1.\2', undated)):
                if candidate not in names:
                    names.append(candidate)
    return names


def _vertex_extra_candidates(model: str) -> list[str]:
    """OpenRouter-style pricing slugs for Vertex AI partner and MaaS models."""
    base = model.split(':')[0]
    vendor, sep, rest = base.partition('/')
    if sep:
        if not rest:
            return []
        if vendor == 'xai':
            return [f'x-ai/{rest}']
        if rest.endswith('-maas'):
            stripped = rest[:-len('-maas')]
            mapped = {
                'deepseek-ai': 'deepseek',
                'openai': 'openai',
                'zai-org': 'z-ai',
                'google': 'google',
            }.get(vendor)
            if mapped and stripped:
                return [f'{mapped}/{stripped}']
        return []
    # Unprefixed Vertex partner/MaaS names (e.g. deepseek-v4.1-flash-maas,
    # glm-5.2-maas, gpt-oss-120b-maas, gemma-4-26b-a4b-it-maas).
    if base.startswith('grok-'):
        return [f'x-ai/{base}']
    if base.endswith('-maas'):
        stripped = base[:-len('-maas')]
        if not stripped:
            return []
        if stripped.startswith('deepseek'):
            return [f'deepseek/{stripped}']
        if stripped.startswith('glm'):
            return [f'z-ai/{stripped}']
        if stripped.startswith(('gpt-', 'o1', 'o3', 'o4')):
            return [f'openai/{stripped}']
        if stripped.startswith(('gemma', 'gemini')):
            return [f'google/{stripped}']
    return []


def _candidates(provider: str, model: str) -> list[str]:
    provider, model = (provider or '').lower(), (model or '').lower()
    if not model:
        return []
    if provider == 'bedrock':
        name = _bedrock_name(model)
        return [name] if name else []
    if provider == 'openrouter' or '/' in model:
        base = model.split(':')[0]
        out = [model]
        if base not in out:
            out.append(base)
        if '/' in base:
            vendor, _, rest = base.partition('/')
            for variant in _name_variants(rest):
                slug = f'{vendor}/{variant}'
                if slug not in out:
                    out.append(slug)
        if provider == 'vertex':
            for extra in _vertex_extra_candidates(model):
                if extra not in out:
                    out.append(extra)
        return out
    prefix = _PREFIX.get(provider)
    if not prefix:
        return []
    out = [f'{prefix}/{name}' for name in _name_variants(model)]
    if provider == 'vertex':
        for extra in _vertex_extra_candidates(model):
            if extra not in out:
                out.append(extra)
    return out


# Plans and coding agent CLIs: which API's list price their models carry.
_PLAN_PREFIX = {'chatgpt': 'openai', 'codex': 'openai', 'claude-code': 'anthropic',
                'antigravity-cli': 'google',
                'gemini-cli': 'google'}  # no longer run; kept so past usage keeps its estimate
_FAMILY = re.compile(r'^(opus|sonnet|haiku|fable)$')
_EFFORT_SUFFIX = re.compile(r'-(?:low|medium|high|xhigh)$')

# Estimated per-token USD fallback rates for CLI harness models when the live
# OpenRouter price list is unavailable or lacks a CLI-specific slug.
_FALLBACK_HARNESS_PRICES: dict[str, dict[str, float]] = {
    'claude-haiku': {'prompt': 1e-6, 'completion': 5e-6},
    'claude-sonnet': {'prompt': 3e-6, 'completion': 15e-6},
    'claude-opus': {'prompt': 5e-6, 'completion': 25e-6},
    'claude-fable': {'prompt': 5e-6, 'completion': 25e-6},
    'gpt-5.4-mini': {'prompt': 0.75e-6, 'completion': 4.5e-6},
    'gpt-6.1-terra': {'prompt': 0.75e-6, 'completion': 4.5e-6},
    'gpt-5.5': {'prompt': 1.5e-6, 'completion': 6e-6},
    'gpt-6.1-sol': {'prompt': 2.5e-6, 'completion': 10e-6},
    'gpt-6.2-sol': {'prompt': 2.5e-6, 'completion': 10e-6},
    'gpt-6.2-astra': {'prompt': 5e-6, 'completion': 20e-6},
    'gpt-6.3-astra': {'prompt': 5e-6, 'completion': 20e-6},
    'gemini-3.5-flash-lite': {'prompt': 0.1e-6, 'completion': 0.4e-6},
    'gemini-3.8-flash': {'prompt': 0.3e-6, 'completion': 2.5e-6},
    'gemini-4-hydrogen': {'prompt': 0.5e-6, 'completion': 3e-6},
    'gemini-4-carbon': {'prompt': 4e-6, 'completion': 20e-6},
    'gemini-3.1-pro': {'prompt': 2e-6, 'completion': 12e-6},
}


def _guess_prefix(model: str) -> str | None:
    model = model.lower()
    if model.startswith(('gpt-', 'o1', 'o3', 'o4', 'codex')):
        return 'openai'
    if model.startswith('claude') or _FAMILY.match(model):
        return 'anthropic'
    if model.startswith('gemini'):
        return 'google'
    return None


def _version(name: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r'\d+', name))


def _newest_family(prices: dict[str, dict[str, float]], family: str) -> dict[str, float] | None:
    """Claude Code's short names (opus, sonnet) cost what the newest such model costs."""
    names = [
        key for key in prices
        if key.startswith('anthropic/claude-') and ':' not in key
        and re.search(rf'(^|-){family}(-|$)', key.split('/', 1)[1])
    ]
    return prices[max(names, key=_version)] if names else None


def _price_of(prices: dict[str, dict[str, float]], provider: str, model: str) -> dict[str, float] | None:
    entry = next((prices[name] for name in _candidates(provider, model) if name in prices), None)
    if entry is not None and (provider or '').lower() == 'bedrock':
        profile = _BEDROCK_PROFILE.match((model or '').lower())
        if profile and profile.group(1) != 'global':
            entry = {k: v * BEDROCK_GEO_MARKUP for k, v in entry.items()}
    return entry


def _is_harness_provider(provider: str) -> bool:
    prov = (provider or '').lower()
    if prov in ('claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli'):
        return True
    try:
        from cognitrix.providers.harness import is_harness

        return is_harness(prov)
    except Exception:
        return False


def _lookup_plan_price(prices: dict[str, dict[str, float]], provider: str, model: str) -> dict[str, float] | None:
    """Resolve a plan or CLI harness model against the API list price table."""
    provider = (provider or '').lower()
    clean = re.sub(r'\[1m\]$', '', (model or '').lower()).strip()
    if not clean:
        return None
    entry = _price_of(prices, provider, clean)
    if entry is not None:
        return entry
    if provider not in _PLAN_PREFIX and provider not in ('copilot-cli', 'opencode') and not _is_harness_provider(provider):
        return None
    family = _FAMILY.match(clean)
    if family:
        return _newest_family(prices, family.group(1))
    if '/' in clean:
        entry = _price_of(prices, 'openrouter', clean)
        if entry is not None:
            return entry
        _vendor, _, tail = clean.partition('/')
        if tail:
            prefix = _guess_prefix(tail)
            if prefix:
                entry = _price_of(prices, prefix, tail)
                if entry is not None:
                    return entry
    prefix = _PLAN_PREFIX.get(provider) or _guess_prefix(clean)
    if prefix:
        entry = _price_of(prices, prefix, clean)
        if entry is not None:
            return entry
        stripped = _EFFORT_SUFFIX.sub('', clean)
        if stripped != clean:
            entry = _price_of(prices, prefix, stripped)
            if entry is not None:
                return entry
    return None


def estimated_price_of(
    prices: dict[str, dict[str, float]],
    provider: str,
    model: str,
    *,
    default_zero: bool = False,
) -> dict[str, float] | None:
    """Resolve per-token pricing for ``provider``/``model``, mapping CLI harness
    models to underlying Anthropic/OpenAI/Google list prices with a built-in
    estimated or zero-cost fallback."""
    prov = (provider or '').lower()
    if prov == 'ollama':
        return {'prompt': 0.0, 'completion': 0.0}
    entry = _lookup_plan_price(prices, prov, model)
    if entry is not None:
        return entry
    if not _is_harness_provider(prov):
        return None
    clean = re.sub(r'\[1m\]$', '', (model or '').lower()).strip()
    if '/' in clean:
        clean = clean.rsplit('/', 1)[-1]
    clean = _EFFORT_SUFFIX.sub('', clean)
    fam = _FAMILY.match(clean)
    if fam:
        clean = f'claude-{fam.group(1)}'
    for prefix_key, rate in _FALLBACK_HARNESS_PRICES.items():
        if clean == prefix_key or clean.startswith(prefix_key):
            return dict(rate)
    if default_zero:
        return {'prompt': 0.0, 'completion': 0.0}
    return None


def _dollars(entry: dict[str, float], counts: dict[str, int]) -> float:
    cached = int(counts.get('cached_tokens') or 0)
    written = int(counts.get('cache_write_tokens') or 0)
    fresh = max(0, int(counts.get('prompt_tokens') or 0) - cached - written)
    return (
        fresh * entry['prompt']
        + cached * entry.get('cache_read', entry['prompt'])
        + written * entry.get('cache_write', entry['prompt'])
        + int(counts.get('completion_tokens') or 0) * entry['completion']
    )


def list_cost(prices: dict[str, dict[str, float]], provider: str, model: str, counts: dict[str, int]) -> float | None:
    """Dollars at API list prices, even for plan use. None when the model has no known price."""
    provider, model = (provider or '').lower(), re.sub(r'\[1m\]$', '', (model or '').lower())
    if provider == 'ollama':
        return 0.0
    entry = _lookup_plan_price(prices, provider, model)
    return None if entry is None else _dollars(entry, counts)


def cost(prices: dict[str, dict[str, float]], provider: str, model: str, counts: dict[str, int]) -> float | None:
    """Dollars for these token counts, or None when the model has no known price."""
    if (provider or '').lower() in ('ollama', 'chatgpt'):
        # Local models, and a ChatGPT plan (usage comes out of the plan).
        return 0.0
    entry = _price_of(prices, provider, model)
    return None if entry is None else _dollars(entry, counts)


def estimated_cost(prices: dict[str, dict[str, float]], provider: str, model: str, counts: dict[str, int]) -> float | None:
    """Dollars for spending caps and budgets: uses exact API ``cost`` for API
    providers and estimated underlying API / $0 plan fallback for CLI harnesses."""
    if _is_harness_provider(provider):
        entry = estimated_price_of(prices, provider, model, default_zero=True)
        return 0.0 if entry is None else _dollars(entry, counts)
    return cost(prices, provider, model, counts)
