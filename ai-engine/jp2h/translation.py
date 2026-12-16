"""Translation orchestration: LLM first (best naturalness), NLLB fallback.

Whatever backend produced a line, every line is validated as Hindi; failures are
re-translated with NLLB so a job always completes with usable dialogue.
"""

from __future__ import annotations

from .config import Settings
from .llm import LlmTranslator, looks_hindi
from .nllb import Translator


class TranslationService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.nllb = Translator(settings)
        self.llm = LlmTranslator(settings)

    def translate(self, ja_lines: list[str], progress=None) -> tuple[list[str], dict]:
        info: dict = {"llm": self.llm.kind if self.llm.available else "off", "repaired": 0}
        hindi: list[str] | None = None
        if self.llm.available:
            hindi = self.llm.translate(ja_lines, progress=progress)
            if hindi is None:
                info["llm_error"] = True
        if hindi is None:
            hindi = self.nllb.translate(ja_lines, progress=progress)
            info["backend"] = "nllb"
        else:
            info["backend"] = f"llm-{self.llm.kind}"

        broken = [i for i, line in enumerate(hindi) if not looks_hindi(line or "")]
        if broken:
            repaired = self.nllb.translate([ja_lines[i] for i in broken])
            for index, value in zip(broken, repaired):
                hindi[index] = value
            info["repaired"] = len(broken)
            info["backend"] = f"{info['backend']}+nllb-repair"
        return hindi, info
