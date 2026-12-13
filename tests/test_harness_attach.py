"""Attachments (images, documents) reach coding agent CLIs (harness_attach.py)."""
import asyncio
import base64
import json
import os
from pathlib import Path

import pytest

from cognitrix.common.folders import WRITE, Folder
from cognitrix.providers import harness as h
from cognitrix.providers import harness_attach as ha
from tests.test_harness import _llm, _run, fake_claude, workdir  # noqa: F401 - fixtures

PNG = base64.b64encode(b'\x89PNG\r\n\x1a\nfake').decode()
IMAGE = {'role': 'user', 'content': [
    {'type': 'text', 'text': 'User-provided image'},
    {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{PNG}'}},
]}
IMAGE_CONTEXT = {'role': 'system', 'content': '## Image context\nCurrent image refs: img_1'}


class _Resolved:
    def __init__(self, mime, data):
        self.mime_type, self.data = mime, data


@pytest.fixture
def roots(tmp_path, monkeypatch):
    """A turn with one granted image (full size + preview) and one granted file."""
    from cognitrix.config import settings
    from cognitrix.media import document_capabilities as caps
    from cognitrix.media import document_storage, media_assets
    from cognitrix.media.context import MediaTurnContext, reset_media_turn_context, set_media_turn_context
    from cognitrix.media.types import MediaAccessError, MediaOwnership
    from cognitrix.tools.utils import ArtifactRef, ToolExecutionContext, _execution_context

    work = tmp_path / 'data'
    work.mkdir()
    monkeypatch.setattr(settings, 'workdir', work)
    owner = MediaOwnership(session_id='chat-1', user_id='u1', agent_id='a1')
    reads: list = []

    async def resolve_image(artifact_id, ownership, variant='original'):
        if artifact_id != 'img_1' or ownership != owner:
            raise MediaAccessError('not yours')
        reads.append(variant)
        return _Resolved('image/png', FULL if variant == 'original' else base64.b64decode(PNG))

    monkeypatch.setattr(media_assets, 'resolve_image', resolve_image)
    monkeypatch.setattr(caps, 'storage_record', lambda capability: capability.storage_key)
    monkeypatch.setattr(document_storage, 'read_document_sync',
                        lambda record: {'uploads/d/f_1.xlsx': b'workbook'}[record])
    token = set_media_turn_context(MediaTurnContext(
        ownership=owner, current_images=[ArtifactRef(id='img_1', mime_type='image/png', filename='chart.png')],
        selected_image=None, vision_data_uri_cache={}))
    ctx = _execution_context.set(ToolExecutionContext(session_id='chat-1', document_capabilities=(
        _capability('uploads/d/f_1.xlsx', 'Q3 budget.xlsx'),)))
    yield work, reads
    _execution_context.reset(ctx)
    reset_media_turn_context(token)


FULL = b'\x89PNG\r\n\x1a\nfull-size'


def _capability(key, name):
    from cognitrix.tools.utils import DocumentCapability

    return DocumentCapability(document_id='doc1', storage_key=key, mime_type='application/zip', filename=name,
                              size_bytes=8, sha256='0' * 64, tools_root_identity='', uploads_identity='',
                              directory_identity='', file_identity='')


def _docs(*paths):
    return {'role': 'user', 'content': ha.DOCUMENTS_MARKER + '\n' + '\n'.join(paths)}


def test_the_words_not_the_attachment_are_the_new_message():
    messages = [{'role': 'system', 'content': 'Be brief.'}, IMAGE_CONTEXT,
                {'role': 'user', 'content': 'Hi'}, {'role': 'assistant', 'content': 'Hello'},
                {'role': 'user', 'content': 'What is in this picture?'}, IMAGE, _docs('uploads/d1/f_abc.pdf')]
    instructions, earlier, new, users = h.split_prompt(messages)
    # The image refs note is about this turn: it must not change the
    # instructions (and with them the CLI session).
    assert instructions == 'Be brief.'
    assert new.startswith('What is in this picture?')
    assert 'Current image refs: img_1' in new
    assert 'not passed' not in new and 'User-provided image' not in new
    assert [m['content'] for m in earlier] == ['Hi', 'Hello']
    # Counted by the person's messages, so the next turn still resumes.
    assert users == 2


def test_past_attachments_do_not_count_as_messages():
    later = [{'role': 'user', 'content': 'Look'}, {'role': 'user', 'content': '[Previously supplied image: img_1]'},
             _docs('uploads/d1/f_abc.pdf'), {'role': 'assistant', 'content': 'A cat.'},
             {'role': 'user', 'content': 'Thanks'}]
    _, earlier, new, users = h.split_prompt(later)
    assert new == 'Thanks' and users == 2
    # Paths under Cognitrix's tools folder mean nothing to the CLI.
    assert '[attached files]' in h._transcript(earlier) and 'uploads/' not in h._transcript(earlier)


def test_only_attachments_still_make_a_message():
    _, _, new, users = h.split_prompt([{'role': 'user', 'content': ''}, IMAGE])
    assert new == 'The person sent the attached files.' and users == 1


def test_claude_code_gets_images_in_the_message(roots, fake_claude, tmp_path):  # noqa: F811
    folder = Folder(str(tmp_path / 'proj'), WRITE, 'work', True)
    Path(folder.root).mkdir()
    messages = [{'role': 'system', 'content': 'Be brief.'}, {'role': 'user', 'content': 'What colour?'}, IMAGE,
                _docs('uploads/d1/f_abc.pdf')]
    asyncio.run(_run(_llm(), messages, folder))
    call = json.loads(fake_claude.read_text().splitlines()[0])
    argv = call['argv']
    assert argv[argv.index('--input-format') + 1] == 'stream-json'
    line = json.loads(call['stdin'])
    assert line['type'] == 'user'
    text, image = line['message']['content']
    assert text['text'].startswith('What colour?')
    assert image == {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': PNG}}
    # The files' folder is the CLI's to read, and the message names the copies.
    added = [a.split('=', 1)[1] for a in argv if a.startswith('--add-dir=')]
    attach_dir = next(d for d in added if ha.FOLDER_NAME in d)
    assert os.path.join(attach_dir, 'Q3 budget.xlsx') in text['text']
    assert os.path.join(attach_dir, 'chart.png') in text['text']
    assert 'uploads/' not in text['text']


def test_claude_code_without_attachments_still_reads_stream_json(workdir, fake_claude, tmp_path):  # noqa: F811
    # Always stream-json, so messages sent while it works can follow (steering).
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}], folder))
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert call['argv'][call['argv'].index('--input-format') + 1] == 'stream-json' and call['stdin'] == 'Hi'


