"""同盘回收播放硬链接。先登记并撤销联动，再逐个文件无覆盖搬移。"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from loguru import logger
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.database.models import (DeletionRecord, MediaLink, PendingDelete, ScrapeSourceMembership,
                                 ScrapeSourceVideo, WatchDir)
from app.database.models.medialink import MediaTrash
from app.database.session import session_scope
from app.services import drop_media_exists_cache, medialink, scrapeinventory
from app.services.deletionhistory import new_record
from app.services.scrapemaintenance import activity, protects_delete
from app.services.storageidentity import filesystem_id

_ACTIVE = ('moving', 'trashed', 'restoring', 'purging')


def source_stamp(path: str | Path) -> list:
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path.absolute():
        raise ValueError(f'路径含链接或文件类型异常，已停止处理 {path}')
    return [filesystem_id(path) or str(info.st_dev), info.st_ino, info.st_size, info.st_mtime_ns]


def blocked_sources(paths):
    """只对有回收记录的源路径读取实盘身份；同路径新文件仍可正常入库。"""
    candidates = {scrapeinventory.key(path): str(path) for path in paths}
    if not candidates:
        return set()
    with session_scope() as session:
        keys = set(session.scalars(select(MediaTrash.source_key)))
        return {path for key, path in candidates.items() if key in keys and blocks_auto_import(path, session)}


def blocks_auto_import(source: str | Path, session=None) -> bool:
    if session is None:
        with session_scope() as db:
            return blocks_auto_import(source, db)
    stamps = session.scalars(select(MediaTrash.source_stamp).where(
        MediaTrash.source_key == scrapeinventory.key(source))).all()
    if not stamps:
        return False
    try:
        return source_stamp(source) in stamps
    except (ValueError, OSError):
        return True


def _mark_inventory(session, source, removed):
    video = session.get(ScrapeSourceVideo, scrapeinventory.key(source))
    if video:
        video.links = [p for p in video.links if p not in removed]
        video.artifact_status = 'incomplete' if video.links else 'trashed'
        video.indexed_at = datetime.now()


def after_delete(session, links, sources):
    """只移除确实已消失的清单项。删除未完成且保留源时，仅阻止原文件。"""
    missing = []
    for source in sources:
        try:
            Path(source).lstat()
        except FileNotFoundError:
            missing.append(scrapeinventory.key(source))
        except OSError:
            continue
    for start in range(0, len(missing), 400):
        keys = missing[start:start + 400]
        for model in (ScrapeSourceMembership, ScrapeSourceVideo):
            session.execute(delete(model).where(model.source_key.in_(keys)))
    for row in links:
        if not row.source_path:
            continue
        try:
            stamp = source_stamp(row.source_path)
            same_disk = (stamp[0] == row.filesystem_id if row.filesystem_id
                         else Path(row.source_path).stat().st_dev == row.device)
            if (not same_disk or stamp[1] != row.inode
                    or (row.size is not None and row.size != stamp[2]) or os.path.lexists(row.link_path)):
                continue
        except (OSError, ValueError):
            continue
        session.add(_entry(row, stamp, 'purged', {}))
        _mark_inventory(session, row.source_path, {link.link_path for link in links})


def _entry(row, stamp, status, manifest):
    return MediaTrash(id=uuid4().hex, source_key=scrapeinventory.key(row.source_path),
                      link_key=scrapeinventory.key(row.link_path), status=status,
                      manifest=manifest, source_stamp=stamp, created_at=datetime.utcnow())


def _folder(session, item):
    from app.services.watchdir import target_base
    root = medialink._library_root()
    link = Path(item.manifest['row']['link_path'])
    if root is None or root not in link.parents or link.resolve() != link or root == root.parent:
        raise ValueError('播放路径不在可确认的媒体库内')
    base = root.parent / '.cinefold-trash'
    folder = base / item.id
    if folder.resolve() != folder or root.stat().st_dev != base.parent.stat().st_dev:
        raise ValueError('回收站包含链接或与播放目录不同盘')
    for path in (base, folder):
        if os.path.lexists(path) and (not path.is_dir() or path.stat().st_dev != root.stat().st_dev):
            raise ValueError('回收站路径不可用或不在同盘')
    watched = [root, get_settings().medialink_scrape_dir, *scrapeinventory.configured()]
    for rule in session.scalars(select(WatchDir)):
        watched.extend([rule.source_dir, target_base(rule)])
    for raw in filter(None, watched):
        path = Path(raw).resolve()
        if path.is_relative_to(base) or base.is_relative_to(path):
            raise ValueError(f'回收站与监控或播放目录重叠 {path}')
    return folder


def _sidecars(link):
    # 附属目录可能混入未登记文件；只搬可明确归属的独立文件。
    others = [p for p in link.parent.iterdir() if p != link and p.suffix.lower() in medialink.VIDEO_SUFFIXES]
    candidates, _ = medialink._preview_cleanup([str(link)])
    shared = {path for other in others for path in medialink._sidecar_files(other)[0]}
    for raw in candidates:
        path = Path(raw)
        if path.is_dir():
            continue
        if path in shared:
            continue
        if path.stat().st_nlink == 1:
            yield path


def _public(item, dry_run=False):
    data = item.manifest
    return dict(id=item.id, code=data['row']['code'], link_path=data['row']['link_path'],
                source_path=data['row']['source_path'], trash_path=data['trash_path'],
                sidecars=[p for p in data['files'] if p != data['row']['link_path']],
                created_at=item.created_at.isoformat() + 'Z',
                status=item.status, dry_run=dry_run)


def list_items():
    with session_scope() as session:
        items = [_public(item) for item in session.scalars(select(MediaTrash).where(
            MediaTrash.status.in_(_ACTIVE)).order_by(MediaTrash.created_at.desc()))]
        return {'items': items, 'total': len(items)}


def _validate(path, stamp):
    if source_stamp(path) != stamp:
        raise ValueError(f'文件身份已变化，已停止处理 {path}')


def _transfer(src, dst, stamp):
    # os.rename 在 POSIX 会覆盖目标。link + unlink 中断时，恢复允许两端是同一个文件。
    _validate(src, stamp)
    if not os.path.lexists(dst):
        os.link(src, dst)
    _validate(dst, stamp)
    if not src.samefile(dst):
        raise ValueError(f'目标已存在 {dst}')
    _validate(src, stamp)
    src.unlink()


def move(link_path, dry_run=True, expected_id=None):
    from app.services.scrape import _SCRAPE_LOCK
    with activity(), _SCRAPE_LOCK:
        if not dry_run and (not get_settings().medialink_delete_enabled or protects_delete(link_path)):
            raise ValueError('删除未启用或媒体库处于重建保护中')
        with session_scope() as session:
            row = session.get(MediaLink, link_path)
            if not row or medialink.checking_emby_delete(Path(row.source_path)):
                raise ValueError('未找到准确关联，或该文件正在复核删除')
            link = Path(row.link_path)
            if not link.is_absolute() or link.suffix.lower() not in medialink.VIDEO_SUFFIXES:
                raise ValueError('请选择媒体库中已登记的播放文件')
            if medialink._require_callback_storage(link, row, allow_present=True) != 2:
                raise ValueError('播放硬链接已不存在')
            stamp = source_stamp(row.source_path)
            item = _entry(row, stamp, 'moving', {'row': row.to_dict()})
            if session.scalar(select(MediaTrash.id).where(
                    MediaTrash.link_key == item.link_key, MediaTrash.status.in_(_ACTIVE))):
                raise ValueError('该播放路径已有待处理的回收记录')
            files = {str(p): source_stamp(p) for p in [link, *_sidecars(link)]}
            _validate(link, stamp)
            # 预览与执行绑定同一批文件，新增、替换或移除附属文件必须重新预览。
            payload = json.dumps([str(link), row.code, row.source_path, files], sort_keys=True).encode()
            item.id = hashlib.sha256(payload).hexdigest()[:32]
            if expected_id is not None and expected_id != item.id:
                raise ValueError('回收范围已变化，请重新预览')
            folder = _folder(session, item)
            item.manifest.update(files=files, trash_path=str(folder / link.name))
            if dry_run:
                return _public(item, True)
            folder.mkdir(mode=0o700, parents=True)
            session.add(item)
            session.execute(delete(PendingDelete).where(PendingDelete.link_path == link_path))
            _mark_inventory(session, row.source_path, {link_path})
            audit = new_record(session, [row], action='trash', plan=_public(item))
            session.delete(row)
        drop_media_exists_cache(row.code)
        try:
            for raw, expected in files.items():
                _transfer(Path(raw), folder / Path(raw).name, expected)
        except (ValueError, OSError) as exc:
            with session_scope() as session:
                record = session.get(DeletionRecord, audit.id)
                record.status = 'partial'
                record.error = str(exc)
                record.finished_at = datetime.utcnow()
            raise ValueError(f'回收中断，请在回收站选择恢复。{exc}') from exc
        with session_scope() as session:
            item = session.get(MediaTrash, item.id)
            item.status = 'trashed'
            record = session.get(DeletionRecord, audit.id)
            record.status = 'completed'
            record.result = _public(item)
            record.finished_at = datetime.utcnow()
            return record.result


def finish(item_id: str, *, purge=False):
    from app.services.scrape import _SCRAPE_LOCK
    with activity(), _SCRAPE_LOCK:
        with session_scope() as session:
            item = session.get(MediaTrash, item_id)
            allowed = ('trashed', 'purging') if purge else ('moving', 'trashed', 'restoring')
            if not item or item.status not in allowed:
                raise ValueError('回收记录不存在或当前状态不允许此操作')
            data = _public(item)
            link = Path(data['link_path'])
            if protects_delete(str(link)) or (purge and not get_settings().medialink_delete_enabled):
                raise ValueError('删除未启用或媒体库处于重建保护中')
            folder = _folder(session, item)
            if folder / link.name != Path(data['trash_path']):
                raise ValueError('回收目录已变化，请检查媒体库配置')
            if not purge:
                if session.get(MediaLink, str(link)):
                    raise ValueError('原播放路径已有新登记，不能覆盖')
                _validate(data['source_path'], item.source_stamp)
            files = item.manifest['files']
            for raw, expected in files.items():
                target = Path(raw)
                saved = folder / target.name
                if os.path.lexists(saved):
                    _validate(saved, expected)
                elif item.status == 'trashed':
                    raise ValueError(f'回收文件缺失 {saved}')
                if not purge and (os.path.lexists(target) or not os.path.lexists(saved)):
                    if item.status == 'trashed':
                        raise ValueError(f'原路径已占用，不能覆盖 {target}')
                    _validate(target, expected)
            item.status = 'purging' if purge else 'restoring'
        if not purge:
            link.parent.mkdir(parents=True, exist_ok=True)
        for raw, expected in reversed(list(files.items())):
            target = Path(raw)
            saved = folder / target.name
            if purge:
                if os.path.lexists(saved):
                    _validate(saved, expected)
                    saved.unlink()
            elif os.path.lexists(saved):
                _transfer(saved, target, expected)
            else:
                _validate(target, expected)
        with session_scope() as session:
            item = session.get(MediaTrash, item_id)
            row_data = item.manifest['row'].copy()
            for name, value in row_data.items():
                if name.endswith('_time') and value:
                    row_data[name] = datetime.fromisoformat(value)
            row = MediaLink(**row_data)
            if purge:
                item.status = 'purged'
                item.manifest = {}
            else:
                _validate(row.source_path, item.source_stamp)
                _validate(link, item.source_stamp)
                session.add(row)
                session.delete(item)
                session.execute(delete(MediaTrash).where(
                    MediaTrash.status == 'purged', MediaTrash.source_key == item.source_key))
            data['status'] = 'purged' if purge else 'restored'
            new_record(session, [row], action='trash_purge' if purge else 'trash_restore',
                       status='completed', plan=data)
        try:
            folder.rmdir()
        except OSError:
            pass  # 不删除未知的额外文件。
        drop_media_exists_cache(row.code)
        if not purge:
            try:
                scrapeinventory.update_result([{'path': row.source_path}], row.code)
            except Exception as exc:
                logger.warning(f'播放文件已恢复，清单更新失败 {exc}')
                data['warning'] = '播放文件已恢复，请刷新下载源清单'
        return data
