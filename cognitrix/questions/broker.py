from __future__ import annotations

import asyncio
import contextlib
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from cognitrix.questions.models import (
    ItemAnswer,
    QuestionAction,
    QuestionAnswer,
    QuestionSpec,
    QuestionValidationError,
)


AUTO_SUBMIT_SECONDS = 60.0
AUTO_SUBMIT_CLOCK_SKEW_GRACE_SECONDS = 2.0


class QuestionChannelUnavailable(RuntimeError):
    pass


class QuestionTurnCancelled(asyncio.CancelledError):
    pass


@dataclass(frozen=True)
class QuestionTurnContext:
    emit: Callable[[dict[str, Any]], Awaitable[None]]
    session_id: str
    stream_id: str
    user_key: str
    # A web chat the person started: the question is pushed to their
    # browsers if it waits unanswered (common/push_alerts.py).
    push: bool = False
    agent_name: str = ''
    href: str = ''
    allow_auto_submit: bool = False


@dataclass
class PendingQuestion:
    request_id: str
    context: QuestionTurnContext
    spec: QuestionSpec
    future: asyncio.Future[QuestionAnswer | object]
    auto_submit_at: datetime | None

    def event(self) -> dict[str, Any]:
        deadline = self.auto_submit_at
        return {
            'type': 'question_request',
            'request_id': self.request_id,
            'session_id': self.context.session_id,
            **self.spec.to_event(),
            'auto_submit_seconds': (
                max(1, int(round(AUTO_SUBMIT_SECONDS)))
                if deadline is not None else None
            ),
            'auto_submit_at': (
                deadline.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
                if deadline is not None else None
            ),
        }


question_turn_ctx: ContextVar[QuestionTurnContext | None] = ContextVar(
    'question_turn_ctx', default=None,
)
_PENDING: dict[str, PendingQuestion] = {}
_PENDING_BY_STREAM: dict[tuple[str, str], str] = {}
_CANCELLED = object()


def _stream_key(user_key: str, stream_id: str) -> tuple[str, str]:
    return str(user_key), str(stream_id)


def pending_question(user_key: str, stream_id: str) -> dict[str, Any] | None:
    request_id = _PENDING_BY_STREAM.get(_stream_key(user_key, stream_id))
    pending = _PENDING.get(request_id or '')
    return pending.event() if pending is not None else None


def has_pending_question(request_id: str, user_key: str) -> bool:
    pending = _PENDING.get(str(request_id))
    return (
        pending is not None
        and pending.context.user_key == str(user_key)
        and not pending.future.done()
    )


def cancel_questions_for_stream(user_key: str, stream_id: str) -> None:
    request_id = _PENDING_BY_STREAM.get(_stream_key(user_key, stream_id))
    pending = _PENDING.get(request_id or '')
    if pending is not None and not pending.future.done():
        pending.future.set_result(_CANCELLED)


async def _auto_submit_if_due(pending: PendingQuestion) -> None:
    current = _PENDING.get(pending.request_id)
    if current is not pending or pending.future.done():
        return
    deadline = pending.auto_submit_at
    if deadline is None or deadline > datetime.now(timezone.utc):
        return
    items = pending.spec.items
    if len(items) == 1 and not items[0].multiple:
        option = items[0].option(items[0].recommended_option_id or '')
        if option is not None:
            pending.future.set_result(QuestionAnswer.option(
                option.id, option.label, auto_submitted=True,
            ))
        return
    if all(item.recommended_option_ids for item in items):
        pending.future.set_result(QuestionAnswer.of_items(
            tuple(ItemAnswer(item, item.recommended_option_ids) for item in items),
            auto_submitted=True,
        ))


async def _should_auto_submit(spec: QuestionSpec, context: QuestionTurnContext) -> bool:
    if not context.allow_auto_submit or spec.secret or not spec.can_auto_submit_recommended:
        return False
    if spec.respect_timeout_preference:
        from cognitrix.assistant import proactivity

        action = await proactivity.question_timeout_action_for(context.user_key)
        return action == 'recommended'
    return bool(spec.auto_submit_recommended)


def _auto_submit_due(pending: PendingQuestion) -> bool:
    deadline = pending.auto_submit_at
    if deadline is None or pending.spec.secret:
        return False
    return datetime.now(timezone.utc) >= deadline - timedelta(
        seconds=AUTO_SUBMIT_CLOCK_SKEW_GRACE_SECONDS,
    )


def _matches_recommended_items(parsed: tuple[ItemAnswer, ...]) -> bool:
    return bool(parsed) and all(
        not ans.skipped
        and not ans.text
        and bool(ans.item.recommended_option_ids)
        and set(ans.option_ids) == set(ans.item.recommended_option_ids)
        for ans in parsed
    )


