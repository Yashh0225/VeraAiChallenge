# Vera Bot: magicpin AI Challenge submission

A small FastAPI service that decides **when** to message a merchant (or their customer) and writes **one specific WhatsApp message with one clear call to action**.

## Approach in one line
**Code picks the facts, the LLM only writes the words, and a validator checks every number.**

## How a message is made
1. **Context store** (`app/store.py`): keeps the latest version of every category, merchant, customer and trigger. Same version twice is a no-op; a higher version replaces atomically.
2. **Decide** (`app/main.py → plan_tick`): on every `/v1/tick`, drop expired triggers and triggers without real merchant data, rank the rest by priority, keep at most one message per recipient, cap at 20.
3. **Fact sheet** (`app/facts.py`): deterministic code extracts the merchant's name, locality, metrics vs peer median, real offers, the trigger's details, the customer's history and the category voice (clinical for dentists, visual for salons, timely for restaurants, utility-first for pharmacies).
4. **Write** (`app/composer.py`): the LLM gets only the fact sheet and strict rules: open with the trigger, cite 1–2 real numbers, match the voice, end with one yes/no CTA.
5. **Validate**: any number in the message that is not in the fact sheet means rejection, and we fall back to a deterministic template that is still specific. Hallucinations cannot reach the merchant.
6. **Replies** (`app/replies.py`): rules classify accept / decline / question / auto-reply / stop / hostile before any LLM call. Auto-replies → `wait` (then `end` on repeat), stop or hostile → polite `end`, accept → confirm plus next low-effort step.

## Model choice
Gemini Flash (`gemini-3.8-flash`, free tier) at temperature 0 with a response cache, so the same input always returns the same output. Switch providers with `LLM_PROVIDER=gemini|openai|groq|none`. With `none`, the bot runs fully on templates.

## Tradeoffs
- **Rules plus LLM, not pure LLM**: less creative, but no made-up facts and predictable decisions, which the judge rewards.
- **In-memory store**: simple and fast. A restart loses context, but the judge re-pushes it. Redis would be the next step.
- **20 s tick budget**: LLM calls run in parallel, and anything slower falls back to a template, so we never break the 30 s timeout.
- **Regex reply classifier**: instant and testable, but can miss unusual phrasing. The LLM handles the leftover "question/other" cases.

## Run
```bash
pip install -r requirements.txt
export LLM_PROVIDER=gemini LLM_API_KEY=...   # or LLM_PROVIDER=none
uvicorn app.main:app --port 8000
python -m pytest -q
```
Deploy: `render.yaml` (Render) or `Dockerfile` (anywhere). Health check: `/v1/healthz`.
