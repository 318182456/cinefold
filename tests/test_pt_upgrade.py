from types import SimpleNamespace

import pytest
from torrentool.api import Torrent as Seed

from app import services
from app.database.models import Code, CodeStatus, History, UpgradeDownload
from app.schemas.torrent import Torrent
from app.services import ptupgrade as upgrade, washpolicy
from tests.test_scrape_rebuild import library  # noqa: F401


@pytest.fixture
def upgrades(library, monkeypatch):
    code = 'SONE-725'
    settings = library['settings']
    settings.scrape_mode = 'builtin'
    monkeypatch.setattr(services, 'get_settings', lambda: settings)
    monkeypatch.setattr(washpolicy, '_FILE', library['tmp'] / 'policy.json')
    monkeypatch.setattr(washpolicy, 'file_features', lambda *args: dict(quality=1080, duration=120, subtitle=False, uncensored=False))
    monkeypatch.setattr(services, 'is_filtered_code', lambda *args: '')
    choices = [Torrent(id=i, title=title, seeders=5, site='PT') for i, title in enumerate((
        'SONE-725 720p', 'SONE-725 ABC-001 8K', 'SONE-725-CD2 8K', 'SONE-725 2160p'))]
    monkeypatch.setattr(services, 'search_torrents', lambda c: choices)
    file = library['tmp'] / 'SONE-725 2160p.mp4'
    file.write_bytes(b'new video')
    seed = Seed.create_from(file)
    monkeypatch.setattr(services.ptsite, 'get_site_by_name', lambda name: SimpleNamespace(download_seed=lambda t: seed.to_string()))
    pushed, scraped = [], []
    def push(data, name, save_path):
        pushed.append((name, save_path))
        return seed.info_hash
    client = SimpleNamespace(download_path='/test', add_torrent=push, monitor_torrent=lambda *a, **kw: [])
    monkeypatch.setattr(services.downloadclient, 'get_download_client', lambda *a: client)
    monkeypatch.setattr(services.downloadclient, 'list_configured_clients', lambda: ['qb'])
    for name in ('send_downloading_message', 'send_downloaded_message', '_transfer_just_completed', '_limit_bt_upload'):
        monkeypatch.setattr(services, name, lambda *a: None)
    monkeypatch.setattr(services, '_scrape_just_completed', lambda c, hashes: scraped.extend(hashes))
    return client, seed.info_hash, pushed, scraped


def test_preview_and_hash_specific_completion(library, upgrades):
    client, key, pushed, scraped = upgrades
    settings = washpolicy.Policy(enabled=True, auto_download=True, upgrade_codes=['SONE-725'])
    assert upgrade.preview('SONE-725')['candidate']['features']['quality'] == 2160
    assert upgrade.run() == 0
    washpolicy.save_policy(settings)
    assert upgrade.run() == 0 and not pushed
    settings.simulate = False
    washpolicy.save_policy(settings)
    assert upgrade.run() == 1
    assert upgrade.run() == 0 and pushed == [('SONE-725', '/test/cinefold-upgrades/' + key)]
    assert library['video'].samefile(library['source'])
    client.monitor_torrent = lambda hashes: [{'hash': 'download-hash', 'completed': True}]
    assert services.sync_download_status() == 0 and not scraped
    client.monitor_torrent = lambda hashes: [{'hash': key, 'completed': True, 'save_path': '/test'}]
    assert services.sync_download_status() == 1 and scraped == [key]
    assert services.sync_download_status() == 0 and upgrade.run() == 0
    with library['db']() as session:
        assert session.get(UpgradeDownload, key).completed_at
        assert session.get(History, key).save_path == '/test'
        assert session.get(Code, 'SONE-725').status == CodeStatus.COMPLETED


def test_protected_and_duplicate_hash_never_push(library, upgrades):
    client, key, pushed, _ = upgrades
    policy = washpolicy.Policy(enabled=True, auto_download=True, simulate=False,
                               upgrade_codes=['SONE-725'], protected=['SONE-725'])
    washpolicy.save_policy(policy)
    assert not upgrade.run()
    policy.protected = []
    washpolicy.save_policy(policy)
    client.monitor_torrent = lambda *a, **kw: [{'hash': key}]
    assert not upgrade.run() and not pushed
