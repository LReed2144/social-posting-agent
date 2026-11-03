"""Studio — turns an Instagram/TikTok shot list into a finished vertical video.

Scenes are generated with Gemini Omni Flash (video with sound), using the brand's cast as
reference images so the same characters recur. Diagram, prompt and text cards are rendered
locally from HTML with headless Chrome. FFmpeg joins everything into one 1080x1920 MP4.
"""

from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).parent
CAST_DIR = ROOT / "cast"
REELS_DIR = ROOT / "output" / "reels"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
VIDEO_PRICE_PER_SEC = 0.10  # Gemini Omni Flash at 720p, from Google's pricing page (Oct 2026)
W, H = 1080, 1920
ENCODE = ["-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "20",
          "-c:a", "aac", "-ar", "44100", "-ac", "2"]
FONTS = ("<link href='https://fonts.googleapis.com/css2?family=Inter:wght@400;600&"
         "family=Space+Grotesk:wght@600;700&family=JetBrains+Mono:wght@500&display=swap' rel='stylesheet'>")


def video_model() -> str:
    return os.getenv("VIDEO_MODEL", "gemini-omni-1.1-flash")


def image_model() -> str:
    return os.getenv("IMAGE_MODEL", "gemini-nano-banana-2.1")


def chrome() -> str:
    return os.getenv("CHROME_PATH", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


def gemini_ok() -> bool:
    return bool(os.getenv("GEMINI_API_KEY", "").strip())


def tools_ok() -> tuple[bool, str]:
    if not shutil.which("ffmpeg"):
        return False, "FFmpeg isn't installed. Run: brew install ffmpeg"
    if not Path(chrome()).exists():
        return False, "Google Chrome wasn't found. Install it, or set CHROME_PATH in .env."
    return True, ""

# ---------------------------------------------------------------- Gemini API


def _key() -> str:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise ValueError("No Gemini API key. Add GEMINI_API_KEY=... to .env and restart the dashboard.")
    return key


def _interact(model: str, inputs: list, response_format: dict) -> dict:
    r = httpx.post(f"{GEMINI}/interactions", headers={"x-goog-api-key": _key()}, timeout=900,
                   json={"model": model, "input": inputs, "response_format": response_format})
    if r.status_code >= 400:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = r.text[:300]
        raise RuntimeError(f"Gemini API error {r.status_code}: {msg}")
    return r.json()


def _find_media(obj, kind: str):
    """The first {"type": kind, "data"|"uri": ...} block anywhere in the response."""
    if isinstance(obj, dict):
        if obj.get("type") == kind and (obj.get("data") or obj.get("uri")):
            return obj
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            found = _find_media(v, kind)
            if found:
                return found
    return None


def _media_bytes(item: dict) -> bytes:
    if item.get("data"):
        return base64.b64decode(item["data"])
    url = item["uri"] if item["uri"].startswith("http") else f"{GEMINI}/{item['uri'].lstrip('/')}"
    headers = {"x-goog-api-key": _key()}
    if ":download" in url:  # a finished interaction hands back a direct download link
        r = httpx.get(url, headers=headers, timeout=300, follow_redirects=True)
        r.raise_for_status()
        return r.content
    for _ in range(120):  # large outputs come back as a file that may still be processing
        state = httpx.get(url, headers=headers, timeout=60).json().get("state", "ACTIVE")
        if state == "FAILED":
            raise RuntimeError("Gemini couldn't finish the file.")
        if state == "ACTIVE":
            break
        time.sleep(3)
    r = httpx.get(f"{url}:download", params={"alt": "media"}, headers=headers, timeout=300, follow_redirects=True)
    r.raise_for_status()
    return r.content


def _image_part(path: Path) -> dict:
    data = path.read_bytes()  # sniff the bytes: Gemini returns JPEG even where we save as .png
    mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
    return {"type": "image", "mime_type": mime, "data": base64.b64encode(data).decode()}


def generate_image(prompt: str, refs: list[Path] | None = None, aspect: str = "1:1") -> bytes:
    inputs = [_image_part(p) for p in refs or []] + [{"type": "text", "text": prompt}]
    out = _interact(image_model(), inputs, {"type": "image", "mime_type": "image/jpeg",
                                            "aspect_ratio": aspect, "image_size": "1K"})
    item = _find_media(out, "image")
    if not item:
        raise RuntimeError("Gemini returned no image (it may have been blocked by a safety filter).")
    return _media_bytes(item)


def scene_seconds(shot: dict) -> int:
    """The API makes 3-10s clips and defaults to (and bills) the full 10s unless asked."""
    return max(3, min(10, shot.get("seconds") or 6))


def generate_video(prompt: str, refs: list[Path] | None = None, seconds: int = 6) -> bytes:
    inputs = [_image_part(p) for p in refs or []] + [{"type": "text", "text": prompt}]
    out = _interact(video_model(), inputs, {"type": "video", "aspect_ratio": "9:16", "resolution": "720p",
                                            "duration": f"{seconds}s", "delivery": "uri"})
    item = _find_media(out, "video")
    if not item:
        raise RuntimeError("Gemini returned no video (it may have been blocked by a safety filter).")
    return _media_bytes(item)

# ---------------------------------------------------------------- cast


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "character"


def list_cast() -> list[dict]:
    cast = []
    for f in sorted(CAST_DIR.glob("*.json")):
        c = json.loads(f.read_text(encoding="utf-8"))
        img = CAST_DIR / f"{c['slug']}.png"
        c["image"] = f"/cast/{c['slug']}.png?v={int(img.stat().st_mtime)}" if img.exists() else ""
        cast.append(c)
    return cast


def cast_by_slug() -> dict:
    return {c["slug"]: c for c in list_cast()}


def save_character(name: str, role: str, look: str, voice: str = "", slug: str = "") -> dict:
    if not (name.strip() and look.strip()):
        raise ValueError("A character needs a name and a description of how they look.")
    CAST_DIR.mkdir(exist_ok=True)
    c = {"slug": slug or _slug(name), "name": name.strip(), "role": role.strip(), "look": look.strip(),
         "voice": voice.strip(), "status": "", "error": ""}
    (CAST_DIR / f"{c['slug']}.json").write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")
    return c


def _set_cast_status(slug: str, status: str, error: str = "") -> None:
    f = CAST_DIR / f"{slug}.json"
    c = json.loads(f.read_text(encoding="utf-8"))
    c.update(status=status, error=error)
    f.write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")


def delete_character(slug: str) -> None:
    for ext in (".json", ".png"):
        (CAST_DIR / f"{slug}{ext}").unlink(missing_ok=True)


def render_character(slug: str) -> None:
    """Generate the reference portrait every scene with this character is built from."""
    c = cast_by_slug()[slug]
    _set_cast_status(slug, "rendering")
    try:
        png = generate_image(
            f"Reference portrait of a recurring character for short social videos. {c['look']} "
            "Photorealistic, soft natural light, plain light-gray studio background, chest-up, "
            "facing the camera with a friendly, confident expression. No text, no logos.")
        (CAST_DIR / f"{slug}.png").write_bytes(png)
        _set_cast_status(slug, "")
    except Exception as e:
        _set_cast_status(slug, "error", str(e))
        raise


def suggest_cast(client, model: str, brand_voice: str) -> list[dict]:
    """Ask Claude for two recurring characters that suit the brand's videos."""
    resp = client.messages.create(model=model, max_tokens=2000, messages=[{"role": "user", "content": (
        f"Brand voice guide:\n{brand_voice}\n\nDesign 2 recurring fictional characters for this brand's "
        "Instagram and TikTok teaching videos and skits (for example a sharp, warm AI operations expert who "
        "explains, and a busy service-business owner who has the problems). They must not be real people "
        "and must not be the brand's founder. Return ONLY a JSON array of objects with keys: name, role "
        "(one line), look (2-3 sentences: age range, appearance, hair, clothing, vibe, specific enough to "
        "draw the same person every time), voice (one line).")}])
    text = "".join(b.text for b in resp.content if b.type == "text")
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        raise RuntimeError("Claude didn't return a cast. Try again.")
    return [save_character(c["name"], c.get("role", ""), c["look"], c.get("voice", ""))
            for c in json.loads(m.group(0))[:3]]

# ---------------------------------------------------------------- cards (rendered locally)

CARD_CSS = """
*{box-sizing:border-box}html,body{margin:0;width:1080px;height:1920px;overflow:hidden}
body{font-family:Inter,system-ui,sans-serif;color:#f1f5f9;background:#020617;display:flex;flex-direction:column;
 padding:300px 90px 340px;position:relative}
body:before{content:"";position:absolute;inset:0;z-index:-1;background:
 radial-gradient(900px 700px at 90% 0%,rgba(33,79,234,.55),transparent 62%),
 radial-gradient(800px 700px at 0% 100%,rgba(112,217,255,.18),transparent 60%)}
.tag{align-self:flex-start;font:600 26px/1 'JetBrains Mono',monospace;letter-spacing:.2em;text-transform:uppercase;
 color:#6ba8ff;display:flex;align-items:center;gap:16px}
.tag i{width:14px;height:14px;border-radius:50%;background:#6ba8ff;box-shadow:0 0 20px #6ba8ff}
h1{font:700 82px/1.08 'Space Grotesk',sans-serif;letter-spacing:-.03em;margin:40px 0 60px;text-wrap:balance}
h1.big{font-size:118px;margin:auto 0}
.flow{display:flex;flex-direction:column;align-items:stretch;gap:0;flex:1;justify-content:center}
.node{background:rgba(15,23,42,.85);border:3px solid rgba(107,168,255,.55);border-radius:34px;padding:38px 44px;
 font:600 46px/1.25 'Space Grotesk',sans-serif;box-shadow:0 0 50px -10px rgba(62,137,255,.6)}
.node:first-child{background:linear-gradient(110deg,#214fea,#3e89ff 52%,#70d9ff);border:0;color:#fff}
.arrow{align-self:center;width:6px;height:70px;background:linear-gradient(#3e89ff,#70d9ff);position:relative;margin:6px 0}
.arrow:after{content:"";position:absolute;bottom:-14px;left:-15px;border:18px solid transparent;border-top:22px solid #70d9ff}
pre{margin:auto 0;background:#000;border:3px solid rgba(148,163,184,.3);border-radius:34px;padding:54px;
 font:500 40px/1.5 'JetBrains Mono',monospace;color:#a7f3d0;white-space:pre-wrap;overflow:hidden}
.brand{position:absolute;bottom:150px;left:90px;font:600 34px/1 'Space Grotesk',sans-serif;color:#94a3b8}
"""


def card_html(shot: dict, brand: str) -> str:
    title = html.escape(shot.get("on_screen_text", ""))
    if shot.get("diagram"):
        nodes = [n.strip() for n in re.split(r"->|→", shot["diagram"]) if n.strip()]
        flow = "<div class='arrow'></div>".join(f"<div class='node'>{html.escape(n)}</div>" for n in nodes)
        main = f"<h1>{title}</h1><div class='flow'>{flow}</div>"
    elif shot.get("prompt"):
        main = f"<h1>{title}</h1><pre>{html.escape(shot['prompt'])}</pre>"
    else:
        main = f"<h1 class='big'>{title}</h1>"
    label = "The prompt" if shot.get("prompt") and not shot.get("diagram") else "How it works" if shot.get("diagram") else brand
    return (f"<!doctype html><html><head><meta charset='utf-8'>{FONTS}<style>{CARD_CSS}</style></head><body>"
            f"<div class='tag'><i></i>{html.escape(label)}</div>{main}"
            f"<div class='brand'>{html.escape(brand.capitalize())}</div></body></html>")


def overlay_html(text: str) -> str:
    """Transparent full-frame layer with the on-screen text, laid over generated scenes."""
    return (f"<!doctype html><html><head><meta charset='utf-8'>{FONTS}<style>"
            "html,body{margin:0;width:1080px;height:1920px;background:transparent}"
            "div{position:absolute;top:250px;left:80px;right:80px;text-align:center}"
            "span{display:inline;font:700 64px/1.45 'Space Grotesk',sans-serif;color:#fff;background:rgba(2,6,23,.78);"
            "padding:10px 26px;border-radius:22px;-webkit-box-decoration-break:clone;box-decoration-break:clone}"
            f"</style></head><body><div><span>{html.escape(text)}</span></div></body></html>")


def screenshot(page: str, out_png: Path, transparent: bool = False) -> None:
    with tempfile.NamedTemporaryFile("w", suffix=".html", delete=False, encoding="utf-8") as f:
        f.write(page)
    cmd = [chrome(), "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--window-size={W},{H}",
           "--virtual-time-budget=3000", f"--screenshot={out_png}", f"file://{f.name}"]
    if transparent:
        cmd.insert(1, "--default-background-color=00000000")
    try:
        subprocess.run(cmd, capture_output=True, timeout=90)
    finally:
        os.unlink(f.name)
    if not out_png.exists():
        raise RuntimeError("Chrome couldn't render the card.")

# ---------------------------------------------------------------- shots and reels


def ffmpeg(*args: str) -> None:
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("FFmpeg failed: " + r.stderr.strip()[-300:])


def has_audio(path: Path) -> bool:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    return bool(r.stdout.strip())


def shot_kind(shot: dict) -> str:
    return shot.get("kind") or ("card" if shot.get("diagram") or shot.get("prompt") else "scene")


def reel_dir(post: dict) -> Path:
    d = REELS_DIR / f"{post['day']}-{post['platform']}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _url(path: Path) -> str:
    return f"/reels/{path.parent.name}/{path.name}?v={int(path.stat().st_mtime)}"


def ensure_ids(post: dict) -> None:
    for m in post.get("media", []):
        m.setdefault("id", uuid.uuid4().hex[:8])
        m.setdefault("kind", shot_kind(m))


def scene_cost(post: dict, only_missing: bool = True) -> float:
    secs = sum(scene_seconds(m) for m in post.get("media", [])
               if shot_kind(m) == "scene" and (not only_missing or not m.get("clip") or m.get("stale")))
    return round(secs * VIDEO_PRICE_PER_SEC, 2)


def scene_prompt(shot: dict, cast: dict) -> tuple[str, list[Path]]:
    c = cast.get(shot.get("character") or "")
    img = CAST_DIR / f"{c['slug']}.png" if c else None
    parts = ["Vertical 9:16 short-form social video shot. Photoreal, natural handheld phone-camera look."]
    if c and img.exists():
        parts.append(f"The person in <IMAGE_REF_0> is {c['name']}, {c['role']}. Use the image only as a "
                     "reference for how they look, not as the first frame.")
    elif c:
        parts.append(f"{c['name']}, {c['role']}: {c['look']}")
    parts.append(shot.get("visual", ""))
    if shot.get("dialogue"):
        who = c["name"] if c else "The character"
        voice = f" ({c['voice']})" if c and c.get("voice") else ""
        parts.append(f'{who}{voice} says, clearly and naturally, to camera: "{shot["dialogue"]}" '
                     f"They start speaking within the first second and finish the line before the "
                     f"{scene_seconds(shot)}-second shot ends.")
    parts.append("No on-screen text, captions, subtitles, logos or watermarks.")
    return " ".join(p for p in parts if p), ([img] if c and img.exists() else [])


def render_shot(post: dict, n: int, brand: str) -> None:
    """Render one shot to a uniform 1080x1920 clip with sound, and record it on the shot."""
    ok, why = tools_ok()
    if not ok:
        raise ValueError(why)
    m = post["media"][n]
    ensure_ids(post)
    d = reel_dir(post)
    secs = str(m.get("seconds") or 4) if m["kind"] == "card" else str(scene_seconds(m))
    out = d / f"shot-{m['id']}.mp4"
    m.update(status="rendering", error="")
    try:
        if m["kind"] == "card":
            png = d / f"card-{m['id']}.png"
            screenshot(card_html(m, brand), png)
            # one input frame stretched to the whole shot, so the slow push-in accumulates
            # (with -loop every frame is new and zoompan resets); upscaling first stops jitter
            frames = int(secs) * 30
            ffmpeg("-i", str(png), "-f", "lavfi", "-t", secs, "-i", "anullsrc=r=44100:cl=stereo",
                   "-vf", f"scale={W * 2}:{H * 2},zoompan=z='1+0.05*on/{frames}':"
                          f"x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d={frames}:s={W}x{H}:fps=30",
                   "-t", secs, *ENCODE, str(out))
        else:
            prompt, refs = scene_prompt(m, cast_by_slug())
            raw = d / f"raw-{m['id']}.mp4"
            raw.write_bytes(generate_video(prompt, refs, int(secs)))
            inputs, chain = ["-i", str(raw)], f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30"
            if m.get("on_screen_text"):
                txt = d / f"text-{m['id']}.png"
                screenshot(overlay_html(m["on_screen_text"]), txt, transparent=True)
                inputs += ["-i", str(txt)]
                chain += "[v];[v][1:v]overlay=0:0"
            chain += "[out]"
            if has_audio(raw):
                audio = "0:a"
            else:  # keep every clip's streams identical so the final join works
                audio = f"{inputs.count('-i')}:a"
                inputs += ["-f", "lavfi", "-t", secs, "-i", "anullsrc=r=44100:cl=stereo"]
            ffmpeg(*inputs, "-filter_complex", chain, "-map", "[out]", "-map", audio, "-t", secs, *ENCODE, str(out))
        m.update(clip=_url(out), status="done", stale=False)
    except Exception as e:
        m.update(status="error", error=str(e))
        raise


def export_reel(post: dict) -> None:
    missing = [str(i + 1) for i, m in enumerate(post.get("media", [])) if not m.get("clip") or m.get("stale")]
    if missing:
        raise ValueError(f"Render shot {', '.join(missing)} first.")
    d = reel_dir(post)
    listing = d / "concat.txt"
    listing.write_text("".join(f"file '{d / ('shot-' + m['id'] + '.mp4')}'\n" for m in post["media"]))
    out = d / "reel.mp4"
    post["reel_status"] = "rendering"
    try:
        ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), *ENCODE, "-movflags", "+faststart", str(out))
        post.update(reel=_url(out), reel_status="done", reel_error="", reel_stale=False)
    except Exception as e:
        post.update(reel_status="error", reel_error=str(e))
        raise
