"""B 站视频解析、WBI 签名、原生 CC/AI 字幕提取、音频流解析与扫码登录模块。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import qrcode

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

BV_PATTERN = re.compile(r"(BV[0-9A-Za-z]{10})")
AV_PATTERN = re.compile(r"(?:^|[^A-Za-z0-9])av(\d+)", re.IGNORECASE)
B23_PATTERN = re.compile(r"https?://(?:b23\.tv|bili2233\.cn)/[0-9A-Za-z]+", re.IGNORECASE)
PAGE_PATTERN = re.compile(r"[?&]p=(\d+)", re.IGNORECASE)
SPACE_UID_PATTERN = re.compile(r"space\.bilibili\.com/(\d+)", re.IGNORECASE)
EXPLICIT_UID_PATTERN = re.compile(r"^(?:uid|mid)\s*[:：]?\s*(\d+)$", re.IGNORECASE)


class BilibiliError(Exception):
    """B 站接口调用或解析异常。"""


@dataclass
class VideoPage:
    page: int
    cid: int
    part: str
    duration: int


@dataclass
class VideoInfo:
    bvid: str
    aid: int
    cid: int
    page: int
    title: str
    owner_name: str
    owner_mid: int
    pic: str
    desc: str
    duration: int
    pubdate: int
    url: str
    pages: list[VideoPage] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "bvid": self.bvid,
            "aid": self.aid,
            "cid": self.cid,
            "page": self.page,
            "title": self.title,
            "owner_name": self.owner_name,
            "owner_mid": self.owner_mid,
            "pic": self.pic,
            "desc": self.desc,
            "duration": self.duration,
            "pubdate": self.pubdate,
            "url": self.url,
            "pages": [
                {"page": p.page, "cid": p.cid, "part": p.part, "duration": p.duration}
                for p in self.pages
            ],
        }


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
    """解析用户输入的 Cookie 字符串或裸 SESSDATA。"""
    raw = (cookie_str or "").strip()
    if not raw:
        return {}
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()

    # 若用户仅粘贴了裸 SESSDATA 值（不含 '='）
    if "=" not in raw:
        return {"SESSDATA": raw}

    cookies: dict[str, str] = {}
    for item in raw.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


def build_cookie_string(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)


class BilibiliClient:
    """B 站 API 客户端（支持 WBI 签名、匿名 buvid3 补全与登录态管理）。"""

    _wbi_cache: tuple[str, str, float] | None = None
    _guest_buvid: tuple[str, str, float] | None = None

    def __init__(self, cookie_str: str = "", timeout: float = 20.0):
        self.cookies = parse_cookie_string(cookie_str)
        self.timeout = timeout

    def _headers(self, referer: str = "https://www.bilibili.com/") -> dict[str, str]:
        return {
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }

    def _ensure_buvid(self) -> None:
        """确保请求携带 buvid3/buvid4，降低风控拦截概率。"""
        if "buvid3" in self.cookies:
            return
        now = time.time()
        if BilibiliClient._guest_buvid and now - BilibiliClient._guest_buvid[2] < 3600:
            b3, b4, _ = BilibiliClient._guest_buvid
            self.cookies["buvid3"] = b3
            if b4:
                self.cookies["buvid4"] = b4
            return
        try:
            with httpx.Client(timeout=10.0, headers=self._headers()) as spi_client:
                resp = spi_client.get("https://api.bilibili.com/x/frontend/finger/spi")
                data = resp.json().get("data") or {}
            b3 = data.get("b_3", "")
            b4 = data.get("b_4", "")
            if b3:
                BilibiliClient._guest_buvid = (b3, b4, now)
                self.cookies["buvid3"] = b3
                if b4:
                    self.cookies["buvid4"] = b4
        except Exception:
            pass

    def _new_client(self) -> httpx.Client:
        self._ensure_buvid()
        client = httpx.Client(
            timeout=self.timeout,
            follow_redirects=True,
            headers=self._headers(),
            cookies=self.cookies or None,
        )
        return client

    def _get_wbi_keys(self, client: httpx.Client) -> tuple[str, str]:
        now = time.time()
        if BilibiliClient._wbi_cache and now - BilibiliClient._wbi_cache[2] < 3600:
            return BilibiliClient._wbi_cache[0], BilibiliClient._wbi_cache[1]

        resp = client.get("https://api.bilibili.com/x/web-interface/nav")
        resp.raise_for_status()
        payload = resp.json()
        wbi_img = (payload.get("data") or {}).get("wbi_img") or {}
        img_url = wbi_img.get("img_url", "")
        sub_url = wbi_img.get("sub_url", "")
        if not img_url or not sub_url:
            raise BilibiliError("无法获取 B 站 WBI 签名密钥，请稍后重试。")

        img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
        sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
        BilibiliClient._wbi_cache = (img_key, sub_key, now)
        return img_key, sub_key

    @staticmethod
    def _sign_wbi(params: dict[str, Any], img_key: str, sub_key: str) -> dict[str, str]:
        raw_key = img_key + sub_key
        mixin_key = "".join(raw_key[i] for i in MIXIN_KEY_ENC_TAB if i < len(raw_key))[:32]

        signed: dict[str, str] = {}
        for k, v in params.items():
            cleaned = "".join(ch for ch in str(v) if ch not in "!'()*")
            signed[str(k)] = cleaned
        signed["wts"] = str(int(time.time()))

        sorted_items = sorted(signed.items())
        query = urllib.parse.urlencode(sorted_items, quote_via=urllib.parse.quote)
        w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        signed["w_rid"] = w_rid
        return signed

    @classmethod
    def _build_wbi_query(cls, params: dict[str, Any], img_key: str, sub_key: str) -> str:
        """生成与 w_rid 签名字节级一致的排序查询串。"""
        signed = cls._sign_wbi(params, img_key, sub_key)
        ordered = [(k, signed[k]) for k in sorted(signed.keys()) if k != "w_rid"]
        ordered.append(("w_rid", signed["w_rid"]))
        return urllib.parse.urlencode(ordered, quote_via=urllib.parse.quote)

    @staticmethod
    def _parse_length_to_seconds(length_str: str) -> int:
        parts = [p for p in str(length_str or "").strip().split(":") if p.isdigit()]
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        return 0

    @staticmethod
    def parse_up_input(raw_input: str) -> tuple[int | None, str]:
        """解析 UP 主输入：支持空间链接、UID 或昵称关键词。"""
        text = (raw_input or "").strip()
        if not text:
            raise BilibiliError("请输入 UP 主昵称、UID 或空间链接。")
        m_space = SPACE_UID_PATTERN.search(text)
        if m_space:
            return int(m_space.group(1)), ""
        m_uid = EXPLICIT_UID_PATTERN.match(text)
        if m_uid:
            return int(m_uid.group(1)), ""
        if text.isdigit():
            return int(text), ""
        return None, text

    @staticmethod
    def _normalize_img_url(url: str) -> str:
        u = str(url or "").strip()
        if u.startswith("//"):
            return "https:" + u
        if u.startswith("http://"):
            return u.replace("http://", "https://", 1)
        return u

    def search_up_users(self, keyword: str, page: int = 1, page_size: int = 12) -> list[dict[str, Any]]:
        """按昵称/关键词搜索 B 站 UP 主。"""
        kw = (keyword or "").strip()
        if not kw:
            raise BilibiliError("请输入要搜索的 UP 主名称。")
        with self._new_client() as client:
            img_key, sub_key = self._get_wbi_keys(client)
            query = self._build_wbi_query(
                {
                    "search_type": "bili_user",
                    "keyword": kw,
                    "page": max(1, int(page)),
                    "page_size": max(1, min(30, int(page_size))),
                },
                img_key,
                sub_key,
            )
            resp = client.get(
                f"https://api.bilibili.com/x/web-interface/wbi/search/type?{query}",
                headers=self._headers(referer="https://search.bilibili.com/"),
            )
            resp.raise_for_status()
            payload = resp.json()

        if payload.get("code") != 0:
            raise BilibiliError(f"搜索 UP 主失败：{payload.get('message')}（错误码 {payload.get('code')}）")

        results = (payload.get("data") or {}).get("result") or []
        users: list[dict[str, Any]] = []
        for item in results:
            mid = int(item.get("mid") or 0)
            if not mid:
                continue
            verify = item.get("official_verify") or {}
            users.append(
                {
                    "mid": mid,
                    "uname": str(item.get("uname") or ""),
                    "face": self._normalize_img_url(item.get("upic", "")),
                    "sign": str(item.get("usign") or ""),
                    "fans": int(item.get("fans") or 0),
                    "videos": int(item.get("videos") or 0),
                    "verify_desc": str(verify.get("desc") or ""),
                    "space_url": f"https://space.bilibili.com/{mid}",
                }
            )
        return users

    def get_up_info(self, mid: int) -> dict[str, Any]:
        """按 UID 获取 UP 主基本信息。"""
        with self._new_client() as client:
            resp = client.get(
                "https://api.bilibili.com/x/web-interface/card",
                params={"mid": int(mid)},
                headers=self._headers(referer=f"https://space.bilibili.com/{mid}"),
            )
            resp.raise_for_status()
            payload = resp.json()

        if payload.get("code") != 0:
            raise BilibiliError(f"获取 UP 主信息失败：{payload.get('message')}（错误码 {payload.get('code')}）")

        data = payload.get("data") or {}
        card = data.get("card") or {}
        real_mid = int(card.get("mid") or mid)
        return {
            "mid": real_mid,
            "uname": str(card.get("name") or f"UID_{real_mid}"),
            "face": self._normalize_img_url(card.get("face", "")),
            "sign": str(card.get("sign") or ""),
            "fans": int(card.get("fans") or data.get("follower") or 0),
            "videos": int(data.get("archive_count") or 0),
            "space_url": f"https://space.bilibili.com/{real_mid}",
        }

    def get_up_videos_page(
        self,
        mid: int,
        pn: int = 1,
        ps: int = 30,
        order: str = "pubdate",
        keyword: str = "",
    ) -> dict[str, Any]:
        """拉取 UP 主单页投稿视频列表（带 WBI 签名、防风控回退与频率退避）。"""
        order_val = order if order in ("pubdate", "click", "stow") else "pubdate"
        ps_val = max(1, min(50, int(ps)))
        pn_val = max(1, int(pn))

        has_login_cookie = bool(self.cookies.get("SESSDATA"))
        # 已登录时携带登录 Cookie；未登录时不带临时 buvid3/b_nut 以避免空间接口 412 风控
        attempts = [True, False] if has_login_cookie else [False]
        last_err: str = "拉取视频列表失败"

        for use_cookies in attempts:
            cookie_jar = self.cookies if use_cookies else None
            with httpx.Client(
                timeout=self.timeout,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT},
                cookies=cookie_jar,
            ) as client:
                img_key, sub_key = self._get_wbi_keys(client)

                for retry in range(3):
                    raw_params = {
                        "mid": int(mid),
                        "ps": ps_val,
                        "tid": 0,
                        "pn": pn_val,
                        "keyword": (keyword or "").strip(),
                        "order": order_val,
                        "platform": "web",
                        "web_location": "333.1387",
                        "order_avoided": "true",
                        "special_type": "",
                        "index": 0,
                        "dm_img_list": "[]",
                        "dm_img_str": "V2ViR0wgMS4wIChPcGVuR0wgRVMgMi4wIENocm9taXVtKQ",
                        "dm_cover_img_str": "QU5HTEUgKE5WSURJQSwgTlZJRElBIEdlRm9yY2UgUlRYIDMwNzAgRGlyZWN0M0QxMSB2c181XzAgcHNfNV8wLCBEM0QxMSlHb29nbGUgSW5jLiAoTlZJRElBKQ",
                        "dm_img_inter": json.dumps(
                            {"ds": [], "wh": [4128, 3264, 92], "of": [180, 360, 90]},
                            separators=(",", ":"),
                        ),
                    }
                    query = self._build_wbi_query(raw_params, img_key, sub_key)
                    resp = client.get(
                        f"https://api.bilibili.com/x/space/wbi/arc/search?{query}",
                        headers={
                            "User-Agent": USER_AGENT,
                            "Referer": f"https://space.bilibili.com/{mid}/video",
                            "Origin": "https://space.bilibili.com",
                            "Accept": "application/json, text/plain, */*",
                            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                        },
                    )
                    if resp.status_code == 412:
                        last_err = "触发 B 站访问频率风控 (HTTP 412)，请稍后重试或在设置中扫码登录。"
                        time.sleep(1.5 * (retry + 1))
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    code = payload.get("code")
                    if code == -799:
                        last_err = "请求过于频繁 (-799)，正在自动重试..."
                        time.sleep(2.0 * (retry + 1))
                        continue
                    if code in (-352, -412):
                        last_err = f"空间接口风控拦截 ({code})：{payload.get('message')}"
                        break
                    if code != 0:
                        raise BilibiliError(f"获取 UP 主视频列表失败：{payload.get('message')}（错误码 {code}）")

                    data = payload.get("data") or {}
                    page_info = data.get("page") or {}
                    total = int(page_info.get("count") or 0)
                    vlist = ((data.get("list") or {}).get("vlist")) or []

                    videos: list[dict[str, Any]] = []
                    for v in vlist:
                        bvid = str(v.get("bvid") or "").strip()
                        if not bvid:
                            continue
                        length_str = str(v.get("length") or "00:00")
                        videos.append(
                            {
                                "bvid": bvid,
                                "aid": int(v.get("aid") or 0),
                                "title": str(v.get("title") or bvid),
                                "author": str(v.get("author") or ""),
                                "pic": self._normalize_img_url(v.get("pic", "")),
                                "length": length_str,
                                "duration": self._parse_length_to_seconds(length_str),
                                "created": int(v.get("created") or 0),
                                "play": v.get("play", 0),
                                "comment": int(v.get("comment") or 0),
                                "description": str(v.get("description") or ""),
                                "url": f"https://www.bilibili.com/video/{bvid}",
                            }
                        )

                    has_more = (pn_val * ps_val) < total and len(videos) > 0
                    return {
                        "mid": int(mid),
                        "pn": pn_val,
                        "ps": ps_val,
                        "total": total,
                        "has_more": has_more,
                        "videos": videos,
                    }

        raise BilibiliError(last_err)

    def fetch_all_up_videos(
        self,
        mid: int,
        order: str = "pubdate",
        keyword: str = "",
        max_count: int = 0,
        delay_seconds: float = 0.55,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """自动分页拉取 UP 主的全部（或前 max_count 条）投稿视频。"""
        all_videos: list[dict[str, Any]] = []
        seen_bvids: set[str] = set()
        total = 0
        pn = 1
        ps = 30

        while True:
            if cancel_event and cancel_event.is_set():
                break
            page_res = self.get_up_videos_page(mid=mid, pn=pn, ps=ps, order=order, keyword=keyword)
            total = page_res["total"]
            batch = page_res["videos"]
            if not batch:
                break

            for item in batch:
                if item["bvid"] not in seen_bvids:
                    seen_bvids.add(item["bvid"])
                    all_videos.append(item)
                    if max_count > 0 and len(all_videos) >= max_count:
                        break

            if on_progress:
                on_progress(len(all_videos), total)

            if max_count > 0 and len(all_videos) >= max_count:
                break
            if not page_res["has_more"]:
                break

            pn += 1
            time.sleep(delay_seconds)

        return all_videos, total

    def parse_video_input(self, raw_input: str, explicit_page: int | None = None) -> tuple[str | None, int | None, int]:
        """解析 BV 号、AV 号、完整链接、b23 短链或分享文案。

        Returns:
            (bvid, aid, page)
        """
        text = (raw_input or "").strip()
        if not text:
            raise BilibiliError("请输入 B 站视频 BV 号、AV 号或视频链接。")

        page = explicit_page
        if page is None:
            m_page = PAGE_PATTERN.search(text)
            if m_page:
                page = max(1, int(m_page.group(1)))

        # 若包含 b23 短链，先跟踪跳转展开
        m_b23 = B23_PATTERN.search(text)
        if m_b23 and not BV_PATTERN.search(text):
            short_url = m_b23.group(0)
            with self._new_client() as client:
                resp = client.get(short_url)
                resolved_url = str(resp.url)
                text = f"{text} {resolved_url}"
                if page is None:
                    m_page = PAGE_PATTERN.search(resolved_url)
                    if m_page:
                        page = max(1, int(m_page.group(1)))

        m_bv = BV_PATTERN.search(text)
        if m_bv:
            return m_bv.group(1), None, page or 1

        m_av = AV_PATTERN.search(text)
        if m_av:
            return None, int(m_av.group(1)), page or 1

        if text.isdigit():
            return None, int(text), page or 1

        raise BilibiliError("未能识别有效的 B 站视频 ID（支持 BV 号、av 号、完整链接或 b23 短链）。")

    def check_login_status(self) -> dict[str, Any]:
        """检查当前 Cookie 的 B 站登录状态。"""
        with self._new_client() as client:
            resp = client.get("https://api.bilibili.com/x/web-interface/nav")
            resp.raise_for_status()
            payload = resp.json()
            data = payload.get("data") or {}
            is_login = bool(data.get("isLogin"))
            return {
                "is_login": is_login,
                "uname": data.get("uname", "") if is_login else "",
                "mid": data.get("mid", 0) if is_login else 0,
                "face": data.get("face", "") if is_login else "",
            }

    def get_video_info(self, raw_input: str, page: int | None = None) -> VideoInfo:
        """获取视频元信息及分 P 列表。"""
        bvid, aid, target_page = self.parse_video_input(raw_input, explicit_page=page)
        params: dict[str, Any] = {}
        if bvid:
            params["bvid"] = bvid
        else:
            params["aid"] = aid

        with self._new_client() as client:
            payload: dict[str, Any] = {}
            for retry in range(3):
                resp = client.get("https://api.bilibili.com/x/web-interface/view", params=params)
                if resp.status_code == 412:
                    if retry == 2:
                        raise BilibiliError("获取视频信息触发 B 站风控 (HTTP 412)，请稍后重试。")
                    time.sleep(1.5 * (retry + 1))
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") == -799 and retry < 2:
                    time.sleep(2.0 * (retry + 1))
                    continue
                break

        if payload.get("code") != 0:
            msg = payload.get("message") or "获取视频信息失败"
            raise BilibiliError(f"获取视频信息失败：{msg}（错误码 {payload.get('code')}）")

        data = payload["data"]
        pages_raw = data.get("pages") or []
        pages = [
            VideoPage(
                page=int(p.get("page", idx + 1)),
                cid=int(p["cid"]),
                part=str(p.get("part") or f"P{idx + 1}"),
                duration=int(p.get("duration") or 0),
            )
            for idx, p in enumerate(pages_raw)
        ]

        if not pages:
            selected_page = 1
            selected_cid = int(data["cid"])
            selected_duration = int(data.get("duration") or 0)
        else:
            matched = next((p for p in pages if p.page == target_page), pages[0])
            selected_page = matched.page
            selected_cid = matched.cid
            selected_duration = matched.duration or int(data.get("duration") or 0)

        real_bvid = data["bvid"]
        url = f"https://www.bilibili.com/video/{real_bvid}"
        if len(pages) > 1 and selected_page > 1:
            url += f"?p={selected_page}"

        return VideoInfo(
            bvid=real_bvid,
            aid=int(data["aid"]),
            cid=selected_cid,
            page=selected_page,
            title=str(data.get("title") or real_bvid),
            owner_name=str((data.get("owner") or {}).get("name") or "未知UP主"),
            owner_mid=int((data.get("owner") or {}).get("mid") or 0),
            pic=str(data.get("pic") or "").replace("http://", "https://"),
            desc=str(data.get("desc") or ""),
            duration=selected_duration,
            pubdate=int(data.get("pubdate") or 0),
            url=url,
            pages=pages,
        )

    def fetch_subtitles(
        self,
        raw_input: str,
        page: int | None = None,
        preferred_lan: str | None = None,
        skip_login_check: bool = False,
    ) -> dict[str, Any]:
        """优先提取 B 站原生 CC / AI 字幕。

        Returns:
            包含 video、is_login、need_login_hint、tracks、selected_track、segments 的字典。
        """
        video = self.get_video_info(raw_input, page=page)
        login_info = {"is_login": bool(self.cookies.get("SESSDATA"))} if skip_login_check else self.check_login_status()

        with self._new_client() as client:
            img_key, sub_key = self._get_wbi_keys(client)
            payload: dict[str, Any] = {}
            for retry in range(3):
                signed_params = self._sign_wbi(
                    {"bvid": video.bvid, "cid": video.cid},
                    img_key,
                    sub_key,
                )
                resp = client.get(
                    "https://api.bilibili.com/x/player/wbi/v2",
                    params=signed_params,
                    headers=self._headers(referer=video.url),
                )
                if resp.status_code == 412:
                    if retry == 2:
                        raise BilibiliError("请求字幕接口触发 B 站风控 (HTTP 412)，请稍后重试。")
                    time.sleep(1.5 * (retry + 1))
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") == -799 and retry < 2:
                    time.sleep(2.0 * (retry + 1))
                    continue
                break

            if payload.get("code") != 0:
                # 尝试回退旧接口 /x/player/v2
                resp2 = client.get(
                    "https://api.bilibili.com/x/player/v2",
                    params={"bvid": video.bvid, "cid": video.cid},
                    headers=self._headers(referer=video.url),
                )
                resp2.raise_for_status()
                payload = resp2.json()

            if payload.get("code") != 0:
                raise BilibiliError(
                    f"请求字幕接口失败：{payload.get('message')}（错误码 {payload.get('code')}）"
                )

            data = payload.get("data") or {}
            # 优先使用字幕接口自身返回的 login_mid 判断实际生效的登录态
            if "login_mid" in data:
                real_is_login = bool(data.get("login_mid"))
            else:
                real_is_login = bool(login_info["is_login"])
            sub_block = data.get("subtitle") or {}
            raw_subs = sub_block.get("subtitles") or []
            need_login_subtitle = bool(data.get("need_login_subtitle"))

            tracks: list[dict[str, Any]] = []
            for item in raw_subs:
                sub_url = str(item.get("subtitle_url") or "").strip()
                if not sub_url:
                    continue
                if sub_url.startswith("//"):
                    sub_url = "https:" + sub_url
                elif sub_url.startswith("http://"):
                    sub_url = sub_url.replace("http://", "https://", 1)
                tracks.append(
                    {
                        "id": str(item.get("id_str") or item.get("id") or ""),
                        "lan": str(item.get("lan") or ""),
                        "lan_doc": str(item.get("lan_doc") or item.get("lan") or "未知语言"),
                        "is_ai": str(item.get("lan") or "").startswith("ai-") or int(item.get("type") or 0) == 1,
                        "subtitle_url": sub_url,
                    }
                )

            if not tracks:
                return {
                    "video": video.to_dict(),
                    "has_subtitles": False,
                    "is_login": real_is_login,
                    "need_login_hint": (not real_is_login) or need_login_subtitle,
                    "tracks": [],
                    "selected_track": None,
                    "segments": [],
                    "source": None,
                }

            selected = self._choose_track(tracks, preferred_lan=preferred_lan)
            segments = self._download_subtitle_segments(client, selected["subtitle_url"], video.url)

        return {
            "video": video.to_dict(),
            "has_subtitles": len(segments) > 0,
            "is_login": real_is_login,
            "need_login_hint": False,
            "tracks": tracks,
            "selected_track": selected,
            "segments": segments,
            "source": f"B站原生字幕（{selected['lan_doc']}）",
        }

    @staticmethod
    def _choose_track(tracks: list[dict[str, Any]], preferred_lan: str | None = None) -> dict[str, Any]:
        if preferred_lan:
            for t in tracks:
                if t["lan"] == preferred_lan:
                    return t
        priority = ["zh-CN", "zh-Hans", "ai-zh", "zh-Hant", "zh-TW", "zh-HK", "en-US", "ai-en"]
        for lan in priority:
            for t in tracks:
                if t["lan"].lower() == lan.lower():
                    return t
        return tracks[0]

    def _download_subtitle_segments(
        self,
        client: httpx.Client,
        subtitle_url: str,
        referer: str,
    ) -> list[dict[str, Any]]:
        resp = client.get(subtitle_url, headers=self._headers(referer=referer))
        resp.raise_for_status()
        sub_json = resp.json()
        body = sub_json.get("body") or []
        segments: list[dict[str, Any]] = []
        for idx, item in enumerate(body):
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            segments.append(
                {
                    "index": idx + 1,
                    "start": round(float(item.get("from", 0.0)), 3),
                    "end": round(float(item.get("to", 0.0)), 3),
                    "text": content,
                }
            )
        return segments

    def get_dash_audio_urls(self, bvid: str, cid: int) -> list[str]:
        """获取 B 站 DASH 音频流候选地址列表，优先返回稳定的官方 UPOS CDN 地址，规避 PCDN 域名解析失败。"""
        with self._new_client() as client:
            img_key, sub_key = self._get_wbi_keys(client)
            signed_params = self._sign_wbi(
                {"bvid": bvid, "cid": cid, "fnval": 16, "fnver": 0, "fourk": 1},
                img_key,
                sub_key,
            )
            resp = client.get(
                "https://api.bilibili.com/x/player/wbi/playurl",
                params=signed_params,
                headers=self._headers(referer=f"https://www.bilibili.com/video/{bvid}"),
            )
            resp.raise_for_status()
            payload = resp.json()

        if payload.get("code") != 0:
            raise BilibiliError(f"获取音频流失败：{payload.get('message')}")

        dash = (payload.get("data") or {}).get("dash") or {}
        audios = dash.get("audio") or []
        if not audios:
            raise BilibiliError("未找到可用的 DASH 音频流。")

        # 选择码率适中的较小音轨优先，收集 baseUrl + backupUrl，并把官方 UPOS CDN 排在 PCDN 之前
        audios_sorted = sorted(audios, key=lambda a: int(a.get("bandwidth") or 0))
        candidates: list[tuple[int, int, str]] = []
        seen: set[str] = set()

        def _cdn_priority(url: str) -> int:
            host = (urllib.parse.urlparse(url).hostname or "").lower()
            if "upos-" in host and "bilivideo.com" in host:
                return 0
            if "bilivideo.com" in host and "mcdn" not in host:
                return 1
            if "mcdn" in host or "mountaintoys" in host or "szbdyd" in host:
                return 3
            return 2

        for track_idx, track in enumerate(audios_sorted):
            raw_urls: list[str] = []
            for key in ("baseUrl", "base_url"):
                if track.get(key):
                    raw_urls.append(str(track[key]))
            for key in ("backupUrl", "backup_url"):
                for u in track.get(key) or []:
                    if u:
                        raw_urls.append(str(u))
            for u in raw_urls:
                if u not in seen:
                    seen.add(u)
                    candidates.append((_cdn_priority(u), track_idx, u))

        candidates.sort(key=lambda item: (item[0], item[1]))
        urls = [u for _, _, u in candidates]
        if not urls:
            raise BilibiliError("音频流地址为空。")
        return urls

    def generate_qr_login(self) -> dict[str, str]:
        """申请 B 站网页扫码登录二维码，返回 base64 图片和 qrcode_key。"""
        with self._new_client() as client:
            resp = client.get("https://passport.bilibili.com/x/passport-login/web/qrcode/generate")
            resp.raise_for_status()
            payload = resp.json()

        if payload.get("code") != 0:
            raise BilibiliError(f"生成登录二维码失败：{payload.get('message')}")

        data = payload["data"]
        qr_url = data["url"]
        qrcode_key = data["qrcode_key"]

        qr = qrcode.QRCode(border=2, box_size=7)
        qr.add_data(qr_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64_img = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        return {
            "qrcode_key": qrcode_key,
            "qr_url": qr_url,
            "qr_image": b64_img,
        }

    def poll_qr_login(self, qrcode_key: str) -> dict[str, Any]:
        """轮询 B 站扫码登录状态，成功时返回完整 Cookie 字符串。"""
        with self._new_client() as client:
            resp = client.get(
                "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                params={"qrcode_key": qrcode_key},
            )
            resp.raise_for_status()
            payload = resp.json()

        if payload.get("code") != 0:
            raise BilibiliError(f"查询扫码状态失败：{payload.get('message')}")

        data = payload.get("data") or {}
        status_code = int(data.get("code", -1))

        if status_code == 86101:
            return {"status": "waiting", "message": "请使用手机 B 站客户端扫描二维码"}
        if status_code == 86090:
            return {"status": "scanned", "message": "已扫码，请在手机端点击确认登录"}
        if status_code == 86038:
            return {"status": "expired", "message": "二维码已过期，请重新生成"}
        if status_code != 0:
            return {"status": "error", "message": data.get("message") or f"未知状态 ({status_code})"}

        # 登录成功：合并 Set-Cookie 与回调 URL 查询参数中的 Cookie
        extracted: dict[str, str] = {}
        for k, v in resp.cookies.items():
            extracted[k] = v

        callback_url = str(data.get("url") or "")
        if callback_url:
            parsed = urllib.parse.urlparse(callback_url)
            qs = urllib.parse.parse_qs(parsed.query)
            for key in ("DedeUserID", "DedeUserID__ckMd5", "SESSDATA", "bili_jct"):
                if key in qs and qs[key]:
                    extracted[key] = qs[key][0]

        if "SESSDATA" not in extracted:
            raise BilibiliError("扫码成功但未能提取到 SESSDATA，请重试或手动粘贴 Cookie。")

        return {
            "status": "success",
            "message": "登录成功！Cookie 已自动保存。",
            "cookie": build_cookie_string(extracted),
        }
