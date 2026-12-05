"""A real forwarded turn between two independent Cognitrix processes."""
from __future__ import annotations

import asyncio
import multiprocessing
import shutil
import sqlite3

import pytest
from odbms import DBMS
from test_device_sync import _until, template  # noqa: F401 - shared database schema

from cognitrix.config import SQLITE_BUSY_TIMEOUT_MS
from cognitrix.devices import service as services
from cognitrix.devices import turns
from cognitrix.devices.identity import Home
from cognitrix.sessions.base import Session

pytestmark = pytest.mark.sqlite_only


async def _open_device(folder, schema, name):
    db = folder / f'{name}.db'
    shutil.copy(schema, db)
    with sqlite3.connect(db) as conn:
        conn.execute('INSERT INTO users (id, name, email) VALUES (?, ?, ?)', (name, name, f'{name}@example.com'))
    # Open it the way the app does (config.py): WAL and the app's lock wait,
    # so a sync write on a busy runner can't outlast a 5 s default.
    await DBMS.initialize_async('sqlite', database=str(db), busy_timeout=SQLITE_BUSY_TIMEOUT_MS, journal_mode='WAL')
    service = services.DeviceSync(host='127.0.0.1', port=0, home=Home(folder / name))
    service.home.rename(name)
    await service.start()
    return service


def _receiver_process(folder, schema, invitation, stop):
    async def serve():
        receiver = await _open_device(folder, schema, 'receiver')
        services._service = receiver

        async def reply(chat, message, agent, *, output, **kwargs):
            # Everything up to the actual model turn, including claims and context,
            # ran in the destination process. Both history and identity are local.
            previous = chat.chat[-1]['content']
            answer = f'{chat.user_id} heard {message} after {previous}'
            await output({'type': 'generate', 'content': answer})
            chat.chat.extend([{'role': 'user', 'type': 'text', 'content': message},
                              {'role': 'assistant', 'type': 'text', 'content': answer}])
            await chat.save()

        Session._run_turn = reply
        try:
            await receiver.start_join('receiver', f"127.0.0.1:{invitation['port']}", invitation['code'])
            await asyncio.to_thread(stop.wait, 60)
        finally:
            await receiver.stop()

    asyncio.run(serve())


async def test_remote_process_runs_with_current_history_and_streams_reply(tmp_path, template, monkeypatch):  # noqa: F811 - imported pytest fixture
    from cognitrix.agents import Agent
    from cognitrix.devices import chat_merge
    from cognitrix.providers import LLM
    from cognitrix.session_ownership import claim_new

    sender = await _open_device(tmp_path, template, 'sender')
    monkeypatch.setattr(services, '_service', sender)
    invitation = await sender.make_code('sender')
    ctx = multiprocessing.get_context('spawn')
    stop = ctx.Event()
    child = ctx.Process(target=_receiver_process, args=(tmp_path, template, invitation, stop))
    child.start()
    try:
        pending = await _until(sender.pending_requests, seconds=30)
        sender.decide(pending[0]['id'], True)
        def greeted():
            return [p for p, c in sender.channels.items()
                    if (x := sender._exchanges.get(c)) is not None and x.greeted.is_set()]  # noqa: SLF001

        peer = (await _until(greeted, seconds=30))[0]
        agent = Agent(name='Writer', system_prompt='Write.', llm=LLM(provider='ollama', model='llama3'), owner_id='sender')
        await agent.save()
        chat = Session(agent_id=str(agent.id), user_id='sender', runs_on=peer)
        await chat.save()
        await claim_new(str(chat.id), 'sender', str(agent.id))
        chat.chat.append({'role': 'user', 'type': 'text', 'content': 'latest edit'})
        received = []

        async def emit(event):
            received.append(event)

        terminal = await asyncio.wait_for(turns.forward(peer, chat, 'hello', emit,
                                                       {'attended': True, 'caller_limit': ''}), 25)
        expected = 'receiver heard hello after latest edit'
        assert terminal.get('type') == 'turn_complete', terminal
        assert terminal['reply'] == expected
        latest = await Session.get(str(chat.id))
        assert latest.chat[-1]['content'] == expected
        assert ''.join(event['content'] for event in received if event['type'] == 'generate') == expected
    finally:
        stop.set()
        await asyncio.to_thread(child.join, 10)
        if child.is_alive():
            child.terminate()
            await asyncio.to_thread(child.join, 5)
        await sender.stop()
        chat_merge.set_active(False)
    assert child.exitcode == 0
