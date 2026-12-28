"""Phase 2 Streaming MDX/JSX Response Channel backend runtime.

Provides incremental fenced ``cognitrix-ui`` parsing, best-effort JSX
auto-closing, closed-allowlist static security validation, bounded async
read-only hydration, per-session circuit breaking, and non-web Markdown
lowering.
"""
from __future__ import annotations

from cognitrix.ui_stream.hydrator import (
    MAX_CONCURRENT_HYDRATIONS,
    MAX_HYDRATIONS_PER_TURN,
    UiHydrator,
)
from cognitrix.ui_stream.parser import (
    DEFAULT_MAX_PATCH_HZ,
    DEFAULT_MIN_PATCH_INTERVAL_S,
    UiStreamProcessor,
    auto_close_jsx,
    generate_markdown_fallback,
)
from cognitrix.ui_stream.prompt import (
    PHASE2_UI_PROMPT,
    UiCircuitBreaker,
    default_circuit_breaker,
    lower_ui_blocks_to_markdown,
    phase2_ui_enabled,
    ui_stream_prompt_note,
)
from cognitrix.ui_stream.validator import (
    ALLOWED_COMPONENTS,
    ALLOWED_PRIMITIVES,
    FORBIDDEN_IDENTIFIERS,
    HYDRATION_COMPONENTS,
    MAX_DEPTH,
    MAX_SOURCE_BYTES,
    MAX_TAGS,
    HydrationRef,
    ValidationResult,
    extract_hydration_refs,
    validate_ui_source,
)

__all__ = [
    'ALLOWED_COMPONENTS',
    'ALLOWED_PRIMITIVES',
    'DEFAULT_MAX_PATCH_HZ',
    'DEFAULT_MIN_PATCH_INTERVAL_S',
    'FORBIDDEN_IDENTIFIERS',
    'HYDRATION_COMPONENTS',
    'MAX_CONCURRENT_HYDRATIONS',
    'MAX_DEPTH',
    'MAX_HYDRATIONS_PER_TURN',
    'MAX_SOURCE_BYTES',
    'MAX_TAGS',
    'PHASE2_UI_PROMPT',
    'HydrationRef',
    'UiCircuitBreaker',
    'UiHydrator',
    'UiStreamProcessor',
    'ValidationResult',
    'auto_close_jsx',
    'default_circuit_breaker',
    'extract_hydration_refs',
    'generate_markdown_fallback',
    'lower_ui_blocks_to_markdown',
    'phase2_ui_enabled',
    'ui_stream_prompt_note',
    'validate_ui_source',
]
