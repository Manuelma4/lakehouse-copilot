import pytest
from pydantic import ValidationError

from arena_copilot.tools import Args, ollama_tool_definitions


def test_match_status_schema_agrees_with_runtime_validation():
    tool = next(item['function'] for item in ollama_tool_definitions() if item['function']['name'] == 'list_matches')
    statuses = tool['parameters']['properties']['status']['enum']
    assert set(statuses) == {'scheduled', 'running', 'finished', 'cancelled', 'postponed'}
    for status in statuses:
        assert Args(status=status).status == status
    with pytest.raises(ValidationError):
        Args(status='unknown')
