"""
OpenLAD Model Client - Thread-safe + Exception Propagation + Connection Reuse
Directly inherits mature implementation from predecessor, fully generalized, no industry-specific content
"""
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

import requests

from ..config import settings
from ..retrieval.truncation import tail_carries_output_contract, truncate_to_fit

logger = logging.getLogger(__name__)


class EmbeddingError(Exception):
    """Embedding generation failure exception.

    Carries classification so callers can distinguish deterministic
    rejections (HTTP 4xx, e.g. input exceeds the server physical batch —
    retrying the same payload can never succeed) from transient failures.
    """

    def __init__(self, message, status_code=None, kind="other"):
        super().__init__(message)
        self.status_code = status_code
        # "rejected" (HTTP 4xx) | "timeout" | "other"
        self.kind = kind


def _classify_embedding_error(e: Exception) -> tuple[int | None, str]:
    """Extract HTTP status and failure kind from an embedding call error."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(e, requests.exceptions.Timeout):
        return status, "timeout"
    if status is not None and 400 <= status < 500:
        return status, "rejected"
    if status == 500:
        # llama-server reports deterministic payload rejections as HTTP 500
        # with a stable message ("input (N tokens) is too large to process"
        # when exceeding --batch-size) — retrying cannot help.
        body = getattr(getattr(e, "response", None), "text", "") or ""
        if "too large to process" in body:
            return status, "rejected"
    return status, "other"


# Statuses that can plausibly succeed on a second attempt. Any other 4xx is a
# deterministic rejection of this payload: the retry sends the identical request
# and cannot change the outcome, it only hides the real cause behind
# "LLM call failed (attempt 3/3)". The embedding path already classifies 4xx as
# "rejected" for the same reason.
_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class ChatResult:
    """A model reply together with the facts a caller must judge it by.

    ``finish_reason`` used to be published on the client itself
    (``self.last_finish_reason``) for the caller to read back after the call.
    The client is a process-wide singleton, so under concurrency the value
    read back belongs to whichever call finished last, not necessarily the
    caller's own — a truncated reply could then be seen as finished (and
    vice versa). Returning it here binds the reason to the call that
    produced it.

    Attributes:
        text: the reply content ("" when the endpoint produced nothing).
        finish_reason: the endpoint's finish reason; "length" means the
            reply hit the token cap.
    """

    text: str
    finish_reason: str | None = None

    @property
    def hit_token_cap(self) -> bool:
        """The reply ran out of tokens rather than reaching a natural stop."""
        return self.finish_reason == "length"


class ModelClient:
    """Model Client - Thread-safe"""

    def __init__(self):
        # Resolve once through the runtime registry (system DB > env >
        # defaults); hot config updates swap these attrs via reload below.
        from ..services.model_config import get_model_settings
        cfg = get_model_settings()
        self.llm_base_url = cfg["llm_url"]
        self.llm_api_key = cfg["llm_api_key"]
        self.llm_model = cfg["llm_model"]
        self.embedding_base_url = cfg["emb_url"]
        self.embedding_api_key = cfg["emb_api_key"]
        self.embedding_model = cfg["emb_model"]
        # Dedicated OCR/vision endpoint (small OCR model, e.g. OvisOCR2 via
        # llama.cpp). Empty ocr_base_url = not configured; vision calls then
        # use the main LLM endpoint (VLM path).
        self.ocr_base_url = cfg.get("ocr_url", "")
        self.ocr_api_key = cfg.get("ocr_api_key", "")
        self.ocr_model = cfg.get("ocr_model", "")
        self._session = None
        self._lock = threading.Lock()
        # Deprecated per-call mirrors. Both live on this process-wide
        # singleton, so under concurrency they reflect whichever call
        # finished last, not the caller's own — reading them back after a
        # call is unsafe. Kept because the unchanged legacy methods
        # (generate, generate_json) still set them; new callers take the
        # facts from ChatResult / generate_json_strict instead.
        self.last_finish_reason = None
        # Mirror of last_finish_reason for the JSON paths: set when the
        # reply could not be read as a JSON object, cleared on success.
        self.last_json_error: str | None = None

    @property
    def session(self):
        # Double-checked under the lock: concurrent first use from the page
        # threads would otherwise build several Sessions, and every loser's
        # connection pool is leaked (never closed) for the process lifetime.
        if self._session is None:
            with self._lock:
                if self._session is None:
                    self._session = requests.Session()
        return self._session

    @staticmethod
    def _auth_headers(api_key: str) -> dict:
        """Authorization for OpenAI-compatible endpoints. The key always
        resolves to at least "123", so local llama.cpp (which ignores it)
        and cloud providers are served by one code path."""
        return {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def generate(self, prompt: str, system_prompt: str = None,
                 max_tokens: int = 2048, temperature: float = 0.7,
                 json_mode: bool = False, json_array_mode: bool = False,
                 keep_tail: bool | None = None) -> str:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        return self._chat_completion(messages, max_tokens, temperature, json_mode,
                                     json_array_mode=json_array_mode,
                                     keep_tail=keep_tail)

    @property
    def ocr_endpoint_available(self) -> bool:
        """A dedicated OCR/vision endpoint is configured."""
        return bool(self.ocr_base_url)

    def generate_with_image(self, prompt: str, image_path: str,
                            endpoint: str,
                            system_prompt: str = None,
                            max_tokens: int = 2048, temperature: float = 0.3,
                            max_image_size: int = 1024) -> str:
        """Vision call. endpoint is REQUIRED — callers must declare intent.

        endpoint="auto": route to the dedicated OCR endpoint when
        configured, else the main LLM endpoint (only transcription-like
        callers should use this). endpoint="llm"|"ocr" force a specific
        backend ("ocr" falls back to LLM when unset). No default: a new
        call site without an explicit endpoint fails loudly at import time
        instead of silently being routed to the OCR model.

        Failure contract: image load/encode problems raise RuntimeError
        with the real reason — callers wrap per-element and decide how to
        degrade. A returned "" means ONLY that the endpoint produced no
        content (the endpoint layer logs permanent rejections loudly);
        it never masks a local image failure anymore."""
        import base64 as b64
        from io import BytesIO as Bio

        lower_path = image_path.lower()
        if lower_path.endswith('.png'):
            mime_type = "image/png"
            output_format = "PNG"
        elif lower_path.endswith('.jpg') or lower_path.endswith('.jpeg'):
            mime_type = "image/jpeg"
            output_format = "JPEG"
        elif lower_path.endswith('.gif'):
            mime_type = "image/gif"
            output_format = "JPEG"
        elif lower_path.endswith('.bmp'):
            mime_type = "image/bmp"
            output_format = "JPEG"
        else:
            mime_type = "image/jpeg"
            output_format = "JPEG"

        try:
            from PIL import Image
        except ImportError as e:
            raise RuntimeError("PIL/Pillow not installed") from e

        try:
            with Image.open(image_path) as img:
                if img.mode in ('RGBA', 'P'):
                    img = img.convert('RGB')
                width, height = img.size
                max_side = max(width, height)
                if max_side > max_image_size:
                    ratio = max_image_size / max_side
                    img = img.resize(
                        (int(width * ratio), int(height * ratio)),
                        Image.LANCZOS
                    )
                buffer = Bio()
                img.save(buffer, format=output_format, quality=85)
                image_data = buffer.getvalue()
        except Exception as e:
            raise RuntimeError(f"Image load/encode failed {image_path}: {e}") from e

        base64_image = b64.b64encode(image_data).decode('utf-8')
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": f"data:{mime_type};base64,{base64_image}"
                }}
            ]
        })
        use_ocr = endpoint == "ocr" or (endpoint == "auto" and self.ocr_endpoint_available)
        if use_ocr and self.ocr_endpoint_available:
            return self._chat_completion(
                messages, max_tokens, temperature,
                base_url=self.ocr_base_url, model=self.ocr_model or None,
                api_key=self.ocr_api_key)
        return self._chat_completion(messages, max_tokens, temperature)

    def generate_with_image_result(self, prompt: str, image_path: str,
                                   endpoint: str,
                                   system_prompt: str = None,
                                   max_tokens: int = 2048, temperature: float = 0.3,
                                   max_image_size: int = 1024) -> ChatResult:
        """Vision call returning text *and* the reply's finish reason.

        Same contract as :meth:`generate_with_image` (including the failure
        semantics documented there) except the finish reason comes back on
        the returned :class:`ChatResult` instead of being read off ``self``
        afterwards. Use this when the caller must know whether the reply
        was truncated: on the shared singleton a later call can overwrite
        ``last_finish_reason`` before the caller looks at it.
        """
        import base64 as b64
        from io import BytesIO as Bio

        lower_path = image_path.lower()
        if lower_path.endswith('.png'):
            mime_type = "image/png"
            output_format = "PNG"
        elif lower_path.endswith('.jpg') or lower_path.endswith('.jpeg'):
            mime_type = "image/jpeg"
            output_format = "JPEG"
        elif lower_path.endswith('.gif'):
            mime_type = "image/gif"
            output_format = "JPEG"
        elif lower_path.endswith('.bmp'):
            mime_type = "image/bmp"
            output_format = "JPEG"
        else:
            mime_type = "image/jpeg"
            output_format = "JPEG"

        try:
            from PIL import Image
        except ImportError as e:
            raise RuntimeError("PIL/Pillow not installed") from e

        try:
            with Image.open(image_path) as img:
                if img.mode in ('RGBA', 'P'):
                    img = img.convert('RGB')
                width, height = img.size
                max_side = max(width, height)
                if max_side > max_image_size:
                    ratio = max_image_size / max_side
                    img = img.resize((int(width * ratio), int(height * ratio)))
                buffer = Bio()
                img.save(buffer, format=output_format)
                b64_data = b64.b64encode(buffer.getvalue()).decode('utf-8')
        except Exception as e:
            raise RuntimeError(f"image load/encode failed for {image_path}: {e}") from e

        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": f"data:{mime_type};base64,{b64_data}"}},
            ],
        })

        use_ocr = endpoint == "ocr" or (endpoint == "auto" and self.ocr_endpoint_available)
        if use_ocr and self.ocr_endpoint_available:
            return self._chat_completion_result(
                messages, max_tokens, temperature,
                base_url=self.ocr_base_url, model=self.ocr_model or None,
                api_key=self.ocr_api_key)
        return self._chat_completion_result(messages, max_tokens, temperature)

    def _chat_completion(self, messages: list, max_tokens: int = 2048,
                         temperature: float = 0.7, json_mode: bool = False,
                         json_array_mode: bool = False,
                         base_url: str | None = None, model: str | None = None,
                         api_key: str | None = None,
                         keep_tail: bool | None = None) -> str:
        """Text-only wrapper over :meth:`_chat_completion_result`."""
        return self._chat_completion_result(
            messages, max_tokens, temperature, json_mode, json_array_mode,
            base_url, model, api_key, keep_tail=keep_tail).text

    @staticmethod
    def prompt_char_limit(max_tokens: int) -> int:
        """Return the prompt budget after reserving output and protocol space.

        Prompt and completion share one model context window. The old guard used
        the whole window for the prompt and therefore accepted requests that were
        already too large before the model generated its first token.
        """
        cfg = settings.CONTEXT_CONFIG
        context_tokens = cfg["llm_max_tokens"]
        output_tokens = max(0, int(max_tokens))
        available_tokens = max(1, context_tokens - output_tokens)
        protocol_reserve = cfg["prompt_protocol_reserve_chars"]
        return max(1000, int(available_tokens * cfg["token_to_char_ratio"])
                   - protocol_reserve)

    @staticmethod
    def _keep_tail_for(text: str, keep_tail: bool | None) -> bool:
        """Resolve the caller's choice; auto-detect only when it was not given.

        An explicit ``False`` must stay authoritative even when the text happens
        to contain contract words, and an explicit ``True`` must not depend on
        keyword matching (a pack can phrase its contract in its own words).
        """
        if keep_tail is not None:
            return bool(keep_tail)
        return tail_carries_output_contract(text)

    def _chat_completion_result(self, messages: list, max_tokens: int = 2048,
                                temperature: float = 0.7, json_mode: bool = False,
                                json_array_mode: bool = False,
                                base_url: str | None = None, model: str | None = None,
                                api_key: str | None = None,
                                keep_tail: bool | None = None) -> ChatResult:
        """Perform a chat completion and return text plus its finish reason.

        The finish reason is carried on the returned :class:`ChatResult`
        rather than on ``self`` because the client is a process-wide
        singleton shared by every tenant, page thread and background task;
        a caller reading it back off ``self`` would get whichever call
        finished last.

        ``keep_tail`` controls which end of the last message survives a prompt
        budget cut. ``None`` (the default) keeps the head unless the message's
        tail is recognisably an output contract; a caller that knows its prompt
        ends with such a contract should pass ``True`` explicitly. Never pass
        ``True`` for a prompt whose head carries the task or instructions.
        """
        # === Prompt length guard: prevent oversized prompts from crashing llama-server ===
        llm_max_tokens = settings.CONTEXT_CONFIG.get("llm_max_tokens", 131072)
        ratio = settings.CONTEXT_CONFIG.get("token_to_char_ratio", 0.7)
        max_prompt_chars = self.prompt_char_limit(max_tokens)
        total_chars = 0
        for m in messages:
            content = m.get("content", "")
            if isinstance(content, list):
                # Image messages: content is a list of text/image parts —
                # only count the text portion, skip base64 image data
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        total_chars += len(item.get("text", ""))
            else:
                total_chars += len(str(content))
        if total_chars > max_prompt_chars:
            logger.critical(
                f"[MODEL] ⚠️ INCOMING PROMPT EXCEEDS SAFE LIMIT: {total_chars} chars "
                f"(limit={max_prompt_chars}, llm_max_tokens={llm_max_tokens}, ratio={ratio}). "
                f"This would likely crash llama-server. Truncating last message..."
            )
            import traceback
            logger.critical(f"[MODEL] Oversized prompt call stack:\n{''.join(traceback.format_stack())}")
            # Truncate the last (user) message to fit
            overhead = total_chars - len(str(messages[-1].get("content", "")))
            safe_len = max_prompt_chars - overhead
            if safe_len > 1000 and isinstance(messages[-1].get("content"), str):
                old_len = len(messages[-1]["content"])
                messages[-1]["content"] = truncate_to_fit(
                    messages[-1]["content"], safe_len,
                    keep_tail=self._keep_tail_for(messages[-1]["content"], keep_tail))
                logger.critical(f"[MODEL] Truncated last message from {old_len} to {len(messages[-1]['content'])} chars")
            else:
                logger.critical("[MODEL] Cannot safely truncate — overhead alone exceeds limit. Allowing request to proceed with CRITICAL warning.")

        payload = {
            "model": model or self.llm_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature
        }
        # FIX: Always disable thinking mode for all requests to reduce latency
        # and prevent token waste on internal reasoning text
        payload["chat_template_kwargs"] = {"enable_thinking": False}
        if json_mode:
            if json_array_mode:
                payload["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "response",
                        "schema": {
                            "type": "array",
                            "items": {"type": "object"}
                        }
                    }
                }
            else:
                payload["response_format"] = {"type": "json_object"}
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        target_url = (base_url or self.llm_base_url) + "/chat/completions"
        req_headers = self._auth_headers(api_key if api_key is not None else self.llm_api_key)
        max_retries = 3
        timeout = settings.LLM_REQUEST_TIMEOUT
        # llama.cpp turns response_format into a grammar that constrains every
        # token. That decoder can abort a request outright ("unexpected empty
        # grammar stack"), and the call then returns no answer at all. The
        # prompt already asks for JSON and the parser below tolerates fenced or
        # wrapped output, so a grammar rejection is retried without the grammar
        # rather than losing the call. One strip only: a second failure is a
        # real failure and belongs to the retry handler.
        grammar_stripped = False
        for attempt in range(max_retries):
            try:
                response = self.session.post(target_url, json=payload, timeout=timeout,
                                             headers=req_headers)
                if (json_mode and not grammar_stripped
                        and response.status_code >= 500
                        and "grammar" in response.text[:500].lower()):
                    grammar_stripped = True
                    payload.pop("response_format", None)
                    logger.warning(
                        "[MODEL] JSON grammar rejected the request "
                        f"({response.text[:120]!r}); retrying without response_format")
                    continue
                # Handle "context size exceeded" errors — truncate and retry
                if response.status_code == 400:
                    error_text = response.text[:500]
                    if "context" in error_text.lower() and ("exceed" in error_text.lower() or "size" in error_text.lower()):
                        last_content = messages[-1].get("content", "") if messages else ""
                        if isinstance(last_content, str) and len(last_content) > 2000:
                            new_len = len(last_content) // 2
                            # Same head/tail decision as the budget guard: a
                            # retry cut must not drop a trailing output
                            # contract either. Going through the shared helper
                            # also writes the canonical truncation marker.
                            messages[-1]["content"] = truncate_to_fit(
                                last_content, new_len,
                                keep_tail=self._keep_tail_for(last_content, keep_tail))
                            payload["messages"] = messages
                            logger.warning(f"[MODEL] Context exceeded. Truncating last message {len(last_content)} → {new_len} chars, retrying...")
                            continue  # retry with truncated content
                        logger.error(f"[MODEL] Context size error but last msg too short to truncate ({len(last_content)} chars)")
                        return ChatResult(text="")
                # Detect permanent server-side errors that won't benefit from retry
                if response.status_code == 500:
                    error_text = response.text[:500].lower()
                    permanent_errors = [
                        "image input is not supported",
                        "mmproj",
                        "model not found",
                    ]
                    if any(pe in error_text for pe in permanent_errors):
                        logger.error(f"[MODEL] Permanent server error (not retrying): {error_text[:200]}")
                        return ChatResult(text="")
                # Deterministic 4xx rejections are not worth a second identical
                # request; transient statuses fall through to the retry handler.
                if response.status_code >= 400 and response.status_code not in _RETRYABLE_STATUS:
                    logger.error(
                        f"[MODEL] HTTP {response.status_code} rejected by {target_url} "
                        f"(not retrying): {response.text[:200]}"
                    )
                    return ChatResult(text="")
                response.raise_for_status()
                data = response.json()
                msg = data["choices"][0]["message"]
                content = msg.get("content", "") or ""
                finish_reason = data["choices"][0].get("finish_reason")
                # Kept for backward compatibility with callers that still read
                # the attribute; new callers must take the reason from the
                # returned ChatResult instead. On the shared singleton this
                # attribute only ever reflects the most recent call.
                self.last_finish_reason = finish_reason
                # Qwen3.5 thinking mode — if content is empty, model likely exhausted
                # tokens during thinking. Do NOT fall back to reasoning_content.
                if not content.strip() and msg.get("reasoning_content"):
                    logger.warning(f"[MODEL] content empty (reasoning_content={len(msg['reasoning_content'])} chars), "
                                   f"model may have exhausted tokens during thinking. Returning empty.")
                return ChatResult(text=content, finish_reason=finish_reason)
            except Exception as e:
                if (json_mode and not grammar_stripped
                        and "grammar" in str(e).lower()):
                    grammar_stripped = True
                    payload.pop("response_format", None)
                    logger.warning(
                        f"[MODEL] JSON grammar failed the request ({e}); "
                        f"retrying without response_format")
                    continue
                if attempt < max_retries - 1:
                    wait = 2 ** attempt  # exponential backoff: 1s, 2s, 4s
                    logger.warning(f"LLM call failed (attempt {attempt + 1}/{max_retries}): {e}, retrying in {wait}s...")
                    time.sleep(wait)
                else:
                    logger.error(f"LLM call failed ({target_url}): {e}")
                    return ChatResult(text="")
        return ChatResult(text="")

    def generate_json(self, prompt: str, system_prompt: str = None,
                      max_tokens: int = 4096, temperature: float = 0.3,
                      keep_tail: bool | None = None) -> dict[str, Any]:
        """Return the model's reply as a JSON object, or {} if it was not one.

        {} is also a legitimate model answer, so the two cases are distinguished
        by ``self.last_json_error`` (None on success, a reason on failure) rather
        than by the return value. The failure is logged either way; the attribute
        exists so a caller can react instead of silently proceeding with an empty
        result — a planner that found no candidate and a planner whose reply was
        unreadable are not the same situation.

        Deprecated for that purpose: the attribute is set on the process-wide
        client, so a concurrent call can clear or overwrite it between this
        method returning and the caller checking it — an unreadable reply then
        looks like a successful empty answer. Use :meth:`generate_json_strict`,
        which returns the reason alongside the data. Kept unchanged for
        existing callers that have been checked not to rely on that read.
        """
        self.last_json_error = None
        result = self._generate_json_inner(prompt, system_prompt, max_tokens,
                                           temperature, keep_tail=keep_tail)
        if isinstance(result, list) and result and isinstance(result[0], dict):
            return result[0]
        if isinstance(result, dict):
            return result
        self.last_json_error = (
            "no parsable JSON in the model reply" if result is None
            else f"expected a JSON object, got {type(result).__name__}"
        )
        logger.warning(f"[MODEL] generate_json unusable: {self.last_json_error} "
                       f"(prompt {len(prompt)} chars, max_tokens={max_tokens})")
        return {}

    def generate_json_strict(self, prompt: str, system_prompt: str = None,
                             max_tokens: int = 4096,
                             temperature: float = 0.3,
                             keep_tail: bool | None = None) -> tuple[dict[str, Any], str | None]:
        """Return ``(data, error)`` for a JSON reply — the error as a value.

        ``generate_json`` cannot tell "the model answered {}" from "the reply
        was unreadable" by its return value alone, so it publishes the reason
        on ``self.last_json_error`` for the caller to read back. On the shared
        singleton that read is unsafe: a concurrent call clears or overwrites
        the attribute between the return and the caller's check, and an
        unreadable reply is then mistaken for a successful one.

        This method returns the reason alongside the data, so the association
        cannot be broken by another caller. ``error`` is ``None`` on success
        and a human-readable reason otherwise; ``data`` is ``{}`` whenever
        ``error`` is set (and may legitimately be ``{}`` with no error).

        New code should prefer this; ``generate_json`` is kept unchanged for
        existing callers.
        """
        result = self._generate_json_inner(prompt, system_prompt, max_tokens,
                                           temperature, keep_tail=keep_tail)
        if isinstance(result, list) and result and isinstance(result[0], dict):
            return result[0], None
        if isinstance(result, dict):
            return result, None
        error = (
            "no parsable JSON in the model reply" if result is None
            else f"expected a JSON object, got {type(result).__name__}"
        )
        logger.warning(f"[MODEL] generate_json unusable: {error} "
                       f"(prompt {len(prompt)} chars, max_tokens={max_tokens})")
        return {}, error


    def _generate_json_inner(self, prompt: str, system_prompt: str = None,
                              max_tokens: int = 4096, temperature: float = 0.3,
                              json_array_mode: bool = False,
                              keep_tail: bool | None = None) -> Any:
        import re

        def _try_parse(text: str) -> Any:
            if not text:
                return None
            text = text.strip()
            if text.startswith('\ufeff'):
                text = text[1:]

            def _parse_json(candidate: str) -> Any:
                candidate = candidate.strip()
                # Handle markdown code block wrapped JSON (e.g. ```json\n{...}\n```)
                if candidate.startswith('```json'):
                    candidate = candidate[7:]
                elif candidate.startswith('```'):
                    candidate = candidate[3:]
                if candidate.endswith('```'):
                    candidate = candidate[:-3]
                candidate = candidate.strip()
                try:
                    parsed = json.loads(candidate)
                    return parsed
                except Exception:
                    pass
                for brace in ['{', '[']:
                    if brace in candidate:
                        start = candidate.find(brace)
                        end_char = '}' if brace == '{' else ']'
                        depth = 0
                        end = -1
                        for i, c in enumerate(candidate[start:], start):
                            if c == brace:
                                depth += 1
                            elif c == end_char:
                                depth -= 1
                                if depth == 0:
                                    end = i + 1
                                    break
                        if end > start:
                            try:
                                parsed = json.loads(candidate[start:end])
                                return parsed
                            except Exception:
                                pass
                return None

            # Handle DeepSeek "Thinking Process:" prefix — the model outputs thinking text
            # before the JSON response. Extract and parse the JSON portion.
            if "Thinking Process:" in text[:1000]:
                # Strategy 1: find ```json code blocks (most common format)
                json_blocks = list(re.finditer(r'```(?:json)?\s*\n(.*?)\n```', text, re.DOTALL))
                for m in reversed(json_blocks):  # Last block is most likely the actual JSON
                    parsed = _parse_json(m.group(1))
                    if parsed is not None:
                        return parsed
                # Strategy 2: find JSON after the thinking text
                # The thinking text ends before the JSON. Look for { or [ near the end.
                for brace in ['{', '[']:
                    last_idx = text.rfind(brace)
                    if last_idx > 0:
                        try:
                            parsed = json.loads(text[last_idx:])
                            return parsed
                        except Exception:
                            pass
                # Strategy 3: fall through to standard parsing on the full text

            if "<think>" in text:
                text_without_think = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
                parsed = _parse_json(text_without_think)
                if parsed is not None:
                    return parsed
                think_match = re.search(r'<think>(.*?)</think>', text, re.DOTALL)
                if think_match:
                    parsed = _parse_json(think_match.group(1))
                    if parsed is not None:
                        return parsed
            else:
                parsed = _parse_json(text)
                if parsed is not None:
                    return parsed

            return None

        result = self.generate(prompt, system_prompt, max_tokens, temperature,
                              json_mode=True, json_array_mode=json_array_mode,
                              keep_tail=keep_tail)
        logger.info(f"[MODEL] generate_json raw len={len(result)}, preview={result[:200]!r}")
        parsed = _try_parse(result)
        if parsed is not None:
            return parsed
        logger.error(f"[MODEL] JSON parsing failed, raw={result[:500]!r}")
        return None

    def embed(self, text: str) -> list[float]:
        """Get embedding vector"""
        max_chars = settings.EMBEDDING_CONFIG["max_embed_chars"]
        if len(text) > max_chars:
            text = text[:max_chars]
            logger.warning(f"[EMBED] Input truncated to {max_chars} chars")
        try:
            response = self.session.post(
                f"{self.embedding_base_url}/embeddings",
                json={"model": self.embedding_model, "input": text},
                timeout=60,
                headers=self._auth_headers(self.embedding_api_key),
            )
            response.raise_for_status()
            result = response.json()
            return result["data"][0]["embedding"]
        except Exception as e:
            status, kind = _classify_embedding_error(e)
            raise EmbeddingError(f"Embedding call failed: {e}", status_code=status, kind=kind) from e

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        max_chars = settings.EMBEDDING_CONFIG["max_embed_chars"]
        n_long = sum(1 for t in texts if len(t) > max_chars)
        if n_long:
            # Was a silent truncation — surface it: exceeding chunks mean the
            # ingestion chunking did not respect the physical batch budget.
            logger.warning(
                f"[EMBED] {n_long}/{len(texts)} chunk(s) exceed {max_chars} chars "
                f"(physical batch {settings.EMBEDDING_CONFIG['max_input_tokens']} tokens, "
                f"OPENLAD_EMB_MAX_INPUT_TOKENS) — truncated")
        truncated = [t[:max_chars] for t in texts]
        try:
            response = self.session.post(
                f"{self.embedding_base_url}/embeddings",
                json={"model": self.embedding_model, "input": truncated},
                timeout=settings.EMBEDDING_REQUEST_TIMEOUT,
                headers=self._auth_headers(self.embedding_api_key),
            )
            response.raise_for_status()
            result = response.json()
            return [d["embedding"] for d in result["data"]]
        except Exception as e:
            status, kind = _classify_embedding_error(e)
            raise EmbeddingError(f"Embedding batch call failed: {e}", status_code=status, kind=kind) from e


_model_client = None
_model_lock = threading.Lock()


def get_model_client() -> ModelClient:
    global _model_client
    if _model_client is None:
        with _model_lock:
            if _model_client is None:
                _model_client = ModelClient()
    return _model_client


def reload_model_client() -> bool:
    """Hot-swap endpoint/key/model on the live singleton (admin UI save).

    Field assignment is atomic-reference per attribute; a query already in
    flight keeps the old string it captured, the next request uses the new
    backend. Returns True if a live client was updated.
    """
    global _model_client
    from ..services.model_config import get_model_settings
    cfg = get_model_settings()
    with _model_lock:
        if _model_client is None:
            return False
        c = _model_client
        c.llm_base_url = cfg["llm_url"]
        c.llm_api_key = cfg["llm_api_key"]
        c.llm_model = cfg["llm_model"]
        c.embedding_base_url = cfg["emb_url"]
        c.embedding_api_key = cfg["emb_api_key"]
        c.embedding_model = cfg["emb_model"]
        c.ocr_base_url = cfg["ocr_url"]
        c.ocr_api_key = cfg["ocr_api_key"]
        c.ocr_model = cfg["ocr_model"]
    logger.info(
        "[MODEL] client hot-reloaded: llm=%s/%r emb=%s/%r ocr=%s/%r",
        cfg["llm_url"], cfg["llm_model"], cfg["emb_url"], cfg["emb_model"],
        cfg["ocr_url"] or "(disabled)", cfg["ocr_model"],
    )
    return True