def test_other_clis_get_the_paths_and_the_folder():
    saved = [ha.Attached(path='/d/cli-attachments/t/image-1.png', mime='image/png', data=PNG)]
    assert h.stdin_message('copilot-cli', 'Look', saved) == 'Look'
    assert 'Open them with your own file tools' in ha.note(saved)
    assert 'in this message' in ha.note(saved, inline_images=True)


def test_words_and_an_image_in_one_message_keep_the_words():
    mixed = {'role': 'user', 'content': [
        {'type': 'text', 'text': 'What colour is this?'},
        {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{PNG}'}},
    ]}
    _, _, new, users = h.split_prompt([{'role': 'user', 'content': 'Hi'}, {'role': 'assistant', 'content': 'Hello'},
                                       mixed])
    assert new == 'What colour is this?' and users == 2


def test_only_what_the_turn_granted_is_copied(roots):
    work, reads = roots
    # A path in the message text grants nothing.
    saved = asyncio.run(ha.stage())
    assert [Path(a.path).name for a in saved] == ['chart.png', 'Q3 budget.xlsx']
    image, sheet = saved
    # The file is the full-size original; the message gets the preview.
    assert Path(image.path).read_bytes() == FULL and image.data == PNG and reads == ['original', 'vision']
    assert Path(sheet.path).read_bytes() == b'workbook' and sheet.name == 'Q3 budget.xlsx'
    assert Path(ha.folder_of(saved)).parent == ha.chat_folder('chat-1')
    note = ha.note(saved)
    assert image.path in note and sheet.path in note


def test_a_text_only_model_still_gets_the_files(roots):
    saved = asyncio.run(ha.stage(inline_images=False))
    assert saved[0].image and not saved[0].inline and Path(saved[0].path).read_bytes() == FULL


def test_nothing_granted_nothing_copied(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    assert asyncio.run(ha.stage()) == []
    assert not (tmp_path / ha.FOLDER_NAME).exists()


def test_deleting_the_chat_and_the_sweep_remove_copies(roots):
    work, _ = roots
    saved = asyncio.run(ha.stage())
    turn = Path(ha.folder_of(saved))
    ha.forget_chat('chat-1')
    assert not turn.exists()
    saved = asyncio.run(ha.stage())
    turn = Path(ha.folder_of(saved))
    assert ha.sweep() == 0 and turn.exists()
    os.utime(turn, (0, 0))
    assert ha.sweep() == 1 and not turn.exists() and not turn.parent.exists()


def test_safe_names():
    assert ha.safe_name('../../etc/passwd', 'x') == 'passwd'
    assert ha.safe_name('CON.txt', 'f_1.txt') == 'f_1.txt'
    assert ha.safe_name('a<b>:c?.pdf', 'x') == 'a_b_c.pdf'
    assert ha.safe_name('', 'image-1.png') == 'image-1.png'
    long = ha.safe_name('购物清单' * 30 + '.pdf', 'f_1.pdf')
    assert long.endswith('.pdf') and len(long.encode('utf-8')) <= ha.MAX_NAME_BYTES


def test_group_chat_upload_paths_are_not_sent():
    folded = {'role': 'user', 'content': 'User: Read this\n\nUser: ' + ha.DOCUMENTS_MARKER + '\nuploads/d/f_1.pdf'}
    assert h.split_prompt([folded])[2] == 'User: Read this\n\nUser: [attached files]'


def test_a_request_and_its_files_stay_one_turn_when_history_is_trimmed():
    from cognitrix.sessions.context import partition_turns, shape_history

    chat = [{'role': 'User', 'type': 'text', 'content': 'old ' * 400},
            {'role': 'assistant', 'type': 'text', 'content': 'ok'},
            {'role': 'User', 'type': 'text', 'content': 'Question ' * 300},
            {'role': 'User', 'type': 'text', 'content': ha.DOCUMENTS_MARKER + '\nuploads/d/f_1.pdf'}]
    assert len(partition_turns(chat)) == 2
    kept = shape_history(chat, 500)
    assert kept[0]['content'].startswith('Question') and kept[-1]['content'].startswith(ha.DOCUMENTS_MARKER)


def test_regenerate_brings_back_the_kept_turns_pictures():
    from types import SimpleNamespace

    from cognitrix.utils.sse import _kept_turn_image_ids

    pictures = [{'role': 'User', 'type': 'image', 'artifact': {'id': f'img_{n}'}} for n in range(1, 21)]
    chat = [{'role': 'User', 'type': 'text', 'content': 'old'},
            {'role': 'User', 'type': 'image', 'artifact': {'id': 'img_0'}},
            {'role': 'assistant', 'type': 'text', 'content': 'ok'},
            {'role': 'User', 'type': 'text', 'content': 'What colour?', 'resume': True},
            *pictures,
            {'role': 'User', 'type': 'image_selection', 'artifact': {'id': 'img_0'}},
            {'role': 'User', 'type': 'text', 'content': ha.DOCUMENTS_MARKER + '\nuploads/d/f.pdf'}]
    ids, selected = _kept_turn_image_ids(SimpleNamespace(chat=chat))
    # Every picture the composer accepts (20), and the picked edit source.
    assert ids == tuple(f'img_{n}' for n in range(1, 21)) and selected == 'img_0'
    assert _kept_turn_image_ids(SimpleNamespace(chat=chat[:3])) == ((), None)
    # A mark left behind on an earlier turn is not this turn's.
    later = chat + [{'role': 'assistant', 'type': 'text', 'content': 'Red'},
                    {'role': 'User', 'type': 'text', 'content': 'Thanks'}]
    assert _kept_turn_image_ids(SimpleNamespace(chat=later)) == ((), None)


async def test_an_edit_with_new_uploads_answers_the_kept_message_once(monkeypatch):
    """The rewind's mark is used up even when the edit adds uploads."""
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.tools.utils import ArtifactRef

    async def no_save(self):
        return None

    async def no_reply(self, *a, **k):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    agent = Agent(name='Pip', system_prompt='Test', tools=[], llm=LLM(provider='openai', model='gpt-x', api_key='test'))
    session = Session(agent_id=str(agent.id))
    session.chat = [{'role': 'User', 'type': 'text', 'content': 'Old question', 'resume': True},
                    {'role': 'User', 'type': 'image', 'artifact': {'id': 'img_1'}, 'content': '[x]'}]
    entry_count = len(session.chat)
    image = ArtifactRef(id='img_2', mime_type='image/png').model_dump()
    # Only the history step matters here: stop the turn right after it.
    monkeypatch.setattr(Session, '_turn_folders', lambda self, *a: (_ for _ in ()).throw(RuntimeError('stop')))
    with pytest.raises(RuntimeError, match='stop'):
        await session._run_turn('Edited question', agent, 'web', attachments={'images': [image], 'files': []})
    requests = [m for m in session.chat if m.get('type') == 'text']
    assert [m['content'] for m in requests] == ['Edited question']
    assert not any(m.get('resume') for m in session.chat)
    assert [m['artifact']['id'] for m in session.chat if m.get('type') == 'image'] == ['img_1', 'img_2']
    assert len(session.chat) == entry_count + 1


async def test_a_web_turn_hands_its_document_grants_to_the_cli(workdir, fake_claude, tmp_path, monkeypatch):  # noqa: F811
    """The whole path: the route gives Session the grants, Session gives the CLI the file."""
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.media import document_capabilities as caps
    from cognitrix.media import document_storage
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.sessions.base import Session
    from cognitrix.tools.utils import ToolExecutionContext

    monkeypatch.setattr(caps, 'storage_record', lambda capability: capability.storage_key)
    monkeypatch.setattr(document_storage, 'read_document_sync',
                        lambda record: {'uploads/d/f_1.txt': b'eggs, milk'}[record])

    async def no_save(self):
        return None

    monkeypatch.setattr(Session, 'save', no_save)
    agent = Agent(name='Pip', system_prompt='Test', tools=[], llm=LLM(provider='claude-code', model='sonnet'))
    session = Session(agent_id=str(agent.id))
    context = ToolExecutionContext(host_process_mode=HostProcessMode.TRUSTED_LOCAL,
                                   folders=(Folder(str(tmp_path), WRITE, 'work', True),),
                                   document_capabilities=(_capability('uploads/d/f_1.txt', 'shopping list.txt'),))
    events = []

    async def sink(event):
        events.append(event)

    await session('What is on the shopping list?', agent, 'web', True, sink, {'type': 'chat', 'action': 'x'}, True,
                  attachments={'images': [], 'files': [{'path': 'uploads/d/f_1.txt'}]}, tool_context=context)
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert 'What is on the shopping list?' in call['stdin']
    staged = next(line for line in call['stdin'].splitlines() if 'shopping list.txt' in line)
    path = staged.split(': ', 1)[1] if '": ' in staged else staged[2:]
    assert Path(path.strip()).read_bytes() == b'eggs, milk'
    assert Path(path.strip()).parent.parent == ha.chat_folder(str(session.id))
