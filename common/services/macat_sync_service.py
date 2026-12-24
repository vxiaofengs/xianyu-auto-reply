"""macat.vip 软件版本抓取、卡券更新与消息提醒编排服务。"""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import uuid
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from loguru import logger
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from common.db.macat_sync_schema import ensure_macat_sync_tables
from common.models.card import Card
from common.models.card_item_relation import CardItemRelation
from common.models.macat_sync import MacatItemMapping, MacatSyncConfig, MacatSyncLog
from common.models.notification_channel import NotificationChannel
from common.models.xy_catalog_item import XYCatalogItem
from common.services.macat_client import (
    PAN_URL_REGEX,
    DownloadLink,
    MacatClient,
    MacatRelease,
    detect_pan_type,
    extract_search_keywords,
    extract_version,
    is_newer_version,
)
from common.services.notification_dispatcher import send_channel_message

# 闲鱼商品标题最大长度（字符）
XIANYU_TITLE_MAX_LEN = 30
DEFAULTS_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "macat_sync_defaults.json"


@lru_cache(maxsize=1)
def _load_default_config_file() -> dict[str, Any]:
    """加载仓库内置的脱敏默认配置（用于新电脑首次初始化）。"""
    try:
        if DEFAULTS_CONFIG_PATH.is_file():
            data = json.loads(DEFAULTS_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as exc:
        logger.warning(f"[macat_sync] 读取默认配置文件失败: {exc}")
    return {}

PAN_LABELS: dict[str, str] = {
    "lanzou": "蓝奏云",
    "baidu": "百度网盘",
    "quark": "夸克网盘",
    "aliyun": "阿里云盘",
    "123pan": "123云盘",
    "ctfile": "城通网盘",
    "189": "天翼云盘",
    "other": "网盘",
}


async def send_macat_update_notification(
    session: AsyncSession,
    owner_id: int,
    updates: list[dict[str, Any]],
    *,
    channel_id: Optional[int] = None,
) -> tuple[bool, str]:
    """通过用户已配置的消息通知渠道发送软件版本更新汇总提醒。"""
    if not updates:
        return False, "无更新项"

    stmt = select(NotificationChannel).where(
        NotificationChannel.owner_id == owner_id,
        NotificationChannel.enabled == True,  # noqa: E712
        NotificationChannel.is_deleted == False,  # noqa: E712
    )
    if channel_id:
        stmt = stmt.where(NotificationChannel.id == channel_id)
    channels = list((await session.execute(stmt.order_by(NotificationChannel.id.asc()))).scalars().all())
    if not channels:
        return False, "未找到已启用的消息通知渠道（请先在通知管理中配置）"

    lines = [
        "【Mac软件版本更新提醒】",
        f"共检测到 {len(updates)} 款软件有新版本，卡券网盘地址已自动更新：",
        "",
    ]
    for idx, u in enumerate(updates, start=1):
        pan_label = PAN_LABELS.get(str(u.get("pan_type") or ""), "网盘")
        card_state = f"已更新（{pan_label}）" if u.get("card_updated") else f"已是最新链接（{pan_label}）"
        lines.append(f"{idx}. {u.get('old_title') or u.get('item_id')}")
        lines.append(f"   版本：{u.get('old_version') or '未知'} -> {u.get('new_version')}")
        lines.append(f"   建议标题：{u.get('new_title')}")
        lines.append(f"   卡券：{card_state}")
    lines.append("")
    lines.append(f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    message = "\n".join(lines)

    sent_names: list[str] = []
    for ch in channels:
        ok = await send_channel_message(ch, message, owner_id=owner_id)
        if ok:
            sent_names.append(ch.name)

    if sent_names:
        return True, f"已通过 {', '.join(sent_names)} 发送提醒"
    return False, "通知渠道发送失败，请检查通知配置"


def compute_next_random_run_at(
    start_hour: int = 9,
    end_hour: int = 18,
    *,
    now: Optional[datetime] = None,
    force_tomorrow: bool = False,
) -> datetime:
    """计算下一次在 [start_hour, end_hour) 窗口内的随机执行时间（精确到秒）。"""
    now = now or datetime.now()
    sh = max(0, min(23, int(start_hour)))
    eh = max(sh + 1, min(24, int(end_hour)))

    def _random_in_day(day: datetime) -> datetime:
        day_start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        offset_start = sh * 3600
        offset_end = eh * 3600 - 1
        rand_sec = random.randint(offset_start, max(offset_start, offset_end))
        return day_start + timedelta(seconds=rand_sec)

    if not force_tomorrow:
        today_end = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=eh)
        # 如果今天窗口还没结束（至少剩 5 分钟），今天随机挑一个未来的时间
        if now + timedelta(minutes=5) < today_end:
            window_start = max(
                now + timedelta(minutes=2),
                now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=sh),
            )
            span = int((today_end - window_start).total_seconds())
            if span > 0:
                return window_start + timedelta(seconds=random.randint(0, span))

    return _random_in_day(now + timedelta(days=1))


