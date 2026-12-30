"""
Ask page: questions about the battery, the weather and appliances.

The AI understands the question and explains the answer. Every number is worked
out on this laptop by forecast.py (what will happen) and records.py (what
happened); the AI asks for it through a tool. It gets no
way to change anything, the grid switch included, and is never told the location.
"""

import json
import logging
import re
import threading
import time

import requests

from .config import AI_API_KEY, AI_BASE_URL, AI_MODEL, INVERTER_MAX_W
from .forecast import FULL_SOC, HORIZON_S, SPARE_SOC

log = logging.getLogger(__name__)

MAX_TURNS = 8
MAX_CHARS = 500
MAX_ROUNDS = 3
MAX_WAIT_S = 12.0           # free plans limit words per minute; wait this long at most
_RATE_MAX, _RATE_WINDOW_S = 20, 300.0

_busy = threading.Lock()
_asked = []


class AskError(Exception):
    """Safe to show to the person asking."""


def enabled():
    return bool(AI_API_KEY)


TOOL = {"type": "function", "function": {
    "name": "battery_forecast",
    "description": "Works out what the battery does when appliances run on top of the "
                   "house's usual use, including expected solar. Use it for every "
                   "question about how long, whether it lasts, whether something can run, or "
                   "when the battery is full while an appliance runs.",
    "parameters": {"type": "object", "required": ["appliances"], "properties": {
        "appliances": {"type": "array", "maxItems": 6, "items": {
            "type": "object", "required": ["name", "watts"], "properties": {
                "name": {"type": "string"},
                "watts": {"type": "number", "description": "average watts while running, for all units together"},
                "start": {"type": ["string", "null"], "description": "HH:MM, 24-hour; null = now"},
                "hours": {"type": ["number", "null"], "description": "how long it runs; null = keeps running"},
            }}}}},
}}


HISTORY_TOOL = {"type": "function", "function": {
    "name": "look_up_history",
    "description": "Looks up what was recorded: solar, house use, battery and grid for any past "
                   "period, with totals, average day, best and worst days and peaks. Use it for "
                   "every question about the past that RECORDED HISTORY doesn't already answer. "
                   "Call it once per period to compare two periods.",
    "parameters": {"type": "object", "required": ["from", "to"], "properties": {
        "from": {"type": "string", "description": "first day, YYYY-MM-DD"},
        "to": {"type": "string", "description": "last day, YYYY-MM-DD, included"},
        "group_by": {"type": ["string", "null"], "enum": ["total", "day", "week", "month", "hour", None],
                     "description": "also list each day, week or month, or the average for each hour of the day"},
        "from_hour": {"type": ["integer", "null"], "description": "only count from this hour, 0-23, e.g. 18 for nights"},
        "to_hour": {"type": ["integer", "null"], "description": "up to this hour, 1-24, e.g. 6 for nights"},
    }},
}}


def clock(ts, now):
    """'6:40 PM', with the day when it is not today."""
    lt, ref = time.localtime(ts), time.localtime(now)
    text = time.strftime("%I:%M %p", lt).lstrip("0")
    if lt.tm_yday == ref.tm_yday:
        return text
    tomorrow = time.localtime(time.mktime(
        (ref.tm_year, ref.tm_mon, ref.tm_mday + 1, 12, 0, 0, 0, 0, -1)))
    return text + (" tomorrow" if lt.tm_yday == tomorrow.tm_yday else time.strftime(" on %A", lt))


def duration(hours):
    minutes = max(0, int(round(hours * 60)))
    h, m = divmod(minutes, 60)
    return f"{h}h {m}m" if h else f"{m} min"


def _start_ts(value, now):
    if not value:
        return now
    try:
        hh, mm = (int(x) for x in str(value).split(":")[:2])
    except ValueError:
        raise ValueError("start must look like 18:30") from None
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("start must look like 18:30")
    lt = time.localtime(now)
    ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0, 0, 0, -1))
    if ts < now - 1800:
        ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, hh, mm, 0, 0, 0, -1))
    return max(ts, now)


def charging(outlook, run):
    """{"today": "full at about 1:20 PM, 1h 30m from now", "tomorrow": ...}"""
    now, out = outlook.now, {}
    for day, soc, ts in outlook.charge_peaks(run):
        if soc >= FULL_SOC:
            out[day] = ("already full now" if ts <= now else
                        f"full at {clock(ts, now)}, {duration((ts - now) / 3600)} from now")
        elif ts <= now:
            out[day] = f"NOT full; no more charging expected, highest is {soc:.0f}% now"
        else:
            out[day] = f"NOT full; highest is {soc:.0f}% at {clock(ts, now)}"
    return out


