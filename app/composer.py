"""Phase 4: compose(category, merchant, trigger, customer?) -> one message.

Pipeline:
  1. facts.build_fact_sheet -> the only facts we are allowed to use (code)
  2. PLAYBOOK[kind]          -> the angle + CTA type for this trigger kind (code)
  3. LLM writes the wording  -> returns {"body", "rationale"}
  4. validate                -> reject invented numbers, taboo words, URLs
  5. template fallback       -> if the LLM is down, slow, rate-limited or wrong
"""
import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import facts, llm

PROMPT_VERSION = "composer_v2"

# --------------------------------------------------------------------------
# Playbook: one entry per trigger kind. "angle" tells the LLM what a great
# message for this kind does; "cta" is the call-to-action type; "next_step"
# is what we offer to do if the merchant says yes (used by the reply handler).
# --------------------------------------------------------------------------
PLAYBOOK: Dict[str, Dict[str, str]] = {
    "research_digest": {"angle": "Lead with the source + headline number, tie it to THIS merchant's patient/customer cohort, offer to pull the abstract and draft a shareable patient-ed message. End with the source citation.", "cta": "open_ended", "next_step": "pull the abstract and draft the patient-education WhatsApp"},
    "regulation_change": {"angle": "Compliance heads-up: what changed, the exact deadline, what passes/fails, and offer a short audit checklist. Calm, precise, no alarm.", "cta": "binary_yes_no", "next_step": "send a 3-point compliance checklist"},
    "cde_opportunity": {"angle": "Professional development: event title, date/time, credits, fee. Offer to register/block the calendar.", "cta": "binary_yes_no", "next_step": "share the registration details and block your calendar"},
    "supply_alert": {"angle": "Urgent but bounded: batches, manufacturer, risk level, and offer to draft the customer note + replacement workflow using their chronic-Rx count.", "cta": "binary_yes_no", "next_step": "draft the customer WhatsApp and the replacement-pickup steps"},
    "perf_dip": {"angle": "Loss aversion: the exact drop and window vs their baseline/peers, one likely cause from their data, one fix using their own offer.", "cta": "binary_yes_no", "next_step": "set up the fix (post + offer push) today"},
    "seasonal_perf_dip": {"angle": "Reassure: the dip is the expected seasonal pattern; reframe toward retention of existing members/customers; offer a retention action.", "cta": "binary_yes_no", "next_step": "draft a retention challenge for your existing members"},
    "perf_spike": {"angle": "Celebrate the exact spike + likely driver, then suggest doubling down while momentum lasts.", "cta": "binary_yes_no", "next_step": "repeat what drove the spike with a new post"},
    "renewal_due": {"angle": "Days remaining + plan + amount; remind of one concrete result from their numbers; make renewal one-tap.", "cta": "binary_yes_no", "next_step": "send the renewal link for one-tap renewal"},
    "festival_upcoming": {"angle": "Festival + date + days to go; suggest a festival push built on their existing service+price offer (or a catalog offer), with a ready draft.", "cta": "binary_yes_no", "next_step": "draft the festival offer post"},
    "competitor_opened": {"angle": "Curiosity + loss aversion: competitor name, distance and their offer vs the merchant's own offer; suggest one sharp response.", "cta": "binary_yes_no", "next_step": "draft a counter-post that highlights your strengths"},
    "review_theme_emerged": {"angle": "Theme, count in 30 days, real quote; offer a reply draft + one operational fix.", "cta": "binary_yes_no", "next_step": "draft polite replies to those reviews and a fix note"},
    "milestone_reached": {"angle": "Exact count now vs milestone; social-proof framing; offer a small push to cross it.", "cta": "binary_yes_no", "next_step": "send a review-request note to recent happy customers"},
    "dormant_with_vera": {"angle": "Reciprocity: one useful fact you noticed about their account since last chat; ask one easy question, no guilt.", "cta": "open_ended", "next_step": "share the quick account check-up"},
    "winback_eligible": {"angle": "Days since expiry + what they lost (perf dip, lapsed customers); one-step restart offer.", "cta": "binary_yes_no", "next_step": "reactivate your profile maintenance"},
    "curious_ask_due": {"angle": "Ask the merchant one easy question about this week; promise a concrete thing you'll make from the answer (post + reply template).", "cta": "open_ended", "next_step": "turn your answer into a Google post"},
    "active_planning_intent": {"angle": "The merchant already said yes. Do NOT qualify again: give a concrete starter draft built only from known facts, then one confirm step.", "cta": "binary_yes_no", "next_step": "finalise the draft and publish it"},
    "gbp_unverified": {"angle": "Unverified profile costs visibility; give the estimated uplift and the verification path; offer to start it.", "cta": "binary_yes_no", "next_step": "start the Google verification for you"},
    "ipl_match_today": {"angle": "Match, venue, time. Use category digest data to judge if a promo makes sense today (e.g. weekend vs weeknight); recommend the smarter move with their existing offer.", "cta": "binary_yes_no", "next_step": "draft the banner and story for today"},
    "category_seasonal": {"angle": "Season + the demand shifts (numbers); one shelf/stock action; offer a ready checklist or post.", "cta": "binary_yes_no", "next_step": "send the restock + shelf checklist"},
    # customer-facing
    "recall_due": {"angle": "Written as the clinic/business. Name, service due, last visit date, real slots (if given), real price offer. Easy slot choice.", "cta": "multi_choice_slot", "next_step": "confirm the slot"},
    "appointment_tomorrow": {"angle": "Friendly reminder of tomorrow's booking from the business; confirm or reschedule in one tap.", "cta": "binary_yes_no", "next_step": "confirm the appointment"},
    "chronic_refill_due": {"angle": "Medicines by name, run-out date, saved address delivery, applicable discount; one CONFIRM to dispatch.", "cta": "binary_yes_no", "next_step": "dispatch the refill"},
    "customer_lapsed_soft": {"angle": "Warm, no guilt; time since last visit; their past service; one easy offer to come back.", "cta": "binary_yes_no", "next_step": "hold a slot for you"},
    "customer_lapsed_hard": {"angle": "Warm, no shame; acknowledge the gap, connect to their past goal, offer a no-commitment way back.", "cta": "binary_yes_no", "next_step": "hold a free trial spot"},
    "trial_followup": {"angle": "Follow up the trial; offer the next session option(s) by label.", "cta": "binary_yes_no", "next_step": "book the next session"},
    "wedding_package_followup": {"angle": "Days to the wedding; the next prep step now; one booking commitment.", "cta": "binary_yes_no", "next_step": "block the first session"},
}
DEFAULT_PLAY = {"angle": "Explain clearly why you're writing now, anchor on one verifiable fact, offer one concrete thing you'll do.", "cta": "binary_yes_no", "next_step": "set this up for you"}


