"""在抓取边界验证页面身份；请求参数不能作为返回番号的证据。"""
from __future__ import annotations

import json
import re
import unicodedata
from urllib.parse import unquote, urlparse

from pyquery import PyQuery

from app.utils import CODE_PATTERN, _CODE_SUFFIX, get_true_code


def normalize_code(value: str) -> str:
    """只规范页面番号的字符和空白，不将不同序号补零成同一作品。"""
    text = unicodedata.normalize('NFKC', value or '')
    text = re.sub(r'\s+', ' ', text).strip()
    text = re.sub(r'\s*([-_])\s*', r'\1', text)
    match = CODE_PATTERN.match(text)
    if not match:
        return ""
    tail = text[match.end():].upper().replace("_", "-")
    if tail and not _CODE_SUFFIX.fullmatch(tail):
        return ""
    # 文件名里的 1RCT / 1NHDTA 供应商转换不能用于页面明示的番号。
    vendor = re.fullmatch(r"1(RCT|NHDTA)[-_ ]?(0\d{4})", match[1].upper())
    core = f"1{vendor[1]}-{vendor[2]}" if vendor else get_true_code(match[1])
    return core + tail if core else ""


def _page_codes(text: str) -> list[str]:
    text = unicodedata.normalize('NFKC', text or '')
    direct = normalize_code(text)
    # 文件名提取器会解释 DMM 的五位补零；页面身份不能套用该推断。
    return [direct] if direct else [normalize_code(m[1]) for m in CODE_PATTERN.finditer(text)]


def same_code(actual: str, expected: str) -> bool:
    from app.modules.scrape.merge import base_code
    left, right = normalize_code(actual), normalize_code(expected)
    return bool(left and right and (base_code(left) or left) == (base_code(right) or right))


def matches_cid(cid: str, expected: str) -> bool:
    """只有 CID 字段允许五位补零。保留真实数字厂牌，例外仅限明确的供应商。"""
    from app.modules.scrape.merge import base_code
    core = re.fullmatch(r"([0-9]{0,4}[A-Z][A-Z0-9]*)-(\d{2,5})", base_code(expected) or expected)
    if not core:
        return False
    vendor = {"ABW": "118", "RCT": "1", "NHDTA": "1"}.get(core[1], "")
    target = f"{core[1]}{core[2].zfill(5)}"
    return cid.upper() == vendor + target or bool(re.fullmatch(rf"(?:h_\d+)?{target}", cid, re.I))


def validate_page(html: str, final_url: str, expected: str) -> bool:
    """优先采用详情页编号/结构化编号，其次才是有编号的详情地址。"""
    expected = normalize_code(expected)
    if not html or not expected:
        return False
    url = unquote(final_url or '')
    cid = re.search(r'(?:[/?&]cid=|[?&]id=)([^/?&#]+)', url, re.I)
    cid_matches = bool(cid and matches_cid(cid[1], expected))
    if cid and not cid_matches and (
        cid[0].lower()[1:].startswith("cid=") or re.search(r'[a-z]\d{5}$', cid[1], re.I)
    ):
        return False
    parsed = urlparse(url)
    path = parsed.path
    url_codes = _page_codes(path)
    if not cid_matches and url_codes and not same_code(url_codes[0], expected):
        return False
    if expected.startswith("FC2-PPV-"):
        article = re.search(r"/(?:article|video)/(\d+)(?:/|$)", path)
        if article and not same_code(f"FC2-PPV-{article[1]}", expected):
            return False
    try:
        payload = json.loads(html)
    except (ValueError, TypeError):
        payload = None
    doc = PyQuery(html) if payload is None else None
    if doc is not None:
        structured = doc('script#__NEXT_DATA__').text()
        if structured:
            try:
                payload = json.loads(structured).get('props', {}).get('pageProps', {}).get('work')
            except (ValueError, AttributeError):
                pass
        # 主详情编号的证据优先于标题，不能用推荐区的番号“证明”当前页。
        for node in doc('.info p, .movie-panel-info .panel-block, table tr').items():
            text = node.text()
            if re.search(r'識別碼|识别码|品番|商品番号|識別番号', text):
                # 明确的主番号字段即使为空/损坏，也不能退回推荐列表或 URL。
                value = re.sub(r'^.*?(?:識別碼|识别码|品番|商品番号|識別番号)\s*[:：]?\s*', '', text, count=1)
                return same_code(value, expected) or (cid_matches and matches_cid(value, expected))
    if isinstance(payload, dict):
        data = payload.get('data', payload)
        if isinstance(data, dict):
            for field in ('code', 'number', 'work_id', 'external_id', 'serial_number', 'barcode'):
                if data.get(field):
                    return same_code(str(data[field]), expected)
        return False
    if doc is not None:
        for selector in ('h2.title strong:first-child', 'h3', 'h1', 'title'):
            text = doc(selector).eq(0).text()
            codes = _page_codes(text)
            if codes:
                return same_code(codes[0], expected)

    # FC2 官方文章及 DMM/MGS/加勒比直达地址具有稳定的作品 ID。
    if not parsed.scheme or re.search(r'/search|[?&](?:q|keyword|query)=', url, re.I):
        return False
    if expected.startswith('FC2-PPV-'):
        article = expected.removeprefix('FC2-PPV-')
        return bool(re.search(rf'/(?:article|video)/{re.escape(article)}(?:/|$|[?#])', url))
    if url_codes and same_code(url_codes[0], expected):
        return True
    # DMM 的 cid 带厂商前缀与补零；仅对明确 cid 参数比对，不接受任意 URL 子串。
    return cid_matches
