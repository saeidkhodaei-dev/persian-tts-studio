import os, re, tempfile, subprocess, uuid
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import edge_tts

BASE = Path(__file__).parent
OUT = Path(tempfile.gettempdir()) / 'persian_tts_jobs'
OUT.mkdir(exist_ok=True)
app = FastAPI(title='Persian TTS Studio')
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')

class ConvertRequest(BaseModel):
    text: str = Field(min_length=1, max_length=40000)
    voice: str = Field(pattern='^(fa-IR-DilaraNeural|fa-IR-FaridNeural)$')
    rate: str = Field(default='+0%', pattern='^[+-](0|[1-9][0-9])%$')

@app.get('/')
def home():
    return FileResponse(BASE / 'static' / 'index.html')

def split_text(text, limit=2200):
    text = text.strip()
    chunks = []
    while len(text) > limit:
        cut = max(text.rfind(mark, 0, limit) for mark in ['. ', '؟ ', '! ', '؛ ', '\n', '، '])
        if cut < limit // 2:
            cut = text.rfind(' ', 0, limit)
        if cut < 1:
            cut = limit
        else:
            cut += 1
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks

@app.post('/api/convert')
async def convert(req: ConvertRequest):
    job = uuid.uuid4().hex
    folder = OUT / job
    folder.mkdir()
    try:
        chunks = split_text(req.text)
        files = []
        for i, chunk in enumerate(chunks):
            target = folder / f'{i:04d}.mp3'
            communicate = edge_tts.Communicate(chunk, req.voice, rate=req.rate)
            await communicate.save(str(target))
            if not target.exists() or target.stat().st_size == 0:
                raise RuntimeError(f'No audio returned for segment {i+1}')
            files.append(target)
        listfile = folder / 'files.txt'
        listfile.write_text(''.join(f"file '{p.name}'\n" for p in files), encoding='utf-8')
        output = folder / 'persian-audio.mp3'
        proc = subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-f','concat','-safe','0','-i',str(listfile),'-c','copy',str(output)], capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr[-1200:] or 'FFmpeg merge failed')
        return FileResponse(output, media_type='audio/mpeg', filename='persian-audio.mp3', background=None)
    except Exception as e:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(status_code=502, detail=f'TTS conversion failed: {str(e)[:700]}')

@app.get('/health')
def health():
    return {'status':'ok'}