def normalize_target_version(post_title: str, extracted_version: str, current_version: str) -> str:
    """根据原商品版本号段数，决定是否拼入 macat 标题括号里的 build 号。"""
    if not extracted_version:
        return ""
    cur_parts = re.findall(r"\d+", current_version or "")
    new_parts = re.findall(r"\d+", extracted_version)
    if len(cur_parts) == 4 and len(new_parts) == 3 and post_title:
        m = re.search(rf"{re.escape(extracted_version)}\s*[\(（](\d+)[\)）]", post_title)
        if m:
            return f"{extracted_version}.{m.group(1)}"
    return extracted_version


def replace_version_in_text(text: str, old_version: str, new_version: str) -> str:
    """精准替换文本中的旧版本号，保留原有的 v/V 前缀与前后文。"""
    if not text or not old_version or not new_version or old_version == new_version:
        return text
    pattern = re.compile(rf"(?<![0-9.]){re.escape(old_version)}(?![0-9.])")
    return pattern.sub(new_version, text)


def format_card_name(card_name: str, item_title: str, new_version: str) -> str:
    """统一将卡券名称格式化为「软件名 + 空格 + 最新版本号」。"""
    if not new_version:
        return card_name or item_title
    raw = (card_name or "").strip()
    if raw:
        # 去掉卡券名称中可能已有的旧版本号及其前面的 v/V（保留软件名本身）
        ver_m = re.search(r"[\s_-]*v?\d+(?:\.\d+){1,3}.*$", raw, re.I)
        base = raw[: ver_m.start()].strip() if ver_m and ver_m.start() >= 2 else raw
        base = re.sub(r"\s+for\s*mac$", "", base, flags=re.I).strip()
    else:
        base = ""
    if not base:
        kws = extract_search_keywords(item_title)
        base = kws[0] if kws else (item_title or "").strip()
    return f"{base} {new_version}".strip()[:255]


def select_download_link(
    downloads: list[DownloadLink],
    preferred_pan_type: str = "",
) -> Optional[DownloadLink]:
    """优先匹配原卡券所使用的网盘类型，找不到则回退首个可用网盘。"""
    if not downloads:
        return None
    if preferred_pan_type:
        for dl in downloads:
            if dl.pan_type == preferred_pan_type:
                return dl
    return downloads[0]


def format_download_link(dl: DownloadLink) -> str:
    """格式化网盘地址与提取码（百度网盘内联 ?pwd=，其他网盘附带 密码：xxx）。"""
    url = dl.url.strip()
    pwd = (dl.pwd or "").strip()
    if not pwd:
        return url
    if dl.pan_type == "baidu":
        if re.search(r"[?&]pwd=", url, re.I):
            return url
        sep = "&" if "?" in url else "?"
        return f"{url}{sep}pwd={pwd}"
    return f"{url}  密码：{pwd}"


def update_card_download_text(text_content: str, new_dl: DownloadLink) -> tuple[str, bool]:
    """仅更新卡券内容中的网盘下载地址与紧邻提取码/密码，保留其余全部文案与指引链接。"""
    if not text_content or not new_dl.url:
        return text_content, False

    m = PAN_URL_REGEX.search(text_content)
    if not m:
        return text_content, False

    start, end = m.start(), m.end()
    # 检查同一行或紧邻下一行是否跟着「密码：xxxx / 提取码：xxxx」
    tail = text_content[end:]
    pwd_tail_m = re.match(
        r"([ \t]*(?:\r?\n)?[ \t]*(?:密码|提取码|访问码)\s*[:：]?\s*[A-Za-z0-9]{3,16})",
        tail,
        re.I,
    )
    if pwd_tail_m:
        end += pwd_tail_m.end()

    formatted = format_download_link(new_dl)
    updated = text_content[:start] + formatted + text_content[end:]
    return updated, (updated != text_content)


