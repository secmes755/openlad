"""A prompt cut for budget must not silently discard its output contract.

The model client's size guard used to keep the head of an oversized prompt and
the 400 retry path used a bare slice. Both dropped a trailing contract (the JSON
schema, the field list, "Output only JSON"), and the resulting reply was read by
the caller as a negative result rather than as a malformed request.

These tests pin the two properties that matter: a recognised trailing contract
survives the cut, and the cut still fits the budget.
"""
from core.models.client import ModelClient
from core.retrieval.truncation import MARKER, truncate_to_fit


class _Response:
    def __init__(self, status_code=200, text="", data=None):
        self.status_code = status_code
        self.text = text
        self._data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._data


class _Session:
    """Stub transport that records each request payload."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.payloads = []

    def post(self, _url, json=None, **_kwargs):
        self.payloads.append(json)
        return self.responses.pop(0)


def _client(results, prompt_limit):
    c = ModelClient.__new__(ModelClient)
    c.llm_base_url = "http://llm.invalid/v1"
    c.llm_api_key = "k"
    c.llm_model = "test-model"
    c._session = _Session(results)
    c._lock = None
    # Keep the test independent of the deployment's context size.
    c.prompt_char_limit = lambda _max_tokens: prompt_limit
    return c


def _reply(text="answer"):
    return _Response(data={"choices": [{"message": {"content": text},
                                        "finish_reason": "stop"}]})


CONTRACT = (
    '\nOutput JSON:\n'
    '{"passed": true, "issues": [], "corrected_answer": "Corrected answer"}\n'
    "Output only JSON."
)


def test_oversized_prompt_keeps_a_trailing_output_contract():
    budget = 1200
    prompt = "Evidence line that is safe to drop.\n" * 400 + CONTRACT
    assert len(prompt) > budget

    c = _client([_reply()], prompt_limit=budget)
    c._chat_completion_result([{"role": "user", "content": prompt}],
                              max_tokens=100)

    sent = c._session.payloads[0]["messages"][-1]["content"]
    assert len(sent) <= budget
    assert MARKER in sent
    assert '"passed": true' in sent
    assert "Output only JSON." in sent


def test_oversized_prompt_without_a_contract_still_keeps_the_head():
    """Tail preservation is selective: dropping the task instead is no fix."""
    budget = 1200
    prompt = ("HEAD-SENTINEL\n" + "Evidence line that is safe to drop.\n" * 400
              + "TAIL-SENTINEL")
    assert len(prompt) > budget

    c = _client([_reply()], prompt_limit=budget)
    c._chat_completion_result([{"role": "user", "content": prompt}],
                              max_tokens=100)

    sent = c._session.payloads[0]["messages"][-1]["content"]
    assert len(sent) <= budget
    assert sent.startswith("HEAD-SENTINEL")
    assert "TAIL-SENTINEL" not in sent


def test_context_exceeded_retry_goes_through_truncate_to_fit_and_keeps_contract():
    prompt = "Evidence line that is safe to drop.\n" * 200 + CONTRACT
    assert len(prompt) > 2000
    retry_budget = len(prompt) // 2

    c = _client(
        [
            _Response(status_code=400, text="context size exceeded"),
            _reply(),
        ],
        prompt_limit=100000,
    )
    result = c._chat_completion_result([{"role": "user", "content": prompt}],
                                       max_tokens=100)
    assert result.text == "answer"
    assert len(c._session.payloads) == 2

    sent = c._session.payloads[1]["messages"][-1]["content"]
    assert len(sent) <= retry_budget
    assert MARKER in sent
    assert '"passed": true' in sent
    assert "Output only JSON." in sent
    assert "[TRUNCATED — context size exceeded]" not in sent


def test_tail_truncation_also_respects_the_hard_budget():
    text = "head " * 200 + CONTRACT
    out = truncate_to_fit(text, 100, keep_tail=True)
    assert len(out) <= 100
    assert "Output only JSON." in out
