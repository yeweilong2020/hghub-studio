"""纯函数单测：aes / settings / catalog_cache / hls，不打网络、不起服务。"""

import os

import pytest

import aes
import catalog_cache
import hls
import settings as settings_module


# ------------------------------------------------------------------ aes
@pytest.mark.parametrize("key_len", [16, 24, 32])
def test_aes_fast_matches_pure_python(key_len):
    key = os.urandom(key_len)
    iv = os.urandom(16)
    data = os.urandom(1024)
    assert aes.aes_cbc_decrypt(data, key, iv) == aes._pure_python_decrypt(data, key, iv)


def test_aes_rejects_bad_input():
    key = b"0123456789abcdef"
    with pytest.raises(ValueError):
        aes.aes_cbc_decrypt(b"0" * 16, key, b"short")
    with pytest.raises(ValueError):
        aes.aes_cbc_decrypt(b"0" * 15, key, b"0" * 16)
    with pytest.raises(ValueError):
        aes.aes_cbc_decrypt(b"", key, b"0" * 16)


def test_aes_roundtrip_with_cryptography():
    cryptography = pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key, iv = b"f5d965df75336270", b"97b60394abc2fbe1"
    plain = os.urandom(4096)
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    cipher = enc.update(plain) + enc.finalize()
    assert aes.aes_cbc_decrypt(cipher, key, iv) == plain
    assert cryptography is not None


# -------------------------------------------------------------- settings
def test_settings_defaults_include_new_keys():
    data = settings_module.validate(settings_module.DEFAULT_SETTINGS)
    assert data["auto_download"] is False
    assert data["auto_interval_minutes"] == 30
    assert data["auto_scan_pages"] == 3
    assert data["auto_max_per_scan"] == 50
    assert data["undownloaded_first"] is True


def test_settings_clamps_auto_values():
    data = settings_module.validate({
        "auto_interval_minutes": 1, "auto_scan_pages": 99, "auto_max_per_scan": 9999,
    })
    assert data["auto_interval_minutes"] == 5
    assert data["auto_scan_pages"] == 20
    assert data["auto_max_per_scan"] == 500


def test_settings_rejects_bad_values():
    with pytest.raises(ValueError):
        settings_module.validate({"base_url": "ftp://x"})
    with pytest.raises(ValueError):
        settings_module.validate({"workers": 8})
    with pytest.raises(ValueError):
        settings_module.validate({"auto_interval_minutes": "abc"})
    with pytest.raises(ValueError):
        settings_module.validate({"library_subdir": "../escape"})


# --------------------------------------------------------- catalog_cache
def _item(media_id, done, total, tags=()):
    return {
        "id": media_id, "episode_count": total, "tags": list(tags),
        "library": {"downloaded": done, "total": total},
    }


def test_download_rank():
    assert catalog_cache.download_rank(_item("1", 0, 5)) == 0
    assert catalog_cache.download_rank(_item("2", 2, 5)) == 1
    assert catalog_cache.download_rank(_item("3", 5, 5)) == 2
    assert catalog_cache.download_rank({"id": "4"}) == 0


def test_match_state():
    assert catalog_cache.match_state(_item("1", 0, 5), "undownloaded")
    assert catalog_cache.match_state(_item("2", 2, 5), "partial")
    assert catalog_cache.match_state(_item("3", 5, 5), "downloaded")
    assert not catalog_cache.match_state(_item("3", 5, 5), "undownloaded")
    assert catalog_cache.match_state(_item("3", 5, 5), "all")


def test_match_tags_and_histogram():
    a = _item("1", 0, 5, tags=["都市", "逆袭"])
    b = _item("2", 0, 5, tags=["都市"])
    assert catalog_cache.match_tags(a, {"都市"})
    assert not catalog_cache.match_tags(b, {"都市", "逆袭"})
    assert catalog_cache.match_tags(b, set())
    hist = catalog_cache.tag_histogram([a, b])
    assert hist[0] == {"tag": "都市", "count": 2}


def test_sorted_slice_is_stable():
    items = [_item("a", 5, 5), _item("b", 0, 5), _item("c", 1, 5), _item("d", 0, 5)]
    items.sort(key=catalog_cache.download_rank)
    assert [item["id"] for item in items] == ["b", "d", "c", "a"]


# ------------------------------------------------------------------ hls
def test_hls_remember_and_allow():
    settings = {"base_url": "https://example.com"}
    assert hls.allow_url("https://example.com/a.m3u8", settings)
    assert not hls.allow_url("https://cdn-other.example/a.m3u8", settings)
    hls.remember("https://cdn-other.example/a.m3u8")
    assert hls.allow_url("https://cdn-other.example/a.m3u8", settings)
    assert not hls.allow_url("ftp://example.com/a", settings)


def test_hls_dynamic_hosts_expire(monkeypatch):
    settings = {"base_url": "https://example.com"}
    hls.remember("https://ttl-test.example/a.m3u8")
    assert hls.allow_url("https://ttl-test.example/a.m3u8", settings)
    real_time = hls.time.time
    monkeypatch.setattr(hls.time, "time", lambda: real_time() + hls.DYNAMIC_HOST_TTL + 1)
    assert not hls.allow_url("https://ttl-test.example/a.m3u8", settings)


def test_hls_rewrite_playlist():
    settings = {"base_url": "https://example.com"}
    hls.remember("https://cdn.example/seg0.ts")
    text = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://example.com/key"\nhttps://cdn.example/seg0.ts\n'
    out = hls.rewrite_playlist(text, "https://cdn.example/index.m3u8", settings)
    assert 'URI="/api/hls?u=' in out
    assert out.splitlines()[-1].startswith("/api/hls?u=")
