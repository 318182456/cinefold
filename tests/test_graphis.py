import time

import pytest

from app.modules.ladysite import graphis
from app.modules.ladysite.transport import FetchBudget


class Site:
    host = 'https://graphis.ne.jp'

    def __init__(self, page):
        self.page = page
        self.calls = []

    def get(self, path, params, **kwargs):
        self.calls.append((path, params))
        return self.page


@pytest.fixture(autouse=True)
def cache(monkeypatch):
    monkeypatch.setattr(graphis, '_CACHE', {})


def card(model='240101_test', jp='山田 花', en='Hana Yamada'):
    return f'''<ul>
        <li class="model-thum-img user-rank-4">
          <a href="/monthly/model.php?ID={model}"><div></div>
          <img alt="{jp}" src="https://data.graphis.ne.jp/free/model/{model}/prof.jpg"></a>
        </li>
        <li class="model-info"><ul><li class="name-jp"><span>{jp}</span></li>
        <li class="name-en">{en}</li></ul></li></ul>'''


def test_public_search_exact_name_only_and_bounded_cache(monkeypatch):
    now = [1000]
    monkeypatch.setattr(graphis.time, 'monotonic', lambda: now[0])
    site = Site(card('other', jp='山田花子', en='Hanako Yamada') + card() + card('earlier'))
    result = graphis.fetch('山田　花', site)
    assert result == {'photo': 'https://data.graphis.ne.jp/free/model/240101_test/prof.jpg',
                      'source_url': 'https://graphis.ne.jp/monthly/model.php?ID=240101_test'}
    result.clear()
    assert graphis.fetch('山田花', site)['photo']
    assert site.calls == [('/monthly/', {'K': '山田花'})]
    now[0] += 21601
    assert graphis.fetch('山田花', site)['photo']
    assert len(site.calls) == 2
    assert graphis.fetch('ＨＡＮＡ Yamada', site)['photo']


@pytest.mark.parametrize('page', [
    card(jp='山田花子'),
    card() + card('another', en='Different Name'),
    card().replace('data.graphis.ne.jp', 'outside.invalid'),
    card().replace('/240101_test/prof.jpg', '/other/prof.jpg'),
    card().replace('alt="山田 花"', 'alt="other"'),
    card().replace('/monthly/model.php', 'https://outside.invalid/monthly/model.php'),
    card() + '<a href="/monthly/index.php?P=2&K=name">2</a>',
    '<p>没有匹配的记录</p>',
])
def test_no_guessing_on_partial_ambiguous_or_unverified_hits(page):
    site = Site(page)
    assert graphis.fetch('山田花', site) == {}
    assert graphis.fetch('山田花', site) == {}
    assert len(site.calls) == 1


def test_expired_budget_and_transient_failure_do_not_poison_results():
    site = Site('')
    budget = FetchBudget(time.perf_counter() + 10)
    with budget.activate():
        budget.cancel()
        assert graphis.fetch('山田花', site) == {}
    assert not site.calls
    assert graphis.fetch('山田花', site) == {}
    site.page = card()
    assert graphis.fetch('山田花', site)['photo']
    assert len(site.calls) == 2
