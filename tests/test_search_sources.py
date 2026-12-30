"""Explicit source selection must not contact unrelated connections."""

from fastapi.testclient import TestClient

from cinebridge.app import create_app
from cinebridge.engine import BUILTIN_SOURCE_ID


def test_search_source_scope_and_cache(tmp_path, monkeypatch):
    app = create_app(tmp_path, worker=False, use_default_source=True)
    client = TestClient(app)
    store = app.state.store
    store.cache_resource({"title": "样片"}, "import")
    calls = []

    class Stub:
        def __init__(self, conn):
            self.id = conn["id"]
            self.http = self

        def search(self, query):
            calls.append(self.id)
            return [{"title": query, "ref": "same-ref"}]

        def close(self):
            pass

    monkeypatch.setattr(app.state.engine, "source", Stub)

    def sources():
        return client.get("/api/cue/state").json()["search_sources"]

    def search(source_id=""):
        return client.get("/api/search", params={"q": "样片", "source_id": source_id})

    local = {"id": "import", "name": "本地导入"}
    assert sources() == [{"id": BUILTIN_SOURCE_ID, "name": "云端片源网关"}, local]
    assert [r["source_id"] for r in search("import").json()["items"]] == ["import"]
    assert search("unknown").status_code == 400
    assert not calls
    assert [r["source_id"] for r in search(BUILTIN_SOURCE_ID).json()["items"]] == [BUILTIN_SOURCE_ID]
    assert calls == [BUILTIN_SOURCE_ID]
    calls.clear()
    for key in ("a", "b", "disabled"):
        store.save_connection(
            {
                "id": key,
                "kind": "gateway",
                "name": key.upper(),
                "enabled": key != "disabled",
                "config": {"url": "https://example.com", "token": "private"},
            }
        )
    assert sources() == [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}, local]
    assert search(BUILTIN_SOURCE_ID).status_code == 400
    assert search("disabled").status_code == 400
    assert not calls
    for key in ["b", "a", "b"]:
        assert [r["source_id"] for r in search(key).json()["items"]] == [key]
    assert calls == ["b", "a"]
    assert [r["source_id"] for r in search().json()["items"]] == ["import", "a", "b"]
    assert calls == ["b", "a", "a", "b"]
    store.delete_connection("b")
    assert search("b").status_code == 400
    assert calls == ["b", "a", "a", "b"]
