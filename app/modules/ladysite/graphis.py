"""Graphis 公开モデル列表。只取与姓名及画廊编号一致的公开头像。"""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from urllib.parse import urljoin, urlsplit

from pyquery import PyQuery

from app.modules.ladysite.transport import FetchCancelled, current_budget

_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_MODEL = re.compile(r'/monthly/model\.php\?ID=([0-9A-Za-z_-]+)')


def _key(name: str) -> str:
    return ''.join(unicodedata.normalize('NFKC', name or '').split()).casefold()


def _match(page: str, key: str, host: str) -> dict:
    doc = PyQuery(page)
    # 多页搜索结果不能仅凭首页确定唯一身份，不扩大探测范围。
    if doc('a[href*="P="][href*="K="]'):
        return {}
    names = set()
    result = {}
    for card in doc('li.model-thum-img').items():
        details = card.next('li.model-info')
        jp, en = (_key(details(selector).text()) for selector in ('.name-jp', '.name-en'))
        if key not in (jp, en):
            continue
        link = card.children('a')
        image = link('img')
        if len(link) != 1 or len(image) != 1:
            return {}
        match = _MODEL.fullmatch(link.attr('href') or '')
        if not match or _key(image.attr('alt')) != jp:
            return {}
        model = match.group(1)
        # 同一人会有多次公开记录；只有日英双名均一致时才合并画廊。
        names.add((jp, en) if jp and en else (jp, en, model))
        if len(names) > 1:
            return {}
        photo = f'https://data.graphis.ne.jp/free/model/{model}/prof.jpg'
        if urljoin(host + '/', image.attr('src') or '') != photo:
            return {}
        if not result:
            result = {'photo': photo, 'source_url': host + match.group(0)}
    return result


def fetch(name: str, site) -> dict:
    """查询公开列表的 K 搜索框，无需打开画廊或登录。"""
    query = ' '.join(unicodedata.normalize('NFKC', name or '').split())
    if not query or len(query) > 100 or not site:
        return {}
    if re.search(r'[ぁ-ヿ一-鿿]', query):
        query = query.replace(' ', '')
    host = site.host.rstrip('/')
    key = host, _key(query)
    budget = current_budget()
    try:
        with budget.acquire(_LOCK) if budget else _LOCK:
            expires, result = _CACHE.get(key, (0, {}))
            if expires > time.monotonic():
                return result.copy()
            page = site.get('/monthly/', params={'K': query}, timeout=8, allow_bypass=False)
            if budget:
                budget.check()
            if not page or not page.strip():
                return {}
            final = urlsplit(getattr(page, 'url', '') or host + '/monthly/')
            if final.netloc != urlsplit(host).netloc or final.path not in ('/monthly/', '/monthly/index.php'):
                return {}
            result = _match(page, key[1], host)
            if len(_CACHE) >= 512:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = (time.monotonic() + (21600 if result else 600), result.copy())
            return result
    except FetchCancelled:
        return {}
