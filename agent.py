"""Social Posting Agent — turns a brief or URL into a week of on-brand social posts.

Usage:
    python agent.py --brand accendra --brief "We just launched our AI audit"
    python agent.py --brand accendra --url https://accendra.io/blog/some-post
    python agent.py --brand accendra --brief-file samples/brief.txt --start 2026-10-26
    python agent.py --dry-run          # checks files and tools, no API call
    python agent.py --publish          # publish queued posts that are due
    python agent.py --publish-all      # demo: publish the whole queue now
    python agent.py --serve            # dashboard at http://localhost:8000
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import studio

ROOT = Path(__file__).parent
BRANDS_DIR = ROOT / "brands"
OUTPUT_DIR = ROOT / "output"
QUEUE_FILE = OUTPUT_DIR / "queue.json"
PUBLISH_LOG = OUTPUT_DIR / "published.log"
SESSION_FILE = OUTPUT_DIR / "session.json"  # the dashboard's current week of drafts
SYSTEM_PROMPT = (ROOT / "prompts" / "system.md").read_text(encoding="utf-8")
MODEL = os.getenv("MODEL", "claude-opus-5-5")
TIMEZONE = os.getenv("TIMEZONE", "Europe/Madrid")
MAX_TURNS = 20
X_LIMIT = 280
POST_TIMES = {"linkedin": "08:30", "instagram": "18:00", "tiktok": "19:30", "x": "12:00"}  # local time per platform
VISUAL = ("instagram", "tiktok")  # platforms where the video or images carry the post
LABELS = {"linkedin": "LinkedIn", "instagram": "Instagram", "tiktok": "TikTok", "x": "X"}

DRAFTS: list[dict] = []  # filled by the save_post tool
IDEAS: list[dict] = []  # filled by the save_idea tool (news mode)

# ---------------------------------------------------------------- tools

TOOLS = [
    {
        "name": "fetch_source",
        "description": "Fetch a web page (blog post, event page, article) and return its readable text. "
                       "Use this when the user gives a URL as the source material.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Full http(s) URL"}},
            "required": ["url"],
        },
    },
    {
        "name": "load_brand_voice",
        "description": "Load the brand voice guide for a brand: audience, tone, do/don't rules, "
                       "hashtags and call to action. Always call this before drafting.",
        "input_schema": {
            "type": "object",
            "properties": {"brand": {"type": "string", "description": "Brand slug, e.g. 'accendra'"}},
            "required": ["brand"],
        },
    },
    {
        "name": "save_post",
        "description": "Save ONE drafted post to the week's content calendar. Call once per post.",
        "input_schema": {
            "type": "object",
            "properties": {
                "day": {"type": "string", "description": "ISO date, YYYY-MM-DD"},
                "platform": {"type": "string", "enum": ["linkedin", "instagram", "tiktok", "x"]},
                "pillar": {"type": "string", "description": "Content pillar from the brand guide"},
                "hook": {"type": "string", "description": "First line, written to stop the scroll"},
                "body": {"type": "string", "description": "Full post text after the hook, with line breaks"},
                "hashtags": {"type": "array", "items": {"type": "string"}},
                "visual_idea": {"type": "string", "description": "One line describing the image or carousel"},
                "format": {"type": "string", "enum": ["reel", "carousel"],
                           "description": "Instagram/TikTok only: reel (short vertical video) or carousel (swipeable images)"},
                "trend": {"type": "string", "description": "Instagram/TikTok only: the trending format this borrows "
                          "and how it's adapted, one line"},
                "media": {
                    "type": "array",
                    "description": "Instagram/TikTok only: the video's shots or the carousel's slides, in order. "
                                   "Reels 3-8 shots, carousels 3-10 slides.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": ["scene", "card"],
                                     "description": "scene: generated video of characters acting; card: a branded "
                                                    "diagram, prompt or text card"},
                            "visual": {"type": "string", "description": "Scene: what happens on camera (setting, action, "
                                       "framing), written as a video-generation prompt. Card: leave short."},
                            "character": {"type": "string", "description": "Scene only: cast slug of who is on camera"},
                            "dialogue": {"type": "string", "description": "Scene only: the line the character says, max ~20 words"},
                            "on_screen_text": {"type": "string", "description": "Text overlay, max ~10 words"},
                            "seconds": {"type": "integer", "description": "Reels only: shot length"},
                            "diagram": {"type": "string", "description": "Optional: the diagram to draw or overlay, "
                                        "as boxes and arrows, e.g. 'Missed call -> agent texts back -> booking'"},
                            "prompt": {"type": "string", "description": "Optional: the exact prompt shown on screen"},
                        },
                        "required": ["kind", "visual", "on_screen_text"],
                    },
                },
                "audio": {"type": "string", "description": "Reels only: the full script across shots, plus the "
                          "style of trending sound if one is used"},
                "idea": {"type": "integer", "description": "News mode only: the number of the idea this post comes from"},
                "cta": {"type": "boolean", "description": "True if this post ends with the brand's call to action. "
                        "The booking link is attached automatically; never put a URL in the text."},
            },
            "required": ["day", "platform", "hook", "body"],
        },
    },
]

# News mode only: Claude researches the week itself, then saves its three ideas before the posts
NEWS_TOOLS = [
    {"type": "web_search_20260209", "name": "web_search", "max_uses": 15},
    {
        "name": "save_idea",
        "description": "Save ONE of the week's three post ideas, each pegged to a different news story. "
                       "Call this three times before saving any posts.",
        "input_schema": {
            "type": "object",
            "properties": {
                "number": {"type": "integer", "description": "1, 2 or 3"},
                "title": {"type": "string", "description": "Working title / hook, one line"},
                "kind": {"type": "string", "description": "Format, e.g. contrarian take, practical lesson, trend explainer"},
                "news_peg": {"type": "string", "description": "What happened and when, 1-2 sentences"},
                "news_date": {"type": "string", "description": "ISO date the news was published, YYYY-MM-DD"},
                "source_url": {"type": "string", "description": "Link to the news source"},
                "angle": {"type": "string", "description": "The opinionated take and what it means for people who "
                          "build AI products, 2-3 sentences"},
                "blog_headline": {"type": "string"},
                "blog_sections": {"type": "array", "items": {"type": "string"}, "description": "4-6 section bullets"},
                "blog_cta": {"type": "string", "description": "Suggested call to action for the blog/newsletter"},
            },
            "required": ["number", "title", "kind", "news_peg", "news_date", "source_url", "angle",
                         "blog_headline", "blog_sections", "blog_cta"],
        },
    },
]


def fetch_source(url: str) -> str:
    import httpx

    if not url.startswith(("http://", "https://")):
        return "Error: URL must start with http:// or https://"
    r = httpx.get(url, follow_redirects=True, timeout=20,
                  headers={"User-Agent": "Mozilla/5.0 (social-posting-agent)"})
    r.raise_for_status()
    return html_to_text(r.text)[:15000]


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|nav|footer|header|svg).*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def brand_path(brand: str) -> Path:
    return BRANDS_DIR / (re.sub(r"[^a-z0-9-]", "", brand.lower().replace(" ", "-")) + ".md")


def brand_cta(brand: str) -> tuple[str, str]:
    """(label, url) from the brand guide's Call to action section; url is '' when there's no link."""
    path = brand_path(brand)
    m = re.search(r"## Call to action\s*\n(.+)", path.read_text(encoding="utf-8")) if path.exists() else None
    line = m.group(1).strip() if m else ""
    url = re.search(r"https?://\S+", line)
    label = line.split(":")[0].strip() if ":" in line else "Book a call"
    return label, url.group(0) if url else ""


def load_brand_voice(brand: str) -> str:
    path = brand_path(brand)
    if not path.exists():
        available = ", ".join(p.stem for p in BRANDS_DIR.glob("*.md") if p.stem != "_template")
        return f"No brand file for '{brand}'. Available brands: {available}"
    text = path.read_text(encoding="utf-8")
    url = brand_cta(brand)[1]
    if url:  # the link is added as a button at publish time, so Claude never pastes it into a post
        text = text.replace(url, "(added automatically as a button: set cta=true on the post, never write the link)")
    return text


def compose(post: dict) -> str:
    """The exact text that goes out on the platform."""
    text = post["hook"] + "\n\n" + post["body"]
    if post["hashtags"]:
        text += "\n\n" + " ".join("#" + h.lstrip("#") for h in post["hashtags"])
    return text


def x_length(post: dict) -> int:
    return len(compose(post)) + (25 if post.get("cta") else 0)  # X counts every link as 23 characters


def publish_text(post: dict) -> str:
    """compose() plus the booking link, in the form each network accepts links."""
    url = brand_cta(post["brand"])[1] if post.get("cta") else ""
    if not url:
        return compose(post)
    return compose(post) + "\n\n" + ("Link in bio." if post["platform"] in VISUAL else url)


def scheduled_at(day: str, platform: str) -> str:
    when = dt.datetime.fromisoformat(f"{day}T{POST_TIMES[platform]}")
    return when.replace(tzinfo=ZoneInfo(TIMEZONE)).isoformat()


def media_lines(post: dict) -> list[str]:
    """The reel's shot list or the carousel's slides as plain lines, for every output format."""
    if not post.get("media"):
        return []
    reel = post.get("format") == "reel"
    lines = [f"{'Video' if reel else 'Carousel'}, {len(post['media'])} {'shots' if reel else 'slides'}"
             + (f", {sum(m.get('seconds') or 0 for m in post['media'])}s" if reel else "")]
    if post.get("trend"):
        lines.append(f"Trend: {post['trend']}")
    for n, m in enumerate(post["media"], 1):
        secs = f" ({m['seconds']}s)" if reel and m.get("seconds") else ""
        lines.append(f"{n}.{secs} {m['visual']} | Text: \"{m['on_screen_text']}\"")
        if m.get("diagram"):
            lines.append(f"   Diagram: {m['diagram']}")
        if m.get("prompt"):
            lines.append(f"   Prompt on screen: {m['prompt']}")
    if reel and post.get("audio"):
        lines.append(f"Script: {post['audio']}")
    return lines


def save_idea(number, title, kind, news_peg, news_date, source_url, angle,
              blog_headline, blog_sections, blog_cta) -> str:
    try:
        published = dt.date.fromisoformat(news_date)
    except ValueError:
        return f"Error: news_date '{news_date}' is not a YYYY-MM-DD date. Not saved."
    if (dt.date.today() - published).days > 7:
        return f"Error: that story is from {news_date}, more than 7 days ago. Pick a newer one. Not saved."
    if not source_url.startswith(("http://", "https://")):
        return "Error: source_url must be a full http(s) link. Not saved."
    if not 4 <= len(blog_sections) <= 6:
        return f"Error: blog_sections needs 4-6 bullets, got {len(blog_sections)}. Not saved."
    IDEAS[:] = [i for i in IDEAS if i["number"] != number] + [{
        "number": number, "title": title, "kind": kind, "news_peg": news_peg, "news_date": news_date,
        "source_url": source_url, "angle": angle, "blog_headline": blog_headline,
        "blog_sections": blog_sections, "blog_cta": blog_cta,
    }]
    IDEAS.sort(key=lambda i: i["number"])
    return f"Saved idea {number}: {title}"


def save_post(day, platform, hook, body, pillar="", hashtags=None, visual_idea="", cta=False,
              format="", media=None, audio="", idea=None, trend="") -> str:
    if platform not in POST_TIMES:
        return f"Error: platform must be one of {', '.join(POST_TIMES)}"
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        return f"Error: day '{day}' is not a YYYY-MM-DD date"
    post = {
        "day": day, "platform": platform, "pillar": pillar, "hook": hook.strip(),
        "body": body.strip(), "hashtags": hashtags or [], "visual_idea": visual_idea,
        "scheduled_at": scheduled_at(day, platform), "cta": bool(cta), "status": "draft",
    }
    if idea:
        source = next((i for i in IDEAS if i["number"] == idea), None)
        if not source:
            return f"Error: no idea {idea} saved yet; call save_idea first. Not saved."
        post.update(idea=idea, source_url=source["source_url"])
    if platform in VISUAL:
        media = media or []
        if format not in ("reel", "carousel"):
            return f"Error: {LABELS[platform]} posts need format 'reel' or 'carousel'. Not saved."
        if not trend.strip():
            return f"Error: {LABELS[platform]} posts need a trend (the trending format they borrow). Not saved."
        lo, hi = (3, 8) if format == "reel" else (3, 10)
        if not lo <= len(media) <= hi:
            return f"Error: a {format} needs {lo}-{hi} items in media, got {len(media)}. Not saved."
        if format == "reel" and not audio.strip():
            return "Error: a reel needs audio (what the presenter says, plus any trending sound). Not saved."
        post.update(format=format, media=media, trend=trend.strip(), audio=audio.strip() if format == "reel" else "")
    if platform == "x" and x_length(post) > X_LIMIT:
        return f"Error: X post is {x_length(post)} characters (hook + body + hashtags + link); cut it under {X_LIMIT}. Not saved."
    DRAFTS.append(post)
    return f"Saved post {len(DRAFTS)} ({platform}, {day})."


HANDLERS = {"fetch_source": fetch_source, "load_brand_voice": load_brand_voice, "save_post": save_post,
            "save_idea": save_idea}

# ---------------------------------------------------------------- agent loop


def run_agent(client, brand: str, brief: str, url: str | None, start: dt.date, log=print, news=False) -> str:
    days = [(start + dt.timedelta(days=i)).isoformat() for i in range(7)]
    if news:
        today = dt.date.today()
        source = (f"Source: this week's news. Today is {today.isoformat()}; only use stories published "
                  f"{(today - dt.timedelta(days=7)).isoformat()} or later. Follow News mode.")
        if brief:
            source += f"\n\nFocus from the user (steer the searches and angles toward this):\n{brief}"
    else:
        source = f"Source URL: {url}" if url else f"Brief:\n{brief}"
    messages = [{
        "role": "user",
        "content": f"Brand: {brand}\nWeek: {days[0]} to {days[-1]} (one post per day: {', '.join(days)})\n\n{source}",
    }]
    cast = studio.list_cast()
    messages[0]["content"] += "\n\nCast for Instagram/TikTok scenes (use the slug in `character`):\n" + (
        "\n".join(f"- {c['slug']}: {c['name']}, {c['role']}" for c in cast) if cast
        else "(no cast yet: describe who is on camera inside each scene's `visual` and leave `character` empty)")
    tools = TOOLS + NEWS_TOOLS if news else TOOLS
    IDEAS.clear()

    for _ in range(MAX_TURNS):
        resp = client.messages.create(
            model=MODEL, max_tokens=16000, system=SYSTEM_PROMPT, tools=tools, messages=messages,
        )
        messages.append({"role": "assistant", "content": resp.content})
        for block in resp.content:
            if block.type == "server_tool_use":
                log(f"  -> {block.name}({str(block.input.get('query', ''))[:60]})")
        if resp.stop_reason == "pause_turn":  # the server's search loop paused; resend to let it carry on
            continue
        if resp.stop_reason != "tool_use":
            return "".join(b.text for b in resp.content if b.type == "text")

        results = []
        for block in resp.content:
            if block.type != "tool_use":
                continue
            arg = next(iter(block.input.values()), "") if block.input else ""
            log(f"  -> {block.name}({str(arg)[:60]})")
            try:
                out = HANDLERS[block.name](**block.input)
                is_error = out.startswith("Error")
            except Exception as e:  # report tool errors back to Claude instead of crashing
                out, is_error = f"Error: {e}", True
            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": out, "is_error": is_error})
        messages.append({"role": "user", "content": results})
    return "Stopped: hit the turn limit."


def rewrite_post(client, brand_voice: str, post: dict, feedback: str) -> dict:
    prompt = (
        f"Brand voice guide:\n{brand_voice}\n\nRewrite this {post['platform']} post using the feedback. "
        f"Return ONLY JSON with keys hook, body, hashtags"
        f"{', media, audio, trend (same shape as the post)' if post['platform'] in VISUAL else ''}.\n\nPost:\n{json.dumps(post, indent=2)}\n\n"
        f"Feedback: {feedback}"
    )
    resp = client.messages.create(model=MODEL, max_tokens=2000,
                                  messages=[{"role": "user", "content": prompt}])
    text = "".join(b.text for b in resp.content if b.type == "text")
    match = re.search(r"\{.*\}", text, re.S)
    try:
        new = json.loads(match.group(0)) if match else None
    except json.JSONDecodeError:
        new = None
    if not isinstance(new, dict):
        print("  (couldn't parse the rewrite, keeping the original)")
        return post
    keys = ("hook", "body", "hashtags") + (("media", "audio", "trend") if post["platform"] in VISUAL else ())
    return {**post, **{k: v for k, v in new.items() if k in keys}}

# ---------------------------------------------------------------- approval step


def show(i: int, post: dict) -> None:
    print("\n" + "=" * 70)
    when = post["scheduled_at"][11:16]
    print(f"[{i}/{len(DRAFTS)}] {post['day']} {when}  {post['platform'].upper()}  {post.get('pillar', '')}")
    print("-" * 70)
    print(post["hook"] + "\n\n" + post["body"])
    if post["hashtags"]:
        print("\n" + " ".join("#" + h.lstrip("#") for h in post["hashtags"]))
    if post.get("media"):
        print("\n[media] " + "\n  ".join(media_lines(post)))
    elif post.get("visual_idea"):
        print(f"\n[visual] {post['visual_idea']}")


def review(client, brand_voice: str) -> None:
    for i, post in enumerate(DRAFTS, 1):
        while True:
            show(i, post)
            choice = input("\n(a)pprove  (e)dit  (r)ewrite with feedback  (s)kip  > ").strip().lower()
            if choice == "a":
                post["status"] = "approved"
                break
            if choice == "s":
                post["status"] = "skipped"
                break
            if choice == "e":
                new = input("New hook (blank keeps it): ").strip()
                if new:
                    post["hook"] = new
                new = input("New body (one line, use \\n for breaks; blank keeps it): ").strip()
                if new:
                    post["body"] = new.replace("\\n", "\n")
                new = input("New hashtags (space separated; blank keeps them): ").strip()
                if new:
                    post["hashtags"] = [h.lstrip("#") for h in new.split()]
            if post["platform"] == "x" and x_length(post) > X_LIMIT:
                print(f"  ! X post is {x_length(post)} characters, over the {X_LIMIT} limit")
            elif choice == "r":
                fb = input("What should change? ").strip()
                if fb:
                    post.update(rewrite_post(client, brand_voice, post, fb))
        DRAFTS[i - 1] = post

# ---------------------------------------------------------------- output


def save_calendar(brand: str, start: dt.date) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    stem = OUTPUT_DIR / f"{brand}-{start.isoformat()}"
    keep = [p for p in DRAFTS if p["status"] != "skipped"]

    stem.with_suffix(".json").write_text(json.dumps(keep, indent=2, ensure_ascii=False), encoding="utf-8")

    md = [f"# {brand} content calendar, week of {start.isoformat()}\n"]
    if IDEAS:
        md.append("# This week's ideas\n")
    for i in IDEAS:
        sections = "\n".join(f"- {s}" for s in i["blog_sections"])
        md.append(f"## Idea {i['number']}: {i['title']} ({i['kind']})\n\n"
                  f"**News peg ({i['news_date']}):** {i['news_peg']} [Source]({i['source_url']})\n\n"
                  f"**Angle:** {i['angle']}\n\n**Blog / newsletter: {i['blog_headline']}**\n\n{sections}\n\n"
                  f"CTA: {i['blog_cta']}\n")
    if IDEAS:
        md.append("# Posts\n")
    for p in keep:
        tags = " ".join("#" + h.lstrip("#") for h in p["hashtags"])
        visual = "\n".join(media_lines(p)) or f"_Visual: {p.get('visual_idea', '')}_"
        md.append(f"## {p['day']} {p['scheduled_at'][11:16]} · {p['platform']} · {p['status']}\n\n"
                  f"**{p['hook']}**\n\n{p['body']}\n\n{tags}\n\n{visual}\n"
                  + (f"\nIdea {p['idea']} · [source]({p['source_url']})\n" if p.get("idea") else ""))
    stem.with_suffix(".md").write_text("\n".join(md), encoding="utf-8")

    cards = "".join(
        f"<article class='{html.escape(p['platform'])}'><header><b>{html.escape(p['day'])} {p['scheduled_at'][11:16]}</b>"
        f"<span>{html.escape(p['platform'])} · {html.escape(p['status'])}</span></header>"
        f"<h3>{html.escape(p['hook'])}</h3><p>{html.escape(p['body']).replace(chr(10), '<br>')}</p>"
        f"<footer>{html.escape(' '.join('#' + h.lstrip('#') for h in p['hashtags']))}</footer>"
        f"<small>{'<br>'.join(map(html.escape, media_lines(p))) or html.escape(p.get('visual_idea', ''))}</small>"
        + (f"<small>Idea {p['idea']} · <a href='{html.escape(p['source_url'])}'>source</a></small>" if p.get("idea") else "")
        + "</article>"
        for p in keep
    )
    ideas = "".join(
        f"<article class='idea'><header><b>Idea {i['number']}</b><span>{html.escape(i['kind'])}</span></header>"
        f"<h3>{html.escape(i['title'])}</h3><p><b>News ({html.escape(i['news_date'])}):</b> {html.escape(i['news_peg'])} "
        f"<a href='{html.escape(i['source_url'])}'>Source</a></p><p><b>Angle:</b> {html.escape(i['angle'])}</p>"
        f"<p><b>Blog: {html.escape(i['blog_headline'])}</b></p><ul>"
        + "".join(f"<li>{html.escape(s)}</li>" for s in i["blog_sections"])
        + f"</ul><small>CTA: {html.escape(i['blog_cta'])}</small></article>"
        for i in IDEAS
    )
    ideas = f"<h2>This week's ideas</h2><main>{ideas}</main><h2>Posts</h2>" if ideas else ""
    page = f"""<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(brand)} calendar</title>
