from services.cache import cached_json, clear


def test_memory_cache_skips_second_load(monkeypatch):
    clear()
    monkeypatch.delenv("REDIS_URL", raising=False)
    calls = {"n": 0}

    def load():
        calls["n"] += 1
        return [{"ok": True}]

    assert cached_json("unit", 30, load) == [{"ok": True}]
    assert cached_json("unit", 30, load) == [{"ok": True}]
    assert calls["n"] == 1
    clear()


def test_broken_redis_falls_back_to_memory(monkeypatch):
    clear()
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    calls = {"n": 0}

    def load():
        calls["n"] += 1
        return {"value": 1}

    assert cached_json("fallback", 30, load) == {"value": 1}
    assert cached_json("fallback", 30, load) == {"value": 1}
    assert calls["n"] == 1
    clear()