def detect_card_pan_type(text_content: str) -> str:
    """从现有卡券内容中识别当前使用的网盘类型。"""
    if not text_content:
        return ""
    m = PAN_URL_REGEX.search(text_content)
    if not m:
        return ""
    return detect_pan_type(m.group(0))


async def get_or_create_config(session: AsyncSession, owner_id: int) -> MacatSyncConfig:
    """获取或创建指定用户的 macat.vip 同步配置（首次创建自动加载仓库默认配置）。"""
    await ensure_macat_sync_tables(session)
    stmt = select(MacatSyncConfig).where(MacatSyncConfig.owner_id == owner_id)
    cfg = (await session.execute(stmt)).scalar_one_or_none()
    if cfg is None:
        defaults = _load_default_config_file()
        enabled = bool(defaults.get("enabled", False))
        start_hour = max(0, min(23, int(defaults.get("schedule_start_hour", 9))))
        end_hour = max(start_hour + 1, min(24, int(defaults.get("schedule_end_hour", 18))))
        notify_channel_id = defaults.get("notify_channel_id")
        cfg = MacatSyncConfig(
            owner_id=owner_id,
            enabled=enabled,
            macat_username=(os.getenv("MACAT_USERNAME") or "").strip(),
            macat_password=os.getenv("MACAT_PASSWORD") or "",
            schedule_start_hour=start_hour,
            schedule_end_hour=end_hour,
            sync_description_version=True,
            notify_channel_id=int(notify_channel_id) if notify_channel_id else None,
            next_run_at=compute_next_random_run_at(start_hour, end_hour) if enabled else None,
            last_run_status="idle",
        )
        session.add(cfg)
        await session.commit()
        await session.refresh(cfg)
    return cfg


