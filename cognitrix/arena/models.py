"""Arena matches: one prompt, several contenders, the person's vote.

A match keeps its contenders and rounds as JSON text (like the agent test
bench), so their shape can grow without a table change. Rows are written
with ``update_many`` on the id: ``update_one`` adds a LIMIT that PostgreSQL
rejects.
"""
from __future__ import annotations

import json
from typing import Any

from pydantic import field_validator

from cognitrix.db import Model

KINDS = ('chat', 'code')
CATEGORIES = ('general', 'code', 'writing', 'research')
MATCH_STATUSES = ('starting', 'running', 'ready', 'stopped')
"""starting: its chats and copies are being made; running: a round is being answered; ready: every contender of the last
round has ended (waiting for a vote or a follow-up); stopped: ended for good."""
VOTES = ('tie', 'bad')
"""Besides a contender's letter: a tie, or "both (all) bad"."""
LABELS = ('A', 'B', 'C', 'D')
MIN_CONTENDERS, MAX_CONTENDERS = 2, len(LABELS)
MAX_PROMPT_CHARS = 20_000
MAX_REPLY_CHARS = 40_000


def _text(value: Any) -> str:
    return '' if value is None else str(value)


def loads(text: str, default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


class ArenaMatch(Model):
    user_id: str
    title: str = ''
    kind: str = 'chat'
    """chat: answers side by side; code: each contender works in its own git copy."""
    category: str = 'general'
    blind: bool = True
    """Names stay hidden until the person votes."""
    revealed: bool = False
    judge: str = 'off'
    """off, or ai: a judge model picks a winner after every round."""
    status: str = 'running'
    folder: str = ''
    """code: the project folder (a git repository) the copies come from."""
    test_command: str = ''
    """code: run in each copy after a round (only where commands may run)."""
    target_branch: str = ''
    """code: the project's branch when the match started; the winner is merged there only."""
    base_commit: str = ''
    """code: the one commit every contender's copy starts from."""
    set_id: str = ''
    """Started by a prompt set run."""
    contenders: str = '[]'
    """JSON list: label, key, name, detail, kind, agent_id, model, chat_id, status,
    error, worktree, stats."""
    rounds: str = '[]'
    """JSON list: index, prompt, started, finished, replies {label: {...}}, vote, judge."""
    created: str = ''
    updated: str = ''

    @field_validator('blind', 'revealed', mode='before')
    @classmethod
    def _bools(cls, value, info):
        if value is None:
            return info.field_name == 'blind'
        return bool(value)

    @field_validator('title', 'kind', 'category', 'judge', 'status', 'folder', 'test_command', 'target_branch', 'base_commit', 'set_id',
                     'contenders', 'rounds', 'created', 'updated', mode='before')
    @classmethod
    def _texts(cls, value):
        return _text(value)

    def contender_list(self) -> list[dict[str, Any]]:
        return loads(self.contenders, [])

    def round_list(self) -> list[dict[str, Any]]:
        return loads(self.rounds, [])


class ArenaPromptSet(Model):
    """Saved prompts that run as matches one after another, judged by a model."""
    __table_name__ = 'arena_prompt_set'

    user_id: str
    name: str = ''
    category: str = 'general'
    prompts: str = '[]'
    """JSON list of prompt texts."""
    last_run: str = '{}'
    """JSON: {'status', 'matches': [ids], 'started', 'finished', 'error'}."""
    created: str = ''

    @field_validator('name', 'category', 'prompts', 'last_run', 'created', mode='before')
    @classmethod
    def _texts(cls, value):
        return _text(value)

    def prompt_list(self) -> list[str]:
        return [str(p) for p in loads(self.prompts, []) if str(p).strip()]


MODELS = (ArenaMatch, ArenaPromptSet)
