"""单个登记播放位置的字幕、海报编辑。候选和预览不改文件。"""
from __future__ import annotations

import base64
import re
from contextlib import ExitStack
from io import BytesIO

from PIL import Image, UnidentifiedImageError

from app.database.models import MediaLink
from app.database.session import session_scope
from app.modules import subtitle as sources
from app.modules.scrape import images, merge
from app.modules.subtitle.base import MAX_SUBTITLE_BYTES, decode_subtitle, looks_like_subtitle
from app.services import scrape, scrapeexisting, scrapemaintenance, scraperebuild, subtitle
from app.utils import mediafile

SUFFIXES = ('.srt', '.ass', '.ssa', '.vtt')
MAX_IMAGE_BYTES = 8 * 1024 * 1024


def _video(session, link_path, code):
    row = session.get(MediaLink, link_path)
    if not row or not code:
        raise ValueError('播放位置尚未登记或已变更，请刷新列表')
    settings = scrape.get_settings()
    roots = {scraperebuild._safe_path(root) for root in
             (settings.medialink_library_path, settings.medialink_scrape_dir) if root}
    return row, scrapeexisting._verify(row, code, roots)


def _part(video, row):
    return mediafile.detect_part(video.stem)[0] or mediafile.parse(row.source_path).part


def _target(video, kind, suffix):
    if kind == 'poster':
        return video.with_name(f'{video.stem}-poster.jpg')
    if kind != 'subtitle' or suffix not in SUFFIXES:
        raise ValueError('只支持 SRT、ASS、SSA、VTT 字幕')
    return video.with_name(f'{video.stem}{subtitle.LANG_SUFFIX}{suffix}')


def _stamp(path):
    if scraperebuild._unsafe_links(path) or path.exists() and not path.is_file():
        raise ValueError(f'附属文件路径不安全: {path.name}')
    return scraperebuild._stamp(path) if path.exists() else None


def _snapshot(video, row, kind):
    suffixes = SUFFIXES if kind == 'subtitle' else ('.jpg',)
    files = {suffix: _target(video, kind, suffix) for suffix in suffixes}
    stamps = {suffix: _stamp(path) for suffix, path in files.items()}
    revision = scraperebuild._digest([row.link_path, row.source_path, row.code, _stamp(video), kind, stamps])
    return dict(revision=revision, part=_part(video, row),
                names={suffix: path.name for suffix, path in files.items()},
                existing=[suffix for suffix in suffixes if stamps[suffix]])


def _image(data):
    try:
        with Image.open(BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as source:
            if source.width * source.height > 20_000_000:
                raise ValueError('图片超过 2000 万像素，请缩小后再试')
        encoded = images.jpeg_bytes(data)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('请使用有效的 JPEG、PNG 或 WebP 图片') from exc
    if not encoded or len(encoded) > MAX_IMAGE_BYTES:
        raise ValueError('图片损坏、过小或编码后超过 8 MB')
    return encoded


def _check_text(text, suffix):
    if (suffix not in SUFFIXES or len(text.encode('utf-8')) > MAX_SUBTITLE_BYTES or '\x00' in text
            or not looks_like_subtitle(text)):
        raise ValueError('字幕无效，请检查格式、编码和文件大小（最大 2 MB）')
    if suffix in ('.ass', '.ssa'):
        valid = re.search(r'(?im)^\s*Dialogue:\s*.+', text)
    else:
        valid = re.search(r'(?m)^\s*(?:\d{1,2}:)?\d\d:\d\d[.,]\d{2,3}\s*-->\s*(?:\d{1,2}:)?\d\d:\d\d[.,]\d{2,3}.*\n[^\r\n]+', text)
    if not valid:
        raise ValueError('未找到符合所选格式的字幕时间轴和正文')
    return text


@scrapemaintenance.guarded
def state(link_path, code, kind):
    with session_scope() as session:
        row, video = _video(session, link_path, code)
        result = _snapshot(video, row, kind)
        result['items'] = []
        for suffix in result['existing']:
            path = _target(video, kind, suffix)
            try:
                limit = MAX_IMAGE_BYTES if kind == 'poster' else MAX_SUBTITLE_BYTES
                if path.stat().st_size > limit:
                    raise ValueError('文件过大')
                data = path.read_bytes()
                if kind == 'poster':
                    result['poster'] = base64.b64encode(_image(data)).decode('ascii')
                else:
                    result['items'].append(dict(title=path.name, site='当前字幕', suffix=suffix,
                                                content=_check_text(decode_subtitle(data), suffix)))
            except (ValueError, OSError):
                result.setdefault('warnings', []).append(f'{path.name} 无法预览，未修改原文件')
        return result


def candidates(link_path, code):
    with session_scope() as session:
        row, video = _video(session, link_path, code)
        part = _part(video, row)
    items, failed, seen = [], [], set()
    for key in sources.SUBTITLE_SITES:
        if part and key != 'subtitlelocal':
            continue
        site = sources._build(key)
        if site is None:
            continue
        lookup = code if key == 'subtitlelocal' else merge.base_code(code) or code
        try:
            item = site.search(lookup, part=part) if part else site.search(lookup)
            if item and item.content not in seen:
                content = _check_text(item.content, item.suffix)
                items.append(dict(site=key, title=item.title or item.filename, suffix=item.suffix, content=content))
                seen.add(content)
        except Exception:
            failed.append(key)
    return dict(items=items, failed=failed, part=part)


@scrapemaintenance.guarded
def save(link_path, code, kind, revision, content, suffix='', overwrite=False):
    if kind == 'poster':
        if len(content) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
            raise ValueError('海报超过 8 MB')
        data = _image(base64.b64decode(content, validate=True))
        suffix = '.jpg'
    else:
        data = _check_text(content, suffix).encode('utf-8')
    result = scrape.ScrapeResult(code=code)
    cleanup = []
    with scrape._code_lock(code), scrape._SCRAPE_LOCK, ExitStack() as rollback:
        with session_scope() as session:
            row, video = _video(session, link_path, code)
            target = _target(video, kind, suffix)
            current = _snapshot(video, row, kind)
            if current['revision'] != revision:
                raise ValueError('预览后文件已变化，请重新读取并确认内容')
            if suffix in current['existing'] and not overwrite:
                raise ValueError(f'请确认替换已有文件 {target.name}')
            scrapeexisting._write(target, data, rollback, cleanup, result)
            if kind == 'subtitle':
                row.has_subtitle = True
            updated = _snapshot(video, row, kind)
        rollback.pop_all()
        for path in cleanup:
            try:
                path.unlink()
            except OSError:
                result.warnings.append(f'已保存，旧文件临时副本暂未清理: {path.name}')
    return dict(**updated, saved=target.name, warnings=result.warnings)
