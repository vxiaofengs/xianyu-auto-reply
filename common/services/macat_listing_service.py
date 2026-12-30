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


async def _fetch_image_data_uri(url: str) -> str:
    if not url or not url.startswith("http"):
        return ""
    try:
        async with httpx.AsyncClient(
            timeout=12.0,
            follow_redirects=True,
            headers={"User-Agent": DEFAULT_UA, "Referer": "https://www.macat.vip/"},
        ) as client:
            resp = await client.get(url)
            if resp.status_code != 200 or not resp.content:
                return ""
            trimmed_bytes, forced_ctype = _trim_icon_margins(resp.content)
            ctype = forced_ctype or resp.headers.get("content-type", "image/png").split(";")[0].strip()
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
    """1:1 复刻豆包 16:9 横版极简浅灰白磨砂 + 绿蓝渐变横条视觉风格。"""
    return """
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      width: 1920px; height: 1080px; overflow: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      background: linear-gradient(135deg, #e7ebf2 0%, #f5f7fb 46%, #e4e9f2 100%);
      color: #111827;
      position: relative;
    }
    .soft-glow-1 {
      position: absolute; width: 920px; height: 920px; border-radius: 50%;
      background: radial-gradient(circle, rgba(255,255,255,0.9) 0%, rgba(255,255,255,0) 68%);
      top: -280px; left: -120px;
    }
    .soft-glow-2 {
      position: absolute; width: 820px; height: 820px; border-radius: 50%;
      background: radial-gradient(circle, rgba(56,189,248,0.12) 0%, rgba(56,189,248,0) 70%);
      bottom: -240px; right: -120px;
    }
    /* 右侧极淡抽象 macOS 窗口/开关几何装饰 */
    .deco-win-top {
      position: absolute; top: 82px; right: 108px; width: 320px; height: 118px;
      border-radius: 26px; background: rgba(255,255,255,0.45);
      border: 2px solid rgba(255,255,255,0.75);
      box-shadow: 0 18px 40px rgba(15,23,42,0.05);
      padding: 24px 28px;
    }
    .deco-bar-teal {
      width: 140px; height: 18px; border-radius: 999px;
      background: linear-gradient(90deg, rgba(45,176,178,0.45), rgba(56,189,248,0.28));
      margin-bottom: 18px;
    }
    .deco-bar-gray {
      width: 220px; height: 14px; border-radius: 999px;
      background: rgba(148,163,184,0.22);
    }
    .deco-win-bot {
      position: absolute; bottom: 158px; right: 92px; width: 360px; height: 190px;
      border-radius: 28px; background: rgba(255,255,255,0.42);
      border: 2px solid rgba(255,255,255,0.72);
      box-shadow: 0 18px 40px rgba(15,23,42,0.05);
      padding: 28px 32px;
    }
    .deco-pill {
      position: absolute; bottom: 205px; left: 820px; width: 320px; height: 64px;
      border-radius: 999px; background: rgba(255,255,255,0.52);
      border: 2px solid rgba(255,255,255,0.8);
      box-shadow: 0 12px 28px rgba(15,23,42,0.06);
      display: flex; align-items: center; padding: 8px;
    }
    .deco-pill-knob {
      width: 118px; height: 48px; border-radius: 999px;
      background: linear-gradient(90deg, rgba(148,163,184,0.38), rgba(203,213,225,0.28));
    }
    .bottom-banner {
      position: absolute; left: 0; right: 0; bottom: 0; height: 148px;
      background: linear-gradient(90deg, #4eb849 0%, #3aa87c 50%, #2d9fb6 100%);
      display: flex; align-items: center; justify-content: center;
      color: #ffffff; font-size: 62px; font-weight: 700; letter-spacing: 3px;
      box-shadow: 0 -10px 30px rgba(45,159,182,0.18);
      z-index: 5;
    }
    """


