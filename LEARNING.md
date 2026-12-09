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
- `POST /v1/teardown`: wipe everything at the end (privacy rule).
- `POST /v1/context`: the judge gives us data.
- `POST /v1/tick`: the judge's alarm clock: "Anything to send now?"
- `POST /v1/reply`: a merchant answered, so what do we do next?

**Defensive coding:** we read the body with `request.json()` inside a `try`, so bad input never crashes the server. A crash means a failed check.

---

## Phase 2: Memory, the context store (`app/store.py`)

**Concept: state.** The judge sends data once (5 categories, 50 merchants, 200 customers, then triggers) and expects us to remember it.

We keep a dictionary `(scope, id) → {version, payload}`.

**Concept: idempotency + versioning.** Sending the same thing twice has the same effect as once.
- Same or older version → reply **409 `stale_version`** (exactly what `docs/examples/api-call-examples.md` 1.5 expects).
- Higher version → replace the old one. This is how the judge injects new digest items and new performance numbers mid-test, and our next message automatically uses them.
- Bad scope → **400**.

**Concept: thread lock.** Up to 10 requests per second can arrive at once. A `Lock` stops two of them from editing the dictionary at the same time.

---

## Phase 3: Picking facts with code, not AI (`app/facts.py`)

**Key idea of the whole project:**
> Code decides WHAT can be said. The LLM only decides HOW to say it.

`build_fact_sheet()` reads the real dataset fields and produces a clean summary:
- `salutation`: "Dr. Meera" for dentists (the judge checks the "Dr." prefix), the owner's first name otherwise.
- `digest_item`: the trigger only says `top_item_id: d_2026W17_jida_fluoride`. Code **looks it up** in the category digest to get the title, source ("JIDA Oct 2026, p.14"), trial size (2,100) and summary.
- `performance`: CTR 2.1% **vs peer median 3%**. Comparing against peers is the most persuasive fact for a merchant.
- `active_offers`: only `status: active` ones. Expired offers would be a wrong fact.
- `customer`: name, state (lapsed_soft…), last visit, preferred slots, consent, language.
- `language`: Hinglish for customers with `hi-en mix`, English plus a light touch for merchants.

---

## Phase 4: Writing the message (`app/composer.py`, `app/llm.py`)

**Concept: routing by trigger kind (playbooks).** A research digest, a recall reminder and a competitor alert need different messages. `PLAYBOOK` has 26 kinds. Each has:
- an **angle** (what a great message for that kind does, for example "cite the source, link it to their cohort"),
- a **CTA type** (`binary_yes_no`, `open_ended`, `multi_choice_slot`),
- a **next step** (what we do if they say yes; the reply handler reuses it).

**Prompt design:** the system prompt is a list of hard rules taken from the brief's "anti-patterns" section: no preamble, no invented facts, one CTA at the end, no URLs, no taboo words, cite sources. We ask for **JSON output** so code can read it reliably.

**Concept: guardrail / validator.** After the LLM answers, `validate()` checks:
1. every number in the message exists in the fact sheet (no "40% off" made up),
2. no taboo word from the category voice ("guaranteed", "miracle"…),
3. no URL (the brief gives −3 per URL),
4. not a repeat of an earlier message.
If any check fails, we throw the LLM text away.

**Concept: graceful fallback.** `template_message()` is plain code with one template per trigger kind. It still uses the name, the trigger, real numbers and the offer. It's used when the LLM is slow, out of free quota, missing, or failed the validator, so the bot is never silent and never wrong.

**Free-tier survival (`llm.py`):**
- *Rate limiter*: at most `LLM_RPM` calls per minute. After a 429 error it pauses for 20 s.
- *Model fallback*: if `gemini-3.8-flash` isn't available for your key (404), it tries the next model.
- *Determinism*: temperature 0 plus a cache, so the same input gives the same output.

---

## Phase 5: Handling replies (`app/replies.py`)

The judge's replay tests are exactly the three pain points from the brief. We **classify first with rules** (fast, free, predictable):

