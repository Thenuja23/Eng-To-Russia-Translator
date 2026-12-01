#!/usr/bin/env python3
"""Mirror lightweight FastAPI backend modules into frontend/api/_backend/app.

Because the Vercel project's Root Directory is ``frontend``, anything outside
``frontend/`` is outside Vercel's build sandbox. Running this script keeps
``frontend/api/_backend/app`` in sync with ``backend/app`` while omitting
tests, caches, and unused heavy CV/OCR modules.
"""
from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "backend" / "app"
DEST = ROOT / "frontend" / "api" / "_backend" / "app"

EXCLUDED_REL_PATHS = {
    "tests",
    "languages",
    "services/storage",
    "services/preprocessing",
    "services/ocr/base.py",
    "services/ocr/engines.py",
    "services/ocr/ensemble.py",
    "services/ocr/lexicon.py",
    "services/ocr/pipeline.py",
    "services/ocr/postprocess.py",
    "services/ocr/preprocess.py",
    "services/ocr/reader.py",
    "services/ocr/tesseract_ocr.py",
    "services/ocr/trocr_ocr.py",
}


def should_skip(rel_posix: str, name: str) -> bool:
    if name in ("__pycache__", ".DS_Store") or name.endswith(".pyc"):
        return True
    for excluded in EXCLUDED_REL_PATHS:
        if rel_posix == excluded or rel_posix.startswith(excluded + "/"):
            return True
    return False


def main() -> int:
    if DEST.exists():
        shutil.rmtree(DEST)
    copied = 0
    for path in sorted(SRC.rglob("*")):
        rel = path.relative_to(SRC).as_posix()
        if any(should_skip(rel, part) for part in path.relative_to(SRC).parts):
            continue
        if should_skip(rel, path.name):
            continue
        target = DEST / rel
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            copied += 1
    print(f"Synced {copied} backend files to {DEST.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
