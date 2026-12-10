"""A chat or completions body that does not fit the request model is the
caller's mistake: 400 with the field named, not a 500."""

import pytest
from fastapi import HTTPException

from backend.models.protocols import LLMCompletionsRequest, LLMRequest
from backend.routers.completions import _build_request

KEY = "sk-rc-0123456789abcdef"


@pytest.mark.parametrize("request_class", [LLMRequest, LLMCompletionsRequest])
def test_missing_model_is_400(request_class):
    with pytest.raises(HTTPException) as exc:
        _build_request(request_class, user_id=KEY)
    assert exc.value.status_code == 400
    assert exc.value.detail.startswith("model:")


def test_wrong_type_is_400_and_names_the_field():
    with pytest.raises(HTTPException) as exc:
        _build_request(LLMRequest, user_id=KEY, model="a/b/c", temperature="hot")
    assert exc.value.status_code == 400
    assert exc.value.detail.startswith("temperature:")


def test_error_does_not_carry_the_api_key():
    """The key is one of the fields, and Pydantic's own message quotes the
    input: neither the detail nor a chained exception may include it."""
    with pytest.raises(HTTPException) as exc:
        _build_request(LLMRequest, user_id=KEY)
    assert "sk-rc" not in exc.value.detail
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__


def test_valid_body_builds_the_request():
    request = _build_request(LLMRequest, user_id=KEY, model="a/b/c")
    assert request.model == "a/b/c"
