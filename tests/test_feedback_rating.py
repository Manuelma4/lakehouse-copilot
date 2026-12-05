import pytest
from pydantic import ValidationError

from arena_copilot.agent import Copilot
from arena_copilot.api import FeedbackRequest
from arena_copilot.research_agent import ResearchCopilot


@pytest.mark.parametrize('rating', [True, 1.0, -1.0, '1'])
def test_feedback_ratings_are_exact_json_integers(rating):
    with pytest.raises(ValidationError, match='rating'):
        FeedbackRequest(trace_id='0' * 32, rating=rating)
    for service in (Copilot, ResearchCopilot):
        with pytest.raises(ValueError, match='Invalid (?:research )?feedback'):
            service.feedback(object(), '0' * 32, rating)


@pytest.mark.parametrize('rating', [-1, 1])
def test_feedback_keeps_the_two_integer_ratings(rating):
    assert FeedbackRequest(trace_id='0' * 32, rating=rating).rating == rating
