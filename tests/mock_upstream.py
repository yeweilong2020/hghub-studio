"""本地 mock：模拟目录、详情、播放接口、HLS 与封面，用于端到端测试。"""

import os
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file

app = Flask(__name__)

ASSETS = Path(__file__).resolve().parent / "assets"
COVER = ASSETS / "cover.jpg"
DEMO = ASSETS / "demo.mp4"
PORT = int(os.environ.get("MOCK_PORT", "19090"))
BASE = "http://127.0.0.1:%d" % PORT
PREVIEW_MP4 = os.environ.get("PREVIEW_MP4") == "1"

TOTAL = 30
PAGE_SIZE = 10
JPEG = b"\xff\xd8\xff\xe0" + b"mock-cover" * 200 + b"\xff\xd9"
TS = b"\x47" + b"\x00" * 187

# 标签按序号轮转，方便验证标签筛选（都市会出现在 1/4/5/8… 这些序号上）
TAG_SETS = [
    ["测试", "都市"],
    ["测试", "逆袭"],
    ["测试", "古装"],
    ["测试", "科幻", "都市"],
]


def item(index):
    return {
        "id": index,
        "title": "测试作品 %02d" % index,
        "cover": BASE + "/cover/%d.jpg?auth_key=mock" % index,
        "description": "这是第 %d 部测试作品的简介，用于验证列表与详情渲染。" % index,
        "tags": list(TAG_SETS[(index - 1) % len(TAG_SETS)]),
        "score": 9.1,
        "episode_count": 5,
        "total_episodes": 5,
        "is_finished": True,
        "created_at": "2026-11-01 12:00:00",
        "author": {"id": 99, "name": "测试作者", "avatar": ""},
        "counts": {"hot": 123456, "like": 4567, "collect": 890, "comment": 123},
    }


@app.get("/api/videos")
def videos():
    page = int(request.args.get("page", 1))
    size = int(request.args.get("size", PAGE_SIZE))
    start = (page - 1) * size
    items = [item(index) for index in range(start + 1, min(start + size, TOTAL) + 1)]
    return jsonify({
        "status": 1,
        "msg": "",
        "data": {
            "items": items,
            "pagination": {"page": page, "size": size, "pages": (TOTAL + size - 1) // size, "total": TOTAL},
        },
    })


@app.get("/api/search")
def search():
    return videos()


@app.get("/api/videos/<int:media_id>")
def detail(media_id):
    data = item(media_id)
    data["episodes"] = [
        {"ep_num": number, "title": "第 %d 集" % number, "duration": 120, "status": 1}
        for number in range(1, 6)
    ]
    data["tracking"] = {"drama_type_name": "测试短剧"}
    data["interaction"] = {"liked": False, "collected": False}
    return jsonify({"status": 1, "msg": "", "data": data})


@app.post("/api/videos/<int:media_id>/episodes/<int:episode>/playback")
def playback(media_id, episode):
    main = (
        BASE + "/demo.mp4" if PREVIEW_MP4
        else BASE + "/hls/%d/%d/index.m3u8" % (media_id, episode)
    )
    return jsonify({
        "status": 1,
        "msg": "",
        "data": {"streams": {"main": main}, "duration": 120},
    })


@app.get("/api/videos/<int:media_id>/play")
def fallback(media_id):
    episode = int(request.args.get("ep", 1))
    main = (
        BASE + "/demo.mp4" if PREVIEW_MP4
        else BASE + "/hls/%d/%d/index.m3u8" % (media_id, episode)
    )
    return jsonify({"status": 1, "msg": "", "data": {"video_url": main}})


@app.get("/hls/<int:media_id>/<int:episode>/index.m3u8")
def playlist(media_id, episode):
    body = (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:4.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
    )
    return Response(body, mimetype="application/vnd.apple.mpegurl")


@app.get("/hls/<int:media_id>/<int:episode>/seg0.ts")
def segment(media_id, episode):
    return Response(TS, mimetype="video/mp2t", headers={"Accept-Ranges": "bytes"})


@app.get("/cover/<int:media_id>.jpg")
def cover(media_id):
    if COVER.exists():
        return send_file(COVER, mimetype="image/jpeg", conditional=True)
    return Response(JPEG, mimetype="image/jpeg")


@app.get("/demo.mp4")
def demo():
    return send_file(DEMO, mimetype="video/mp4", conditional=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=PORT, threaded=True)
