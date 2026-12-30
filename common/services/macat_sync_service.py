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
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from common.db.macat_sync_schema import ensure_macat_sync_tables
from common.models.auto_reply_message_log import XYAutoReplyMessageLog
from common.models.card import Card
from common.models.card_item_relation import CardItemRelation
from common.models.default_reply import DefaultReply
from common.models.macat_sync import MacatItemMapping, MacatSyncConfig, MacatSyncLog
from common.models.notification_channel import NotificationChannel
from common.models.xy_account import XYAccount
from common.models.xy_catalog_item import XYCatalogItem
from common.models.xy_order import XYOrder
from common.services.macat_client import (
    PAN_URL_REGEX,
    DownloadLink,
    MacatClient,
    MacatRelease,
    detect_pan_type,
    enrich_download_links_with_real_versions,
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

MAX_CARD_PAN_LINKS = 2

PAN_PRIORITY: dict[str, int] = {
    "lanzou": 0,
    "baidu": 1,
    "quark": 2,
    "123pan": 3,
    "aliyun": 4,
    "189": 5,
    "ctfile": 6,
    "other": 7,
}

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


def format_pan_labels(pan_types: str | list[str]) -> str:
    """将网盘类型标识（单个或 '+' 拼接）格式化为可读中文名称。"""
    if isinstance(pan_types, str):
        parts = [p.strip() for p in pan_types.split("+") if p.strip()]
    else:
        parts = [str(p).strip() for p in pan_types if str(p).strip()]
    if not parts:
        return "网盘"
    return " + ".join(PAN_LABELS.get(p, "网盘") for p in parts)


async def _dispatch_to_user_channels(
    session: AsyncSession,
    owner_id: int,
    message: str,
    *,
    channel_id: Optional[int] = None,
    success_label: str = "发送提醒",
) -> tuple[bool, str]:
    """查询用户已启用的通知渠道并分发消息。"""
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

    sent_names: list[str] = []
    for ch in channels:
        if await send_channel_message(ch, message, owner_id=owner_id):
            sent_names.append(ch.name)
    if sent_names:
        return True, f"已通过 {', '.join(sent_names)} {success_label}"
    return False, f"{success_label}失败，请检查通知配置"


_INVALID_ORDER_STATUSES = {"cancelled", "refunded", "pending_payment"}


def _format_pct_change(current: float, previous: float) -> str:
    if previous <= 0:
        return "新上榜" if current > 0 else "持平"
    pct = ((current - previous) / previous) * 100.0
    if abs(pct) < 0.5:
        return "持平"
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.0f}%"


