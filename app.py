import os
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

# جلوگیری از اجرای هم‌زمان چند تبدیل
TTS_SEMAPHORE = asyncio.Semaphore(1)

app = FastAPI(title="Persian TTS Studio")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


class ConvertRequest(BaseModel):
    text: str = Field(min_length=1, max_length=40000)
    voice: str = Field(
        pattern="^(fa-IR-DilaraNeural|fa-IR-FaridNeural)$"
    )
    rate: str = Field(
        default="+0%",
        pattern="^[+-](0|[1-9][0-9])%$"
    )


@app.get("/")
def home():
    return FileResponse(BASE / "static" / "index.html")


def split_text(text, limit=1500):
    """تقسیم متن تا حد امکان در مرز جمله و نشانه‌گذاری."""
    text = text.strip()
    chunks = []

    while len(text) > limit:
        cut = max(
            text.rfind(mark, 0, limit)
            for mark in [
                ". ", "؟ ", "! ", "؛ ", ": ", "\n", "، "
            ]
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


async def save_chunk_with_retry(
    chunk, voice, rate, target, job, chunk_number
):
    """تلاش مجدد در خطاهای موقت Edge TTS."""
    delays = [2, 4, 8, 16]

    for attempt in range(len(delays) + 1):
        try:
            communicate = edge_tts.Communicate(
                chunk,
                voice,
                rate=rate
            )

            await asyncio.wait_for(
                communicate.save(str(target)),
                timeout=120
            )

            if not target.exists() or target.stat().st_size == 0:
                raise RuntimeError(
                    f"No audio returned for chunk {chunk_number}"
                )

            return

        except Exception as exc:
            status = getattr(exc, "status", None)

            retryable = (
                status == 429
                or status in (500, 502, 503, 504)
                or "429" in str(exc)
            )

            if not retryable or attempt >= len(delays):
                raise

            wait_seconds = delays[attempt]

            logger.warning(
                "Job %s: chunk %s failed on attempt %s (%s); "
                "retrying in %s seconds",
                job,
                chunk_number,
                attempt + 1,
                str(exc)[:250],
                wait_seconds
            )

            await asyncio.sleep(wait_seconds)


def make_silence(path, duration):
    """ساخت مکث صوتی کوتاه."""
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "error",
            "-f", "lavfi",
            "-i", "anullsrc=r=24000:cl=mono",
            "-t", str(duration),
            "-c:a", "libmp3lame",
            "-b:a", "48k",
            "-y",
            str(path)
        ],
        capture_output=True,
        text=True,
        timeout=30
    )

    if (
        proc.returncode != 0
        or not path.exists()
        or path.stat().st_size == 0
    ):
        raise RuntimeError(
            proc.stderr[-1000:] or "Could not create pause audio"
        )


@app.post("/api/convert")
async def convert(req: ConvertRequest):
    job = uuid.uuid4().hex
    folder = OUT / job
    folder.mkdir()

    try:
        chunks = split_text(req.text)

        logger.info(
            "Job %s queued: %s characters, %s chunks",
            job,
            len(req.text),
            len(chunks)
        )

        async with TTS_SEMAPHORE:
            files = []

            for i, chunk in enumerate(chunks):
                target = folder / f"{i:04d}.mp3"

                logger.info(
                    "Job %s: converting chunk %s/%s",
                    job,
                    i + 1,
                    len(chunks)
                )

                await save_chunk_with_retry(
                    chunk,
                    req.voice,
                    req.rate,
                    target,
                    job,
                    i + 1
                )

                files.append(target)

                if i < len(chunks) - 1:
                    await asyncio.sleep(1.0)

            # افزودن مکث در مرز جمله‌ها
            playlist = []

            for i, (chunk, audio_file) in enumerate(
                zip(chunks, files)
            ):
                playlist.append(audio_file)

                if i < len(chunks) - 1:
                    ending = (
                        chunk.rstrip()[-1:]
                        if chunk.strip()
                        else ""
                    )

                    if ending in (".", "؟", "!", "؛", ":"):
                        pause = folder / f"pause_{i:04d}.mp3"
                        make_silence(pause, 0.32)
                        playlist.append(pause)

                    elif ending in ("،", ","):
                        pause = folder / f"pause_{i:04d}.mp3"
                        make_silence(pause, 0.16)
                        playlist.append(pause)

            listfile = folder / "files.txt"

            listfile.write_text(
                "".join(
                    f"file '{p.name}'\n"
                    for p in playlist
                ),
                encoding="utf-8"
            )

            output = folder / "persian-audio.mp3"

            logger.info(
                "Job %s: merging %s audio segments",
                job,
                len(playlist)
            )

            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel", "error",
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(listfile),
                    "-c:a", "libmp3lame",
                    "-b:a", "64k",
                    "-y",
                    str(output)
                ],
                capture_output=True,
                text=True,
                timeout=240
            )

            if proc.returncode != 0:
                raise RuntimeError(
                    proc.stderr[-1500:] or "FFmpeg merge failed"
                )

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
            detail=(
                f"TTS conversion failed: "
                f"{type(e).__name__}: {str(e)[:700]}"
            )
        )


@app.get("/health")
def health():
    return {"status": "ok"}
