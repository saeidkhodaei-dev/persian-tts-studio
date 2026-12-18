import os
import re
import uuid
import asyncio
import logging
import tempfile
import subprocess
import shutil
import traceback
from pathlib import Path

import edge_tts
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("persian_tts")

BASE = Path(__file__).parent
OUT = Path(tempfile.gettempdir()) / "persian_tts_jobs"
OUT.mkdir(exist_ok=True)

app = FastAPI(title="Persian TTS Studio")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


class ConvertRequest(BaseModel):
    text: str = Field(min_length=1, max_length=40000)
    voice: str = Field(pattern="^(fa-IR-DilaraNeural|fa-IR-FaridNeural)$")
    rate: str = Field(default="+0%", pattern="^[+-](0|[1-9][0-9])%$")


@app.get("/")
def home():
    return FileResponse(BASE / "static" / "index.html")


def split_text(text, limit=1800):
    text = text.strip()
    chunks = []

    while len(text) > limit:
        cut = max(
            text.rfind(mark, 0, limit)
            for mark in [". ", "؟ ", "! ", "؛ ", "\n", "، "]
        )

        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)

        if cut < 1:
            cut = limit
        else:
            cut += 1

        chunks.append(text[:cut].strip())
        text = text[cut:].strip()

    if text:
        chunks.append(text)

    return chunks


@app.post("/api/convert")
async def convert(req: ConvertRequest):
    job = uuid.uuid4().hex
    folder = OUT / job
    folder.mkdir()

    try:
        chunks = split_text(req.text)
        logger.info("Job %s started: %s characters, %s chunks", job, len(req.text), len(chunks))

        files = []

        for i, chunk in enumerate(chunks):
            target = folder / f"{i:04d}.mp3"

            logger.info("Job %s: converting chunk %s/%s", job, i + 1, len(chunks))

            communicate = edge_tts.Communicate(
                chunk,
                req.voice,
                rate=req.rate
            )

            await asyncio.wait_for(
                communicate.save(str(target)),
                timeout=120
            )

            if not target.exists() or target.stat().st_size == 0:
                raise RuntimeError(f"No audio returned for chunk {i + 1}")

            files.append(target)

            await asyncio.sleep(0.5)

        listfile = folder / "files.txt"
        listfile.write_text(
            "".join(f"file '{p.name}'\n" for p in files),
            encoding="utf-8"
        )

        output = folder / "persian-audio.mp3"

        logger.info("Job %s: merging audio files", job)

        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(listfile),
                "-c",
                "copy",
                str(output)
            ],
            capture_output=True,
            text=True,
            timeout=180
        )

        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-1500:] or "FFmpeg merge failed")

        if not output.exists() or output.stat().st_size == 0:
            raise RuntimeError("Final audio file is empty")

        logger.info("Job %s completed successfully", job)

        return FileResponse(
            output,
            media_type="audio/mpeg",
            filename="persian-audio.mp3"
        )

    except Exception as e:
        logger.error(
            "Job %s failed: %s\n%s",
            job,
            str(e),
            traceback.format_exc()
        )

        shutil.rmtree(folder, ignore_errors=True)

        raise HTTPException(
            status_code=502,
            detail=f"TTS conversion failed: {type(e).__name__}: {str(e)[:700]}"
        )


@app.get("/health")
def health():
    return {"status": "ok"}
