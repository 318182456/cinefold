"""入库、存量治理和下载前比较共用一套版本偏好。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.database.session import DATA_DIR
from app.modules.scrape.merge import base_code
from app.services import duplicatepolicy
from app.utils import get_true_code

_FILE = DATA_DIR / 'wash-policy.json'
_KEYS = ('quality', 'subtitle', 'edition')


def canonical(code):
    code = get_true_code(code)
    return base_code(code) or code


class Policy(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool = False
    simulate: bool = True
    auto_download: bool = False
    priority: list[str] = list(_KEYS)
    edition: Literal['neutral', 'uncensored', 'original'] = 'neutral'
    dual: bool = False
    protected: list[str] = Field(default_factory=list, max_length=500)
    upgrade_codes: list[str] = Field(default_factory=list, max_length=50)

    @field_validator('priority')
    @classmethod
    def priorities(cls, value):
        if len(value) != len(_KEYS) or set(value) != set(_KEYS):
            raise ValueError('画质、字幕和版本偏好各需出现一次')
        return value

    @field_validator('protected', 'upgrade_codes')
    @classmethod
    def codes(cls, value):
        codes = [canonical(code) for code in value]
        if any(not code or len(code) > 64 for code in codes):
            raise ValueError('请填写有效番号')
        return list(dict.fromkeys(codes))


def get_policy():
    try:
        return Policy.model_validate_json(_FILE.read_bytes()).model_dump()
    except FileNotFoundError:
        return Policy().model_dump()


def save_policy(policy: Policy):
    from app.services.scrape import _SCRAPE_LOCK
    temp = _FILE.with_suffix('.' + uuid4().hex + '.tmp')
    with _SCRAPE_LOCK:
        try:
            temp.write_text(policy.model_dump_json(), encoding='utf8')
            os.replace(temp, _FILE)
        finally:
            temp.unlink(missing_ok=True)
    return policy.model_dump()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def file_features(path, source=None):
    from app.services.embedded_subtitle import has_embedded_subtitle
    from app.services.scrape import inspect_source
    info = inspect_source(Path(path))
    # 系统生成的十六进制版本尾码偶尔以数字+B 结尾，不能把它识别成 B 分集。
    original_stem = re.sub(r' - version-[0-9a-f]{10}$', '', Path(path).stem)
    if original_stem != Path(path).stem:
        from app.utils.mediafile import detect_part
        info.part = detect_part(original_stem)[0]
    original = inspect_source(Path(source)) if source and Path(source) != Path(path) else info
    height, rate, duration = duplicatepolicy.quality(path, by_height=True) or (0, 0, 0)
    return dict(quality=height, bitrate=rate, duration=duration, part=original.part or info.part,
                subtitle=info.subbed or original.subbed or has_embedded_subtitle(path),
                uncensored=info.uncensored or original.uncensored or info.ltx or original.ltx)


def compare(code, incoming, existing, policy=None):
    policy = get_policy() if policy is None else policy
    if not canonical(code) or canonical(code) in policy['protected']:
        return 'variant', '番号受保护或无法确认'
    if incoming.get('part') or existing.get('part'):
        return 'variant', '分集保留，避免拆散影片'
    a, b = incoming.get('duration'), existing.get('duration')
    if a and b and abs(a - b) > max(10, min(a, b) * 0.05):
        return 'variant', '片长不同，可能是不同剪辑'
    if not incoming.get('quality') or not existing.get('quality'):
        return 'variant', '画质无法核实'
    different = incoming.get('uncensored') != existing.get('uncensored')
    if different and (policy['dual'] or policy['edition'] == 'neutral'):
        return 'variant', '不同版本分别收藏'
    for key in policy['priority']:
        if key == 'quality':
            left, right = incoming['quality'], existing['quality']
            reason = '分辨率较高'
            if left == right and incoming.get('bitrate') and existing.get('bitrate'):
                left, right = incoming['bitrate'], existing['bitrate']
                reason = '同分辨率下码率较高'
        elif key == 'subtitle':
            left, right = bool(incoming.get(key)), bool(existing.get(key))
            reason = '优先保留有字幕版本'
        else:
            if not different:
                continue
            wanted = policy['edition'] == 'uncensored'
            left, right = incoming['uncensored'] == wanted, existing['uncensored'] == wanted
            reason = '符合版本偏好'
        if left != right:
            return ('replace' if left > right else 'keep'), reason
    return 'keep', '偏好相同，保留已有版本'


def local_compare(code, incoming, existing, policy):
    if not incoming.get('duration') or not existing.get('duration'):
        return 'variant', '无法可靠探测片长'
    return compare(code, incoming, existing, policy)