async def _find_item_cards(session: AsyncSession, owner_id: int, item_id: str) -> list[Card]:
    """查询商品关联的所有未删除文本卡券。"""
    stmt = (
        select(Card)
        .join(CardItemRelation, CardItemRelation.card_id == Card.id)
        .where(
            CardItemRelation.item_id == item_id,
            CardItemRelation.is_deleted == False,  # noqa: E712
            Card.is_deleted == False,  # noqa: E712
            Card.user_id == owner_id,
        )
        .order_by(Card.id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def _get_or_create_mapping(
    session: AsyncSession, owner_id: int, item_id: str, item_title: str
) -> MacatItemMapping:
    stmt = select(MacatItemMapping).where(
        MacatItemMapping.owner_id == owner_id,
        MacatItemMapping.item_id == item_id,
    )
    mapping = (await session.execute(stmt)).scalar_one_or_none()
    if mapping is None:
        items_defaults = _load_default_config_file().get("items") or {}
        preset = items_defaults.get(item_id) if isinstance(items_defaults, dict) else None
        has_ver = bool(extract_version(item_title))
        enabled = bool(preset["enabled"]) if isinstance(preset, dict) and "enabled" in preset else has_ver
        keyword = str(preset.get("search_keyword") or "").strip() if isinstance(preset, dict) else ""
        post_url = str(preset.get("macat_post_url") or "").strip() if isinstance(preset, dict) else ""
        mapping = MacatItemMapping(
            owner_id=owner_id,
            item_id=item_id,
            enabled=enabled,
            search_keyword=keyword,
            macat_post_url=post_url,
            last_status="pending" if enabled else "skipped",
            last_message="" if enabled else "标题未包含版本号，默认不参与自动同步",
        )
        session.add(mapping)
        await session.flush()
    return mapping


async def test_macat_login(session: AsyncSession, owner_id: int, username: str = "", password: str = "") -> dict[str, Any]:
    """测试 macat.vip 登录并持久化最新 Cookie。"""
    cfg = await get_or_create_config(session, owner_id)
    use_user = (username or cfg.macat_username or "").strip()
    use_pass = password if password else (cfg.macat_password or "")
    if not use_user or not use_pass:
        return {"success": False, "message": "请先填写 macat.vip 登录账号和密码"}

    async with MacatClient(username=use_user, password=use_pass) as client:
        ok, msg = await client.login()
        if ok:
            cfg.macat_username = use_user
            cfg.macat_password = use_pass
            cfg.macat_cookie = client.cookie_string
            cfg.cookie_updated_at = datetime.now()
            await session.commit()
            return {"success": True, "message": f"登录成功（{msg}），已缓存登录态"}
        return {"success": False, "message": msg or "登录失败，请检查账号密码"}


async def sync_single_item(
    session: AsyncSession,
    *,
    owner_id: int,
    item_id: str,
    trigger_type: str = "single",
    dry_run: bool = False,
    force_update: bool = False,
    send_notify: bool = True,
    batch_id: Optional[str] = None,
    client: Optional[MacatClient] = None,
) -> dict[str, Any]:
    """检测并同步单个闲鱼商品的版本号与卡券下载地址。"""
    await ensure_macat_sync_tables(session)
    cfg = await get_or_create_config(session, owner_id)
    batch_id = batch_id or uuid.uuid4().hex[:16]

    item_stmt = select(XYCatalogItem).where(
        XYCatalogItem.owner_id == owner_id, XYCatalogItem.item_id == item_id
    )
    item = (await session.execute(item_stmt)).scalar_one_or_none()
    if not item:
        return {"success": False, "status": "failed", "message": f"未找到商品 {item_id}"}

    item_title = (item.title or "").strip()
    current_version = extract_version(item_title)
    mapping = await _get_or_create_mapping(session, owner_id, item_id, item_title)

    own_client = client is None
    if own_client:
        client = MacatClient(
            username=cfg.macat_username,
            password=cfg.macat_password,
            cookie=cfg.macat_cookie or "",
        )

    log_entry = MacatSyncLog(
        owner_id=owner_id,
        batch_id=batch_id,
        trigger_type=trigger_type,
        item_id=item_id,
        item_title=item_title,
        old_version=current_version,
        old_title=item_title,
        new_title=item_title,
        status="failed",
    )

    try:
        # 1. 搜索或使用指定文章链接
        keywords = (
            [mapping.search_keyword.strip()]
            if mapping.search_keyword.strip()
            else extract_search_keywords(item_title)
        )
        if not keywords and not mapping.macat_post_url:
            msg = "无法从商品标题提取软件名称，请在列表中设置自定义搜索关键词"
            mapping.last_status = "skipped"
            mapping.last_message = msg
            log_entry.status = "skipped"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {"success": False, "status": "skipped", "message": msg}

        hit = await client.search_latest_post(keywords)
        if hit is None:
            msg = f"在 macat.vip 未搜索到匹配软件（关键词: {', '.join(keywords)}）"
            mapping.last_status = "failed"
            mapping.last_message = msg
            log_entry.status = "failed"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {"success": False, "status": "failed", "message": msg}

        _, post_url, hit_title = hit
        hit_version = normalize_target_version(hit_title, extract_version(hit_title), current_version)
        # 快速路径：搜索结果标题已表明无新版本时，无需请求详情页和追踪 302 网盘跳转
        if hit_version and not is_newer_version(hit_version, current_version) and not force_update:
            mapping.macat_post_url = post_url
            mapping.macat_post_title = hit_title[:500]
            mapping.last_detected_version = hit_version
            msg = f"已是最新版本（当前 {current_version or '未知'}，macat 最新 {hit_version}）"
            mapping.last_status = "up_to_date"
            mapping.last_message = msg
            log_entry.new_version = hit_version
            log_entry.status = "up_to_date"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {
                "success": True,
                "status": "up_to_date",
                "message": msg,
                "current_version": current_version,
                "latest_version": hit_version,
                "post_url": post_url,
                "post_title": hit_title,
            }

        # 仅在需要抓取下载链接或干跑核验时确保登录
        if cfg.macat_username and cfg.macat_password:
            await client.ensure_logged_in()

        release: MacatRelease = await client.fetch_release(post_url, auto_relogin=True)
        if client.cookie_refreshed:
            cfg.macat_cookie = client.cookie_string
            cfg.cookie_updated_at = datetime.now()

        latest_version = normalize_target_version(release.post_title, release.version, current_version)
        mapping.macat_post_url = release.post_url
        mapping.macat_post_title = release.post_title[:500]
        mapping.last_detected_version = latest_version
        log_entry.new_version = latest_version

        cards = await _find_item_cards(session, owner_id, item_id)
        text_cards = [c for c in cards if (c.type or "").lower() == "text" and c.text_content]
        preferred_pan = detect_card_pan_type(text_cards[0].text_content) if text_cards else ""
        chosen_dl = select_download_link(release.downloads, preferred_pan)

        if chosen_dl:
            mapping.last_download_url = chosen_dl.url[:1000]
            mapping.last_download_pwd = chosen_dl.pwd[:64]
            log_entry.download_url = chosen_dl.url[:1000]
            log_entry.download_pwd = chosen_dl.pwd[:64]
            log_entry.pan_type = chosen_dl.pan_type

        if not latest_version:
            msg = f"已匹配文章「{release.post_title}」，但未能提取版本号"
            mapping.last_status = "failed"
            mapping.last_message = msg
            log_entry.status = "failed"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {"success": False, "status": "failed", "message": msg}

        has_new_version = is_newer_version(latest_version, current_version)
        if not has_new_version and not force_update:
            msg = f"已是最新版本（当前 {current_version or '未知'}，macat 最新 {latest_version}）"
            mapping.last_status = "up_to_date"
            mapping.last_message = msg
            log_entry.status = "up_to_date"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {
                "success": True,
                "status": "up_to_date",
                "message": msg,
                "current_version": current_version,
                "latest_version": latest_version,
                "post_url": release.post_url,
                "post_title": release.post_title,
                "download_url": chosen_dl.url if chosen_dl else "",
                "download_pwd": chosen_dl.pwd if chosen_dl else "",
            }

        if dry_run:
            dl_info = format_download_link(chosen_dl) if chosen_dl else ("需登录 macat.vip 获取" if release.needs_login else "未解析到网盘链接")
            msg = f"[试检] 发现新版本 {current_version or '无'} -> {latest_version}；下载地址：{dl_info}"
            mapping.last_status = "pending"
            mapping.last_message = msg
            await session.commit()
            return {
                "success": True,
                "status": "dry_run",
                "message": msg,
                "current_version": current_version,
                "latest_version": latest_version,
                "post_url": release.post_url,
                "post_title": release.post_title,
                "download_url": chosen_dl.url if chosen_dl else "",
                "download_pwd": chosen_dl.pwd if chosen_dl else "",
                "needs_login": release.needs_login,
            }

        # 正式更新：若有关联卡券但未拿到下载地址，中止更新避免标题与卡券版本不一致
        if text_cards and not chosen_dl:
            reason = "macat.vip 未登录或账号无下载权限，无法获取网盘地址" if release.needs_login else "未能从文章中解析到网盘下载地址"
            msg = f"发现新版本 {latest_version}，但{reason}，已跳过更新"
            mapping.last_status = "failed"
            mapping.last_message = msg
            log_entry.status = "failed"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {"success": False, "status": "failed", "message": msg}

        # 2. 更新关联卡券下载地址，并统一将卡券名称更新为「软件名 版本号」
        card_updated = False
        if chosen_dl and text_cards:
            for card in text_cards:
                new_text, changed = update_card_download_text(card.text_content or "", chosen_dl)
                if changed:
                    card.text_content = new_text
                    card_updated = True
                new_card_name = format_card_name(card.name or "", item_title, latest_version)
                if new_card_name and new_card_name != (card.name or ""):
                    card.name = new_card_name
                    card_updated = True

        # 计算建议修改的新标题（不调用闲鱼网页编辑，改为通过消息渠道通知用户）
        new_title = (
            replace_version_in_text(item_title, current_version, latest_version)
            if current_version
            else f"{item_title} {latest_version}".strip()
        )
        if len(new_title) > XIANYU_TITLE_MAX_LEN:
            new_title = new_title[:XIANYU_TITLE_MAX_LEN]
        log_entry.new_title = new_title
        log_entry.card_updated = card_updated

        # 若该版本此前已同步且卡券无新变化，定时任务不重复通知骚扰
        already_synced_same_ver = (
            trigger_type == "scheduled"
            and not card_updated
            and mapping.last_status == "updated"
            and mapping.last_detected_version == latest_version
        )
        if already_synced_same_ver:
            msg = f"版本 {latest_version} 已同步过（卡券已是最新链接），跳过重复通知"
            mapping.last_message = msg
            log_entry.status = "up_to_date"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {
                "success": True,
                "status": "up_to_date",
                "message": msg,
                "old_version": current_version,
                "new_version": latest_version,
                "old_title": item_title,
                "new_title": new_title,
                "pan_type": chosen_dl.pan_type if chosen_dl else "",
                "card_updated": False,
                "notified": False,
            }

        notified = False
        notify_msg = ""
        if send_notify:
            notified, notify_msg = await send_macat_update_notification(
                session,
                owner_id,
                [
                    {
                        "item_id": item_id,
                        "old_title": item_title,
                        "new_title": new_title,
                        "old_version": current_version,
                        "new_version": latest_version,
                        "pan_type": chosen_dl.pan_type if chosen_dl else "",
                        "card_updated": card_updated,
                    }
                ],
                channel_id=cfg.notify_channel_id,
            )

        log_entry.xianyu_synced = notified
        card_desc = "卡券已更新" if card_updated else ("卡券已是最新链接" if text_cards else "未关联卡券")
        notify_desc = f"，{notify_msg}" if notify_msg else ""
        msg = f"已更新 {current_version or '无'} -> {latest_version}（{card_desc}{notify_desc}）"
        mapping.last_status = "updated"
        mapping.last_synced_at = datetime.now()
        mapping.last_message = msg
        log_entry.status = "updated"
        log_entry.message = msg
        session.add(log_entry)
        await session.commit()
        return {
            "success": True,
            "status": "updated",
            "message": msg,
            "old_version": current_version,
            "new_version": latest_version,
            "old_title": item_title,
            "new_title": new_title,
            "pan_type": chosen_dl.pan_type if chosen_dl else "",
            "card_updated": card_updated,
            "notified": notified,
            "log_id": log_entry.id,
        }

    except Exception as exc:
        logger.exception(f"[macat_sync] 同步商品 {item_id} 异常: {exc}")
        msg = f"同步异常: {exc}"
        try:
            await session.rollback()
            err_mapping = await _get_or_create_mapping(session, owner_id, item_id, item_title)
            err_mapping.last_status = "failed"
            err_mapping.last_message = msg
            session.add(
                MacatSyncLog(
                    owner_id=owner_id,
                    batch_id=batch_id,
                    trigger_type=trigger_type,
                    item_id=item_id,
                    item_title=item_title,
                    old_version=current_version,
                    old_title=item_title,
                    new_title=item_title,
                    status="failed",
                    message=msg,
                )
            )
            await session.commit()
        except Exception as log_exc:
            logger.warning(f"[macat_sync] 写入失败日志异常 item_id={item_id}: {log_exc}")
        return {"success": False, "status": "failed", "message": msg}
    finally:
        if own_client and client is not None:
            await client.close()


async def run_sync_for_owner(
    session: AsyncSession,
    owner_id: int,
    *,
    trigger_type: str = "manual",
    dry_run: bool = False,
) -> dict[str, Any]:
    """为指定用户批量执行一次 macat.vip 软件版本同步。"""
    await ensure_macat_sync_tables(session)
    cfg = await get_or_create_config(session, owner_id)
    batch_id = uuid.uuid4().hex[:16]

    cfg.last_run_at = datetime.now()
    cfg.last_run_status = "running"
    cfg.last_run_summary = "正在检测并同步..."
    await session.commit()

    items_stmt = (
        select(XYCatalogItem)
        .where(XYCatalogItem.owner_id == owner_id)
        .order_by(XYCatalogItem.id.asc())
    )
    items = list((await session.execute(items_stmt)).scalars().all())

    # 先筛选需要处理的商品，计算总进度分母
    enabled_items: list[XYCatalogItem] = []
    skipped_cnt = 0
    for item in items:
        mapping = await _get_or_create_mapping(session, owner_id, item.item_id, item.title or "")
        if not mapping.enabled:
            skipped_cnt += 1
        else:
            enabled_items.append(item)

    total_target = len(enabled_items)
    cfg.last_run_summary = f"进度 0/{total_target}：准备登录并开始检测..."
    await session.commit()

    updated_cnt = 0
    up_to_date_cnt = 0
    failed_cnt = 0
    details: list[dict[str, Any]] = []

    async with MacatClient(
        username=cfg.macat_username,
        password=cfg.macat_password,
        cookie=cfg.macat_cookie or "",
    ) as client:
        if cfg.macat_username and cfg.macat_password:
            ok, login_msg = await client.ensure_logged_in()
            if ok and client.cookie_refreshed:
                cfg.macat_cookie = client.cookie_string
                cfg.cookie_updated_at = datetime.now()
                await session.commit()
            elif not ok:
                logger.warning(f"[macat_sync] owner={owner_id} 自动登录失败: {login_msg}")

        updated_items_for_notify: list[dict[str, Any]] = []
        updated_log_ids: list[int] = []

        for idx, item in enumerate(enabled_items):
            cfg.last_run_summary = (
                f"进度 {idx}/{total_target}：正在检测「{item.title or item.item_id}」"
                f"（更新 {updated_cnt} · 最新 {up_to_date_cnt} · 失败 {failed_cnt}）"
            )
            await session.commit()

            res = await sync_single_item(
                session,
                owner_id=owner_id,
                item_id=item.item_id,
                trigger_type=trigger_type,
                dry_run=dry_run,
                send_notify=False,  # 批量跑完后统一合并发一条汇总通知，避免刷屏
                batch_id=batch_id,
                client=client,
            )
            st = res.get("status")
            if st == "updated":
                updated_cnt += 1
                updated_items_for_notify.append({"item_id": item.item_id, **res})
                if res.get("log_id"):
                    updated_log_ids.append(int(res["log_id"]))
            elif st in ("up_to_date", "dry_run"):
                up_to_date_cnt += 1
            elif st == "skipped":
                skipped_cnt += 1
            else:
                failed_cnt += 1
            details.append({"item_id": item.item_id, "title": item.title, **res})

            done_cnt = idx + 1
            cfg.last_run_summary = (
                f"进度 {done_cnt}/{total_target}：已完成「{item.title or item.item_id}」"
                f"（更新 {updated_cnt} · 最新 {up_to_date_cnt} · 失败 {failed_cnt}）"
            )
            await session.commit()

            # 不同商品之间随机停顿 5~12 秒，放慢节奏防止触发 macat.vip 风控
            if idx < total_target - 1:
                await asyncio.sleep(random.uniform(5.0, 12.0))

    notify_note = ""
    if not dry_run and updated_items_for_notify:
        notified, notify_msg = await send_macat_update_notification(
            session,
            owner_id,
            updated_items_for_notify,
            channel_id=cfg.notify_channel_id,
        )
        notify_note = f"；{notify_msg}"
        if notified and updated_log_ids:
            logs_to_mark = (
                await session.execute(select(MacatSyncLog).where(MacatSyncLog.id.in_(updated_log_ids)))
            ).scalars().all()
            for lg in logs_to_mark:
                lg.xianyu_synced = True
            await session.commit()

    summary = (
        f"共检测 {len(details)} 个商品：更新 {updated_cnt} 个，"
        f"最新 {up_to_date_cnt} 个，跳过 {skipped_cnt} 个，失败 {failed_cnt} 个{notify_note}"
    )
    cfg.last_run_status = "failed" if (failed_cnt > 0 and updated_cnt == 0 and up_to_date_cnt == 0) else (
        "partial" if failed_cnt > 0 else "success"
    )
    cfg.last_run_summary = summary
    await session.commit()

    return {
        "success": failed_cnt == 0 or updated_cnt > 0 or up_to_date_cnt > 0,
        "batch_id": batch_id,
        "summary": summary,
        "updated": updated_cnt,
        "up_to_date": up_to_date_cnt,
        "skipped": skipped_cnt,
        "failed": failed_cnt,
        "details": details,
    }


async def list_sync_logs(
    session: AsyncSession, owner_id: int, *, limit: int = 50
) -> list[MacatSyncLog]:
    await ensure_macat_sync_tables(session)
    stmt = (
        select(MacatSyncLog)
        .where(MacatSyncLog.owner_id == owner_id)
        .order_by(desc(MacatSyncLog.id))
        .limit(max(1, min(200, limit)))
    )
    return list((await session.execute(stmt)).scalars().all())
