"""Gfriends 公开文件树。格式与质量排序见 https://github.com/gfriends/gfriends 。"""
from __future__ import annotations

import json
import re
import threading
import time
from urllib.parse import quote, urlsplit

from app.modules.ladysite.transport import current_budget

_LOCK = threading.Lock()
_TTL = 6 * 3600
# 只保留最近启用的一个镜像，避免切换来源后积累整份文件树。
_cache: tuple[str, float, dict[str, tuple[str, str]]] = ('', 0, {})
_FILE = re.compile(r'([^/\\?#\x00-\x1f]+\.(?:jpe?g|png|webp))(\?t=[0-9]+)?', re.I)


def _index(site, host):
    global _cache
    budget = current_budget()
    with budget.acquire(_LOCK) if budget else _LOCK:
        origin, expires, index = _cache
        if origin == host and time.monotonic() < expires:
            return index
        raw = site.get('/Filetree.json')
        if budget:
            budget.check()
        if not raw:
            return {}
        try:
            tree = json.loads(raw)
        except (ValueError, RecursionError):
            return {}
        content = tree.get('Content') if isinstance(tree, dict) else None
        if not isinstance(content, dict):
            return {}
        index = {}
        # 文件夹按质量升序，后命中者优先。只用明确的姓名键，别名由上游提供。
        for folder, entries in content.items():
            if budget:
                budget.check()
            if (not isinstance(entries, dict) or folder in ('', '.', '..')
                    or re.search(r'[/\\?#\x00-\x1f]', folder)):
                continue
            for key, value in entries.items():
                if key.endswith('.jpg') and isinstance(value, str) and _FILE.fullmatch(value):
                    index[key[:-4]] = (folder, value)
        if budget:
            budget.check()
        if index:
            _cache = (host, time.monotonic() + _TTL, index)
        return index


def fetch(name: str, site) -> dict:
    name = (name or '').strip()
    if not name or not site:
        return {}
    host = site.host.rstrip('/')
    try:
        parsed = urlsplit(host)
    except ValueError:
        return {}
    if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        return {}
    match = _index(site, host).get(name)
    if not match:
        return {}
    folder, value = match
    # 键可能是别名，文件值可能包含 AI-Fix- 前缀和版本时间戳。
    filename, _, timestamp = value.partition('?')
    photo = f"{host}/Content/{quote(folder, safe='')}/{quote(filename, safe='')}"
    if timestamp:
        photo += '?' + timestamp
    return {'photo': photo, 'source_url': host + '/Filetree.json'}
