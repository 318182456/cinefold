"""番号订阅、搜索、下载。"""
from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends
from loguru import logger
from pydantic import BaseModel
from sqlalchemy import select

from app.api.endpoints import get_current_user
from app.database.models import Code, CodeStatus
from app.database.session import session_scope
from app.schemas.reponse import ResponseEntity
from app.schemas.torrent import Torrent
from app.utils import get_true_code
from app.modules.ladysite.ranks import RANKS, RankType

router = APIRouter(tags=["subscribe"])

# 列表页与榜单每页返回多少条。每条都带封面，太多会拖慢首屏
PAGE_SIZE = 15


class SubscribeRequest(BaseModel):
    code: str


class DownloadRequest(BaseModel):
    code: str
    download_url: str | None = None
    site: str | None = None
    torrent_id: int | str | None = None
    title: str | None = None
    # 已下载过/已入库时前端先弹确认，用户确认后带 force 再来一次
    force: bool = False
    downloader: Literal['', 'qbittorrent', 'transmission', 'thunder'] = ''


@router.get("/dashboard")
def dashboard(current_user: str = Depends(get_current_user)):
    from app import services
    return ResponseEntity.ok(services.dashboard_stats())


@router.get("/codes/list")
def list_code(
    status: int | None = None,
    page: int = 1,
    size: int = PAGE_SIZE,
    current_user: str = Depends(get_current_user),
):
    """番号列表，可按状态筛选。"""
    from sqlalchemy import func

    with session_scope() as session:
        query = select(Code)
        count_query = select(func.count()).select_from(Code)
        if status is not None:
            query = query.where(Code.status == status)
            count_query = count_query.where(Code.status == status)

        total = session.scalar(count_query) or 0
        rows = session.scalars(
            query.order_by(Code.update_time.desc())
            .offset(max(page - 1, 0) * size)
            .limit(size)
        ).all()

        return ResponseEntity.ok({
            "total": total,
            "page": page,
            "size": size,
            "items": [row.to_dict() for row in rows],
        })


@router.get("/search")
def search_codes(keyword: str, current_user: str = Depends(get_current_user)):
    """搜番号。本地库无结果时尝试远程站点。"""
    from app import services

    code = get_true_code(keyword)
    local = services.search_code(keyword)
    if local:
        return ResponseEntity.ok({"items": local, "source": "local"})

    try:
        from app.modules import ladysite
        remote = ladysite.search_code(code or keyword)

        # 资源站搜不到时未必老实报空 —— 有的返回相近番号，有的直接给搜索页
        # 第一条（搜 SONS-183 拿回 NASK-183 就是这么来的）。番号是精确标识，
        # 对不上就是没有，不能拿去糊弄用户，更不能落库污染本地情报。
        #
        # 只在请求方给出了合法番号时才校验：按标题、演员名之类的关键词搜索
        # 本就不该要求返回值等于关键词
        if code:
            matched = [
                item for item in remote
                if (get_true_code(item.get("code", "")) or "").upper() == code.upper()
            ]
            if len(matched) != len(remote):
                dropped = [item.get("code", "") for item in remote if item not in matched]
                logger.info(f"[{code}] 远程返回 {dropped} 与请求番号不符，已丢弃")
            remote = matched

        # 抓回来的情报存进库，下次同一个番号直接走本地
        services.cache_remote_codes(remote)
        return ResponseEntity.ok({"items": remote, "source": "remote"})
    except (ImportError, AttributeError):
        return ResponseEntity.ok({"items": [], "source": "local"})


@router.get("/torrents/upgrade-preview")
def preview_upgrade(code: str, current_user: str = Depends(get_current_user)):
    from app.services.ptupgrade import preview
    try:
        return ResponseEntity.ok(preview(code))
    except ValueError as exc:
        return ResponseEntity.fail(str(exc), code=400)


@router.get("/torrents")
def search_torrents(
    code: str, refresh: bool = False, current_user: str = Depends(get_current_user)
):
    """搜索番号对应的种子。refresh=true 跳过缓存强制重搜。

    不套过滤规则：那套条件是给自动选种用的（"该下哪个"），而人工检索
    问的是"站上有什么"。拿订阅口味把列表筛空，用户只会对着空页面猜
    是没资源还是配置太严 —— 挑哪个种子，让他自己看着列表决定。
    """
    from app import services
    torrents = services.search_torrents(
        get_true_code(code) or code, use_filter=False, refresh=refresh
    )
    return ResponseEntity.ok({"items": [t.to_dict() for t in torrents]})