def play_for(kind: str) -> Dict[str, str]:
    return PLAYBOOK.get(kind, DEFAULT_PLAY)


SYSTEM_PROMPT = """You are Vera, magicpin's WhatsApp assistant for Indian local businesses (merchants).
You write ONE WhatsApp message. Scoring: specificity, category fit, merchant fit, trigger relevance ("why now"), engagement.

HARD RULES
1. Use ONLY facts in FACTS. Never invent numbers, prices, dates, names, slots, research, competitors or offers. If a fact is missing, leave it out.
2. Start with the salutation given, then immediately the trigger (why you're writing now). No preamble, no "I hope you're well", don't introduce yourself.
3. Use 1-3 concrete numbers/names from FACTS (metric vs peer, offer "Service @ price", date, source). Prefer service+price over % discounts.
4. Research/compliance claims must cite the source string from FACTS.
5. Match VOICE (tone, vocabulary). Never use any TABOO word. Peer/colleague tone, not promotional. No ALL CAPS hype.
6. Exactly ONE call to action, in the last sentence, easy to answer (e.g. "Reply YES and I'll ..."). Offer to do the work for them (drafting, setting up).
7. LANGUAGE: follow the LANGUAGE field.
8. No URLs. No hashtags. Max one emoji. 280-450 characters is the sweet spot.
10. Never promise times, slots, dates or deliverables that are not in FACTS (no "tomorrow morning" unless given). Write dates like "12 May", never "2026-05-12".
11. Do not add medical/clinical treatment recommendations that are not in FACTS. Category offers in category_offer_catalog are suggestions ("you could add ..."), not the merchant's live offers.
12. Every claim about the merchant must be traceable to FACTS; the rationale must name the facts used.
13. Use related_category_insights to add real judgment (e.g. if an insight says weekend matches cut dine-in covers, recommend delivery instead of a dine-in promo). Cite its source briefly.
9. If AUDIENCE is customer: you write AS the business (e.g. "Hi Priya, Dr. Meera's clinic here"), warm and respectful, no internal metrics, no peer stats, no medical claims; honour their preferences and language.
Return ONLY JSON: {"body": "...", "rationale": "1-2 sentences: which facts/levers you used and why now"}"""


