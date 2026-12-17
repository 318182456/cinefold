import json
from concurrent.futures import ThreadPoolExecutor
from xml.etree import ElementTree as ET

import pytest

from app.modules.agent.tools import call_tool
from app.modules.scrape import nfo
from app.modules.translate import translateai
from app.services import scrapeinventory, scrapehistory, scrapesources, scrapewatch, scrape
from tests.test_scrape_sources import env, video  # noqa: F401
from tests.test_scrape_rebuild import library  # noqa: F401


def test_nfo_field_loss_and_concurrent_writes(tmp_path):
    path = tmp_path / 'movie.nfo'
    original = nfo.NfoData(code='ABC-123', title='title', plot='plot', casts='actor',
                           genres='genre', producer='studio')
    assert nfo.write(path, original)
    before = path.read_bytes()
    assert not nfo.write(path, nfo.NfoData(title='title'))
    assert not nfo.write(path, nfo.NfoData(code='ABC-123', title='title'))
    with pytest.raises(ValueError):
        nfo.atomic_write(path, b'<movie>')
    assert path.read_bytes() == before
    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(lambda _: nfo.write(path, original), range(10)))
    assert ET.parse(path).findtext('plot') == 'plot'
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize('broken,reason', [
    ('<think>{"zh":"错误"}', 'stop'), ('{"zh":"截断"}', 'length'),
    ('{"zh":"テスト"}', 'stop'), ('', 'stop'),
])
def test_incomplete_translation_retries_once(monkeypatch, broken, reason):
    replies = iter([(broken, reason), ('<think>{"zh":"草稿"}</think>{"zh":"测试"}', 'stop')])
    def post(self, *args, **kwargs):
        content, finish = next(replies)
        return translateai.httpx.Response(200, request=translateai.httpx.Request("POST", "https://example.invalid"),
            json={"choices":[{"finish_reason":finish, "message":{"content":content}}]})
    monkeypatch.setattr(translateai.httpx.Client, 'post', post)
    assert translateai.TranslateAI('https://example.invalid', 'test', 'test').translate('テスト') == '测试'


def test_incremental_inventory_and_assistant(env):
    root, _, _, _, _ = env
    video(root)
    failed = video(root, 'SSIS-033.mp4')
    video(root, 'unknown.mp4')
    scrapeinventory.refresh_now()
    scrapesources.record_attempt([{'path': str(failed)}], 'SSIS-033', status='failed')
    args = {'view': 'incremental'}
    result = json.loads(call_tool('media_maintenance', json.dumps(args)))
    assert result['total'] == 2
    assert {i['status'] for i in result['items']} == {'pending', 'failed'}


def test_existing_task_execution_and_automatic_dedup(library, monkeypatch):
    settings = library['settings']
    for module in (scrapesources, scrapewatch):
        monkeypatch.setattr(module, 'get_settings', lambda: settings)
    entries = [{'path': str(library['source'])}]
    plan = scrapesources.preview_reorganize(entries)
    assert plan['paths'][0].endswith('SONE-725.mp4')
    assert plan['tokens']['SONE-725']
    with pytest.raises(ValueError, match='试算'):
        scrapesources.start(entries, action='reorganize')
    groups = scrapesources.group_entries([dict(entries[0], code='SONE-725')])
    monkeypatch.setattr(scrape, 'scrape_group', lambda *a, **kw: pytest.fail('unexpected scrape'))
    with scrapehistory.AutomaticTask(groups, settings, 'download') as task:
        result = task.process('SONE-725', groups['SONE-725'])
        assert result.ok and result.warnings
    tasks = []
    class Deferred:
        def __init__(self, target, args, **kwargs):
            self.target, self.args = target, args
        def start(self):
            tasks.append(self)
    monkeypatch.setattr(scrapesources, 'Thread', Deferred)
    monkeypatch.setattr(scrapesources, '_STATE', dict(running=False))
    job = scrapesources.start(entries, action='nfo')
    tasks[0].target(*tasks[0].args)
    job = scrapesources.state()
    assert job['ok'] == 1 and job['results'][0]['nfo_written'] == 1
    assert ET.parse(library['video'].with_suffix('.nfo')).findtext('num') == 'SONE-725'
