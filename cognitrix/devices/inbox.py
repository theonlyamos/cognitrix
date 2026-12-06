"""Browser controls for a turn running on a paired device."""
from __future__ import annotations

from typing import Any

from cognitrix.devices import turns
from cognitrix.devices.calls import CallError, op
from cognitrix.sessions import runs


async def edit(run: runs.ChatRun, *, text: str | None = None, withdraw: str | None = None) -> dict | None:
    """Change the executor's inbox and return the message it actually changed."""
    if run.remote_device:
        svc = turns.sync()
        if svc is None or str(svc.engine.owner) != run.user_key:
            raise CallError('offline', 'The device running this turn is unavailable.')
        return await svc.call(run.remote_device, 'chat_inbox', {
            'session_id': run.session_id, 'sender_run_id': run.run_id,
            **({'withdraw': withdraw} if withdraw is not None else {'text': text}),
        })
    message = run.withdraw(withdraw) if withdraw is not None else run.steer(text or '', source='web')
    return message.as_dict() if message is not None else None


def _executor_run(peer: str, args: dict[str, Any]) -> runs.ChatRun | None:
    svc = turns.sync()
    if svc is None:
        return None
    run = runs.get_run(str(svc.engine.owner), str(args.get('session_id') or ''))
    token = args.get('sender_run_id')
    if not isinstance(token, str) or not token or run is None or run.forwarded_from != (peer, token):
        return None
    return run


async def stop(run: runs.ChatRun) -> bool:
    """Ask the executor to finish the exact run; its original RPC carries unread messages."""
    svc = turns.sync()
    if svc is None or str(svc.engine.owner) != run.user_key:
        raise CallError('offline', 'The device running this turn is unavailable.')
    stopped = await svc.call(run.remote_device, 'chat_stop', {
        'session_id': run.session_id, 'sender_run_id': run.run_id,
    }, timeout=5)
    return stopped is True


@op('chat_stop')
async def _stop(peer: str, args: dict[str, Any], send) -> bool:
    run = _executor_run(peer, args)
    if run is None:
        return False
    # Completion can race Stop while the executor's history is syncing back.
    return not run.running or bool(run.stop and run.stop())


@op('chat_inbox')
async def _handle(peer: str, args: dict[str, Any], send) -> dict | None:
    run = _executor_run(peer, args)
    if run is None or not run.running or not run.steerable:
        return None
    if isinstance(args.get('withdraw'), str):
        message = run.withdraw(args['withdraw'])
    elif isinstance(args.get('text'), str):
        try:
            message = run.steer(args['text'], source='web')
        except runs.InboxFull as exc:
            raise CallError('inbox_full', str(exc)) from exc
        except ValueError as exc:
            raise CallError('invalid', str(exc)) from exc
    else:
        raise CallError('invalid', 'A message or withdrawal is required.')
    return message.as_dict() if message is not None else None
