import httpx
import numpy as np
import pytest

from arena_copilot.retrieval import EmbeddingResponseError, embed


def test_finite_embeddings_keep_their_direction_at_different_scales(monkeypatch):
    rows = [[3 * scale, -4 * scale, *([0] * 766)] for scale in (1e-30, 1, 1e30)]
    response = httpx.Response(200, json={"embeddings": rows}, request=httpx.Request("POST", "http://unused/api/embed"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)

    vectors = embed(["tiny", "ordinary", "large"], "http://unused", "nomic")

    assert vectors.dtype == np.float32
    np.testing.assert_allclose(vectors[:, :2], [[0.6, -0.8]] * 3, atol=1e-7)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), [1, 1, 1], atol=1e-7)


@pytest.mark.parametrize("coordinate", [True, False, "0.5", "1"])
def test_embedding_batch_rejects_non_numeric_json_coordinates(monkeypatch, coordinate):
    rows = [[1, *([0] * 767)], [1, *([0] * 766), coordinate]]
    response = httpx.Response(200, json={"embeddings": rows}, request=httpx.Request("POST", "http://unused/api/embed"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)
    with pytest.raises(EmbeddingResponseError, match="768-dimensional"):
        embed(["first", "second"], "http://unused", "nomic")


def test_zero_embedding_has_no_direction(monkeypatch):
    response = httpx.Response(200, json={"embeddings": [[0] * 768]},
                              request=httpx.Request("POST", "http://unused/api/embed"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)

    with pytest.raises(ValueError, match="nonzero"):
        embed(["zero"], "http://unused", "nomic")


@pytest.mark.parametrize("payload", [{}, {"embeddings": [["invalid"]]}, {"embeddings": [[0] * 768]}])
def test_malformed_model_embedding_is_a_backend_failure(tmp_path, monkeypatch, payload):
    from fastapi.testclient import TestClient

    from arena_copilot.agent import Copilot
    from arena_copilot.api import create_app
    from arena_copilot.snapshot import default_fixture

    response = httpx.Response(200, json=payload, request=httpx.Request("POST", "http://unused/api/embed"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)
    agent = Copilot(default_fixture(), tmp_path)
    monkeypatch.setattr(agent.retriever, "load_vectors", lambda model: np.ones((len(agent.retriever.documents), 768)))

    with TestClient(create_app(agent), raise_server_exceptions=False) as client:
        result = client.post("/chat", json={"question": "List football evidence", "mode": "evidence",
                                            "retrieval": "hybrid"})
        assert result.status_code == 503
        assert "Embedding model returned an invalid response" in result.json()["detail"]
        assert client.get("/health").status_code == 200


def test_expired_hybrid_retrieval_returns_timeout_before_requesting_embeddings(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from arena_copilot import agent as coordinator
    from arena_copilot.api import create_app
    from arena_copilot.snapshot import default_fixture

    instance = coordinator.Copilot(default_fixture(), tmp_path)
    original = instance.retriever.search
    dispatched = []

    def search(*args, **kwargs):
        dispatched.append(kwargs["base_url"])
        if kwargs["base_url"] is not None:
            return []
        return original(*args, **kwargs)

    monkeypatch.setattr(coordinator, "remaining", lambda: 0.0)
    monkeypatch.setattr(instance.retriever, "search", search)
    with TestClient(create_app(instance)) as client:
        request = {"question": "List football evidence", "mode": "evidence"}
        hybrid = client.post("/chat", json={**request, "retrieval": "hybrid"})
        assert hybrid.status_code == 504
        assert dispatched == []
        assert client.post("/chat", json={**request, "retrieval": "lexical"}).status_code == 200
        assert dispatched == [None]


def test_duplicate_embedding_arrays_are_ambiguous(monkeypatch):
    import json

    body = '{"embeddings":[],"embeddings":' + json.dumps([[1] * 768]) + '}'
    response = httpx.Response(200, content=body, request=httpx.Request("POST", "http://unused/api/embed"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)
    with pytest.raises(EmbeddingResponseError):
        embed(["fixture"], "http://unused", "nomic")


@pytest.mark.parametrize("query", [False, True])
@pytest.mark.parametrize("metadata", [
    {"model": "other"}, {"model": None}, {"model": "nomic:v2:latest"}, {"error": "failed"},
])
def test_same_dimension_does_not_make_embedding_spaces_interchangeable(monkeypatch, metadata, query):
    def reply(url, **kwargs):
        return httpx.Response(200, json={**metadata, "embeddings": [[1] * 768]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", reply)
    with pytest.raises(EmbeddingResponseError):
        embed(["fixture"], "http://unused", "nomic:v2", query=query)


def test_embedding_default_tag_preserves_the_registry_port(monkeypatch):
    def reply(url, **kwargs):
        return httpx.Response(200, json={"model": "registry:5000/nomic:latest", "embeddings": [[1] * 768]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", reply)
    assert embed(["fixture"], "http://unused", "registry:5000/nomic").shape == (1, 768)