def _render_doubao_poster_1_html(data: dict[str, Any], cover_uri: str) -> str:
    """图 1（16:9 横版主图）：左侧大号圆角白底官方图标 + 右侧纯黑大标题与简介 + 底部绿蓝渐变「24小时自动发货」。"""
    name = _esc(_strip_urls(data.get("full_name") or data.get("title") or ""))
    tagline = _esc(_strip_urls(data.get("tagline") or "Mac 专业效率工具"))
    summary = _esc(_strip_urls(data.get("summary") or "")[:68])

    # 根据软件名长度动态微调标题字号，保证单行或紧凑展示不溢出
    raw_len = len(str(data.get("full_name") or ""))
    title_size = 96 if raw_len <= 16 else (82 if raw_len <= 24 else 68)

    img_block = (
        f'<img src="{cover_uri}" style="width:100%;height:100%;object-fit:contain;border-radius:64px;" />'
        if cover_uri
        else f'<div style="font-size:148px;font-weight:800;color:#2d9fb6;">{_esc(name[:2].upper())}</div>'
    )

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{_doubao_base_css()}
    .main {{
      position: relative; z-index: 3; height: 932px;
      padding: 0 140px; display: flex; align-items: center; gap: 112px;
    }}
    .icon-card {{
      width: 490px; height: 490px; flex-shrink: 0; border-radius: 100px;
      background: #ffffff;
      box-shadow: 0 32px 72px rgba(15,23,42,0.14), 0 4px 16px rgba(15,23,42,0.06);
      display: flex; align-items: center; justify-content: center; padding: 22px;
    }}
    .copy {{ flex: 1; min-width: 0; padding-bottom: 40px; }}
    .title {{
      font-size: {title_size}px; font-weight: 800; color: #0f172a;
      line-height: 1.12; letter-spacing: -1.5px;
    }}
    .tagline {{
      font-size: 46px; font-weight: 700; color: #1f2937;
      margin-top: 26px; line-height: 1.3;
    }}
    .desc {{
      font-size: 34px; font-weight: 400; color: #374151;
      margin-top: 30px; line-height: 1.62; max-width: 860px;
    }}
    </style></head><body>
      <div class="soft-glow-1"></div>
      <div class="soft-glow-2"></div>
      <div class="deco-win-top"><div class="deco-bar-teal"></div><div class="deco-bar-gray"></div></div>
      <div class="deco-pill"><div class="deco-pill-knob"></div></div>
      <div class="deco-win-bot"><div class="deco-bar-teal" style="width:200px;"></div><div class="deco-bar-gray" style="width:270px;margin-bottom:16px;"></div><div class="deco-bar-gray" style="width:190px;"></div></div>

      <div class="main">
        <div class="icon-card">{img_block}</div>
        <div class="copy">
          <div class="title">{name}</div>
          <div class="tagline">{tagline}</div>
          <div class="desc">{summary}</div>
        </div>
      </div>

      <div class="bottom-banner">24小时自动发货</div>
    </body></html>"""


def _render_doubao_poster_2_html(data: dict[str, Any], cover_uri: str) -> str:
    """图 2（16:9 横版功能介绍图）：顶部小图标 + 「{软件名} 功能介绍」 + 2x2 白底功能卡片 + 与首图一致的底部 24小时自动发货 横条。"""
    name = _esc(_strip_urls(data.get("full_name") or data.get("title") or ""))
    features = (data.get("features") or [])[:4]

    icon_block = (
        f'<img src="{cover_uri}" style="width:100%;height:100%;object-fit:contain;border-radius:20px;" />'
        if cover_uri
        else f'<div style="font-size:42px;font-weight:800;color:#2d9fb6;">{_esc(name[:2].upper())}</div>'
    )

    cards_html = ""
    for idx, f in enumerate(features, start=1):
        ft = _esc(_strip_urls(f.get("title") or f"核心功能 {idx}"))
        fd = _esc(_strip_urls(f.get("desc") or "")[:64])
        cards_html += f"""
        <div class="feat-card">
          <div class="feat-num">0{idx}</div>
          <div style="flex:1;min-width:0;">
            <div class="feat-title">{ft}</div>
            <div class="feat-desc">{fd}</div>
          </div>
        </div>"""

    return f"""<!doctype html><html><head><meta charset="utf-8"><style>{_doubao_base_css()}
    .page {{
      position: relative; z-index: 3; height: 932px;
      padding: 58px 110px 40px; display: flex; flex-direction: column; justify-content: space-between;
    }}
    .header {{ display: flex; align-items: center; gap: 36px; }}
    .mini-icon {{
      width: 132px; height: 132px; border-radius: 30px; background: #ffffff;
      box-shadow: 0 14px 32px rgba(15,23,42,0.12);
      display: flex; align-items: center; justify-content: center; padding: 8px; flex-shrink: 0;
    }}
    .hd-title {{ font-size: 68px; font-weight: 800; color: #0f172a; line-height: 1.15; }}
    .hd-sub {{ font-size: 30px; color: #475569; margin-top: 12px; font-weight: 500; }}
    .grid {{
      display: grid; grid-template-columns: repeat(2, 1fr); gap: 34px;
      flex: 1; align-content: center; margin-top: 16px;
    }}
    .feat-card {{
      background: rgba(255,255,255,0.88);
      border: 2px solid rgba(255,255,255,0.98);
      border-radius: 30px; padding: 38px 42px;
      box-shadow: 0 18px 42px rgba(15,23,42,0.07);
      display: flex; align-items: flex-start; gap: 28px;
    }}
    .feat-num {{
      width: 76px; height: 76px; border-radius: 22px; flex-shrink: 0;
      background: linear-gradient(135deg, #4eb849 0%, #2d9fb6 100%);
      color: #ffffff; font-size: 32px; font-weight: 800;
      display: flex; align-items: center; justify-content: center;
      box-shadow: 0 10px 22px rgba(45,159,182,0.25);
    }}
    .feat-title {{ font-size: 36px; font-weight: 800; color: #111827; line-height: 1.25; }}
    .feat-desc {{ font-size: 26px; color: #4b5563; margin-top: 14px; line-height: 1.55; }}
    </style></head><body>
      <div class="soft-glow-1"></div>
      <div class="soft-glow-2"></div>
      <div class="page">
        <div class="header">
          <div class="mini-icon">{icon_block}</div>
          <div>
            <div class="hd-title">{name} 功能介绍</div>
            <div class="hd-sub">专为 macOS 打造的高效工具 · 永久激活安装</div>
          </div>
        </div>
        <div class="grid">{cards_html}</div>
      </div>
      <div class="bottom-banner">24小时自动发货</div>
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
    """本地引擎：使用 Playwright 渲染 2 张 1:1 豆包同款 1920x1080 横版商品图。"""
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
            page = await browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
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
            f"极简高级感16:9横版电商商品主图，浅灰白色柔和磨砂质感背景，点缀极淡的半透明玻璃光斑与抽象macOS窗口线条。"
            f"画面左侧居中放置一个大号白色圆角方形App图标卡片（带柔和阴影），画面右侧排版清晰工整的黑色粗体主标题“{name}”，"
            f"下方深灰色副标题“{tagline}”，再下方两行简洁说明文字“{summary}”。"
            f"画面最底部是一整条从草绿色平滑渐变到青蓝色的通栏横条，横条正中间是清晰的白色大字“24小时自动发货”。"
            f"整体干净克制、苹果极简商务风、中文文字清晰锐利无错字。",
        ),
        (
            "doubao_2_features.png",
            f"极简高级感16:9横版软件功能介绍图，浅灰白色柔和磨砂质感背景，与主图风格完全一致。"
            f"顶部左侧有小号圆角软件图标，标题为清晰黑色粗体“{name} 功能介绍”，"
            f"画面中间整齐排列2x2共4张白色圆角毛玻璃卡片，每张卡片带绿蓝渐变数字序号和清晰中文功能说明：{feat_lines}。"
            f"底部是与主图一致的草绿到青蓝渐变通栏横条，正中间是清晰的白色大字“24小时自动发货”。"
            f"整体排版留白舒适、苹果极简风格、文字清晰无乱码。",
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
                "size": "1280x720",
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