# ------------------------------- templates -------------------------------
# Deterministic fallbacks. Still specific: they only use real data.

def _first_sentence(text: Optional[str]) -> str:
    if not text:
        return ""
    s = re.split(r"(?<!Dr\.)(?<!Mr\.)(?<!Ms\.)(?<=[.!?])\s", str(text).strip())[0]
    return s.rstrip(".")


def _offer(merchant, category) -> Optional[str]:
    offers = facts.active_offers(merchant)
    return offers[0] if offers else None


def _perf_hook(merchant, category, prefer: str = "any") -> Optional[str]:
    """One real performance fact. prefer='down' for dips, 'up' for spikes."""
    perf = merchant.get("performance") or {}
    peer = category.get("peer_stats") or {}
    d = perf.get("delta_7d") or {}
    ordered = sorted((k for k in ("calls_pct", "views_pct") if d.get(k) is not None and float(d[k]) != 0),
                     key=lambda k: float(d[k]) if prefer == "down" else -float(d[k]) if prefer == "up" else 0)
    if prefer in ("down", "up"):
        for k in ordered:
            if (float(d[k]) < 0) == (prefer == "down"):
                return f"{k.replace('_pct', '')} are {'up' if d[k] > 0 else 'down'} {facts.pct(d[k])} this week ({perf.get(k.replace('_pct', ''))} in {perf.get('window_days', 30)}d)"
    if perf.get("ctr") is not None and peer.get("avg_ctr") and perf["ctr"] < peer["avg_ctr"]:
        return f"your CTR is {facts.pct(perf['ctr'])} vs {facts.pct(peer['avg_ctr'])} peer median"
    for k, pk in (("calls", "avg_calls_30d"), ("views", "avg_views_30d")):
        if prefer == "down" and perf.get(k) is not None and peer.get(pk) and perf[k] < peer[pk]:
            return f"your {k} are {perf[k]} in {perf.get('window_days', 30)}d vs peer avg {peer[pk]}"
    if prefer == "up" and perf.get("ctr") is not None and peer.get("avg_ctr"):
        return f"your CTR is {facts.pct(perf['ctr'])} vs {facts.pct(peer['avg_ctr'])} peer median"
    for k in ordered:
        if True:
            return f"{k.replace('_pct', '')} are {'up' if d[k] > 0 else 'down'} {facts.pct(d[k])} this week ({perf.get(k.replace('_pct', ''))} in {perf.get('window_days', 30)}d)"
    if perf.get("views") is not None:
        return f"{perf['views']} profile views and {perf.get('calls', 0)} calls in the last {perf.get('window_days', 30)} days"
    return None


MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _date(iso: Any) -> str:
    """'2026-05-12' -> '12 May'."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(iso or ""))
    return f"{int(m.group(3))} {MONTHS[int(m.group(2)) - 1]}" if m else str(iso or "")


def _clock(iso: Any) -> str:
    m = re.search(r"T(\d{2}):(\d{2})", str(iso or ""))
    if not m:
        return ""
    h, mi = int(m.group(1)), m.group(2)
    return f"{h % 12 or 12}{':' + mi if mi != '00' else ''}{'pm' if h >= 12 else 'am'}"


def _customer_hinglish(sheet) -> bool:
    return "Hindi" in sheet.get("language", "") and sheet["audience"] == "customer"


def _customer_cta(slug: str, hi: bool) -> str:
    if slug == "pharmacies":
        return "Reply YES and we'll keep your usual order ready for pickup or delivery."
    if slug == "restaurants":
        return "Reply YES and we'll reserve a table for you this week."
    return "Reply YES and we'll hold a slot for you — no commitment." if not hi else "Reply YES, aapke liye slot hold kar denge — no commitment."


def template_message(sheet: Dict[str, Any], category: Dict[str, Any], merchant: Dict[str, Any],
                     trigger: Dict[str, Any], customer: Optional[Dict[str, Any]]) -> str:
    kind = trigger.get("kind", "")
    p = trigger.get("payload") or {}
    if p.get("placeholder"):
        p = {}
    sal = sheet["salutation"]
    biz = sheet.get("business_name") or "us"
    offer = _offer(merchant, category)
    hook = _perf_hook(merchant, category, "down" if kind in ("perf_dip", "dormant_with_vera", "winback_eligible", "renewal_due") else "up" if kind in ("perf_spike", "milestone_reached") else "any")
    slug = category.get("slug", "")
    where = (merchant.get("identity") or {}).get("locality")
    digest = facts.digest_for_trigger(trigger, category)
    agg = merchant.get("customer_aggregate") or {}
    nxt = play_for(kind)["next_step"]

    # ---------------- customer-facing ----------------
    if customer:
        name = sheet.get("customer_first_name") or "there"
        rel = customer.get("relationship") or {}
        hi = _customer_hinglish(sheet)
        owner = (merchant.get("identity") or {}).get("owner_first_name")
        intro = f"Hi {name}, {biz} here."
        if kind == "recall_due":
            slots = [s.get("label") for s in p.get("available_slots") or [] if s.get("label")]
            svc = facts.humanize(p.get("service_due", "check-up"))
            msg = f"{intro} Your {svc} is due" + (f" (last visit {_date(rel.get('last_visit'))})" if rel.get("last_visit") else "") + "."
            if offer:
                msg += f" {offer} is on for you."
            if len(slots) >= 2:
                msg += (" Aapke liye 2 slots ready hain: " if hi else " Two slots are open: ") + f"{slots[0]} {'ya' if hi else 'or'} {slots[1]}. Reply 1 or 2, or tell us a time that suits you."
            else:
                msg += " Reply YES and we'll book your preferred slot."
            return msg
        if kind == "chronic_refill_due" and slug == "pharmacies":
            meds = ", ".join(p.get("molecule_list") or []) or "regular medicines"
            date = _date(p.get("stock_runs_out_iso"))
            msg = f"Namaste, {biz} here. {name}'s {meds} " + (f"run out on {date}. " if date else "are due for refill. ")
            if p.get("delivery_address_saved"):
                msg += "We can deliver to the saved address. "
            if offer:
                msg += f"{offer} applies. "
            return msg + "Reply CONFIRM to dispatch the same medicines."
        if kind == "trial_followup":
            opts = [s.get("label") for s in p.get("next_session_options") or [] if s.get("label")]
            msg = f"{intro} Hope you enjoyed the trial" + (f" on {_date(p.get('trial_date'))}" if p.get("trial_date") else "") + "!"
            return msg + (f" Next session: {opts[0]}. Reply YES to book it." if opts else " Reply YES and we'll book your next session.")
        if kind == "wedding_package_followup":
            msg = f"Hi {name}, {biz} here." + (f" {p['days_to_wedding']} days to your wedding" if p.get("days_to_wedding") else "")
            if p.get("next_step_window_open"):
                msg += f" — the right time to start the {facts.humanize(p['next_step_window_open'])}"
            return msg + ". Reply YES and we'll block your first session."
        if kind in ("customer_lapsed_hard", "customer_lapsed_soft"):
            msg = f"Hi {name}" + (f", {owner} from {biz} here." if owner else f", {biz} here.")
            if p.get("days_since_last_visit"):
                msg += f" It's been {p['days_since_last_visit']} days — happens to everyone, no judgment."
            elif rel.get("last_visit"):
                msg += f" We last saw you on {_date(rel['last_visit'])} — it's been a while."
            if p.get("previous_focus"):
                msg += f" We'd love to help you get back to your {facts.humanize(p['previous_focus'])} goal."
            if offer:
                msg += f" {offer} is open for you."
            return msg + " " + _customer_cta(slug, hi)
        if kind == "appointment_tomorrow":
            return f"{intro} Quick reminder of your appointment tomorrow" + (f" ({rel['services_received'][-1].replace('_', ' ')})" if rel.get("services_received") else "") + ". Reply YES to confirm, or tell us a better time."
        msg = f"{intro}" + (f" Your last visit was on {_date(rel['last_visit'])}, so you're due for the next one." if rel.get("last_visit") else "")
        if offer:
            msg += f" {offer} is available this week."
        return msg + " " + _customer_cta(slug, hi)

    # ---------------- merchant-facing ----------------
    if digest and kind in ("research_digest", "regulation_change", "cde_opportunity", "supply_alert"):
        src = digest.get("source", "")
        if kind == "research_digest":
            msg = f"{sal}, {src} just landed. {digest['title']}"
            if digest.get("trial_n"):
                msg += f" ({digest['trial_n']:,}-patient trial)"
            msg += f". {_first_sentence(digest.get('summary'))}."
            seg = facts.humanize(digest.get("patient_segment", ""))
            if agg.get("high_risk_adult_count") and "high risk" in seg:
                msg += f" Relevant for your {agg['high_risk_adult_count']} high-risk adult patients."
            return msg + " Want me to pull the abstract + draft a patient-ed WhatsApp you can share? — " + src
        if kind == "regulation_change":
            msg = f"{sal}, compliance heads-up: {digest['title']}. {_first_sentence(digest.get('summary'))}."
            if p.get("deadline_iso"):
                msg += f" Deadline: {_date(p['deadline_iso'])}."
            return msg + f" ({src}) Want me to send a 3-point audit checklist so you're covered?"
        if kind == "cde_opportunity":
            msg = f"{sal}, {digest['title']}"
            if digest.get("date"):
                msg += f" on {_date(digest['date'])}" + (f", {_clock(digest['date'])}" if _clock(digest["date"]) else "")
            if digest.get("credits"):
                msg += f", {digest['credits']} CDE credits"
            msg += ". "
            msg += (digest.get("actionable", "").rstrip(".") + ". " if digest.get("actionable") else "") + "Want me to share the registration details?"
            return msg
        if kind == "supply_alert":
            batches = ", ".join(p.get("affected_batches") or [])
            msg = f"{sal}, urgent: recall on {p.get('molecule', 'a molecule')} batches {batches}" + (f" by {p['manufacturer']}" if p.get("manufacturer") else "") + f" ({src}). {_first_sentence(digest.get('summary'))}."
            if agg.get("chronic_rx_count"):
                msg += f" You have {agg['chronic_rx_count']} chronic-Rx customers on file."
            return msg + " Want me to draft their WhatsApp note + the replacement workflow?"

    if kind in ("perf_dip", "seasonal_perf_dip", "perf_spike"):
        metric = p.get("metric")
        if metric and p.get("delta_pct") is not None:
            direction = "up" if float(p["delta_pct"]) > 0 else "down"
            msg = f"{sal}, your {metric} are {direction} {facts.pct(p['delta_pct'])} in the last {p.get('window', '7d')}"
            if p.get("vs_baseline"):
                msg += f" (baseline {p['vs_baseline']})"
            msg += "."
        else:
            msg = f"{sal}, quick performance check: {hook}." if hook else f"{sal}, quick performance check on your profile."
        if kind == "seasonal_perf_dip" and p.get("is_expected_seasonal"):
            msg += f" This is the normal {facts.humanize(p.get('season_note', 'seasonal'))} lull, so focus on retention, not ads."
            members = agg.get("total_active_members")
            if members:
                msg += f" Keep your {members} members engaged."
        elif kind == "perf_spike" and p.get("likely_driver"):
            msg += f" Likely driver: your {facts.humanize(p['likely_driver'])}."
        if offer and kind == "perf_dip":
            msg += f" Your {offer} can help win it back."
        elif kind == "perf_dip" and not offer and "no active offers" in " ".join(sheet["signals"]) and sheet["category_offer_catalog"]:
            msg += f" You have no active offer right now; {sheet['category_offer_catalog'][0]} is the go-to in your category."
        return msg + f" Want me to {nxt}? Reply YES."

    if kind == "renewal_due":
        msg = f"{sal}, your {p.get('plan', 'magicpin')} plan has {p.get('days_remaining', '')} days left".replace("  ", " ")
        if p.get("renewal_amount"):
            msg += f" (renewal {facts.money(p['renewal_amount'])})"
        msg += "."
        if hook:
            msg += f" Right now {hook}, and profile upkeep stops if it lapses."
        return msg + " Reply YES and I'll send the one-tap renewal."

    if kind == "festival_upcoming":
        fest = p.get("festival", "the festival season")
        msg = f"{sal}, {fest}" + (f" is on {_date(p['date'])}" if p.get("date") else " is coming up") + (f" ({p['days_until']} days away)" if p.get("days_until") else "") + "."
        pick = offer or (facts.voice_of(category) and (sheet["category_offer_catalog"] or [None])[0])
        if pick:
            msg += f" A festive push around {pick} usually works best before the rush."
        return msg + " Want me to draft the festival post + WhatsApp offer? Reply YES."

    if kind == "competitor_opened" and p.get("competitor_name"):
        msg = f"{sal}, heads-up: {p['competitor_name']} opened {p.get('distance_km', '')} km away" + (f" on {_date(p['opened_date'])}" if p.get("opened_date") else "")
        if p.get("their_offer"):
            msg += f", pushing {p['their_offer']}"
        msg += "."
        if offer:
            msg += f" Your {offer} plus your reviews are the edge."
        return msg + " Want me to draft a post that highlights what sets you apart? Reply YES."

    if kind == "review_theme_emerged" and p.get("theme"):
        msg = f"{sal}, {p.get('occurrences_30d', 'several')} reviews in 30 days mention {facts.humanize(p['theme'])}"
        if p.get("common_quote"):
            msg += f' — e.g. "{p["common_quote"]}"'
        return msg + ". Want me to draft polite replies + a short fix note for your team? Reply YES."

    if kind == "milestone_reached" and p.get("value_now"):
        msg = f"{sal}, you're at {p['value_now']} {'reviews' if 'review' in str(p.get('metric', 'review')) else facts.humanize(p.get('metric'))} — just {int(p.get('milestone_value', 0)) - int(p['value_now'])} away from {p.get('milestone_value')}."
        return msg + " Want me to send a review request to your recent happy customers to cross it this week?"

    if kind in ("dormant_with_vera", "winback_eligible"):
        days = p.get("days_since_last_merchant_message") or p.get("days_since_expiry")
        msg = f"{sal}, it's been {days} days since we last spoke." if days else f"{sal}, quick check-in."
        if p.get("lapsed_customers_added_since_expiry"):
            msg += f" Since then {p['lapsed_customers_added_since_expiry']} customers have lapsed"
            msg += f" and leads are down {facts.pct(p['perf_dip_pct'])}." if p.get("perf_dip_pct") else "."
        elif hook:
            msg += f" I noticed {hook}."
        return msg + f" Want me to {nxt}? Reply YES."

    if kind == "curious_ask_due":
        name = sheet.get("owner_first_name") or sal
        return f"Hi {name}! Quick one — which service has been most asked-for at {biz} this week? I'll turn your answer into a Google post + a ready reply for price questions. Takes 5 min."

    if kind == "active_planning_intent":
        topic = facts.humanize(p.get("intent_topic", "your plan"))
        last = p.get("merchant_last_message")
        msg = f"{sal}, picking up on your {topic} idea" + (f' ("{last}")' if last else "") + "."
        vera_last = next((t.get("body") for t in reversed(merchant.get("conversation_history") or []) if t.get("from") == "vera"), None)
        if vera_last and kind and slug == "gyms":
            msg += f" Draft as discussed: {vera_last.split('Suggest', 1)[-1].split('. Want')[0].strip()}."
        elif offer:
            msg += f" I've started the draft around your {offer}, with office-friendly ordering."
        return msg + " Reply YES and I'll send the full draft here to edit — nothing goes live without your OK."

    if kind == "gbp_unverified":
        msg = f"{sal}, your Google profile is still unverified"
        if p.get("estimated_uplift_pct"):
            msg += f" — verified profiles typically see about {facts.pct(p['estimated_uplift_pct'])} more visibility"
        msg += "."
        if p.get("verification_path"):
            msg += f" Verification is via {facts.humanize(p['verification_path']).replace(' or ', ' or ')}."
        return msg + " Want me to start it for you? Reply YES."

    if kind == "ipl_match_today" and p.get("match"):
        msg = f"{sal}, {p['match']} at {p.get('venue', 'the stadium')} tonight" + (f", {_clock(p.get('match_time_iso'))}" if p.get("match_time_iso") else "") + "."
        ipl = next((d for d in category.get("digest") or [] if "ipl" in d.get("id", "").lower()), None)
        if ipl and p.get("is_weeknight") is False:
            msg += f" Note: {_first_sentence(ipl.get('summary'))} ({ipl.get('source')})."
            if offer:
                msg += f" Push your {offer} as a delivery special instead of a dine-in promo."
        elif offer:
            msg += f" Good night to push {offer}."
        return msg + " Want me to draft the banner + story now? Reply YES."

    if kind == "category_seasonal" and p.get("trends"):
        trends = ", ".join(facts.humanize(t).replace(" demand ", " ") for t in p["trends"][:3])
        return f"{sal}, {facts.humanize(p.get('season', 'season'))} demand shift is here: {trends}. Want me to send a restock + shelf-placement checklist? Reply YES."

    # generic, still grounded (used for placeholder triggers with no payload)
    label = {"competitor_opened": f"new competition around {where or 'you'}",
             "milestone_reached": "your profile milestones",
             "festival_upcoming": "the upcoming festival season"}.get(kind, facts.humanize(kind))
    msg = f"{sal}, quick one on {label}."
    if hook:
        msg += f" Right now {hook}."
    if offer:
        msg += f" Your {offer} is live."
    return msg + f" Want me to {nxt}? Reply YES."


# ------------------------------- validation -------------------------------

URL_RE = re.compile(r"(https?://|www\.)\S+", re.I)


def validate(body: str, sheet: Dict[str, Any], previous_bodies: List[str]) -> Optional[str]:
    """Return why a message breaks a rule, or None if it's fine."""
    if not body or len(body) > 700:
        return "empty or too long"
    if URL_RE.search(body):
        return "contains a URL"
    low = body.lower()
    for t in sheet["voice"]["taboos"]:
        core = t.split("(")[0].strip().lower()
        if core and core in low:
            return f"taboo word '{core}'"
    allowed = facts.allowed_numbers(sheet)
    for n in facts.numbers_in(body):
        if n not in allowed and n > 10:
            return f"number {n:g} not in facts"
    if body.strip() in (b.strip() for b in previous_bodies):
        return "repeats an earlier message"
    return None


