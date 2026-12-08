"""默认源适配器：黄果短剧公开接口。

要接别的站点，复制 custom_source.py.example 改一个文件，
然后在设置里把 source_module 指向你的模块即可，不用动主程序。
"""

import time
from urllib.parse import quote

import requests


class SourceError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _int(value, default=0):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _text(value):
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return None


class Source:
    def __init__(self, settings):
        self.settings = settings
        self.base = settings["base_url"].rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Referer": settings.get("referer") or (self.base + "/"),
            "Accept": "application/json, text/plain, */*",
        })

    # ------------------------------------------------------------ transport
    def _request(self, method, path, params=None, payload=None):
        url = self.base + path
        last_error = None
        for attempt in range(2):
            try:
                response = self.session.request(
                    method, url, params=params, json=payload, timeout=20
                )
            except requests.RequestException as exc:
                last_error = SourceError("网络错误：%s" % exc)
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                raise last_error from exc

            if response.status_code in (404, 405):
                raise SourceError("接口不存在", code=response.status_code)
            if response.status_code >= 400:
                raise SourceError("上游 HTTP %s" % response.status_code, code=response.status_code)

            try:
                body = response.json()
            except ValueError as exc:
                raise SourceError("上游返回的不是 JSON") from exc

            if isinstance(body, dict) and isinstance(body.get("status"), int):
                if body["status"] != 1:
                    message = _text(body.get("msg")) or "上游接口返回失败"
                    code = "NOT_FOUND" if ("不存在" in message) else "UPSTREAM"
                    raise SourceError(message, code=code)
                return body.get("data")
            return body
        raise last_error or SourceError("请求失败")

    # ------------------------------------------------------------- normalize
    def _cover(self, url):
        value = _text(url)
        if not value:
            return None
        return value

    def _image(self, url):
        value = self._cover(url)
        if not value:
            return None
        return {
            "raw": value,
            "url": "/api/cover?u=" + quote(value, safe=""),
        }

    def normalize_card(self, raw):
        if not isinstance(raw, dict):
            return None
        media_id = _int(raw.get("id") if raw.get("id") is not None else raw.get("video_id"))
        if not media_id:
            return None

        tags = raw.get("tags")
        if not isinstance(tags, list):
            tags = raw.get("tag_links") if isinstance(raw.get("tag_links"), list) else []
        tag_names = []
        for tag in tags:
            name = _text(tag.get("name")) if isinstance(tag, dict) else _text(tag)
            if name and name not in tag_names:
                tag_names.append(name)

        counts = raw.get("counts") if isinstance(raw.get("counts"), dict) else {}
        metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
        stats = {}
        plays = _int(raw.get("hot")) or _int(raw.get("metric_value")) or _int(counts.get("hot")) or _int(metrics.get("play"))
        likes = _int(raw.get("like_count")) or _int(counts.get("like")) or _int(metrics.get("like"))
        favorites = _int(raw.get("collect_count")) or _int(counts.get("collect")) or _int(metrics.get("collect"))
        comments = _int(raw.get("comment_count")) or _int(counts.get("comment")) or _int(metrics.get("comment"))
        if plays:
            stats["plays"] = plays
        if likes:
            stats["likes"] = likes
        if favorites:
            stats["favorites"] = favorites
        if comments:
            stats["comments"] = comments

        episodes = _int(raw.get("episode_count")) or _int(raw.get("total_episodes"))
        finished = raw.get("is_finished") in (True, 1, "1")

        author = None
        if isinstance(raw.get("author"), dict):
            author_id = _int(raw["author"].get("id"))
            if author_id:
                author = {
                    "id": str(author_id),
                    "name": _text(raw["author"].get("name")) or ("作者 %d" % author_id),
                    "avatar": self._image(raw["author"].get("avatar")),
                }

        return {
            "id": str(media_id),
            "title": _text(raw.get("title")) or ("作品 %d" % media_id),
            "cover": self._image(raw.get("cover")),
            "description": _text(raw.get("description")) or _text(raw.get("desc")),
            "tags": tag_names[:12],
            "score": raw.get("score") if isinstance(raw.get("score"), (int, float)) else None,
            "episode_count": episodes,
            "total_episodes": _int(raw.get("total_episodes")) or episodes,
            "finished": finished,
            "status": "finished" if finished else ("ongoing" if episodes else "unknown"),
            "author": author,
            "stats": stats,
            "created_at": _text(raw.get("created_at")),
            "rank": raw.get("rank"),
            "category": _text(raw.get("cate_name")),
        }

    def normalize_detail(self, raw):
        card = self.normalize_card(raw)
        if not card:
            raise SourceError("详情结构异常", code="UPSTREAM")
        episodes = []
        seen = set()
        for item in raw.get("episodes") or []:
            if not isinstance(item, dict):
                continue
            number = _int(item.get("ep_num"))
            if not number or number in seen:
                continue
            seen.add(number)
            episodes.append({
                "episode": number,
                "title": _text(item.get("title")) or ("第 %d 集" % number),
                "duration": _int(item.get("duration")),
            })
        if not episodes:
            total = _int(raw.get("episode_count"))
            episodes = [
                {"episode": index, "title": "第 %d 集" % index, "duration": 0}
                for index in range(1, total + 1)
            ]
        episodes.sort(key=lambda item: item["episode"])
        card["episodes"] = episodes
        card["episode_count"] = len(episodes) or card["episode_count"]
        card["breadcrumb"] = [
            _text(item.get("name")) for item in (raw.get("breadcrumb") or [])
            if isinstance(item, dict) and _text(item.get("name"))
        ]
        tracking = raw.get("tracking") if isinstance(raw.get("tracking"), dict) else {}
        card["content_type"] = _text(tracking.get("drama_type_name")) or _text(tracking.get("video_type_name"))
        interaction = raw.get("interaction") if isinstance(raw.get("interaction"), dict) else {}
        card["interaction"] = {
            "liked": bool(interaction.get("liked")),
            "collected": bool(interaction.get("collected")),
        }
        return card

    # ----------------------------------------------------------------- api
    def list_items(self, page=1, size=24, category="all", query=None, sort=None):
        page = max(1, _int(page, 1))
        size = max(1, min(_int(size, 24), 48))
        if query:
            data = self._request("GET", "/api/search", params={
                "q": query, "type": "video", "page": page, "size": size,
            })
        elif category and category != "all":
            data = self._request("GET", "/api/videos/category/%s" % quote(category, safe=""), params={
                "page": page, "size": size, **({"sort": sort} if sort else {}),
            })
        else:
            params = {"page": page, "size": size}
            if sort:
                params["sort"] = sort
            data = self._request("GET", "/api/videos", params=params)

        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise SourceError("列表结构已变化", code="UPSTREAM")
        pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
        items = [self.normalize_card(item) for item in data["items"]]
        return {
            "items": [item for item in items if item],
            "page": _int(pagination.get("page"), page),
            "pages": _int(pagination.get("pages")),
            "total": _int(pagination.get("total")),
            "size": size,
        }

    def get_detail(self, media_id):
        raw = self._request("GET", "/api/videos/%d" % _int(media_id))
        return self.normalize_detail(raw)

    def resolve_play(self, media_id, episode):
        media_id = _int(media_id)
        episode = _int(episode)
        if not media_id or not episode:
            raise SourceError("无效的作品或分集", code="INVALID")

        info = None
        try:
            info = self._request(
                "POST", "/api/videos/%d/episodes/%d/playback" % (media_id, episode), payload={}
            )
        except SourceError as exc:
            if exc.code not in (404, 405):
                raise
        if not info:
            info = self._request("GET", "/api/videos/%d/play" % media_id, params={
                "ep": episode, "page_texts": 0,
            })

        if not isinstance(info, dict):
            raise SourceError("播放接口结构异常", code="UPSTREAM")
        streams = info.get("streams") if isinstance(info.get("streams"), dict) else {}
        candidates = []
        main = _text(info.get("video_url")) or _text(streams.get("main"))
        hevc = _text(info.get("video_url_hevc")) or _text(streams.get("hevc"))
        if main:
            candidates.append({"codec": "h264", "url": main})
        if hevc:
            candidates.append({"codec": "hevc", "url": hevc})
        if not candidates:
            raise SourceError("没有可识别的播放地址", code="UPSTREAM")
        return {
            "streams": candidates,
            "duration": _int(info.get("duration")),
        }
