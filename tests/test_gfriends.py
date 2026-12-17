import json
import time
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote

import pytest

from app.modules.ladysite import gfriends
from app.modules.ladysite.transport import FetchBudget, FetchCancelled, current_budget


@pytest.fixture
def site(monkeypatch):
    monkeypatch.setattr(gfriends, '_cache', ('', 0, {}))
    tree = {'Content': {
        'Low': {'甲.jpg': 'first.jpg', '乙.jpg': 'second.jpg'},
        'High & Quality': {'甲.jpg': 'AI-Fix-新 名.jpg?t=123', '甲-1.jpg': 'other.jpg'},
    }}
    return SimpleNamespace(host='https://example.org/dir/master/', get=Mock(return_value=json.dumps(tree)))


def test_exact_name_last_folder_and_cache(site):
    result = gfriends.fetch(' 甲 ', site)
    assert result['source_url'] == 'https://example.org/dir/master/Filetree.json'
    assert unquote(result['photo']) == 'https://example.org/dir/master/Content/High & Quality/AI-Fix-新 名.jpg?t=123'
    assert ' ' not in result['photo'] and result['photo'].isascii()
    assert gfriends.fetch('乙', site)['photo'].endswith('/Low/second.jpg')
    assert not gfriends.fetch('甲乙', site)
    assert not gfriends.fetch('新 名', site)
    site.get.assert_called_once_with('/Filetree.json')
    site.host = 'https://other.test'
    assert gfriends.fetch('甲', site)['photo'].startswith(site.host + '/Content/')
    assert site.get.call_count == 2


def test_untrusted_paths_and_bad_responses_do_not_poison_cache(site):
    site.get.side_effect = ['', '<html>', '[]', '{"Content":[]}', json.dumps({'Content': {
        '..': {'甲.jpg': 'a.jpg'}, 'x': {'甲.jpg': '//other.test/a.jpg', '乙.jpg': 'a.jpg?t=2&bad'},
    }}), site.get.return_value]
    for _ in range(5):
        assert gfriends.fetch('甲', site) == {}
    assert gfriends.fetch('甲', site)['photo'].endswith('?t=123')


def test_budget_applies_to_request_and_cache_wait(site, monkeypatch):
    budget = FetchBudget(time.perf_counter() + 10)
    seen = []
    site.get.side_effect = lambda _: seen.append(current_budget()) or site.get.return_value
    monkeypatch.setattr(gfriends, '_TTL', 0)
    with budget.activate():
        assert gfriends.fetch('甲', site)
        assert gfriends.fetch('甲', site)
        budget.cancel()
        with pytest.raises(FetchCancelled):
            gfriends.fetch('甲', site)
    assert seen == [budget, budget]
