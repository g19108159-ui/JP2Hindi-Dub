"""Japanese -> Hindi translation (NLLB-200, free + offline after first download)."""

from __future__ import annotations

from typing import Callable

from .config import Settings

ProgressFn = Callable[[float, str], None]

SRC_LANG = "jpn_Jpan"
TGT_LANG = "hin_Deva"


class Translator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._tok = None
        self._model = None
        self._device = "cpu"

    def _ensure(self) -> None:
        if self._model is not None:
            return
        import torch  # noqa: PLC0415
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer  # noqa: PLC0415

        name = self.settings.translation_model
        self._device = self.settings.resolved_device
        dtype = torch.float16 if self._device == "cuda" else torch.float32
        try:
            self._tok = AutoTokenizer.from_pretrained(name, src_lang=SRC_LANG, cache_dir=str(self.settings.model_dir / "hf"))
        except TypeError:
            self._tok = AutoTokenizer.from_pretrained(name, cache_dir=str(self.settings.model_dir / "hf"))
        self._model = AutoModelForSeq2SeqLM.from_pretrained(
            name, torch_dtype=dtype, cache_dir=str(self.settings.model_dir / "hf")
        ).to(self._device)
        self._model.eval()
        if self._device == "cuda":
            torch.backends.cuda.matmul.allow_tf32 = True

    @property
    def target_token_id(self) -> int:
        self._ensure()
        return int(self._tok.convert_tokens_to_ids(TGT_LANG))

    def translate(self, texts: list[str], progress: ProgressFn | None = None) -> list[str]:
        if not texts:
            return []
        self._ensure()
        import torch  # noqa: PLC0415

        results: list[str] = []
        batch_size = max(1, self.settings.translation_batch)
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            inputs = self._tok(
                batch,
                return_tensors="pt",
                padding=True,
                truncation=True,
                max_length=256,
                src_lang=SRC_LANG,
            ).to(self._device)
            with torch.inference_mode():
                generated = self._model.generate(
                    **inputs,
                    forced_bos_token_id=self.target_token_id,
                    max_new_tokens=256,
                    num_beams=self.settings.translation_beams,
                    no_repeat_ngram_size=3,
                    length_penalty=1.0,
                )
            decoded = self._tok.batch_decode(generated, skip_special_tokens=True)
            results.extend(decoded)
            if progress:
                progress(min(1.0, len(results) / len(texts)), f"translated {len(results)}/{len(texts)} lines")
        return results
