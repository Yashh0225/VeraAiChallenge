# Vera Bot: magicpin AI Challenge

A FastAPI service that decides **when** to message a merchant (or their customer) and writes **one specific WhatsApp message with one clear call to action**. It implements the 5 endpoints from `docs/challenge-testing-brief.md` plus `compose()` in `bot.py`.

## Approach: code picks the facts, the LLM picks the words, a validator checks every number

1. **Context store** (`app/store.py`): latest version per `(scope, context_id)`. Same or older version → `409 stale_version`. Higher version replaces atomically.
2. **Decide** (`plan_tick` in `app/main.py`): drop triggers that are expired, already sent (suppression key), missing merchant/customer data, without customer consent, or for merchants who opted out. Rank by `urgency`, send at most one message per recipient per tick, cap at 20.
3. **Fact sheet** (`app/facts.py`): deterministic extraction of the salutation (`Dr. Meera`), the resolved digest item (`top_item_id` → title, source, trial_n), CTR/views/calls vs `peer_stats`, active offers, customer aggregate, review themes, signals, customer state, and a language hint (Hinglish for `hi` customers).
4. **Playbook per trigger kind** (`PLAYBOOK` in `app/composer.py`): 26 kinds, each with an angle (for example, research means citing the source and tying it to the cohort), a CTA type and a follow-up action.
5. **Write**: Gemini (temperature 0, JSON output) gets the playbook, the voice (tone, allowed vocab, taboos) and only the fact sheet.
6. **Validate**: reject any number not in the fact sheet, taboo words, URLs and repeats, then fall back to a **grounded template** for that kind. Templates also cover rate limits, timeouts and a missing key.
7. **Replies** (`app/replies.py`): rules route each message first. Auto-reply (regex or verbatim repeat) → one nudge, then `wait` 24h, then `end`. "Let's do it" → **action mode** with no more qualifying. Stop or hostile → `end` and suppress. Off-topic (GST) → polite decline and redirect. Questions → a grounded LLM answer.

## Model choice
**Gemini 3.5 Flash-Lite** (free tier), with **3.1 Flash-Lite** as an automatic backup. On Render I measured 3.5-flash-lite at about 2.5 s, while 3.6-flash took about 36 s for a tiny prompt (too slow for the 10–30 s judge budget) and 3.8-flash's free daily quota ran out. Overloaded (503), rate-limited (429) and missing (404) models are rested and the next one is tried. The rate limiter (`LLM_RPM`) and **pre-composing on trigger push** keep `/v1/tick` instant. `/v1/debug/llm` shows call counts, errors and drafts the validator rejected. In a live run of the 30 test pairs, 28 were LLM-written and 2 were caught inventing a number, so they fell back to templates.

## Tradeoffs
- **Grounding over creativity**: the validator sometimes throws away a good LLM message, but it never fabricates, which caps scores at 5 if broken.
- **Rules for reply routing**: instant and testable. The LLM only handles the long tail.
- **In-memory state**: simple, and fine for a 60-minute test window. Redis would be the production choice.
- **Clock guard**: expiry is only enforced when `now` fits the dataset timeline, so a wall-clock judge doesn't make the bot go silent.

## What extra context would help most
Real open appointment slots per merchant, the merchant's past reply rates by trigger kind (to rank triggers by expected engagement), and per-customer last-message history.

## Run and test
```bash
pip install -r requirements.txt
export LLM_PROVIDER=gemini LLM_API_KEY=<your key>     # or LLM_PROVIDER=none
uvicorn app.main:app --port 8080
python -m pytest -q                                     # 7 tests on the official seed data
python dataset/generate_dataset.py --seed-dir dataset --out expanded
python scripts/local_harness.py                         # mini judge harness
python scripts/make_submission.py                       # submission.jsonl for the 30 test pairs
```
Deploy with `render.yaml` (Render) or `Dockerfile`. Set `LLM_API_KEY` in the host's environment, never in Git.
