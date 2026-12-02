"""Google models that are shut down or retiring, and what replaces each.

From Google's Gemini deprecations page (aistudio.google.com/docs/deprecations,
checked Dec 2 2026). A model is listed when it is already shut down, has a
shutdown date, or Google has taken it out of AI Studio and routes its calls
to a newer model. The replacement is the one Google names; where that one is
itself retiring, it is the end of the chain.

Saved agents, tasks and settings can still name an old model. ``current`` swaps
it for its replacement wherever the app sends a Google model, so nothing breaks
on the shutdown date and the person doesn't have to edit every agent.
"""

from __future__ import annotations

RETIRED: dict[str, str] = {
    # Gemini 2.5 Pro: shut Dec 1 2026, calls route to 3.8 Flash.
    'gemini-2.5-pro': 'gemini-3.8-flash',
    'gemini-2.5-pro-preview-03-25': 'gemini-3.8-flash',
    'gemini-2.5-pro-preview-05-06': 'gemini-3.8-flash',
    'gemini-2.5-pro-preview-06-05': 'gemini-3.8-flash',
    'gemini-2.5-computer-use-preview-10-2025': 'gemini-3.8-flash',
    # Gemini 2.5 Flash: shut Dec 1 2026, calls route to 3.5 Flash-Lite.
    'gemini-2.5-flash': 'gemini-3.5-flash-lite',
    'gemini-2.5-flash-preview-05-20': 'gemini-3.6-flash',
    'gemini-2.5-flash-preview-09-2025': 'gemini-3.5-flash-lite',
    'gemini-2.5-flash-lite-preview-09-2025': 'gemini-3.5-flash-lite',
    # Gemini 2.0: shut Jun 1 2026.
    'gemini-2.0-flash': 'gemini-3.6-flash',
    'gemini-2.0-flash-001': 'gemini-3.6-flash',
    'gemini-2.0-flash-lite': 'gemini-3.5-flash-lite',
    'gemini-2.0-flash-lite-001': 'gemini-3.5-flash-lite',
    'gemini-2.0-flash-lite-preview': 'gemini-3.5-flash-lite',
    'gemini-2.0-flash-lite-preview-02-05': 'gemini-3.5-flash-lite',
    # Gemini 3.
    'gemini-3-pro-preview': 'gemini-3.1-pro-preview',  # shut Mar 9 2026
    'gemini-3-flash-preview': 'gemini-3.6-flash',  # replacement named
    'gemini-3.1-flash-lite-preview': 'gemini-3.5-flash-lite',  # shut May 25 2026
    'gemini-3.1-flash-lite': 'gemini-3.5-flash-lite',  # shuts May 7 2027
    'gemini-3.5-flash': 'gemini-3.6-flash',  # out of AI Studio, routed
    'gemini-3.7-flash': 'gemini-3.8-flash',  # out of AI Studio, routed
    # Voices (text to speech): previews shut Dec 18 2026.
    'gemini-2.5-flash-preview-tts': 'gemini-3.8-flash-tts',
    'gemini-2.5-pro-preview-tts': 'gemini-3.8-flash-tts',
    'gemini-3.1-flash-tts-preview': 'gemini-3.8-flash-tts',
    # Live (talking in calls).
    'gemini-2.5-flash-native-audio-preview-09-2025': 'gemini-3.8-live',  # off Google's list
    'gemini-2.5-flash-native-audio-preview-12-2025': 'gemini-3.8-live',  # shuts Mar 31 2027
    'gemini-3.1-flash-live-preview': 'gemini-3.8-live',  # replacement named
    'gemini-live-2.5-flash-preview': 'gemini-3.8-live',  # shut Dec 9 2025
    'gemini-2.0-flash-live-001': 'gemini-3.8-live',  # shut Dec 9 2025
    # Images.
    'gemini-2.5-flash-image': 'gemini-3.1-flash-lite-image',  # shuts Mar 15 2027
    'gemini-2.5-flash-image-preview': 'gemini-nano-banana-2.1',
    'gemini-2.0-flash-preview-image-generation': 'gemini-nano-banana-2.1',
    'gemini-3.1-flash-image-preview': 'gemini-nano-banana-2.1',
    'gemini-3-pro-image-preview': 'gemini-3-pro-image',
    'gemini-3.1-flash-image': 'gemini-nano-banana-2.1',  # replacement named
    'imagen-4.0-generate-001': 'gemini-nano-banana-2.1',
    'imagen-4.0-ultra-generate-001': 'gemini-nano-banana-2.1',
    'imagen-4.0-fast-generate-001': 'gemini-nano-banana-2.1',
    # Gemini Omni Flash: 1.1 shuts Dec 3 2026.
    'gemini-omni-1.1-flash': 'gemini-omni-1.2-flash',
    'gemini-omni-flash-preview': 'gemini-omni-1.2-flash',
}


def current(model: str) -> str:
    """``model``, or its replacement when Google has retired it.

    Keeps a ``models/`` or ``google/`` (OpenRouter) prefix, and leaves any
    name it doesn't know alone.
    """
    if not model:
        return model
    for prefix in ('models/', 'google/', ''):
        if model.startswith(prefix):
            name = model[len(prefix):]
            if name in RETIRED:
                return prefix + RETIRED[name]
    return model


def is_retired(model: str) -> bool:
    return current(model) != model
