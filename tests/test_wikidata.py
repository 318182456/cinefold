import json
import time

import pytest

from app.modules.ladysite.transport import FetchBudget, FetchCancelled, current_budget
from app.modules.ladysite.wikidata import fetch


def claim(value, rank='normal'):
    return {'rank': rank, 'mainsnak': {'datavalue': {'value': value}}}


def person(qid='Q1', name='演员甲', occupation='Q488111', instance='Q5'):
    return {'id': qid, 'labels': {'ja': {'value': name}}, 'aliases': {'en': [{'value': 'Jane Doe'}]},
            'descriptions': {'zh': {'value': '电影演员'}, 'en': {'value': 'actor'}},
            'claims': {'P31': [claim({'id': instance})], 'P106': [claim({'id': occupation})],
                       'P569': [claim({'time': '+1992-02-29T00:00:00Z', 'precision': 11})],
                       'P2048': [claim({'amount': '+1.68', 'unit': 'http://www.wikidata.org/entity/Q11573'})]}}


class Site:
    def __init__(self, *items):
        self.items = {item['id']: item for item in items}
        self.requests = []

    def get(self, path, *, params, headers, timeout, allow_bypass):
        assert path == '/w/api.php' and not allow_bypass and headers['User-Agent']
        assert 0 < timeout <= 12
        self.requests.append((current_budget(), params))
        if params['action'] == 'wbsearchentities':
            return json.dumps({'search': [{'id': key} for key in self.items]})
        assert params['action'] == 'wbgetentities'
        assert params['ids'] == '|'.join(self.items)
        return json.dumps({'entities': self.items})


def test_exact_unique_actor_uses_callers_budget():
    site = Site(person('Q2', occupation='Q123'), person('Q3', instance='Q42'), person())
    budget = FetchBudget(time.perf_counter() + 5)
    with budget.activate():
        assert fetch('演员甲', site) == {'birthday': '1992-02-29', 'height': '168', 'description': '电影演员',
                                         'source_url': 'https://www.wikidata.org/wiki/Q1'}
    assert len(site.requests) == 2 and all(entry[0] is budget for entry in site.requests)
    assert site.requests[0][1]['language'] == 'ja'
    assert current_budget() is None


def test_verified_alias_only_no_guessing():
    assert fetch('JANE DOE', Site(person()))['height'] == '168'
    assert not fetch('JaneDoe', Site(person()))
    assert not fetch('演员甲', Site(person(name='演员甲乙')))
    assert not fetch('演员甲', Site(person(), person('Q2')))
    assert not fetch('演员甲', Site(person(occupation='Q123')))
    assert not fetch('演员甲', Site(person(instance='Q123')))
    assert not fetch('演员甲', Site())
    assert not fetch('未知', None)


def test_deprecated_claims_and_imprecise_conflicting_dates():
    item = person()
    claims = item['claims']
    claims['P569'][0]['mainsnak']['datavalue']['value']['precision'] = 9
    claims['P2048'][0]['rank'] = 'deprecated'
    assert fetch('演员甲', Site(item)) == {'description': '电影演员', 'source_url': 'https://www.wikidata.org/wiki/Q1'}
    claims['P569'] = [claim({'time': date, 'precision': 11}) for date in
                       ['+1992-02-28T00:00:00Z', '+1992-02-29T00:00:00Z']]
    assert 'birthday' not in fetch('演员甲', Site(item))
    claims['P106'][0]['rank'] = 'deprecated'
    assert not fetch('演员甲', Site(item))


@pytest.mark.parametrize('response', ['', '<html>', '{"error":{"code":"maxlag"}}', '{}'])
@pytest.mark.parametrize('phase', ['wbsearchentities', 'wbgetentities'])
def test_failure_is_not_cached_as_absence(response, phase):
    class Broken(Site):
        def get(self, path, **options):
            if options['params']['action'] == phase:
                return response
            return super().get(path, **options)
    with pytest.raises(RuntimeError):
        fetch('演员甲', Broken(person()))


def test_budget_cancelled_before_details():
    class Cancel(Site):
        def get(self, path, **options):
            current_budget().cancel()
            return super().get(path, **options)
    site = Cancel(person())
    with pytest.raises(FetchCancelled):
        fetch('演员甲', site)
    assert len(site.requests) == 1