async def build_daily_sales_report(
    session: AsyncSession,
    owner_id: int,
    *,
    now: Optional[datetime] = None,
) -> str:
    """汇总昨日成交、今日实时、近7天/本月累计、昨日热销、商品7日趋势、咨询互动与异常提醒。"""
    try:
        now = now or datetime.now()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_start = today_start - timedelta(days=1)
        prev_day_start = today_start - timedelta(days=2)
        last7_start = today_start - timedelta(days=7)
        prev7_start = today_start - timedelta(days=14)
        month_start = today_start.replace(day=1)
        query_since = min(prev7_start, month_start)

        # 加载商品名映射，便于展示可读商品标题
        item_rows = (
            await session.execute(
                select(XYCatalogItem.item_id, XYCatalogItem.title).where(XYCatalogItem.owner_id == owner_id)
            )
        ).all()
        title_map: dict[str, str] = {str(r[0]): str(r[1] or "").strip() for r in item_rows if r[0]}

        order_time_col = func.coalesce(XYOrder.placed_at, XYOrder.created_at)
        orders = (
            await session.execute(
                select(XYOrder).where(
                    XYOrder.owner_id == owner_id,
                    (order_time_col >= query_since) | (XYOrder.status == "pending_ship"),
                )
            )
        ).scalars().all()

        def _item_label(order: XYOrder) -> str:
            iid = str(order.item_id or "").strip()
            if iid and title_map.get(iid):
                return title_map[iid]
            snap = order.item_snapshot if isinstance(order.item_snapshot, dict) else {}
            snap_title = str(snap.get("title") or snap.get("item_title") or "").strip()
            return snap_title or iid or "未知商品"

        yest_cnt = yest_amt = prev_day_cnt = 0.0
        today_cnt = today_amt = 0.0
        last7_cnt = last7_amt = month_cnt = month_amt = 0.0
        yest_buyers: set[str] = set()
        yest_refund_cnt = 0
        yest_refund_amt = 0.0
        pending_ship_cnt = 0
        recent_fail_cnt = 0

        yest_by_item: dict[str, list[float]] = {}  # label -> [cnt, amt]
        last7_by_item: dict[str, int] = {}
        prev7_by_item: dict[str, int] = {}

        for o in orders:
            st = (o.status or "").strip().lower()
            amt = float(o.amount or 0)
            ot = o.placed_at or o.created_at
            if ot is not None and ot.tzinfo is not None:
                ot = ot.replace(tzinfo=None)

            if st == "pending_ship":
                pending_ship_cnt += 1
            if o.delivery_fail_reason and ot and ot >= (now - timedelta(hours=24)):
                recent_fail_cnt += 1

            if ot is None:
                continue

            if st in ("refunded", "cancelled") and yesterday_start <= ot < today_start:
                yest_refund_cnt += 1
                yest_refund_amt += amt

            if st in _INVALID_ORDER_STATUSES:
                continue

            label = _item_label(o)
            if today_start <= ot:
                today_cnt += 1
                today_amt += amt
            if yesterday_start <= ot < today_start:
                yest_cnt += 1
                yest_amt += amt
                if o.buyer_id:
                    yest_buyers.add(str(o.buyer_id))
                bucket = yest_by_item.setdefault(label, [0.0, 0.0])
                bucket[0] += 1
                bucket[1] += amt
            elif prev_day_start <= ot < yesterday_start:
                prev_day_cnt += 1

            if last7_start <= ot < today_start:
                last7_cnt += 1
                last7_amt += amt
                last7_by_item[label] = last7_by_item.get(label, 0) + 1
            elif prev7_start <= ot < last7_start:
                prev7_by_item[label] = prev7_by_item.get(label, 0) + 1

            if ot >= month_start:
                month_cnt += 1
                month_amt += amt

        # 昨日咨询人数 & 自动回复成功次数（排除 auto_delivery 发货日志）
        msg_rows = (
            await session.execute(
                select(
                    XYAutoReplyMessageLog.sender_user_id,
                    XYAutoReplyMessageLog.reply_strategy,
                    XYAutoReplyMessageLog.send_status,
                ).where(
                    XYAutoReplyMessageLog.owner_id == owner_id,
                    XYAutoReplyMessageLog.created_at >= yesterday_start,
                    XYAutoReplyMessageLog.created_at < today_start,
                )
            )
        ).all()
        consult_users: set[str] = set()
        auto_replied = 0
        for uid, strategy, send_st in msg_rows:
            if (strategy or "") == "auto_delivery":
                continue
            if uid:
                consult_users.add(str(uid))
            if (send_st or "") in ("sent", "success"):
                auto_replied += 1

        yest_dod = _format_pct_change(yest_cnt, prev_day_cnt)
        lines = [
            f"📊【昨日销售简报（{yesterday_start.strftime('%m-%d')}）】",
            f"• 昨日成交：{int(yest_cnt)} 单 / ¥{yest_amt:.2f}（较前日 {yest_dod}）",
            f"• 今日实时：{int(today_cnt)} 单 / ¥{today_amt:.2f}",
            f"• 近7天累计：{int(last7_cnt)} 单 / ¥{last7_amt:.2f}｜本月累计：{int(month_cnt)} 单 / ¥{month_amt:.2f}",
        ]

        if yest_by_item:
            top_yest = sorted(yest_by_item.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))[:3]
            lines.append("• 昨日热销 Top 3：")
            for idx, (name, (cnt, amt)) in enumerate(top_yest, start=1):
                lines.append(f"  {idx}. {name}（{int(cnt)} 单 / ¥{amt:.2f}）")
        else:
            lines.append("• 昨日热销：昨日暂无有效成交")

        # 商品销售趋势（近7天 vs 前7天）
        all_trend_items = set(last7_by_item.keys()) | set(prev7_by_item.keys())
        if all_trend_items:
            ranked_trends = sorted(
                all_trend_items,
                key=lambda k: (-last7_by_item.get(k, 0), -(last7_by_item.get(k, 0) - prev7_by_item.get(k, 0)), k),
            )[:5]
            lines.append("• 商品销售趋势（近7天 vs 前7天）：")
            for name in ranked_trends:
                cur7 = last7_by_item.get(name, 0)
                pre7 = prev7_by_item.get(name, 0)
                if pre7 == 0 and cur7 > 0:
                    icon, delta_txt = "🆕", "新上榜"
                elif cur7 > pre7:
                    icon, delta_txt = "📈", f"较前7天 {_format_pct_change(cur7, pre7)}"
                elif cur7 < pre7:
                    icon, delta_txt = "📉", f"较前7天 {_format_pct_change(cur7, pre7)}"
                else:
                    icon, delta_txt = "➡️", "持平"
                lines.append(f"  {icon} {name}：{cur7} 单（{delta_txt}）")

        conv_txt = ""
        if consult_users:
            conv_rate = min(100.0, (len(yest_buyers) / len(consult_users)) * 100.0)
            conv_txt = f" · 转化率约 {conv_rate:.0f}%"
        lines.append(f"• 咨询互动：昨日咨询 {len(consult_users)} 人 · 自动回复 {auto_replied} 次{conv_txt}")

        alerts: list[str] = []
        if pending_ship_cnt > 0:
            alerts.append(f"待发货 {pending_ship_cnt} 单")
        if recent_fail_cnt > 0:
            alerts.append(f"24h发货失败 {recent_fail_cnt} 单")
        if yest_refund_cnt > 0:
            alerts.append(f"昨日退款/取消 {yest_refund_cnt} 单（¥{yest_refund_amt:.2f}）")
        if alerts:
            lines.append(f"• 异常提醒：⚠️ {'｜'.join(alerts)}")
        else:
            lines.append("• 异常提醒：✅ 无待发货/发货失败及退款异常")

        return "\n".join(lines)
    except Exception as exc:
        logger.warning(f"[macat_sync] 生成每日销售简报失败 owner={owner_id}: {exc}")
        return ""