@router.post("/codes/sub")
def sub(body: SubscribeRequest, current_user: str = Depends(get_current_user)):
    from app import services
    code = get_true_code(body.code) or body.code
    if not services.subscribe_code(code):
        return ResponseEntity.fail('未订阅：命中当前过滤规则，请检查订阅设置', code=409)
    with session_scope() as session:
        row = services.get_code_row(session, code)
        result = {'code': row.code if row else code, 'status': row.status if row else CodeStatus.SUBSCRIBED}
    return ResponseEntity.ok(result, message=f"已订阅 {code}")


@router.post("/codes/cancel")
def cancel(body: SubscribeRequest, current_user: str = Depends(get_current_user)):
    from app import services
    code = get_true_code(body.code) or body.code
    if not services.cancel_subscribe(code):
        return ResponseEntity.fail("番号不存在", code=404)
    return ResponseEntity.ok(message=f"已取消订阅 {code}")


class ResetRequest(BaseModel):
    code: str
    # 默认只预览。这个操作会删下载记录并重置状态，先让用户看清再落库
    dry_run: bool = True


@router.post("/codes/reset")
def reset_code(body: ResetRequest, current_user: str = Depends(get_current_user)):
    """把番号恢复到「可以重新下载」的状态。

    用于文件已经删干净、却一直报「已存在」下不下来的番号。三处残留任一
    存在都会拦住它：媒体库判定缓存、History 下载记录、卡住的 Code.status。
    这里一次清掉，具体见 services.reset_code_for_redownload。

    只清下载器里确实已经没有的 History 行；种子还在做种的照旧保留。
    """
    from app import services

    code = get_true_code(body.code) or body.code
    if not code:
        return ResponseEntity.fail("番号为空", code=400)

    result = services.reset_code_for_redownload(code, dry_run=body.dry_run)
    if result.get("error"):
        return ResponseEntity.fail(result["error"], code=400)

    if body.dry_run:
        return ResponseEntity.ok(result, message="预览：以下内容将被清理")

    if result.get("downloader_unavailable"):
        return ResponseEntity.ok(
            result,
            message=(
                f"{code} 已清缓存，但下载器连不上，"
                f"保留了 {len(result['history_kept'])} 条下载记录未动"
            ),
        )

    return ResponseEntity.ok(result, message=f"{code} 已可重新下载")


@router.post("/cache/media/clear")
def clear_media_cache(current_user: str = Depends(get_current_user)):
    """清空「番号是否已入库」的全部判定缓存。

    这个缓存曾经写进 Redis 时没设过期时间，存量 key 不会自己消失。
    整库判定都不准时用它一次清干净，代价只是下次查询要重新问一遍媒体库。
    """
    from app import services

    services.drop_media_exists_cache()
    return ResponseEntity.ok(message="已清空媒体库判定缓存")


class CodesRequest(BaseModel):
    codes: list[str] = []


@router.post("/codes/sub/batch")
def sub_batch(body: CodesRequest, current_user: str = Depends(get_current_user)):
    """按选中的番号批量订阅。"""
    from app import services

    codes = [get_true_code(c) or c for c in body.codes if c and c.strip()]
    if not codes:
        return ResponseEntity.fail("没有选中任何番号", code=400)

    result = services.subscribe_codes(codes)
    done = len(result["subscribed"])
    skipped = len(result["filtered"])
    message = f"已订阅 {done} 个"
    if skipped:
        message += f"，{skipped} 个被过滤规则拦下"
    return ResponseEntity.ok(result, message=message)


@router.post("/codes/cancel/batch")
def cancel_batch(body: CodesRequest, current_user: str = Depends(get_current_user)):
    """按选中的番号批量取消订阅。"""
    from app import services

    codes = [get_true_code(c) or c for c in body.codes if c and c.strip()]
    if not codes:
        return ResponseEntity.fail("没有选中任何番号", code=400)

    result = services.cancel_subscribe_codes(codes)
    done = len(result["cancelled"])
    missing = len(result["missing"])
    message = f"已取消订阅 {done} 个"
    if missing:
        message += f"，{missing} 个不在库中"
    return ResponseEntity.ok(result, message=message)


class BulkCancelRequest(BaseModel):
    # 只取消这个日期之前发行的
    before_date: str = ""
    # 或者：保留最近多少天的，更早的取消
    keep_recent_days: int = 0
    # 只取消 VR
    only_vr: bool = False
    # 默认只试算，要真的执行得显式传 False
    dry_run: bool = True


