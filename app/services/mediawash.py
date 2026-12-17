"""每次仅回收一个经过确认的较低优先级版本，保留源文件和做种。"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
from uuid import uuid4

from app.core.config import get_settings
from app.database.models import MediaLink
from app.database.session import session_scope
from app.services import mediaduplicate, medialink, mediatrash, scrapeexisting, washpolicy
from app.services.scrapemaintenance import activity, protects_delete
from app.services.subtitle import _has_sidecar


def _features(row):
    features = washpolicy.file_features(row.link_path, row.source_path)
    features['subtitle'] |= row.code.endswith(('-C', '-CH', '-UC', '-UCH'))
    features['uncensored'] |= row.code.endswith(('-U', '-UC', '-UCH')) or '-LTX' in row.code
    return features


def incoming(code, info, candidates, rows, policy):
    path = candidates[0]
    if len(candidates) != 1:
        return 'variant', path, '已有多个版本，保留并在媒体库试算'
    other = next(r for r in rows if r.link_path == str(path))
    if (washpolicy.canonical(other.code) != washpolicy.canonical(code)
            or washpolicy.canonical(code) in policy['protected']):
        return 'variant', path, '保护白名单或其他商品编号，保留两版'
    try:
        if medialink._require_callback_storage(path, other, allow_present=True) != 2:
            return 'variant', path, '原版本未能核验，保留两版'
    except ValueError:
        return 'variant', path, '原版本未能核验，保留两版'
    features = washpolicy.file_features(info.path)
    features['subtitle'] |= info.subbed
    features['uncensored'] |= info.uncensored or info.ltx
    features['part'] = info.part or features['part']
    action, reason = washpolicy.local_compare(code, features, _features(other), policy)
    if policy['simulate']:
        label = {'variant': '保留两版', 'replace': '推荐新版', 'keep': '推荐已有版'}[action]
        return 'variant', path, f'洗版试算 · {label} · {reason}'
    if action == 'replace':
        # 先生成独立版本。登记成功后再按存量执行路径重新核验旧版。
        return 'upgrade', path, reason
    return action, path, reason


def _plan(code):
    policy = washpolicy.get_policy()
    rows = mediaduplicate.rows_for(code)
    plan = dict(code=code, candidates=[], reason='', keep_path='', remove_path='', inherit=[],
                enabled=policy['enabled'], simulate=policy['simulate'], token='')
    if len(rows) < 2:
        return dict(plan, reason='没有已登记的同番号版本')
    if washpolicy.canonical(code) in policy['protected']:
        return dict(plan, reason='番号在保护白名单中')
    if any(washpolicy.canonical(r.code) != washpolicy.canonical(code) for r in rows):
        return dict(plan, reason='包含其他商品编号，保留人工核对')
    stamps = {}
    for row in rows:
        path = mediaduplicate._library_file(row.link_path)
        if medialink.checking_emby_delete(Path(row.source_path)):
            raise ValueError('影片正在复核删除状态')
        if medialink._require_callback_storage(path, row, allow_present=True) != 2:
            raise ValueError('播放硬链接不存在')
        if any(p != path and p.stem.casefold() == path.stem.casefold()
               and p.suffix.lower() in medialink.VIDEO_SUFFIXES for p in path.parent.iterdir()):
            raise ValueError('同目录有同名影片，无法判断附属文件归属')
        stamps[row.link_path] = [row.source_path, mediatrash.source_stamp(path)]
        plan['candidates'].append(dict(path=row.link_path, **_features(row)))
    # 不自动跨分集或跨剪辑比较。多版时一次仅处理一对，下一次重新试算。
    for i, old in enumerate(plan['candidates']):
        for new in plan['candidates'][i+1:]:
            decision, reason = washpolicy.local_compare(code, new, old, policy)
            plan['reason'] = reason
            if decision == 'variant':
                continue
            keep, remove = (new, old) if decision == 'replace' else (old, new)
            target, source = Path(keep['path']), Path(remove['path'])
            trash = mediatrash.move(str(source))
            plan.update(keep_path=str(target), remove_path=str(source), preview_id=trash['id'],
                        sidecars=trash['sidecars'])
            for src, dest in scrapeexisting._sidecars(source, target):
                if src.parent != source.parent or str(src) not in trash['sidecars']:
                    continue
                if dest.is_symlink():
                    raise ValueError(f'目标附属文件为符号链接 {dest}')
                if dest.exists():
                    if src.suffix.lower() not in ('.srt', '.ass', '.ssa', '.sub', '.idx', '.sup', '.vtt', '.smi'):
                        continue
                    if mediaduplicate._digest(src) == mediaduplicate._digest(dest):
                        continue
                    dest = dest.with_name(dest.stem + '.merged-' + mediaduplicate._digest(src)[:12] + dest.suffix)
                    if os.path.lexists(dest):
                        if not dest.is_symlink() and mediaduplicate._digest(dest) == mediaduplicate._digest(src):
                            continue
                        raise ValueError(f'字幕目标已占用 {dest}')
                plan['inherit'].append([str(src), str(dest)])
            plan['token'] = washpolicy.digest([policy, plan, stamps])
            return plan
    return plan


def _inherit(plan):
    names = {Path(a).name: Path(b).name for a, b in plan['inherit']}
    for raw, output in plan['inherit']:
        src, dest = Path(raw), Path(output)
        before = mediatrash.source_stamp(src)
        temporary = dest.with_name('.cinefold-inherit-' + uuid4().hex + '.tmp')
        try:
            data = None
            if src.suffix.lower() == '.nfo':
                from xml.etree.ElementTree import ParseError
                try:
                    data = scrapeexisting._renamed_xml(src, plan['code'], names)
                except (ParseError, LookupError) as exc:
                    raise ValueError('原版 NFO 格式异常，已停止回收') from exc
            with temporary.open('xb') as stream:
                if data:
                    stream.write(data)
                else:
                    with src.open('rb') as reader:
                        shutil.copyfileobj(reader, stream)
            if before != mediatrash.source_stamp(src):
                raise ValueError('继承期间附属文件变化，已停止回收')
            os.link(temporary, dest)
        finally:
            temporary.unlink(missing_ok=True)


def run(code, token=''):
    from app.services.scrape import _SCRAPE_LOCK
    with activity(), _SCRAPE_LOCK:
        plan = _plan(code)
        if not token:
            return plan
        if not plan['enabled'] or plan['simulate']:
            raise ValueError('请先启用洗版并关闭模拟试算')
        if token != plan['token']:
            raise ValueError('版本、策略或附属文件已变化，请重新试算')
        if not get_settings().medialink_delete_enabled or protects_delete(plan['remove_path']):
            raise ValueError('请检查联动删除开关和重建保护状态')
        _inherit(plan)
        with session_scope() as session:
            row = session.get(MediaLink, plan['keep_path'])
            if not row or medialink._require_callback_storage(Path(row.link_path), row, allow_present=True) != 2:
                raise ValueError('保留版本已变化，停止回收')
            if _has_sidecar(Path(row.link_path)):
                row.has_subtitle = True
        plan['trash'] = mediatrash.move(plan['remove_path'], False, expected_id=plan['preview_id'])
        return plan
