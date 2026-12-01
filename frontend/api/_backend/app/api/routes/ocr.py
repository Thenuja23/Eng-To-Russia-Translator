"""OCR route backed by the OCR.space API.

Configuration (all optional except the key):
  OCR_SPACE_API_KEY   free key from https://ocr.space/ocrapi/freekey
  OCR_SPACE_LANGUAGE  e.g. "rus" or "eng". Unset = OCR.space auto-detect, which
                      is the default for Engine 2 and handles Russian + English.
  OCR_SPACE_URL       override the endpoint (used by tests).
"""
from __future__ import annotations

import os
from typing import Optional

import httpx
from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.core.config import settings

router = APIRouter()

OCR_SPACE_URL = "https://api.ocr.space/parse/image"
# The OCR.space free tier rejects files over 1 MB.
OCR_SPACE_MAX_BYTES = 1_000_000


class OCRResponse(BaseModel):
    text: str
    engine: str = "ocr.space"
    confidence: Optional[float] = None


@router.post("/ocr", response_model=OCRResponse)
async def ocr(file: UploadFile = File(...)):
    # Validate upload shape and size before checking the API key so invalid
    # requests fail fast with 400/413 even when OCR_SPACE_API_KEY is unset.
    if not file.content_type or not file.content_type.startswith("image/"):
        raise HTTPException(400, "file must be an image")

    limit = min(OCR_SPACE_MAX_BYTES, settings.max_ocr_upload_bytes)
    # Read one byte past the cap so oversized uploads are rejected without
    # buffering an unbounded request body.
    content = await file.read(limit + 1)
    if not content:
        raise HTTPException(400, "empty image")
    if len(content) > limit:
        raise HTTPException(413, "Image must be under 1 MB")

    api_key = (settings.ocr_space_api_key or os.getenv("OCR_SPACE_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(503, "OCR is not configured")

    data = {"OCREngine": "2"}
    language = (os.getenv("OCR_SPACE_LANGUAGE") or "").strip()
    if language:
        data["language"] = language

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                os.getenv("OCR_SPACE_URL") or OCR_SPACE_URL,
                headers={"apikey": api_key},
                data=data,
                files={"file": (file.filename or "image", content, file.content_type)},
            )
        r.raise_for_status()
        result = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        # Report the failure class only; never echo request details.
        raise HTTPException(502, f"OCR service error ({type(exc).__name__})")

    if result.get("IsErroredOnProcessing"):
        message = result.get("ErrorMessage")
        if isinstance(message, list):
            message = "; ".join(str(m) for m in message)
        raise HTTPException(502, str(message or "OCR service could not process the image"))

    parsed = result.get("ParsedResults") or []
    text = " ".join((p.get("ParsedText") or "").strip() for p in parsed).strip()
    # A blank page is not a server error: return 200 with empty text so the UI
    # can ask for a clearer photo.
    return OCRResponse(text=text)
