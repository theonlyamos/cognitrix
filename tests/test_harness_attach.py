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
from tests.test_harness import _llm, _run, fake_claude  # noqa: F401 - fixture

PNG = base64.b64encode(b'\x89PNG\r\n\x1a\nfake').decode()
IMAGE = {'role': 'user', 'content': [
    {'type': 'text', 'text': 'User-provided image'},
    {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{PNG}'}},
]}
IMAGE_CONTEXT = {'role': 'system', 'content': '## Image context\nCurrent image refs: img_1'}


@pytest.fixture
def roots(tmp_path, monkeypatch):
    from cognitrix.config import settings

    work = tmp_path / 'data'
    tools = tmp_path / 'tools'
    (tools / 'uploads' / 'd1').mkdir(parents=True)
    (tools / 'uploads' / 'd1' / 'f_abc.pdf').write_bytes(b'%PDF-1.4 doc')
    work.mkdir()
    monkeypatch.setattr(settings, 'workdir', work)
    monkeypatch.setattr(settings, 'tools_root', tools)
    return work, tools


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


def test_attachments_are_saved_as_copies_the_cli_can_read(roots):
    work, tools = roots
    messages = [{'role': 'user', 'content': 'Read these'}, IMAGE,
                _docs('uploads/d1/f_abc.pdf', 'uploads/../secret.txt', '/etc/passwd', 'uploads/d1/missing.txt')]
    saved = ha.save(messages, work)
    assert [Path(a.path).name for a in saved] == ['image-1.png', 'f_abc.pdf']
    assert Path(saved[0].path).read_bytes() == base64.b64decode(PNG)
    assert saved[0].inline and saved[0].image and not saved[1].image
    # A copy, not the upload itself.
    assert Path(saved[1].path).read_bytes() == b'%PDF-1.4 doc'
    assert Path(ha.folder_of(saved)).parent == work / ha.FOLDER_NAME
    note = ha.note(saved)
    assert saved[0].path in note and saved[1].path in note


def test_only_the_newest_message_attachments_are_saved(roots):
    work, _ = roots
    messages = [{'role': 'user', 'content': 'Old'}, IMAGE, {'role': 'assistant', 'content': 'ok'},
                {'role': 'user', 'content': 'New'}]
    assert ha.save(messages, work) == []


def test_old_attachment_folders_are_pruned(roots):
    work, _ = roots
    old = work / ha.FOLDER_NAME / 'old'
    old.mkdir(parents=True)
    os.utime(old, (0, 0))
    ha.save([{'role': 'user', 'content': 'x'}, IMAGE], work)
    assert not old.exists()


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
    assert os.path.join(attach_dir, 'f_abc.pdf') in text['text']


def test_claude_code_without_attachments_keeps_plain_input(roots, fake_claude, tmp_path):  # noqa: F811
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}], folder))
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert '--input-format' not in call['argv'] and call['stdin'] == 'Hi'


def test_other_clis_get_the_paths_and_the_folder():
    saved = [ha.Attached(path='/d/cli-attachments/t/image-1.png', mime='image/png', data=PNG)]
    assert h.stdin_message('gemini-cli', 'Look', saved) == 'Look'
    assert 'Open them with your own file tools' in ha.note(saved)
    assert 'in this message' in ha.note(saved, inline_images=True)


def test_words_and_an_image_in_one_message_keep_the_words(roots):
    mixed = {'role': 'user', 'content': [
        {'type': 'text', 'text': 'What colour is this?'},
        {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{PNG}'}},
    ]}
    _, _, new, users = h.split_prompt([{'role': 'user', 'content': 'Hi'}, {'role': 'assistant', 'content': 'Hello'},
                                       mixed])
    assert new == 'What colour is this?' and users == 2
    work, _ = roots
    assert [a.mime for a in ha.save([mixed], work)] == ['image/png']
