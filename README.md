# social-posting-agent

Give it a brand voice guide and a brief, a URL, or this week's AI news. It writes a week of on-brand social posts, walks you through approving each one, and saves a content calendar.

Built for the Claude Women in Tech workshop in Barcelona, October 2026.

## What it does

| Step | What happens |
|---|---|
| Read the brand | Loads a voice guide from `brands/<slug>.md`: audience, tone, content pillars, platform rules, words to avoid. |
| Find the source | Takes a brief you type, a URL it fetches and reads, or `--news`, which researches the past 7 days of AI news with web search and saves three ideas with blog outlines. |
| Write the week | Drafts 7 posts across LinkedIn, X, Instagram and TikTok, each tied to a content pillar. |
| Ask a human | You approve, edit, rewrite with feedback, or skip every post before it is saved. |
| Save the calendar | Writes the week as Markdown, JSON and an HTML preview, then queues the posts on a schedule. |

Publishing uses a mock publisher, so nothing is posted to a real account.

## Quick start

```bash
git clone https://github.com/LReed2144/social-posting-agent.git
cd social-posting-agent
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env    # add your ANTHROPIC_API_KEY

python agent.py --dry-run                                         # setup check, no API call
python agent.py --brand accendra --brief-file samples/brief.txt   # one full run
```

## More ways to run it

```bash
python agent.py --brand accendra --url <blog url> --start 2026-10-26
python agent.py --brand lyndsey --news          # this week's AI news as the source
python agent.py --serve                         # dashboard at http://localhost:8000
python agent.py --publish                       # mock-publish queued posts that are due
python agent.py --no-review ...                 # skip the approval step
```

## Add your own brand

Copy `brands/_template.md` to `brands/<your-brand>.md` and fill it in. Two examples ship with the repo: a company voice (`accendra.md`) and a first-person voice (`lyndsey.md`).

## Studio

`studio.py` turns an Instagram or TikTok shot list into a finished vertical video. It uses a cast of recurring AI characters defined in `cast/`, generates scenes with the Gemini API, renders title cards as HTML through headless Chrome, and assembles everything with FFmpeg. No real person appears on camera. Studio needs a `GEMINI_API_KEY` and FFmpeg installed.

## How it's built

- **A plain tool-use loop.** No framework. The agent runs on the Anthropic Python SDK with five tools: `load_brand_voice`, `fetch_source`, `web_search`, `save_idea` and `save_post`.
- **Errors go back to the model.** A failed tool call returns as an error result so Claude can recover, and the loop never crashes.
- **The prompt is a file.** Writing behavior lives in `prompts/system.md`, so you can change it without touching code.
- **Three dependencies.** anthropic, httpx and python-dotenv.
