"""Free online EN<->RU translator backed by MyMemory (no API key required).

Used as the automatic online engine when local neural weights (``transformers`` /
Opus-MT) and Google Cloud Translation are not installed (for example in
lightweight serverless deployments on Vercel). Explicit offline requests such
as ``engine="opustmt"`` never invoke this module.
"""
from __future__ import annotations

import html
import re
import threading
from typing import Dict, List, Optional, Sequence, Tuple

import httpx

from app.core.config import settings
from .base import Translator, TranslationResult
from .chunking import chunk_text
from .token_protector import TokenProtector

_MYMEMORY_URL = "https://api.mymemory.translated.net/get"
_MAX_CHUNK_CHARS = 450
_PLACEHOLDER_RE = re.compile(r"(MMT)(?:\s*0*)(\d{1,4})", re.IGNORECASE)


class MyMemoryTranslator(Translator):
    """Translate en<->ru via MyMemory free REST API with token protection."""

    PREFIX = "MMT"

    def __init__(
        self,
        base_url: str = _MYMEMORY_URL,
        timeout: Optional[float] = None,
        max_chars: int = _MAX_CHUNK_CHARS,
    ):
        self.base_url = base_url
        self.timeout = (
            timeout if timeout is not None else float(settings.mymemory_timeout_seconds)
        )
        self.max_chars = max(50, min(480, int(max_chars or _MAX_CHUNK_CHARS)))
        self._client: Optional[httpx.Client] = None
        self._client_lock = threading.Lock()

    def supports(self, src_lang: str, tgt_lang: str) -> bool:
        s, t = (src_lang or "").lower(), (tgt_lang or "").lower()
        return {s, t} == {"en", "ru"} and s != t

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = httpx.Client(
                        timeout=httpx.Timeout(self.timeout, connect=min(6.0, self.timeout)),
                        headers={"User-Agent": "russian-cursive-assistant/1.0"},
                    )
        return self._client

    def _request_one(self, text: str, src: str, tgt: str) -> str:
        response = self._get_client().get(
            self.base_url,
            params={"q": text, "langpair": f"{src}|{tgt}"},
        )
        if response.status_code >= 400:
            raise RuntimeError(f"MyMemory HTTP {response.status_code}")
        data = response.json()
        status = int((data or {}).get("responseStatus") or 200)
        if status >= 400:
            detail = str((data or {}).get("responseDetails") or f"status {status}")
            raise RuntimeError(f"MyMemory error: {detail}")
        translated = html.unescape(
            str((((data or {}).get("responseData") or {}).get("translatedText")) or "")
        ).strip()
        if not translated:
            raise RuntimeError("MyMemory returned empty translation")
        lowered = translated.lower()
        if "mymemory warning" in lowered or "quota" in lowered:
            raise RuntimeError("MyMemory quota exceeded")
        return translated

    @staticmethod
    def _repair_placeholders(text: str) -> str:
        def _canonical(match: "re.Match") -> str:
            return f"MMT{int(match.group(2)):04d}"

        return _PLACEHOLDER_RE.sub(_canonical, text or "")

    def _has_all(self, text: str, keys: Sequence[str], protector: TokenProtector) -> bool:
        repaired = self._repair_placeholders(text)
        return all(protector.key_present(repaired, key) for key in keys)

    def _translate_segmented(
        self,
        unit: str,
        protector: TokenProtector,
        src: str,
        tgt: str,
    ) -> str:
        pattern = re.compile(rf"({re.escape(self.PREFIX)}\d{{4}})")
        parts = pattern.split(unit)
        out: List[str] = []
        for part in parts:
            if not part:
                continue
            if pattern.fullmatch(part) or not part.strip():
                out.append(part)
                continue
            lead = part[: len(part) - len(part.lstrip())]
            trail = part[len(part.rstrip()) :]
            core = part.strip()
            out.append(lead + self._request_one(core, src, tgt) + trail)
        return "".join(out)

    def _translate_unit(
        self,
        unit: str,
        keys: Sequence[str],
        protector: TokenProtector,
        src: str,
        tgt: str,
    ) -> Tuple[str, str]:
        translated = self._request_one(unit, src, tgt)
        if not keys:
            return translated, "whole"
        repaired = self._repair_placeholders(translated)
        if self._has_all(repaired, keys, protector):
            return repaired, "whole"
        segmented = self._translate_segmented(unit, protector, src, tgt)
        return self._repair_placeholders(segmented), "segmented"

    def translate(
        self, text: str, src_lang: str = "ru", tgt_lang: str = "en", **kwargs
    ) -> TranslationResult:
        src, tgt = (src_lang or "").lower(), (tgt_lang or "").lower()
        if not (text or "").strip():
            return TranslationResult(
                text="", confidence=1.0, meta={"engine": "mymemory", "model": "mymemory"}
            )
        if not self.supports(src, tgt):
            return TranslationResult(
                text=text,
                confidence=0.0,
                meta={
                    "engine": "mymemory",
                    "model": "mymemory",
                    "error": f"Unsupported language pair '{src_lang}->{tgt_lang}'",
                    "unsupported": True,
                },
            )

        try:
            max_chars = min(self.max_chars, int(kwargs.get("max_chars") or self.max_chars))
            protector = TokenProtector(prefix=self.PREFIX)
            protected, mapping = protector.protect(text)
            units = chunk_text(protected, max_chars=max_chars)

            pieces_out: List[str] = []
            strategies = set()
            chunks = 0
            for kind, value in units:
                if kind == "sep" or not value.strip():
                    pieces_out.append(value)
                    continue
                chunks += 1
                keys = [key for key in mapping if key in value]
                translated_unit, strategy = self._translate_unit(
                    value, keys, protector, src, tgt
                )
                strategies.add(strategy)
                pieces_out.append(translated_unit)

            translated = self._repair_placeholders("".join(pieces_out))
            restored, all_restored = protector.restore(translated, mapping)
            restored = re.sub(r"[ \t]{2,}", " ", restored)
            restored = re.sub(r"[ \t]+([,.;:!?])", r"\1", restored)

            strategy = "segmented" if "segmented" in strategies else "whole"
            confidence = 0.88 if all_restored else 0.72
            if strategy == "segmented":
                confidence = min(confidence, 0.84)
            meta: Dict[str, object] = {
                "engine": "mymemory",
                "model": "mymemory-free",
                "src": src,
                "tgt": tgt,
                "protected_count": len(mapping),
                "all_placeholders_restored": all_restored,
                "placeholder_strategy": strategy,
                "chunks": chunks,
            }
            if not all_restored:
                meta["flag"] = "PLACEHOLDER_LOSS_DETECTED"
            return TranslationResult(restored, confidence=confidence, meta=meta)
        except Exception as exc:  # noqa: BLE001
            return TranslationResult(
                text=text,
                confidence=0.0,
                meta={
                    "engine": "mymemory",
                    "model": "mymemory-free",
                    "error": f"MyMemory failed: {type(exc).__name__}: {exc}",
                },
            )