@router.post("/codes/cancel/bulk")
def bulk_cancel(
    body: BulkCancelRequest, current_user: str = Depends(get_current_user)
):
    """批量取消订阅。默认试算，返回命中数量与样本。"""
    from app import services

    if not (body.before_date or body.keep_recent_days or body.only_vr):
        return ResponseEntity.fail(
            "至少指定一个条件，避免误清空整个订阅列表", code=400
        )

    result = services.bulk_cancel_subscribe(
        before_date=body.before_date,
        only_vr=body.only_vr,
        keep_recent_days=body.keep_recent_days,
        dry_run=body.dry_run,
    )
    action = "试算" if result["dry_run"] else "已取消"
    return ResponseEntity.ok(result, message=f"{action} {result['matched']} 个订阅")


@router.post("/codes/download")
def manual_download(body: DownloadRequest, current_user: str = Depends(get_current_user)):
    """手动下载。指定 download_url 或 torrent_id 时直接推送该种子。

    force=True 跳过「已下载过/已入库/VR 过滤」三道闸门，供前端在弹确认
    框后重下用。
    """
    from app import services

    code = get_true_code(body.code) or body.code

    # 只看 download_url 会把 MTeam 这类站的手动选种整个丢掉 —— 它搜索结果里
    # 的 download_url 恒为空（下载链接要用 id 单独换 token），于是 torrent
    # 留成 None，download_torrent 回落到自动选种，用户点哪个都下同一个。
    # 有 id 就够定位种子，download_seed 会自己去换链接。
    torrent = None
    if body.download_url or body.torrent_id:
        torrent = Torrent(
            id=int(body.torrent_id) if str(body.torrent_id or "").isdigit() else 0,
            site=body.site or "manual",
            title=body.title or code,
            download_url=body.download_url or "",
            code=code,
        )

    options = {'downloader': body.downloader} if body.downloader else {}
    if not services.download_torrent(code, torrent, force=body.force, **options):
        return ResponseEntity.fail("下载失败，请查看日志", code=500)
    suffix = "（强制重新下载）" if body.force else ""
    return ResponseEntity.ok(message=f"已推送 {code} 到下载器{suffix}")


@router.get("/codes/download/precheck")
def download_precheck(code: str, current_user: str = Depends(get_current_user)):
    """手动下载前的拦截预检。

    三道闸门（VR 过滤、媒体库已存在、已下载过）在服务层是静默 return
    False，前端只看到「下载失败」。这里先把原因问出来，好让界面弹一句
    「已下载过，仍要下载吗」而不是把人拦在门外。
    """
    from app import services

    code = get_true_code(code) or code
    reason = services.get_download_block_reason(code)
    return ResponseEntity.ok(
        {"code": code, "blocked": bool(reason), "reason": reason}
    )


@router.post("/codes/download/all")
def download_subscribe(current_user: str = Depends(get_current_user)):
    """立即执行一轮订阅下载。"""
    from app.scheduler import push_job
    push_job("run_codes_task")
    return ResponseEntity.ok(message="订阅下载任务已触发")


@router.get("/codes/release_today")
def release_today(current_user: str = Depends(get_current_user)):
    """今日发行的番号。"""
    today = date.today().strftime("%Y-%m-%d")
    with session_scope() as session:
        rows = session.scalars(
            select(Code).where(Code.release_date == today).limit(100)
        ).all()
        return ResponseEntity.ok({"items": [row.to_dict() for row in rows]})


@router.get("/codes/recommend")
def recommend(
    limit: int = PAGE_SIZE,
    page: int = 1,
    current_user: str = Depends(get_current_user),
):
    """推荐：评分高且未订阅的番号。

    高分未订阅的番号可能有上千条，一次全给前端太多，按 page 翻页。
    榜单退化调用只关心前 limit 条，不传 page 时行为不变。
    """
    from sqlalchemy import func

    size = max(limit, 1)
    page = max(page, 1)
    # 评分相同时按番号定序，否则翻页会出现重复或漏项
    conditions = (Code.status == CodeStatus.NONE, Code.star.isnot(None))
    with session_scope() as session:
        total = session.scalar(
            select(func.count()).select_from(Code).where(*conditions)
        ) or 0
        rows = session.scalars(
            select(Code)
            .where(*conditions)
            .order_by(Code.star.desc(), Code.code)
            .offset((page - 1) * size)
            .limit(size)
        ).all()
        return ResponseEntity.ok({
            "items": [row.to_dict() for row in rows],
            "total": total,
            "page": page,
            "size": size,
        })


