"""Optional LLM translation backend (free, local, no paid API).

Two ways to plug an LLM in:

* ``JP2H_LLM_URL``  - any OpenAI-compatible server (Ollama, llama.cpp, vLLM,
  LM Studio). Great on a dev box.
* ``JP2H_LLM_MODEL`` - a Hugging Face instruct model loaded in-process with
  transformers. On a T4/P100 Colab worker a 3B model in bf16/fp16 fits and gives
  far more natural Hindi than a small NMT model.

Both paths translate the *whole scene* at once so pronouns, names and tone stay
consistent across lines. Every answer is validated; lines that fail validation
fall back to NLLB, so a bad generation can never break a job.
"""

from __future__ import annotations

import json
import logging
import re

import httpx

from .config import Settings

log = logging.getLogger("jp2h.llm")

SYSTEM_PROMPT = (
    "You are a professional subtitle and dubbing translator working from Japanese into Hindi. "
    "You will receive a JSON array of Japanese dialogue lines from one scene, in order. "
    "Translate every line into natural, colloquial spoken Hindi that a dubbing artist can perform. "
    "Rules:\n"
    "- Keep the same number of lines and the same order.\n"
    "- Translate meaning, not words. Use everyday conversational Hindi, not literary Hindi.\n"
    "- Keep character names, places and brands in their usual Hindi transliteration.\n"
    "- Match the register of the speaker (casual speech stays casual).\n"
    "- Keep each line about as long as the Japanese line so it fits the timing.\n"
    "- Never add explanations, notes, or romanisation.\n"
    "Return ONLY a JSON array of Hindi strings, without markdown fences or any other text."
)


def _extract_json_array(text: str) -> list[str] | None:
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list) and all(isinstance(item, str) for item in data):
            return data
    return None


_NUMBERED = re.compile(r"^\s*\d+\s*[.)\-:]\s*(.+?)\s*$", re.MULTILINE)
_QUOTED = re.compile(r'"([^"\n]{2,})"')


def _parse_lines(text: str, expected: int) -> list[str] | None:
    """Parse model output tolerantly: JSON array, numbered list, quoted strings."""
    parsed = _extract_json_array(text)
    if parsed is not None and len(parsed) == expected:
        return parsed

    numbered = [match.group(1).strip() for match in _NUMBERED.finditer(text)]
    numbered = [line for line in numbered if _HINDI_RE.search(line)]
    if len(numbered) == expected:
        return numbered

    quoted = [match.group(1).strip() for match in _QUOTED.finditer(text)]
    quoted = [line for line in quoted if _HINDI_RE.search(line)]
    if len(quoted) == expected:
        return quoted

    lines = [line.strip().strip('",') for line in text.strip().splitlines()]
    lines = [line for line in lines if line and _HINDI_RE.search(line)]
    if len(lines) == expected:
        return lines
    return None


class LlmTranslator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._model = None
        self._tokenizer = None
        self._failed = False

    @property
    def kind(self) -> str:
        if self.settings.llm_url:
            return "http"
        if self.settings.llm_model:
            return "local"
        return "off"

    @property
    def available(self) -> bool:
        if self.settings.translation_backend == "nllb":
            return False
        return self.kind != "off" and not self._failed

    # ------------------------------------------------------------------ local
    def _ensure_local(self) -> bool:
        if self._model is not None:
            return True
        if not self.settings.llm_model:
            return False
        try:
            import torch  # noqa: PLC0415
            from transformers import AutoModelForCausalLM, AutoTokenizer  # noqa: PLC0415

            device = self.settings.resolved_device
            dtype = torch.float16 if device == "cuda" else torch.float32
            self._tokenizer = AutoTokenizer.from_pretrained(
                self.settings.llm_model, cache_dir=str(self.settings.model_dir / "hf")
            )
            self._model = AutoModelForCausalLM.from_pretrained(
                self.settings.llm_model,
                dtype=dtype,
                cache_dir=str(self.settings.model_dir / "hf"),
                device_map=device if device == "cuda" else None,
            )
            if device != "cuda":
                self._model.to("cpu")
            self._model.eval()
            return True
        except Exception:
            log.warning("local LLM unavailable, falling back to NLLB", exc_info=True)
            self._failed = True
            self._model = None
            return False

    def _generate_local(self, messages: list[dict], max_new_tokens: int) -> str:
        import torch  # noqa: PLC0415

        assert self._tokenizer is not None and self._model is not None
        prompt = self._tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = self._tokenizer(prompt, return_tensors="pt").to(self._model.device)
        with torch.inference_mode():
            output = self._model.generate(
                **inputs,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                repetition_penalty=1.05,
                pad_token_id=self._tokenizer.pad_token_id or self._tokenizer.eos_token_id,
            )
        generated = output[0][inputs["input_ids"].shape[1] :]
        return self._tokenizer.decode(generated, skip_special_tokens=True)

    # ------------------------------------------------------------------- http
    def _generate_http(self, messages: list[dict], max_new_tokens: int) -> str:
        url = self.settings.llm_url.rstrip("/")
        if not url.endswith("/v1/chat/completions"):
            url += "/v1/chat/completions"
        payload = {
            "model": self.settings.llm_http_model or "qwen2.5:7b-instruct",
            "temperature": 0.1,
            "max_tokens": max_new_tokens,
            "stream": False,
            "messages": messages,
        }
        with httpx.Client(timeout=180.0) as client:
            response = client.post(url, json=payload)
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"]

    # -------------------------------------------------------------------- api
    def translate(self, lines: list[str], progress=None) -> list[str] | None:
        """Return Hindi lines (same length) or None when the backend is unusable."""
        if not self.available or not lines:
            return None
        if self.kind == "local" and not self._ensure_local():
            return None
        chunk = max(4, self.settings.llm_chunk_lines)
        results: list[str] = []
        for start in range(0, len(lines), chunk):
            batch = lines[start : start + chunk]
            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(batch, ensure_ascii=False)},
            ]
            budget = min(2048, 40 * len(batch) + 120)
            try:
                raw = (
                    self._generate_local(messages, budget)
                    if self.kind == "local"
                    else self._generate_http(messages, budget)
                )
            except Exception:
                log.warning("LLM translation request failed", exc_info=True)
                return None
            parsed = _parse_lines(raw, len(batch))
            if parsed is None:
                log.warning("LLM returned unusable output for %d lines", len(batch))
                return None
            results.extend(item.strip() for item in parsed)
            if progress:
                progress(min(1.0, (start + len(batch)) / len(lines)), f"LLM translated {start + len(batch)}/{len(lines)}")
        return results


_HINDI_RE = re.compile(r"[\u0900-\u097F]")


def looks_hindi(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    return sum(1 for c in letters if _HINDI_RE.match(c)) / len(letters) >= 0.6
