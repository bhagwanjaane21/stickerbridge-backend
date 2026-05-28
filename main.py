import os, io, gzip, json, struct, zipfile, tempfile, subprocess, sys, asyncio, httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel
from PIL import Image

app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
WA_SIZE = (512, 512)
STATIC_MAX = 100 * 1024
ANIM_MAX = 500 * 1024

class ConvertRequest(BaseModel):
    link: str

def pack_name_from_link(link: str) -> str:
    link = link.strip().rstrip("/")
    for p in ["https://t.me/addstickers/", "http://t.me/addstickers/", "t.me/addstickers/"]:
        if link.startswith(p):
            return link[len(p):]
    return link

async def tg_get(method: str, params: dict = None):
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}", params=params)
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise HTTPException(400, f"Telegram error: {data.get('description')}")
        return data["result"]

async def tg_download(file_id: str) -> bytes:
    info = await tg_get("getFile", {"file_id": file_id})
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{info['file_path']}")
        r.raise_for_status()
        return r.content

def convert_static(data: bytes) -> bytes:
    img = Image.open(io.BytesIO(data)).convert("RGBA").resize(WA_SIZE, Image.LANCZOS)
    for q in range(90, 15, -5):
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=q)
        if buf.tell() <= STATIC_MAX:
            return buf.getvalue()
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=20)
    return buf.getvalue()

def tgs_to_webm(tgs_data: bytes, tmp: str) -> str | None:
    json_path = os.path.join(tmp, "anim.json")
    webm_path = os.path.join(tmp, "anim.webm")
    with open(json_path, "wb") as f:
        f.write(gzip.decompress(tgs_data))
    for cmd in [
        ["lottie_convert.py", json_path, webm_path],
        [sys.executable, "-m", "lottie", json_path, webm_path],
    ]:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=60)
            if r.returncode == 0 and os.path.exists(webm_path):
                return webm_path
        except Exception:
            pass
    return None

def webm_to_anim_webp(webm_path: str, tmp: str, idx: int) -> bytes | None:
    out = os.path.join(tmp, f"out{idx}.webp")
    for q in [80, 60, 40, 25]:
        cmd = [
            "ffmpeg", "-y", "-i", webm_path,
            "-vf", f"scale={WA_SIZE[0]}:{WA_SIZE[1]}:force_original_aspect_ratio=decrease,"
                   f"pad={WA_SIZE[0]}:{WA_SIZE[1]}:(ow-iw)/2:(oh-ih)/2:color=0x00000000",
            "-vcodec", "libwebp", "-quality", str(q), "-loop", "0",
            "-lossless", "0", "-preset", "default", "-an", out
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=120)
            if r.returncode == 0 and os.path.exists(out):
                data = open(out, "rb").read()
                if len(data) <= ANIM_MAX:
                    return data
        except Exception:
            pass
    if os.path.exists(out):
        return open(out, "rb").read()
    return None

def make_wastickers_zip(pack_name: str, title: str, stickers: list[tuple[str, bytes]]) -> bytes:
    """
    Build a .wastickers ZIP.
    Structure: tray.png + 001.webp, 002.webp ... + contents.json
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # Tray image — use first sticker resized to 96x96
        if stickers:
            tray = Image.open(io.BytesIO(stickers[0][1])).convert("RGBA").resize((96, 96), Image.LANCZOS)
            tray_buf = io.BytesIO()
            tray.save(tray_buf, "PNG")
            zf.writestr("tray.png", tray_buf.getvalue())

        sticker_list = []
        for fname, data in stickers:
            zf.writestr(fname, data)
            sticker_list.append({"image_file": fname, "emojis": ["😊"]})

        meta = {
            "name": title[:128],
            "identifier": pack_name[:128],
            "publisher": "StickerBridge",
            "tray_image_file": "tray.png",
            "publisher_website": "",
            "privacy_policy_website": "",
            "license_agreement_website": "",
            "image_data_version": "1",
            "avoid_cache": False,
            "animated_sticker_pack": any(fname.endswith(".webp") for fname, _ in stickers),
            "stickers": sticker_list,
        }
        zf.writestr("contents.json", json.dumps(meta))
    return buf.getvalue()

@app.get("/")
def root():
    return {"status": "ok", "service": "StickerBridge"}

@app.get("/preview")
async def preview(link: str):
    if not BOT_TOKEN:
        raise HTTPException(500, "Bot token not configured")
    name = pack_name_from_link(link)
    pack = await tg_get("getStickerSet", {"name": name})
    stickers = pack.get("stickers", [])[:30]
    return {
        "title": pack.get("title"),
        "name": name,
        "count": len(stickers),
        "animated": pack.get("is_animated", False),
        "video": pack.get("is_video", False),
        "sample_emoji": [s.get("emoji", "") for s in stickers[:8]],
    }

@app.post("/convert")
async def convert(req: ConvertRequest):
    if not BOT_TOKEN:
        raise HTTPException(500, "TELEGRAM_BOT_TOKEN env var not set")

    name = pack_name_from_link(req.link)
    pack = await tg_get("getStickerSet", {"name": name})
    title = pack.get("title", name)
    stickers = pack.get("stickers", [])[:30]
    is_animated = pack.get("is_animated", False)
    is_video = pack.get("is_video", False)

    if len(stickers) < 3:
        raise HTTPException(400, "Pack has fewer than 3 stickers — WhatsApp requires at least 3.")

    converted: list[tuple[str, bytes]] = []

    with tempfile.TemporaryDirectory() as tmp:
        for i, s in enumerate(stickers):
            raw = await tg_download(s["file_id"])
            try:
                if is_video:
                    # .webm → animated webp
                    webm = os.path.join(tmp, f"s{i}.webm")
                    with open(webm, "wb") as f: f.write(raw)
                    data = webm_to_anim_webp(webm, tmp, i)
                    if data:
                        converted.append((f"{i+1:03d}.webp", data))
                elif is_animated:
                    # .tgs → webm → animated webp
                    webm = tgs_to_webm(raw, tmp)
                    if webm:
                        data = webm_to_anim_webp(webm, tmp, i)
                        if data:
                            converted.append((f"{i+1:03d}.webp", data))
                else:
                    data = convert_static(raw)
                    converted.append((f"{i+1:03d}.webp", data))
            except Exception:
                continue

    if len(converted) < 3:
        raise HTTPException(500, "Conversion failed — fewer than 3 stickers could be processed.")

    zip_bytes = make_wastickers_zip(name, title, converted)

    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{name}.wastickers"',
            "X-Sticker-Count": str(len(converted)),
            "X-Pack-Title": title,
        }
    )
