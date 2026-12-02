"""NVIDIA Nemotron models on OpenRouter: context size, images, output limit."""
from types import SimpleNamespace

import pytest

from cognitrix.providers.base import (
    LARGE_MAX_TOKENS,
    _model_context_window,
    output_token_limit,
    sees_images,
    text_only_model,
)


@pytest.mark.parametrize('model, window', [
    ('nvidia/nemotron-3.5-super-vl', 1_000_000),
    ('nvidia/nemotron-3.5-lightning', 1_000_000),
    ('nvidia/nemotron-3.5-lightning:free', 1_000_000),
    ('nvidia/nemotron-3-ultra-550b-a55b', 262_144),
])
def test_context_windows(model, window):
    assert _model_context_window('openrouter', model) == window


def test_only_super_vl_sees_images():
    def llm(model):
        return SimpleNamespace(model=model, is_multimodal=True)

    assert sees_images(llm('nvidia/nemotron-3.5-super-vl'))
    assert not sees_images(llm('nvidia/nemotron-3.5-lightning'))
    assert not sees_images(llm('nvidia/nemotron-3-ultra-550b-a55b'))
    assert not text_only_model('nvidia/nemotron-3.5-super-vl')


def test_other_models_unchanged():
    assert _model_context_window('openrouter', 'openai/gpt-oss-120b') == 0
    assert not text_only_model('openai/gpt-oss-120b')


def test_large_output_limit():
    llm = SimpleNamespace(model='nvidia/nemotron-3-ultra-550b-a55b', max_tokens=0)
    assert output_token_limit(llm) == LARGE_MAX_TOKENS
