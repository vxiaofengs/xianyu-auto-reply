"""macat.vip 自动登录、软件搜索、版本号与网盘下载链接抓取客户端。"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import Optional
from urllib.parse import quote, urljoin, urlparse

import httpx
from loguru import logger

MACAT_BASE_URL = "https://www.macat.vip"
MACAT_AJAX_URL = f"{MACAT_BASE_URL}/wp-admin/admin-ajax.php"
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

# 已知网盘域名与类型映射
PAN_HOST_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("lanzou", re.compile(r"lanzou[a-z0-9]*\.com", re.I)),
    ("baidu", re.compile(r"pan\.baidu\.com|yun\.baidu\.com", re.I)),
    ("quark", re.compile(r"pan\.quark\.cn", re.I)),
    ("aliyun", re.compile(r"(?:www\.)?(?:aliyundrive|alipan)\.com", re.I)),
    ("123pan", re.compile(r"(?:[a-z0-9.-]*\.)?(?:123pan|123684|123865|123912)\.(?:com|cn)", re.I)),
    ("ctfile", re.compile(r"(?:url\d+\.|t00y\.|ctfile\.)(?:ctfile\.com|com)", re.I)),
    ("189", re.compile(r"cloud\.189\.cn", re.I)),
]

PAN_URL_REGEX = re.compile(
    r"https?://(?:"
    r"[a-z0-9.-]*lanzou[a-z0-9]*\.com"
    r"|pan\.baidu\.com"
    r"|yun\.baidu\.com"
    r"|pan\.quark\.cn"
    r"|(?:www\.)?(?:aliyundrive|alipan)\.com"
    r"|(?:[a-z0-9.-]*\.)?(?:123pan|123684|123865|123912)\.(?:com|cn)"
    r"|url\d+\.ctfile\.com"
    r"|cloud\.189\.cn"
    r")/[^\s\"'<>，。；、）)]+",
    re.I,
)

# 匹配版本号：支持 v4.13.5, 10.0.3, 2026.4, 8.5.5.5752, Pro8.5.5.5752, 1.40.2 等
VERSION_REGEX = re.compile(r"(?<![0-9.])v?(\d+(?:\.\d+){1,3})(?![0-9.])", re.I)

# 搜索时从闲鱼商品标题中剔除的修饰词
TITLE_NOISE_PATTERNS = [
    re.compile(r"for\s*mac", re.I),
    re.compile(r"最新版|中文版|破解版|激活版|永久版|免激活|直装版|汉化版|苹果电脑|mac软件|mac版", re.I),
    re.compile(r"[\(（\[【].*?[\)）\]】]"),
]


@dataclass
class DownloadLink:
    url: str
    pwd: str = ""
    pan_type: str = "other"
    label: str = ""
    real_filename: str = ""
    real_version: str = ""


@dataclass
class MacatRelease:
    post_id: str
    post_url: str
    post_title: str
    version: str
    downloads: list[DownloadLink] = field(default_factory=list)
    needs_login: bool = False


@dataclass
class MacatSoftwareDetail:
    post_id: str
    post_url: str
    post_title: str
    software_name: str
    short_tagline: str
    version: str
    chip_support: str = ""
    min_macos: str = ""
    max_macos: str = ""
    size: str = ""
    language: str = ""
    summary: str = ""
    features: list[dict[str, str]] = field(default_factory=list)
    cover_image: str = ""
    screenshots: list[str] = field(default_factory=list)
    downloads: list[DownloadLink] = field(default_factory=list)
    needs_login: bool = False


def detect_pan_type(url: str) -> str:
    """根据网盘 URL 判断网盘类型。"""
    if not url:
        return "other"
    host = (urlparse(url).hostname or "").lower()
    for pan_type, pattern in PAN_HOST_PATTERNS:
        if pattern.search(host):
            return pan_type
    return "other"


def extract_version(text: str) -> str:
    """从标题或文本中提取主版本号（不含前缀 v）。"""
    if not text:
        return ""
    # 优先匹配带 v 前缀的版本号，避免误把年份/系统号当版本号
    m_v = re.search(r"(?<![0-9.])v(\d+(?:\.\d+){1,3})(?![0-9.])", text, re.I)
    if m_v:
        return m_v.group(1)
    matches = VERSION_REGEX.findall(text)
    return matches[0] if matches else ""


def parse_version_tuple(version: str) -> tuple[int, ...]:
    """将版本号字符串转为整数元组用于大小比较。"""
    if not version:
        return ()
    cleaned = version.strip().lstrip("vV")
    parts = re.findall(r"\d+", cleaned)
    return tuple(int(p) for p in parts)


def is_newer_version(candidate: str, current: str) -> bool:
    """判断 candidate 版本是否严格大于 current 版本。"""
    c_tuple = parse_version_tuple(candidate)
    cur_tuple = parse_version_tuple(current)
    if not c_tuple:
        return False
    if not cur_tuple:
        return True
    max_len = max(len(c_tuple), len(cur_tuple))
    c_pad = c_tuple + (0,) * (max_len - len(c_tuple))
    cur_pad = cur_tuple + (0,) * (max_len - len(cur_tuple))
    return c_pad > cur_pad


def extract_search_keywords(item_title: str) -> list[str]:
    """从商品标题提取候选搜索关键词（按优先级排序）。"""
    if not item_title:
        return []
    text = item_title.strip()
    # 截断版本号及之后的部分，通常软件名在版本号之前
    ver_match = VERSION_REGEX.search(text)
    if ver_match and ver_match.start() >= 2:
        head = text[: ver_match.start()].strip()
    else:
        head = text

    for pat in TITLE_NOISE_PATTERNS:
        head = pat.sub(" ", head)
    head = re.sub(r"[\s_\-|/]+", " ", head).strip()

    candidates: list[str] = []
    if head:
        candidates.append(head)
        # 处理驼峰拼接名，如 AlDentePro -> AlDente Pro, AppCleaner -> App Cleaner
        spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", head).strip()
        if spaced and spaced != head:
            candidates.append(spaced)
        # 若同时含英文和中文（如 "DaVinci 达芬奇"），额外提取纯英文词组
        en_parts = re.findall(r"[A-Za-z][A-Za-z0-9.+-]*", head)
        if en_parts:
            en_name = " ".join(en_parts)
            if en_name not in candidates:
                candidates.append(en_name)
            # 只有首词（如 AlDente、DaVinci）作为兜底
            if len(en_parts) > 1 and len(en_parts[0]) >= 4 and en_parts[0] not in candidates:
                candidates.append(en_parts[0])
            elif len(en_parts) == 1:
                first_word = re.split(r"(?=[A-Z])", en_parts[0])
                first_word = [w for w in first_word if w]
                if len(first_word) > 1 and len(first_word[0]) >= 4 and first_word[0] not in candidates:
                    candidates.append(first_word[0])

    # 去重保序
    seen: set[str] = set()
    result: list[str] = []
    for kw in candidates:
        key = kw.lower()
        if key not in seen and len(kw) >= 2:
            seen.add(key)
            result.append(kw)
    return result


def _normalize_name(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (text or "").lower())


def _score_search_hit(keyword: str, post_title: str) -> float:
    """评估搜索结果标题与目标软件关键词的匹配度（强制英文整词边界，避免 Fork 误匹配 ForkLift）。"""
    kw_clean = (keyword or "").strip().lower()
    title_clean = re.sub(r"^[^\w\u4e00-\u9fff]+", "", (post_title or "").strip()).lower()
    norm_kw = _normalize_name(keyword)
    norm_title = _normalize_name(post_title)
    if not norm_kw or not norm_title:
        return 0.0

    # 英文整词边界正则：要求关键词两侧不能紧邻其他英文字母或数字
    word_pat = re.compile(rf"(?<![a-z0-9]){re.escape(kw_clean)}(?![a-z0-9])", re.I)
    if word_pat.match(title_clean):
        return 100.0
    if word_pat.search(title_clean):
        return 90.0

    # 兼容连写品牌名（如 AlDentePro 匹配 "AlDente Pro ..."）：
    # 把标题开头的 1~3 个英文词拼接后再精确相等比对，避免 Fork 误匹配 ForkLift
    title_words = re.findall(r"[a-z0-9]+", title_clean)
    for n in (2, 3):
        if len(title_words) >= n and "".join(title_words[:n]) == norm_kw:
            return 100.0
    # 若标题任意连续 2~3 个词拼接后精确等于 norm_kw，也视为高分命中
    for n in (2, 3):
        for i in range(max(0, len(title_words) - n + 1)):
            if "".join(title_words[i : i + n]) == norm_kw:
                return 88.0

    # 仅在多词或含中文时允许分词匹配，避免单个短英文词子串误命中
    tokens = [t for t in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", kw_clean) if len(t) >= 2]
    if len(tokens) >= 2:
        matched = sum(
            1
            for t in tokens
            if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", title_clean, re.I)
            or (re.search(r"[\u4e00-\u9fff]", t) and t in title_clean)
        )
        return (matched / len(tokens)) * 70.0
    return 0.0


def _parse_cookie_string(cookie_str: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    if not cookie_str:
        return cookies
    sc = SimpleCookie()
    try:
        sc.load(cookie_str)
        for k, morsel in sc.items():
            cookies[k] = morsel.value
    except Exception:
        for part in cookie_str.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                if k:
                    cookies[k] = v.strip()
    return cookies


def _extract_pwd_from_context(context: str, url: str) -> str:
    """从 URL 参数或周边 HTML 文本中提取网盘密码/提取码。"""
    m_url_pwd = re.search(r"[?&](?:pwd|code|pass|password)=([A-Za-z0-9]{3,12})", url, re.I)
    if m_url_pwd:
        return m_url_pwd.group(1)
    plain = re.sub(r"<[^>]+>", " ", html_lib.unescape(context))
    plain = re.sub(r"\s+", " ", plain)
    for pat in (
        r"(?:提取码|密码|访问码|解压密码|口令)\s*[:：]?\s*([A-Za-z0-9]{3,12})",
        r"data-clipboard-text=[\"']([A-Za-z0-9]{3,12})[\"']",
    ):
        m = re.search(pat, context if "data-clipboard" in pat else plain, re.I)
        if m:
            return m.group(1)
    return ""


async def _probe_single_pan_filename(dl: DownloadLink, *, timeout: float = 8.0) -> str:
    """尝试从网盘公开分享页读取真实文件名（尽力而为，失败返回空字符串）。"""
    if not dl or not dl.url:
        return ""
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": dl.url,
    }
    try:
        if dl.pan_type == "quark":
            m = re.search(r"pan\.quark\.cn/s/([A-Za-z0-9]+)", dl.url)
            if not m:
                return ""
            pwd_id = m.group(1)
            async with httpx.AsyncClient(timeout=timeout, headers=headers) as c:
                r1 = await c.post(
                    "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token?pr=ucpro&fr=pc",
                    json={"pwd_id": pwd_id, "passcode": (dl.pwd or "").strip()},
                )
                if r1.status_code == 200:
                    data = r1.json().get("data") or {}
                    title = str(data.get("title") or "").strip()
                    if title:
                        return title
                    stoken = str(data.get("stoken") or "").strip()
                    if stoken:
                        r2 = await c.get(
                            "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/detail",
                            params={
                                "pr": "ucpro",
                                "fr": "pc",
                                "pwd_id": pwd_id,
                                "stoken": stoken,
                                "pdir_fid": "0",
                                "_page": "1",
                                "_size": "5",
                            },
                        )
                        if r2.status_code == 200:
                            items = (r2.json().get("data") or {}).get("list") or []
                            if items and items[0].get("file_name"):
                                return str(items[0]["file_name"]).strip()
            return ""

        if dl.pan_type == "baidu":
            m = re.search(r"pan\.baidu\.com/s/1?([A-Za-z0-9_-]+)", dl.url)
            if not m:
                return ""
            surl = m.group(1)
            pwd = (dl.pwd or "").strip()
            if not pwd:
                m_pwd = re.search(r"[?&]pwd=([A-Za-z0-9]{3,12})", dl.url, re.I)
                if m_pwd:
                    pwd = m_pwd.group(1)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as c:
                r_init = await c.get(dl.url)
                if pwd:
                    await c.post(
                        f"https://pan.baidu.com/share/verify?surl={surl}",
                        data={"pwd": pwd, "vcode": "", "vcode_str": ""},
                        headers={**headers, "X-Requested-With": "XMLHttpRequest"},
                    )
                    r_page = await c.get(dl.url)
                else:
                    r_page = r_init
                files = re.findall(r'"server_filename"\s*:\s*"([^"]+)"', r_page.text)
                if files:
                    return html_lib.unescape(files[0]).strip()
                t_m = re.search(r"<title[^>]*>(.*?)</title>", r_page.text, re.S | re.I)
                if t_m:
                    title = html_lib.unescape(t_m.group(1)).strip()
                    if "请输入提取码" not in title and "百度网盘" in title:
                        return re.sub(r"[_\-\s]*免费高速下载.*$", "", title).strip()
            return ""

        if dl.pan_type == "123pan":
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as c:
                r = await c.get(dl.url)
                t_m = re.search(r"<title[^>]*>(.*?)</title>", r.text, re.S | re.I)
                if t_m:
                    title = html_lib.unescape(t_m.group(1)).strip()
                    title = re.sub(r"\s*-\s*123云盘.*$", "", title).strip()
                    if title and "123云盘" not in title:
                        return title
            return ""

        if dl.pan_type == "lanzou":
            candidate_urls = [dl.url]
            alt_url = re.sub(r"lanzou[a-z0-9]*\.com", "lanzoux.com", dl.url, flags=re.I)
            if alt_url != dl.url:
                candidate_urls.append(alt_url)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers) as c:
                for target_url in candidate_urls:
                    try:
                        r = await c.get(target_url)
                    except Exception:
                        continue
                    if r.status_code != 200 or not r.text or r.headers.get("x-tengine-error"):
                        continue
                    html = r.text
                    # 带提取码的蓝奏云分享页：提交密码到 ajaxfile.php / ajaxm.php 获取真实文件名 inf
                    pwd = (dl.pwd or "").strip()
                    if pwd:
                        ajax_m = re.search(r"""url\s*:\s*['"]([^'"]*(?:ajaxm|ajaxfile)\.php[^'"]*)['"]""", html)
                        sign_m = re.search(r"var\s+\w+\s*=\s*'([A-Za-z0-9_+/=-]{20,})'", html)
                        kd_m = re.search(r"var\s+kdns\s*=\s*(\d+)", html)
                        if ajax_m and sign_m:
                            ajax_url = urljoin(target_url, ajax_m.group(1))
                            try:
                                r2 = await c.post(
                                    ajax_url,
                                    data={
                                        "action": "downprocess",
                                        "sign": sign_m.group(1),
                                        "p": pwd,
                                        "kd": kd_m.group(1) if kd_m else "1",
                                    },
                                    headers={**headers, "Referer": target_url, "X-Requested-With": "XMLHttpRequest"},
                                )
                                if r2.status_code == 200:
                                    j = r2.json()
                                    if str(j.get("zt")) == "1" and j.get("inf"):
                                        return str(j["inf"]).strip()
                            except Exception:
                                pass
                    # 无密码分享页：直接从页面元素或标题读取文件名
                    for pat in (
                        r'class="(?:b|md|n_box_3fn)"[^>]*>([^<]{3,160})<',
                        r"<title[^>]*>([^<]{3,160})</title>",
                    ):
                        m = re.search(pat, html, re.I)
                        if m:
                            cand = html_lib.unescape(m.group(1)).strip()
                            cand = re.sub(r"\s*[-_]\s*蓝奏云.*$", "", cand).strip()
                            if cand and cand != "文件" and "蓝奏" not in cand:
                                return cand
                    m_file = re.search(r'[^<>"\'/\\]{2,120}\.(?:dmg|zip|pkg|iso|rar|7z)', html, re.I)
                    if m_file:
                        return html_lib.unescape(m_file.group(0)).strip()
            return ""
    except Exception as exc:
        logger.debug(f"[macat] 探测网盘真实文件名失败 ({dl.pan_type} {dl.url}): {exc}")
    return ""


async def enrich_download_links_with_real_versions(downloads: list[DownloadLink]) -> list[DownloadLink]:
    """并发探测网盘链接内的真实文件名与版本号，原地回填 real_filename / real_version。"""
    import asyncio

    targets = [dl for dl in downloads if dl and dl.url and not dl.real_version]
    if not targets:
        return downloads

    filenames = await asyncio.gather(
        *(_probe_single_pan_filename(dl) for dl in targets),
        return_exceptions=True,
    )
    for dl, fname in zip(targets, filenames):
        if isinstance(fname, str) and fname:
            # 去掉文件名中可能夹带的站点标识（如 [www.macat.vip]）
            cleaned = re.sub(r"[\[\(（【][^\]\)）】]*(?:macat|vip|www\.)[^\]\)）】]*[\]\)）】]", "", fname, flags=re.I)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            dl.real_filename = cleaned
            stem = re.sub(r"\.(?:dmg|zip|pkg|iso|rar|7z|tar\.gz|app)$", "", cleaned, flags=re.I).strip()
            ver = extract_version(stem)
            if not ver:
                m_under = re.search(r"(?<![0-9])v?(\d+(?:_\d+){1,3})(?![0-9])", stem, re.I)
                if m_under:
                    ver = m_under.group(1).replace("_", ".")
            dl.real_version = ver
    return downloads


class MacatClient:
    """macat.vip 异步客户端（支持账号密码自动登录、Cookie 复用、搜索与网盘链接解析）。"""

    def __init__(
        self,
        *,
        username: str = "",
        password: str = "",
        cookie: str = "",
        timeout: float = 20.0,
    ) -> None:
        self.username = (username or "").strip()
        self.password = password or ""
        self._cookie_str = (cookie or "").strip()
        self._timeout = timeout
        self._client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": DEFAULT_UA,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
            cookies=_parse_cookie_string(self._cookie_str),
        )
        self.cookie_refreshed = False

    async def __aenter__(self) -> "MacatClient":
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    @property
    def cookie_string(self) -> str:
        # WordPress 登录会为不同 path 设置同名 cookie，直接遍历 cookiejar 避免 httpx.CookieConflict
        dedup: dict[str, str] = {}
        for c in self._client.cookies.jar:
            if c.name and c.value is not None:
                dedup[c.name] = c.value
        return "; ".join(f"{k}={v}" for k, v in dedup.items())

    def has_logged_in_cookie(self) -> bool:
        return any(c.name.startswith("wordpress_logged_in_") for c in self._client.cookies.jar)

    async def login(self) -> tuple[bool, str]:
        """使用账号密码登录 macat.vip（RiPro-v2 admin-ajax user_login）。"""
        if not self.username or not self.password:
            return False, "未配置 macat.vip 账号或密码"

        try:
            resp = await self._client.post(
                MACAT_AJAX_URL,
                data={
                    "action": "user_login",
                    "username": self.username,
                    "password": self.password,
                    "rememberme": "1",
                },
                headers={
                    "Referer": f"{MACAT_BASE_URL}/",
                    "Origin": MACAT_BASE_URL,
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning(f"[macat] 登录请求失败: {exc}")
            return False, f"登录请求异常: {exc}"

        status = data.get("status")
        msg = str(data.get("msg") or "")
        if str(status) == "1":
            self._cookie_str = self.cookie_string
            self.cookie_refreshed = True
            return True, msg or "登录成功"
        return False, msg or f"登录失败（status={status}）"

    async def ensure_logged_in(self) -> tuple[bool, str]:
        """确保当前会话已登录；若无登录 Cookie 则自动用账号密码登录。"""
        if self.has_logged_in_cookie():
            return True, "已复用缓存 Cookie"
        return await self.login()

    async def search_latest_post(self, keywords: list[str]) -> Optional[tuple[str, str, str]]:
        """按候选关键词依次搜索 macat.vip，返回最佳匹配的 (post_id, post_url, post_title)。"""
        best: Optional[tuple[float, tuple[int, ...], str, str, str]] = None

        for kw in keywords:
            url = f"{MACAT_BASE_URL}/?s={quote(kw)}"
            try:
                resp = await self._client.get(url)
                resp.raise_for_status()
                page_html = resp.text
            except Exception as exc:
                logger.warning(f"[macat] 搜索 '{kw}' 失败: {exc}")
                continue

            # 提取文章链接与标题
            hits: dict[str, str] = {}
            for m in re.finditer(
                r'<a[^>]+href="(https://www\.macat\.vip/(\d+)\.html)"[^>]*title="([^"]+)"',
                page_html,
                re.I,
            ):
                post_url, post_id, raw_title = m.group(1), m.group(2), html_lib.unescape(m.group(3)).strip()
                if post_id and raw_title and post_url not in hits:
                    hits[post_url] = raw_title

            if not hits:
                for m in re.finditer(
                    r'<a[^>]+href="(https://www\.macat\.vip/(\d+)\.html)"[^>]*>([^<]{4,200})</a>',
                    page_html,
                    re.I,
                ):
                    post_url, post_id, raw_title = m.group(1), m.group(2), html_lib.unescape(m.group(3)).strip()
                    if post_id and raw_title and post_url not in hits:
                        hits[post_url] = raw_title

            for post_url, post_title in hits.items():
                score = _score_search_hit(kw, post_title)
                if score < 50.0:
                    continue
                ver = extract_version(post_title)
                ver_tuple = parse_version_tuple(ver)
                post_id_m = re.search(r"/(\d+)\.html", post_url)
                post_id = post_id_m.group(1) if post_id_m else ""
                candidate = (score, ver_tuple, post_id, post_url, post_title)
                if best is None or (candidate[0], candidate[1], int(post_id or 0)) > (
                    best[0],
                    best[1],
                    int(best[2] or 0),
                ):
                    best = candidate

            # 如果首个关键词已有高分命中（标题前缀直接匹配），不再无谓多搜
            if best is not None and best[0] >= 100.0:
                break

        if best is None:
            return None
        return best[2], best[3], best[4]

    async def _resolve_redirect_url(self, href: str, referer: str) -> str:
        """若下载按钮是站内跳转链接（如 /go?post_id=...），追踪拿到最终网盘地址。"""
        full_url = urljoin(MACAT_BASE_URL, html_lib.unescape(href))
        if PAN_URL_REGEX.search(full_url):
            return full_url
        parsed = urlparse(full_url)
        if parsed.hostname and "macat.vip" not in parsed.hostname:
            return full_url
        try:
            resp = await self._client.get(
                full_url,
                headers={"Referer": referer},
                follow_redirects=False,
            )
            loc = resp.headers.get("location") or ""
            if loc:
                resolved = urljoin(full_url, loc)
                if PAN_URL_REGEX.search(resolved) or "macat.vip" not in (urlparse(resolved).hostname or ""):
                    return resolved
            if resp.status_code == 200 and resp.text:
                m = PAN_URL_REGEX.search(resp.text)
                if m:
                    return m.group(0)
        except Exception as exc:
            logger.debug(f"[macat] 追踪跳转链接失败 {full_url}: {exc}")
        return ""

    async def _extract_downloads_from_html(self, fragment: str, page_url: str) -> list[DownloadLink]:
        """从下载卡片 HTML 中解析所有网盘下载链接和提取码。"""
        results: list[DownloadLink] = []
        seen_urls: set[str] = set()

        # 1. 先检查所有 <a> 标签（含直接网盘链接和站内跳转链接）
        for m in re.finditer(r'<a\b([^>]+href=["\']([^"\']+)["\'][^>]*)>(.*?)</a>', fragment, re.I | re.S):
            attrs, href, inner = m.group(1), html_lib.unescape(m.group(2)).strip(), m.group(3)
            label = re.sub(r"<[^>]+>", "", html_lib.unescape(inner)).strip()
            ctx_start = max(0, m.start() - 120)
            ctx_end = min(len(fragment), m.end() + 260)
            context = fragment[ctx_start:ctx_end]

            # 跳过安装指引等文章内链
            if re.search(r"macat\.vip/\d+\.html", href, re.I) or "lizhi.shop" in href or "r-g.io" in href:
                continue

            resolved = ""
            if PAN_URL_REGEX.search(href):
                resolved = PAN_URL_REGEX.search(href).group(0)
            elif any(k in href.lower() for k in ("down", "go?", "goto", "redirect", "download")) or (
                any(k in (attrs + label).lower() for k in ("down", "下载", "网盘", "蓝奏", "百度", "夸克"))
                and "macat.vip" in urljoin(MACAT_BASE_URL, href)
                and not href.startswith("#")
                and "javascript:" not in href.lower()
            ):
                resolved = await self._resolve_redirect_url(href, page_url)

            if not resolved or resolved in seen_urls:
                continue
            pan_type = detect_pan_type(resolved)
            # 仅收录识别到的网盘链接或明确标记为下载链接的地址
            if pan_type == "other" and not any(k in label for k in ("下载", "网盘", "直链")):
                continue
            pwd = _extract_pwd_from_context(context, resolved)
            seen_urls.add(resolved)
            results.append(DownloadLink(url=resolved, pwd=pwd, pan_type=pan_type, label=label))

        # 2. 兜底扫描纯文本中的网盘链接
        for m in PAN_URL_REGEX.finditer(fragment):
            url = m.group(0).rstrip(".,;\"'<>）)")
            if url in seen_urls:
                continue
            ctx = fragment[max(0, m.start() - 60) : min(len(fragment), m.end() + 180)]
            pwd = _extract_pwd_from_context(ctx, url)
            seen_urls.add(url)
            results.append(DownloadLink(url=url, pwd=pwd, pan_type=detect_pan_type(url)))

        return results

    async def _extract_page_downloads(
        self, page_html: str, post_id: str, post_url: str, *, include_entry_fallback: bool = False
    ) -> tuple[list[DownloadLink], bool]:
        """从详情页侧边栏及异步接口提取并去重网盘下载链接，返回 (downloads, ajax_needs_login)。"""
        fragments: list[str] = []
        ajax_needs_login: Optional[bool] = None
        widget_m = re.search(
            r'<div[^>]+class="[^"]*ripro-v2-widget-shop-down[^"]*"[^>]*>([\s\S]{0,6000}?)</div>\s*<div[^>]+id="custom_html',
            page_html,
            re.I,
        )
        if widget_m:
            fragments.append(widget_m.group(1))

        if post_id and ("async-shop-down" in page_html or not fragments):
            try:
                ajax_resp = await self._client.post(
                    MACAT_AJAX_URL,
                    data={"action": "get_async_shop_down", "post_id": post_id},
                    headers={
                        "Referer": post_url,
                        "Origin": MACAT_BASE_URL,
                        "X-Requested-With": "XMLHttpRequest",
                    },
                )
                if ajax_resp.status_code == 200 and ajax_resp.text.strip():
                    fragments.append(ajax_resp.text)
                    if "登录后下载" in ajax_resp.text:
                        ajax_needs_login = True
                    elif PAN_URL_REGEX.search(ajax_resp.text) or "go?" in ajax_resp.text or "down" in ajax_resp.text:
                        ajax_needs_login = False
            except Exception as exc:
                logger.debug(f"[macat] get_async_shop_down 失败 post_id={post_id}: {exc}")

        downloads: list[DownloadLink] = []
        for frag in fragments:
            downloads.extend(await self._extract_downloads_from_html(frag, post_url))

        if include_entry_fallback and not downloads:
            entry_m = re.search(r'<div[^>]+class="[^"]*entry-content[^"]*"[^>]*>([\s\S]{0,40000})', page_html, re.I)
            if entry_m:
                downloads.extend(await self._extract_downloads_from_html(entry_m.group(1), post_url))

        deduped: list[DownloadLink] = []
        seen: set[str] = set()
        for dl in downloads:
            if dl.url not in seen:
                seen.add(dl.url)
                deduped.append(dl)
        return deduped, bool(ajax_needs_login)

    async def fetch_release(self, post_url: str, *, auto_relogin: bool = True) -> MacatRelease:
        """抓取指定 macat.vip 文章的最新版本号与下载链接。"""
        post_id_m = re.search(r"/(\d+)\.html", post_url)
        post_id = post_id_m.group(1) if post_id_m else ""

        resp = await self._client.get(post_url)
        resp.raise_for_status()
        page_html = resp.text

        needs_login = "登录后下载" in page_html or 'class="btn btn-block btn-primary mb-3 login-btn"' in page_html
        if needs_login and auto_relogin and self.username and self.password:
            ok, msg = await self.login()
            if ok:
                resp = await self._client.get(post_url)
                resp.raise_for_status()
                page_html = resp.text
                needs_login = "登录后下载" in page_html
            else:
                logger.warning(f"[macat] 自动登录失败: {msg}")

        h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.S | re.I)
        post_title = re.sub(r"<[^>]+>", "", html_lib.unescape(h1_m.group(1))).strip() if h1_m else ""
        version = extract_version(post_title)

        deduped, ajax_needs_login = await self._extract_page_downloads(
            page_html, post_id, post_url, include_entry_fallback=True
        )
        return MacatRelease(
            post_id=post_id,
            post_url=post_url,
            post_title=post_title,
            version=version,
            downloads=deduped,
            needs_login=(needs_login or ajax_needs_login) and not deduped,
        )

    async def search_posts(self, keyword: str, *, limit: int = 8) -> list[dict[str, str]]:
        """搜索 macat.vip 并返回前 N 条候选文章列表（供用户选择或自动取最优）。"""
        kw = (keyword or "").strip()
        if not kw:
            return []
        url = f"{MACAT_BASE_URL}/?s={quote(kw)}"
        resp = await self._client.get(url)
        resp.raise_for_status()
        page_html = resp.text

        hits: dict[str, tuple[str, str]] = {}
        for pat in (
            r'<a[^>]+href="(https://www\.macat\.vip/(\d+)\.html)"[^>]*title="([^"]+)"',
            r'<a[^>]+href="(https://www\.macat\.vip/(\d+)\.html)"[^>]*>([^<]{4,200})</a>',
        ):
            for m in re.finditer(pat, page_html, re.I):
                post_url, post_id, raw_title = m.group(1), m.group(2), html_lib.unescape(m.group(3)).strip()
                if post_id and raw_title and post_url not in hits:
                    hits[post_url] = (post_id, raw_title)

        scored: list[tuple[float, tuple[int, ...], int, dict[str, str]]] = []
        for post_url, (post_id, post_title) in hits.items():
            score = _score_search_hit(kw, post_title)
            ver = extract_version(post_title)
            scored.append(
                (
                    score,
                    parse_version_tuple(ver),
                    int(post_id) if post_id.isdigit() else 0,
                    {
                        "post_id": post_id,
                        "post_url": post_url,
                        "post_title": post_title,
                        "version": ver,
                    },
                )
            )
        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        return [item[3] for item in scored[:limit]]

    async def fetch_software_detail(
        self, post_url: str, *, auto_relogin: bool = True, include_downloads: bool = True
    ) -> MacatSoftwareDetail:
        """抓取 macat.vip 软件详情页的完整文案素材（名称、版本、兼容信息、简介、亮点、截图、网盘链接）。"""
        post_id_m = re.search(r"/(\d+)\.html", post_url)
        post_id = post_id_m.group(1) if post_id_m else ""

        resp = await self._client.get(post_url)
        resp.raise_for_status()
        page_html = resp.text

        needs_login = "登录后下载" in page_html or 'class="btn btn-block btn-primary mb-3 login-btn"' in page_html
        if needs_login and auto_relogin and self.username and self.password:
            ok, _ = await self.login()
            if ok:
                resp = await self._client.get(post_url)
                resp.raise_for_status()
                page_html = resp.text
                needs_login = "登录后下载" in page_html

        h1_m = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.S | re.I)
        post_title = re.sub(r"<[^>]+>", "", html_lib.unescape(h1_m.group(1))).strip() if h1_m else ""
        version = extract_version(post_title)

        # 从标题拆出软件名与一句话副标题
        clean_title = re.sub(r"^[^\w\u4e00-\u9fff]+", "", post_title).strip()
        ver_m = VERSION_REGEX.search(clean_title)
        if ver_m and ver_m.start() >= 2:
            raw_name = clean_title[: ver_m.start()].strip()
            tail = clean_title[ver_m.end() :].strip()
        else:
            raw_name = clean_title
            tail = ""
        software_name = re.sub(r"\s+for\s*mac$", "", raw_name, flags=re.I).strip()
        tail = re.sub(r"^[\(（]\d+[\)）]\s*", "", tail)
        tail = re.sub(r"\b(?:fix\d*|beta\d*|rc\d*)\b", "", tail, flags=re.I)
        tail = re.sub(r"中文破解版|英文破解版|中文激活版|汉化破解版|中文直装版|破解版|激活版|直装版|开源版", "", tail)
        short_tagline = re.sub(r"\s+", " ", tail).strip(" -—/|")

        # 解析侧边栏兼容信息（仅取 <ul class="infos"> 内部）
        chip_support = ""
        min_macos = ""
        max_macos_num = 0
        size = ""
        language = ""
        infos_m = re.search(r'<ul[^>]+class="infos"[^>]*>([\s\S]{0,4000}?)</ul>', page_html, re.I)
        if infos_m:
            for k_raw, v_raw in re.findall(
                r'<li>\s*<p class="data-label">(.*?)</p>\s*<p class="info">(.*?)</p>\s*</li>',
                infos_m.group(1),
                re.S | re.I,
            ):
                k = re.sub(r"<[^>]+>", "", html_lib.unescape(k_raw)).strip()
                v = re.sub(r"<[^>]+>", "", html_lib.unescape(v_raw)).strip()
                if "芯片" in k:
                    chip_support = v
                elif "最低适配" in k:
                    m_min = re.search(r"(\d+(?:\.\d+)?)", v)
                    if m_min:
                        min_macos = m_min.group(1)
                elif "兼容" in k and "系统" in k and ("✅" in v or "支持" in v):
                    m_sys = re.search(r"(\d+)", k)
                    if m_sys:
                        max_macos_num = max(max_macos_num, int(m_sys.group(1)))
                elif "大小" in k:
                    size = v
                elif "语言" in k:
                    language = v

        # 封面图
        cover_image = ""
        hero_m = re.search(r'class="col-lg-4 img-box"[\s\S]{0,800}?(?:data-src|src)="(https?://[^"]+)"', page_html, re.I)
        if hero_m:
            cover_image = html_lib.unescape(hero_m.group(1)).strip()

        # 正文提取：简介、功能亮点与截图（剔除广告/安装命令行/脚本）
        summary = ""
        features: list[dict[str, str]] = []
        screenshots: list[str] = []
        entry_m = re.search(r'<div[^>]+class="[^"]*entry-content[^"]*"[^>]*>([\s\S]{0,45000})', page_html, re.I)
        if entry_m:
            body_html = entry_m.group(1)
            # 截断脚本/评论/相关文章
            body_html = re.split(r'<div[^>]+class="[^"]*(?:websitebox|entry-footer|related-posts)[^"]*"', body_html, maxsplit=1)[0]
            body_html = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", body_html, flags=re.I)

            # 提取正文截图（排除广告域名与小图标）
            raw_imgs = re.findall(r'(?:data-src|src)="(https?://[^"]+\.(?:png|jpg|jpeg|webp)(?:\?[^"]*)?)"', body_html, re.I)
            for u in dict.fromkeys(raw_imgs):
                u_clean = html_lib.unescape(u).strip()
                if any(bad in u_clean.lower() for bad in ("meituan.net", "lizhi.shop", "avatar", "qrcode", "gif")):
                    continue
                if u_clean != cover_image:
                    screenshots.append(u_clean)
                if len(screenshots) >= 6:
                    break

            # 按段落抽取干净文本
            plain = re.sub(r"<br\s*/?>|</p>|</li>|</h[1-6]>|</div>", "\n", body_html, flags=re.I)
            plain = re.sub(r"<[^>]+>", "", html_lib.unescape(plain))
            noise_kws = (
                "荔枝数码", "软购商城", "正版购买", "正版只需要", "优惠减免", "AD广告",
                "sudo ", "xattr", "com.apple.quarantine", "防盗版", "盗版弹窗", "如何关掉",
                "文件路径", "/private/var", "/Users/", "免费试用已结束", "联系站长", "QQ：",
                "破解版本", "弹窗", "报损坏", "等我修复", "打开终端", "阻止传入流量",
            )
            clean_lines: list[str] = []
            for ln in plain.splitlines():
                s = re.sub(r"\s+", " ", ln).strip()
                if not s or len(s) < 4:
                    continue
                if any(nk in s for nk in noise_kws):
                    continue
                if s in ("应用介绍", "应用截图", "软件介绍", "功能特色", "软件特色", "功能介绍", "更新日志", "安装方法"):
                    continue
                s = re.sub(r"^(?:今天)?马克喵(?:搜集到的|分享的)?\s*", "", s)
                clean_lines.append(s)

            # 找第一段较长的描述作为核心简介
            for ln in clean_lines:
                if len(ln) >= 24 and not ln.startswith("注意"):
                    summary = ln
                    break
            if not summary and clean_lines:
                summary = clean_lines[0]

            # 提取「短标题 + 下一行说明」形式的功能亮点（排除疑问句 FAQ）
            i = 0
            while i < len(clean_lines) - 1 and len(features) < 4:
                cur = clean_lines[i]
                nxt = clean_lines[i + 1]
                if (
                    2 <= len(cur) <= 18
                    and not cur.endswith(("？", "?"))
                    and len(nxt) >= 12
                    and cur != summary
                    and nxt != summary
                ):
                    if not re.match(r"^\d+[\.、]", cur):
                        features.append({"title": cur.rstrip("：:"), "desc": nxt[:80]})
                        i += 2
                        continue
                i += 1

        dedup_dl: list[DownloadLink] = []
        ajax_needs_login = False
        if include_downloads:
            dedup_dl, ajax_needs_login = await self._extract_page_downloads(page_html, post_id, post_url)

        return MacatSoftwareDetail(
            post_id=post_id,
            post_url=post_url,
            post_title=post_title,
            software_name=software_name or post_title,
            short_tagline=short_tagline,
            version=version,
            chip_support=chip_support,
            min_macos=min_macos,
            max_macos=str(max_macos_num) if max_macos_num else "",
            size=size,
            language=language,
            summary=summary,
            features=features,
            cover_image=cover_image,
            screenshots=screenshots,
            downloads=dedup_dl,
            needs_login=(needs_login or ajax_needs_login) and not dedup_dl,
        )
