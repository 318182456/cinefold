"""Wikidata 人物简介。只接受可唯一核验的演员实体，不推断关联作品或别名。"""
from __future__ import annotations

from datetime import date
import json
import re
import time

from app.modules.ladysite.base import SiteClient
from app.modules.ladysite.transport import FetchBudget, current_budget
from app.utils.actornames import normalize, valid

# 演员、电影演员、电视演员、配音演员、成人电影演员。
USER_AGENT = 'Cinefold/0.1 (https://github.com/318182456/cinefold; actor metadata)'
_OCCUPATIONS = {'Q33999', 'Q10800557', 'Q10798782', 'Q2405480', 'Q488111'}
_LANGUAGES = ('zh-hans', 'zh', 'zh-hant', 'ja', 'en')


def _request(site, budget, action, **params):
    budget.check()
    page = site.get('/w/api.php', params=dict(action=action, format='json', formatversion=2, **params),
                    headers={'User-Agent': USER_AGENT},
                    allow_bypass=False, timeout=min(12, budget.remaining()))
    budget.check()
    if not page:
        raise RuntimeError('Wikidata 请求失败，请检查网络或访问限制')
    try:
        data = json.loads(page)
    except ValueError as exc:
        raise RuntimeError('Wikidata 未返回 JSON') from exc
    if not isinstance(data, dict) or 'error' in data or 'errors' in data:
        raise RuntimeError('Wikidata API 返回错误')
    return data


def _values(claims, prop):
    statements = [s for s in claims.get(prop, []) if s.get('rank') != 'deprecated']
    preferred = [s for s in statements if s.get('rank') == 'preferred']
    for statement in preferred or statements:
        value = statement.get('mainsnak', {}).get('datavalue', {}).get('value')
        if isinstance(value, dict):
            yield value


def _matches(item, key):
    labels = list(item.get('labels', {}).values())
    for group in item.get('aliases', {}).values():
        labels.extend(group)
    if not any(normalize(entry.get('value')).casefold() == key for entry in labels):
        return False
    claims = item['claims']
    return (any(v.get('id') == 'Q5' for v in _values(claims, 'P31'))
            and any(v.get('id') in _OCCUPATIONS for v in _values(claims, 'P106')))


def _profile(item):
    claims = item['claims']
    result = {}
    descriptions = item.get('descriptions', {})
    for lang in _LANGUAGES:
        text = descriptions.get(lang, {}).get('value', '').strip()
        if text:
            result['description'] = text
            break
    birthdays = set()
    for value in _values(claims, 'P569'):
        if value.get('precision') != 11 or not value.get('calendarmodel', '/Q1985727').endswith('/Q1985727'):
            continue
        stamp = re.fullmatch(r'\+(\d{4}-\d\d-\d\d)T00:00:00Z', value.get('time', ''))
        if stamp:
            try:
                birthdays.add(date.fromisoformat(stamp[1]).isoformat())
            except ValueError:
                continue
    if len(birthdays) == 1:
        result['birthday'] = birthdays.pop()
    heights = set()
    for value in _values(claims, 'P2048'):
        unit = value.get('unit', '').rsplit('/', 1)[-1]
        factor = {'Q11573': 100, 'Q174728': 1}.get(unit)
        if factor and re.fullmatch(r'\+?\d{1,3}(?:\.\d+)?', str(value.get('amount', ''))):
            cm = float(value['amount']) * factor
            if 50 <= cm <= 260:
                heights.add(f'{cm:g}')
    if len(heights) == 1:
        result['height'] = heights.pop()
    if result:
        result['source_url'] = 'https://www.wikidata.org/wiki/' + item['id']
    return result


def fetch(name: str, site: SiteClient) -> dict:
    """两次请求共用调用者的预算。仅完整无匹配或身份不确定时返回空字典。"""
    name = normalize(name)
    if not valid(name):
        return {}
    budget = current_budget() or FetchBudget(time.perf_counter() + 20)
    with budget.activate():
        lang = 'ja' if re.search(r'[\u3040-\u30ff\u3400-\u9fff]', name) else 'en'
        data = _request(site, budget, 'wbsearchentities', search=name, language=lang, type='item', limit=20)
        rows = data.get('search')
        if not isinstance(rows, list):
            raise RuntimeError('Wikidata 搜索响应缺失')
        # 搜索结果截断时不能确定后面是否还有同名演员。
        if not rows or 'search-continue' in data:
            return {}
        if any(not isinstance(row, dict) or not re.fullmatch(r'Q[1-9]\d*', str(row.get('id'))) for row in rows):
            raise RuntimeError('Wikidata 搜索结果缺少有效实体编号')
        ids = list(dict.fromkeys(row['id'] for row in rows))
        data = _request(site, budget, 'wbgetentities', ids='|'.join(ids), languages='|'.join(_LANGUAGES),
                        props='labels|aliases|descriptions|claims')
        entities = data.get('entities')
        if not isinstance(entities, dict):
            raise RuntimeError('Wikidata 实体响应缺失')
        matches = []
        for qid in ids:
            item = entities.get(qid)
            if not isinstance(item, dict) or item.get('id') != qid or not isinstance(item.get('claims'), dict):
                raise RuntimeError('Wikidata 实体不完整')
            if _matches(item, name.casefold()):
                matches.append(item)
        return _profile(matches[0]) if len(matches) == 1 else {}
