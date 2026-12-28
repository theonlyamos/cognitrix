"""Agent cards: small structured layouts an agent shows in the chat.

The agent writes a card with the Show Card tool (``cognitrix/tools/cards.py``)
as a tree of typed elements: fields, a table, a chart, interactive controls,
and buttons. The server checks it here and stores the cleaned card on the tool
outcome, so the chat draws it (``frontend/src/components/cards``) and chat apps
get a deterministic Markdown version (``to_markdown``) with buttons.

The element names and the flat ``{"root", "elements"}`` form follow
json-render (Apache-2.0), so specs written for it mostly work here.
"""
from cognitrix.cards.expr import (
    ExprError,
    evaluate_derived,
    evaluate_expr,
    validate_expr,
)
from cognitrix.cards.spec import (
    CardError,
    button_message,
    buttons_of,
    normalize,
    to_markdown,
)

__all__ = [
    'CardError',
    'ExprError',
    'button_message',
    'buttons_of',
    'evaluate_derived',
    'evaluate_expr',
    'normalize',
    'to_markdown',
    'validate_expr',
]
