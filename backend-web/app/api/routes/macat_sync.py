"""macat.vip 软件版本自动同步 API 路由。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from common.db.macat_sync_schema import ensure_macat_sync_tables
from common.db.session import async_session_maker
from common.models.card import Card
from common.models.card_item_relation import CardItemRelation
from common.models.macat_sync import MacatItemMapping, MacatSyncConfig
from common.models.notification_channel import NotificationChannel
from common.models.user import User
from common.models.xy_catalog_item import XYCatalogItem
from common.schemas.common import ApiResponse
from common.services.macat_client import extract_search_keywords, extract_version
from common.services.macat_listing_service import (
    DEFAULT_ARK_BASE_URL,
    DEFAULT_ARK_MODEL,
    generate_listing_kit,
    render_listing_posters,
    search_macat_candidates,
)
from common.services.macat_sync_service import (
    compute_next_random_run_at,
    detect_card_pan_type,
    get_or_create_config,
    list_sync_logs,
    run_sync_for_owner,
    sync_single_item,
    test_macat_login,
)

router = APIRouter(prefix="/macat-sync", tags=["Mac软件版本同步"])


class MacatSyncConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    macat_username: Optional[str] = None
    macat_password: Optional[str] = None
    schedule_start_hour: Optional[int] = Field(default=None, ge=0, le=23)
    schedule_end_hour: Optional[int] = Field(default=None, ge=1, le=24)
    notify_channel_id: Optional[int] = None
    clear_notify_channel: bool = False
    regenerate_next_run: bool = False
    ark_api_key: Optional[str] = None
    ark_model: Optional[str] = None
    ark_base_url: Optional[str] = None


class MacatLoginTestRequest(BaseModel):
    macat_username: str = ""
    macat_password: str = ""


class MacatItemMappingUpdate(BaseModel):
    enabled: Optional[bool] = None
    search_keyword: Optional[str] = None


class MacatRunRequest(BaseModel):
    dry_run: bool = False


class MacatSingleSyncRequest(BaseModel):
    dry_run: bool = False
    force_update: bool = False


def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else None


async def _list_user_channels(session: AsyncSession, owner_id: int) -> list[dict]:
    rows = (
        await session.execute(
            select(NotificationChannel)
            .where(
                NotificationChannel.owner_id == owner_id,
                NotificationChannel.enabled == True,  # noqa: E712
                NotificationChannel.is_deleted == False,  # noqa: E712
            )
            .order_by(NotificationChannel.id.asc())
        )
    ).scalars().all()
    return [
        {"id": c.id, "name": c.name, "channel_type": c.channel_type}
        for c in rows
    ]


def _serialize_config(cfg: MacatSyncConfig, channels: Optional[list[dict]] = None) -> dict:
    return {
        "enabled": bool(cfg.enabled),
        "macat_username": cfg.macat_username or "",
        "has_password": bool(cfg.macat_password),
        "has_cookie": bool(cfg.macat_cookie and "wordpress_logged_in_" in cfg.macat_cookie),
        "cookie_updated_at": _fmt_dt(cfg.cookie_updated_at),
        "schedule_start_hour": int(cfg.schedule_start_hour),
        "schedule_end_hour": int(cfg.schedule_end_hour),
        "notify_channel_id": cfg.notify_channel_id,
        "available_channels": channels if channels is not None else [],
        "has_ark_api_key": bool(cfg.ark_api_key),
        "ark_model": cfg.ark_model or DEFAULT_ARK_MODEL,
        "ark_base_url": cfg.ark_base_url or DEFAULT_ARK_BASE_URL,
        "next_run_at": _fmt_dt(cfg.next_run_at),
        "last_run_at": _fmt_dt(cfg.last_run_at),
        "last_run_status": cfg.last_run_status or "idle",
        "last_run_summary": cfg.last_run_summary or "",
    }


@router.get("/config", response_model=ApiResponse)
async def get_macat_sync_config(
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    cfg = await get_or_create_config(session, current_user.id)
    # 防止服务重启导致 last_run_status 永久停留在 running
    active = _running_tasks.get(current_user.id)
    if (
        cfg.last_run_status == "running"
        and (active is None or active.done())
        and cfg.last_run_at is not None
        and datetime.now() - cfg.last_run_at > timedelta(minutes=30)
    ):
        cfg.last_run_status = "failed"
        cfg.last_run_summary = "上次后台任务已中断，请重新执行"
        await session.commit()
    channels = await _list_user_channels(session, current_user.id)
    return ApiResponse(success=True, data=_serialize_config(cfg, channels))


@router.put("/config", response_model=ApiResponse)
async def update_macat_sync_config(
    payload: MacatSyncConfigUpdate,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    cfg = await get_or_create_config(session, current_user.id)

    window_changed = False
    if payload.macat_username is not None:
        if payload.macat_username.strip() != (cfg.macat_username or ""):
            cfg.macat_cookie = None
            cfg.cookie_updated_at = None
        cfg.macat_username = payload.macat_username.strip()
    if payload.macat_password is not None and payload.macat_password != "":
        cfg.macat_password = payload.macat_password
        cfg.macat_cookie = None
        cfg.cookie_updated_at = None
    if payload.schedule_start_hour is not None:
        if payload.schedule_start_hour != cfg.schedule_start_hour:
            window_changed = True
        cfg.schedule_start_hour = payload.schedule_start_hour
    if payload.schedule_end_hour is not None:
        if payload.schedule_end_hour != cfg.schedule_end_hour:
            window_changed = True
        cfg.schedule_end_hour = payload.schedule_end_hour
    if cfg.schedule_end_hour <= cfg.schedule_start_hour:
        raise HTTPException(status_code=400, detail="结束小时必须大于起始小时")
    if payload.clear_notify_channel:
        cfg.notify_channel_id = None
    elif payload.notify_channel_id is not None:
        cfg.notify_channel_id = payload.notify_channel_id if payload.notify_channel_id > 0 else None
    if payload.enabled is not None:
        cfg.enabled = payload.enabled
    if payload.ark_api_key is not None and payload.ark_api_key != "":
        cfg.ark_api_key = payload.ark_api_key.strip()
    if payload.ark_model is not None and payload.ark_model.strip():
        cfg.ark_model = payload.ark_model.strip()
    if payload.ark_base_url is not None and payload.ark_base_url.strip():
        cfg.ark_base_url = payload.ark_base_url.strip().rstrip("/")

    if cfg.enabled and (cfg.next_run_at is None or window_changed or payload.regenerate_next_run):
        cfg.next_run_at = compute_next_random_run_at(
            cfg.schedule_start_hour, cfg.schedule_end_hour
        )
    elif not cfg.enabled:
        cfg.next_run_at = None

    await session.commit()
    await session.refresh(cfg)
    channels = await _list_user_channels(session, current_user.id)
    return ApiResponse(success=True, message="配置已保存", data=_serialize_config(cfg, channels))


@router.post("/test-login", response_model=ApiResponse)
async def test_login(
    payload: MacatLoginTestRequest,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    res = await test_macat_login(
        session,
        current_user.id,
        username=payload.macat_username,
        password=payload.macat_password,
    )
    cfg = await get_or_create_config(session, current_user.id)
    channels = await _list_user_channels(session, current_user.id)
    return ApiResponse(
        success=bool(res.get("success")),
        message=res.get("message", ""),
        data=_serialize_config(cfg, channels),
    )


@router.get("/items", response_model=ApiResponse)
async def list_macat_items(
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    await ensure_macat_sync_tables(session)
    items = list(
        (
            await session.execute(
                select(XYCatalogItem)
                .where(XYCatalogItem.owner_id == current_user.id)
                .order_by(XYCatalogItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    mappings = {
        m.item_id: m
        for m in (
            await session.execute(
                select(MacatItemMapping).where(MacatItemMapping.owner_id == current_user.id)
            )
        )
        .scalars()
        .all()
    }
    # 查询每个商品关联的文本卡券
    card_rows = (
        await session.execute(
            select(CardItemRelation.item_id, Card.id, Card.name, Card.type, Card.text_content)
            .join(Card, Card.id == CardItemRelation.card_id)
            .where(
                CardItemRelation.is_deleted == False,  # noqa: E712
                Card.is_deleted == False,  # noqa: E712
                Card.user_id == current_user.id,
            )
        )
    ).all()
    item_cards: dict[str, list[dict]] = {}
    for r in card_rows:
        item_cards.setdefault(r.item_id, []).append(
            {
                "id": r.id,
                "name": r.name,
                "type": r.type,
                "pan_type": detect_card_pan_type(r.text_content or ""),
            }
        )

    result = []
    for item in items:
        title = (item.title or "").strip()
        cur_ver = extract_version(title)
        m = mappings.get(item.item_id)
        auto_kws = extract_search_keywords(title)
        cards = item_cards.get(item.item_id, [])
        result.append(
            {
                "item_id": item.item_id,
                "title": title,
                "price": item.price or "",
                "current_version": cur_ver,
                "auto_keyword": auto_kws[0] if auto_kws else "",
                "enabled": m.enabled if m is not None else bool(cur_ver),
                "search_keyword": m.search_keyword if m is not None else "",
                "macat_post_url": m.macat_post_url if m is not None else "",
                "macat_post_title": m.macat_post_title if m is not None else "",
                "last_detected_version": m.last_detected_version if m is not None else "",
                "last_download_url": m.last_download_url if m is not None else "",
                "last_download_pwd": m.last_download_pwd if m is not None else "",
                "last_synced_at": _fmt_dt(m.last_synced_at) if m is not None else None,
                "last_status": m.last_status if m is not None else ("pending" if cur_ver else "skipped"),
                "last_message": m.last_message if m is not None else "",
                "cards": cards,
            }
        )
    return ApiResponse(success=True, data=result)


@router.put("/items/{item_id}", response_model=ApiResponse)
async def update_macat_item_mapping(
    item_id: str,
    payload: MacatItemMappingUpdate,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    await ensure_macat_sync_tables(session)
    stmt = select(MacatItemMapping).where(
        MacatItemMapping.owner_id == current_user.id,
        MacatItemMapping.item_id == item_id,
    )
    mapping = (await session.execute(stmt)).scalar_one_or_none()
    if mapping is None:
        mapping = MacatItemMapping(owner_id=current_user.id, item_id=item_id)
        session.add(mapping)

    if payload.enabled is not None:
        mapping.enabled = payload.enabled
    if payload.search_keyword is not None:
        mapping.search_keyword = payload.search_keyword.strip()

    await session.commit()
    return ApiResponse(success=True, message="商品同步配置已保存")


_running_tasks: dict[int, asyncio.Task] = {}


@router.post("/run", response_model=ApiResponse)
async def run_macat_sync_now(
    payload: MacatRunRequest,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    existing = _running_tasks.get(current_user.id)
    if existing is not None and not existing.done():
        return ApiResponse(success=True, message="同步任务正在后台运行中，请稍候自动刷新结果")

    cfg = await get_or_create_config(session, current_user.id)
    cfg.last_run_at = datetime.now()
    cfg.last_run_status = "running"
    cfg.last_run_summary = "正在后台检测..." if payload.dry_run else "正在后台检测并同步..."
    await session.commit()

    owner_id = current_user.id
    dry_run = payload.dry_run

    async def _bg_job() -> None:
        try:
            async with async_session_maker() as bg_session:
                await run_sync_for_owner(
                    bg_session,
                    owner_id,
                    trigger_type="manual",
                    dry_run=dry_run,
                )
        except Exception as exc:
            logger.exception(f"[macat_sync] 后台同步任务异常 owner={owner_id}: {exc}")
            try:
                async with async_session_maker() as err_session:
                    err_cfg = await get_or_create_config(err_session, owner_id)
                    err_cfg.last_run_status = "failed"
                    err_cfg.last_run_summary = f"后台任务异常: {exc}"
                    await err_session.commit()
            except Exception:
                pass
        finally:
            _running_tasks.pop(owner_id, None)

    _running_tasks[owner_id] = asyncio.create_task(_bg_job())
    return ApiResponse(
        success=True,
        message="已开始后台检测，页面将自动刷新进度" if dry_run else "已开始后台同步，页面将自动刷新进度",
        data={"status": "running"},
    )


@router.post("/items/{item_id}/sync", response_model=ApiResponse)
async def sync_one_item(
    item_id: str,
    payload: MacatSingleSyncRequest,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    res = await sync_single_item(
        session,
        owner_id=current_user.id,
        item_id=item_id,
        trigger_type="single",
        dry_run=payload.dry_run,
        force_update=payload.force_update,
    )
    return ApiResponse(
        success=bool(res.get("success")),
        message=res.get("message", ""),
        data=res,
    )


@router.get("/logs", response_model=ApiResponse)
async def get_macat_sync_logs(
    limit: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    logs = await list_sync_logs(session, current_user.id, limit=limit)
    data = [
        {
            "id": log.id,
            "batch_id": log.batch_id,
            "trigger_type": log.trigger_type,
            "item_id": log.item_id,
            "item_title": log.item_title,
            "old_version": log.old_version,
            "new_version": log.new_version,
            "old_title": log.old_title,
            "new_title": log.new_title,
            "download_url": log.download_url,
            "download_pwd": log.download_pwd,
            "pan_type": log.pan_type,
            "card_updated": bool(log.card_updated),
            "xianyu_synced": bool(log.xianyu_synced),
            "status": log.status,
            "message": log.message or "",
            "created_at": _fmt_dt(log.created_at),
        }
        for log in logs
    ]
    return ApiResponse(success=True, data=data)


class MacatListingGenerateRequest(BaseModel):
    keyword: str = ""
    post_url: str = ""
    render_images: bool = True
    image_engine: Literal["local", "doubao"] = "local"


class MacatListingRerenderRequest(BaseModel):
    title: str = ""
    full_name: str = ""
    version: str = ""
    tagline: str = ""
    chip_text: str = "Intel/M芯片"
    min_macos: str = "12"
    max_macos: str = "27"
    size: str = ""
    language: str = "中文 / 英文"
    summary: str = ""
    features: list[dict[str, str]] = Field(default_factory=list)
    cover_image: str = ""
    screenshots: list[str] = Field(default_factory=list)
    image_engine: Literal["local", "doubao"] = "local"


@router.get("/listing/search", response_model=ApiResponse)
async def search_macat_listing_candidates(
    keyword: str = Query(..., min_length=1),
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    items = await search_macat_candidates(session, current_user.id, keyword)
    return ApiResponse(success=True, data=items)


@router.post("/listing/generate", response_model=ApiResponse)
async def generate_macat_listing(
    payload: MacatListingGenerateRequest,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    if not payload.keyword.strip() and not payload.post_url.strip():
        raise HTTPException(status_code=400, detail="请输入软件名称或文章链接")
    res = await generate_listing_kit(
        session,
        current_user.id,
        keyword=payload.keyword.strip(),
        post_url=payload.post_url.strip(),
        render_images=payload.render_images,
        image_engine=payload.image_engine,
    )
    return ApiResponse(
        success=bool(res.get("success")),
        message=res.get("message", ""),
        data=res.get("data"),
    )


@router.post("/listing/rerender", response_model=ApiResponse)
async def rerender_macat_listing_posters(
    payload: MacatListingRerenderRequest,
    current_user: User = Depends(deps.get_current_active_user),
    session: AsyncSession = Depends(deps.get_db_session),
) -> ApiResponse:
    cfg = await get_or_create_config(session, current_user.id)
    try:
        posters = await render_listing_posters(
            payload.model_dump(),
            engine=payload.image_engine,
            ark_api_key=cfg.ark_api_key or "",
            ark_model=cfg.ark_model or DEFAULT_ARK_MODEL,
            ark_base_url=cfg.ark_base_url or DEFAULT_ARK_BASE_URL,
        )
        return ApiResponse(success=True, message="已重新生成 2 张 16:9 横版商品图", data={"posters": posters})
    except Exception as exc:
        return ApiResponse(success=False, message=str(exc), data={"posters": []})
