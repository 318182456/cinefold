"""演员资料维护。合并和 Emby 推送均按刚刚确认的快照执行。"""
import base64
import hashlib
import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
from PIL import Image, ImageOps
from sqlalchemy import select

from app.core.config import get_settings
from app.database.models import Actor, ActorProfile, Code, MediaLink
from app.database.session import session_scope
from app.modules.ladysite.transport import FetchBudget
from app.modules.scrape import nfo
from app.services import actorprofile
from app.utils import imagecache
from app.utils.actornames import names, normalize


def checked(value):
    name = normalize(value)
    if names(name) != [name]:
        raise ValueError('请填写单个有效演员姓名')
    return name


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def candidates(name):
    from app.modules import ladysite
    name = checked(name)
    from app.services import actorproviders
    sites = actorproviders.enabled(actorproviders.PHOTOS)
    sites.extend(s for s in ladysite._enabled_sites() if s in ladysite.ACTOR_SITES)
    budget = FetchBudget(time.perf_counter() + 18)

    def fetch(site):
        with budget.activate():
            if site in actorproviders.PHOTOS:
                return actorproviders.lookup(site, name).get('photo')
            return ladysite._fetch_actor_identity(site, name).get('photo')

    pool = ThreadPoolExecutor(max_workers=4)
    result = {}
    try:
        jobs = {pool.submit(fetch, site): site for site in sites}
        done, _ = wait(jobs, timeout=18)
        for task in jobs:
            if task in done and not task.exception():
                url = task.result()
                if url and url.startswith(('https://', 'http://')):
                    result.setdefault(url, []).append(jobs[task])
    finally:
        budget.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
    return [{'url': url, 'source': ' / '.join(sorted(sources))} for url, sources in result.items()]


def _jpeg(raw):
    try:
        with Image.open(io.BytesIO(raw), formats=('JPEG', 'PNG', 'WEBP')) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError('头像不能超过 1600 万像素')
            image.thumbnail((800, 1000))
            out = io.BytesIO()
            ImageOps.exif_transpose(image).convert('RGB').save(out, 'JPEG', quality=91)
            return out.getvalue()
    except (Image.DecompressionBombError, OSError, SyntaxError):
        raise ValueError('请使用有效的 JPG、PNG 或 WebP 头像') from None


def edit(name, *, aliases=None, image='', unlock=False):
    name = checked(name)
    photo = ''
    if image:
        try:
            raw = base64.b64decode(image, validate=True)
        except ValueError:
            raise ValueError('无法读取头像') from None
        if len(raw) > 5 * 1024 * 1024:
            raise ValueError('头像不能超过 5 MB')
        jpeg = _jpeg(raw)
        relative = 'actors/' + hashlib.sha256(jpeg).hexdigest() + '.jpg'
        path = imagecache.PIC_DIR / relative
        if not path.resolve().is_relative_to(imagecache.PIC_DIR.resolve()):
            raise ValueError('头像目录超出图片存储范围')
        imagecache.atomic_write(path, jpeg)
        photo = '/pics/' + relative
    with actorprofile._LOCK, session_scope() as session:
        actor = session.get(Actor, name) or Actor(name=name, subscribed=False)
        cached = session.get(ActorProfile, name) or ActorProfile(name=name, data={})
        data = dict(cached.data or {})
        if aliases is not None:
            values = names([checked(token) for token in aliases if normalize(token) != name])
            _unique(session, values, {name})
            data.update(aliases=values, aliases_locked=True)
            actor.name_2 = _joined(values)
        if photo:
            actor.photo = photo
            data.update(photo=photo, photo_locked=True)
        elif unlock:
            data['photo_locked'] = False
        cached.data = data
        session.add_all([actor, cached])
    return {'name': name, 'photo_locked': bool(data.get('photo_locked'))}


def _joined(values):
    result = ','.join(values)
    if len(result) > 255:
        raise ValueError('别名合计不得超过 255 个字符')
    return result


def _unique(session, aliases, exclude):
    keys = {v.casefold() for v in aliases}
    for row in session.scalars(select(Actor)):
        if row.name not in exclude and any(v.casefold() in keys for v in [row.name, *names(row.name_2)]):
            raise ValueError(f'别名与 {row.name} 冲突，请核对后使用合并')
    for row in session.scalars(select(ActorProfile)):
        if row.name not in exclude and any(v.casefold() in keys for v in [row.name, *names((row.data or {}).get('aliases'))]):
            raise ValueError(f'别名与 {row.name} 档案冲突，请先核对')


