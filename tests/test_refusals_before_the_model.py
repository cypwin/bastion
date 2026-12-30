"""Which answers of Ollama mean that it never touched the model."""

from __future__ import annotations

import pytest

from bastion.constants import refused_untouched


@pytest.mark.parametrize(("status", "text", "untouched"), [
    (404, "model 'a:1b' not found", True),
    (400, '"a:1b" does not support thinking', True),
    (400, "invalid think value: \"much\"", True),
    (400, "the input length exceeds the context length", False),
    (400, "", False),
    (500, "the model does not support this and stopped", False),
    (200, "does not support", False),
])
def test_only_an_early_refusal_leaves_the_model_untouched(
    status: int, text: str, untouched: bool,
) -> None:
    assert refused_untouched(status, text) is untouched