<style>body{{font-family:system-ui,sans-serif;background:#f6f3ef;margin:0;padding:32px;color:#1d1a17}}
h1{{font-weight:600}}main{{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}}
article{{background:#fff;border-radius:12px;padding:18px;border-top:4px solid #c2410c}}
article.instagram{{border-color:#9d174d}}article.tiktok{{border-color:#25a3a8}}article.x{{border-color:#1d1a17}}article.idea{{border-color:#0f766e}}
h2{{font-weight:600;margin:28px 0 12px}}ul{{font-size:14px;line-height:1.5;padding-left:18px}}
header{{display:flex;justify-content:space-between;font-size:13px;color:#6b6259}}
h3{{font-size:16px;margin:12px 0 8px}}p{{font-size:14px;line-height:1.5}}
footer{{font-size:13px;color:#c2410c}}small{{display:block;margin-top:8px;color:#6b6259}}
a.back{{display:inline-block;background:#fff;border:1px solid #e6dfd6;border-radius:10px;padding:9px 16px;
color:#1d1a17;text-decoration:none;font-weight:600}}a.back:hover{{border-color:#1d1a17}}</style></head>
<body><a class='back' href='/#schedule-sec'>&larr; Back to dashboard</a>
<script>if(location.protocol==='file:')document.querySelector('a.back').hidden=true</script>
<h1>{html.escape(brand)} · week of {start.isoformat()}</h1>{ideas}<main>{cards}</main></body></html>"""
    stem.with_suffix(".html").write_text(page, encoding="utf-8")
    return stem

# ---------------------------------------------------------------- scheduling + publishing


def load_queue() -> list[dict]:
    return json.loads(QUEUE_FILE.read_text(encoding="utf-8")) if QUEUE_FILE.exists() else []


def save_queue(queue: list[dict]) -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    QUEUE_FILE.write_text(json.dumps(queue, indent=2, ensure_ascii=False), encoding="utf-8")


def slot(post: dict, brand: str) -> tuple:
    return brand, post["scheduled_at"], post["platform"]


def schedule(brand: str) -> int:
    """Sync the queue with DRAFTS: approved posts are scheduled, any other draft is taken off.
    Posts that already went out are left alone."""
    queue = load_queue()
    published = {slot(q, q["brand"]) for q in queue if q["status"] == "published"}
    drafted = {slot(p, brand) for p in DRAFTS}
    queue = [q for q in queue if slot(q, q["brand"]) not in drafted or slot(q, q["brand"]) in published]
    approved = [{**p, "brand": brand, "status": "scheduled"} for p in DRAFTS
                if p["status"] == "approved" and slot(p, brand) not in published]
    save_queue(sorted(queue + approved, key=lambda q: q["scheduled_at"]))
    return len(approved)


class MockPublisher:
    """Stands in for a real scheduler (Buffer, Ayrshare) until the social accounts exist.
    A real publisher only needs the same publish(post) -> post_id method."""

    name = "mock"

    def publish(self, post: dict) -> str:
        text = publish_text(post)
        if post["platform"] == "x" and x_length(post) > X_LIMIT:
            raise ValueError(f"X post is {x_length(post)} characters, over {X_LIMIT}")
        if post["platform"] in VISUAL and not post.get("reel"):
            kind = "video" if post.get("format") == "reel" else "images"
            print(f"  note: {LABELS[post['platform']]} needs the {kind}; using the shot list as a placeholder")
        post_id = f"mock-{post['platform']}-{post['scheduled_at'][:16].replace(':', '')}"
        with PUBLISH_LOG.open("a", encoding="utf-8") as log:
            log.write(f"--- {dt.datetime.now().isoformat(timespec='seconds')} {post_id}\n{text}\n\n")
        return post_id


def publish(publisher, everything: bool) -> None:
    queue = load_queue()
    now = dt.datetime.now(ZoneInfo(TIMEZONE))
    due = [q for q in queue if q["status"] == "scheduled"
           and (everything or dt.datetime.fromisoformat(q["scheduled_at"]) <= now)]
    if not due:
        upcoming = [q["scheduled_at"] for q in queue if q["status"] == "scheduled"]
        print(f"Nothing due. Next post: {min(upcoming)}" if upcoming else "No scheduled posts in the queue.")
        return
    for post in due:
        label = LABELS[post["platform"]]
        print("\n" + "=" * 70 + f"\n{label}  ·  {post['scheduled_at'][:16].replace('T', ' ')}  ·  {post['brand']}\n" + "-" * 70)
        print(publish_text(post))
        try:
            post["post_id"] = publisher.publish(post)
            post["status"] = "published"
            print(f"\n  published via {publisher.name}: {post['post_id']}")
        except Exception as e:  # one bad post shouldn't stop the rest
            post["status"], post["error"] = "failed", str(e)
            print(f"\n  FAILED: {e}")
        save_queue(queue)
    done = sum(q["status"] == "published" for q in due)
    print(f"\n{done}/{len(due)} published. Log: {PUBLISH_LOG}")
    return due

# ---------------------------------------------------------------- dashboard (localhost)

JOB = {"running": False, "log": [], "error": "", "summary": "", "brand": "", "start": ""}


def key_ok() -> bool:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    return key.startswith("sk-ant-") and "your-key-here" not in key


def api_message(e: Exception) -> str:
    body = getattr(e, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return body["error"].get("message", str(e))
    return getattr(e, "message", str(e))


def generate_job(brand: str, brief: str, url: str | None, start: dt.date, news: bool = False) -> None:
    import anthropic

    try:
        JOB["summary"] = run_agent(anthropic.Anthropic(), brand, brief, url, start, log=JOB["log"].append, news=news)
    except Exception as e:  # shown in the dashboard instead of killing the server
        JOB["error"] = api_message(e)
    finally:
        JOB["running"] = False
        save_session()


def save_session() -> None:
    """Persist the week being reviewed so restarting the dashboard doesn't lose the drafts."""
    OUTPUT_DIR.mkdir(exist_ok=True)
    SESSION_FILE.write_text(json.dumps({"brand": JOB["brand"], "start": JOB["start"], "drafts": DRAFTS,
                                        "ideas": IDEAS}, indent=2, ensure_ascii=False), encoding="utf-8")


def load_session() -> None:
    if SESSION_FILE.exists():
        saved = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
        JOB.update(brand=saved["brand"], start=saved["start"])
        DRAFTS[:] = saved["drafts"]
        IDEAS[:] = saved.get("ideas", [])


def sync_schedule() -> None:
    """Keep the queue and the calendar files in step with the drafts after every review action."""
    save_calendar(JOB["brand"], dt.date.fromisoformat(JOB["start"]))
    schedule(JOB["brand"])
    save_session()


def dashboard_state() -> dict:
    brands = sorted(p.stem for p in BRANDS_DIR.glob("*.md") if p.stem != "_template")
    calendar = f"{JOB['brand']}-{JOB['start']}.html"
    return {
        "config": {"model": MODEL, "timezone": TIMEZONE, "key_ok": key_ok(), "post_times": POST_TIMES},
        "brands": brands,
        "ctas": {b: dict(zip(("label", "url"), brand_cta(b))) for b in brands},
        "calendar": calendar if (OUTPUT_DIR / calendar).exists() else "",
        "next_monday": next_monday().isoformat(),
        "sample_brief": (ROOT / "samples" / "brief.txt").read_text(encoding="utf-8"),
        "job": JOB, "drafts": DRAFTS, "ideas": IDEAS, "queue": load_queue(), "x_limit": X_LIMIT,
        "cast": studio.list_cast(),
        "studio": {"busy": STUDIO["active"] > 0, "error": STUDIO["error"], "gemini_ok": studio.gemini_ok(),
                   "tools_ok": studio.tools_ok()[0], "tools_msg": studio.tools_ok()[1],
                   "price_per_sec": studio.VIDEO_PRICE_PER_SEC},
    }


def dashboard_action(path: str, data: dict) -> dict:
    if path == "/api/generate":
        if JOB["running"]:
            raise ValueError("Already drafting, wait for it to finish.")
        if not key_ok():
            raise ValueError("No API key. In .env the line must read ANTHROPIC_API_KEY=sk-ant-...")
        brief, url = data.get("brief", "").strip(), data.get("url", "").strip() or None
        news = bool(data.get("news"))
        if not (brief or url or news):
            raise ValueError("Add a brief or a URL.")
        start = dt.date.fromisoformat(data.get("start") or next_monday().isoformat())
        DRAFTS.clear()
        IDEAS.clear()
        JOB.update(running=True, log=[], error="", summary="", brand=data.get("brand", "accendra"),
                   start=start.isoformat())
        threading.Thread(target=generate_job, args=(JOB["brand"], brief, url, start, news), daemon=True).start()
        return {"ok": True}

    if m := re.fullmatch(r"/api/drafts/(\d+)", path):
        i = int(m.group(1))
        if i >= len(DRAFTS):
            raise ValueError("No such draft.")
        post, action = DRAFTS[i], data.get("action")
        if action in ("approve", "skip", "reset"):
            post["status"] = {"approve": "approved", "skip": "skipped", "reset": "draft"}[action]
        elif action == "edit":
            post["hook"], post["body"] = data["hook"].strip(), data["body"].strip()
            post["hashtags"] = [h.lstrip("#") for h in data.get("hashtags", "").split()]
            post["cta"] = bool(data.get("cta"))
        elif action == "rewrite":
            import anthropic

            post.update(rewrite_post(anthropic.Anthropic(), load_brand_voice(JOB["brand"]), post, data["feedback"]))
        else:
            raise ValueError(f"Unknown action '{action}'.")
        sync_schedule()
        return {"ok": True}

    if path == "/api/approve-all":
        for p in DRAFTS:
            if p["status"] == "draft":
                p["status"] = "approved"
        sync_schedule()
        return {"ok": True}

    if path == "/api/publish":
        due = publish(MockPublisher(), everything=bool(data.get("all")))
        return {"published": sum(p["status"] == "published" for p in due or []),
                "failed": sum(p["status"] == "failed" for p in due or [])}

    if path == "/api/clear-queue":
        save_queue([])
        return {"ok": True}

    if path.startswith(("/api/cast/", "/api/studio/")):
        return studio_action(path, data)

    raise LookupError(path)

# ---------------------------------------------------------------- studio (video rendering)

STUDIO = {"active": 0, "error": ""}
STUDIO_LOCK = threading.Lock()
SHOT_FIELDS = ("kind", "visual", "character", "dialogue", "on_screen_text", "seconds", "diagram", "prompt")


def in_background(fn, *args) -> None:
    """Run a slow studio job (Gemini calls, FFmpeg) off the request thread; the page polls for progress."""
    def run():
        try:
            fn(*args)
        except Exception as e:  # the shot or character records its own error; this catches the rest
            STUDIO["error"] = api_message(e)
        finally:
            with STUDIO_LOCK:
                STUDIO["active"] -= 1
            save_session()
            if JOB["start"]:
                sync_schedule()

    with STUDIO_LOCK:
        STUDIO["active"] += 1
    STUDIO["error"] = ""
    threading.Thread(target=run, daemon=True).start()


def need_gemini() -> None:
    if not studio.gemini_ok():
        raise ValueError("Add GEMINI_API_KEY=... to .env and restart the dashboard to generate scenes and characters.")


def render_shots(post: dict, targets: list[int]) -> None:
    for n in targets:
        try:
            studio.render_shot(post, n, JOB["brand"] or "accendra")
        except Exception:
            pass  # the error is on the shot; keep going with the rest


def suggest_and_draw_cast(brand: str) -> None:
    import anthropic

    for c in studio.suggest_cast(anthropic.Anthropic(), MODEL, load_brand_voice(brand)):
        if studio.gemini_ok():
            try:
                studio.render_character(c["slug"])
            except Exception:
                pass


def studio_action(path: str, data: dict) -> dict:
    if path == "/api/cast/suggest":
        in_background(suggest_and_draw_cast, JOB["brand"] or "accendra")
    elif path == "/api/cast/save":
        c = studio.save_character(data.get("name", ""), data.get("role", ""), data.get("look", ""),
                                  data.get("voice", ""), data.get("slug", ""))
        if studio.gemini_ok():
            in_background(studio.render_character, c["slug"])
    elif path == "/api/cast/render":
        need_gemini()
        in_background(studio.render_character, data["slug"])
    elif path == "/api/cast/delete":
        studio.delete_character(data["slug"])
    elif m := re.fullmatch(r"/api/studio/(\d+)/(\w+)", path):
        i, action = int(m.group(1)), m.group(2)
        if i >= len(DRAFTS) or DRAFTS[i]["platform"] not in VISUAL:
            raise ValueError("No such video post.")
        post = DRAFTS[i]
        media = post.setdefault("media", [])
        studio.ensure_ids(post)
        n = data.get("n")
        if action == "shot":
            shot = media[n]
            for k in SHOT_FIELDS:
                if k in data:
                    shot[k] = int(data[k] or 0) if k == "seconds" else str(data[k]).strip()
            shot["stale"] = bool(shot.get("clip"))
        elif action == "add":
            kind = data.get("kind", "card")
            at = len(media) if n is None else n + 1
            media.insert(at, {"kind": kind, "visual": "", "on_screen_text": "", "seconds": 4 if kind == "card" else 6})
            studio.ensure_ids(post)
        elif action == "move":
            j = n + int(data.get("dir", 1))
            if 0 <= j < len(media):
                media[n], media[j] = media[j], media[n]
        elif action == "delete":
            media.pop(n)
        elif action == "render":
            if n is not None:
                targets = [n]
            else:
                targets = [k for k, s in enumerate(media) if not s.get("clip") or s.get("stale")]
                if not data.get("scenes"):
                    targets = [k for k in targets if media[k]["kind"] == "card"]
            if any(media[k]["kind"] == "scene" for k in targets):
                need_gemini()
            ok, why = studio.tools_ok()
            if not ok:
                raise ValueError(why)
            for k in targets:
                media[k].update(status="queued", error="")
            in_background(render_shots, post, targets)
            return {"ok": True, "count": len(targets)}
        elif action == "export":
            missing = [str(k + 1) for k, s in enumerate(media) if not s.get("clip") or s.get("stale")]
            if missing:
                raise ValueError(f"Render shot {', '.join(missing)} first.")
            post["reel_status"] = "rendering"
            in_background(studio.export_reel, post)
            return {"ok": True}
        else:
            raise ValueError(f"Unknown studio action '{action}'.")
        if post.get("reel"):
            post["reel_stale"] = True
        save_session()
    else:
        raise LookupError(path)
    return {"ok": True}


class Dashboard(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep the terminal quiet
        pass

    def send(self, body: bytes, ctype: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, code: int = 200) -> None:
        self.send(json.dumps(data, ensure_ascii=False).encode(), "application/json", code)

    def do_GET(self) -> None:
        if self.path == "/":
            self.send((ROOT / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/state":
            self.send_json(dashboard_state())
        elif (m := re.fullmatch(r"/output/([\w.-]+\.html)", self.path)) and (OUTPUT_DIR / m.group(1)).exists():
            self.send((OUTPUT_DIR / m.group(1)).read_bytes(), "text/html; charset=utf-8")
        elif m := re.fullmatch(r"/reels/([\w-]+)/([\w-]+\.(?:mp4|png))(?:\?.*)?", self.path):
            self.send_file(studio.REELS_DIR / m.group(1) / m.group(2))
        elif m := re.fullmatch(r"/cast/([\w-]+\.png)(?:\?.*)?", self.path):
            self.send_file(studio.CAST_DIR / m.group(1))
        else:
            self.send_json({"error": "Not found"}, 404)

    def send_file(self, path: Path) -> None:
        """Serve a rendered image or video, honoring Range requests so video players can seek."""
        if not path.exists():
            return self.send_json({"error": "Not found"}, 404)
        data = path.read_bytes()
        ctype = "video/mp4" if path.suffix == ".mp4" else "image/png"
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if not rng:
            return self.send(data, ctype)
        start = int(rng.group(1) or 0)
        end = min(int(rng.group(2) or len(data) - 1), len(data) - 1)
        chunk = data[start:end + 1]
        self.send_response(206)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)

    def do_POST(self) -> None:
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_json(dashboard_action(self.path, json.loads(raw or b"{}")))
        except LookupError:
            self.send_json({"error": "Not found"}, 404)
        except (ValueError, KeyError) as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:  # API errors (credits, auth) go to the page, not a crash
            self.send_json({"error": api_message(e)}, 502)


def serve(port: int) -> None:
    import webbrowser

    load_session()
    if DRAFTS:
        sync_schedule()
    server = ThreadingHTTPServer(("127.0.0.1", port), Dashboard)
    url = f"http://localhost:{port}"
    print(f"Dashboard running at {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    server.serve_forever()

# ---------------------------------------------------------------- main


def next_monday() -> dt.date:
    today = dt.date.today()
    return today + dt.timedelta(days=(7 - today.weekday()) % 7 or 7)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--brand", default="accendra")
    ap.add_argument("--brief")
    ap.add_argument("--brief-file")
    ap.add_argument("--url")
    ap.add_argument("--news", action="store_true", help="Research the past 7 days of AI news as the source")
    ap.add_argument("--start", help="Week start date YYYY-MM-DD (default: next Monday)")
    ap.add_argument("--no-review", action="store_true", help="Skip the approval step")
    ap.add_argument("--dry-run", action="store_true", help="Check setup without calling the API")
    ap.add_argument("--publish", action="store_true", help="Publish queued posts that are due")
    ap.add_argument("--publish-all", action="store_true", help="Demo: publish every queued post now")
    ap.add_argument("--serve", action="store_true", help="Run the dashboard on localhost")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()

    if args.serve:
        serve(args.port)
        return
    if args.publish or args.publish_all:
        publish(MockPublisher(), everything=args.publish_all)
        return

    start = dt.date.fromisoformat(args.start) if args.start else next_monday()
    brief = args.brief or (Path(args.brief_file).read_text(encoding="utf-8") if args.brief_file else "")

    if args.dry_run:
        print(f"Model: {MODEL}")
        print(f"System prompt: {len(SYSTEM_PROMPT)} chars")
        print(f"Brand '{args.brand}': {load_brand_voice(args.brand)[:80]!r}...")
        print(f"Tools: {', '.join(t['name'] for t in TOOLS)}")
        print(f"Week starts: {start}")
        print("API key set:", key_ok())
        return

    if not (brief or args.url or args.news):
        sys.exit("Give a --brief, --brief-file, --url or --news.")
    if not key_ok():
        sys.exit("No API key found. In .env the line must read ANTHROPIC_API_KEY=sk-ant-... (with the = sign).")

    import anthropic

    client = anthropic.Anthropic()
    print(f"Drafting a week of posts for {args.brand} with {MODEL}...")
    summary = run_agent(client, args.brand, brief, args.url, start, news=args.news)
    print("\n" + summary)

    if not DRAFTS:
        sys.exit("No posts were saved.")
    if not args.no_review:
        review(client, load_brand_voice(args.brand))
    stem = save_calendar(args.brand, start)
    approved = schedule(args.brand)
    print(f"\n{approved}/{len(DRAFTS)} approved and scheduled ({TIMEZONE}). Saved {stem}.md / .json / .html")
    if approved:
        print("Run `python agent.py --publish-all` to publish the queue now (mock).")


if __name__ == "__main__":
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    MODEL = os.getenv("MODEL", MODEL)
    TIMEZONE = os.getenv("TIMEZONE", TIMEZONE)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nStopped.")
    except Exception as e:
        if type(e).__module__.startswith("anthropic"):  # API/auth errors: one readable line, no traceback
            sys.exit(f"Anthropic API error: {api_message(e)}")
        raise