def battery_forecast(outlook, appliances):
    """(facts for the AI, the same facts for the page)."""
    if not isinstance(appliances, list) or len(appliances) > 6:
        raise ValueError("appliances must be a list of at most 6")
    now, extras, names = outlook.now, [], []
    for a in appliances:
        watts = float(a["watts"])
        if not 0 < watts <= 20000:
            raise ValueError("watts must be between 1 and 20000")
        start = _start_ts(a.get("start"), now)
        hours = a.get("hours")
        end = now + HORIZON_S if hours is None else start + min(48.0, max(0.1, float(hours))) * 3600
        extras.append((watts, start, end))
        names.append(f"{str(a.get('name') or 'Appliance')[:40]} ({watts:.0f} W)")
    run, base = outlook.simulate(extras), outlook.simulate()
    when = lambda r: (f"runs down to {outlook.floor:.0f}% at {clock(r['empty_at'], now)}, "
                      f"{duration((r['empty_at'] - now) / 3600)} from now" if r["empty_at"]
                      else "does not run down in the next 48 hours")
    facts = {
        "appliances": names,
        "battery_with_them": when(run),
        "battery_without_them": when(base),
        "lowest_battery": f"{run['lowest']:.0f}% at {clock(run['lowest_at'], now)}",
        "when_full_with_them": charging(outlook, run),
        "highest_total_load_w": round(run["peak_w"]),
        "inverter_limit_w": INVERTER_MAX_W,
        "overloads_inverter": run["peak_w"] > INVERTER_MAX_W,
        "solar_estimate_from": "weather forecast" if outlook.uses_weather else "recent days, no forecast available",
    }
    shown = [("With " + ", ".join(names) if names else "Usual use",
              "Lasts over 48h" if not run["empty_at"] else
              f"{duration((run['empty_at'] - now) / 3600)}, until {clock(run['empty_at'], now)}"),
             ("Lowest battery", facts["lowest_battery"])]
    for day, soc, ts in outlook.charge_peaks(run)[:1]:
        if ts > now:
            shown.append(("Full today" if soc >= FULL_SOC else "Highest today",
                          clock(ts, now) if soc >= FULL_SOC else f"{soc:.0f}% at {clock(ts, now)}"))
    running_now = sum(w for w, a, _b in extras if a <= now)
    alone = outlook.battery_only_hours(running_now)
    if alone is not None:
        facts["battery_alone_no_sun_at_current_use"] = duration(alone)
        shown.append(("If there were no sun", duration(alone)))
    ends = [b for _w, _a, b in extras if b < now + HORIZON_S]
    if ends:
        short = (max(ends) - run["empty_at"]) / 3600 if run["empty_at"] else 0
        facts["verdict"] = (f"NO, the battery runs down {duration(short)} before they are done" if short > 0
                            else "YES, the battery lasts until they are done")
        shown.insert(1, ("Lasts until done", f"No, {duration(short)} short" if short > 0 else "Yes"))
        facts["battery_when_they_stop"] = f"{run['soc_at'](max(ends)):.0f}% at {clock(max(ends), now)}"
    if facts["overloads_inverter"]:
        shown.append(("Warning", f"{run['peak_w'] / 1000:.1f} kW is over the {INVERTER_MAX_W / 1000:g} kW limit"))
    return facts, [{"label": k, "value": v} for k, v in shown]


