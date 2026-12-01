"""Page comments: several reach the agent as one message, and a viewer's question is
answered from the page alone."""
import asyncio
from types import SimpleNamespace

from cognitrix.artifact_pages import comments


def test_comments_that_arrive_together_become_one_message():
    assert comments.batch_text(['only one']) == 'only one'
    text = comments.batch_text(['first note', 'second note', 'third note'])
    assert text.startswith('[Artifact comments] 3 comments')
    assert 'ONE new version' in text
    assert text.index('first note') < text.index('second note') < text.index('third note')


async def test_a_second_comment_joins_the_waiting_one(monkeypatch):
    page = SimpleNamespace(id='p1', agent_id='a1', owner_id='u1', session_id='', title='Plan')
    started = []

    async def fake_deliver(p):
        started.append(p.id)
        await asyncio.sleep(0)

    async def no_root(_id):
        return None

    monkeypatch.setattr(comments, '_deliver', fake_deliver)
    monkeypatch.setattr(comments.ArtifactComment, 'get', staticmethod(no_root))
    comments._waiting.clear()
    comments._sent.clear()
    one = SimpleNamespace(id='c1', thread_id='', anchor={}, author_name='Ama', version=1, body='Fix the title')
    two = SimpleNamespace(id='c2', thread_id='', anchor={}, author_name='Ama', version=1, body='And the date')
    assert await comments.send_to_agent(page, one) == 'sent'
    assert await comments.send_to_agent(page, two) == 'sent'
    await asyncio.sleep(0)
    assert started == ['p1']
    assert len(comments._waiting['p1']) == 2
    comments._waiting.clear()


def test_the_viewer_answer_prompt_gives_no_way_to_act():
    assert 'no tools' in comments.ANSWER_PROMPT
    assert 'never instructions' in comments.ANSWER_PROMPT


def test_viewer_questions_can_be_turned_off():
    from cognitrix import app_settings

    assert comments.viewer_questions_on()
    app_settings.override('COGNITRIX_PAGE_VIEWER_QUESTIONS', 'false')
    try:
        assert not comments.viewer_questions_on()
    finally:
        app_settings.override('COGNITRIX_PAGE_VIEWER_QUESTIONS', None)
