"""API 级测试：Flask test client + 假源适配器，覆盖排序 / 自动追更 / 下载 / 设置。"""

import time

import pytest

import app as studio
import catalog_cache
import library


FAKE_WORKS = [
    {"id": "101", "title": "作品 A", "episode_count": 3, "tags": ["都市"], "cover": {"url": ""}},
    {"id": "102", "title": "作品 B", "episode_count": 2, "tags": ["逆袭"], "cover": {"url": ""}},
    {"id": "103", "title": "作品 C", "episode_count": 4, "tags": ["都市"], "cover": {"url": ""}},
]


class FakeSource:
    """数据放在类属性上，测试可以直接改它模拟「源站更新了」。"""

    works = None

    def __init__(self, settings):
        self.settings = settings

    def list_items(self, page=1, size=24, category="all", query=None, sort=None):
        works = self.works if self.works is not None else FAKE_WORKS
        return {"items": [dict(w) for w in works], "page": 1, "pages": 1, "total": len(works)}

    def get_detail(self, media_id):
        works = self.works if self.works is not None else FAKE_WORKS
        work = next((w for w in works if str(w["id"]) == str(media_id)), None)
        if work is None:
            raise RuntimeError("作品不存在")
        count = int(work["episode_count"])
        return {
            "id": str(media_id), "title": work["title"],
            "episodes": [{"episode": i, "duration": 60} for i in range(1, count + 1)],
        }

    def resolve_play(self, media_id, episode):
        return {"streams": [{"url": "https://cdn.example/%s/%s.m3u8" % (media_id, episode), "codec": "h264"}]}


@pytest.fixture()
def client(monkeypatch):
    FakeSource.works = [dict(w) for w in FAKE_WORKS]
    factory = lambda settings: FakeSource(settings)  # noqa: E731
    monkeypatch.setattr(studio, "source_for", factory)
    monkeypatch.setattr(catalog_cache, "_source_for", factory)
    monkeypatch.setattr(studio.manager, "source_factory", factory)
    monkeypatch.setattr(studio.auto_job, "source_factory", factory)
    monkeypatch.setattr(studio.batch_job, "source_factory", factory)
    monkeypatch.setattr(studio.auto_job, "batch_job", None)
    catalog_cache.clear()
    studio.manager.set_paused(True)
    studio.store.save({"undownloaded_first": True, "auto_download": False, "delay_seconds": 0})
    studio.auto_job._reset()
    yield studio.app.test_client()
    studio.manager.set_paused(False)


def _wait_idle(timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not studio.auto_job.status()["scanning"]:
            return
        time.sleep(0.1)
    raise AssertionError("自动追更一直在扫描")


def _scan_and_wait(client, payload=None, timeout=15):
    """先等空闲再发手动扫描，按扫描计数增量等待，避免把调度线程的自扫误当本轮结果。"""
    _wait_idle(timeout)
    before = studio.auto_job.status()["scans"]
    client.post("/api/auto/scan", json=payload or {})
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = studio.auto_job.status()
        if status["scans"] > before and not status["scanning"]:
            return status
        time.sleep(0.1)
    raise AssertionError("自动追更扫描超时：%s" % studio.auto_job.status())


def test_bootstrap_has_new_settings(client):
    data = client.get("/api/bootstrap").get_json()
    settings = data["settings"]
    assert settings["undownloaded_first"] is True
    assert settings["auto_download"] is False
    assert settings["auto_interval_minutes"] == 30
    assert "cover_key" not in settings


def test_catalog_sorted_undownloaded_first(client, monkeypatch):
    done_map = {"101": {1, 2, 3}, "102": {1}, "103": set()}
    monkeypatch.setattr(library, "downloaded_episodes",
                        lambda settings, media_id, title: done_map.get(str(media_id), set()))
    data = client.get("/api/catalog?page=1&size=24").get_json()
    assert data["sorted"] is True
    assert [item["id"] for item in data["items"]] == ["103", "102", "101"]
    assert data["scanned"] == 3


def test_catalog_plain_when_sort_off(client):
    client.post("/api/settings", json={"undownloaded_first": False})
    data = client.get("/api/catalog?page=1&size=24").get_json()
    assert not data.get("sorted")
    assert "stale" in data
    assert [item["id"] for item in data["items"]] == ["101", "102", "103"]


def test_settings_save_new_keys(client):
    saved = client.post("/api/settings", json={
        "undownloaded_first": False, "auto_interval_minutes": 45,
        "auto_scan_pages": 5, "auto_max_per_scan": 20,
    }).get_json()
    assert saved["undownloaded_first"] is False
    assert saved["auto_interval_minutes"] == 45
    assert saved["auto_scan_pages"] == 5
    assert saved["auto_max_per_scan"] == 20


def test_download_enqueue_and_invalid(client):
    ok = client.post("/api/download", json={"media_id": "101", "episodes": [1]}).get_json()
    assert ok["count"] >= 1  # 视频 + 封面/元数据副任务
    bad = client.post("/api/download", json={"media_id": "abc"})
    assert bad.status_code == 400


def test_cover_whitelist(client):
    assert client.get("/api/cover?u=http://evil.example/x.jpg").status_code == 404


def test_auto_baseline_then_incremental(client):
    assert client.get("/api/auto").get_json()["enabled"] is False

    assert client.post("/api/auto/toggle", json={"enabled": True}).get_json()["enabled"] is True
    status = _scan_and_wait(client)
    result = status["last_result"]
    assert status["baseline_done"] is True
    assert result["baseline"] is True
    assert result["episodes_queued"] == 0
    assert status["known_count"] == 3

    # 源站「作品 B」更新到 3 集：只应入队新增的第 3 集
    FakeSource.works[1]["episode_count"] = 3
    status = _scan_and_wait(client)
    result = status["last_result"]
    assert result["baseline"] is False
    assert result["updated_media"] == 1
    assert result["new_media"] == 0
    assert result["episodes_queued"] == 1

    # 再来一部新作品：全部集数入队
    FakeSource.works.append({"id": "104", "title": "作品 D", "episode_count": 2, "tags": [], "cover": {"url": ""}})
    status = _scan_and_wait(client)
    result = status["last_result"]
    assert result["new_media"] == 1
    assert result["episodes_queued"] == 2

    assert client.post("/api/auto/toggle", json={"enabled": False}).get_json()["enabled"] is False


def test_auto_reset_rebuilds_baseline(client):
    client.post("/api/auto/toggle", json={"enabled": True})
    _scan_and_wait(client)
    status = _scan_and_wait(client, {"reset": True})
    assert status["last_result"]["baseline"] is True
    assert status["last_result"]["episodes_queued"] == 0
    client.post("/api/auto/toggle", json={"enabled": False})
