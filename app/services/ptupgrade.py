"""订阅轮询中的 PT 洗版。保留原条目和种子，用新 hash 追踪升级。"""
from __future__ import annotations

import re
from pathlib import Path
from threading import Lock

from loguru import logger
from sqlalchemy import select

from app import services
from app.database.models import Code, CodeStatus, History, MediaLink, UpgradeDownload
from app.database.session import session_scope
from app.modules.scrape.merge import base_code
from app.services.medialink import is_adoptable_video
from app.utils import find_serial_numbers, get_true_code, mediafile

_RUNNING = Lock()


def _base(code):
    return base_code(code) or code


def _local(code):
    from app.services.washpolicy import file_features
    with session_scope() as session:
        rows = list(session.scalars(select(MediaLink).where(
            (MediaLink.code == code) | MediaLink.code.startswith(code + '-', autoescape=True))))
        rows = sorted((row for row in rows if _base(row.code) == code), key=lambda r: r.link_path)
        active = session.scalar(select(UpgradeDownload.hash).join(
            History, History.hash == UpgradeDownload.hash).where(
            UpgradeDownload.code == code, UpgradeDownload.completed_at.is_(None)))
        busy = session.scalar(select(Code.code).where(
            Code.status == CodeStatus.DOWNLOADING, Code.code.in_([code, *(r.code for r in rows)])))
        known = set(session.execute(select(UpgradeDownload.site, UpgradeDownload.torrent_id)
                                    .where(UpgradeDownload.code == code)).tuples())
    if active or busy:
        raise ValueError('该番号正在下载或升级，跳过重复提交')
    if not rows:
        raise ValueError('没有已登记的播放版本')
    features = []
    for row in rows:
        link, source = Path(row.link_path), Path(row.source_path or '')
        if (link.is_symlink() or not link.is_file() or source.is_symlink()
                or not source.is_file() or not link.samefile(source) or link == source):
            raise ValueError('现有版本的硬链接或源文件无法确认')
        item = file_features(link, source)
        if not item or not item.get('quality') or item.get('part'):
            raise ValueError('存量画质未知或含分集，需手动核对')
        features.append(item)
    return features, known


def _features(torrent, code):
    title = torrent.title or ''
    if {_base(c) for c in find_serial_numbers(title)} != {code}:
        return None
    info = mediafile.parse(title.replace('/', ' ') + '.mp4')
    if info.part or info.trailer or info.ignored:
        return None
    match = re.search(r'(?i)(?<!\d)(4320|2160|1080|720|480)p|(?<!\d)(4|8)k', title)
    quality = (int(match[1]) if match[1] else int(match[2])*540) if match else (2160 if torrent.uhd else 0)
    if not quality:
        return None
    return dict(quality=quality, subtitle=torrent.chinese or info.subbed,
                uncensored=torrent.uc or info.uncensored, part=0, duration=0, bitrate=0)


def _candidate(code, policy):
    from app.services.washpolicy import compare
    if code in policy['protected']:
        raise ValueError('该番号已受保护')
    if services.is_filtered_code(code):
        raise ValueError('该番号被下载规则过滤')
    local, known = _local(code)
    choices = []
    for torrent in services.search_torrents(code):
        if (torrent.site == services.BT_SITE_NAME or not torrent.site or not torrent.seeders
                or (torrent.site, str(torrent.id)) in known and torrent.id):
            continue
        features = _features(torrent, code)
        if not features:
            continue
        results = [compare(code, features, current, policy) for current in local]
        # 跨版本只在双收藏开启且确实缺该类时补入，不能用一份资源覆盖不同版本。
        same = [r for r in results if r[0] != 'variant']
        if same and all(r[0] == 'replace' for r in same):
            reason = same[0][1]
        elif not same and policy['dual'] and all(f['uncensored'] != features['uncensored'] for f in local):
            reason = '补齐双收藏中的缺失版本'
        else:
            continue
        choices.append((torrent, features, reason))
    if not choices:
        return local, None
    best = choices[0]
    for candidate in choices[1:]:
        if compare(code, candidate[1], best[1], policy)[0] == 'replace':
            best = candidate
    return local, best


def preview(raw):
    from app.services.washpolicy import get_policy
    policy = get_policy()
    code = _base(get_true_code(raw.strip()))
    if not code:
        raise ValueError('请填写有效番号')
    local, best = _candidate(code, policy)
    result = dict(code=code, existing=local, candidate=None, reason='暂无符合条件的更优 PT 资源')
    if best:
        torrent, features, reason = best
        result.update(candidate=dict(site=torrent.site, title=torrent.title, size_mb=torrent.size_mb,
                                     features=features), reason=reason)
    return result


def _push(code, torrent, policy, previous):
    from app.services.washpolicy import get_policy
    from torrentool.api import Torrent
    site = services.ptsite.get_site_by_name(torrent.site)
    client = services.downloadclient.get_download_client()
    if not site or not client or not getattr(client, 'download_path', ''):
        return False
    content = site.download_seed(torrent)
    if not content:
        return False
    seed = Torrent.from_string(content)
    key = seed.info_hash.lower()
    paths = [Path(name) for name, size in seed.files]
    if any(path.is_absolute() or '..' in path.parts for path in paths):
        return False
    videos = [p for p in paths if is_adoptable_video(p)]
    if len(videos) != 1 or _base(mediafile.parse(videos[0]).code) != code:
        logger.info(f'[{code}] 种子内视频不唯一或番号不符，跳过升级')
        return False
    if not re.fullmatch('[a-f0-9]{40}', key):
        return False
    with session_scope() as session:
        if session.get(History, key) or session.get(UpgradeDownload, key):
            return False
    if client.monitor_torrent([key], all_categories=True) or get_policy() != policy:
        return False
    if any(other.monitor_torrent([key], all_categories=True)
           for name in services.downloadclient.list_configured_clients()
           if (other := services.downloadclient.get_download_client(name)) and type(other) is not type(client)):
        return False
    if _local(code)[0] != previous:
        return False
    folder = client.download_path.rstrip('/') + '/cinefold-upgrades/' + key
    actual = client.add_torrent(content, code, save_path=folder)
    if not actual or actual.lower() != key:
        return False
    with session_scope() as session:
        session.add(UpgradeDownload(hash=key, code=code, site=torrent.site, torrent_id=str(torrent.id)))
        session.add(History(hash=key, code=code, site=torrent.site, save_path=folder))
    services.send_downloading_message(code, torrent)
    return True


def run():
    from app.services.washpolicy import get_policy
    policy = get_policy()
    if not policy['enabled'] or not policy['auto_download'] or services.get_settings().scrape_mode != 'builtin':
        return 0
    if not _RUNNING.acquire(blocking=False):
        return 0
    count = 0
    try:
        for code in policy['upgrade_codes']:
            try:
                if get_policy() != policy:
                    break
                previous, best = _candidate(code, policy)
                if best:
                    if policy['simulate']:
                        logger.info(f'[{code}] PT 升级试算：{best[2]}，没有下载')
                    elif _push(code, best[0], policy, previous):
                        count += 1
            except ValueError as exc:
                logger.info(f'[{code}] 跳过 PT 升级：{exc}')
            except Exception as exc:
                logger.warning(f'[{code}] PT 升级检查失败：{type(exc).__name__}')
        return count
    finally:
        _RUNNING.release()
