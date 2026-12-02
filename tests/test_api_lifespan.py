from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from arena_copilot import api


def test_failed_startup_closes_the_live_registry(monkeypatch):
    registry = Mock()
    monkeypatch.setattr(api, "load_dotenv", lambda: None)
    monkeypatch.setattr(api, "Copilot", Mock(side_effect=RuntimeError("cannot load snapshot")))

    with pytest.raises(RuntimeError, match="cannot load snapshot"):
        with TestClient(api.create_app(live=registry)):
            pytest.fail("the server started without its snapshot")

    registry.close.assert_called_once_with()


def test_shutdown_closes_other_resources_when_a_close_fails(tmp_path, monkeypatch):
    copilot = Mock(state=tmp_path)
    live = Mock()
    live.close.side_effect = RuntimeError("live cleanup failed")
    research = Mock()
    registry = Mock()
    monkeypatch.setattr(api, "load_dotenv", lambda: None)
    monkeypatch.setattr(api, "LiveCopilot", Mock(return_value=live))
    monkeypatch.setattr(api, "ResearchCopilot", Mock(return_value=research))

    with pytest.raises(RuntimeError, match="live cleanup failed"):
        with TestClient(api.create_app(copilot=copilot, research=object(), live=registry)):
            pass

    for resource in (copilot, live, research, registry):
        resource.close.assert_called_once_with()
