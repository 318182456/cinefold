import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.core.config import Settings
from app.database.models import Actor, ActorProfile, Code, MediaLink
from app.services import actormanagement as manage, actorprofile, actorphotos
from tests.test_scrape_reliability import db


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(actorphotos, '_STATE', None)
    monkeypatch.setattr(manage.imagecache, 'PIC_DIR', tmp_path / 'pics')
    monkeypatch.setattr(manage, 'get_settings', lambda: Settings(medialink_library_path=str(tmp_path), emby_user_id='1'))


def avatar():
    buffer = BytesIO()
    Image.new('RGB', (40, 50), 'green').save(buffer, 'PNG')
    return base64.b64encode(buffer.getvalue()).decode()


def test_manual_avatar_and_alias_survive_background_refresh(db, monkeypatch):
    from app.modules import ladysite
    monkeypatch.setattr(ladysite, '_enabled_sites', lambda: ['javbus', 'javdb', 'other'])
    monkeypatch.setattr(ladysite, '_fetch_actor_identity', lambda site, name: {'photo': 'https://example.test/' + site})
    assert {row['source'] for row in manage.candidates('甲')} == {'javbus', 'javdb'}
    manage.edit('甲', aliases=['旧甲'], image=avatar())
    actorprofile._import('甲', dict(photo='wrong', aliases=['错误'], name='甲', birthday='1999-01-02'))
    actor = actorprofile.profile('甲')['actor']
    assert actor['aliases'] == ['旧甲']
    assert actor['photo_locked'] and manage._photo_bytes(actor['photo']).startswith(b'\xff\xd8')
    assert actor['birthday'] == '1999-01-02'
    manage.edit('甲', unlock=True)
    actorprofile._import('甲', dict(photo='next', source_url='https://example.test'))
    assert actorprofile.profile('甲')['actor']['photo'] == 'next'
    with pytest.raises(ValueError):
        manage.edit('甲', image='broken')


def test_merge_preview_revalidates_and_updates_only_matching_actor(db, tmp_path):
    video = tmp_path / 'AAA-001.mp4'
    video.touch()
    sidecar = video.with_suffix('.nfo')
    original = '<movie><num>AAA-001</num><actor><name>旧甲</name><role>角色</role></actor></movie>'
    sidecar.write_text(original, encoding='utf8')
    with db() as session:
        session.add_all([Actor(name='甲'), Actor(name='旧甲', subscribed=True), Actor(name='乙', name_2='旧乙'),
                         Code(code='AAA-001', casts='旧甲,乙,旧甲二'),
                         MediaLink(code='AAA-001', link_path=str(video), source_path='input')])
        session.commit()
    with pytest.raises(ValueError, match='冲突'):
        manage.edit('甲', aliases=['旧乙'])
    preview = manage.merge('甲', '旧甲')
    assert preview['files'] == [str(sidecar)]
    assert sidecar.read_text(encoding='utf8') == original
    sidecar.write_text(original + '\n', encoding='utf8')
    with pytest.raises(ValueError, match='过期'):
        manage.merge('甲', '旧甲', preview['token'])
    plan = manage.merge('甲', '旧甲')
    manage.merge('甲', '旧甲', plan['token'])
    assert '<name>甲</name><role>角色</role>' in sidecar.read_text(encoding='utf8')
    with db() as session:
        assert not session.get(Actor, '旧甲')
        assert session.get(Actor, '甲').subscribed
        assert session.get(Code, 'AAA-001').casts == '甲,乙,旧甲二'
    assert actorprofile.profile('旧甲')['actor']['name'] == '甲'


def test_merge_rolls_back_failure(db, tmp_path, monkeypatch):
    with db() as session:
        for code in ('AAA-001', 'AAA-002'):
            video = tmp_path / (code + '.mp4')
            video.touch()
            video.with_suffix('.nfo').write_text('<movie><actor><name>乙</name></actor></movie>', encoding='utf8')
            session.add_all([Code(code=code, casts='乙'), MediaLink(code=code, source_path='input', link_path=str(video))])
        session.commit()
    plan = manage.merge('甲', '乙')
    write = manage.nfo.atomic_write
    def fail(path, content):
        if path.stem == 'AAA-002':
            raise OSError('read only')
        write(path, content)
    monkeypatch.setattr(manage.nfo, 'atomic_write', fail)
    with pytest.raises(OSError):
        manage.merge('甲', '乙', plan['token'])
    assert all('<name>乙</name>' in p.read_text(encoding='utf8') for p in tmp_path.glob('*.nfo'))
    with db() as session:
        assert session.get(Code, 'AAA-001').casts == '乙'
        assert not session.get(Actor, '甲')


def test_batch_fills_missing_without_importing_works(db, monkeypatch):
    class Inline:
        def submit(self, fn, *args):
            fn(*args)
    monkeypatch.setattr(actorphotos, '_POOL', Inline())
    monkeypatch.setattr(actorphotos, '_profile', lambda name: {'name': name, 'birthday': '2000', 'height': '164'})
    with db() as session:
        session.add(ActorProfile(name='甲', data={'height': '163'}))
        session.commit()
    result = actorphotos.start(['甲'], profiles=True)
    assert result['ok'] == 1 and actorphotos.current()['phase'] == 'completed'
    detail = actorprofile.profile('甲')
    assert (detail['actor']['height'], detail['actor']['birthday'], detail['total']) == ('163', '2000', 0)


@pytest.mark.parametrize('existing', [True, False])
def test_emby_protects_existing_photo_and_revalidates_server(db, monkeypatch, existing):
    import app.modules.mediaserver.emby as emby
    from types import SimpleNamespace
    manage.edit('甲', aliases=['旧甲'], image=avatar())
    monkeypatch.setattr(emby, 'Emby', lambda: SimpleNamespace(url='https://example.test', api_key='test'))
    server = ['server']
    posts = []
    def send(request):
        path = request.url.path
        if request.method == 'POST':
            posts.append(path)
            return httpx.Response(204)
        if path.endswith('/System/Info'):
            return httpx.Response(200, json={'Id': server[0]})
        hit = dict(Id='22', ServerId=server[0], Name='旧甲', Type='Person', ImageTags={'Primary': 'old'} if existing else {})
        return httpx.Response(200, json={'Items': [hit]} if path.endswith('/Persons') else hit)
    client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: client(transport=httpx.MockTransport(send), **kwargs))
    preview = manage.emby('甲')
    assert not posts
    server[0] = 'other'
    with pytest.raises(ValueError, match='变化'):
        manage.emby('甲', preview['token'])
    assert not posts
    server[0] = 'server'
    manage.emby('甲', preview['token'])
    assert posts == ['/emby/Items/22'] + ([] if existing else ['/emby/Items/22/Images/Primary'])
    server[0] = 'other'
    with pytest.raises(ValueError, match='原绑定'):
        manage.emby('甲')