def instructions(outlook, live, history):
    now = outlook.now
    base = outlook.simulate()
    hours = []
    for h in outlook.hours[:34]:        # enough for tomorrow's sun; short on purpose
        if time.localtime(h["t"]).tm_hour % (2 if h["solar"] >= 20 else 6):
            continue
        sky = "".join(f", {label} {h[key]:.0f}{unit}" for key, label, unit in
                      (("cloud", "cloud", "%"), ("rain", "rain chance", "%"), ("temp", "", "C"))
                      if h[key] is not None)
        hours.append(f"- {clock(h['t'], now)}: solar {h['solar']:.0f} W, HOUSE {h['load']:.0f} W, "
                     f"battery {base['soc_at'](max(h['t'], now)):.0f}%{sky}")
    spare = [f"- {w['name']} ({clock(w['start'], now)} to {clock(w['end'], now)}): "
             + (f"up to {w['spare_w']} W extra the whole time" if w["spare_w"] >= 100
                else "nothing to spare")
             for w in outlook.windows()]
    return f"""You are the helper inside Solis Monitor, a home solar dashboard in the Philippines. You help the person decide what they can run and tell them how long the battery lasts.

It is {time.strftime('%A %d %B %Y', time.localtime(now))}, {clock(now, now)}.

RULES
- Never do your own battery math. Call battery_forecast for how long, whether it lasts, or whether something can run. Copy its times and percentages exactly, and add no other claim about the battery level.
- For when the battery is full, or its level at some time, with usual use: answer from WHEN FULL and EXPECTED HOURS, without battery_forecast. If it is NOT full that day, say so with the highest level, then give the next day's line. Full times are usually right within half an hour, later if clouds come; say that briefly. With an appliance running, use when_full_with_them and include the highest level if it is NOT full.
- For the past (yesterday, last week, a month, records, averages, comparing periods): answer from RECORDED HISTORY, or call look_up_history. Copy its numbers. The only math you may do is the difference between two of them, or kWh times a price they gave you. Mention its notes when they matter. Compare an unfinished month or week by its average day, not its total. For "week" use the dates given there.
- Only the whole house is recorded, not single appliances. Say so when asked what one appliance used.
- Use the history to put an answer in context when it helps, for example more or less sun than an average day.
- When they don't give watts, use TYPICAL WATTS and say the number you assumed. For an aircon of unknown type, use the ordinary (non-inverter) number and say an inverter type lasts longer.
- Only when asked what to run or when: use SPARE POWER and name two or three things a person chooses to run (aircon, laundry, ironing, water pump, cooking) that fit under it, with the best time. Never suggest the refrigerator, lights, wifi or other things that are always on; HOUSE already includes them. If something needs more watts than the spare amount but only runs briefly, check it with battery_forecast first. The amounts are for everything together and each line assumes the others aren't used. Mention the weather in a few words.
- Start with the verdict when there is one, and never contradict it.
- If battery_with_them runs down before they are done, or during the night, say so plainly and suggest a shorter time or a smaller load.
- If overloads_inverter is true, say clearly not to run them together.
- "Runs down" means reaching {outlook.floor:.0f}%. {live['switch']}
- These are estimates. Say "about".
- You cannot switch anything on or off. Say so if asked.
- If the answer isn't in the information here, say you don't know.
- Only talk about this home's power, weather and appliances.
- Answer first, in at most four short sentences or a short list. Plain text: no markdown, no ** or tables. 

RIGHT NOW
- Battery {outlook.soc:.0f}% of {outlook.capacity:.1f} kWh, {live['battery']}
- Solar {live['solar']} W, house {live['load']} W, grid {live['grid']}
- The inverter can supply {INVERTER_MAX_W} W in total

WHEN FULL (with usual use and the expected sun)
{chr(10).join(f"- {day}: {text}" for day, text in charging(outlook, base).items())}

SPARE POWER (for suggestions only; already leaves {SPARE_SOC}% in the battery the next morning)
{chr(10).join(spare) or '- none'}

EXPECTED HOURS ({'from the weather forecast' if outlook.uses_weather else 'average of recent days; no weather forecast right now'})
{chr(10).join(hours)}

RECORDED HISTORY
{chr(10).join(history)}

TYPICAL WATTS (average while running)
- aircon 0.5 HP 450, inverter type 250; 1 HP 800, inverter type 450; 1.5 HP 1200, inverter type 700; 2 HP 1600, inverter type 950
- electric fan 60, refrigerator 100, TV 100, laptop 60, desktop computer 250, lights 10 each, wifi 10
- washing machine 400, clothes dryer 2500, flat iron 1000, water pump 750, water heater shower 3500
- rice cooker 700, electric kettle 1500, microwave 1200, air fryer 1500, oven 2000, induction cooker 1800, vacuum 1000"""


_TAGALOG = set("ba ang ng yung ko mga kaya pwede puwede paano gaano kailan ilang mamaya ngayon bukas "
               "po opo sa na naman kung kapag pag ano anong alin mo ako natin namin hanggang mula "
               "gabi umaga tatagal gamitin buksan patayin lang din rin".split())


def language(text):
    """Telling the AI which language to use works better than letting it guess."""
    words = re.findall(r"[a-z]+", text.lower())
    return "Tagalog (Taglish is fine)" if sum(w in _TAGALOG for w in words) >= 2 \
        else "English"


