"""Show Card: the agent shows a small structured layout in the chat.

Numbers, a table, a chart and buttons, drawn natively in the web and desktop
app and as text with buttons in chat apps. See ``cognitrix/cards``.

Added per turn to chats and task runs (see ``Session._run_turn``); a button
press comes back to the agent as a message.
"""
from __future__ import annotations

import json
from typing import Any

from cognitrix.cards import CardError, buttons_of, normalize
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

CARD_TOOL_CATEGORY = 'cards'


@tool(category=CARD_TOOL_CATEGORY, retryable=False, max_attempts=1,
      supported_interfaces=['web', 'ws', 'task'], occupies_execution_slot=False)
async def show_card(card: dict[str, Any] | str, *, parent=None) -> ToolOutcome:
    """Show a static or reactive card in the chat: KPIs, tables, charts, diffs, code, interactive controls, and buttons.
    Use it for structured results the person scans, explores, or acts on (status, calculator, comparison, report summary,
    choices). Keep plain answers as text, and use Publish Artifact for a full saved page.
    After the card, add a sentence or two with the takeaway; don't repeat the card's numbers.

    Short form (parts drawn in order):
    {"title": "Weekly sales", "subtitle": "Nov 7-13",
     "fields": [{"label": "Revenue", "value": "$48,210", "change": "+12%", "tone": "good", "unit": "USD", "sparkline": [41, 44, 48]}],
     "chart": {"kind": "bar", "title": "Revenue by day", "unit": "$k",
               "labels": ["Mon", "Tue"], "series": [{"name": "Revenue", "values": [5.1, 6.2]}]},
     "table": {"title": "Top products", "columns": ["Product", "Units"], "rows": [["Linen shirt", 212]], "searchable": true, "sortable": true},
     "text": "Markdown text",
     "buttons": [{"label": "Email to team", "action": "email_team", "style": "primary"},
                 {"label": "Open report", "url": "https://..."}]}

    Reactive v2 cards add "state" (<=64 keys, <=32KB, depth <=3), "derived" (safe exprs: math, filter, sortBy, pluck,
    sum, avg, fmtCurrency, fmtPercent, fmtNumber, fmtCompact, coalesce), {"$expr": "..."} on dynamic values,
    "visibleWhen": "expr", and "repeat": {"items": "expr", "keyExpr": "item.id", "template": {...}} (<=50 items).

    Tree form (nesting depth <=4, <=120 elements; json-render {"root", "elements"} also works):
    - Layout: Stack (direction, gap, surface, divider), Grid (cols 1..4|"auto"), Tabs (variant, stateKey, tabs), Section, Divider
    - Data/Status: Fields/Field/Metric (unit, sparkline), Chart (bar|line|area|pie|scatter, referenceLine, selectStateKey),
      Table (searchable, sortable, maxVisibleRows, selectStateKey), Diff (before, after, layout), Code (code, language, filename, highlightLines),
      Callout (tone: neutral|info|ok|warn|danger, text, collapsible), Progress (bar|steps), Text, Image (data:image/... base64, /api/v1/..., or https://)
    - Controls (bound via stateKey): Slider (min, max, step, format), Toggle, Select (options, variant), Input (inputType: text|number|search)
    - Actions (<=6 buttons): kind "agent_message" (action, value, includeState, repeatable), "local" (ops: set|toggle|inc|reset),
      "stage" (pop out to Stage), "copy" (copyText), or "link" (https:// or internal /path)
    - Escape hatch: Embed (title, html <=128KB, required non-empty fallback text, height 120..560)

    When the person presses an agent_message button you receive
    [Pressed "Email to team" on card "Weekly sales" (action: email_team)] (plus allowlisted state if includeState is set).

    Args:
        card (dict): The card specification, as described above.
    """
    if isinstance(card, str):
        try:
            card = json.loads(card)
        except ValueError:
            return ToolOutcome.failure('bad_card', 'The card must be a JSON object, not text.')
    try:
        clean = normalize(card)
    except CardError as exc:
        issues = '\n'.join(f'- {issue}' for issue in exc.issues)
        return ToolOutcome.failure('bad_card', f'The card was not shown. Fix these and call Show Card again:\n{issues}')
    buttons = buttons_of(clean)
    what = f'Showed card "{clean["title"]}"' if clean['title'] else 'Showed the card'
    hint = (f' It has {len(buttons)} button(s); a press comes back to you as a [Pressed ...] message.'
            if buttons else '')
    return ToolOutcome.success(f'{what} (card_id {clean["id"]}).{hint}', card=clean)
