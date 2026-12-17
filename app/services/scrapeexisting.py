"""选中已登记的播放硬链接，按片独立维护，不触发整套刮削和后续任务。"""
from __future__ import annotations

import os
import re
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

from sqlalchemy import select

from app import services
from app.database.models import Code, MediaLink
from app.database.session import session_scope
from app.modules.scrape import images, local, nfo, watermark
from app.services import medialink, scrape, scrapeinventory, scrapemaintenance, scraperebuild
from app.services.storageidentity import filesystem_id
from app.utils import imagecache, mediafile

ACTIONS = frozenset({'reorganize', 'translate', 'nfo', 'watermark'})


def _registered(session, paths):
    rows = {}
    for row in session.scalars(select(MediaLink).where(MediaLink.source_path.in_(paths))):
        if row.source_path in rows:
            raise ValueError(f'源视频对应多个播放路径，无法确定维护对象: {row.source_path}')
        rows[row.source_path] = row
    for path in paths:
        if path not in rows or not rows[path].code:
            raise ValueError(f'源视频尚未登记播放路径: {path}')
    return rows


def group_entries(entries):
    """调用方校验下载目录。只认登记的影片与分集，不允许输入番号跨片操作。"""
    groups = defaultdict(list)
    paths = list(dict.fromkeys(str(entry['path']) for entry in entries))
    with session_scope() as session:
        rows = _registered(session, paths)
        for path in paths:
            row = rows[path]
            info = scrape.inspect_source(path)
            info.code = row.code
            info.part = mediafile.detect_part(Path(row.link_path).stem)[0] or info.part
            info.subbed |= row.code.endswith(('-C', '-CH', '-UC', '-UCH'))
            info.ltx |= row.code.endswith(('-LTX', '-LTX-C', '-LTX-CH'))
            info.uncensored |= info.ltx or row.code.endswith(('-U', '-UC', '-UCH'))
            groups[row.code].append(info)
    for items in groups.values():
        items.sort(key=lambda info: (info.part, str(info.path)))
    return groups


def _verify(row, code, roots):
    source = scraperebuild._safe_path(row.source_path)
    video = scraperebuild._safe_path(row.link_path)
    if row.code != code or not any(root in video.parents for root in roots):
        raise ValueError(f'登记番号已变化或播放文件超出媒体库: {video}')
    if medialink.checking_emby_delete(source):
        raise ValueError('Emby 正在复核删除状态，请稍后重试')
    stat = source.stat()
    if (not source.is_file() or not medialink.is_adoptable_video(video)
            or not video.samefile(source) or not scraperebuild._independent_hardlink(source, video)
            or row.inode and row.inode != stat.st_ino
            or row.size is not None and row.size != stat.st_size
            or row.filesystem_id and row.filesystem_id != filesystem_id(source)
            or not row.filesystem_id and row.device and row.device != stat.st_dev):
        raise ValueError(f'播放硬链接或源文件身份不符: {video}')
    if any(other != video and other.stem.casefold() == video.stem.casefold()
           and medialink.is_adoptable_video(other) for other in video.parent.iterdir()):
        raise ValueError(f'同目录有同名视频，无法确认附属文件归属: {video}')
    return video


def _sidecars(video, target):
    # 不移动目录公共封面、人物目录、别的版本或同名前缀影片的字幕。
    stem = re.escape(video.stem)
    own = re.compile(stem + r'(?:\.(?:nfo|xml|json)|(?:-(?:poster|fanart|thumb|banner|landscape|clearlogo))?'
                     r'\.(?:jpg|jpeg|png|webp|tbn)|(?:\.[^.]+)*\.(?:srt|ass|ssa|sub|idx|sup|vtt|smi))$', re.I)
    still = re.compile(stem + r'-\d+\.(?:jpg|jpeg|webp|png)$', re.I)
    for directory, pattern in ((video.parent, own), (video.parent / 'extrafanart', still)):
        if scraperebuild._unsafe_links(directory):
            raise ValueError(f'附属目录包含符号链接: {directory}')
        if directory.is_dir():
            for path in directory.iterdir():
                if pattern.fullmatch(path.name):
                    if scraperebuild._unsafe_links(path) or not path.is_file():
                        raise ValueError(f'附属文件异常: {path}')
                    yield path, target.parent / directory.relative_to(video.parent) / (target.stem + path.name[len(video.stem):])


def _xml(path, code):
    if path.stat().st_size > local.MAX_SIDECAR_BYTES:
        raise ValueError(f'NFO 过大: {path}')
    data = path.read_bytes()
    # 复用本地解析的实体声明与番号校验，保留自定义标签。
    detail = local._xml(data)
    if not detail or detail['code'] and not local._same_code(detail['code'], code):
        raise ValueError(f'NFO 格式或番号不匹配: {path}')
    return ET.fromstring(data, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))


