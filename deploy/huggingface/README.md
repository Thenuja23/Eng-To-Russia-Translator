---
title: English to Russian Translator API
emoji: 🔤
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

Backend API for https://eng-to-russia-translator.vercel.app (FastAPI + Opus-MT).

Settings > Variables and secrets:

- `OCR_SPACE_API_KEY` (secret, optional): free key from https://ocr.space/ocrapi/freekey. Without it the photo-to-text feature returns "OCR is not configured".
- `OCR_SPACE_LANGUAGE` (variable, optional): e.g. `rus` or `eng`. Leave unset for auto-detect.

Notes: free Spaces sleep after about 48 hours without traffic (the first request after that takes a minute or two), and accounts are stored in a SQLite file that is reset whenever the Space restarts or is rebuilt.
