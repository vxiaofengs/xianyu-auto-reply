"""Mac 软件上架素材生成服务：抓取 macat.vip 详情、生成标准文案，支持本地豆包风 16:9 渲染与火山方舟豆包 Seedream API。"""
from __future__ import annotations

import base64
import html as html_lib
import io
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from common.core.config import get_settings
from common.services.macat_client import MacatClient, MacatSoftwareDetail
from common.services.macat_sync_service import get_or_create_config

POSTER_SUBDIR = "macat_listing"
DEFAULT_ARK_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
DEFAULT_ARK_MODEL = "doubao-seedream-3-0-t2i-250415"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


def _normalize_chip_text(raw: str) -> str:
    s = (raw or "").lower()
    has_intel = "intel" in s
    has_m = bool(re.search(r"m[1-9]|apple|通用|silicon", s))
    if has_intel and has_m:
        return "Intel/M芯片"
    if has_m:
        return "Apple M系列芯片"
    if has_intel:
        return "Intel芯片"
    return "Intel/M芯片"


_URL_STRIP_RE = re.compile(
    r"(?:https?://|www\.)[^\s，。；、）)\"'<>]+"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|cn|vip|net|org|io|app|top|cc|me|co|xyz)(?:/[^\s，。；、）)\"'<>]*)?",
    re.I,
)