async def ask_question(spec: QuestionSpec) -> QuestionAnswer:
    context = question_turn_ctx.get()
    if context is None or context.emit is None:
        raise QuestionChannelUnavailable(
            'Ask User requires an active interactive web chat channel',
        )
    key = _stream_key(context.user_key, context.stream_id)
    if key in _PENDING_BY_STREAM:
        raise RuntimeError('A question is already pending for this turn')

    effective_auto_submit = await _should_auto_submit(spec, context)
    if key in _PENDING_BY_STREAM:
        raise RuntimeError('A question is already pending for this turn')

    request_id = f'question-{uuid.uuid4().hex}'
    future = asyncio.get_running_loop().create_future()
    deadline = (
        datetime.now(timezone.utc) + timedelta(seconds=AUTO_SUBMIT_SECONDS)
        if effective_auto_submit else None
    )
    pending = PendingQuestion(request_id, context, spec, future, deadline)
    _PENDING[request_id] = pending
    _PENDING_BY_STREAM[key] = request_id

    try:
        await context.emit(pending.event())
        try:
            from cognitrix.common import push_alerts

            push_alerts.schedule_question(request_id, context)
        except Exception:
            pass
        while True:
            deadline = pending.auto_submit_at
            if deadline is None:
                result = await future
            else:
                remaining = max(
                    0.0, (deadline - datetime.now(timezone.utc)).total_seconds(),
                )
                try:
                    result = await asyncio.wait_for(
                        asyncio.shield(future), timeout=remaining,
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    await _auto_submit_if_due(pending)
                    continue
            if result is _CANCELLED:
                raise QuestionTurnCancelled('Question cancelled by user')
            assert isinstance(result, QuestionAnswer)
            return result
    finally:
        _PENDING.pop(request_id, None)
        if _PENDING_BY_STREAM.get(key) == request_id:
            _PENDING_BY_STREAM.pop(key, None)
        # The answer may have come from the runner itself or the timer while
        # another device still displays the card for this turn.
        with contextlib.suppress(Exception):
            await context.emit({'type': 'question_resolved', 'request_id': request_id,
                                'session_id': context.session_id})


async def resolve_question(
    request_id: str,
    user_key: str,
    action: QuestionAction | str,
    *,
    option_id: str | None = None,
    text: str | None = None,
    answers: list[Any] | None = None,
    auto_submitted: bool = False,
    allow_secret: bool = False,
) -> bool:
    pending = _PENDING.get(str(request_id))
    if pending is None or pending.context.user_key != str(user_key) or pending.future.done():
        return False
    try:
        normalized_action = QuestionAction(action)
    except ValueError:
        return False

    given = answers is not None
    if normalized_action is QuestionAction.STOP_TIMER:
        if (
            given
            or option_id is not None
            or text is not None
            or auto_submitted
            or pending.auto_submit_at is None
        ):
            return False
        pending.auto_submit_at = None
        await pending.context.emit(pending.event())
        return True

    if normalized_action is QuestionAction.CANCEL:
        if given or option_id is not None or text is not None or auto_submitted:
            return False
        pending.future.set_result(_CANCELLED)
        return True

    # Secret sign-in prompts must only be answered via the credential vault route.
    if pending.spec.secret and not allow_secret:
        return False

    is_auto = bool(auto_submitted)
    if is_auto and not _auto_submit_due(pending):
        return False

    items = pending.spec.items
    if given:
        # The card's answer: one entry per question, in any order.
        if option_id is not None or text is not None or not isinstance(answers, list):
            return False
        by_id = {}
        for value in answers:
            qid = value.get('question_id') if isinstance(value, dict) else None
            if not isinstance(qid, str) or qid in by_id:
                return False
            by_id[qid] = value
        if set(by_id) != {item.id for item in items}:
            return False
        try:
            parsed = tuple(ItemAnswer.parse(item, by_id[item.id]) for item in items)
        except QuestionValidationError:
            return False
        if is_auto and not _matches_recommended_items(parsed):
            return False
        pending.future.set_result(QuestionAnswer.of_items(parsed, auto_submitted=is_auto))
        return True

    has_option = option_id is not None
    has_text = text is not None
    if has_option == has_text:
        return False
    if has_option:
        first = items[0]
        option = first.option(str(option_id))
        if option is None:
            return False
        if len(items) == 1 and not first.multiple:
            if is_auto and (
                not first.recommended_option_ids
                or set(first.recommended_option_ids) != {option.id}
            ):
                return False
            pending.future.set_result(
                QuestionAnswer.option(option.id, option.label, auto_submitted=is_auto)
            )
        else:
            # A chat app or voice answered the first question; the rest
            # were not shown there.
            parsed = (
                ItemAnswer(first, (option.id,)),
                *(ItemAnswer(item, skipped=True) for item in items[1:]),
            )
            if is_auto and not _matches_recommended_items(parsed):
                return False
            pending.future.set_result(QuestionAnswer.of_items(parsed, auto_submitted=is_auto))
        return True

    if is_auto:
        return False
    normalized_text = str(text or '').strip()
    if not normalized_text or len(normalized_text) > 4000:
        return False
    # Typed words always answer: the card offers "Something else" on every
    # question, and a reply typed in the chat box answers the whole card.
    pending.future.set_result(QuestionAnswer.free_text(normalized_text))
    return True


def pending_secret(request_id: str, user_key: str) -> dict[str, Any] | None:
    """The sign-in an open Ask For Sign-in card asks this person for, or None."""
    pending = _PENDING.get(str(request_id))
    if pending is None or pending.context.user_key != str(user_key) or pending.future.done():
        return None
    return dict(pending.spec.secret) if pending.spec.secret else None
