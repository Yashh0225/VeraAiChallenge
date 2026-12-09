# LEARNING.md: How this project was built, phase by phase

This file is for me (Yash) to understand and explain every choice in an interview.
Read it top to bottom once, then open the matching code file for each phase.

---

## Phase 0: Understand the problem before writing code

**What magicpin wants:** Vera is an AI assistant that messages shop owners (dentists, salons, restaurants, gyms, pharmacies) on WhatsApp. They want a "brain" that decides:
- *Should* I message this merchant right now? (decision)
- *What* exactly should I say? (message)

**How we are tested:** a "judge" program calls our public URL. It pushes data, asks "what do you want to send now?", replies like a merchant would, and an LLM scores each message 0–10 on:

| Dimension | What it means in plain words |
|---|---|
| Decision quality | Did you pick the right moment and the right reason? |
| Specificity | Did you use real numbers, offers and dates, not vague words? |
| Category fit | Does a dentist message sound clinical and a salon message sound fun? |
| Merchant fit | Is it about *this* merchant's data, not a template? |
| Engagement | Is there one easy reason to reply now? |

**Biggest risk:** made-up facts (hallucinations). The judge punishes them hard. That one fact shaped the whole design.

---

## Phase 1: The web server skeleton (`app/main.py`)

**Concept: an API.** Our bot is a website without pages. Other programs talk to it by sending JSON to URLs (endpoints).

**Why FastAPI?** It's the most popular Python API framework: very little code, fast, and it gives free docs at `/docs`.

The 5 endpoints:
- `GET /v1/healthz`: "Are you alive?" Three failures and we're disqualified, so it does nothing heavy.
- `GET /v1/metadata`: our team name and approach.
- `POST /v1/context`: the judge gives us data.
- `POST /v1/tick`: the judge's alarm clock: "Anything to send now?"
- `POST /v1/reply`: a merchant answered, so what do we do next?

**Defensive coding:** we read the body with `request.json()` inside a `try`, so bad input never crashes the server. A crash means a failed check.

---

## Phase 2: Memory, the context store (`app/store.py`)

**Concept: state.** The judge sends data once and expects us to remember it.

We keep a dictionary `(scope, id) → {version, payload}`.

**Concept: idempotency.** Sending the same thing twice has the same effect as sending it once. The judge may retry requests, so:
- same version → ignore ("no-op"),
- higher version → replace,
- lower version → ignore (it's old news).

**Concept: thread lock.** Several requests can arrive at the same moment (10 per second). A `Lock` stops two of them from editing the dictionary at once.

*Tradeoff:* everything lives in RAM, so a restart forgets it. That's fine for this challenge. In production I'd use Redis or a database.

---

## Phase 3: Picking facts with code, not AI (`app/facts.py`)

**Key idea of the whole project:**
> Code decides WHAT to say. The LLM only decides HOW to say it.

`build_fact_sheet()` produces a small, clean dictionary like:
```
merchant_name: Dr. Meera
trigger_kind: research_digest
performance: ["CTR: 2.1% vs peer median 3%"]
offers: ["Dental Cleaning @ ₹299"]
voice: clinical, calm, trustworthy...
```
- **Peer comparison** ("2.1% vs 3%") is the most persuasive fact for a merchant, so we compute it in code.
- **Category voice** is a simple lookup table. Dentist → clinical, salon → visual, and so on. This directly targets the "category fit" score.
- `dig()` searches nested JSON for common key names, so small changes in the data format don't break us.

---

## Phase 4: Writing the message with an LLM (`app/composer.py`, `app/llm.py`)

**Prompt design:** the system prompt is a list of hard rules (use only the given facts, open with the trigger, 1–2 real numbers, one yes/no CTA, max 300 chars). We ask for **JSON output** (`{"body", "rationale"}`) so code can read it reliably.

**Concept: guardrail / validator.** After the LLM answers, `validate()` pulls every number out of the message and checks that it exists in the fact sheet. If the LLM invented "40% off", we throw that message away.

**Concept: graceful fallback.** If the LLM is slow, down, out of free quota, or hallucinated, we use `template_message()`. It's plain code, but it still uses the name, trigger, metric and offer. The bot never goes silent.

**Determinism:** temperature 0 plus a cache keyed on the prompt means the same input gives the same output. The judge checks for "unstable responses".

**Why plain `urllib` and not an SDK?** It has zero extra dependencies and lets us switch providers (Gemini, OpenAI or Groq) with one env variable.

---

## Phase 5: Handling replies (`app/replies.py`)

Real merchants reply in messy ways. The judge tests this on purpose: auto-replies, hostile messages, off-topic chat.

We **classify first with regex rules** (fast, free, predictable):

| Message type | Example | Our action |
|---|---|---|
| auto_reply | "Thank you for contacting us…" | `wait`; on the 2nd one, `end` |
| stop / hostile | "stop", "this is spam" | `end` with a polite one-liner |
| decline | "no", "not now" | offer to check back later |
| accept | "yes", "haan", "ok" | confirm plus one next small step |
| question / other | "how much will it cost?" | LLM answers using only known facts |

A turn cap (8) stops endless loops. Respecting "stop" matters: spamming a merchant is the worst possible decision.

---

## Phase 6: The decision loop (`plan_tick` in `app/main.py`)

On every tick:
1. Look up each available trigger. Skip it if it's **expired** or the **merchant is unknown** (never message without data).
2. **Rank** by priority/urgency.
3. **One message per recipient per tick** (no spamming).
4. **Suppression key** (like `research:m_001:2026-W17`): if we already sent it, don't send it again.
5. Compose up to 20 messages **in parallel threads**, with a 20-second budget. Anything not done in time gets the instant template. The judge's limit is 30 s, so we're always safe.

---

## Phase 7: Testing (`tests/test_smoke.py` plus the official judge)

- `python -m pytest -q` runs fake-data tests: health, idempotency, tick, suppression and reply types.
- Then run the starter kit's `judge_simulator.py` against our local server, read the low scores and the judge's rationale, and improve the prompt or the fact picking. Repeat.

---

## Phase 8: Deploying

**Concept: deployment** means putting the server on a computer that's always on, with a public URL.
- `render.yaml` / `Procfile`: tell Render how to install and start the app.
- `Dockerfile`: works on any host (Railway, Koyeb, Hugging Face Spaces, Fly).
- Secrets like `LLM_API_KEY` go in the host's environment settings, **never in Git**.
- Free hosts may "sleep" when idle. Keep the bot awake with a free pinger (for example UptimeRobot hitting `/v1/healthz` every 5 minutes) during judging.

---

## Interview cheat sheet: questions you may get

- **Why not let the LLM do everything?** Because LLMs invent facts and the judge rejects those. Splitting "facts in code" from "wording in the LLM" makes the bot both accurate and natural.
- **What if the LLM API fails?** The template fallback keeps it working, just less polished.
- **How do you avoid spamming?** Suppression keys, one message per recipient per tick, and respecting stop or hostile replies.
- **How would you scale it?** Redis for the store, a queue for composing, per-category prompt tuning, and A/B testing on reply rates.
- **What would you improve with more time?** Learn from reply data which triggers actually get responses, and rank triggers by expected reply rate instead of fixed priority.