def _renamed_xml(path, code, names):
    tree = _xml(path, code)
    changed = False
    for node in tree.iter():
        if node.tag in ('thumb', 'poster', 'fanart', 'banner') and node.text in names:
            node.text = names[node.text]
            changed = True
    return ET.tostring(tree, encoding='utf-8', xml_declaration=True) if changed else None


def _originals(meta, code, settings):
    relative = (meta.get('local_banner') or '').split(',')[0].strip()
    for path in (imagecache.resolve_relative(relative),
                 imagecache.find_cached(meta.get('banner'), code, 'banner'),
                 imagecache.find_cached(meta.get('poster'), code, 'poster')):
        if path and not scraperebuild._unsafe_links(path) and (data := scrape._preserved_image(path)):
            return images.build_image_set(data, portrait_side=meta.get('portrait_side') or '',
                crop=images.should_crop(code, meta, settings.scrape_poster_crop))
    raise ValueError('缺少可用的本地原图缓存，已保留播放目录图片以免叠加水印')


def _nfo(video, info, meta, total, translate):
    path = video.with_suffix('.nfo')
    if scraperebuild._unsafe_links(path):
        raise ValueError(f'NFO 路径包含符号链接: {path}')
    artwork = scraperebuild._artwork(video)
    data = scrape.build_nfo_data(info.code, meta, info, total_parts=total,
        poster_file=Path(artwork.get('_local_poster', '')).name,
        fanart_file=Path(artwork.get('_local_cover', '')).name)
    if translate and path.exists():
        tree = _xml(path, info.code)
        title = tree.find('title')
        if title is None:
            title = ET.SubElement(tree, 'title')
        title.text = data.display_title
        return ET.tostring(tree, encoding='utf-8', xml_declaration=True)
    nfo._guard_overwrite(path, data)
    return nfo.render(data)


def _remove_if_unchanged(path, stamp, result):
    try:
        if scraperebuild._unsafe_links(path) or scraperebuild._stamp(path) != stamp:
            raise ValueError('文件已变化')
        path.unlink()
    except (OSError, ValueError) as exc:
        result.warnings.append(f'保留待核对文件 {path}: {exc}')


def _restore(saved, path, result):
    if not path.exists():
        saved.replace(path)
    elif path.samefile(saved):
        saved.unlink()
    else:
        result.warnings.append(f'写入期间文件被替换，原件保留在 {saved}')


def _write(path, data, rollback, cleanup, result):
    if scraperebuild._unsafe_links(path) or path.exists() and not path.is_file():
        raise ValueError(f'文件路径不安全: {path}')
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    if path.exists():
        saved = path.with_name(f'.{uuid4().hex}.tmp')
        os.link(path, saved)
        rollback.callback(_restore, saved, path, result)
        cleanup.append(saved)
    if path.suffix.lower() == '.nfo':
        nfo.atomic_write(path, data)
    elif not images._write_atomic(path, data):
        raise OSError(f'写入失败: {path}')
    if mode is not None and path.suffix.lower() != '.nfo':
        stamp = scraperebuild._stamp(path)
        try:
            path.chmod(mode)
        except OSError:
            _remove_if_unchanged(path, stamp, result)
            raise
    rollback.callback(_remove_if_unchanged, path, scraperebuild._stamp(path), result)


def _move_plan(session, parts, meta, output, result):
    moves = {}
    destinations = set()
    stems = set()
    for info, row, video in parts:
        target = scrape._target_path(meta, info)
        if output not in scraperebuild._safe_path(target).parents:
            raise ValueError(f'新路径超出输出目录: {target}')
        if target.with_suffix('') in stems:
            raise ValueError(f'多个视频将使用同名附属文件: {target}')
        stems.add(target.with_suffix(''))
        result.links.append(target)
        if target == video:
            continue
        if session.get(MediaLink, str(target)) is not None:
            raise ValueError(f'播放路径已登记: {target}')
        if target.parent.is_dir() and any(other.stem.casefold() == target.stem.casefold()
                and medialink.is_adoptable_video(other) for other in target.parent.iterdir()):
            raise ValueError(f'新路径已有同名视频: {target}')
        sidecars = dict(_sidecars(video, target))
        names = {old.name: new.name for old, new in sidecars.items()}
        for old, new in [*sidecars.items(), (video, target)]:
            if old == new:
                continue
            if (old in moves or new in destinations
                    or scraperebuild._unsafe_links(new) or new.exists()):
                raise ValueError(f'目标冲突或路径不安全: {new}')
            data = (_renamed_xml(old, info.code, names)
                    if old.suffix.lower() == '.nfo' and video.stem != target.stem else None)
            moves[old] = (new, data)
            destinations.add(new)
    return moves


