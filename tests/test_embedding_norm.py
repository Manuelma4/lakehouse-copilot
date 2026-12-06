import httpx
import numpy as np
import pytest

from arena_copilot.retrieval import embed


def test_finite_embeddings_keep_their_direction_at_different_scales(monkeypatch):
    rows = [[3 * scale, -4 * scale, *([0] * 766)] for scale in (1e-30, 1, 1e30)]
    response = httpx.Response(200, json={"embeddings": rows}, request=httpx.Request("POST", "http://unused/api/embed"))
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: response)

    vectors = embed(["tiny", "ordinary", "large"], "http://unused", "nomic")

    assert vectors.dtype == np.float32
    np.testing.assert_allclose(vectors[:, :2], [[0.6, -0.8]] * 3, atol=1e-7)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), [1, 1, 1], atol=1e-7)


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