def clean_turns(messages):
    """The last few turns, checked. The person's question must come last."""
    if not isinstance(messages, list) or not messages:
        raise AskError("Type a question first.")
    turns = []
    for m in messages[-MAX_TURNS:]:
        role = m.get("role") if isinstance(m, dict) else None
        text = m.get("content") if isinstance(m, dict) else None
        if role not in ("user", "assistant") or not isinstance(text, str) or not text.strip():
            raise AskError("That question couldn't be read.")
        if role == "user" and len(text) > MAX_CHARS:
            raise AskError(f"Keep the question under {MAX_CHARS} characters.")
        turns.append({"role": role, "content": text.strip()[:1500]})
    if turns[-1]["role"] != "user":
        raise AskError("Type a question first.")
    return turns


def _retry_after(res):
    try:
        return float(res.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        return None


def plain(text):
    """The page shows plain text, so drop the markdown some models add anyway."""
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"^#+ *", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*[-*] +", "\u2022 ", text, flags=re.M)
    text = re.sub(r"[\u2009\u202f\u00a0]", " ", text).replace("\u2011", "-")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+$", "", text, flags=re.M)).strip()


def _chat(messages, tools, retry=True):
    body = {"model": AI_MODEL, "messages": messages, "temperature": 0.2, "max_tokens": 700}
    if tools:
        body.update(tools=[TOOL, HISTORY_TOOL], tool_choice="auto")
    if "gpt-oss" in AI_MODEL:
        body["reasoning_effort"] = "low"
    try:
        res = requests.post(AI_BASE_URL + "/chat/completions", json=body, timeout=30,
                            headers={"Authorization": "Bearer " + AI_API_KEY},
                            allow_redirects=False)
    except requests.RequestException as exc:
        log.warning("AI request failed: %s", type(exc).__name__)
        raise AskError("The AI didn't answer. Check the internet connection and try again.") from None
    if res.status_code == 429:
        wait = _retry_after(res)
        if retry and wait is not None and wait <= MAX_WAIT_S:
            time.sleep(wait + 0.5)
            return _chat(messages, tools, retry=False)
        if wait is not None and wait > 120:
            raise AskError(f"Today's free AI limit is used up. Try again in about {duration(wait / 3600)}.")
        raise AskError("The free AI limit is used up for now. Try again in a minute.")
    if res.status_code != 200:
        log.warning("AI service replied %s", res.status_code)
        raise AskError("The AI key was refused. Check AI_API_KEY in .env." if res.status_code in (401, 403)
                       else "The AI service had a problem. Try again in a moment.")
    try:
        return res.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise AskError("The AI sent an unreadable answer. Try again.") from None


def _allow():
    now = time.time()
    _asked[:] = [t for t in _asked if now - t < _RATE_WINDOW_S]
    if len(_asked) >= _RATE_MAX:
        return False
    _asked.append(now)
    return True


def ask(messages, outlook, live, records):
    """{"answer": text, "facts": [{"label", "value"}]}"""
    turns = clean_turns(messages)
    if not _busy.acquire(timeout=20):
        raise AskError("Still answering another question. Try again in a moment.")
    try:
        if not _allow():
            raise AskError("That's a lot of questions. Wait a few minutes and try again.")
        reply_in = language(turns[-1]["content"])
        chat = [{"role": "system", "content": instructions(outlook, live, records.summary())
                 + f"\n\nAnswer in {reply_in}."}, *turns]
        forecast_facts, history_facts = [], []
        for round_no in range(MAX_ROUNDS):
            reply = _chat(chat, tools=round_no < MAX_ROUNDS - 1)
            calls = reply.get("tool_calls") or []
            if not calls or round_no == MAX_ROUNDS - 1:
                text = plain(reply.get("content") or "")
                if not text:
                    raise AskError("The AI sent an empty answer. Try asking again.")
                return {"answer": text, "facts": forecast_facts + history_facts[:10]}
            chat.append({"role": "assistant", "content": reply.get("content") or "", "tool_calls": calls})
            for call in calls[:4]:
                try:
                    args = json.loads(call["function"]["arguments"])
                    if call["function"]["name"] == "look_up_history":
                        result, facts = records.look_up(args)
                        history_facts += facts
                    else:
                        result, forecast_facts = battery_forecast(outlook, args["appliances"])
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    result = {"error": f"bad request: {exc}"}
                chat.append({"role": "tool", "tool_call_id": call.get("id"),
                             "content": json.dumps(result)})
            chat.append({"role": "system", "content":
                         f"Write the whole answer in {reply_in}. The results above are in English "
                         "only because the calculator writes them that way; translate them."})
    finally:
        _busy.release()