def _execute(session, parts, action, meta, output, settings, result, rollback, cleanup, dry_run, expected_token):
    if action == 'reorganize':
        moves = _move_plan(session, parts, meta, output, result)
        result.preview_token = scraperebuild._digest({
            'code': result.code, 'links': result.links,
            'sources': [(info.path, video, scraperebuild._stamp(video)) for info, _, video in parts],
            'moves': sorted((str(old), str(new), scraperebuild._stamp(old)) for old, (new, _) in moves.items()),
        })
        if expected_token is not None and expected_token != result.preview_token:
            raise ValueError('重整理路径或文件已变化，请重新试算')
        if dry_run:
            return
        for old, (new, data) in moves.items():
            new.parent.mkdir(parents=True, exist_ok=True)
            os.link(old, new)  # 跨卷或目标已存在时拒绝，绝不覆盖或挪走源视频。
            stamp = scraperebuild._stamp(new)
            if data is not None:
                try:
                    nfo.atomic_write(new, data)
                except (OSError, ValueError):
                    _remove_if_unchanged(new, stamp, result)
                    raise
                stamp = scraperebuild._stamp(new)
            rollback.callback(_remove_if_unchanged, new, stamp, result)
            cleanup.append(old)
        for (_, row, _), target in zip(parts, result.links):
            row.link_path = str(target)
        return

    originals = _originals(meta, result.code, settings) if action == 'watermark' else None
    for info, _, video in parts:
        result.links.append(video)
        if originals:
            marked = watermark.apply(originals, info, settings.scrape_watermark)
            if not dry_run:
                for kind, name in images.planned_names(video):
                    _write(video.parent / name, getattr(marked, kind), rollback, cleanup, result)
                result.images_written += 1
        else:
            data = _nfo(video, info, meta, len(parts), action == 'translate')
            ET.fromstring(data)
            if not dry_run:
                _write(video.with_suffix('.nfo'), data, rollback, cleanup, result)
                result.nfo_written += 1
    if action == 'translate' and not dry_run:
        row = session.get(Code, result.code)
        if not row or (row.title or '').strip() != meta['title']:
            raise ValueError('原始标题已变化，请重新翻译')
        row.cn_title = meta['cn_title']


@scrapemaintenance.guarded
@scrape._by_code
def run(code, items, action, *, dry_run=False, expected_token=None):
    result = scrape.ScrapeResult(code=code)
    try:
        if action not in ACTIONS or not items or any(info.code != code for info in items):
            raise ValueError('维护操作或影片分组无效')
        settings = scrape.get_settings()
        output = scraperebuild._safe_path(settings.medialink_scrape_dir or settings.medialink_library_path)
        roots = {output}
        if settings.medialink_library_path:
            roots.add(scraperebuild._safe_path(settings.medialink_library_path))
        paths = [str(info.path) for info in items]
        if len(set(paths)) != len(paths):
            raise ValueError('源视频重复')
        meta = scrape._read_meta(code)
        with session_scope() as session:
            rows = _registered(session, paths)
            videos = [_verify(rows[path], code, roots) for path in paths]
        if action == 'translate':
            if not meta.get('title'):
                raise ValueError('没有可供重新翻译的原始标题')
            if not dry_run:
                translated = (services.translate_title(meta['title']) or '').strip()
                if not translated:
                    raise ValueError('翻译未返回结果，请检查翻译服务，已保留原译文')
                meta['cn_title'] = translated
        elif action != 'watermark':
            for video in videos:
                path = video.with_suffix('.nfo')
                if not scraperebuild._unsafe_links(path):
                    detail = local.read(path, code)
                    if detail.get('cn_title') and (part := mediafile.detect_part(video.stem)[0]):
                        detail['cn_title'] = detail['cn_title'].removesuffix(f' CD{part}')
                    meta = {**detail, **meta}
            if not meta.get('title') and not meta.get('cn_title'):
                raise ValueError('数据库与本地 NFO 中都没有影片标题')
        # 网络翻译期间释放写锁。提交时再次核对登记，数据库提交后才清理旧路径。
        with scrape._SCRAPE_LOCK, ExitStack() as rollback:
            cleanup = []
            with session_scope() as session:
                rows = _registered(session, paths)
                parts = [(info, rows[path], _verify(rows[path], code, roots)) for info, path in zip(items, paths)]
                if videos != [video for _, _, video in parts]:
                    raise ValueError('播放路径已变化，请重新选择')
                _execute(session, parts, action, meta, output, settings, result, rollback, cleanup, dry_run, expected_token)
                stale = [(path, scraperebuild._stamp(path)) for path in cleanup]
            rollback.pop_all()
            for path, stamp in stale:
                _remove_if_unchanged(path, stamp, result)
    except Exception as exc:
        result.error = str(exc)
        result.links.clear()
        result.images_written = result.nfo_written = 0
        return result
    if not dry_run:
        try:
            if action == 'translate':
                services.patch_listing_cache(code, cn_title=meta['cn_title'])
            scrapeinventory.update_result(items, code)
        except Exception as exc:
            result.warnings.append(f'影片已维护，清单或列表缓存刷新失败: {exc}')
    return result