def _strip_urls(text: str) -> str:
    """移除文本中的任何网址或域名，避免出现在商品图或简介中。"""
    if not text:
        return ""
    cleaned = _URL_STRIP_RE.sub("", text)
    cleaned = re.sub(r"[（(]\s*[)）]", "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _clean_short_name(name: str) -> str:
    s = _strip_urls((name or "").strip())
    return re.sub(r"\s+for\s*mac$", "", s, flags=re.I).strip()


def build_listing_copy(detail: MacatSoftwareDetail) -> dict[str, Any]:
    """按统一标准格式生成标题、宝贝描述、卡券名称与卡券发货文案。"""
    full_name = _clean_short_name(detail.software_name)
    ver = detail.version or ""
    title = f"{full_name} {ver}".strip()
    if len(title) > 30:
        short_base = re.split(r"\s*[&＆|/]\s*", full_name)[0].strip()
        title = f"{short_base} {ver}".strip()[:30]

    tagline = _strip_urls(detail.short_tagline) or "Mac 专业效率工具"
    if not tagline.lower().startswith("mac"):
        tagline = f"Mac {tagline}"
    chip_text = _normalize_chip_text(detail.chip_support)
    min_sys = (detail.min_macos or "12").rstrip(".0") or "12"
    max_sys = detail.max_macos or "27"

    summary = _strip_urls((detail.summary or "").strip())
    if summary:
        summary = re.sub(r"\s*该版本已支持.*$", "", summary).strip()
        if len(summary) > 140:
            summary = summary[:140].rstrip("，,；; ") + "。"
    if not summary:
        summary = f"{tagline}，界面简洁、运行流畅，助力高效完成日常使用需求。"

    description = (
        f"{title}\n"
        "永久激活安装\n\n"
        f"产品简介：{summary}\n\n"
        "买前必读：\n"
        "1.仅适用于macOS系统，其他系统买错不退；\n"
        "2.软件功能问题自行了解，不做解答；\n"
        "3.发dmg安装包 网盘下载，不是提供商店账号。\n\n"
        "特别申明：\n"
        "本店所有资源均由免费的公共网络整理而来。本店收费费用仅为信息整理费用，"
        "本店不对所涉及的版权问题负法律责任。发布商品时已做声明，并附图片。"
        "如您认为本店宝贝侵权，请如实告知，本店将立即下架相关宝贝"
    )

    # 凑齐 4 条功能亮点用于 2x2 功能介绍卡片（过滤其中的网址）
    features = [
        {"title": _strip_urls(f.get("title") or ""), "desc": _strip_urls(f.get("desc") or "")}
        for f in detail.features[:4]
        if _strip_urls(f.get("title") or "")
    ]
    fallback_items = [
        {"title": "原生高效体验", "desc": f"专为 macOS 深度优化，全面适配 {chip_text}，运行稳定流畅。"},
        {"title": "全系统版本兼容", "desc": f"支持 macOS {min_sys} 至最新 macOS {max_sys} 系统，即装即用。"},
        {"title": "清晰简洁界面", "desc": "遵循 macOS 原生交互设计，上手零门槛，日常使用更省心。"},
        {"title": "完整安装包发货", "desc": "提供完整 dmg 安装包与安装说明，24 小时自动发货永久使用。"},
    ]
    for fb in fallback_items:
        if len(features) >= 4:
            break
        features.append(fb)

    return {
        "title": title,
        "full_name": full_name,
        "version": ver,
        "tagline": tagline,
        "chip_text": chip_text,
        "min_macos": min_sys,
        "max_macos": max_sys,
        "size": detail.size or "安装包精简",
        "language": re.sub(r"[^\w\u4e00-\u9fff/ ]+", "", detail.language or "中文 / 英文").strip() or "中文 / 英文",
        "summary": summary,
        "features": features,
        "description": description,
        "card_name": "",
        "card_content": "",
        "cover_image": detail.cover_image,
        "screenshots": detail.screenshots,
        "post_url": detail.post_url,
        "post_title": detail.post_title,
        "download_url": "",
        "download_pwd": "",
    }


def _trim_icon_margins(raw_bytes: bytes) -> tuple[bytes, str]:
    """自动裁掉 macat.vip 封面图四周的大片白边与右下角淡灰水印，把中间 App 图标放大居中输出为高清 PNG。"""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
        w, h = img.size
        if w < 16 or h < 16:
            return raw_bytes, "image/png"

        # 合成到白底，便于统一计算非白像素包围盒
        bg = Image.new("RGBA", (w, h), (255, 255, 255, 255))
        flat = Image.alpha_composite(bg, img).convert("RGB")
        px = flat.load()

        # 先检测四个角是否接近纯白（判断是否为「白底居中图标」类型的封面）
        corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
        is_white_canvas = sum(1 for r, g, b in corners if r > 235 and g > 235 and b > 235) >= 3
        if not is_white_canvas:
            return raw_bytes, "image/png"

        # 扫描非白主体像素；跳过右下角区域以避免把淡灰站点水印算进包围盒
        min_x, min_y, max_x, max_y = w, h, -1, -1
        wm_x, wm_y = int(w * 0.65), int(h * 0.78)
        for y in range(h):
            for x in range(w):
                if x >= wm_x and y >= wm_y:
                    continue
                r, g, b = px[x, y]
                if (255 - r) + (255 - g) + (255 - b) > 45:
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    if y < min_y:
                        min_y = y
                    if y > max_y:
                        max_y = y

        if max_x <= min_x or max_y <= min_y:
            return raw_bytes, "image/png"

        bw, bh = max_x - min_x + 1, max_y - min_y + 1
        # 只要存在明显白边（内容宽高小于原图 92%），就紧裁并等比居中放大为正方形
        if bw < w * 0.92 or bh < h * 0.92:
            pad = max(2, int(max(bw, bh) * 0.03))
            cx0 = max(0, min_x - pad)
            cy0 = max(0, min_y - pad)
            cx1 = min(w, max_x + 1 + pad)
            cy1 = min(h, max_y + 1 + pad)
            cropped = img.crop((cx0, cy0, cx1, cy1))
            cw, ch = cropped.size
            side = max(cw, ch)
            square = Image.new("RGBA", (side, side), (255, 255, 255, 0))
            square.paste(cropped, ((side - cw) // 2, (side - ch) // 2), cropped)
            target_side = max(512, side) if side < 512 else min(1024, side)
            if target_side != side:
                square = square.resize((target_side, target_side), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            square.save(buf, format="PNG")
            return buf.getvalue(), "image/png"
    except Exception as exc:
        logger.debug(f"[macat_listing] 自动裁切图标白边失败，使用原图: {exc}")
    return raw_bytes, ""


async def _search_itunes_mac_icon(client: httpx.AsyncClient, name: str) -> str:
    """渠道 1：通过 Apple iTunes Search API 获取 Mac App Store 官方 512px 图标。"""
    clean_name = re.sub(r"\s+", " ", (name or "").strip())
    if not clean_name:
        return ""
    norm_q = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", clean_name.lower())
    base_q = re.sub(r"\b(?:pro|plus|studio|ultimate|for\s*mac)\b", "", clean_name, flags=re.I).strip()
    norm_base = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", base_q.lower())

    queries = [clean_name]
    if base_q and base_q.lower() != clean_name.lower():
        queries.append(base_q)

    for q in queries:
        for country in ("us", "cn"):
            try:
                resp = await client.get(
                    "https://itunes.apple.com/search",
                    params={"term": q, "entity": "macSoftware", "limit": 6, "country": country},
                )
                if resp.status_code != 200:
                    continue
                for item in resp.json().get("results") or []:
                    track = str(item.get("trackName") or "").strip()
                    art = str(item.get("artworkUrl512") or item.get("artworkUrl100") or "").strip()
                    if not track or not art:
                        continue
                    norm_t = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", track.lower())
                    if (
                        (norm_q and (norm_q == norm_t or norm_q in norm_t or norm_t in norm_q))
                        or (len(norm_base) >= 4 and (norm_base == norm_t or norm_t.startswith(norm_base)))
                    ):
                        return art.replace("100x100bb", "512x512bb")
            except Exception:
                continue
    return ""


async def _search_setapp_icon(client: httpx.AsyncClient, name: str) -> str:
    """渠道 2：从 Setapp 官方应用页提取高清官方图标。"""
    base = re.sub(r"\b(?:for\s*mac)\b", "", (name or ""), flags=re.I).strip()
    no_pro = re.sub(r"\b(?:pro|plus|studio)\b", "", base, flags=re.I).strip()
    slugs: list[str] = []
    for cand in (base, no_pro):
        s = re.sub(r"[^a-z0-9]+", "-", cand.lower()).strip("-")
        if s and s not in slugs:
            slugs.append(s)
        s2 = re.sub(r"[^a-z0-9]+", "", cand.lower())
        if s2 and s2 not in slugs:
            slugs.append(s2)

    for slug in slugs[:4]:
        try:
            resp = await client.get(f"https://setapp.com/apps/{slug}")
            if resp.status_code != 200:
                continue
            m = re.search(r"https://store\.setapp\.com/[^\s\"',>]+-icon-\d+\.(?:png|webp)", resp.text, re.I)
            if m:
                raw_url = m.group(0)
                return re.sub(r"width=\d+", "width=512", raw_url)
        except Exception:
            continue
    return ""


async def _search_homebrew_homepage_icon(client: httpx.AsyncClient, name: str) -> str:
    """渠道 3：通过 Homebrew Cask API 定位软件官网，提取官网高清图标 / SVG 图标 / apple-touch-icon。"""
    base = re.sub(r"\b(?:for\s*mac)\b", "", (name or ""), flags=re.I).strip()
    no_pro = re.sub(r"\b(?:pro|plus|studio)\b", "", base, flags=re.I).strip()
    slugs: list[str] = []
    for cand in (base, no_pro):
        s = re.sub(r"[^a-z0-9]+", "-", cand.lower()).strip("-")
        if s and s not in slugs:
            slugs.append(s)
        s2 = re.sub(r"[^a-z0-9]+", "", cand.lower())
        if s2 and s2 not in slugs:
            slugs.append(s2)

    homepage = ""
    for slug in slugs[:4]:
        try:
            r = await client.get(f"https://formulae.brew.sh/api/cask/{slug}.json")
            if r.status_code == 200:
                homepage = str(r.json().get("homepage") or "").strip()
                if homepage:
                    break
        except Exception:
            continue
    if not homepage:
        return ""

    candidates: list[tuple[int, str]] = []
    try:
        rh = await client.get(homepage)
        if rh.status_code == 200 and rh.text:
            html_text = rh.text
            for m in re.finditer(r"<link\b[^>]+>", html_text, re.I):
                tag = m.group(0)
                rel_m = re.search(r'rel=["\']([^"\']+)["\']', tag, re.I)
                href_m = re.search(r'href=["\']([^"\']+)["\']', tag, re.I)
                if not rel_m or not href_m:
                    continue
                rel = rel_m.group(1).lower()
                href = html_lib.unescape(href_m.group(1)).strip()
                if "apple-touch-icon" in rel or "icon" in rel:
                    if href.startswith("data:image/svg+xml"):
                        candidates.append((512, href))
                    elif not href.startswith("data:"):
                        sz_m = re.search(r'sizes=["\'](\d+)', tag, re.I)
                        sz = int(sz_m.group(1)) if sz_m else (256 if "apple-touch-icon" in rel else 64)
                        if sz >= 128 or "apple-touch-icon" in rel or href.lower().endswith(".svg"):
                            candidates.append((sz, urljoin(homepage, href)))
    except Exception:
        pass

    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1]

    host = (urlparse(homepage).hostname or "").strip()
    if host:
        return f"https://www.google.com/s2/favicons?domain={host}&sz=256"
    return ""


async def resolve_official_app_icon(software_name: str) -> str:
    """从官方渠道获取 App Icon（优先级：Mac App Store > Setapp > Homebrew 官网图标），不使用 macat.vip 图片。"""
    name = _clean_short_name(software_name)
    if not name:
        return ""
    async with httpx.AsyncClient(
        timeout=8.0,
        follow_redirects=True,
        headers={"User-Agent": DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
    ) as client:
        for fn in (_search_itunes_mac_icon, _search_setapp_icon, _search_homebrew_homepage_icon):
            try:
                icon = await fn(client, name)
                if icon:
                    logger.info(f"[macat_listing] 命中官方图标 ({fn.__name__}) {name} -> {icon[:90]}")
                    return icon
            except Exception as exc:
                logger.debug(f"[macat_listing] {fn.__name__} 获取图标失败 {name}: {exc}")
    return ""


async def _fetch_image_data_uri(url: str) -> str:
    if not url:
        return ""
    if url.startswith("data:image/"):
        return url
    if not url.startswith("http"):
        return ""
    try:
        async with httpx.AsyncClient(
            timeout=12.0,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_UA},
        ) as client:
            resp = await client.get(url)
            if resp.status_code != 200 or not resp.content:
                return ""
            raw_ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if "svg" in raw_ctype or url.lower().split("?")[0].endswith(".svg"):
                b64 = base64.b64encode(resp.content).decode("ascii")
                return f"data:image/svg+xml;base64,{b64}"
            trimmed_bytes, forced_ctype = _trim_icon_margins(resp.content)
            ctype = forced_ctype or raw_ctype or "image/png"
            if not ctype.startswith("image/"):
                ctype = "image/png"
            b64 = base64.b64encode(trimmed_bytes).decode("ascii")
            return f"data:{ctype};base64,{b64}"
    except Exception as exc:
        logger.debug(f"[macat_listing] 拉取图片失败 {url}: {exc}")
        return ""


def _esc(val: str) -> str:
    return html_lib.escape(str(val or ""))


def _doubao_base_css() -> str:
    """1:1 方图（1080×1080）高转化闲鱼商品图视觉风格：淡蓝紫光晕 + 浅灰白底 + 斜切双色底栏。"""
    return """
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      width: 1080px; height: 1080px; overflow: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background: #eff2f8;
      color: #0f172a;
      position: relative;
    }
    .bg-top {
      position: absolute; top: 0; left: 0; right: 0; height: 590px;
      background:
        radial-gradient(ellipse 90% 80% at 15% 15%, rgba(165, 180, 252, 0.55) 0%, rgba(165, 180, 252, 0) 65%),
        radial-gradient(ellipse 80% 75% at 88% 12%, rgba(196, 181, 253, 0.50) 0%, rgba(196, 181, 253, 0) 65%),
        linear-gradient(180deg, #dde4f7 0%, #cfd8f3 58%, #e5eaf6 100%);
    }
    .bg-bottom {
      position: absolute; top: 585px; left: 0; right: 0; bottom: 0;
      background: linear-gradient(180deg, #f3f5fa 0%, #e7ecf5 100%);
    }
    .footer-bar {
      position: absolute; left: 0; right: 0; bottom: 0; height: 158px;
      background: linear-gradient(90deg, #f5dca8 0%, #ecc57d 100%);
      display: flex; align-items: center; justify-content: flex-end;
      padding-right: 48px;
      z-index: 10;
      box-shadow: 0 -8px 28px rgba(15, 23, 42, 0.10);
    }
    .footer-left {
      position: absolute; left: 0; top: -12px; bottom: 0; width: 475px;
      background: linear-gradient(135deg, #16325c 0%, #1d4278 100%);
      clip-path: polygon(0 0, 88% 0, 100% 100%, 0 100%);
      border-top-right-radius: 26px;
      display: flex; flex-direction: column; justify-content: center;
      padding: 10px 0 6px 46px;
      z-index: 12;
      box-shadow: 8px 0 24px rgba(15, 23, 42, 0.18);
    }
    .footer-left-top {
      font-size: 40px; font-weight: 900; color: #fde047;
      line-height: 1.1; letter-spacing: 2px;
      text-shadow: 0 2px 8px rgba(0,0,0,0.25);
    }
    .footer-left-sub {
      font-size: 62px; font-weight: 900; color: #ffffff;
      line-height: 1.12; letter-spacing: 3px; margin-top: 2px;
      text-shadow: 0 3px 10px rgba(0,0,0,0.22);
    }
    .footer-right {
      font-size: 56px; font-weight: 900; color: #991b1b;
      letter-spacing: 2px;
      text-shadow: 0 0 8px rgba(255,255,255,0.92), 0 2px 4px rgba(255,255,255,0.85);
      z-index: 11;
    }
    """


def _render_doubao_poster_1_html(data: dict[str, Any], cover_uri: str) -> str:
    """图 1（1:1 方图首图）：顶部软件名 + 单行简短介绍 + 居中大号图标 + 永久激活 + 左下24小时自动发货 / 右下仅支持Mac系统。"""
    raw_name = _strip_urls(str(data.get("full_name") or data.get("title") or ""))
    raw_tagline = _strip_urls(str(data.get("tagline") or "Mac 专业效率工具"))
    # 去掉副标题可能冗余的括号尾巴，确保单行紧凑清晰
    raw_tagline = re.sub(r"[（(][^）)]*[）)]\s*$", "", raw_tagline).strip() or raw_tagline
    if len(raw_tagline) > 22:
        raw_tagline = raw_tagline[:22].rstrip("，,、 ")

    name = _esc(raw_name)
    tagline = _esc(raw_tagline)

    title_size = 98 if len(raw_name) <= 13 else (82 if len(raw_name) <= 18 else 66)
    sub_size = 42 if len(raw_tagline) <= 16 else 36

    img_block = (
        f'<img src="{cover_uri}" style="width:100%;height:100%;object-fit:contain;border-radius:80px;" />'
        if cover_uri
        else f'<div style="font-size:148px;font-weight:900;color:#1d4e89;">{_esc(raw_name[:2].upper())}</div>'
    )

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{_doubao_base_css()}
    .wrap {{
      position: relative; z-index: 5; height: 922px;
      display: flex; flex-direction: column; align-items: center;
      padding: 54px 56px 24px;
    }}
    .title {{
      font-size: {title_size}px; font-weight: 900; letter-spacing: -1px; line-height: 1.08;
      background: linear-gradient(180deg, #0b1c36 0%, #1d4e89 100%);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
      text-align: center; max-width: 968px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }}
    .subtitle {{
      margin-top: 20px; font-size: {sub_size}px; font-weight: 600; color: #3b2314;
      text-align: center; max-width: 968px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      letter-spacing: 1px;
    }}
    .icon-wrap {{
      margin-top: 44px; width: 440px; height: 440px; border-radius: 96px;
      background: #ffffff;
      box-shadow: 0 28px 64px rgba(15, 23, 42, 0.22), 0 6px 18px rgba(15, 23, 42, 0.10);
      display: flex; align-items: center; justify-content: center; padding: 18px;
    }}
    .badge-row {{
      margin-top: 44px; display: flex; align-items: center; justify-content: center;
    }}
    .badge {{
      display: inline-flex; align-items: center; gap: 14px;
      padding: 14px 48px; border-radius: 999px;
      background: linear-gradient(90deg, #dc2626 0%, #c83e2b 55%, #d97706 100%);
      box-shadow: 0 12px 28px rgba(220, 38, 38, 0.30);
      color: #fffbeb; font-size: 44px; font-weight: 800; letter-spacing: 3px;
    }}
    .badge-check {{
      color: #fde047; font-size: 46px; font-weight: 900; line-height: 1;
    }}
    </style></head><body>
      <div class="bg-top"></div>
      <div class="bg-bottom"></div>
      <div class="wrap">
        <div class="title">{name}</div>
        <div class="subtitle">{tagline}</div>
        <div class="icon-wrap">{img_block}</div>
        <div class="badge-row">
          <div class="badge"><span class="badge-check">✓</span><span>永久激活</span></div>
        </div>
      </div>
      <div class="footer-bar">
        <div class="footer-left">
          <div class="footer-left-top">24小时</div>
          <div class="footer-left-sub">自动发货</div>
        </div>
        <div class="footer-right">仅支持Mac系统</div>
      </div>
    </body></html>"""


def _render_doubao_poster_2_html(data: dict[str, Any], cover_uri: str) -> str:
    """图 2（1:1 方图核心功能图）：顶部小图标 + 「{软件名} 核心功能」 + 4 条全宽精排卡片 + 同款斜切双色底栏。"""
    raw_name = _strip_urls(str(data.get("full_name") or data.get("title") or ""))
    name = _esc(raw_name)
    chip = _esc(data.get("chip_text") or "Intel / Apple M 系列芯片")
    features = (data.get("features") or [])[:4]
    hd_size = 54 if len(raw_name) <= 14 else (46 if len(raw_name) <= 20 else 38)

    icon_block = (
        f'<img src="{cover_uri}" style="width:100%;height:100%;object-fit:contain;border-radius:20px;" />'
        if cover_uri
        else f'<div style="font-size:40px;font-weight:900;color:#1d4e89;">{_esc(raw_name[:2].upper())}</div>'
    )

    cards_html = ""
    for idx, f in enumerate(features, start=1):
        ft = _esc(_strip_urls(f.get("title") or f"核心功能 {idx}"))
        fd = _esc(_strip_urls(f.get("desc") or "")[:44])
        cards_html += f"""
        <div class="card">
          <div class="num">0{idx}</div>
          <div style="flex:1;min-width:0;">
            <div class="c-title">{ft}</div>
            <div class="c-desc">{fd}</div>
          </div>
        </div>"""

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{_doubao_base_css()}
    .wrap {{
      position: relative; z-index: 5; height: 922px;
      display: flex; flex-direction: column;
      padding: 46px 56px 26px;
    }}
    .header {{
      display: flex; align-items: center; gap: 28px; margin-bottom: 30px;
    }}
    .mini-icon {{
      width: 112px; height: 112px; border-radius: 26px; background: #ffffff;
      box-shadow: 0 12px 28px rgba(15, 23, 42, 0.14);
      display: flex; align-items: center; justify-content: center; padding: 8px; flex-shrink: 0;
    }}
    .hd-title {{
      font-size: {hd_size}px; font-weight: 900; line-height: 1.15;
      background: linear-gradient(180deg, #0b1c36 0%, #1d4e89 100%);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent;
    }}
    .hd-sub {{
      font-size: 28px; font-weight: 600; color: #475569; margin-top: 8px;
    }}
    .list {{
      display: flex; flex-direction: column; gap: 22px; flex: 1; justify-content: center;
    }}
    .card {{
      background: rgba(255, 255, 255, 0.92);
      border: 2px solid rgba(255, 255, 255, 0.98);
      border-radius: 26px; padding: 24px 32px;
      box-shadow: 0 12px 30px rgba(15, 23, 42, 0.07);
      display: flex; align-items: center; gap: 26px;
    }}
    .num {{
      width: 68px; height: 68px; border-radius: 20px; flex-shrink: 0;
      background: linear-gradient(135deg, #1d4ed8 0%, #2563eb 100%);
      color: #ffffff; font-size: 30px; font-weight: 900;
      display: flex; align-items: center; justify-content: center;
      box-shadow: 0 8px 18px rgba(37, 99, 235, 0.25);
    }}
    .c-title {{ font-size: 34px; font-weight: 800; color: #0f172a; line-height: 1.2; }}
    .c-desc {{ font-size: 25px; color: #475569; margin-top: 8px; line-height: 1.4; }}
    </style></head><body>
      <div class="bg-top"></div>
      <div class="bg-bottom"></div>
      <div class="wrap">
        <div class="header">
          <div class="mini-icon">{icon_block}</div>
          <div style="min-width:0;">
            <div class="hd-title">{name} 核心功能</div>
            <div class="hd-sub">永久激活安装 · 支持 {chip}</div>
          </div>
        </div>
        <div class="list">{cards_html}</div>
      </div>
      <div class="footer-bar">
        <div class="footer-left">
          <div class="footer-left-top">24小时</div>
          <div class="footer-left-sub">自动发货</div>
        </div>
        <div class="footer-right">仅支持Mac系统</div>
      </div>
    </body></html>"""


def _cleanup_old_posters(base_dir: Path, keep: int = 30) -> None:
    """仅保留最近 keep 批渲染海报，避免长期积累占用磁盘。"""
    try:
        if not base_dir.is_dir():
            return
        batches = sorted(
            (p for p in base_dir.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in batches[keep:]:
            shutil.rmtree(old, ignore_errors=True)
    except Exception as exc:
        logger.debug(f"[macat_listing] 清理历史海报失败: {exc}")


async def render_local_doubao_posters(data: dict[str, Any]) -> list[str]:
    """本地引擎：使用 Playwright 渲染 2 张 1:1 方图（1080×1080）闲鱼商品图。"""
    from playwright.async_api import async_playwright

    static_root = Path(get_settings().static_dir)
    base_dir = static_root / POSTER_SUBDIR
    batch_id = uuid.uuid4().hex[:12]
    out_dir = base_dir / batch_id
    out_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_posters(base_dir)

    cover_uri = await _fetch_image_data_uri(str(data.get("cover_image") or ""))
    html_pages = [
        ("poster_1_main.png", _render_doubao_poster_1_html(data, cover_uri)),
        ("poster_2_features.png", _render_doubao_poster_2_html(data, cover_uri)),
    ]

    urls: list[str] = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(viewport={"width": 1080, "height": 1080}, device_scale_factor=1)
            for filename, html_content in html_pages:
                await page.set_content(html_content, wait_until="load")
                out_path = out_dir / filename
                await page.screenshot(path=str(out_path), type="png")
                urls.append(f"/static/{POSTER_SUBDIR}/{batch_id}/{filename}")
        finally:
            await browser.close()
    return urls


async def render_doubao_seedream_posters(
    data: dict[str, Any],
    *,
    api_key: str,
    model: str = DEFAULT_ARK_MODEL,
    base_url: str = DEFAULT_ARK_BASE_URL,
) -> list[str]:
    """官方引擎：调用火山方舟豆包 Seedream API 生成 2 张 16:9 横版商品图并保存到本地静态目录。"""
    key = (api_key or "").strip()
    if not key:
        raise ValueError("未配置火山方舟豆包 API Key，请先在页面上方填写并保存")

    endpoint = f"{(base_url or DEFAULT_ARK_BASE_URL).rstrip('/')}/images/generations"
    use_model = (model or DEFAULT_ARK_MODEL).strip()
    name = _strip_urls(str(data.get("full_name") or data.get("title") or "Mac 软件"))
    tagline = _strip_urls(str(data.get("tagline") or "Mac 专业效率工具"))
    summary = _strip_urls(str(data.get("summary") or ""))[:55]
    feats = data.get("features") or []
    feat_lines = "；".join(
        f"{_strip_urls(str(f.get('title', '')))}（{_strip_urls(str(f.get('desc', '')))[:18]}）"
        for f in feats[:4]
        if f.get("title")
    )

    prompts = [
        (
            "doubao_1_main.png",
            f"极简高转化1:1正方形电商商品主图，上半部分柔和淡蓝紫色光晕背景，下半部分浅灰白色干净背景，无任何水印与网址。"
            f"顶部居中超大深蓝色粗体主标题“{name}”（不含版本号），紧接下方一行清晰的深色简短介绍“{tagline}”。"
            f"画面正中央放置一个超大号白色圆角方形App图标卡片（带柔和立体阴影）。"
            f"图标正下方居中仅放一个红金渐变圆角胶囊徽章“✓ 永久激活”。"
            f"最底部是一条斜切双色通栏：左下角深海军蓝块内为亮黄色“24小时”加白色粗体“自动发货”，右下角暖金色块内为醒目深红色粗体“仅支持Mac系统”。"
            f"中文文字清晰锐利无错字。",
        ),
        (
            "doubao_2_features.png",
            f"极简高转化1:1正方形软件核心功能介绍图，与主图完全一致的淡蓝紫光晕与浅灰白背景，无水印无网址。"
            f"顶部左侧小号圆角软件图标，标题为深蓝粗体“{name} 核心功能”，副标“永久激活安装”。"
            f"画面中间纵向整齐排列4张白色圆角卡片，每张卡片带蓝色数字序号和清晰中文功能说明：{feat_lines}。"
            f"最底部与主图完全一致的斜切双色通栏：左下深蓝块“24小时自动发货”，右下暖金块“仅支持Mac系统”。"
            f"整体干净清晰无乱码。",
        ),
    ]

    static_root = Path(get_settings().static_dir)
    base_dir = static_root / POSTER_SUBDIR
    batch_id = uuid.uuid4().hex[:12]
    out_dir = base_dir / batch_id
    out_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_old_posters(base_dir)

    urls: list[str] = []
    async with httpx.AsyncClient(timeout=90.0, follow_redirects=True) as client:
        for filename, prompt in prompts:
            body: dict[str, Any] = {
                "model": use_model,
                "prompt": prompt,
                "size": "1024x1024",
                "response_format": "url",
                "watermark": False,
            }
            resp = await client.post(
                endpoint,
                json=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
            if resp.status_code >= 400:
                detail_msg = resp.text[:300]
                raise RuntimeError(f"火山方舟豆包生图失败（HTTP {resp.status_code}）：{detail_msg}")
            payload = resp.json()
            items = payload.get("data") or []
            if not items:
                raise RuntimeError(f"火山方舟未返回图片数据：{payload}")
            first = items[0]
            out_path = out_dir / filename
            if first.get("url"):
                img_resp = await client.get(first["url"])
                img_resp.raise_for_status()
                out_path.write_bytes(img_resp.content)
            elif first.get("b64_json"):
                out_path.write_bytes(base64.b64decode(first["b64_json"]))
            else:
                raise RuntimeError("火山方舟返回项缺少 url / b64_json")
            urls.append(f"/static/{POSTER_SUBDIR}/{batch_id}/{filename}")

    return urls


async def render_listing_posters(
    data: dict[str, Any],
    *,
    engine: str = "local",
    ark_api_key: str = "",
    ark_model: str = DEFAULT_ARK_MODEL,
    ark_base_url: str = DEFAULT_ARK_BASE_URL,
) -> list[str]:
    if engine == "doubao":
        return await render_doubao_seedream_posters(
            data, api_key=ark_api_key, model=ark_model, base_url=ark_base_url
        )
    return await render_local_doubao_posters(data)


async def search_macat_candidates(session: AsyncSession, owner_id: int, keyword: str) -> list[dict[str, str]]:
    cfg = await get_or_create_config(session, owner_id)
    async with MacatClient(
        username=cfg.macat_username,
        password=cfg.macat_password,
        cookie=cfg.macat_cookie or "",
    ) as client:
        return await client.search_posts(keyword, limit=8)


async def generate_listing_kit(
    session: AsyncSession,
    owner_id: int,
    *,
    keyword: str = "",
    post_url: str = "",
    render_images: bool = True,
    image_engine: str = "local",
) -> dict[str, Any]:
    """根据软件名或指定 macat.vip 链接抓取最新信息，生成标准文案与 2 张 16:9 横版商品图。"""
    cfg = await get_or_create_config(session, owner_id)

    async with MacatClient(
        username=cfg.macat_username,
        password=cfg.macat_password,
        cookie=cfg.macat_cookie or "",
    ) as client:
        candidates: list[dict[str, str]] = []
        target_url = (post_url or "").strip()
        if not target_url:
            candidates = await client.search_posts(keyword, limit=8)
            if not candidates:
                return {"success": False, "message": f"在 macat.vip 未找到「{keyword}」相关软件"}
            target_url = candidates[0]["post_url"]

        detail = await client.fetch_software_detail(target_url, auto_relogin=False, include_downloads=False)

    listing = build_listing_copy(detail)
    # App Icon 统一从官方渠道（Mac App Store / Setapp / 软件官网）获取，不使用 macat.vip 站内封面图
    official_icon = await resolve_official_app_icon(listing.get("full_name") or listing.get("title") or "")
    listing["cover_image"] = official_icon
    poster_urls: list[str] = []
    image_error = ""
    if render_images:
        try:
            poster_urls = await render_listing_posters(
                listing,
                engine=image_engine,
                ark_api_key=cfg.ark_api_key or "",
                ark_model=cfg.ark_model or DEFAULT_ARK_MODEL,
                ark_base_url=cfg.ark_base_url or DEFAULT_ARK_BASE_URL,
            )
        except Exception as exc:
            logger.exception(f"[macat_listing] 生成产品图失败(engine={image_engine}): {exc}")
            image_error = str(exc)

    msg = f"已抓取 {listing['full_name']} {listing['version']} 并生成上架素材"
    if image_error:
        msg += f"（图片生成失败：{image_error}）"

    return {
        "success": True,
        "message": msg,
        "data": {
            **listing,
            "posters": poster_urls,
            "image_engine": image_engine,
            "image_error": image_error,
            "candidates": candidates,
        },
    }