def _split_for_template(body: str) -> List[str]:
    """WhatsApp template params: {{2}} = the hook/facts, {{3}} = the final call to action."""
    parts = re.split(r"(?<!Dr\.)(?<!Mr\.)(?<=[.!?])\s", body.strip())
    return [" ".join(parts[:-1])[:400] or body[:400], parts[-1][:200]]


def suppression_key(trigger: Dict[str, Any], merchant_id: str) -> str:
    return trigger.get("suppression_key") or f"{trigger.get('kind', 'update')}:{merchant_id}:{trigger.get('id', '')}"


def compose(category: Dict[str, Any], merchant: Dict[str, Any], trigger: Dict[str, Any],
            customer: Optional[Dict[str, Any]] = None, *, use_llm: bool = True,
            llm_timeout: Optional[float] = None, previous_bodies: Optional[List[str]] = None) -> Dict[str, Any]:
    """The function the challenge asks for. Returns body, cta, send_as, suppression_key, rationale."""
    category, merchant, trigger = category or {}, merchant or {}, trigger or {}
    previous_bodies = previous_bodies or []
    sheet = facts.build_fact_sheet(category, merchant, trigger, customer)
    play = play_for(sheet["trigger_kind"])
    user_prompt = (
        f"TRIGGER KIND: {sheet['trigger_kind']}\nANGLE: {play['angle']}\n"
        f"AUDIENCE: {sheet['audience']}\nSALUTATION: {sheet.get('customer_first_name') or sheet['salutation']}\n"
        f"LANGUAGE: {sheet['language']}\nVOICE: {json.dumps(sheet['voice'], ensure_ascii=False)}\n"
        f"TABOO: {sheet['voice']['taboos']}\n"
        f"FACTS:\n{json.dumps(sheet, ensure_ascii=False, separators=(',', ':'))}"
    )
    body, rationale, source = None, None, "template"
    if use_llm:
        out = llm.complete_json(SYSTEM_PROMPT, user_prompt, timeout=llm_timeout)
        if isinstance(out, dict) and out.get("body"):
            cand = str(out["body"]).strip()
            err = validate(cand, sheet, previous_bodies)
            if err:
                print(f"[compose] rejected LLM output ({err}); using template")
                llm.STATS.setdefault("rejected", [])
                llm.STATS["rejected"] = (llm.STATS["rejected"] + [f"{err} | {cand[:160]}"])[-10:]
            else:
                body, rationale, source = cand, str(out.get("rationale", "")).strip(), "llm"
    if not body:
        body = template_message(sheet, category, merchant, trigger, customer)
        rationale = (f"{sheet['trigger_kind']} trigger (urgency {sheet.get('trigger_urgency')}) → "
                     f"{play['angle'].split('.')[0].lower()}; grounded only in pushed context.")
    cta = play["cta"]
    if cta == "multi_choice_slot" and not (trigger.get("payload") or {}).get("available_slots"):
        cta = "binary_yes_no"
    return {
        "body": body,
        "cta": cta,
        "send_as": "merchant_on_behalf" if customer else "vera",
        "suppression_key": suppression_key(trigger, merchant.get("merchant_id", "")),
        "rationale": rationale,
        "template_name": f"{'merchant' if customer else 'vera'}_{sheet['trigger_kind']}_v1",
        "template_params": [sheet.get("customer_first_name") or sheet["salutation"],
                            *_split_for_template(body)],
        "next_step": play["next_step"],
        "source": source,
        "prompt_version": PROMPT_VERSION,
    }
