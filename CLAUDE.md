# Social Posting Agent

Python CLI agent: brand + brief/URL -> 7 social posts -> human approval -> content calendar (md/json/html).
Built for the Claude Women in Tech workshop, Barcelona, 21 Oct 2026. Will become an Accendra product and the content agent for client proposals.

## Layout
- `agent.py` - tools, agent loop, approval step, output writers, scheduling queue, mock publisher, dashboard server
- `studio.py` - video Studio: cast characters, Gemini Omni scenes, HTML cards via headless Chrome, FFmpeg assembly
- `cast/` - recurring AI characters (`<slug>.json` + reference `<slug>.png`); videos never show Lyndsey or real people
- `dashboard.html` - the localhost dashboard page (served by `agent.py --serve`)
- `prompts/system.md` - the agent's system prompt (edit this to change writing behavior)
- `brands/<slug>.md` - one brand voice guide per client; `_template.md` for new ones; `lyndsey.md` is Lyndsey's personal first-person voice
- `samples/brief.txt` - demo input
- `output/` - generated calendars (gitignored)

## Run
- `python agent.py --dry-run` - setup check, no API call
- `python agent.py --brand accendra --brief-file samples/brief.txt`
- `python agent.py --brand accendra --url <blog url> --start 2026-10-26`
- `python agent.py --brand lyndsey --news [--brief "focus"]` - researches the past 7 days of AI news (web search), saves 3 ideas with blog outlines, then 7 posts. The dashboard's Brief button runs this mode.
- `--no-review` skips the approval step
- `python agent.py --serve` - dashboard at http://localhost:8000 (`--port` to change)
- `python agent.py --publish` / `--publish-all` - mock-publish due / all queued posts
- Use `.venv/bin/python` (system Python is 3.9, deps live in `.venv`)

## Conventions
- Model comes from `MODEL` in `.env` (default `claude-opus-5-5`)
- Manual tool-use loop with the Anthropic Python SDK (`client.messages.create`)
- Studio uses the Gemini API over httpx (`GEMINI_API_KEY`; video `gemini-omni-1.1-flash`, images `gemini-nano-banana-2.1`), plus FFmpeg (`brew install ffmpeg`) and Google Chrome as external programs
- Tool errors go back to Claude as `is_error` tool results; never crash the loop
- Never hardcode API keys; `.env` is gitignored
- Keep dependencies to anthropic, httpx, python-dotenv

## Workshop priorities (in order)
1. One clean end-to-end run on the sample brief
2. Approval step works (approve / edit / rewrite / skip)
3. HTML preview looks good on a projector
4. Stretch: Notion or Buffer export, image prompts, a second brand
