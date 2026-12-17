from app.api.endpoints import datasource, picproxy
from app.database.models import Actor, ActorProfile
from app.modules import ladysite
from app.modules.agent.tools import tool_list_actors
from app.modules.ladysite import sources
from app.services import actormanagement, actorphotos, actorprofile, actorproviders
from tests.test_scrape_reliability import db


def test_switch_order_and_candidates(db, monkeypatch):
    sources.sync_builtin_sources()
    assert actorproviders.enabled(actorproviders.PHOTOS) == ['gfriends', 'graphis']
    assert not {'gfriends', 'graphis', 'wikidata'}.intersection(
        row['key'] for row in sources.enabled_parser_sources())
    monkeypatch.setattr(ladysite, '_enabled_sites', lambda: [])
    monkeypatch.setattr(actorproviders, 'lookup', lambda key, name: {'photo': 'https://example.org/' + key})
    datasource.reorder_datasources(datasource.ReorderRequest(keys=['graphis', 'gfriends']))
    assert [r['source'] for r in actormanagement.candidates('演员甲')] == ['graphis', 'gfriends']
    assert actorproviders.first_photo('演员甲').endswith('graphis')
    datasource.update_datasource('graphis', datasource.SourceRequest(enabled=False))
    sources.sync_builtin_sources()
    assert actorproviders.first_photo('演员甲').endswith('gfriends')
    datasource.delete_datasource('gfriends')
    assert not actorproviders.first_photo('演员甲')


def test_wiki_fills_gaps_does_not_overwrite_or_import_works(db, monkeypatch):
    sources.sync_builtin_sources()
    with db() as s:
        s.add(Actor(name='演员甲', photo='local'))
        s.add(ActorProfile(name='演员甲', data={'height': '162', 'source_url': 'https://javdb.com/a'}))
        s.add(Actor(name='演员乙', subscribed=False))
        s.commit()
    monkeypatch.setattr(actorprofile, '_fetch', lambda *args: {'items': [{'code':'AAA-123'}], 'photo': 'new'})
    def lookup(key, name):
        assert key == 'wikidata'
        return dict(description='简介', birthday='1999-10-23', height='177',
                    source_url='https://www.wikidata.org/wiki/Q123')
    monkeypatch.setattr(actorproviders, 'lookup', lookup)
    actorprofile._import('演员甲', actorphotos._profile('演员甲'), fill_only=True)
    result = actorprofile.profile('演员甲')
    a = result['actor']
    assert (a['photo'], a['birthday'], a['height'], a['description']) == ('local', '1999-10-23', '162', '简介')
    assert a['source_url'].endswith('/a') and a['wikidata_url'].endswith('Q123') and result['total'] == 0
    assert tool_list_actors({'missing_photo': True}) == {'total': 1, 'items': [{'name': '演员乙'}]}
    with db() as s:
        s.get(ActorProfile, '演员甲').data = {'birthday':'1990-01-01'}
        s.commit()
    assert 'description' not in actorphotos._profile('演员甲')


def test_photo_urls_limited_to_known_paths():
    assert picproxy._is_allowed('https://data.graphis.ne.jp/free/model/12/prof.jpg')
    root = 'https://raw.githubusercontent.com/gfriends/gfriends/master/Content/'
    assert picproxy._is_allowed(root + 'profile/portrait.jpg?t=1')
    for url in (root + '../a.jpg', root + 'a.txt', root.replace('gfriends', 'other') + 'a.jpg',
                'https://data.graphis.ne.jp/private/a.jpg'):
        assert not picproxy._is_allowed(url)
