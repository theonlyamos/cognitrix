"""Default image models, kept free of imports so Settings can list them
without loading the image providers (which read settings as they load)."""

from __future__ import annotations

GEMINI_IMAGE_MODEL = 'gemini-nano-banana-2.1'
# Google's image models still being served (aistudio.google.com/docs/deprecations,
# checked Dec 3 2026). Shown as suggestions in Settings; any other name can be typed.
GEMINI_IMAGE_MODELS: tuple[tuple[str, str], ...] = (
    ('gemini-nano-banana-2.1', 'Nano Banana 2.1'),
    ('gemini-3-pro-image', 'Nano Banana Pro'),
    ('gemini-3.1-flash-lite-image', 'Nano Banana 2 Lite'),
)
OPENAI_IMAGE_MODEL = 'gpt-image-2.6-flare'
