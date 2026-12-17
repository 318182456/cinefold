"""演员订阅。"""
from __future__ import annotations
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.endpoints import get_current_user
from app.database.models import Actor
from app.database.session import session_scope
from app.schemas.reponse import ResponseEntity

router = APIRouter(tags=["actors"])


class ActorRequest(BaseModel):
    name: str
    limit_date: str | None = None


class ActorRefreshRequest(BaseModel):
    name: str
    max_pages: int = 3
    source: Literal['javdb','avbase'] = 'javdb'
    single: bool = False


class ActorPhotosRequest(BaseModel):
    names: list[str] = Field(min_length=1, max_length=24)
    force: bool = False
    profiles: bool = False


@router.post('/actors/photos')
def actor_photos(body: ActorPhotosRequest, current_user: str = Depends(get_current_user)):
    from app.services.actorphotos import start
    return ResponseEntity.ok(start(body.names, body.force, profiles=True) if body.profiles else start(body.names, body.force))


@router.get('/actors/photos/status')
def actor_photos_status(current_user: str = Depends(get_current_user)):
    from app.services.actorphotos import current
    return ResponseEntity.ok(current())


@router.get('/actors/profile')
def actor_profile(name: str, page: int = 1, size: int = 24, filter: str = 'all', current_user: str = Depends(get_current_user)):
    from app.services.actorprofile import profile
    try:
        return ResponseEntity.ok(profile(name, page=page, size=size, filter=filter))
    except ValueError as exc:
        return ResponseEntity.fail(str(exc), code=400)


@router.post('/actors/profile/refresh')
def refresh_actor_profile(body: ActorRefreshRequest, current_user: str = Depends(get_current_user)):
    from app.services.actorprofile import refresh
    try:
        options={'source':body.source,'single':body.single} if body.source!='javdb' or body.single else {}
        return ResponseEntity.ok(refresh(body.name, body.max_pages,**options))
    except ValueError as exc:
        return ResponseEntity.fail(str(exc), code=400)


@router.get('/actors/profile/sync')
def actor_profile_sync(name: str, current_user: str = Depends(get_current_user)):
    from app.services.actorprofile import sync_state
    return ResponseEntity.ok(sync_state(name))


@router.post('/actors/profile/subscribe')
def subscribe_actor_works(body: ActorRequest, current_user: str = Depends(get_current_user)):
    from app.services.actorprofile import subscribe_works
    try:
        return ResponseEntity.ok(subscribe_works(body.name))
    except ValueError as exc:
        return ResponseEntity.fail(str(exc), code=400)


@router.get("/actors")
def list_actors(
    keyword: str = "",
    page: int = 1,
    size: int = 15,
    subscribed: bool = True,
    missing_photo: bool = False,
    current_user: str = Depends(get_current_user),
):
    """演员列表。

    默认只列已订阅的。actor 表里还有爬虫库导入的资料缓存，那些不是订阅，
    列出来会让人以为自己订了上千个演员；subscribed=false 可查全表。
    """
    from app.services.actorprofile import directory
    return ResponseEntity.ok(directory(keyword=keyword, page=page, size=size, subscribed=subscribed, missing_photo=missing_photo))


@router.post("/actors/sub")
def subscribe(body: ActorRequest, current_user: str = Depends(get_current_user)):
    from app import services
    services.subscribe_actor(body.name, body.limit_date or "")
    return ResponseEntity.ok(message=f"已订阅演员 {body.name}")


@router.post("/actors/cancel")
def cancel(body: ActorRequest, current_user: str = Depends(get_current_user)):
    from app import services
    # 取消只翻标记不删行，所以失败等于「本来就没订阅」
    if not services.cancel_actor(body.name):
        return ResponseEntity.fail("该演员未在订阅中", code=404)
    return ResponseEntity.ok(message=f"已取消订阅 {body.name}")


@router.get("/actors/rank")
def rank(limit: int = 30, current_user: str = Depends(get_current_user)):
    """按作品数排序的演员榜。"""
    try:
        from app.modules import ladysite
        items = ladysite.get_actor_rank()
        if items:
            return ResponseEntity.ok({"items": items})
    except (ImportError, AttributeError):
        pass

    # 抓不到榜单时拿本地演员兜底。这里要的是「有哪些演员」，
    # 资料缓存同样算数，所以不按 subscribed 筛
    with session_scope() as session:
        rows = session.scalars(select(Actor).limit(limit)).all()
        return ResponseEntity.ok({"items": [row.to_dict() for row in rows]})


@router.get("/actors/codes")
def actor_codes(name: str, limit: int = 50, current_user: str = Depends(get_current_user)):
    """某演员的作品列表。"""
    from app.services.actorprofile import profile
    try:
        return ResponseEntity.ok({'items': profile(name, size=limit)['items']})
    except ValueError as exc:
        return ResponseEntity.fail(str(exc), code=400)


class ActorManageRequest(BaseModel):
    name: str = Field(max_length=128)
    action: Literal['photos', 'edit', 'merge', 'emby']
    aliases: list[str] | None = Field(default=None, max_length=40)
    image: str = Field(default='', max_length=7_000_000)
    unlock: bool = False
    source: str = Field(default='', max_length=128)
    token: str = Field(default='', max_length=64)


@router.post('/actors/manage')
def manage_actor(body: ActorManageRequest, current_user: str = Depends(get_current_user)):
    from app.services import actormanagement as service
    try:
        if body.action == 'photos':
            result = service.candidates(body.name)
        elif body.action == 'edit':
            result = service.edit(body.name, aliases=body.aliases, image=body.image, unlock=body.unlock)
        elif body.action == 'merge':
            result = service.merge(body.name, body.source, body.token)
        else:
            result = service.emby(body.name, body.token)
        return ResponseEntity.ok(result)
    except ValueError as exc:
        return ResponseEntity.fail(str(exc), code=400)
    except OSError:
        return ResponseEntity.fail('演员文件读写失败，请检查媒体目录和权限并重新预览', code=409)