def _sidecars(session, codes, old, target):
    settings = get_settings()
    roots = [Path(x).resolve() for x in (settings.medialink_library_path, settings.medialink_scrape_dir) if x]
    changes = {}
    if not codes:
        return changes
    for link in session.scalars(select(MediaLink).where(MediaLink.code.in_(codes))):
        video = Path(link.link_path)
        path = video.with_suffix('.nfo')
        if not path.exists():
            continue
        if (path.is_symlink() or not video.is_file() or not path.is_file()
                or not any(path.resolve().is_relative_to(root) for root in roots)):
            raise ValueError(f'{link.code} 的 NFO 不在有效媒体目录，请先核对关联')
        raw = path.read_bytes()
        try:
            doc = ET.fromstring(raw, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
        except ET.ParseError:
            raise ValueError(f'{link.code} 的 NFO 无法解析') from None
        number = doc.findtext('num') or doc.findtext("uniqueid[@type='num']")
        if doc.tag != 'movie' or (number and number.strip().upper() != link.code.upper()):
            raise ValueError(f'{link.code} 的 NFO 身份不符')
        touched = False
        for node in doc.findall('actor/name'):
            if normalize(node.text) in old:
                node.text = target
                touched = True
        if touched:
            changes[path] = (raw, ET.tostring(doc, encoding='utf-8', xml_declaration=True))
    return changes


def merge(name, source, token=''):
    """只合并明确选定的一条记录。预览后若资料、文件或作品发生变化则重新预览。"""
    target, source = checked(name), checked(source)
    if source == target:
        raise ValueError('请选择另一条记录')
    done = {}
    with actorprofile._LOCK, nfo._WRITE_LOCK:
        try:
            with session_scope() as session:
                from app.services.actorphotos import current
                job = current()
                if (job.get('running') and {source, target}.intersection(job.get('names', []))) or any(
                    actorprofile.sync_state(key)['running'] for key in (source, target)
                ):
                    raise ValueError('相关演员正在更新，请等待完成后再合并')
                actor = session.get(Actor, target) or Actor(name=target, subscribed=False)
                other = session.get(Actor, source)
                profile = session.get(ActorProfile, target) or ActorProfile(name=target, data={})
                prior = session.get(ActorProfile, source)
                src = dict(prior.data or {}) if prior else {}
                dst = dict(profile.data or {})
                if src.get('emby_binding') and dst.get('emby_binding') and src['emby_binding'] != dst['emby_binding']:
                    raise ValueError('两条演员记录绑定了不同的 Emby 人员，请先核对')
                if src.get('emby_binding'):
                    dst['emby_binding'] = src['emby_binding']
                old = set(names([source, other.name_2 if other else '', src.get('aliases', [])])) - {target}
                aliases = names([actor.name_2, dst.get('aliases', []), *sorted(old)])
                aliases = [v for v in aliases if v != target]
                _unique(session, [target, *aliases], {source, target})
                combined = _joined(aliases)
                rows = [(row, names(row.casts)) for row in session.scalars(select(Code).where(Code.casts.is_not(None)))]
                affected = [(row, cast) for row, cast in rows if old.intersection(cast)]
                if not other and not prior and not affected:
                    raise ValueError('没有找到待合并演员')
                if actor.subscribed and other and other.subscribed and actor.limit_date != other.limit_date:
                    raise ValueError('两条订阅的追更日期不同，请先统一订阅设置')
                if dst.get('photo_locked') and src.get('photo_locked') and dst.get('photo') != src.get('photo'):
                    raise ValueError('双方头像均已锁定，请先解除其中一个')
                codes = sorted(row.code for row, _ in affected)
                files = _sidecars(session, codes, old, target)
                plan = dict(name=target, source=source, aliases=aliases, codes=codes, files=sorted(map(str, files)),
                            subscribed=bool(actor.subscribed or other and other.subscribed))
                fingerprint = digest([plan, src, dst, [(r.name, r.photo, r.limit_date, r.subscribed)
                                                     for r in (actor, other) if r],
                                      sorted((row.code, row.casts) for row, _ in affected),
                                      {str(p): hashlib.sha256(raw).hexdigest() for p, (raw, _) in files.items()}])
                if not token:
                    return dict(plan, token=fingerprint)
                if token != fingerprint:
                    raise ValueError('预览已过期，请重新核对')
                for row, cast in affected:
                    row.casts = ','.join(dict.fromkeys(target if item in old else item for item in cast))
                if other and other.subscribed:
                    actor.subscribed, actor.limit_date = True, other.limit_date
                actor.name_2 = combined
                for key in actorprofile._FIELDS:
                    if not dst.get(key) and src.get(key):
                        dst[key] = src[key]
                if src.get('photo_locked'):
                    dst.update(photo=src['photo'], photo_locked=True)
                actor.photo = dst.get('photo') or actor.photo or (other.photo if other else '')
                profile.data = dict(dst, aliases=aliases, aliases_locked=True)
                session.add_all([actor, profile])
                for row in (other, prior):
                    if row:
                        session.delete(row)
                session.flush()
                for path, (raw, updated) in files.items():
                    if path.read_bytes() != raw:
                        raise ValueError('NFO 已变化，请重新预览')
                    nfo.atomic_write(path, updated)
                    done[path] = (raw, updated)
            return plan
        except Exception:
            for path, (raw, updated) in done.items():
                if path.read_bytes() == updated:
                    nfo.atomic_write(path, raw)
            raise


def _photo_bytes(url):
    if not url:
        return b''
    path = imagecache.resolve_relative(url[6:]) if url.startswith('/pics/') else imagecache.find_cached(url)
    if path and path.stat().st_size <= 5 * 1024 * 1024:
        return _jpeg(path.read_bytes())
    return b''


def emby(name, token=''):
    """按本地演员与已确认别名查找唯一人员，保留完整条目及已有主图。"""
    from app.modules.mediaserver.emby import Emby
    server = Emby()
    if not server.url or not server.api_key:
        raise ValueError('请先配置 Emby 地址和 API 密钥')
    actor = actorprofile.profile(checked(name), size=1)['actor']
    expected = actor.get('emby_binding', {})
    renamed = False
    try:
        with httpx.Client(base_url=server.url + '/emby/', headers={'X-Emby-Token': server.api_key},
                          timeout=10, trust_env=False) as client:
            def read(path, **params):
                return client.get(path, params=params).raise_for_status().json()

            server_id = read('System/Info').get('Id')
            if not server_id or expected and expected.get('server') != server_id:
                raise ValueError('Emby 服务器身份缺失或与原绑定不一致')
            candidates = {}
            for label in names([actor['display_name'], actor['name'], actor['aliases']]):
                page = read('Persons', SearchTerm=label, Limit=50)
                entries = page.get('Items', [])
                if page.get('TotalRecordCount', len(entries)) > len(entries):
                    raise ValueError('Emby 同名候选过多，无法确认唯一身份')
                for row in entries:
                    if normalize(row.get('Name')).casefold() == label.casefold():
                        candidates[str(row.get('Id') or '')] = row
            if len(candidates) != 1:
                raise ValueError('Emby 没有精确匹配的演员' if not candidates else 'Emby 存在多位同名或别名演员，未修改')
            item_id, hit = next(iter(candidates.items()))
            binding = dict(server=server_id, person=item_id)
            if not re.fullmatch('[a-zA-Z0-9_-]+', item_id) or expected and binding != expected:
                raise ValueError('Emby 人员身份变化，未修改')
            user = get_settings().emby_user_id or server._any_user_id(client)
            if not user:
                raise ValueError('无法读取 Emby 用户')
            path = f'Users/{user}/Items/{item_id}'
            full = read(path)
            if (full.get('Type') != 'Person' or str(full.get('Id')) != item_id or full.get('Name') != hit.get('Name')
                    or full.get('ServerId') != server_id or hit.get('ServerId', server_id) != server_id):
                raise ValueError('Emby 详情与服务器、演员身份不一致')
            has_photo = bool((full.get('ImageTags') or {}).get('Primary') or (hit.get('ImageTags') or {}).get('Primary'))
            known = isinstance(full.get('ImageTags'), dict)
            photo = b'' if has_photo or not known else _photo_bytes(actor.get('photo'))
            plan = dict(server=server_id, person=item_id, before=full['Name'], after=actor['display_name'],
                        photo='保留已有头像' if has_photo else '头像状态未知，跳过' if not known else '补齐头像' if photo else '无可用本地头像')
            signature = digest([server.url, plan, hashlib.sha256(photo).hexdigest(), actor['name'], actor['aliases']])
            if not token:
                return dict(plan, token=signature)
            if token != signature or read('System/Info').get('Id') != server_id:
                raise ValueError('Emby 或本地资料已变化，请重新预览')
            if plan['before'] != plan['after']:
                full['Name'] = plan['after']
                client.post(f'Items/{item_id}', json=full).raise_for_status()
                renamed = True
            if photo:
                latest = read(path)
                if latest.get('ServerId') != server_id or str(latest.get('Id')) != item_id or latest.get('Type') != 'Person':
                    raise ValueError('人员身份变化，已停止头像同步，请重新预览')
                if isinstance(latest.get('ImageTags'), dict) and not latest['ImageTags'].get('Primary'):
                    client.post(f'Items/{item_id}/Images/Primary', content=base64.b64encode(photo),
                                headers={'Content-Type': 'image/jpeg'}).raise_for_status()
                else:
                    plan['photo'] = '保留已有头像'
            with actorprofile._LOCK, session_scope() as session:
                row = session.get(ActorProfile, actor['name']) or ActorProfile(name=actor['name'], data={})
                row.data = dict(row.data or {}, emby_binding=binding)
                session.add(row)
            return plan
    except (httpx.HTTPError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        raise ValueError('姓名已同步，头像同步失败，请重新预览' if renamed else 'Emby 请求失败，请检查连接和权限并重新预览') from None
