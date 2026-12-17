import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.endpoints import get_current_user
from app.api.endpoints.medialink import router
from app.services import duplicatepolicy, medialink, mediatrash, mediawash, scrape, washpolicy, watchdir
from tests.test_duplicate_policy import db, library, setup


@pytest.fixture
def configured(tmp_path, monkeypatch, library, db):
    source, old, link, settings = setup(library, monkeypatch, 'overwrite')
    settings.medialink_delete_enabled = True
    monkeypatch.setattr(washpolicy, '_FILE', tmp_path / 'policy.json')
    for module in (medialink, mediatrash, mediawash):
        monkeypatch.setattr(module, 'get_settings', lambda: settings)
    watchdir._register('MEYD-568', str(old), str(link))
    monkeypatch.setattr(duplicatepolicy, 'quality', lambda path, **kw:
        (1080 if Path(path).samefile(old) else 2160, 1000000, 3600))
    return source, old, link


def test_policy_api_persists_and_validates(configured):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: 'tester'
    client = TestClient(app)
    path = '/medialinks/wash-policy'
    defaults = client.get(path).json()['data']
    assert defaults['simulate'] and not defaults['enabled'] and not defaults['auto_download']
    saved = client.put(path, json={**defaults, 'enabled': True, 'upgrade_codes': ['meyd568-C', 'MEYD-568']}).json()['data']
    assert saved['upgrade_codes'] == ['MEYD-568'] and client.get(path).json()['data'] == saved
    assert client.put(path, json={'priority': ['quality']}).status_code == 422
    assert client.put(path, json={'upgrade_codes': ['MEYD-568'] * 51}).status_code == 422


def test_compare_prefs():
    old = dict(quality=1080, subtitle=True, uncensored=False)
    new = dict(quality=2160, subtitle=False, uncensored=True)
    for values, expected in [
        ({}, 'variant'), ({'edition':'original'}, 'replace'),
        ({'edition':'original', 'priority':['subtitle','quality','edition']}, 'keep'),
        ({'edition':'original', 'priority':['edition','quality','subtitle']}, 'keep'),
        ({'edition':'original', 'dual': True}, 'variant'),
        ({'edition':'original', 'protected':['meyd568']}, 'variant'),
    ]:
        policy = washpolicy.Policy(**values).model_dump()
        assert washpolicy.compare('MEYD-568-C', new, old, policy)[0] == expected
        assert washpolicy.compare('MEYD-568', dict(new, part=1), old, policy)[0] == 'variant'
        assert washpolicy.compare('MEYD-568', dict(new, duration=7200), dict(old, duration=3600), policy)[0] == 'variant'


def test_stock_wash_requires_fresh_plan_and_inherits(configured):
    source, old, link = configured
    target = link.with_name('MEYD-568-4K.mp4')
    os.link(source, target)
    watchdir._register('MEYD-568', str(source), str(target))
    washpolicy.save_policy(washpolicy.Policy(enabled=True))
    trial = mediawash.run('MEYD-568')
    assert trial['keep_path'] == str(target) and trial['token']
    with pytest.raises(ValueError, match='模拟'):
        mediawash.run('MEYD-568', trial['token'])
    washpolicy.save_policy(washpolicy.Policy(enabled=True, simulate=False))
    plan = mediawash.run('MEYD-568')
    link.with_suffix('.zh.srt').write_text('old')
    with pytest.raises(ValueError, match='变化'):
        mediawash.run('MEYD-568', plan['token'])
    assert link.exists() and not target.with_suffix('.nfo').exists()
    done = mediawash.run('MEYD-568', mediawash.run('MEYD-568')['token'])
    assert target.samefile(source) and not link.exists() and old.exists()
    assert target.with_suffix('.zh.srt').read_text() == 'old'
    assert 'existing metadata' in target.with_suffix('.nfo').read_text()
    mediatrash.finish(done['trash']['id'])
    assert link.samefile(old)


@pytest.mark.parametrize('simulate', [True, False])
def test_incoming_wash_registers_before_trash(configured, simulate):
    source, old, link = configured
    link.with_suffix('.zh.srt').write_text('old')
    washpolicy.save_policy(washpolicy.Policy(enabled=True, simulate=simulate))
    link.with_suffix('.nfo').write_text('<movie><num>MEYD-568</num><plot>inherited plot</plot><title>old</title></movie>')
    result = scrape.scrape_group('MEYD-568', [scrape.inspect_source(source)])
    assert result.ok and result.links[0].samefile(source), result
    assert link.exists() == simulate and old.exists(), result.warnings
    assert mediatrash.blocks_auto_import(old) != simulate
    if not simulate:
        assert result.links[0].with_suffix('.zh.srt').read_text() == 'old'
        assert 'inherited plot' in result.links[0].with_suffix('.nfo').read_text(encoding='utf8')


def test_downgrade_keeps_original_and_policy_change_is_rechecked(configured, monkeypatch):
    source, old, link = configured
    washpolicy.save_policy(washpolicy.Policy(enabled=True, simulate=False))
    monkeypatch.setattr(duplicatepolicy, 'quality', lambda path, **kw:
        (2160 if Path(path).samefile(old) else 1080, 1000000, 3600))
    result = scrape.scrape_group('MEYD-568', [scrape.inspect_source(source)])
    assert result.ok and result.links == [link] and duplicatepolicy.retained(source, link)
    assert link.samefile(old) and source.exists()
    washpolicy.save_policy(washpolicy.Policy(enabled=True, simulate=False, protected=['meyd568']))
    assert not duplicatepolicy.retained(source, link)
    result = scrape.scrape_group('MEYD-568', [scrape.inspect_source(source)])
    assert result.ok and result.links[0].samefile(source) and link.samefile(old)
    assert not mediawash.run('MEYD-568')['token']


def test_generated_version_label_is_not_a_part(configured):
    source, old, link = configured
    for stem, expected in [('MEYD-568', 0), ('MEYD-568-CD2', 2)]:
        target = link.with_name(stem + ' - version-06acd6f58b.mp4')
        os.link(source, target)
        assert washpolicy.file_features(target, source)['part'] == expected
