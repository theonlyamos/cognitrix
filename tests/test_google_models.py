"""Retired Google models swap to Google's named replacement wherever the app sends one."""

import re
from pathlib import Path

from cognitrix.providers import google_models
from cognitrix.providers.base import LLM, _current_model

ROOT = Path(__file__).resolve().parent.parent


def test_current_swaps_retired_and_keeps_prefix():
    assert google_models.current('gemini-2.5-pro') == 'gemini-3.8-flash'
    assert google_models.current('gemini-2.5-flash') == 'gemini-3.5-flash-lite'
    assert google_models.current('models/gemini-2.0-flash') == 'models/gemini-4-hydrogen'
    assert google_models.current('gemini-2.0-flash-001') == 'gemini-4-hydrogen'
    assert google_models.current('gemini-2.5-flash-preview-05-20') == 'gemini-4-hydrogen'
    assert google_models.current('gemini-3-flash-preview') == 'gemini-4-hydrogen'
    assert google_models.current('gemini-3.5-flash') == 'gemini-4-hydrogen'
    assert google_models.current('google/gemini-3.1-flash-lite') == 'google/gemini-3.5-flash-lite'
    assert google_models.current('gemini-2.5-flash-native-audio-preview-09-2025') == 'gemini-3.8-live'
    assert google_models.current('gemini-2.5-flash-preview-tts') == 'gemini-3.8-flash-tts'


def test_current_leaves_live_models_alone():
    for model in ('gemini-3.6-flash', 'gemini-4-neon', 'gemini-2.5-flash-lite', 'google/gemini-4-carbon',
                  'gpt-6.2-sol', ''):
        assert google_models.current(model) == model


def test_replacements_are_not_retired_themselves():
    for old, new in google_models.RETIRED.items():
        assert not google_models.is_retired(new), f'{old} -> {new} which is retired too'


def test_only_google_routes_are_swapped():
    assert _current_model('google', 'gemini-2.5-pro') == 'gemini-3.8-flash'
    assert _current_model('openrouter', 'google/gemini-2.5-pro') == 'google/gemini-3.8-flash'
    assert _current_model('openai', 'gemini-2.5-pro') == 'gemini-2.5-pro'


def test_saved_agent_on_retired_model_gets_replacement():
    llm = LLM(provider='google', model='gemini-2.5-pro', api_key='k')
    assert llm.model == 'gemini-3.8-flash'


def test_shipped_model_lists_name_no_retired_model():
    sources = [ROOT / 'frontend/src/lib/providers.ts', *sorted((ROOT / 'cognitrix').rglob('*.py'))]
    for path in sources:
        if path.name == 'google_models.py':
            continue
        text = path.read_text(encoding='utf-8')
        for name in re.findall(r"""['"`](?:google/|models/)?((?:gemini|imagen)-[a-z0-9.\-]+)['"`]""", text):
            assert name not in google_models.RETIRED, f'{path.relative_to(ROOT)} still names {name}'