@router.get('/rank/options')
def rank_options(current_user: str = Depends(get_current_user)):
    return ResponseEntity.ok({'items':list(RANKS.values())})


@router.get("/rank")
def rank(
    rank_type: RankType | Literal[''] = "",
    limit: int = PAGE_SIZE,
    current_user: str = Depends(get_current_user),
):
    """先返回榜单快照，后台更新源站，不将本地高分影片冒充日榜。"""
    from app.services.rankpages import read
    return ResponseEntity.ok(read(rank_type or 'daily', limit=max(1, min(limit, 500))))


@router.post('/rank/refresh')
def refresh_rank(rank_type: RankType = 'daily', current_user: str = Depends(get_current_user)):
    from app.services.rankpages import read
    return ResponseEntity.ok(read(rank_type, force=True))


@router.post("/rank/subscribe")
def rank_subscribe(rank_type: RankType = 'daily', current_user: str = Depends(get_current_user)):
    from app.services.ranksubscriptions import start
    return ResponseEntity.ok(start(rank_type), message='榜单订阅任务已触发')


@router.get('/rank/subscribe/status')
def rank_subscribe_status(rank_type: RankType = 'daily', current_user: str = Depends(get_current_user)):
    from app.services.ranksubscriptions import current
    return ResponseEntity.ok(current(rank_type))


@router.get("/hot")
def hot(limit: int = PAGE_SIZE, current_user: str = Depends(get_current_user)):
    """热门。"""
    return recommend(limit=limit, current_user=current_user)


@router.get("/brands")
def brands(current_user: str = Depends(get_current_user)):
    """可抓取的厂牌列表，附带库中已出现过的发行商。"""
    from app.modules.ladysite.brands import BRAND_LABELS, BRANDS

    with session_scope() as session:
        rows = session.execute(
            select(Code.publisher)
            .where(Code.publisher.isnot(None), Code.publisher != "")
            .distinct()
            .limit(100)
        ).all()

    return ResponseEntity.ok({
        # 支持按日期抓新片/预定发布的厂牌
        "brands": [
            {"key": key, "label": BRAND_LABELS.get(key, key)} for key in BRANDS
        ],
        # 库里已有的发行商，仅用于展示
        "publishers": [row[0] for row in rows],
    })


@router.get("/brands/codes")
def brand_codes(
    brand: str,
    past_days: int = 7,
    future_days: int = 14,
    current_user: str = Depends(get_current_user),
):
    """某厂牌的最新发布与预定发布作品。"""
    from app import services
    from app.modules.ladysite.brands import BRANDS

    key = (brand or "").strip().lower()
    if key not in BRANDS:
        return ResponseEntity.fail(f"未知厂牌 {brand}", code=400)

    from app.modules.ladysite.brands import BrandUnreachable

    try:
        items = services.get_brand_items(
            key,
            past_days=max(0, min(past_days, 60)),
            future_days=max(0, min(future_days, 90)),
        )
    except BrandUnreachable as exc:
        # 空列表会被前端显示成"没有作品"，站点不通得说清楚
        return ResponseEntity.fail(str(exc), code=502)
    return ResponseEntity.ok({"items": items})


@router.post("/codes/translate")
def translate_rank_title(current_user: str = Depends(get_current_user)):
    from app.scheduler import push_job
    push_job("translate_titles")
    return ResponseEntity.ok(message="翻译任务已触发")


@router.post("/codes/translate/one")
def translate_one_title(body: SubscribeRequest, current_user: str = Depends(get_current_user)):
    """手动翻译单个番号的标题，无视已有译文强制重译。

    上面那个批量任务只翻 cn_title 为空的，译文落库后就再也不重来。机翻
    偶尔会把标题译得没法看，用户得有个办法当场要求重译一遍。
    """
    from app import services

    result = services.translate_code_title(body.code)
    if result.get("error"):
        return ResponseEntity.fail(result["error"], code=400)

    # 译文没变化时也照样返回成功：调用确实完成了，只是这次翻出来跟上次一样
    message = (
        f"已翻译 {result['code']}"
        if result.get("changed")
        else f"{result['code']} 的译文与原来一致"
    )
    return ResponseEntity.ok(result, message=message)