| Message | Example | Our action |
|---|---|---|
| auto-reply (regex **or** same text repeated) | "Thank you for contacting us…" | 1st: one short nudge for the owner · 2nd: `wait` 24h · 3rd: `end` |
| stop / hostile | "Stop messaging me, useless spam" | `end` + never message this merchant again |
| accept / intent | "Ok let's do it", "haan", "go ahead" | **action mode**: "on it, sharing the draft in 10 min, reply CONFIRM". No qualifying questions (production Vera's mistake). |
| off-topic | "help me file GST?" | politely decline, steer back to the plan |
| decline / later | "no" / "busy, later" | `end` / `wait` 1h |
| question | "how much will it cost?" | LLM answers using only known facts |

Auto-replies are counted **per merchant**, not just per conversation, because the judge simulator sends each auto-reply with a new conversation id.

---

## Phase 6: The decision loop (`plan_tick` in `app/main.py`)

On every `/v1/tick`, for each available trigger:
1. Skip it if the merchant (or customer) data is missing. We never message blind.
2. Skip it if it's **expired**, already **sent** (suppression key), the customer has **no consent**, or the merchant **opted out**.
3. **Rank by urgency** (1–5) and send **one message per recipient per tick**. Restraint is rewarded and spam is penalised.
4. Compose in **parallel threads** with a 9 s budget. Anything slower gets the instant template.

**Pre-composing:** when a trigger is pushed to `/v1/context`, a background thread already asks the LLM for the message. By the time `/v1/tick` arrives, the answer is usually ready, which keeps it instant and spreads LLM calls over time (good for free quota).

**Clock guard:** the official `judge_simulator.py` sends the *real* date (Dec 2026) while the dataset's triggers expire in mid-2026. If more than half the triggers look expired at `now`, we assume the clock is wall time, not simulated, and don't drop everything.

---

## Phase 7: Testing

- `python -m pytest -q`: 7 tests on the official seed data. They cover health counts, 409/400, **every seed trigger composes without invented numbers**, tick and suppression, intent/off-topic/hostile replies, auto-reply backoff, expiry, and that a hallucinating LLM gets rejected.
- `python scripts/local_harness.py`: a mini harness. It pushes 5/50/200 contexts, sends triggers in waves, ticks with a simulated clock and prints every message.
- `python judge_simulator.py` (set your key and `BOT_URL` at the top): the official judge. It passed warmup, auto-reply, intent and hostile.
- `python scripts/make_submission.py`: writes `submission.jsonl` for the 30 canonical test pairs.

---

## Phase 8: Deploying

**Concept: deployment** means putting the server on an always-on computer with a public URL.
- `render.yaml`: tells Render how to install and start the app. `Dockerfile` works on other hosts.
- Secrets like `LLM_API_KEY` go in the host's **Environment** settings, **never in Git**.
- Free Render instances sleep after about 15 minutes idle and lose memory on restart. Keep the bot awake with a free pinger (UptimeRobot → `/v1/healthz` every 5 min). During judging, the judge's own 60 s health checks keep it awake.

---

## Phase 9: Debugging in production (a real story to tell in interviews)

After deploying, every message was coming from the **templates**, not Gemini. Here's how we found out why, step by step:
1. **Make the invisible visible.** We added `GET /v1/debug/llm`, which shows call counts, the last errors and rejected drafts, with no secrets.
2. It showed `429 GenerateRequestsPerDayPerProjectPerModel-FreeTier`. The **free daily quota for gemini-3.8-flash** was used up, so it wasn't a bug in our key name.
3. We switched to 3.6-flash and got timeouts. `GET /v1/debug/llm/probe` timed a tiny call: **36 s**, because the model "thinks" a lot by default. 3.5-flash-lite took **2.5 s** and 3.1-flash-lite **0.5 s**.
4. Decision: use **3.5-flash-lite** first and 3.1-flash-lite as backup. On 503 "high demand" errors, automatically try the next model.
5. Result: 28 of 30 test messages were LLM-written. The validator caught the LLM inventing "900 customers milestone" twice, and the template took over. **The guardrail paid off in production.**

Lesson: the free fallback design (templates) meant the bot was never down while we debugged.

---

## Interview cheat sheet: questions you may get

- **Why not let the LLM do everything?** Because LLMs invent facts and the judge rejects those. Splitting "facts in code" from "wording in the LLM" makes the bot both accurate and natural.
- **What if the LLM API fails?** The template fallback keeps it working, just less polished. Overloaded or out-of-quota models are skipped automatically (see Phase 9).
- **Why a "lite" model?** Latency beats raw quality here: the judge waits only 10–30 s, and our facts come from code anyway, so the LLM only needs to write well, not reason deeply.
- **How do you avoid spamming?** Suppression keys, one message per recipient per tick, and respecting stop or hostile replies.
- **How would you scale it?** Redis for the store, a queue for composing, per-category prompt tuning, and A/B testing on reply rates.
- **What would you improve with more time?** Learn from reply data which triggers actually get responses, and rank triggers by expected reply rate instead of fixed urgency. Per-kind prompt A/B tests using the `prompt_version` we already record.
- **Why rules for reply classification instead of the LLM?** Auto-reply and opt-out detection must be instant and 100% predictable, and regex is free. The LLM handles only open questions.
- **How do you handle new context mid-test?** Versioned store, so the next compose reads the latest version. The pre-compose cache key includes every context version, so stale drafts are never reused.