async def send_macat_update_notification(
    session: AsyncSession,
    owner_id: int,
    updates: list[dict[str, Any]],
    *,
    channel_id: Optional[int] = None,
    sales_report: str = "",
) -> tuple[bool, str]:
    """通过用户已配置的消息通知渠道发送软件版本更新汇总提醒（定时任务附带每日销售简报）。"""
    if not updates:
        return False, "无更新项"

    lines = [
        "【Mac软件版本更新提醒】",
        f"共检测到 {len(updates)} 款软件有新版本，卡券网盘地址已自动更新：",
        "",
    ]
    for idx, u in enumerate(updates, start=1):
        pan_label = format_pan_labels(str(u.get("pan_type") or ""))
        card_state = f"已更新（{pan_label}）" if u.get("card_updated") else f"已是最新链接（{pan_label}）"
        lines.append(f"{idx}. {u.get('old_title') or u.get('item_id')}")
        lines.append(f"   版本：{u.get('old_version') or '未知'} -> {u.get('new_version')}")
        lines.append(f"   建议标题：{u.get('new_title')}")
        lines.append(f"   卡券：{card_state}")
    if sales_report:
        lines.append("")
        lines.append(sales_report)
    lines.append("")
    lines.append(f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return await _dispatch_to_user_channels(
        session, owner_id, "\n".join(lines), channel_id=channel_id, success_label="发送提醒"
    )


async def send_macat_run_receipt_notification(
    session: AsyncSession,
    owner_id: int,
    *,
    total: int,
    updated: int,
    up_to_date: int,
    skipped: int,
    failed: int,
    next_run_at: Optional[datetime] = None,
    channel_id: Optional[int] = None,
    sales_report: str = "",
) -> tuple[bool, str]:
    """定时自动同步无新版本时，发送一条简洁的执行回执与每日销售简报。"""
    lines = [
        "【Mac软件版本同步完成】",
        "本次每日自动同步已执行完毕，暂未发现新版本更新。",
        f"检测概况：共检测 {total} 个商品（已最新 {up_to_date} · 更新/建卡 {updated} · 跳过 {skipped} · 失败 {failed}）",
    ]
    if next_run_at:
        lines.append(f"下次随机执行：{next_run_at.strftime('%Y-%m-%d %H:%M:%S')}")
    if sales_report:
        lines.append("")
        lines.append(sales_report)
    lines.append("")
    lines.append(f"完成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    return await _dispatch_to_user_channels(
        session, owner_id, "\n".join(lines), channel_id=channel_id, success_label="发送执行回执"
    )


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


def select_download_links(
    downloads: list[DownloadLink],
    *,
    max_count: int = MAX_CARD_PAN_LINKS,
) -> list[DownloadLink]:
    """按优先级（蓝奏云 > 百度 > 夸克 > 其他）挑选最多 max_count 个不同网盘的下载链接。"""
    if not downloads or max_count <= 0:
        return []
    ranked = sorted(
        enumerate(downloads),
        key=lambda item: (PAN_PRIORITY.get(item[1].pan_type, 99), item[0]),
    )
    selected: list[DownloadLink] = []
    seen_types: set[str] = set()
    for _, dl in ranked:
        if not dl.url:
            continue
        if dl.pan_type in seen_types:
            continue
        seen_types.add(dl.pan_type)
        selected.append(dl)
        if len(selected) >= max_count:
            break
    return selected


def select_download_link(
    downloads: list[DownloadLink],
    preferred_pan_type: str = "",
) -> Optional[DownloadLink]:
    """兼容旧调用：按默认优先级返回首选网盘链接。"""
    links = select_download_links(downloads, max_count=1)
    return links[0] if links else None


def format_download_link(dl: DownloadLink) -> str:
    """格式化单个网盘地址与提取码（百度内联 ?pwd=，其他附带 密码：xxx，不粘连版本号避免误复制密码）。"""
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


def format_download_block(downloads: list[DownloadLink], *, include_prefix: bool = True) -> str:
    """格式化 1~2 个网盘下载地址块（版本号前置到网盘名称旁，链接与密码保持纯净便于点击和复制）。"""
    valid = [dl for dl in downloads if dl and dl.url]
    if not valid:
        return "下载地址：" if include_prefix else ""
    if len(valid) == 1:
        dl = valid[0]
        ver_tag = f"（v{dl.real_version}）" if (dl.real_version or "").strip() else ""
        line = format_download_link(dl)
        if include_prefix:
            return f"下载地址{ver_tag}：{line}"
        return f"{PAN_LABELS.get(dl.pan_type, '网盘')}{ver_tag}：{line}" if ver_tag else line
    body = "\n".join(
        f"{PAN_LABELS.get(dl.pan_type, '网盘')}{f'（v{dl.real_version}）' if (dl.real_version or '').strip() else ''}：{format_download_link(dl)}"
        for dl in valid
    )
    return f"下载地址：\n{body}" if include_prefix else body


def build_default_card_text(downloads: DownloadLink | list[DownloadLink]) -> str:
    """按现有卡券统一格式生成新卡券的自动发货文本内容。"""
    dl_list = [downloads] if isinstance(downloads, DownloadLink) else list(downloads)
    return (
        "🔥 自动发货｜下单后及时处理\n"
        "📌 拍前请查看商品详情，按照说明操作使用；一个订单对应一次服务。\n"
        "⏰ 客服在线：09:00-24:00，夜间可留言，看到后及时回复。\n\n"
        f"{format_download_block(dl_list, include_prefix=True)}\n\n\n"
        "💡💡如遇弹窗提示软件已损坏或者无法安装，是三方软件安装包的正常提示，需要开启相关安全权限，"
        "具体可参考 https://www.macat.vip/496.html 中详细指引哈"
    )


def count_card_pan_links(text_content: str) -> int:
    """统计卡券文本中已包含的网盘链接数量。"""
    if not text_content:
        return 0
    return len({m.group(0) for m in PAN_URL_REGEX.finditer(text_content)})


def update_card_download_text(
    text_content: str, new_downloads: DownloadLink | list[DownloadLink]
) -> tuple[str, bool]:
    """更新卡券内容中的网盘下载地址块（支持 1~2 个网盘），完整保留其余文案、安装说明与指引链接。"""
    dl_list = [new_downloads] if isinstance(new_downloads, DownloadLink) else [d for d in new_downloads if d and d.url]
    if not text_content or not dl_list:
        return text_content, False

    line_sep = "\r\n" if "\r\n" in text_content else "\n"
    lines = text_content.splitlines()
    pan_line_indices = [i for i, ln in enumerate(lines) if PAN_URL_REGEX.search(ln)]
    if not pan_line_indices:
        return text_content, False

    first_idx = pan_line_indices[0]
    last_idx = pan_line_indices[-1]
    # 若紧跟在最后一个网盘行后面是单独一行的提取码/密码，一并纳入替换范围
    if last_idx + 1 < len(lines) and re.match(
        r"^\s*(?:密码|提取码|访问码)\s*[:：]?\s*[A-Za-z0-9]{3,16}\s*$",
        lines[last_idx + 1],
        re.I,
    ):
        last_idx += 1

    # 识别原有的「下载地址：」前缀（同行或上一行，兼容单网盘带版本号如 下载地址（v1.40.3）：）
    has_prefix = False
    if re.match(r"^\s*下载地址(?:\s*[（(][^）)]*[）)])?\s*[:：]", lines[first_idx]):
        has_prefix = True
    elif first_idx > 0 and re.match(r"^\s*下载地址(?:\s*[（(][^）)]*[）)])?\s*[:：]?\s*$", lines[first_idx - 1]):
        first_idx -= 1
        has_prefix = True

    replacement_lines = format_download_block(dl_list, include_prefix=has_prefix).split("\n")
    new_lines = lines[:first_idx] + replacement_lines + lines[last_idx + 1 :]
    updated = line_sep.join(new_lines)
    if text_content.endswith(("\n", "\r\n")) and not updated.endswith(line_sep):
        updated += line_sep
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


DEFAULT_REPLY_FALLBACK_CONTENT = (
    "自动发货，安装包，非激活码，默认提供直链（无需网盘）或者网盘下载地址。"
    "当前 macOS 版本系统兼容下，永久可用，不支持自动更新，请关闭软件的自动更新。\n"
    "可直接下单，相关软件系统兼容信息可查阅官网介绍或者询问 AI~"
)


async def _ensure_item_default_reply(
    session: AsyncSession, item: XYCatalogItem
) -> bool:
    """若商品未配置默认回复，自动复用同账号已有商品的默认回复模板创建一条。"""
    acc = (
        await session.execute(select(XYAccount).where(XYAccount.id == item.account_pk))
    ).scalar_one_or_none()
    if acc is None or not acc.account_id:
        return False

    exists = (
        await session.execute(
            select(DefaultReply.id).where(
                DefaultReply.account_id == acc.account_id,
                DefaultReply.item_id == item.item_id,
            )
        )
    ).scalar_one_or_none()
    if exists is not None:
        return False

    # 优先复用同账号下已有启用中的商品级默认回复，保证风格与参数完全一致
    tmpl = (
        await session.execute(
            select(DefaultReply)
            .where(
                DefaultReply.account_id == acc.account_id,
                DefaultReply.item_id.is_not(None),
                DefaultReply.enabled == True,  # noqa: E712
            )
            .order_by(DefaultReply.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()

    new_reply = DefaultReply(
        account_id=acc.account_id,
        item_id=item.item_id,
        enabled=True,
        reply_type=tmpl.reply_type if tmpl else "text",
        reply_content=tmpl.reply_content if (tmpl and tmpl.reply_content) else DEFAULT_REPLY_FALLBACK_CONTENT,
        reply_image=tmpl.reply_image if tmpl else "",
        api_url=tmpl.api_url if tmpl else "",
        api_timeout=tmpl.api_timeout if tmpl else 80,
        location_name=tmpl.location_name if tmpl else "",
        location_longitude=tmpl.location_longitude if tmpl else "",
        location_latitude=tmpl.location_latitude if tmpl else "",
        location_title=tmpl.location_title if tmpl else "",
        location_subtitle=tmpl.location_subtitle if tmpl else "",
        reply_once=tmpl.reply_once if tmpl else True,
    )
    session.add(new_reply)
    return True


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
        existing_cards = await _find_item_cards(session, owner_id, item_id)
        needs_create_card = len(existing_cards) == 0
        text_cards = [c for c in existing_cards if (c.type or "").lower() == "text" and c.text_content]
        needs_pan_backfill = any(count_card_pan_links(c.text_content or "") < MAX_CARD_PAN_LINKS for c in text_cards)

        # 快速路径：已有关联卡券、已有双网盘且无新版本时，顺手补齐默认回复后直接跳过详情页
        if (
            not needs_create_card
            and not needs_pan_backfill
            and hit_version
            and not is_newer_version(hit_version, current_version)
            and not force_update
        ):
            reply_created = False
            if not dry_run:
                reply_created = await _ensure_item_default_reply(session, item)
            mapping.macat_post_url = post_url
            mapping.macat_post_title = hit_title[:500]
            mapping.last_detected_version = hit_version
            msg = f"已是最新版本（当前 {current_version or '未知'}，macat 最新 {hit_version}）"
            if reply_created:
                msg += "，已自动补齐默认回复"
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

        chosen_dls = select_download_links(release.downloads, max_count=MAX_CARD_PAN_LINKS)
        if chosen_dls:
            await enrich_download_links_with_real_versions(chosen_dls)
        primary_dl = chosen_dls[0] if chosen_dls else None
        pan_type_code = "+".join(dl.pan_type for dl in chosen_dls)[:32]

        if primary_dl:
            mapping.last_download_url = primary_dl.url[:1000]
            mapping.last_download_pwd = primary_dl.pwd[:64]
            log_entry.download_url = primary_dl.url[:1000]
            log_entry.download_pwd = primary_dl.pwd[:64]
            log_entry.pan_type = pan_type_code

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
        if not has_new_version and not needs_create_card and not needs_pan_backfill and not force_update:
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
                "download_url": primary_dl.url if primary_dl else "",
                "download_pwd": primary_dl.pwd if primary_dl else "",
            }

        if dry_run:
            dl_info = (
                " | ".join(f"{PAN_LABELS.get(dl.pan_type, '网盘')}：{format_download_link(dl)}" for dl in chosen_dls)
                if chosen_dls
                else ("需登录 macat.vip 获取" if release.needs_login else "未解析到网盘链接")
            )
            if needs_create_card:
                msg = f"[试检] 未关联卡券，将自动创建并关联（版本 {latest_version}）；下载地址：{dl_info}"
            elif not has_new_version and needs_pan_backfill:
                msg = f"[试检] 版本已是最新（{latest_version}），将补充/优化双网盘地址：{dl_info}"
            else:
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
                "download_url": primary_dl.url if primary_dl else "",
                "download_pwd": primary_dl.pwd if primary_dl else "",
                "needs_login": release.needs_login,
            }

        # 正式更新/建卡：若未拿到下载地址，中止操作避免数据不完整
        if (text_cards or needs_create_card) and not chosen_dls:
            reason = "macat.vip 未登录或账号无下载权限，无法获取网盘地址" if release.needs_login else "未能从文章中解析到网盘下载地址"
            action_label = "需要自动创建卡券" if needs_create_card else f"发现新版本 {latest_version}"
            msg = f"{action_label}，但{reason}，已跳过"
            mapping.last_status = "failed"
            mapping.last_message = msg
            log_entry.status = "failed"
            log_entry.message = msg
            session.add(log_entry)
            await session.commit()
            return {"success": False, "status": "failed", "message": msg}

        # 2. 无卡券则自动创建并关联（随机 1~8 秒延时）；有卡券则按版本更新或补充双网盘；同步补齐默认回复
        card_updated = False
        card_created_name = ""
        card_delay = 0
        if needs_create_card and chosen_dls:
            new_card_name = format_card_name("", item_title, latest_version)
            card_delay = random.randint(1, 8)
            new_card = Card(
                user_id=owner_id,
                item_id=item_id,
                name=new_card_name,
                type="text",
                enabled=True,
                is_deleted=False,
                delay_seconds=card_delay,
                text_content=build_default_card_text(chosen_dls),
            )
            session.add(new_card)
            await session.flush()
            session.add(
                CardItemRelation(
                    user_id=owner_id,
                    card_id=new_card.id,
                    item_id=item_id,
                    source="own",
                    dock_record_id=0,
                    is_deleted=False,
                )
            )
            card_updated = True
            card_created_name = new_card_name
        elif chosen_dls and text_cards and (has_new_version or force_update or needs_pan_backfill):
            for card in text_cards:
                new_text, changed = update_card_download_text(card.text_content or "", chosen_dls)
                if changed:
                    card.text_content = new_text
                    card_updated = True
                if has_new_version or force_update:
                    new_card_name = format_card_name(card.name or "", item_title, latest_version)
                    if new_card_name and new_card_name != (card.name or ""):
                        card.name = new_card_name
                        card_updated = True

        reply_created = await _ensure_item_default_reply(session, item)

        # 若仅触发了双网盘补充检查但实际未产生变更（例如该软件在站点本身只有 1 个相同网盘），记为已最新
        if not has_new_version and not needs_create_card and not card_updated and not force_update:
            msg = f"已是最新版本（当前 {current_version or '未知'}，macat 最新 {latest_version}）"
            if reply_created:
                msg += "，已自动补齐默认回复"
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
                "download_url": primary_dl.url if primary_dl else "",
                "download_pwd": primary_dl.pwd if primary_dl else "",
            }

        # 计算建议修改的新标题（仅当有版本更新时需要通知去改闲鱼商品标题）
        new_title = (
            replace_version_in_text(item_title, current_version, latest_version)
            if (current_version and has_new_version)
            else (item_title if not has_new_version else f"{item_title} {latest_version}".strip())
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
                "pan_type": pan_type_code,
                "card_updated": False,
                "notified": False,
            }

        notified = False
        notify_msg = ""
        # 仅在有新版本升级时发改标题提醒（补建卡券或补充双网盘不打扰）
        if send_notify and has_new_version:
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
                        "pan_type": pan_type_code,
                        "card_updated": card_updated,
                    }
                ],
                channel_id=cfg.notify_channel_id,
            )

        log_entry.xianyu_synced = notified
        pan_label = format_pan_labels(pan_type_code)
        reply_note = "，已自动配置默认回复" if reply_created else ""
        if card_created_name and not has_new_version:
            msg = f"已自动创建并关联卡券「{card_created_name}」（{pan_label}，延时 {card_delay} 秒）{reply_note}"
        elif not has_new_version and card_updated:
            msg = f"已补充/更新卡券网盘地址（{pan_label}）{reply_note}"
        else:
            card_desc = (
                f"已自动创建并关联卡券「{card_created_name}」（{pan_label}，延时 {card_delay} 秒）"
                if card_created_name
                else (f"卡券已更新（{pan_label}）" if card_updated else ("卡券已是最新链接" if text_cards else "未关联卡券"))
            )
            notify_desc = f"，{notify_msg}" if notify_msg else ""
            msg = f"已更新 {current_version or '无'} -> {latest_version}（{card_desc}{reply_note}{notify_desc}）"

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
            "pan_type": pan_type_code,
            "card_updated": card_updated,
            "card_created": bool(card_created_name),
            "has_new_version": has_new_version,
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
                if res.get("has_new_version"):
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
    sales_report = ""
    if not dry_run and trigger_type == "scheduled":
        sales_report = await build_daily_sales_report(session, owner_id)

    if not dry_run and updated_items_for_notify:
        notified, notify_msg = await send_macat_update_notification(
            session,
            owner_id,
            updated_items_for_notify,
            channel_id=cfg.notify_channel_id,
            sales_report=sales_report,
        )
        notify_note = f"；{notify_msg}"
        if notified and updated_log_ids:
            logs_to_mark = (
                await session.execute(select(MacatSyncLog).where(MacatSyncLog.id.in_(updated_log_ids)))
            ).scalars().all()
            for lg in logs_to_mark:
                lg.xianyu_synced = True
            await session.commit()
    elif not dry_run and trigger_type == "scheduled":
        _, notify_msg = await send_macat_run_receipt_notification(
            session,
            owner_id,
            total=len(details),
            updated=updated_cnt,
            up_to_date=up_to_date_cnt,
            skipped=skipped_cnt,
            failed=failed_cnt,
            next_run_at=cfg.next_run_at,
            channel_id=cfg.notify_channel_id,
            sales_report=sales_report,
        )
        notify_note = f"；{notify_msg}"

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
