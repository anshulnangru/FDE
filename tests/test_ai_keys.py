"""Fallback keys: a key that times out or is rate-limited is cooled down and the next key answers."""
import httpx

import ai


def _setup(monkeypatch, replies):
    monkeypatch.setattr(ai, "_cool", {})
    monkeypatch.setattr(ai, "config", lambda: {"providers": {"groq": {"base_url": "https://x.test", "key_env": ["K1", "K2", "K3"]}}})
    env = {"K1": "one", "K2": "two", "K3": "three"}
    monkeypatch.setattr(ai, "key", lambda n: env.get(n, ""))
    used = []

    def post(url, json, timeout, headers):
        k = headers["Authorization"].split()[1]
        used.append(k)
        r = replies[k]
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r, json={"choices": [{"message": {"content": "hi"}}]}, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", post)
    return used


def test_timeout_moves_to_next_key(monkeypatch):
    used = _setup(monkeypatch, {"one": httpx.ReadTimeout("slow"), "two": 429, "three": 200})
    text, meta = ai.chat([{"provider": "groq", "model": "m"}], "", "q", json_mode=False)
    assert text == "hi" and used == ["one", "two", "three"] and meta["model"] == "m"
    used.clear()  # cooled keys are skipped on the next call
    ai.chat([{"provider": "groq", "model": "m"}], "", "q", json_mode=False)
    assert used == ["three"]


def test_all_keys_failing_is_unavailable(monkeypatch):
    used = _setup(monkeypatch, {"one": 500, "two": httpx.ConnectTimeout("x"), "three": 429})
    try:
        ai.chat([{"provider": "groq", "model": "m"}], "", "q", json_mode=False)
        raise AssertionError("expected Unavailable")
    except ai.Unavailable as e:
        assert "key 1" in str(e) and "key 3" in str(e)
    used.clear()  # every key is cooling down: the next call fails at once, without calling the provider
    try:
        ai.chat([{"provider": "groq", "model": "m"}], "", "q", json_mode=False)
        raise AssertionError("expected Unavailable")
    except ai.Unavailable:
        assert used == []
