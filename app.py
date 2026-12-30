"""Scheduled hands-free dialer. Your phone call is the "parent"; each lead is dialed onto it,
one at a time, so a lead can only ever be ringing while you are on the line.
Run with ONE worker process (see Dockerfile): the scheduler lives in this process."""
import csv, functools, hashlib, hmac, io, json, logging, os, re, smtplib, sqlite3, sys, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date as Date, datetime, timedelta
from email.message import EmailMessage
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

import phonenumbers
import requests
from phonenumbers import geocoder
from flask import Flask, Response, abort, flash, redirect, render_template, request
from werkzeug.http import dump_options_header
from twilio.base.exceptions import TwilioRestException
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant
from twilio.request_validator import RequestValidator
from twilio.rest import Client
from twilio.twiml.voice_response import Dial, Gather, VoiceResponse

CUSTOMER = globals().get("CUSTOMER")          # set when this copy runs for a customer. See customers.py
E = (CUSTOMER.env if CUSTOMER else os.environ).get
log = logging.getLogger("dialer")
logging.basicConfig(level=logging.INFO)


def norm_phone(raw):
    """US/Canada numbers to +1XXXXXXXXXX; None if not valid."""
    raw = re.split(r"(?i)\s*(?:x|ext)", str(raw or ""))[0]
    d = re.sub(r"\D", "", raw)
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    return "+1" + d if re.fullmatch(r"[2-9]\d{2}[2-9]\d{6}", d) else None


PUBLIC_URL = (E("PUBLIC_URL") or E("RENDER_EXTERNAL_URL") or "").rstrip("/")
ROOT_URL = E("ROOT_URL") or PUBLIC_URL        # sign-ins with Google and Spotify come back to one address for everyone
PREFIX = urlparse(PUBLIC_URL).path            # empty, unless this copy is for a customer
SID, TOKEN = E("TWILIO_ACCOUNT_SID", "").strip(), E("TWILIO_AUTH_TOKEN", "").strip()
FROM, MY_PHONE = norm_phone(E("TWILIO_NUMBER")), norm_phone(E("MY_PHONE"))
PASSWORD = E("DASHBOARD_PASSWORD", "")
HOUR_START, HOUR_END = max(8, int(E("CALL_HOUR_START", "9"))), min(21, int(E("CALL_HOUR_END", "20")))
RING_SECONDS = int(E("RING_SECONDS", "25"))
WRAP_SECONDS = int(E("WRAP_SECONDS", "4"))
SKIP_CELLS = E("SKIP_CELLS_WITHOUT_CONSENT", "yes").lower() != "no"
ON_COMPUTER = E("CONNECT_BY", "computer").lower() != "phone"   # computer: the headset page connects by itself
PRESS_TO_START = not ON_COMPUTER and E("PRESS_KEY_TO_START", "yes").lower() != "no"
ME = "dialer"                 # name the headset page registers under
DEFAULT_TZ = E("TIMEZONE", "America/New_York")
DATA_DIR = E("DATA_DIR", ".")
# Past results never stop a lead from being called again. Only these do: a do-not-call request, and a number that was
# ruled out (cell phone without consent, invalid, or your own).
CALLABLE = "(status!='dnc' and (status!='skipped' or reason='failed'))"
NEVER_CALLED = "phone not in (select phone from calls where outcome!='failed')"      # calls that did not go through do not count
DAILY_CAP, CAP_STATES = 3, ("FL", "MD", "OK")     # these states limit sales calls to 3 in 24 hours to the same person
MY_TRIES = 15 if ON_COMPUTER else 3   # about 5 minutes of trying to reach the headset page
LIVE = ("calling_you", "active", "retrying")

app = Flask(__name__)
app.secret_key = E("SECRET_KEY") or os.urandom(24)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024
client = Client(SID, TOKEN) if SID and TOKEN else None
lock = threading.RLock()
rings_seen = 0.0               # last time a page that can ring for callbacks said it was free. Older pages never say so: they would answer by themselves
callback_busy = 0.0            # last time the page said it is ringing for, or talking to, someone who called back
headset_seen = 0.0            # last time the page said its audio was connected

NY, CH, DE, LA = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"
ANC, HNL = "America/Anchorage", "Pacific/Honolulu"
STATE_TZ = {}
for zones, states in [
    ((NY,), "CT DE DC GA ME MD MA NH NJ NY NC OH PA RI SC VT VA WV"),
    ((NY, CH), "FL IN KY MI TN"), ((CH,), "AL AR IL IA LA MN MS MO OK WI"),
    ((CH, DE), "KS NE ND SD TX"), ((DE,), "CO MT NM UT WY"),
    (("America/Phoenix", DE), "AZ"), ((DE, LA), "ID OR NV"), ((LA,), "CA WA"),
    ((ANC, "America/Adak"), "AK"), ((HNL,), "HI"), (("America/Puerto_Rico",), "PR")]:
    for st in states.split():
        STATE_TZ[st] = zones
UNKNOWN_TZ = (NY, CH, DE, LA, ANC, HNL)   # no state: must be a legal hour everywhere
STATE_NAMES = dict(zip(
    "alabama,alaska,arizona,arkansas,california,colorado,connecticut,delaware,district of columbia,florida,georgia,hawaii,idaho,illinois,indiana,iowa,kansas,kentucky,louisiana,maine,maryland,massachusetts,michigan,minnesota,mississippi,missouri,montana,nebraska,nevada,new hampshire,new jersey,new mexico,new york,north carolina,north dakota,ohio,oklahoma,oregon,pennsylvania,puerto rico,rhode island,south carolina,south dakota,tennessee,texas,utah,vermont,virginia,washington,west virginia,wisconsin,wyoming".split(","),
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA PR RI SC SD TN TX UT VT VA WA WV WI WY".split()))


def norm_state(raw):
    s = str(raw or "").strip()
    return s.upper() if s.upper() in STATE_TZ else STATE_NAMES.get(s.lower(), "")


def hours_ok(state, now=None):
    now = time.time() if now is None else now
    return all(HOUR_START <= datetime.fromtimestamp(now, ZoneInfo(z)).hour < HOUR_END
               for z in STATE_TZ.get(state, UNKNOWN_TZ))


# ---------- database ----------
SCHEMA = """
create table if not exists lists(id integer primary key, name text, created real);
create table if not exists leads(id integer primary key, list_id int, name text, phone text, company text,
  state text, consent int default 0, line_type text, status text default 'new', reason text default '',
  attempts int default 0, unique(list_id, phone));
create table if not exists dnc(phone text primary key, added real);
create table if not exists schedules(id integer primary key, list_id int, days text, at text, tz text,
  date text default '', enabled int default 1, last_run text default '');
create table if not exists sessions(id integer primary key, list_id int, status text, paused int default 0,
  start_at real, my_sid text default '', tries int default 0, next_try real default 0, message text default '', created real);
create table if not exists calls(id integer primary key, session_id int, lead_id int, phone text, sid text default '',
  answered int default 0, amd text default '', ended int default 0, outcome text default 'dialing', duration int default 0, at real);
create table if not exists kv(k text primary key, v text);
create table if not exists contact_notes(phone text primary key, note text, at real);
create table if not exists list_files(list_id integer primary key, name text, data blob);
create table if not exists numbers(phone text primary key, sid text, callback int default 0);
create table if not exists pools(id integer primary key, name text, match_area int default 0);
create table if not exists pool_numbers(pool_id int, phone text, primary key(pool_id, phone));
create table if not exists callbacks(id integer primary key, phone text, to_phone text, result text default 'missed', at real);
create table if not exists campaign_leads(campaign_id int, lead_id int, primary key(campaign_id, lead_id));
create table if not exists tasks(id integer primary key, title text, day text, at text default '', mins int default 30, note text default '', done int default 0, created real);
create table if not exists pipelines(id integer primary key, name text, created real);
create table if not exists stages(id integer primary key, pipeline_id int, name text, pos int);
create table if not exists cards(id integer primary key, pipeline_id int, stage_id int, phone text, name text, company text, pos int, moved real, unique(pipeline_id, phone));
create table if not exists rules(id integer primary key, outcome text, pipeline_id int, from_stage int default 0, to_stage int, enabled int default 1, unique(outcome, pipeline_id, from_stage));
create table if not exists rule_moves(call_id int, pipeline_id int, was int, now int, primary key(call_id, pipeline_id));
create table if not exists goals(at text primary key, dials int, cents int);
create table if not exists goal_days(day text, at text, dials int, cents int, result text default '', made int default 0,
  pay text default '', error text default '', tried real default 0, ref text default '', primary key(day, at));
create index if not exists calls_at on calls(at);
create index if not exists calls_phone on calls(phone, at);
"""


def q(sql, *args):
    con = sqlite3.connect(os.path.join(DATA_DIR, "dialer.db"), timeout=20)
    con.row_factory = sqlite3.Row
    try:
        with con:
            cur = con.execute(sql, args)
            rows = cur.fetchall()
            return rows if cur.description else cur.lastrowid
    finally:
        con.close()


def one(sql, *args):
    rows = q(sql, *args)
    return rows[0] if rows else None


def init_db():
    con = sqlite3.connect(os.path.join(DATA_DIR, "dialer.db"))
    con.execute("pragma journal_mode=wal")
    con.executescript(SCHEMA)
    if "via" not in [r[1] for r in con.execute("pragma table_info(sessions)")]:   # added after the first version
        con.execute("alter table sessions add column via text default ''")
        con.execute("alter table sessions add column force_phone int default 0")
        con.commit()
    for table, col, kind in (("sessions", "mode", "text default 'auto'"), ("calls", "marked", "int default 0"),
                             ("sessions", "campaign_id", "int default 0"), ("sessions", "max_leads", "int default 0"), ("sessions", "title", "text default ''"),
                             ("schedules", "name", "text default ''"), ("schedules", "max_leads", "int default 0"), ("schedules", "picked", "int default 0"),
                             ("schedules", "pool_id", "int default 0"), ("sessions", "pool_id", "int default 0"), ("schedules", "caller", "text default ''"), ("sessions", "caller", "text default ''"), ("calls", "from_phone", "text default ''"),
                             ("schedules", "fresh", "int default 0"), ("schedules", "locked", "real default 0"), ("schedules", "opened", "real default 0"), ("sessions", "fresh", "int default 0"), ("calls", "note", "text default ''"), ("callbacks", "note", "text default ''")):
        if col not in [r[1] for r in con.execute(f"pragma table_info({table})")]:
            con.execute(f"alter table {table} add column {col} {kind}")
            con.commit()
    con.execute("update calls set outcome='conversation' where outcome='answered' and duration>=?", (CONVERSATION,))   # earlier calls
    con.execute("insert or ignore into kv values('gs_add', coalesce((select v from kv where k='gs_sheet'), ''))")      # a sheet already in use gets the rate columns; one picked later only if you ask
    # Dial goals used to have a practice mode. Goals that were on in practice are turned off once, so nobody is charged without switching them on for real.
    con.execute("update kv set v='0' where k='goal_on' and coalesce((select v from kv where k='goal_real'),'')!='1' and not exists(select 1 from kv where k='goal_always')")
    con.execute("insert or ignore into kv values('goal_always','1')")
    con.execute("update goal_days set pay='unsure', error='RingAt restarted while this was being sent.' where pay='sending'")
    con.commit()
    con.close()


def problems():
    if CUSTOMER:
        return [] if FROM else ["buy a phone number"]
    out = [name for name, ok in [("PUBLIC_URL (https address)", PUBLIC_URL.startswith("https://")),
           ("TWILIO_ACCOUNT_SID (starts with AC, 34 characters)", re.fullmatch(r"AC[0-9a-fA-F]{32}", SID)), ("TWILIO_AUTH_TOKEN", TOKEN), ("TWILIO_NUMBER", FROM),
           ("MY_PHONE", MY_PHONE or ON_COMPUTER)] if not ok]
    return out


def get_kv(k):
    row = one("select v from kv where k=?", k)
    return row["v"] if row else ""


def set_kv(k, v):
    q("insert or replace into kv values(?,?)", k, v)


# ---------- settings page: saved here, and used instead of the values set on the server ----------
ZONES = ["America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu"]
RING_AGAIN, HUNG_UP_AGAIN = 30, 0     # seconds before calling your mobile back: not picked up / hung up mid-session
# name: (variable, lowest, highest). Under 15 seconds of ringing is not allowed for US telemarketing calls.
LIMITS = {"hour_start": ("HOUR_START", 8, 20), "hour_end": ("HOUR_END", 9, 21), "ring": ("RING_SECONDS", 15, 60), "wrap": ("WRAP_SECONDS", 0, 60), "again": ("RING_AGAIN", 10, 600)}
SERVER_VALUES = {v: globals()[v] for v, _, _ in LIMITS.values()} | {"DEFAULT_TZ": DEFAULT_TZ}


def settings():
    return {k: globals()[v] for k, (v, _, _) in LIMITS.items()} | {"tz": DEFAULT_TZ}


def load_settings():
    globals().update(SERVER_VALUES)
    for k, (var, low, high) in LIMITS.items():
        v = get_kv("set_" + k)
        if v.isdigit() and low <= int(v) <= high:
            globals()[var] = int(v)
    if get_kv("set_tz"):
        globals()["DEFAULT_TZ"] = get_kv("set_tz")


# ---------- accountability: if the computer is not connected, keep calling a mobile phone ----------


def backup_phone():
    """The mobile number to call, only if it is switched on and its owner confirmed it."""
    p = get_kv("acct_phone")
    return p if ON_COMPUTER and p and get_kv("acct_on") == "1" and get_kv("acct_ok") == p else None


def phone_hours(now=None):
    """Reminder calls only go out from 7:50 AM to 9 PM, dashboard time."""
    t = datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo(DEFAULT_TZ))
    return 470 <= t.hour * 60 + t.minute < 1260


def who_sql(list_id, campaign=0):
    """Which leads a campaign covers: the contacts picked for it, or everyone on its list."""
    c = one("select picked from schedules where id=?", campaign) if campaign else None
    if c and c["picked"]:
        return "id in (select lead_id from campaign_leads where campaign_id=?)", campaign
    return "list_id=?", list_id


def lead_queue(list_id, campaign=0, session=0, fresh=0):
    """Everyone still to call in this session: never called first, then whoever was called longest ago."""
    where, arg = who_sql(list_id, campaign)
    return q(f"""select * from leads where {where} and {CALLABLE} and phone not in (select phone from dnc)
        and phone not in (select phone from calls where session_id=?) {"and " + NEVER_CALLED if fresh else ""}
        order by coalesce((select max(at) from calls c where c.phone=leads.phone), 0), id""", arg, session)


def capped(l):
    return l["state"] in CAP_STATES and one("select count(*) n from calls where phone=? and at>? and outcome!='failed'",
                                            l["phone"], time.time() - 86400)["n"] >= DAILY_CAP


def leads_left(s):
    return any(hours_ok(l["state"]) and not capped(l) for l in lead_queue(s["list_id"], s["campaign_id"], s["id"], s["fresh"]))


def reached_limit(s):
    """A session with a set number of leads stops after dialing that many. Calls that never went through do not count."""
    return bool(s["max_leads"]) and one("select count(distinct lead_id) n from calls where session_id=? and outcome!='failed'", s["id"])["n"] >= s["max_leads"]


# ---------- phone numbers and pools ----------
def default_pool():
    v = get_kv("default_pool")
    return int(v) if v.isdigit() and one("select 1 from pools where id=?", v) else 0


@functools.lru_cache(4096)
def number_state(phone):
    """State a US number's area code belongs to, or ''."""
    try:
        place = geocoder.description_for_number(phonenumbers.parse(phone), "en").split(",")[-1].strip()
    except phonenumbers.NumberParseException:
        return ""
    return "DC" if place == "Washington D.C." else norm_state(place)


def pick_number(pool_id, lead, only=""):
    """Caller ID for this lead: the one number the campaign was set to, or else the number in the pool dialed from least in the last 24 hours.
    With area matching on, numbers with the lead's own area code come first, then ones from the same state."""
    if only and one("select 1 from numbers where phone=?", only):
        return only
    pool = one("select * from pools where id=?", pool_id) if pool_id > 0 else None
    rows = q("""select n.phone, count(c.id) dials, coalesce(max(c.at), 0) last from pool_numbers p join numbers n on n.phone=p.phone
                left join calls c on c.from_phone=n.phone and c.at>? where p.pool_id=? group by n.phone""", time.time() - 86400, pool_id) if pool else []
    if not rows:
        return FROM
    if pool["match_area"]:
        state = lead["state"] or number_state(lead["phone"])
        rows = ([r for r in rows if r["phone"][2:5] == lead["phone"][2:5]] or [r for r in rows if state and number_state(r["phone"]) == state] or rows)
    return min(rows, key=lambda r: (r["dials"], r["last"], r["phone"]))["phone"]


def callback_url():
    return f"{PUBLIC_URL}/twiml/inbound"


def sync_numbers():
    """Copy the list of numbers you own from Twilio. Returns an error message, or ''."""
    try:
        found = [(norm_phone(n.phone_number), n.sid, int((n.voice_url or "").split("?")[0] == callback_url())) for n in client.incoming_phone_numbers.list(limit=500)]
    except Exception as e:
        log.exception("could not list numbers")
        return f"Could not reach Twilio: {getattr(e, 'msg', e)}"
    with lock:
        q("delete from numbers")
        many("insert or replace into numbers values(?,?,?)", [f for f in found if f[0]])
    return ""


# ---------- sessions ----------
def live_session():
    return one("select * from sessions where status in (?,?,?) order by id desc limit 1", *LIVE)


def end_session(sid, status, message, alert=False):
    q("update sessions set status=?, message=? where id=?", status, message, sid)
    log.info("session %s %s: %s", sid, status, message)
    if alert:
        threading.Thread(target=send_email, args=("RingAt: session cancelled", message), daemon=True).start()


def send_email(subject, body):
    if not (E("SMTP_HOST") and E("ALERT_EMAIL")):
        return
    try:
        m = EmailMessage()
        m["Subject"], m["From"], m["To"] = subject, E("SMTP_USER"), E("ALERT_EMAIL")
        m.set_content(body)
        with smtplib.SMTP(E("SMTP_HOST"), int(E("SMTP_PORT", "587")), timeout=20) as s:
            s.starttls()
            s.login(E("SMTP_USER", ""), E("SMTP_PASSWORD", ""))
            s.send_message(m)
    except Exception:
        log.exception("alert email failed")


MODES = {"auto": "Autopilot", "manual": "Manual"}
BUILT_IN = [("interested", "1"), ("not interested", "4"), ("call back", "2"), ("voicemail", "3"), ("no answer", "5"), ("do not call", "9")]
CONVERSATION = 60             # seconds: an answered call this long is marked as a conversation
AUTOMATIC = [("conversation", "Conversation"), ("answered", "Answered"), ("busy", "Busy"), ("you skipped", "Skipped by you"), ("dialing", "In progress")]
RESERVED = {n for n, _ in BUILT_IN} | {n for n, _ in AUTOMATIC} | {"failed", "dials", "first", "last"}
MAX_CUSTOM = 12


def dispositions():
    """Every result you can give a call, in order. Phone keys: the standard ones are fixed, yours take the free digits."""
    off, own = json.loads(get_kv("disp_off") or "[]"), json.loads(get_kv("disp_own") or "[]")
    out = [dict(name=n, key=k, on=n not in off or n == "do not call", own=False) for n, k in BUILT_IN]
    free = [d for d in "123456780" if d not in [x["key"] for x in out if x["on"]]]
    for d in own:
        on = d["name"] not in off
        out.append(dict(name=d["name"], key=free.pop(0) if on and free else "", on=on, own=True))
    return [d | {"key": d["key"] if d["on"] else ""} for d in out]


def results():
    return [d["name"] for d in dispositions() if d["on"]]


def key_prompt():
    return " ".join(f"{d['key']} {d['name']}." for d in sorted(dispositions(), key=lambda d: (d["key"] == "0", d["key"])) if d["key"])


def dial_mode():
    """Exactly one mode is on. A session keeps the mode it started with."""
    return "manual" if get_kv("mode") == "manual" else "auto"


def unmarked(s, c):
    """Manual mode: the last call has ended and still needs a result before the next lead is dialed."""
    return bool(s and c and s["mode"] == "manual" and c["ended"] and not c["marked"] and c["outcome"] != "failed")


def start_session(list_id=0, start_at=None, campaign=0, max_leads=0):
    with lock:
        if problems():
            return "Setup is not finished: " + ", ".join(problems())
        if CUSTOMER and CUSTOMER.stopped():
            return CUSTOMER.stopped()
        if live_session():
            return "A session is already running."
        c = one("select * from schedules where id=?", campaign) if campaign else None
        if campaign and not c:
            return "That campaign no longer exists."
        if c:
            list_id, max_leads = c["list_id"], c["max_leads"]
        if not (c and c["picked"]) and not one("select 1 from lists where id=?", list_id):
            return "That list no longer exists."
        sid = q("insert into sessions(list_id,status,start_at,created,mode,campaign_id,max_leads,title,pool_id,fresh,caller) values(?,?,?,?,?,?,?,?,?,?,?)",
                list_id, "calling_you", start_at or time.time(), time.time(), dial_mode(), campaign, max_leads, c["name"] if c else "",
                (c and c["pool_id"]) or default_pool(), c["fresh"] if c else 0, c["caller"] if c else "")
        ring_me(sid)
        return ""


def ring_me(sid):
    s, phone = one("select * from sessions where id=?", sid), backup_phone()
    if ON_COMPUTER and time.time() - callback_busy < 90:      # the browser takes one call at a time, and that person comes first
        return q("update sessions set status='retrying', next_try=?, message=? where id=?", time.time() + 5, "You are on a call with someone who called back. Dialing starts when it ends.", sid)
    if phone and s["tries"] and time.time() > s["start_at"] and (reached_limit(s) or not leads_left(s)):
        return end_session(sid, "done", "No leads left that can be called right now.")
    via = "computer" if ON_COMPUTER else "phone"
    if phone and (s["force_phone"] or time.time() - headset_seen > 90):
        if not phone_hours():
            return end_session(sid, "cancelled", "Stopped for the night. The leads stay on the list.", alert=True)
        via = "phone"
    to = f"client:{ME}" if via == "computer" else phone or MY_PHONE
    q("update sessions set status='calling_you', tries=tries+1, my_sid='', message=?, via=?, force_phone=0 where id=?",
      "Connecting your audio" if via == "computer" else "Calling the mobile phone", via, sid)
    try:
        c = client.calls.create(to=to, from_=FROM, url=f"{PUBLIC_URL}/twiml/welcome?s={sid}", timeout=25,
                                status_callback=f"{PUBLIC_URL}/hook/me?s={sid}", status_callback_event=["completed"])
        q("update sessions set my_sid=? where id=?", c.sid, sid)
    except Exception as e:
        log.exception("could not ring agent")
        my_call_ended(sid, None, f"Twilio could not reach you: {getattr(e, 'msg', e)}")


def my_call_ended(sid, call_sid, why=""):
    global headset_seen
    with lock:
        s = one("select * from sessions where id=?", sid)
        if not s or s["status"] not in ("calling_you", "active"):
            return
        if call_sid and s["my_sid"] and call_sid != s["my_sid"]:
            return
        on_pc = s["via"] == "computer"
        why = why or ("The computer was not connected" if on_pc else "The phone was not answered, or the call ended")
        if on_pc:
            headset_seen = 0.0            # only counts as connected again once the page checks in
        if backup_phone():                # no limit on tries: stops when the leads or the day run out
            if s["status"] == "active":
                wait, force = HUNG_UP_AGAIN, 0
            else:
                wait, force = (0, 1) if on_pc else (RING_AGAIN, 0)
            q("update sessions set status='retrying', next_try=?, force_phone=?, message=? where id=?", time.time() + wait, force,
              f"{why}. " + ("Calling the mobile phone next." if force else f"Trying again in {wait} seconds." if wait else "Trying again now."), sid)
        elif s["tries"] >= MY_TRIES:
            end_session(sid, "cancelled", f"{why}. Stopped after {MY_TRIES} tries.", alert=True)
        else:
            q("update sessions set status='retrying', next_try=?, message=? where id=?",
              time.time() + 20, f"{why}. Trying again shortly.", sid)


# ---------- choosing the next lead ----------
def line_type(lead):
    if lead["line_type"]:
        return lead["line_type"]
    try:
        r = client.lookups.v2.phone_numbers(lead["phone"]).fetch(fields="line_type_intelligence")
        kind = ((r.line_type_intelligence or {}).get("type") or "unknown") if r.valid else "invalid"
    except TwilioRestException as e:
        if e.status != 404:
            raise
        kind = "invalid"
    q("update leads set line_type=? where id=?", kind, lead["id"])
    return kind


def next_lead(list_id, campaign=0, session=0, fresh=0, max_lookups=4):
    """Returns (lead, None), or (None, reason). Reason 'more' means ask again."""
    lookups = later = over = 0
    skip = lambda l, why: q("update leads set status='skipped', reason=? where id=?", why, l["id"])
    for l in lead_queue(list_id, campaign, session, fresh):
        if l["phone"] in (MY_PHONE, FROM, backup_phone()) or one("select 1 from numbers where phone=?", l["phone"]):
            skip(l, "your own number"); continue
        if capped(l):
            over += 1; continue
        if not hours_ok(l["state"]):
            later += 1; continue
        if SKIP_CELLS and not l["consent"]:
            if not l["line_type"]:
                if lookups >= max_lookups:
                    return None, "more"
                lookups += 1
            kind = line_type(l)
            if kind not in ("landline", "fixedVoip", "nonFixedVoip", "tollFree"):
                skip(l, {"mobile": "cell phone, no consent", "invalid": "invalid number"}.get(kind, f"line type: {kind}"))
                continue
        return l, None
    why = "Everyone here has been called before." if fresh else "No more leads to call."
    if fresh and (later or over):
        why = "No new people can be called right now."
    if later:
        why += f" {later} are outside calling hours right now."
    if over:
        why += f" {over} reached their state's limit of {DAILY_CAP} calls in 24 hours."
    return None, why


# ---------- Twilio webhooks ----------
def twilio_only(f):
    @functools.wraps(f)
    def wrapped(*a, **k):
        url = PUBLIC_URL + request.full_path.rstrip("?")
        if not TOKEN or not RequestValidator(TOKEN).validate(url, request.form, request.headers.get("X-Twilio-Signature", "")):
            abort(403)
        return f(*a, **k)
    return wrapped


def twiml(r):
    return Response(re.sub(r'([">])(/(?:twiml|hook)/)', lambda m: m[1] + PREFIX + m[2], str(r)) if PREFIX else str(r), mimetype="text/xml")


def bye(text=""):
    r = VoiceResponse()
    if text:
        r.say(text)
    r.hangup()
    return twiml(r)


def session_arg():
    """The live session, only for the current call to your phone."""
    s = one("select * from sessions where id=?", request.args.get("s", 0))
    if not s or s["status"] not in ("calling_you", "active"):
        return None
    if s["my_sid"] and request.form.get("CallSid") != s["my_sid"]:
        return None
    return s


@app.post("/twiml/welcome")
@twilio_only
def welcome():
    s = session_arg()
    if not s:
        return bye()
    r = VoiceResponse()
    if s["via"] == "phone" and (ON_COMPUTER or PRESS_TO_START):       # proves a person picked up, not your voicemail
        g = Gather(num_digits=1, timeout=12, action=f"/twiml/begin?s={s['id']}", finish_on_key="")
        g.say("This is Ring At. Your dialing session is ready. Press 1 to start.")
        r.append(g)
        r.hangup()
    else:
        r.redirect(f"/twiml/begin?s={s['id']}")
    return twiml(r)


@app.post("/twiml/begin")
@twilio_only
def begin():
    with lock:
        s = session_arg()
        if not s:
            return bye()
        if request.form.get("Digits", "1") != "1":      # only 1 does anything: there is no cancel key
            r = VoiceResponse()
            r.redirect(f"/twiml/welcome?s={s['id']}")
            return twiml(r)
        q("update sessions set status='active', message='', tries=? where id=?", 1 if PRESS_TO_START or ON_COMPUTER else s["tries"], s["id"])
    r = VoiceResponse()
    if time.time() < s["start_at"]:
        r.say("You are connected. Dialing starts on time.")
    r.redirect(f"/twiml/next?s={s['id']}")
    return twiml(r)


@app.post("/twiml/next")
@twilio_only
def next_call():
    with lock:
        s = session_arg()
        if not s:
            return bye("Session ended.")
        if CUSTOMER and CUSTOMER.stopped():
            end_session(s["id"], "stopped", CUSTOMER.stopped(), alert=True)
            return bye("Dialing has stopped. Check Payments in Settings.")
        r, again = VoiceResponse(), f"/twiml/next?s={s['id']}"
        wait = s["start_at"] - time.time()
        if wait > 0 or s["paused"]:
            r.pause(length=max(1, min(int(wait) + 1, 20)) if wait > 0 else 3)
            r.redirect(again)
            return twiml(r)
        c = one("select * from calls where session_id=? order by id desc limit 1", s["id"])
        if unmarked(s, c):
            if s["via"] == "computer":
                r.pause(length=2)          # check again until a result is clicked
            else:
                n = int(request.args["n"]) if request.args.get("n", "").isdigit() else 0
                g = Gather(num_digits=1, timeout=5, action=f"/twiml/key?s={s['id']}&c={c['id']}", finish_on_key="")
                if n % 6 == 0:             # say the choices now, then every 30 seconds or so
                    g.say("Mark this call. " + key_prompt())
                r.append(g)
                again += f"&n={n + 1}"
            r.redirect(again)
            return twiml(r)
        last5 = q("select lead_id, outcome from calls where session_id=? order by id desc limit 5", s["id"])
        if len(last5) == 5 and all(c["outcome"] == "failed" for c in last5):   # likely an account problem, not bad leads
            for c in last5:
                q("update leads set status='retry', reason='', attempts=attempts-1 where id=? and status='skipped'", c["lead_id"])
            end_session(s["id"], "cancelled", "Five calls in a row failed. Check your Twilio balance, account limits and error log.", alert=True)
            return bye("Several calls in a row failed, so dialing has stopped. Check your Twilio account.")
        if reached_limit(s):
            why = f"All {s['max_leads']} leads for this session are done." if s["max_leads"] > 1 else "The lead for this session is done."
            end_session(s["id"], "done", why)
            return bye(why)
        try:
            lead, why = next_lead(s["list_id"], s["campaign_id"], s["id"], s["fresh"])
        except Exception as e:
            log.exception("lookup failed")
            end_session(s["id"], "cancelled", f"Could not check line types: {getattr(e, 'msg', e)}", alert=True)
            return bye("There was a problem checking phone numbers. See the dashboard.")
        if not lead:
            if why == "more":
                r.redirect(again)
                return twiml(r)
            end_session(s["id"], "done", why)
            return bye(why)
        caller = pick_number(s["pool_id"], lead, s["caller"])
        cid = q("insert into calls(session_id,lead_id,phone,at,from_phone) values(?,?,?,?,?)", s["id"], lead["id"], lead["phone"], time.time(), caller)
        q("update leads set attempts=attempts+1, status='retry' where id=?", lead["id"])
    d = Dial(caller_id=caller, timeout=RING_SECONDS, hangup_on_star=True, action=f"/twiml/after?s={s['id']}&c={cid}")
    detect = {} if s["mode"] == "manual" else dict(machine_detection="Enable", amd_status_callback=f"{PUBLIC_URL}/hook/amd?c={cid}")
    d.number(lead["phone"], **detect,
             status_callback=f"{PUBLIC_URL}/hook/lead?c={cid}", status_callback_event="initiated answered completed")
    r.append(d)
    if s["via"] == "computer":
        tell_page(cid, "quiet")
    music_look()
    return twiml(r)


def pausing_music():
    """Will Spotify be paused for the next answer? Not if a look while ringing showed that nothing is playing."""
    p, at = spotify_seen.get("now", (None, 0))
    return bool(SPOTIFY_ID and get_kv("sp_refresh") and get_kv("sp_off") != "1" and not (time.time() - at < 70 and not (p or {}).get("is_playing")))


def tell_page(cid, what, **more):
    """Signals for the sound on the page, sent over the call itself, in the background. quiet: ringing starts. loud: picked up, or over. calm: the music is off."""
    ding, music = get_kv("ding") == "1", bool(SPOTIFY_ID and get_kv("sp_refresh") and get_kv("sp_off") != "1")
    if not (get_kv("ring_off") == "1" or ding or music):
        return
    s = one("select s.my_sid, s.via from sessions s join calls c on c.session_id=s.id where c.id=?", cid)
    if not s or s["via"] != "computer" or not s["my_sid"]:
        return
    if what == "quiet":
        more = dict(ring=get_kv("ring_off") != "1", wait=ding or music)
    if more.get("answered"):
        more |= dict(ding=ding, music=pausing_music())

    def send():
        try:
            client.calls(s["my_sid"]).user_defined_messages.create(content=json.dumps({what: int(cid)} | more))
        except Exception as e:                # the page also checks by itself, and lets sound through when unsure
            log.warning("could not signal the page: %s", getattr(e, "msg", e))
    threading.Thread(target=send, daemon=True).start()


@app.get("/headset/ringing")
def headset_ringing():
    c = one("select answered, ended from calls where id=?", request.args.get("c", 0))
    return {"ringing": bool(c and not c["answered"] and not c["ended"]), "answered": bool(c and c["answered"] and not c["ended"]), "ding": get_kv("ding") == "1"}


def is_machine(amd):
    return amd.startswith("machine") or amd == "fax"


def set_outcome(cid, outcome):
    c = one("select * from calls where id=?", cid)
    q("update calls set outcome=? where id=?", outcome, cid)
    if outcome != c["outcome"]:
        try:
            move_cards(c, outcome)
        except Exception:                       # a pipeline must never get in the way of dialing
            log.exception("could not move a card")
    lead = one("select * from leads where id=?", c["lead_id"])
    if not lead or lead["status"] in ("dnc", "skipped"):
        return
    status = {"call back": "callback", "do not call": "dnc", "failed": "skipped"}.get(outcome, "done")     # for display only
    q("update leads set status=?, reason=? where id=?", status, outcome, lead["id"])


def mark(c, outcome):
    if outcome == "do not call":
        block(c["phone"])
    q("update calls set marked=1 where id=?", c["id"])
    set_outcome(c["id"], outcome)


def finish_call(cid, status, duration, bridged=False):
    """Safe to run more than once: the two Twilio reports can arrive in either order."""
    c = one("select * from calls where id=?", cid)
    if not c or c["ended"]:
        return c
    q("update calls set ended=1, duration=? where id=?", duration, cid)
    if c["outcome"] != "dialing":     # you already marked a result during the call
        return one("select * from calls where id=?", cid)
    if is_machine(c["amd"]):
        out = "voicemail"
    elif status in ("completed", "answered"):
        out = "you skipped"
        if c["answered"] or bridged or duration:
            out = "conversation" if duration >= CONVERSATION else "answered"
    else:
        out = {"busy": "busy", "no-answer": "no answer", "canceled": "you skipped"}.get(status, "failed")
    set_outcome(cid, out)
    return one("select * from calls where id=?", cid)


def form_int(name):
    v = request.form.get(name, "")
    return int(v) if v.isdigit() else 0


@app.post("/twiml/after")
@twilio_only
def after():
    with lock:
        s = session_arg()
        c = finish_call(request.args.get("c", 0), request.form.get("DialCallStatus", ""),
                        form_int("DialCallDuration"), request.form.get("DialBridged") == "true")
    music_soon()
    tell_page(request.args.get("c", 0), "loud")
    if not s:
        return bye()
    r = VoiceResponse()
    if s["mode"] == "manual" or (c and c["marked"]):
        pass                              # manual waits in next_call; already marked means go straight on
    elif WRAP_SECONDS <= 0:
        pass                              # set to 0: dial the next lead right away, whatever happened on this one
    elif c and s["via"] == "computer" and c["answered"] and c["outcome"] != "voicemail":
        r.pause(length=WRAP_SECONDS)      # time to click a result
    elif c and c["outcome"] in ("answered", "conversation") and s["via"] != "computer":
        g = Gather(num_digits=1, timeout=WRAP_SECONDS, action=f"/twiml/key?s={s['id']}&c={c['id']}", finish_on_key="")
        g.say(key_prompt())
        r.append(g)
    else:
        r.pause(length=1)
    r.redirect(f"/twiml/next?s={s['id']}")
    return twiml(r)


@app.post("/twiml/key")
@twilio_only
def key():
    with lock:
        s = session_arg()
        if not s:
            return bye()
        digit, c = request.form.get("Digits"), one("select * from calls where id=?", request.args.get("c", 0))
        outcome = next((d["name"] for d in dispositions() if digit and d["key"] == digit), None)
        if c and outcome:
            mark(c, outcome)
    r = VoiceResponse()
    r.say("Saved." if outcome else "Not a valid key.")
    r.redirect(f"/twiml/next?s={s['id']}")
    return twiml(r)


@app.post("/hook/amd")
@twilio_only
def hook_amd():
    amd, sid = request.form.get("AnsweredBy", "unknown"), None
    with lock:
        c = one("select * from calls where id=?", request.args.get("c", 0))
        if not c:
            return "", 204
        q("update calls set amd=? where id=?", amd, c["id"])
        if is_machine(amd):
            if c["ended"]:
                if c["outcome"] == "answered":
                    set_outcome(c["id"], "voicemail")
            else:
                s = one("select my_sid from sessions where id=?", c["session_id"])
                sid = c["sid"] or request.form.get("CallSid")
                if s and sid == s["my_sid"]:   # never hang up on you
                    sid = None
    if sid:
        try:
            client.calls(sid).update(status="completed")   # ends the lead's leg only; Dial then moves on
        except Exception:
            log.exception("could not hang up voicemail")
    return "", 204


@app.post("/hook/lead")
@twilio_only
def hook_lead():
    cid, st = request.args.get("c", 0), request.form.get("CallStatus", "")
    with lock:
        q("update calls set sid=? where id=?", request.form.get("CallSid", ""), cid)
        if st == "in-progress":
            q("update calls set answered=1 where id=?", cid)
            tell_page(cid, "loud", answered=True)
        elif st in ("completed", "busy", "no-answer", "failed", "canceled"):
            finish_call(cid, st, form_int("CallDuration"))
            tell_page(cid, "loud")
    music_soon()
    return "", 204


@app.post("/hook/me")
@twilio_only
def hook_me():
    my_call_ended(request.args.get("s", 0), request.form.get("CallSid"))
    return "", 204


# ---------- scheduler ----------
def due(sch, now):
    """The start time if this schedule should fire now: from 1 minute early to 5 minutes late."""
    local = datetime.fromtimestamp(now, ZoneInfo(sch["tz"]))
    today = local.date().isoformat()
    if sch["last_run"] == today or (sch["date"] != today if sch["date"] else str(local.weekday()) not in sch["days"]):
        return None
    h, m = map(int, sch["at"].split(":"))
    start = local.replace(hour=h, minute=m, second=0, microsecond=0).timestamp()
    return start if start - 60 <= now < start + 300 else None


def next_start(c, now, live=None):
    """When a switched-on campaign starts next, or None. While it is connecting for a start, that start still counts."""
    if live and live["campaign_id"] == c["id"] and live["start_at"] > now:
        return live["start_at"]
    if not c["enabled"] or not (c["days"] or c["date"]):
        return None
    tz = ZoneInfo(c["tz"])
    h, m = map(int, c["at"].split(":"))
    today = datetime.fromtimestamp(now, tz).date()
    for d in [datetime.strptime(c["date"], "%Y-%m-%d").date()] if c["date"] else [today + timedelta(days=n) for n in range(8)]:
        start = datetime(d.year, d.month, d.day, h, m, tzinfo=tz).timestamp()
        if start > now and c["last_run"] != d.isoformat() and (c["date"] or str(d.weekday()) in c["days"]):
            return start
    return None


def locked(c, now=None):
    """Lockdown mode: the start this campaign is locked for, or 0. A one-time campaign is free after that. A repeating one is open while that session runs, and then locks again (see relock)."""
    return c["locked"] if c and c["locked"] > (time.time() if now is None else now) - 300 else 0


def lock_down(i, now=None):
    """Turn a campaign on and lock it until its next start. Returns False if it has no start ahead."""
    c = one("select * from schedules where id=?", i)
    start = c and next_start(dict(c) | {"enabled": 1}, time.time() if now is None else now)
    if start:
        q("update schedules set enabled=1, locked=?, opened=0 where id=?", start, i)
    return bool(start)


OPEN_AT_LEAST = 600            # seconds. A session that could not start, or ends at once, must not leave you without a chance to change it


def lock_open(c, now=None):
    """Is this repeating campaign's lock open right now? Only from its scheduled start until that session ends. One you started by hand does not count."""
    now = time.time() if now is None else now
    if not c or not c["opened"]:
        return False
    s = live_session()
    return now - c["opened"] < OPEN_AT_LEAST or bool(s and s["campaign_id"] == c["id"] and abs(s["created"] - c["opened"]) < 60)


def relock(now):
    """Lock repeating campaigns again once their session is over, or when the server was down for the start."""
    for c in q("select * from schedules where enabled=1 and (opened>0 or locked>0)"):
        over = not lock_open(c, now) if c["opened"] else not c["date"] and not locked(c, now)
        if over and not lock_down(c["id"], now):
            q("update schedules set opened=0, locked=0 where id=?", c["id"])


def lock_message(c):
    day = startday(dict(start=c["locked"], tz=c["tz"]))
    if c["date"]:
        return f"{c['name'] or 'This campaign'} is in lockdown mode. It cannot be changed, turned off or deleted until it starts: {day}."
    return f"{c['name'] or 'This campaign'} is in lockdown mode. You can only change it, turn it off or delete it while its scheduled session is running. Next one: {day}."


def upcoming():
    now, live = time.time(), live_session()
    rows = q("select s.*, l.name list_name from schedules s left join lists l on l.id=s.list_id")
    out = [dict(title=c["name"] or c["list_name"], start=t, tz=c["tz"]) for c in rows if (t := next_start(c, now, live))]
    return sorted(out, key=lambda x: x["start"])


@app.template_filter("startday")
def startday(x):
    t, now = (datetime.fromtimestamp(v, ZoneInfo(x["tz"])) for v in (x["start"], time.time()))
    gap = (t.date() - now.date()).days
    day = "Today" if gap == 0 else "Tomorrow" if gap == 1 else f"{t:%A, %B} {t.day}"
    return f"{day} at {t:%-I:%M %p} {x['tz'].split('/')[1].replace('_', ' ')} time"


def tick(now=None):
    now = time.time() if now is None else now
    with lock:
        for sch in q("select * from schedules where enabled=1"):
            start = due(sch, now)
            if start is None:
                continue
            day = datetime.fromtimestamp(now, ZoneInfo(sch["tz"])).date().isoformat()
            q("update schedules set last_run=?, enabled=?, locked=0, opened=? where id=?", day, 0 if sch["date"] else 1, now if not sch["date"] and (sch["locked"] or sch["opened"]) else 0, sch["id"])
            err = start_session(start_at=start, campaign=sch["id"])
            if err:
                log.error("schedule %s did not start: %s", sch["id"], err)
                send_email("RingAt: scheduled session did not start", err)
        relock(now)
        for s in q("select * from sessions where status='retrying' and next_try<=?", now):
            ring_me(s["id"])


def reconcile():
    """If a Twilio notice got lost, notice that your call is over anyway."""
    s = live_session()
    if s and s["my_sid"] and s["status"] != "retrying":
        if client.calls(s["my_sid"]).fetch().status in ("completed", "busy", "failed", "no-answer", "canceled"):
            my_call_ended(s["id"], s["my_sid"])


def run_scheduler():
    n = 0
    while not (CUSTOMER and CUSTOMER.gone):
        try:
            tick()
            n += 1
            if n % 12 == 0:
                reconcile()
            if n % 720 == 1 and client:       # hourly: notice numbers added or released on Twilio's site
                sync_numbers()
            if n % 180 == 90 and client and get_kv("vi_wait") and not live_session():      # every 15 minutes, never during a session
                threading.Thread(target=finish_waiting, daemon=True).start()
            if get_kv("sp_paused"):           # a lost notice must not leave the music off
                music_soon()
            check_goals()
            if n % 6 == 0 and donations_due():
                threading.Thread(target=send_donations, daemon=True).start()
            if n % 12 == 6 and get_kv("gc_refresh"):
                threading.Thread(target=calendar_sync, daemon=True).start()
            if n % 6 == 0 and sheet_due():
                threading.Thread(target=daily_sheet, daemon=True).start()     # Google can be slow: never hold up dialing
        except Exception:
            log.exception("scheduler error")
        time.sleep(5)


# ---------- dashboard ----------
def page_version():
    """Changes whenever the page's own code does, so an open page can tell that it is out of date."""
    here = os.path.dirname(os.path.abspath(__file__))
    return hashlib.md5(b"".join(open(os.path.join(here, "static", f), "rb").read() for f in ("page.js", "ring.js"))).hexdigest()[:8]


PAGE_V = page_version()


@app.after_request
def say_version(r):
    r.headers["X-Page"] = PAGE_V
    return r


@app.before_request
def guard():
    if request.path.startswith(("/twiml/", "/hook/")) or request.path == "/health":
        return
    if not CUSTOMER and customers.public(request.path):         # sign-in pages for customers
        return
    if len(PASSWORD) < 10:
        return Response("Set DASHBOARD_PASSWORD to at least 10 characters, then restart.", 503)
    a = request.authorization
    if not a or not hmac.compare_digest((a.password or "").encode(), PASSWORD.encode()):
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="RingAt"'})
    if request.method == "POST":   # block other websites from submitting forms here
        src = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if urlparse(src).netloc not in (request.host, urlparse(PUBLIC_URL).netloc):
            abort(403)


def block(phone):
    q("insert or ignore into dnc values(?,?)", phone, time.time())
    q("update leads set status='dnc', reason='do not call' where phone=?", phone)


@app.template_filter("when")
def when(ts):
    return datetime.fromtimestamp(ts, ZoneInfo(DEFAULT_TZ)).strftime("%b %-d, %-I:%M %p")


@app.template_filter("fulldate")
def fulldate(ts):
    return datetime.fromtimestamp(ts, ZoneInfo(DEFAULT_TZ)).strftime("%a, %b %-d, %Y at %-I:%M %p")


@app.template_filter("timeofday")
def timeofday(ts):
    return datetime.fromtimestamp(ts, ZoneInfo(DEFAULT_TZ)).strftime("%-I:%M %p")


@app.template_filter("clock")
def clock(hhmm):
    return datetime.strptime(hhmm, "%H:%M").strftime("%-I:%M %p")


def missed_calls():
    """People who called one of your numbers and did not reach you, with their contact if they are in your leads.
    A call to you starts as missed until it connects, so one that may still be ringing is not listed yet."""
    return q("select b.*, (select id from leads where phone=b.phone order by id desc limit 1) lead_id, (select name from leads where phone=b.phone order by id desc limit 1) name, (select company from leads where phone=b.phone order by id desc limit 1) company from callbacks b where b.result in ('missed','declined') and b.at<? order by b.id desc limit 50", time.time() - 45)


def live_data():
    s = one("select s.*, l.name list_name from sessions s left join lists l on l.id=s.list_id order by s.id desc limit 1")
    calls = q("""select c.*, d.name, d.company, d.id known from calls c left join leads d on d.id=coalesce((select id from leads where id=c.lead_id), (select max(id) from leads where phone=c.phone))
                 order by c.id desc limit 50""")          # if that list was deleted, the same person in another list
    tally = q("select outcome, count(*) n from calls where session_id=? group by outcome order by n desc", s["id"]) if s else []
    # a copy of Recent calls under the call screen, and for an hour after a session, so you can still fix a result
    copy = bool(s and calls and (s["status"] in LIVE or any(c["session_id"] == s["id"] and time.time() - c["at"] < 3600 for c in calls[:1])))
    return dict(copy=copy, missed=missed_calls(), s=s, live=bool(s and s["status"] in LIVE), calls=calls, tally=tally, computer=ON_COMPUTER, pools=q("select p.*, (select count(*) from pool_numbers x join numbers n on n.phone=x.phone where x.pool_id=p.id) size from pools p order by name"), default_pool=default_pool(), my_numbers=[dict(n) | {"state": number_state(n["phone"])} for n in q("select phone from numbers where phone!=? order by phone", FROM)], main_number=FROM, modes=MODES, mode=dial_mode(), upcoming=upcoming(), now=time.time(), goals=goal_view())


@app.get("/health")
def health():
    return "ok"


@app.get("/")
def home():
    def campaigns():
        out = []
        for c in q("select s.*, l.name list_name from schedules s left join lists l on l.id=s.list_id order by s.id desc"):
            where, arg = who_sql(c["list_id"], c["id"])
            n = one(f"""select count(*) total, sum({CALLABLE}) todo,
                        sum({CALLABLE} and {NEVER_CALLED} and phone not in (select phone from dnc)) new from leads where {where}""", arg)
            out.append(dict(c) | {"total": n["total"], "todo": n["todo"] or 0, "new": n["new"] or 0, "title": c["name"] or c["list_name"], "locked": locked(c), "open": lock_open(c),
                                  "when": "once" if c["date"] else "repeat" if c["days"] else "hand"})
        return out
    lists = q("""select l.*, count(d.id) total, sum(d.status='new') todo, sum(d.status='dnc' or (d.status='skipped' and d.reason!='failed')) skipped,
                 sum(d.status='callback') callbacks,
                 (select name from list_files where list_id=l.id) file from lists l left join leads d on d.list_id=l.id group by l.id order by l.id desc""")
    return render_template("index.html", page_v=PAGE_V, pipes=pipelines(), lists=lists, problems=problems(), tz=DEFAULT_TZ, my_phone=MY_PHONE,
        campaigns=campaigns(), locks=lock_marks(),
        dnc=one("select count(*) n from dnc")["n"], days="Mon Tue Wed Thu Fri Sat Sun".split(), skip_cells=SKIP_CELLS, acct=acct(), disps=dispositions(), set=settings(), gset=goal_settings(), zones=ZONES + [DEFAULT_TZ] * (DEFAULT_TZ not in ZONES),
        hour_names=[(h, clock(f"{h:02}:00")) for h in range(8, 22)],
        
        hours=(clock(f"{HOUR_START}:00"), clock(f"{HOUR_END}:00") if HOUR_END < 24 else ""), **live_data())


@app.template_filter("label")
def label(name):
    return dict(AUTOMATIC).get(name) or (name or "")[:1].upper() + (name or "")[1:]


def report_columns(total):
    """Dispositions that are on, any others that were used in this period (even ones deleted since), then automatic results."""
    auto = [n for n, _ in AUTOMATIC]
    names = [d["name"] for d in dispositions() if d["on"] or total.get(d["name"])]
    names += sorted(k for k in total if k not in names + auto + ["dials", "first", "last"])
    return [(n, label(n)) for n in names + [a for a in auto if a != "dialing" or total.get(a)]]


def period(view, back_by, today):
    """First day, day after the last, and a title. back_by=0 is the current day, week (from Monday) or month."""
    if view == "week":
        a = today - timedelta(days=today.weekday() + 7 * back_by)
        b = a + timedelta(days=7)
        last = b - timedelta(days=1)
        return a, b, f"{a:%b} {a.day} to {last:%b} {last.day}, {last.year}"
    if view == "month":
        n = today.year * 12 + today.month - 1 - back_by
        a = today.replace(year=n // 12, month=n % 12 + 1, day=1)
        return a, a.replace(year=(n + 1) // 12, month=(n + 1) % 12 + 1), f"{a:%B %Y}"
    a = today - timedelta(days=back_by)
    return a, a + timedelta(days=1), f"{a:%A, %B} {a.day}, {a.year}"


PERSON = ("interested", "not interested", "call back", "conversation", "answered")
NOBODY = ("voicemail", "no answer", "busy", "you skipped", "dialing")
REPORT_ORDER = ["no answer", "voicemail", "busy", "you skipped", "dialing", "answered", "conversation", "call back", "", "do not call", "not interested", "interested"]      # "" is your own
def report_order(total):
    return sorted(report_columns(total), key=lambda c: REPORT_ORDER.index(c[0] if c[0] in REPORT_ORDER else ""))


MIN_PACE = 300            # seconds of dialing before dials per hour means anything


def person_answered(c):
    """Did a person pick up? Voicemail is not an answer. Do not call and your own dispositions count if the call was picked up."""
    return c["outcome"] in PERSON or c["outcome"] not in NOBODY and bool(c["answered"] or c["duration"])


def rates(calls):
    """Rates for some dials. Time dialing is from the first dial of each session to the end of its last call, so breaks between sessions do not count."""
    n, spans = len(calls), {}
    answers = sum(map(person_answered, calls))
    for c in calls:
        k = (c["session_id"], c["day"])
        a, b = spans.get(k, (c["at"], 0))
        spans[k] = min(a, c["at"]), max(b, c["at"] + c["duration"])
    busy = sum(b - a for a, b in spans.values())
    per = lambda x: f"{n / x:.1f}".removesuffix(".0") if x else None
    pct = lambda x: f"{100 * x / n:.1f}".removesuffix(".0") + "%" if n else "0%"
    one_ = lambda x: dict(n=x, rate=pct(x), per=per(x))
    count = lambda k: sum(c["outcome"] == k for c in calls)
    talks = sum(c["duration"] >= CONVERSATION and c["outcome"] != "voicemail" for c in calls)      # whatever result was marked
    # in the order a dial goes: nobody, a person, a real conversation, no, yes
    return dict(main=[("Unanswered", "unanswered dial", one_(n - answers)), ("Answer", "answered dial", one_(answers)), ("Conversation", "conversation", one_(talks)),
                      ("Not interested", "not interested lead", one_(count("not interested"))), ("Interested", "interested lead", one_(count("interested")))], each={k: one_(count(k)) for k in {c["outcome"] for c in calls}}, none=one_(0),
                hours=busy / 3600, pace="0" if not n else per(busy / 3600) if busy >= MIN_PACE else None)


@app.get("/report")
def report():
    view = request.args.get("view")
    view = view if view in ("day", "week", "month", "all") else "day"
    back_by = min(int(request.args["back"]), 1200) if re.fullmatch(r"\d{1,6}", request.args.get("back", "")) else 0
    tz = ZoneInfo(DEFAULT_TZ)
    if view == "all":
        back_by, title = 0, "All time"
        rows = q("select at, outcome, duration, answered, session_id from calls")
    else:
        a, b, title = period(view, back_by, datetime.now(tz).date())
        stamp = lambda d: datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()
        rows = q("select at, outcome, duration, answered, session_id from calls where at>=? and at<?", stamp(a), stamp(b))
    days, total, failed, talks, by_day = {}, {}, 0, 0, {}
    for r in rows:
        if r["outcome"] == "failed":      # never went through, so not a dial
            failed += 1
            continue
        k = r["outcome"]
        talks += r["duration"] >= CONVERSATION and k != "voicemail"      # whatever result was marked
        date = datetime.fromtimestamp(r["at"], tz).date()
        day = days.setdefault(date, {})
        by_day.setdefault(date, []).append(dict(r) | {"day": date})
        for box in (day, total):
            box[k] = box.get(k, 0) + 1
            box["dials"] = box.get("dials", 0) + 1
            box["first"], box["last"] = min(box.get("first", r["at"]), r["at"]), max(box.get("last", 0), r["at"])
    if view == "day":            # a day without dials still gets its row, all zeros
        days.setdefault(a, {})
    cols = report_order(total)
    table = [(f"{d:%a, %b} {d.day}" + (f", {d.year}" if view == "all" else ""), days[d], rates(by_day.get(d, []))) for d in sorted(days, reverse=True)]
    return render_template("report.html", view=view, back=back_by, title=title, cols=cols, days=table, total=total, failed=failed, talks=talks, rate=rates([c for cs in by_day.values() for c in cs]),
                           dials=total.get("dials", 0), top=max([total.get(k, 0) for k, _ in cols] + [1]))


# ---------- daily numbers in a Google Sheet ----------
GOOGLE_ID, GOOGLE_SECRET = E("GOOGLE_CLIENT_ID", "").strip(), E("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_SCOPE = "https://www.googleapis.com/auth/drive.file"      # only the sheet RingAt makes or the one you pick
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
sheet_lock = threading.Lock()


class SheetError(Exception):
    pass


def google(method, url, token=None, who="gs", **k):
    try:
        r = requests.request(method, url, timeout=15, headers={"Authorization": f"Bearer {token}"} if token else {}, **k)
        body = r.json() if r.content else {}
    except (requests.RequestException, ValueError):
        raise SheetError("Google did not answer. RingAt will try again." if who == "gs" else "Google did not answer. Try again in a moment.")
    if r.ok:
        return body
    err = body.get("error")
    if err == "invalid_grant":
        set_kv(who + "_refresh", "")
        if who == "gc":
            raise SheetError("Google ended the connection. Click Connect Google Calendar to turn it back on.")
        raise SheetError("Google ended the connection. Click Reconnect in Reporting, under Google Sheet.")
    e = SheetError("Google said: " + (err.get("message", "") if isinstance(err, dict) else f"{err} {body.get('error_description', '')}").strip())
    e.status = r.status_code
    raise e


def google_token():
    if not get_kv("gs_refresh"):
        raise SheetError("Google Sheets is not connected.")
    return google("POST", "https://oauth2.googleapis.com/token", data=dict(client_id=GOOGLE_ID, client_secret=GOOGLE_SECRET,
                  refresh_token=get_kv("gs_refresh"), grant_type="refresh_token"))["access_token"]


RATE_FIELDS = [("Dials per hour", "r:pace")] + [(f"{a} rate", f"r:rate{i}") for i, (a, _, _) in enumerate(rates([])["main"])] + [(f"Dials per {b}", f"r:per{i}") for i, (_, b, _) in enumerate(rates([])["main"])]


def day_numbers(days):
    """[(heading, name)], {day: numbers} for the sheet. Same counting as Reporting."""
    tz, out, total, calls = ZoneInfo(DEFAULT_TZ), {d: {"dials": 0, "talks": 0} for d in days}, {}, {}
    stamp = lambda d: datetime(d.year, d.month, d.day, tzinfo=tz).timestamp()
    for r in q("select at, outcome, duration, answered, session_id from calls where outcome!='failed' and at>=? and at<?", stamp(min(days)), stamp(max(days) + timedelta(days=1))):
        day = datetime.fromtimestamp(r["at"], tz).date()
        box = out.get(day)
        if box is None:
            continue
        calls.setdefault(day, []).append(dict(r) | {"day": day})
        box["dials"] += 1
        box["talks"] += r["duration"] >= CONVERSATION and r["outcome"] != "voicemail"
        box["o:" + r["outcome"]] = box.get("o:" + r["outcome"], 0) + 1
        total[r["outcome"]] = 1
        box["first"], box["last"] = min(box.get("first", r["at"]), r["at"]), max(box.get("last", 0), r["at"])
    for day, cs in calls.items():               # a day without dials has no rates: those cells stay empty, so averages in the sheet stay right
        r, num = rates(cs), lambda v: None if v is None else float(v)
        out[day] |= {"r:pace": num(r["pace"])} | {f"r:rate{i}": x["rate"] for i, (_, _, x) in enumerate(r["main"])} | {f"r:per{i}": num(x["per"]) for i, (_, _, x) in enumerate(r["main"])}
    heads = [("Dials", "dials"), ("First dial", "first"), ("Last dial", "last"), ("Talked 1+ minutes", "talks")]
    return heads + RATE_FIELDS + [(name, "o:" + k) for k, name in report_order(total) if k != "dialing"], out


def rate_heads(sid):
    """{heading: number} of the rate columns RingAt itself added to this sheet. A rate column of yours with the same name is never filled in."""
    ours = json.loads(get_kv("gs_ours") or "{}").get(sid or "", [])
    return {h.lower(): k for h, k in RATE_FIELDS if h in ours}


def set_rate_heads(sid, names):
    set_kv("gs_ours", json.dumps(json.loads(get_kv("gs_ours") or "{}") | {sid: sorted(set(names))}))


def rate_formats(gid, row, first, names):
    kind = lambda h: {"type": "PERCENT", "pattern": "0.0%"} if h.endswith(" rate") else {"type": "NUMBER", "pattern": "0.0"}
    return [{"repeatCell": {"range": {"sheetId": gid, "startRowIndex": row + 1, "startColumnIndex": first + i, "endColumnIndex": first + i + 1},
                            "cell": {"userEnteredFormat": {"numberFormat": kind(h)}}, "fields": "userEnteredFormat.numberFormat"}} for i, h in enumerate(names)]


def rates_wanted(sid, picked):
    return sid not in json.loads(get_kv("gs_done") or "[]") and (not picked or get_kv("gs_add") == sid)


def rates_done(sid):
    set_kv("gs_done", json.dumps(sorted(set(json.loads(get_kv("gs_done") or "[]")) | {sid})))


def add_rate_columns(sid, token, tab, row, head, cols, picked):
    """Put the rate columns in, once, as one block next to RingAt's numbers. Whatever is to the right moves over. Returns the headings now."""
    names, before = [h for h, _ in RATE_FIELDS if h.lower() not in [x.lower() for x in head]], list(rate_heads(sid))
    if names and cols:
        core = [c for c, k in cols.items() if k in ("dials", "first", "last", "talks")]
        at, width = max(cols if picked else core or cols) + 1, tab.get("gridProperties", {}).get("columnCount", 26)
        make = ({"appendDimension": {"sheetId": tab["sheetId"], "dimension": "COLUMNS", "length": len(names)}} if at >= width else
                {"insertDimension": {"range": {"sheetId": tab["sheetId"], "dimension": "COLUMNS", "startIndex": at, "endIndex": at + len(names)}, "inheritFromBefore": True}})
        title = {"updateCells": {"start": {"sheetId": tab["sheetId"], "rowIndex": row, "columnIndex": at}, "rows": [{"values": [{"userEnteredValue": {"stringValue": h}} for h in names]}], "fields": "userEnteredValue"}}
        mine = [h for h, _ in RATE_FIELDS if h.lower() in before]
        set_rate_heads(sid, mine + names)       # first, so that an answer that gets lost can not leave columns nobody fills in
        try:
            google("POST", f"{SHEETS}/{sid}:batchUpdate", token, json={"requests": [make, title] + rate_formats(tab["sheetId"], row, at, names)})      # all of it or nothing
        except SheetError as e:
            if getattr(e, "status", 0) not in (400, 403):
                raise                           # try again later
            set_rate_heads(sid, mine); rates_done(sid)
            set_kv("gs_note", f"The rate columns could not be added. {e}")      # the daily numbers go on as before
            return head
        head = head[:at] + names + head[at:] if at <= len(head) else head + [""] * (at - len(head)) + names
        tab["gridProperties"] = tab.get("gridProperties", {}) | {"columnCount": width + len(names)}
    rates_done(sid); set_kv("gs_note", ""); set_kv("gs_fill", sid)
    return head




def letters(n):
    """Column number, from 0, as sheet letters."""
    s = ""
    while n >= 0:
        s, n = chr(65 + n % 26) + s, n // 26 - 1
    return s


ALIASES = {"date": ["date", "day"],
           "dials": ["dials", "calls", "dials made", "calls made", "calls dialed", "dialed", "outbound calls", "attempts", "call attempts", "dial attempts"],
           "first": ["first dial", "first call", "first dial time", "first call time", "time of first dial", "time of first call", "start time"],
           "last": ["last dial", "last call", "last dial time", "last call time", "time of last dial", "time of last call", "end time"],
           "talks": ["talked 1+ minutes", "conversations", "talks", "1+ minute calls", "1 minute conversations"],
           "o:voicemail": ["voicemail", "vm", "vms", "left voicemail", "voicemails left"], "o:no answer": ["no answer", "not answered", "na", "didn't answer"],
           "o:do not call": ["do not call", "dnc"], "o:call back": ["call back"]}


def plain(h):
    """A heading boiled down, so 'Total No-Answers' and 'no answer' are the same."""
    h = re.sub(r"^(total|daily|number of|# of|no\. of|#)\s+", "", re.sub(r"^(total|daily)\s+", "", str(h).strip().lower()))
    h = re.sub(r"[^a-z0-9]", "", h)
    return h[:-1] if len(h) > 3 and h.endswith("s") else h


def match_columns(head, fields, picked, sid=None):
    """{column number: name of the number}. Your own choices first, then by heading. The first column with a heading wins."""
    saved, out = json.loads(get_kv("gs_map") or "{}"), {}
    known, ours = {}, rate_heads(sid or get_kv("gs_sheet"))
    for h, key in fields:                       # RingAt's own names; on a sheet you picked, a common heading like Conversations means any 1+ minute talk
        if not key.startswith("r:"):
            known.setdefault(plain(h), key)
    for key, names in ALIASES.items():
        for n in names:
            if picked or plain(n) not in known:
                known[plain(n)] = key
    has_date = any(plain(h) == "date" for h in head)
    for i, h in enumerate(head):
        mine = saved.get(str(h).strip().lower())
        key = mine if mine is not None else ours[str(h).strip().lower()] if str(h).strip().lower() in ours else "" if re.search(r"[%/]|rate", str(h).lower()) else known.get(plain(h), "")
        if mine is None and (key in out.values() or key in saved.values() or key == "date" and has_date and plain(h) != "date"):
            key = ""
        if key and str(h).strip():
            out[i] = key
    return out


def find_heading(rows, fields, picked):
    """(row number from 0, headings): the row near the top with the most headings RingAt knows."""
    best, at = 0, next((i for i, r in enumerate(rows) if sum(bool(str(c).strip()) for c in r) > 1), 0)
    for i, r in enumerate(rows):
        got = match_columns(r, fields, picked)
        points = len(got) + ("date" in got.values())
        if points > best:
            best, at = points, i
    return at, [str(c).strip() for c in (rows[at] if rows else [])], best


def read_date(v, near):
    """A date from a cell: a real date, or text such as 12/22, Dec 22 or Tuesday, December 22, 2026."""
    if isinstance(v, bool) or v in ("", None):
        return None
    if isinstance(v, (int, float)):
        return Date(1899, 12, 30) + timedelta(days=int(v)) if 36526 <= v < 73051 else None      # 2000 to 2099
    v = re.sub(r"^(mon|tue|wed|thu|fri|sat|sun)[a-z]*[\s,]+", "", str(v).strip().lower())
    v = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", v).replace(",", " ").replace(".", " ")
    v = " ".join(v.split())
    for f in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(v, f).date()
        except ValueError:
            pass
    for f in ("%m/%d", "%m-%d", "%b %d", "%B %d"):              # no year: the closest one
        for y in sorted((near.year - 1, near.year, near.year + 1), key=lambda y: abs(y - near.year)):
            try:
                d = datetime.strptime(f"{v} {y}", f + " %Y").date()
            except ValueError:
                continue
            if abs((d - near).days) < 183:
                return d
    return None


def tab_name(title):
    return "'" + title.replace("'", "''") + "'!"


def read_cells(sid, rng, token, how="UNFORMATTED_VALUE"):
    return google("GET", f"{SHEETS}/{sid}/values/{quote(rng, safe='')}?valueRenderOption={how}&dateTimeRenderOption=SERIAL_NUMBER", token).get("values", [])


def tabs_of(info):
    return [p for p in (s["properties"] for s in info["sheets"]) if p.get("sheetType", "GRID") == "GRID" and not p.get("hidden")]


def remember(info, tab, row, head):
    """What the Reporting page shows, so that it does not have to ask Google every time."""
    set_kv("gs_url", info["spreadsheetUrl"])
    set_kv("gs_seen", json.dumps(dict(title=info.get("properties", {}).get("title", ""), tab=str(tab["sheetId"]), row=row + 1, heads=head,
                                      tabs=[[str(t["sheetId"]), t["title"]] for t in tabs_of(info)])))


def sheet_info(sid, token):
    return google("GET", f"{SHEETS}/{sid}?fields=spreadsheetUrl,properties.title,sheets.properties", token)


def write_days(days):
    """One row per day. Finds columns by their heading and rows by their date, so the sheet can be rearranged and added to."""
    token, sid, picked = google_token(), get_kv("gs_sheet"), bool(get_kv("gs_picked"))
    info = None
    if sid:
        try:
            info = sheet_info(sid, token)
        except SheetError as e:
            if getattr(e, "status", 0) not in (403, 404):
                raise
            if picked:                          # never swap your sheet for a new one behind your back
                raise SheetError("RingAt can no longer open your sheet. Click Choose a sheet and pick it again.")
    if not info:                                # first time, or RingAt's own sheet was deleted for good
        info = google("POST", SHEETS, token, json={"properties": {"title": "RingAt daily numbers"},
                      "sheets": [{"properties": {"title": "Daily", "gridProperties": {"frozenRowCount": 1}}}]})
        sid = info["spreadsheetId"]
        set_kv("gs_sheet", sid); set_kv("gs_tab", str(info["sheets"][0]["properties"]["sheetId"]))
        days = sorted(set(days) | {datetime.fromtimestamp(r["at"], ZoneInfo(DEFAULT_TZ)).date() for r in q("select at from calls where outcome!='failed'")})
    tabs = tabs_of(info)
    tab = next((t for t in tabs if str(t["sheetId"]) == get_kv("gs_tab")), None)
    if not tab:
        if picked:
            raise SheetError("The tab RingAt was filling in is gone. Choose the sheet again.")
        tab = tabs[0]
    name, gid = tab_name(tab["title"]), tab["sheetId"]
    fields, numbers = day_numbers(days)
    row, head, _ = find_heading(read_cells(sid, name + "1:20", token), fields, picked)
    data, blank = [], not any(head)
    if blank:
        row, head = 0, ["Date"]
        data.append({"range": f"{name}A1", "values": [["Date"]]})
    cols, formats = match_columns(head, fields, picked), []
    if not blank and rates_wanted(sid, picked):
        head = add_rate_columns(sid, token, tab, row, head, cols, picked)
        cols = match_columns(head, fields, picked)
    if blank or not picked:                     # RingAt's own sheet gets every number; a sheet you picked keeps the columns you gave it
        if blank:
            set_rate_heads(sid, [h for h, _ in RATE_FIELDS]); rates_done(sid)
        for h, key in fields:
            if key.startswith("r:") and not blank:
                continue                        # added once, above. If you delete one, it stays gone
            if key.startswith("r:"):
                formats += rate_formats(gid, row, len(head), [h])
            if key not in cols.values() and h.lower() not in [x.lower() for x in head]:
                cols[len(head)] = key
                data.append({"range": f"{name}{letters(len(head))}{row + 1}", "values": [[h]]})
                head.append(h)
    remember(info, tab, row, head)
    day_col = next((c for c, k in cols.items() if k == "date"), None)
    if day_col is None:
        raise SheetError("RingAt cannot find the date column in your sheet. " + ("Set it under Columns, on the Google Sheet tab in Reporting." if picked else "Name one heading Date, then click Send now."))
    if len(cols) < 2:
        raise SheetError("None of the headings in your sheet match a RingAt number yet. Set them under Columns, on the Google Sheet tab in Reporting.")
    today, rows, filled = max(days), {}, 0
    for i, v in enumerate(read_cells(sid, f"{name}{letters(day_col)}:{letters(day_col)}", token)):
        if i > row and v and v[0] != "":
            d = read_date(v[0], today)
            filled += 1
            if d:
                rows.setdefault(d, i + 1)
    if filled > 1 and not rows:
        raise SheetError("RingAt cannot read the dates in your sheet. Write them like 12/22/2026.")
    grid, before = tab.get("gridProperties", {}), []
    height, width, end = grid.get("rowCount", 1000), grid.get("columnCount", 26), max(rows.values(), default=row + 1)
    new = [d for d in days if d not in rows]
    if new and end < height:
        under = read_cells(sid, f"{name}{end + 1}:{min(end + len(new), height)}", token, "FORMULA")
        mark = lambda c, v: v not in ("", None) and (c in cols or not (isinstance(v, bool) or str(v).startswith("=")))
        if any(mark(c, v) for line in under for c, v in enumerate(line)):      # a totals row, for example: make room above it
            before.append({"insertDimension": {"range": {"sheetId": gid, "dimension": "ROWS", "startIndex": end, "endIndex": end + len(new)}, "inheritFromBefore": bool(rows)}})
            height += len(new)
    if end + len(new) > height:
        before.append({"appendDimension": {"sheetId": gid, "dimension": "ROWS", "length": end + len(new) - height + 200}})
    if len(head) > width:
        before.append({"appendDimension": {"sheetId": gid, "dimension": "COLUMNS", "length": len(head) - width + 5}})
    if new and rows and picked:                 # look like the row above
        side = lambda a, b: {"sheetId": gid, "startRowIndex": a, "endRowIndex": b, "startColumnIndex": 0, "endColumnIndex": len(head)}
        before.append({"copyPaste": {"source": side(end - 1, end), "destination": side(end, end + len(new)), "pasteType": "PASTE_FORMAT"}})
    old = sorted(rows[d] for d in days if d in rows)
    keep = {(old[0] + i, c) for i, line in enumerate(read_cells(sid, f"{name}{old[0]}:{old[-1]}", token, "FORMULA")) for c, v in enumerate(line)
            if str(v).startswith("=")} if old else set()
    for i, d in enumerate(new):
        rows[d] = end + 1 + i

    def put(at, cells):
        run = []
        for c in sorted(cells) + [None]:        # neighbouring cells go in one piece; your other columns are never touched
            if run and (c is None or c != run[-1] + 1):
                data.append({"range": f"{name}{letters(run[0])}{at}", "values": [[cells[x] for x in run]]})
                run = []
            run.append(c)
    for d in days:
        n, at, cells = numbers[d], rows[d], {}
        for c, key in cols.items():
            if key == "date":
                if d in new:
                    cells[c] = d.isoformat()
            elif (at, c) not in keep:           # a formula of yours stays
                v = n.get(key)
                cells[c] = (timeofday(v) if v else "") if key in ("first", "last") else ("" if v is None else v) if key.startswith("r:") else v or 0
        put(at, cells)
    if get_kv("gs_fill") == sid:                # the rate columns are new: fill in the days that were already there, and only those columns
        past = [d for d in rows if d not in days and d <= today]
        for d, n in (day_numbers(past)[1] if past else {}).items():
            if n["dials"]:
                put(rows[d], {c: "" if n.get(k) is None else n[k] for c, k in cols.items() if k.startswith("r:")})
    if before + formats:
        google("POST", f"{SHEETS}/{sid}:batchUpdate", token, json={"requests": before + formats})
    if data:
        google("POST", f"{SHEETS}/{sid}/values:batchUpdate", token, json={"valueInputOption": "USER_ENTERED", "data": data})
    if get_kv("gs_fill") == sid:
        set_kv("gs_fill", "")


def look_at(sid, token, tab_id=None):
    """Open a picked sheet without writing to it. Without a tab, takes the one whose headings fit best. Returns the headings it can fill."""
    info, fields = sheet_info(sid, token), day_numbers([sheet_today()[0]])[0]
    tabs = [t for t in tabs_of(info) if tab_id in (None, str(t["sheetId"]))][:30]
    if not tabs:
        raise SheetError("That tab is not in the sheet any more.")
    best = None
    for t in tabs:
        row, head, points = find_heading(read_cells(sid, tab_name(t["title"]) + "1:20", token), fields, True)
        if best is None or points > best[0]:
            best = (points, t, row, head)
    _, t, row, head = best
    set_kv("gs_tab", str(t["sheetId"]))
    remember(info, t, row, head)
    return [head[c] for c in match_columns(head, fields, True, sid)]


def sheet_time():
    return get_kv("gs_time") or "20:00"


def sheet_today():
    now = datetime.now(ZoneInfo(DEFAULT_TZ))
    return now.date(), now.strftime("%H:%M")


def sheet_due():
    today, clock_ = sheet_today()
    return bool(GOOGLE_ID and get_kv("gs_refresh") and get_kv("gs_sheet") and clock_ >= sheet_time() and get_kv("gs_last") != today.isoformat()
                and time.time() - float(get_kv("gs_tried") or 0) > 600)       # after a failure, try again in 10 minutes


def update_sheet(scheduled=False):
    """Write today, and every day since the last daily update, which also corrects that day. Returns an error or ''."""
    if not sheet_lock.acquire(blocking=not scheduled):
        return ""
    try:
        today, clock_ = sheet_today()
        last = get_kv("gs_last")
        first = max(Date.fromisoformat(last) if last else today - timedelta(days=1), today - timedelta(days=60))
        write_days([first + timedelta(days=n) for n in range((today - first).days + 1)] if last else [today])
        if clock_ >= sheet_time():
            set_kv("gs_last", today.isoformat())
        set_kv("gs_ok", str(time.time())); set_kv("gs_error", "")
        return ""
    except SheetError as e:
        set_kv("gs_error", str(e))
        return str(e)
    except Exception:
        log.exception("sheet update failed")
        set_kv("gs_error", "Something went wrong while writing to the sheet. RingAt will try again.")
        return get_kv("gs_error")
    finally:
        sheet_lock.release()


def daily_sheet():
    set_kv("gs_tried", str(time.time()))
    before = get_kv("gs_error")
    err = update_sheet(scheduled=True)
    if err and err != before:
        send_email("RingAt: the Google Sheet was not updated", err)


def google_callback():
    return f"{ROOT_URL}/google/callback"


@app.get("/google/status")
def google_status():
    h, m = map(int, sheet_time().split(":"))
    seen, picked = json.loads(get_kv("gs_seen") or "{}"), bool(get_kv("gs_picked"))
    fields = [("Date", "date")] + day_numbers([sheet_today()[0]])[0]
    cols = match_columns(seen.get("heads", []), fields[1:], picked)
    fields += [(label(k[2:]), k) for k in dict.fromkeys(cols.values()) if k.startswith("o:") and k not in [f[1] for f in fields]]
    return render_template("gsheet.html", sheet=bool(get_kv("gs_sheet")), picked=picked, seen=seen, fields=fields, columns=[(h, cols.get(i, "")) for i, h in enumerate(seen.get("heads", [])) if h],
                           has_date="date" in cols.values(), ready=bool(GOOGLE_ID and GOOGLE_SECRET), on=bool(get_kv("gs_refresh")), url=get_kv("gs_url"), at=f"{h:02}:{m:02}",
                           no_rates=[h for h, _ in RATE_FIELDS if h.lower() not in [x.lower() for x in seen.get("heads", [])]] if seen.get("heads") else [], coming=rates_wanted(get_kv("gs_sheet"), picked), note=get_kv("gs_note"), error=get_kv("gs_error"), ok=float(get_kv("gs_ok") or 0))


@app.get("/google/connect")
def google_connect():
    if not (GOOGLE_ID and GOOGLE_SECRET):
        return back("Google Sheets is not set up on the server yet.")
    pick = request.args.get("pick") == "1"
    state = ("pick" if pick else "") + os.urandom(16).hex()
    set_kv("gs_state", state)
    more = dict(trigger_onepick="true", mimetypes="application/vnd.google-apps.spreadsheet") if pick else {}      # Google shows your sheets, and RingAt gets only the one you pick
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(dict(client_id=GOOGLE_ID, redirect_uri=google_callback(), response_type="code",
                    scope=GOOGLE_SCOPE, access_type="offline", prompt="consent", state=state, **more)))


@app.get("/google/callback")
def google_back():
    if (request.args.get("state") or "").startswith("cal"):
        return calendar_back()
    state, done = get_kv("gs_state"), lambda ok, text, title=None: render_template("gdone.html", ok=ok, text=text, title=title)
    set_kv("gs_state", "")
    if not state or not hmac.compare_digest(state.encode(), request.args.get("state", "").encode()):
        return done(False, "This sign-in has expired. Go back to RingAt and try again.")
    if not request.args.get("code"):
        return done(False, "Google was not connected, because permission was not given.")
    try:
        t = google("POST", "https://oauth2.googleapis.com/token", data=dict(code=request.args["code"], client_id=GOOGLE_ID, client_secret=GOOGLE_SECRET,
                   redirect_uri=google_callback(), grant_type="authorization_code"))
    except SheetError as e:
        return done(False, str(e))
    if state.startswith("pick"):
        return choose_sheet(t, request.args.get("picked_file_ids", "").split(",")[0], done)
    if GOOGLE_SCOPE not in t.get("scope", "").split() or not t.get("refresh_token"):
        return done(False, "Google did not give RingAt permission to make a sheet. Try again and leave the box ticked.")
    set_kv("gs_refresh", t["refresh_token"])
    if not get_kv("gs_sheet"):
        set_kv("gs_error", "")
        return done(True, "Now choose which sheet to use, back in RingAt.")
    err = update_sheet()
    return done(not err, err or "Connected. Your sheet is ready.")


def choose_sheet(t, sid, done):
    if not re.fullmatch(r"[\w-]+", sid):
        return done(False, "No sheet was chosen, so nothing changed.", "Nothing changed")
    if not (t.get("refresh_token") or get_kv("gs_refresh")):
        return done(False, "Google did not finish connecting. Try again.")
    with sheet_lock:
        same, was = sid == get_kv("gs_sheet"), {k: get_kv(k) for k in ("gs_tab", "gs_map", "gs_seen", "gs_url")}
        try:
            if not same:
                set_kv("gs_map", "")
            got = look_at(sid, t["access_token"], get_kv("gs_tab") if same and get_kv("gs_tab") else None)
        except SheetError as e:
            for k, v in was.items():
                set_kv(k, v or "")
            return done(False, str(e), "Nothing changed")
        if not get_kv("gs_picked"):
            set_kv("gs_own", get_kv("gs_sheet") or "")
        set_kv("gs_sheet", sid); set_kv("gs_error", "")
        if t.get("refresh_token"):
            set_kv("gs_refresh", t["refresh_token"])
        if not (same and get_kv("gs_picked")):
            today, clock_ = sheet_today()
            set_kv("gs_last", today.isoformat() if clock_ >= sheet_time() else ""); set_kv("gs_ok", "")
        set_kv("gs_picked", "1")
    names = ", ".join(got)
    return done(True, (f"RingAt will fill in: {names}. " if got else "None of the headings match a RingAt number yet. ") + "Nothing has been written yet, so check the columns first.",
                "Your sheet is connected")


@app.post("/google/picker")
def google_picker():
    """What Google's file window needs to open inside this page. The token lasts an hour and only reaches sheets already shared with RingAt."""
    try:
        return dict(token=google_token(), app=GOOGLE_ID.split("-")[0], key=E("GOOGLE_API_KEY", "").strip())
    except SheetError as e:
        return dict(error=str(e)), 409


@app.post("/google/<action>")
def google_action(action):
    if action == "pick":
        try:
            return choose_sheet({"access_token": google_token()}, request.form.get("id", ""), lambda ok, text, title=None: back(text))
        except SheetError as e:
            return back(str(e))
    if action == "new":
        return back(update_sheet() or "Your new sheet is ready.")
    if action == "send" and not get_kv("gs_sheet"):
        return back("Choose a sheet first.")
    if action == "tab":
        try:
            with sheet_lock:
                look_at(get_kv("gs_sheet"), google_token(), request.form.get("tab", ""))
        except SheetError as e:
            return back(str(e))
        return back("Saved. Check the columns.")
    if action == "columns":
        keys = {"", "date"} | {k for _, k in day_numbers([sheet_today()[0]])[0]} | set(match_columns(json.loads(get_kv("gs_seen") or "{}").get("heads", []), [], True).values())
        chosen = list(zip(request.form.getlist("h"), request.form.getlist("k")))
        if any(k not in keys for _, k in chosen):
            return back("Not saved. Refresh the page and try again.")
        if sum(k == "date" for _, k in chosen) != 1:
            return back("Not saved. Exactly one column has to be the date.")
        set_kv("gs_map", json.dumps({h.strip().lower(): k for h, k in reversed(chosen)}))
        set_kv("gs_error", "")
        return back("Saved. Click Send now to fill in today, or leave it for the daily update.")
    if action == "send":
        return back(update_sheet() or "The sheet is up to date.")
    if action == "rates":
        sid = get_kv("gs_sheet")
        if not sid:
            return back("Choose a sheet first.")
        with sheet_lock:
            set_kv("gs_add", sid); set_kv("gs_done", json.dumps([x for x in json.loads(get_kv("gs_done") or "[]") if x != sid]))
        return back(update_sheet() or get_kv("gs_note") or "The rate columns are in your sheet.")
    if action == "time":
        try:
            set_kv("gs_time", datetime.strptime(request.form.get("at", ""), "%H:%M").strftime("%H:%M"))
        except ValueError:
            return back("Not saved. Pick a time.")
        return back("Saved.")
    if action == "disconnect":
        try:
            if not get_kv("gc_refresh"):       # ending one would end both, because Google ends everything RingAt was allowed
                requests.post("https://oauth2.googleapis.com/revoke", data={"token": get_kv("gs_refresh")}, timeout=10)
        except requests.RequestException:
            log.warning("Google did not confirm the disconnect")
        for k in ("gs_refresh", "gs_error", "gs_last"):
            set_kv(k, "")
        if get_kv("gs_picked"):
            set_kv("gs_sheet", get_kv("gs_own") or "")
            for k in ("gs_picked", "gs_map", "gs_seen", "gs_tab", "gs_url"):
                set_kv(k, "")
        return back("Google Sheets is disconnected. Your sheet is still in your Drive.")
    abort(404)


# ---------- Spotify: quiet while you talk ----------
SPOTIFY_ID, SPOTIFY_SECRET = E("SPOTIFY_CLIENT_ID", "").strip(), E("SPOTIFY_CLIENT_SECRET", "").strip()
SPOTIFY_SCOPE = "user-read-playback-state user-modify-playback-state"
music_lock = threading.Lock()
spotify_pass = {"token": "", "until": 0.0}
spotify_seen = {}


class MusicError(Exception):
    status = 0


def spotify_token(**form):
    """Trade a code or the saved key for a pass that lasts an hour."""
    try:
        r = requests.post("https://accounts.spotify.com/api/token", auth=(SPOTIFY_ID, SPOTIFY_SECRET), data=form, timeout=8)
        t = r.json()
    except (requests.RequestException, ValueError):
        raise MusicError("Spotify did not answer.")
    if not r.ok:
        if t.get("error") == "invalid_grant" and form["grant_type"] == "refresh_token":
            set_kv("sp_refresh", "")
            raise MusicError("Spotify ended the connection. Click Connect Spotify again.")
        raise MusicError(f"Spotify said: {t.get('error_description') or t.get('error')}")
    spotify_pass.update(token=t["access_token"], until=time.time() + t.get("expires_in", 3600) - 60)
    if t.get("refresh_token"):
        set_kv("sp_refresh", t["refresh_token"])


def spotify(method, path):
    """Returns the answer, or None when Spotify has nothing to say (nothing is open)."""
    if time.time() > spotify_pass["until"]:
        spotify_token(grant_type="refresh_token", refresh_token=get_kv("sp_refresh"))
    try:
        r = requests.request(method, "https://api.spotify.com/v1/me/player" + path, timeout=8, headers={"Authorization": f"Bearer {spotify_pass['token']}"})
    except requests.RequestException:
        raise MusicError("Spotify did not answer.")
    try:
        body = r.json() if r.content else None
    except ValueError:
        body = None
    if r.ok:
        return body if isinstance(body, dict) else None
    if r.status_code == 401:
        spotify_pass["until"] = 0.0
    err = (body or {}).get("error") if isinstance(body, dict) else None
    err = err if isinstance(err, dict) else {"message": r.text[:120]}
    e = MusicError("Pausing Spotify needs Spotify Premium." if err.get("reason") == "PREMIUM_REQUIRED" else f"Spotify said: {err.get('message') or r.status_code}")
    e.status = r.status_code
    raise e


def talking():
    """The call you are on right now, if any."""
    c = one("""select c.id from calls c join sessions s on s.id=c.session_id
               where c.answered=1 and c.ended=0 and s.status in ('active','calling_you') order by c.id desc limit 1""")
    return str(c["id"]) if c else ""


def pause_music():
    """True if music was playing and is now paused."""
    p, at = spotify_seen.pop("now", (None, 0))
    checked = bool(p and p.get("is_playing") and time.time() - at < 70)     # looked while it was ringing, so it can stop at once
    if not checked:
        p = spotify("GET", "")
        if not p or not p.get("is_playing"):
            return False
    try:
        spotify("PUT", "/pause")
    except MusicError as e:
        if checked and e.status in (403, 404):       # you stopped it yourself in the meantime
            return False
        raise
    set_kv("sp_paused", json.dumps([(p.get("device") or {}).get("id") or "", time.time()]))
    return True


def music_look():
    """While the phone rings: see what is playing, so pausing takes one step instead of two."""
    if not (SPOTIFY_ID and get_kv("sp_refresh") and get_kv("sp_off") != "1"):
        return

    def look():
        try:
            spotify_seen["now"] = (spotify("GET", ""), time.time())
        except MusicError:
            pass
    threading.Thread(target=look, daemon=True).start()


def play_music():
    """Only ever restarts music that RingAt paused, on the device it was playing on."""
    device, since = json.loads(get_kv("sp_paused"))
    try:
        spotify("PUT", "/play" + (f"?device_id={quote(device, safe='')}" if device else ""))
    except MusicError as e:
        if e.status not in (403, 404) and time.time() - since < 7200:       # try again in a few seconds
            raise
        if e.status == 404:
            set_kv("sp_error", "Spotify was closed during the call, so the music could not start again.")
    set_kv("sp_paused", "")


def sync_music():
    """Match the music to the call. Works from what is true now, so late or repeated notices do no harm."""
    with music_lock:
        try:
            for _ in range(4):
                call = talking()
                if call and call != get_kv("sp_call"):
                    set_kv("sp_call", call)               # once per call: if you press play during it, that stays
                    try:
                        if not get_kv("sp_paused") and pause_music():
                            set_kv("sp_error", "")
                    finally:
                        tell_page(call, "calm")           # also when it failed: never keep a lead waiting
                elif not call and get_kv("sp_paused"):
                    play_music()
                else:
                    return
        except MusicError as e:
            set_kv("sp_error", str(e))
        except Exception:
            log.exception("music")


def music_soon():
    """In the background: Spotify must never slow down a call."""
    if SPOTIFY_ID and get_kv("sp_refresh") and (get_kv("sp_paused") or get_kv("sp_off") != "1"):
        threading.Thread(target=sync_music, daemon=True).start()


# ---------- payments: every company keeps the card itself, so this shows where each one stands ----------
def twilio_money():
    """What is left on the Twilio account and what this month cost, or None if Twilio does not say."""
    try:
        b = client.api.v2010.balance.fetch()
        left = float(b.balance)
    except Exception:
        log.exception("could not read the Twilio balance")
        return None
    show = lambda v: (f"${v:,.2f}" if b.currency == "USD" else f"{v:,.2f} {b.currency}").replace("$-", "-$")
    try:
        spent = next((show(abs(float(r.price))) for r in client.usage.records.this_month.list(category="totalprice", limit=1)), "")
    except Exception:
        spent = ""
    return dict(balance=show(left), low=left < 10, spent=spent)


@app.get("/payments/status")
def payments_status():
    if CUSTOMER:
        return render_template("wallet.html", **CUSTOMER.wallet())
    return render_template("payments.html", t=twilio_money() if client else None, twilio=bool(client), pledge=bool(PLEDGE_KEY), test=PLEDGE_TEST, on=get_kv("goal_on") == "1",
                           month=donated(goal_today(time.time()).isoformat()[:7]))


@app.get("/music/status")
def spotify_status():
    return render_template("spotify.html", ding=get_kv("ding") == "1", ringing=get_kv("ring_off") != "1", ready=bool(SPOTIFY_ID and SPOTIFY_SECRET), on=bool(get_kv("sp_refresh")), pausing=get_kv("sp_off") != "1", error=get_kv("sp_error"))


@app.get("/music/connect")
def spotify_connect():
    if not (SPOTIFY_ID and SPOTIFY_SECRET):
        return back("Spotify is not set up on the server yet.")
    state = os.urandom(16).hex()
    set_kv("sp_state", state)
    return redirect("https://accounts.spotify.com/authorize?" + urlencode(dict(client_id=SPOTIFY_ID, response_type="code", redirect_uri=f"{ROOT_URL}/music/callback", scope=SPOTIFY_SCOPE, state=state)))


@app.get("/music/callback")
def spotify_back():
    state, done = get_kv("sp_state"), lambda ok, text: render_template("gdone.html", ok=ok, text=text, title="Spotify is connected" if ok else "Spotify is not connected")
    set_kv("sp_state", "")
    if not state or not hmac.compare_digest(state.encode(), request.args.get("state", "").encode()):
        return done(False, "This sign-in has expired. Go back to RingAt and try again.")
    if not request.args.get("code"):
        return done(False, "Nothing changed, because permission was not given.")
    try:
        spotify_token(grant_type="authorization_code", code=request.args["code"], redirect_uri=f"{ROOT_URL}/music/callback")
        spotify("GET", "")                    # finds out now if this account may not use it
    except MusicError as e:
        set_kv("sp_refresh", "")
        return done(False, str(e))
    set_kv("sp_error", ""); set_kv("sp_paused", ""); set_kv("sp_off", "")
    return done(True, "Your music will pause when a lead picks up and start again when the call ends.")


@app.post("/music/<action>")
def spotify_action(action):
    if action == "ding":
        set_kv("ding", "" if get_kv("ding") == "1" else "1")
        return back("Saved.")
    if action == "ringing":
        set_kv("ring_off", "" if get_kv("ring_off") == "1" else "1")
        return back("Saved.")
    if action == "toggle":
        set_kv("sp_off", "" if get_kv("sp_off") == "1" else "1")
        music_soon()
        return back("Saved.")
    if action == "disconnect":
        for k in ("sp_refresh", "sp_error", "sp_paused"):
            set_kv(k, "")
        spotify_pass.update(token="", until=0.0)
        return back("Spotify is disconnected.")
    if action == "test":
        if not get_kv("sp_refresh"):
            return back("Connect Spotify first.")
        spotify_seen.clear()
        if talking():
            return back("You are on a call. Try this afterwards.")
        with music_lock:
            try:
                if not pause_music():
                    return back("Nothing is playing on Spotify. Start a song, then test again.")
                time.sleep(3)
                play_music()
                set_kv("sp_error", "")
            except MusicError as e:
                set_kv("sp_error", str(e))
                return back(str(e))
        return back("It works. Your music paused for 3 seconds and started again.")
    abort(404)


PER_PAGE = 50
SORTS = {"added": "l.id", "name": "l.name='', l.name collate nocase, l.id", "company": "l.company='', l.company collate nocase, l.name collate nocase, l.id", "recent": "last_at is null, last_at desc, l.id", "most": "times desc, l.id", "least": "times, l.id"}


def contact_filter(a):
    where, args = "1=1", []
    if a.get("list", "").isdigit():
        where += " and l.list_id=?"; args.append(int(a["list"]))
    elif re.fullmatch(r"c\d+", a.get("list", "")):       # a campaign with picked contacts
        where += " and l.id in (select lead_id from campaign_leads where campaign_id=?)"; args.append(int(a["list"][1:]))
    text = a.get("q", "").strip()
    if text:
        like = "%" + re.sub(r"([%_\\])", r"\\\1", text) + "%"
        where += " and (l.name like ? escape '\\' or l.company like ? escape '\\'"; args += [like, like]
        digits = re.sub(r"\D", "", text)
        if len(digits) >= 3:
            where += " or l.phone like ?"; args.append(f"%{digits}%")
        where += ")"
    return where, args


@app.get("/contacts/ids")
def contact_ids():
    where, args = contact_filter(request.args)
    return [r["id"] for r in q(f"select l.id from leads l where {where}", *args)]


@app.get("/contacts")
def contacts():
    """Call counts go by phone number, so history survives deleting a list and uploading it again."""
    a = request.args
    where, args = contact_filter(a)
    page = max(1, int(a["page"])) if a.get("page", "").isdigit() else 1
    total = one(f"select count(*) n from leads l where {where}", *args)["n"]
    page = min(page, max(1, -(-total // PER_PAGE)))
    rows = q(f"""select l.*, s.name list_name,
        (select count(*) from calls c where c.phone=l.phone and c.outcome!='failed') times,
        (select max(at) from calls c where c.phone=l.phone and c.outcome!='failed') last_at
        from leads l join lists s on s.id=l.list_id where {where} order by {SORTS.get(a.get("sort"), "l.id")} limit ? offset ?""",
        *args, PER_PAGE, (page - 1) * PER_PAGE)
    return render_template("contacts.html", rows=rows, total=total, page=page, first=(page - 1) * PER_PAGE + 1,
                           last=(page - 1) * PER_PAGE + len(rows), filtered=bool(where != "1=1"))


def file_details(lead):
    """Everything the uploaded file says about this person, extra columns included: [(heading, value)]."""
    f = one("select data from list_files where list_id=?", lead["list_id"])
    try:
        rows = from_headings(parse_csv(f["data"])) if f else []
    except csv.Error:
        rows = []
    at = find_columns(rows[0])["phone"] if rows else None
    for r in rows[1:] if at is not None else []:
        if at < len(r) and norm_phone(r[at]) == lead["phone"]:
            return [(h.strip() or "No heading", v.strip()) for h, v in zip(rows[0], r) if v.strip()]
    return []


def other_details(lead, state=False):
    """The columns of the file, without the ones that say the same as the contact's name, company, phone (and state, unless state=True)."""
    rows, name = file_details(lead), lead["name"].lower()
    same = {"phone": lambda v: norm_phone(v) == lead["phone"], "name": lambda v: v.lower() == name, "first": lambda v: v.lower() in name, "last": lambda v: v.lower() in name,
            "company": lambda v: v == lead["company"], "state": lambda v: not state and norm_state(v) == lead["state"], "consent": lambda v: True}
    hide = {at for k, at in find_columns([h for h, _ in rows]).items() if at is not None and same[k](rows[at][1])}
    return [r for n, r in enumerate(rows) if n not in hide]


# ---------- the order of the contact information: one order for everyone, in the pop-up and on the call screen ----------
def info_order():
    return json.loads(get_kv("info_order") or "[]")


def in_order(rows):
    """[(heading, value)] in the order you dragged them to, each with its key: [(key, heading, value)]. Headings you never moved come last, as they are in the file."""
    seen, out, order = {}, [], {k: n for n, k in enumerate(info_order())}
    for h, v in rows:
        k = " ".join(h.lower().split())[:200]
        seen[k] = seen.get(k, 0) + 1
        out.append((k if seen[k] == 1 else f"{k} #{seen[k]}", h, v))
    return sorted(out, key=lambda r: order.get(r[0], len(order)))


@app.post("/contacts/order")
def save_info_order():
    """Only what this contact has is sent. Headings from other lists keep their place, after the one they came after."""
    new = list(dict.fromkeys(k[:210] for k in request.form.getlist("k") if k))[:500]
    if not new:
        abort(400)
    with lock:
        old = info_order()
        for n, k in enumerate(old):
            if k not in new:
                new.insert(new.index(old[n - 1]) + 1 if n else 0, k)
        set_kv("info_order", json.dumps(new[:2000]))
    return "", 204


call_info = {"key": None, "rows": []}          # the call screen asks every second, so the file is only read once for each person


def info_on_call(c):
    """Every column of the uploaded file for the person on this call, except what the call screen already shows."""
    lead = one("select d.*, l.created from leads d join lists l on l.id=d.list_id where d.id=?", c["lead_id"]) if c and c["lead_id"] else None
    if not lead:
        return []
    key = (lead["id"], lead["list_id"], lead["created"])
    if call_info["key"] != key:
        rows = other_details(lead)
        call_info.update(key=key, rows=rows)
    return in_order(call_info["rows"])


@app.get("/contacts/<int:i>")
def profile(i):
    l = one("select d.*, s.name list_name from leads d left join lists s on s.id=d.list_id where d.id=?", i)
    if not l:
        abort(404)
    calls = q("""select c.*, coalesce(nullif(s.title,''), t.name) campaign from calls c left join sessions s on s.id=c.session_id
                 left join lists t on t.id=s.list_id where c.phone=? order by c.at desc, c.id desc""", l["phone"])
    placed = [c for c in calls if c["outcome"] != "failed"]
    results = {}
    for c in placed:
        results[c["outcome"]] = results.get(c["outcome"], 0) + 1
    back_ = q("select * from callbacks where phone=? order by at desc, id desc", l["phone"])
    events = sorted([dict(c) | {"kind": "call"} for c in calls] + [dict(b) | {"kind": "back"} for b in back_], key=lambda e: -e["at"])
    camps = q("""select coalesce(nullif(name,''), (select name from lists where id=list_id)) name from schedules
                 where (picked=0 and list_id=?) or (picked=1 and id in (select campaign_id from campaign_leads where lead_id=?)) order by name""", l["list_id"], i)
    more = other_details(l, True)
    top = [("Name", l["name"]), ("Company", l["company"]), ("Phone", tel(l["phone"]))] + ([("State", l["state"])] if l["state"] and not any(norm_state(v) == l["state"] for h, v in more) else [])
    return render_template("profile.html", l=l, note=contact_note(l["phone"]), details=in_order(top + more), events=events, placed=len(placed), results=sorted(results.items(), key=lambda x: -x[1]),
        talk=sum(c["duration"] for c in placed if c["outcome"] != "voicemail"), long=sum(c["duration"] >= CONVERSATION and c["outcome"] != "voicemail" for c in placed),
        first=placed[-1]["at"] if placed else None, last=placed[0]["at"] if placed else None, back=len(back_), camps=[c["name"] for c in camps], pipes=q("select p.name pipeline, s.name stage from cards c join pipelines p on p.id=c.pipeline_id join stages s on s.id=c.stage_id where c.phone=? order by p.id", l["phone"]),
        blocked=bool(one("select 1 from dnc where phone=?", l["phone"])), others=q("select s.name from leads d join lists s on s.id=d.list_id where d.phone=? and d.id!=?", l["phone"], i))


@app.post("/contacts/delete")
def delete_contacts():
    """Delete the contacts you ticked. Their calls stay in the log and in Reporting, and a do-not-call number stays blocked."""
    ids = {int(x) for x in request.form.get("ids", "").split(",") if x.isdigit()}
    with lock:
        people = [l for l in q("select id, list_id, phone, name from leads") if l["id"] in ids]
        if not people:
            return back("Not deleted. Those contacts are already gone." if ids else "Tick at least one contact first.")
        s = live_session()
        c = one("select * from calls where session_id=? order by id desc limit 1", s["id"]) if s else None
        if c and c["lead_id"] in ids and (not c["ended"] or unmarked(s, c)):
            return back("Not deleted. One of them is the person you are calling right now. Finish that call first.")
        for k in q("select * from schedules where locked>0"):
            inside = {r["lead_id"] for r in q("select lead_id from campaign_leads where campaign_id=?", k["id"])}
            if locked(k) and any(l["id"] in inside if k["picked"] else l["list_id"] == k["list_id"] for l in people):
                return back("Not deleted. A locked campaign is going to call " + ("this contact. " if len(people) == 1 else "some of these contacts. ") + lock_message(k))
        gone = [(l["id"],) for l in people]
        many("update calls set lead_id=-lead_id where lead_id=?", gone)           # ids get used again, so old calls must not point at a new person
        many("delete from campaign_leads where lead_id=?", gone)
        many("delete from leads where id=?", gone)
        many("delete from cards where phone=?1 and not exists (select 1 from leads where phone=?1)", [(l["phone"],) for l in people])
    who = people[0]["name"] or "1 contact"
    return back(f"Deleted {who if len(people) == 1 else plural(len(people))}. Past calls still count in Reporting.")


def contact_note(phone):
    row = one("select note from contact_notes where phone=?", phone)
    return row["note"] if row else ""


@app.post("/notes/<kind>/<int:i>")
def save_note(kind, i):
    """kind: contact (kept with the phone number, so every list shares it), call, or callback."""
    text = request.form.get("note", "").replace("\r\n", "\n").strip()[:5000]
    if kind == "contact":
        l = one("select phone from leads where id=?", i)
        if not l:
            abort(404)
        if text:
            q("insert or replace into contact_notes values(?,?,?)", l["phone"], text, time.time())
        else:
            q("delete from contact_notes where phone=?", l["phone"])
    elif kind in ("call", "callback"):
        table = {"call": "calls", "callback": "callbacks"}[kind]
        if not one(f"select 1 from {table} where id=?", i):
            abort(404)
        q(f"update {table} set note=? where id=?", text, i)
    else:
        abort(404)
    return "", 204


@app.template_filter("worktime")
def worktime(sec):
    h, m = divmod(sec // 60, 60)
    return (f"{h} hr " if h else "") + f"{m} min"


@app.template_filter("talktime")
def talktime(sec):
    return (f"{sec // 60} min " if sec >= 60 else "") + f"{sec % 60} sec"


@app.get("/contacts/<int:i>/history")
def history(i):
    l = one("select * from leads where id=?", i)
    if not l:
        abort(404)
    return render_template("history.html", l=l, calls=q("select * from calls where phone=? order by at desc, id desc", l["phone"]))


def lock_marks():
    """Which campaigns are locked or open now, so the page notices when that changes."""
    return " ".join(f"{c['id']}:{locked(c):.0f}:{int(lock_open(c))}" for c in q("select * from schedules where locked>0 or opened>0 order by id"))


@app.get("/live")
def live():
    d = live_data()
    return {"locks": lock_marks(), "live": render_template("live.html", **d), "sess": render_template("recent.html", **d) if d["copy"] else "", "recent": render_template("recent.html", **d), "missed": render_template("missed.html", **d), "next": render_template("next.html", **d), "goals": render_template("goals.html", **d)}


@app.post("/settings")
def save_settings():
    f, new = request.form, {}
    new_tz = SERVER_VALUES["DEFAULT_TZ"] if f.get("reset") else f.get("tz")
    if new_tz != DEFAULT_TZ and new_tz in ZONES + [SERVER_VALUES["DEFAULT_TZ"]]:      # a new time zone would move the goals
        with lock:
            if goals_locked():
                return back("Not saved. The time zone cannot change yet. " + goal_lock_message())
    if f.get("reset"):
        q("delete from kv where k like 'set!_%' escape '!'")
        load_settings()
        return back("Settings are back to their defaults.")
    names = {"hour_start": "Start calling", "hour_end": "Stop calling", "ring": "Ring each lead for",
             "wrap": "Time to mark a result", "again": "Wait before calling your mobile again"}
    for k, (_, low, high) in LIMITS.items():
        v = f.get(k, "").strip()
        if not re.fullmatch(r"\d{1,4}", v) or not low <= int(v) <= high:
            return back(f"Not saved. {names[k]} must be a whole number from {low} to {high}.")
        new[k] = str(int(v))
    if int(new["hour_start"]) >= int(new["hour_end"]):
        return back("Not saved. The stop time has to be later than the start time.")
    if f.get("tz") not in ZONES + [DEFAULT_TZ]:
        return back("Not saved. Pick a time zone from the list.")
    with lock:
        for k, v in (new | {"tz": f["tz"]}).items():
            set_kv("set_" + k, v)
        load_settings()
    return back("Settings saved.")


@app.post("/mode/<name>")
def switch_mode(name):
    """Pressing a switch flips it. Turning one off turns the other on, so one is always on and never both."""
    if name not in MODES:
        abort(404)
    new = name if dial_mode() != name else next(m for m in MODES if m != name)
    set_kv("mode", new)
    s = live_session()
    return back(f"{MODES[new]} is on." + (f" The session running now stays on {MODES[s['mode']]}." if s and s["mode"] != new else ""))


def disposition_named(name):
    return next((d for d in dispositions() if d["name"] == name), None)


@app.post("/dispositions")
def add_disposition():
    name = " ".join(request.form.get("name", "").split())
    own = json.loads(get_kv("disp_own") or "[]")
    if not re.fullmatch(r"[^\W_][\w &'/,.\-]{0,29}", name):
        return back("Not added. Use up to 30 letters, numbers and spaces for the name.")
    if name.lower() in RESERVED | {d["name"].lower() for d in own}:
        return back(f"Not added. {label(name)} is already used.")
    if len(own) >= MAX_CUSTOM:
        return back(f"Not added. You can have up to {MAX_CUSTOM} of your own. Delete one first.")
    set_kv("disp_own", json.dumps(own + [{"name": name}]))
    return back(f"{label(name)} added.")


@app.post("/dispositions/<action>")
def change_disposition(action):
    name = request.form.get("name", "")
    d = disposition_named(name)
    off = json.loads(get_kv("disp_off") or "[]")
    if not d or action not in ("toggle", "delete"):
        return back("That disposition no longer exists.")
    if d["on"] and len([x for x in dispositions() if x["on"] and x["name"] != "do not call"]) == 1 and name != "do not call":
        return back("Keep at least one besides Do not call, so there is a way to mark a normal call.")
    if action == "delete":
        if not d["own"]:
            return back("Standard dispositions can be turned off, but not deleted.")
        set_kv("disp_own", json.dumps([x for x in json.loads(get_kv("disp_own")) if x["name"] != name]))
        set_kv("disp_off", json.dumps([x for x in off if x != name]))
        q("delete from rules where outcome=?", name)
        return back(f"{label(name)} deleted. Past calls keep it.")
    if name == "do not call":
        return back("Do not call has to stay on, so you can always honor that request.")
    set_kv("disp_off", json.dumps([x for x in off if x != name] if not d["on"] else off + [name]))
    return back()


# ---------- accountability settings ----------
def acct():
    p = get_kv("acct_phone")
    return dict(phone=p, on=get_kv("acct_on") == "1", ok=bool(p) and get_kv("acct_ok") == p)


@app.post("/accountability")
def save_acct():
    p = norm_phone(request.form.get("phone"))
    if not p:
        return back("Enter a 10-digit US or Canada mobile number.")
    if p == FROM:
        return back("That is your Twilio number. Enter the mobile phone that should ring.")
    if problems():
        return back("Finish setup first: " + ", ".join(problems()))
    if CUSTOMER and CUSTOMER.stopped():
        return back("Not called. " + CUSTOMER.stopped())
    if p == get_kv("acct_phone") == get_kv("acct_ok"):
        return back("That number is already saved and confirmed.")
    if time.time() - float(get_kv("acct_asked") or 0) < 60:
        return back("A confirmation call just went out. Wait a minute before asking for another.")
    set_kv("acct_phone", p); set_kv("acct_ok", ""); set_kv("acct_asked", str(time.time()))
    set_kv("acct_code", os.urandom(8).hex())
    try:
        client.calls.create(to=p, from_=FROM, url=f"{PUBLIC_URL}/twiml/confirm?n={get_kv('acct_code')}", timeout=30)
    except Exception as e:
        set_kv("acct_asked", "0")
        return back(f"Number saved, but Twilio could not call it: {getattr(e, 'msg', e)}")
    return back("Calling that phone now. Answer it and press 1 to confirm.")


@app.get("/accountability")
def acct_page():
    return render_template("mobile.html", acct=acct(), set=settings())


@app.post("/accountability/toggle")
def toggle_acct():
    on = get_kv("acct_on") != "1"
    if on and not acct()["ok"]:
        return back("Save a number and confirm it by phone first.")
    set_kv("acct_on", "1" if on else "0")
    return back("Mobile calls are on." if on else "Mobile calls are off.")


# ---------- dial goals: reach a number of dials by a time of day, or money goes to charity ----------
PLEDGE_KEY = E("PLEDGE_API_KEY", "").strip()
PLEDGE_TEST = E("PLEDGE_SANDBOX", "no").lower() == "yes"        # Pledge's practice system: nothing is charged
PLEDGE_API = "https://api-staging.pledge.to/v1" if PLEDGE_TEST else "https://api.pledge.to/v1"
MAX_GOALS, MAX_DOLLARS = 12, 500
# Well-known US charities to pick from. Picking one searches Pledge for that name, because only Pledge knows its id.
POPULAR = {"Food and housing": ["Feeding America", "Meals on Wheels America", "Habitat for Humanity", "Salvation Army", "United Way"],
           "Health": ["St. Jude Children's Research Hospital", "American Cancer Society", "American Heart Association", "Alzheimer's Association"],
           "Kids": ["Make-A-Wish", "Boys & Girls Clubs of America", "Big Brothers Big Sisters of America", "Save the Children"],
           "Disasters and emergencies": ["American Red Cross", "Direct Relief", "Doctors Without Borders", "World Central Kitchen"],
           "Animals and nature": ["ASPCA", "Best Friends Animal Society", "World Wildlife Fund", "The Nature Conservancy"],
           "Veterans": ["Fisher House Foundation", "Wounded Warrior Project"],
           "Poverty around the world": ["UNICEF USA", "GiveDirectly", "charity: water"]}
GOAL_LATE = 600               # seconds: if RingAt was down when a goal was due, and for this long after, the goal does not count
DAY_NAMES = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
pay_lock = threading.Lock()


class PledgeError(Exception):
    """how: 'retry' it never arrived, 'failed' Pledge said no, 'unsure' it may have gone through, so never send it again by itself."""
    def __init__(self, text, how):
        super().__init__(text)
        self.how = how


def pledge(method, path, **k):
    if not PLEDGE_KEY:
        raise PledgeError("Pledge is not connected. Add PLEDGE_API_KEY on your server.", "failed")
    try:
        r = requests.request(method, PLEDGE_API + path, headers={"Authorization": f"Bearer {PLEDGE_KEY}"}, timeout=20, allow_redirects=False, **k)
    except requests.ConnectTimeout:
        raise PledgeError("Pledge could not be reached.", "retry")
    except requests.RequestException:
        raise PledgeError("The connection to Pledge dropped before it answered.", "unsure")
    if r.status_code == 429:
        raise PledgeError("Pledge is busy.", "retry")
    if r.status_code >= 500:
        raise PledgeError("Pledge had a problem and did not say if it went through.", "unsure")
    if r.status_code in (401, 403):
        raise PledgeError("Pledge did not accept the API key.", "failed")
    if not 200 <= r.status_code < 300:
        raise PledgeError(f"Pledge said no (error {r.status_code}): {r.text[:200]}", "failed")
    try:
        return r.json()
    except ValueError:
        return {}


@app.template_filter("money")
def money(cents):
    return f"${cents // 100:,}" + (f".{cents % 100:02}" if cents % 100 else "")


def goal_today(now):
    return datetime.fromtimestamp(now, ZoneInfo(DEFAULT_TZ)).date()


def goal_time(day, at):
    h, m = map(int, at.split(":"))
    d = Date.fromisoformat(day)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ZoneInfo(DEFAULT_TZ)).timestamp()


def dials_on(day, until):
    """Dials that day before a time, counted the way Reporting counts them."""
    return one("select count(*) n from calls where at>=? and at<? and outcome!='failed'", goal_time(day, "00:00"), until)["n"]


def plan_goals(now=None):
    """Put today's goals in place, except any whose time has passed. Goals already decided today stay as they are."""
    now = time.time() if now is None else now
    day = goal_today(now)
    q("delete from goal_days where day=? and result=''", day.isoformat())
    if get_kv("goal_on") == "1" and str(day.weekday()) in goal_days():
        for g in q("select * from goals"):
            if goal_time(day.isoformat(), g["at"]) > now:
                q("insert or ignore into goal_days(day,at,dials,cents) values(?,?,?,?)", day.isoformat(), g["at"], g["dials"], g["cents"])
    set_kv("goal_planned", day.isoformat())


def goal_days():
    return get_kv("goal_days") or "01234"


def goal_lock(now=None, if_on=False):
    """While Dial goals are on, nothing about them can change from midnight until the last goal of the day has been decided.
    Returns (locked, when that flips next). Days without goals are open. if_on: how it would be if it were turned on now."""
    now = time.time() if now is None else now
    day, times = goal_today(now), [g["at"] for g in q("select at from goals")]
    if not (if_on or get_kv("goal_on") == "1") or not times:
        return False, 0
    if not if_on and get_kv("goal_planned") == day.isoformat():
        left = [g["at"] for g in q("select at from goal_days where day=? and result=''", day.isoformat())]
    else:
        left = [t for t in times if str(day.weekday()) in goal_days() and goal_time(day.isoformat(), t) > now]
    if left:
        return True, goal_time(day.isoformat(), max(left))
    return False, next((goal_time((day + timedelta(days=n)).isoformat(), "00:00") for n in range(1, 8) if str((day.weekday() + n) % 7) in goal_days()), 0)


def goals_locked():
    """For anything that would change the goals. First decides any goal that is due, so its last seconds are no way out."""
    check_goals()
    return goal_lock()[0]


def goal_lock_message():
    return f"Your dial goals are locked until your last goal today, at {timeofday(goal_lock()[1])}. After that, you can change them until midnight."


def donated(when):
    """Cents given or on the way in a month (2026-12) or on a day (2026-12-21). Ones that failed count too, because they can still be sent."""
    return one("select sum(cents) n from goal_days where day like ? and pay in ('waiting','sending','sent','unsure','failed')", when + "%")["n"] or 0


def check_goals(now=None):
    now = time.time() if now is None else now
    if get_kv("goal_on") != "1":
        return
    with lock:
        if get_kv("goal_planned") != goal_today(now).isoformat():
            plan_goals(now)
        for g in q("select * from goal_days where result='' order by day, at"):
            due_at = goal_time(g["day"], g["at"])
            if now < due_at:
                continue
            made, pay = dials_on(g["day"], due_at), ""
            result = "met" if made >= g["dials"] else "excused" if now - due_at > GOAL_LATE else "missed"
            if result == "missed":
                over = lambda k, when: int(get_kv(k) or 0) and donated(when) + g["cents"] > int(get_kv(k))
                pay = ("daycap" if over("goal_daycap", g["day"]) else "capped" if over("goal_cap", g["day"][:7]) else "waiting")
            q("update goal_days set result=?, made=?, pay=? where day=? and at=?", result, made, pay, g["day"], g["at"])


def donations_due(now=None):
    return bool(one("select 1 from goal_days where pay='waiting' and tried<?", (time.time() if now is None else now) - 600))


def send_donations():
    if not pay_lock.acquire(blocking=False):
        return
    try:
        for g in q("select * from goal_days where pay='waiting' and tried<? order by day, at", time.time() - 600):
            donate(g)
    finally:
        pay_lock.release()


def donate(g):
    """Send one donation. It is written down as being sent first, so a crash can never send it twice."""
    save = lambda pay, error="", ref="": q("update goal_days set pay=?, error=?, ref=?, tried=? where day=? and at=?", pay, error.replace("Pledge", "The donation service") if CUSTOMER else error, ref, time.time(), g["day"], g["at"])
    ref = f"{g['day']} {g['at']}"
    if CUSTOMER and (why := CUSTOMER.gift(ref, g["cents"])):
        return save("failed" if time.time() - goal_time(g["day"], g["at"]) > 86400 else "waiting", why)
    save("sending")
    try:
        r = pledge("POST", "/donations", json={"organization_id": get_kv("goal_org"), "amount": f"{g['cents'] / 100:.2f}", "email": get_kv("goal_email"),
                   "first_name": get_kv("goal_first"), "last_name": get_kv("goal_last"), "metadata": f"RingAt dial goal {g['day']} {g['at']}"})
        return save("sent", ref=str(r.get("id") or "") if isinstance(r, dict) else "")
    except PledgeError as e:
        how = "failed" if e.how == "retry" and time.time() - goal_time(g["day"], g["at"]) > 86400 else e.how
        if CUSTOMER and how != "unsure":
            CUSTOMER.ungift(ref)
        if how == "retry":
            return save("waiting", str(e))
        save(how, str(e))
    except Exception:
        log.exception("donation failed")
        save("unsure", "Something went wrong while sending it.")
    send_email("RingAt: a donation needs a look", f"The {money(g['cents'])} donation for {g['day']} at {clock(g['at'])} was not confirmed. Open Campaigns to see why.")


def goal_view(now=None):
    """What the Dial goals box on the Campaigns page shows."""
    now = time.time() if now is None else now
    day, on = goal_today(now), get_kv("goal_on") == "1"
    made, saved = dials_on(day.isoformat(), now + 60), q("select * from goals order by at")

    def line(goals, live):
        """Goals in a row. live: count today's dials toward them."""
        out, before = [], 0
        for g in goals:
            due_at, past = goal_time(day.isoformat(), g["at"]), g.get("result", "")
            n = g["made"] if past else dials_on(day.isoformat(), due_at) if now >= due_at else made
            state = past or ("later" if not live else "met" if n >= g["dials"] else "missed" if now >= due_at and not on else "open")
            fill = 100 if state == "met" else max(0, min(100, 100 * (n - before) // (g["dials"] - before))) if live and g["dials"] > before else 0
            out.append(dict(g) | {"state": state, "left": max(0, g["dials"] - n), "due": due_at, "fill": fill})
            before = g["dials"]
        return out
    today = [dict(r) for r in q("select * from goal_days where day=? order by at", day.isoformat())] if on else []
    rows = line(today if on else [dict(g) for g in saved], True)
    same = [(g["at"], g["dials"], g["cents"]) for g in saved] == [(g["at"], g["dials"], g["cents"]) for g in today]
    later = line([dict(g) for g in saved], False) if on and not same else []
    then = next((DAY_NAMES[(day.weekday() + n) % 7] for n in range(1, 8) if str((day.weekday() + n) % 7) in goal_days()), "")
    total = lambda *states: sum(r["cents"] for r in rows if r["state"] in states)
    shut, flip = goal_lock(now)
    would, until = (False, 0) if on else goal_lock(now, if_on=True)
    return dict(would=would, until=until, on=on, locked=shut, flip=flip, flipday=f"{datetime.fromtimestamp(flip - 1, ZoneInfo(DEFAULT_TZ)):%A}" if flip else "", today=DAY_NAMES[day.weekday()], final=max([g["at"] for g in q("select at from goals")], default=""), test=PLEDGE_TEST, made=made, rows=rows, later=later, next=next((r for r in rows if r["state"] == "open"), None), then=then,
                kept=total("met"), risk=total("open"), lost=total("missed"), charity=get_kv("goal_charity") or "charity",
                stuck=q("select * from goal_days where pay in ('failed','unsure') order by day, at"))


def goal_settings():
    rows = q("select * from goals order by at")
    return dict(popular=POPULAR, rows=rows, days=goal_days(), most=sum(r["cents"] for r in rows), cap=int(get_kv("goal_cap") or 0), daycap=int(get_kv("goal_daycap") or 0), missing=donation_missing(), connected=bool(PLEDGE_KEY),
                org=get_kv("goal_org"), first=get_kv("goal_first"), last=get_kv("goal_last"), email=get_kv("goal_email"), month=donated(goal_today(time.time()).isoformat()[:7]))


def donation_missing():
    return [t for ok, t in [(PLEDGE_KEY, "donations are not ready yet, ask the person who added you" if CUSTOMER else "connect Pledge (PLEDGE_API_KEY on your server)"), (get_kv("goal_org"), "choose a charity"),
                            (get_kv("goal_first") and get_kv("goal_last") and get_kv("goal_email"), "enter your name and email")] if not ok]


def read_cents(v, high):
    """'$7.50' to 750. None unless it is from 1 dollar to `high` dollars."""
    v = v.strip().lstrip("$").replace(",", "")
    if not re.fullmatch(r"\d{1,6}(\.\d{1,2})?", v):
        return None
    whole, _, part = v.partition(".")
    cents = int(whole) * 100 + int((part + "00")[:2])
    return cents if 100 <= cents <= high * 100 else None


def goal_person(f):
    return [" ".join(f.get(k, "").split())[:100] for k in ("first", "last", "email")]


def good_email(v):
    return re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v)


@app.get("/goals/settings")
def goal_settings_page():
    return render_template("goal_settings.html", goals=goal_view(), gset=goal_settings(), now=time.time(), days="Mon Tue Wed Thu Fri Sat Sun".split())


@app.post("/goals")
def save_goals():
    f = request.form
    with lock:
        shut = goals_locked()
    if shut and not f.getlist("days"):      # locked: the page only sends your name and email
        first, last, email = goal_person(f)
        if (email and not good_email(email)) or not (first and last and email):
            return back("Not saved. Check your name and email.")
        for k, v in dict(first=first, last=last, email=email).items():
            set_kv("goal_" + k, v)
        return back("Your details are saved.")
    if shut:
        return back("Not saved. " + goal_lock_message())
    days = "".join(d for d in "0123456" if d in f.getlist("days"))
    if not days:
        return back("Not saved. Pick at least one day.")
    caps = {}
    for k, name in (("daycap", "daily"), ("cap", "monthly")):
        v = f.get(k, "").strip()
        if v and not read_cents(v, 100000):
            return back(f"Not saved. The {name} limit must be at least $1, or empty for no limit.")
        caps[k] = read_cents(v, 100000) if v else 0
    if caps["cap"] and caps["daycap"] > caps["cap"]:
        return back("Not saved. The daily limit cannot be more than the monthly limit.")
    first, last, email = goal_person(f)
    if email and not good_email(email):
        return back("Not saved. Check the email address.")
    if get_kv("goal_on") == "1" and not (first and last and email):
        return back("Not saved. Donations need your name and email.")
    with lock:
        if goals_locked():
            return back("Not saved. " + goal_lock_message())
        changed = goal_days() != days
        for k, v in dict(days=days, cap=str(caps["cap"] or ""), daycap=str(caps["daycap"] or ""), first=first, last=last, email=email).items():
            set_kv("goal_" + k, v)
    return back("Saved." + (" The new days start tomorrow." if changed and get_kv("goal_on") == "1" else ""))


@app.post("/goals/add")
def add_goal():
    """The Add button on one goal. old: the time it was saved under before, when it is being changed."""
    f = request.form
    at, dials, cents, old = f.get("at", ""), f.get("dials", ""), read_cents(f.get("amount", ""), MAX_DOLLARS), f.get("old", "")
    no = lambda text: {"ok": False, "text": "Not added. " + text}
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at) or at == "00:00":
        return no("Every goal needs a time.")
    if not re.fullmatch(r"\d{1,5}", dials) or not int(dials):
        return no(f"Enter how many dials you need by {clock(at)}.")
    if not cents:
        return no(f"The amount for {clock(at)} must be from $1 to ${MAX_DOLLARS}.")
    with lock:
        if goals_locked():
            return no(goal_lock_message())
        others = {g["at"]: g["dials"] for g in q("select * from goals where at!=?", old)}
        if at in others:
            return no(f"You already have a goal at {clock(at)}.")
        if len(others) >= MAX_GOALS:
            return no(f"You can have up to {MAX_GOALS} goals.")
        for t, n in others.items():
            if (t < at and n >= int(dials)) or (t > at and n <= int(dials)):
                first, last = sorted((t, at))
                return no(f"Dials add up over the day, so {clock(last)} needs more dials than {clock(first)}.")
        q("delete from goals where at=?", old)
        q("insert into goals values(?,?,?)", at, int(dials), cents)
    return {"ok": True, "text": f"{clock(at)} is {'updated' if old else 'added'}. See it at the top of Campaigns." + (" It starts tomorrow." if get_kv("goal_on") == "1" else " Dial goals is off, so nothing will be charged.")}


@app.post("/goals/remove")
def remove_goal():
    at = request.form.get("at", "")
    with lock:
        if goals_locked():
            return {"ok": False, "text": "Not removed. " + goal_lock_message()}
        if get_kv("goal_on") == "1" and not one("select 1 from goals where at!=?", at):
            return {"ok": False, "text": "Not removed. Turn Dial goals off before you remove your last goal."}
        q("delete from goals where at=?", at)
    return {"ok": True, "text": "Removed." + (" It is gone starting tomorrow." if get_kv("goal_on") == "1" else "")}


@app.post("/goals/toggle")
def toggle_goals():
    on = get_kv("goal_on") != "1"
    if on and not one("select 1 from goals"):
        return back("Add at least one goal first.")
    if on and donation_missing():
        return back("Not turned on yet. First: " + ", ".join(donation_missing()) + ".")
    with lock:
        if not on and goals_locked():
            return back("Still on. " + goal_lock_message())
        set_kv("goal_on", "1" if on else "0")
        plan_goals()
        shut = goal_lock()[0]
    return back("Dial goals are on. " + ("Pledge's test system is on, so nothing is charged." if PLEDGE_TEST else "A goal you miss from now on costs you money.") + (" " + goal_lock_message() if shut else "") if on else "Dial goals are off.")


@app.get("/goals/charities")
def find_charities():
    name = request.args.get("q", "").strip()
    if len(name) < 2:
        return render_template("charities.html", error="Type the charity's name first.", found=[])
    try:
        r = pledge("GET", "/organizations", params={"q": name})
    except PledgeError as e:
        return render_template("charities.html", error=str(e), found=[])
    found = r if isinstance(r, list) else r.get("results") or r.get("data") or []
    return render_template("charities.html", error="", found=[o for o in found if isinstance(o, dict) and o.get("id") and o.get("name")][:10])


@app.post("/goals/charity")
def choose_charity():
    org, name = request.form.get("id", ""), " ".join(request.form.get("name", "").split())[:120]
    if not re.fullmatch(r"[\w-]{1,80}", org) or not name:
        return back("Not saved. Search for the charity again.")
    set_kv("goal_org", org); set_kv("goal_charity", name)
    return back(f"Your donations go to {name}.")


@app.post("/goals/donation/<action>")
def fix_donation(action):
    """For a donation that failed or may not have gone through: send it again, or mark it as handled."""
    if action not in ("send", "done"):
        abort(404)
    with pay_lock:
        g = one("select * from goal_days where day=? and at=? and pay in ('failed','unsure')", request.form.get("day"), request.form.get("at"))
        if not g:
            return back("That donation is already taken care of.")
        if action == "done":
            q("update goal_days set pay='settled', error='' where day=? and at=?", g["day"], g["at"])
            return back("Marked as taken care of.")
        donate(g)
    g = one("select * from goal_days where day=? and at=?", g["day"], g["at"])
    return back("Donation sent." if g["pay"] == "sent" else "RingAt will try again in 10 minutes." if g["pay"] == "waiting" else f"Not confirmed. {g['error']}")


@app.post("/twiml/confirm")
@twilio_only
def confirm_phone():
    n = request.args.get("n", "")
    if not n or n != get_kv("acct_code"):
        return bye("This request has expired.")
    if request.form.get("Digits") == "1":
        set_kv("acct_ok", get_kv("acct_phone")); set_kv("acct_on", "1"); set_kv("acct_code", "")
        return bye("Confirmed. Goodbye.")
    if request.form.get("Digits"):
        return bye("Not confirmed. You will not get these calls.")
    r = VoiceResponse()
    g = Gather(num_digits=1, timeout=12, action=f"/twiml/confirm?n={n}", finish_on_key="")
    g.say("This phone was added to Ring At, a sales dialer. When a dialing session starts, it will call this phone again and again until the session is done. You cannot cancel a session from this phone. "
          "Press 1 to agree. To refuse, press 2 or hang up.")
    r.append(g)
    r.hangup()
    return twiml(r)


# ---------- phone number pages ----------
TOLL_FREE = ("800", "888", "877", "866", "855", "844", "833")
REGISTRATIONS = {   # Twilio's fixed policy ids
    "shaken": ("SHAKEN/STIR", "RN7a97559effdf62d00f4298208492a5ea"),
    "integrity": ("Voice Integrity", "RN5b3660f9598883b1df4e77f77acefba0"),
    "cnam": ("CNAM", "RNf3db3cd1fe25fcfd3c3ded065c8fea53")}
REG_STATUS = {"twilio-approved": "Twilio Approved", "in-review": "In Review", "pending-review": "Pending Review", "draft": "Draft", "twilio-rejected": "Twilio Rejected"}   # Twilio's own words
REVIEW_TIME = {   # from Twilio's documentation
    "profile": "Twilio usually takes 24 to 48 hours.", "shaken": "Twilio usually takes up to 72 hours.", "integrity": "Twilio usually takes 24 to 48 business hours.",
    "cnam": "Twilio does not give a review time for this one. Once approved, your name can take 48 to 72 hours to show."}
SHOW_AS = {"business_type": "Business type", "business_industry": "Business industry", "business_regions_of_operation": "Business regions of operations", "use_case": "Use case",
           "business_employee_count": "Business employee count", "average_business_day_call_volume": "Average business day call volume", "notes": "Notes", "cnam_display_name": "CNAM display name"}
USE_CASES = {   # every use case Twilio accepts for Voice Integrity, spelled its way
    "Sales calls": ("Telemarketing", "Lead Generation", "Lead Management", "Lead Nurturing", "Lead Alerts", "Lead Distribution", "Outbound Dialer",
                    "Appointment Scheduling", "Appointment Reminders", "Marketing Events", "Customer Support"),
    "Everything else": ("Abandoned Cart", "Asset Management", "Automated Support", "Call Tracking", "Click to Call", "Contact Tracing", "Contactless Delivery",
                        "Dating/Social", "Delivery Notifications", "Distance Learning", "Emergency Notifications", "Employee Notifications", "Exam Proctoring",
                        "Field Notifications", "First Responder", "Fraud Alerts", "Group Messaging", "Identify & Verification", "Intelligent Routing", "Mass Alerts",
                        "Meetings/Collaboration", "Order Notifications", "Pharmacy", "Phone System", "Purchase Confirmation", "Remote appointments", "Rewards Program",
                        "Self-Service", "Service Alerts", "Shift Management", "Survey/Research", "Telehealth", "Therapy (Individual+Group)", "Tutoring")}


@app.template_filter("tel")
def tel(p):
    return f"({p[2:5]}) {p[5:8]}-{p[8:]}" if p and re.fullmatch(r"\+1\d{10}", p) else p


def number_stats():
    now, out = time.time(), []
    names = {r["phone"]: [] for r in q("select phone from numbers")}
    for r in q("select p.phone, o.name from pool_numbers p join pools o on o.id=p.pool_id"):
        names.get(r["phone"], []).append(r["name"])
    def rate(phone, a, b):
        r = one("""select count(*) n, sum(answered=1 and outcome!='voicemail') y from calls where at>? and at<=? and outcome!='failed'
                   and (from_phone=? or (from_phone='' and ?=?))""", a, b, phone, phone, FROM)
        return r["n"], round(100 * (r["y"] or 0) / r["n"]) if r["n"] else None
    for n in q("select * from numbers order by phone!=?, phone", FROM):
        week, pct = rate(n["phone"], now - 7 * 86400, now)
        before, old = rate(n["phone"], now - 14 * 86400, now - 7 * 86400)
        out.append(dict(n) | dict(state=number_state(n["phone"]), pools=names[n["phone"]], main=n["phone"] == FROM, day=rate(n["phone"], now - 86400, now)[0],
                                  week=week, pct=pct, dropped=week >= 30 and before >= 30 and old and pct <= old * 0.6))
    return out


@app.get("/numbers")
def numbers_page():
    error = sync_numbers() if client else "Finish setting up Twilio first."
    pools = [dict(p) | {"phones": {r["phone"] for r in q("select phone from pool_numbers where pool_id=?", p["id"])}} for p in q("select * from pools order by name")]
    return render_template("numbers.html", error=error, numbers=number_stats(), pools=pools, default_pool=default_pool(), forward=forward_to(), main=FROM, computer=ON_COMPUTER)


@app.get("/numbers/areas")
def lead_areas():
    """Area codes your leads have most, that you do not own a number in yet."""
    own = {r["phone"][2:5] for r in q("select phone from numbers")}
    rows = q("select substr(phone,3,3) code, count(distinct phone) n from leads group by code order by n desc limit 40")
    return render_template("areas.html", areas=[(r["code"], r["n"], number_state(f"+1{r['code']}5550123")) for r in rows if r["code"] not in own][:8])


@app.get("/numbers/search")
def search_numbers():
    area, state, found, error, price = request.args.get("area", "").strip(), norm_state(request.args.get("state")), [], "", None
    if not re.fullmatch(r"[2-9]\d\d", area) and not state:
        error = "Enter a 3-digit area code or a state."
    else:
        try:
            how = {"area_code": int(area)} if area else {"in_region": state}
            found = [n.phone_number for n in client.available_phone_numbers("US").local.list(voice_enabled=True, limit=12, **how)]
        except Exception as e:
            error = f"Twilio could not search: {getattr(e, 'msg', e)}"
        try:
            prices = client.pricing.v1.phone_numbers.countries("US").fetch().phone_number_prices
            price = next(p["current_price"] for p in prices if p["number_type"] == "local")
        except Exception:
            log.warning("no price from Twilio")
        if CUSTOMER and price:
            price = CUSTOMER.retail(price)
    return render_template("found.html", found=found, error=error, price=price, pools=q("select * from pools order by name"), forward=forward_to())


def use_as_main(phone):
    """Customers choose their main number here. Yours is set on the server."""
    global FROM
    set_kv("main_number", phone)
    FROM = phone or None


@app.post("/numbers/buy")
def buy_number():
    phone = norm_phone(request.form.get("phone"))
    if not phone or not client:
        return back("Pick a number from the search first.")
    with lock:                     # a double click must not buy twice
        if one("select 1 from numbers where phone=?", phone):
            return back(f"You already own {tel(phone)}.")
        if CUSTOMER and (why := CUSTOMER.stopped(5_000_000)):
            return back("Not bought. " + (CUSTOMER.stopped() or "Have at least $5 in your wallet to buy a number. Add money in Settings, under Payments."))
        try:
            n = client.incoming_phone_numbers.create(phone_number=phone, friendly_name="RingAt", voice_url=callback_url(), voice_method="POST")
        except Exception as e:
            log.exception("could not buy number")
            return back(f"Not bought. Twilio said: {getattr(e, 'msg', e)}")
        q("insert or replace into numbers values(?,?,1)", phone, n.sid)
        if CUSTOMER and not FROM:
            use_as_main(phone)
        pool = one("select * from pools where id=?", request.form.get("pool_id", 0))
        if pool:
            q("insert or ignore into pool_numbers values(?,?)", pool["id"], phone)
    return back(f"You bought {tel(phone)}" + (f" and it is in {pool['name']}." if pool else ".") + ("" if CUSTOMER else " Add it to your registrations below before you call from it a lot."))


@app.post("/numbers/<action>")
def change_number(action):
    n = one("select * from numbers where phone=?", norm_phone(request.form.get("phone")) or "")
    if not n:
        return back("That number is not on your Twilio account.")
    if action == "callbacks":
        try:
            client.incoming_phone_numbers(n["sid"]).update(voice_url="" if n["callback"] else callback_url(), voice_method="POST")
        except Exception as e:
            return back(f"Not changed. Twilio said: {getattr(e, 'msg', e)}")
        q("update numbers set callback=? where phone=?", 0 if n["callback"] else 1, n["phone"])
        return back()
    if action == "main" and CUSTOMER:
        use_as_main(n["phone"])
        return back(f"{tel(n['phone'])} is your main number now.")
    if action == "release":
        if n["phone"] == FROM and CUSTOMER and not live_session() and not (other := one("select phone from numbers where phone!=?", FROM)):
            use_as_main("")            # their last one
        elif n["phone"] == FROM and CUSTOMER:
            return back("This is your main number. Make another one your main number first.")
        if n["phone"] == FROM:
            return back("This is your main number, set on the server. Change TWILIO_NUMBER there before giving it up.")
        if live_session():
            return back("Stop the running session first.")
        try:
            client.incoming_phone_numbers(n["sid"]).delete()
        except Exception as e:
            return back(f"Not released. Twilio said: {getattr(e, 'msg', e)}")
        q("delete from numbers where phone=?", n["phone"]); q("delete from pool_numbers where phone=?", n["phone"])
        had = [c["name"] or "A campaign" for c in q("select name from schedules where caller=?", n["phone"])]
        q("update schedules set caller='' where caller=?", n["phone"])
        return back(f"{tel(n['phone'])} released. You are no longer paying for it." + (f" {', '.join(had)} will call from your default instead." if had else ""))
    abort(404)


@app.post("/pools")
@app.post("/pools/<int:i>")
def save_pool(i=0):
    f = request.form
    if i and not one("select 1 from pools where id=?", i):
        return back("That pool no longer exists.")
    if f.get("delete") and i:
        q("delete from pools where id=?", i); q("delete from pool_numbers where pool_id=?", i); q("update schedules set pool_id=0 where pool_id=?", i)
        return back("Pool deleted. Its numbers are still yours.")
    name = " ".join(f.get("name", "").split())[:40]
    phones = [p for p in f.getlist("phones") if one("select 1 from numbers where phone=?", p)]
    if not name:
        return back("Not saved. Give the pool a name.")
    if not phones:
        return back("Not saved. Tick at least one number.")
    with lock:
        if i:
            q("update pools set name=?, match_area=? where id=?", name, int(bool(f.get("match"))), i)
        else:
            i = q("insert into pools(name,match_area) values(?,?)", name, int(bool(f.get("match"))))
        q("delete from pool_numbers where pool_id=?", i)
        many("insert into pool_numbers values(?,?)", [(i, p) for p in phones])
    return back(f"{name} saved.")


@app.post("/pools/default")
def set_default_pool():
    v = request.form.get("pool_id", "")
    set_kv("default_pool", v if v.isdigit() else "")
    return back("Saved.")


# ---------- people calling your numbers back ----------
def forward_to():
    a = acct()
    return a["phone"] if a["ok"] else MY_PHONE


def computer_free():
    """Can the page take another call? It says so itself: one more is fine during a session or a call, which goes on hold if you answer."""
    s = live_session()
    return ON_COMPUTER and time.time() - rings_seen < 90 and (not s or (s["status"] == "active" and s["via"] == "computer"))


@app.get("/callbacks/<int:i>")
def callback_card(i):
    """Who is calling, for the window that rings."""
    b = one("select * from callbacks where id=?", i)
    if not b:
        abort(404)
    l = one("select * from leads where phone=? order by id desc limit 1", b["phone"])
    past = q("select outcome, at, duration from calls where phone=? and outcome!='failed' order by id desc limit 3", b["phone"])
    return render_template("caller.html", b=b, l=l, past=past, about=contact_note(b["phone"]))


@app.post("/callbacks/<int:i>/answer")
def callback_answer(i):
    """You are answering during a session: no new leads until that call ends. A lead who has not picked up yet would get silence, so stop ringing them."""
    with lock:
        s = live_session()
        if not s:
            return {"resume": False}
        q("update sessions set paused=1 where id=?", s["id"])
    for _ in range(8):
        c = one("select * from calls where session_id=? order by id desc limit 1", s["id"])
        if not c or c["ended"] or c["answered"]:
            break
        if c["sid"]:
            try:
                hang_up_lead(c["id"])
            except Exception:
                log.exception("could not stop ringing the lead")
            break
        time.sleep(.25)               # Twilio has not said which call it is yet
    return {"resume": not s["paused"]}


@app.post("/callbacks/<int:i>/decline")
def callback_decline(i):
    q("update callbacks set result='declined' where id=? and result='missed'", i)
    return "", 204


@app.post("/twiml/inbound")
@twilio_only
def inbound():
    phone, to = norm_phone(request.form.get("From")), norm_phone(request.form.get("To")) or ""
    r = VoiceResponse()
    if request.form.get("Digits") == "9":
        if phone:
            block(phone)
            q("update callbacks set result='asked not to be called' where id=(select max(id) from callbacks where phone=?)", phone)
        return bye("You will not get any more calls from us. Goodbye.")
    target, last_ = forward_to(), one("select max(id) i from callbacks where phone=?", phone or "unknown")["i"]
    if not request.args.get("go"):
        q("insert into callbacks(phone,to_phone,at) values(?,?,?)", phone or "unknown", to, time.time())
        g = Gather(num_digits=1, timeout=2, action="/twiml/inbound?go=1", finish_on_key="")
        g.say("Thanks for calling back. Please hold, or press 9 to stop getting calls from us.")
        r.append(g)
        r.redirect("/twiml/inbound?go=1")
        return twiml(r)
    if last_ and not request.args.get("phone") and computer_free():      # RingAt on the computer first, then the phone
        d = Dial(timeout=20, action="/twiml/inbound/done?pc=1")
        c = d.client()
        c.identity(ME)
        c.parameter(name="callback", value=str(last_))
        r.append(d)
        return twiml(r)
    if target and phone != target:
        d = Dial(timeout=20, action="/twiml/inbound/done")
        d.number(target)
        r.append(d)
        return twiml(r)
    return bye("Sorry, nobody can take your call right now. Goodbye.")


@app.post("/twiml/inbound/done")
@twilio_only
def inbound_done():
    global callback_busy
    who = norm_phone(request.form.get("From")) or "unknown"
    if request.args.get("pc"):
        callback_busy = 0.0
    if request.form.get("DialCallStatus") in ("completed", "answered"):
        q("update callbacks set result='connected' where id=(select max(id) from callbacks where phone=?)", norm_phone(request.form.get("From")) or "unknown")
        return bye()
    r = VoiceResponse()
    was = one("select result from callbacks where phone=? order by id desc limit 1", who)
    if request.args.get("pc") and not (was and was["result"] == "declined"):      # nobody at the computer: try the phone
        r.redirect("/twiml/inbound?go=1&phone=1")
        return twiml(r)
    g = Gather(num_digits=1, timeout=4, action="/twiml/inbound", finish_on_key="")
    g.say("Sorry we missed you. To stop getting calls from us, press 9. Otherwise, you can hang up.")
    r.append(g)
    r.hangup()
    return twiml(r)


# ---------- registrations in Twilio's Trust Hub ----------
def trust():
    return client.trusthub.v1


def registration_state(profiles=None):
    profiles = trust().customer_profiles.list(limit=50) if profiles is None else profiles
    order = {k: i for i, k in enumerate(REG_STATUS)}
    best = lambda xs: min(xs, key=lambda x: order.get(x.status, 9), default=None)
    products = trust().trust_products.list(limit=200)
    known = [p for p in profiles if p.sid == get_kv("profile_sid") and p.status == "twilio-approved"]
    return best(known or [p for p in profiles if p.sid != get_kv("biz_sid")]), {k: best([p for p in products if p.policy_sid == policy]) for k, (_, policy) in REGISTRATIONS.items()}


SECONDARY = "RNdfbf3fae0e1107f8aded0e7cead80bf5"      # Twilio's policy for a business profile an app can create, under your main one
BIZ_TYPES = ("Limited Liability Corporation", "Corporation", "Sole Proprietorship", "Partnership", "Co-operative", "Non-profit Corporation")
BIZ_INDUSTRIES = ("AGRICULTURE AUTOMOTIVE BANKING CONSUMER EDUCATION ELECTRONICS ENERGY ENGINEERING FAST_MOVING_CONSUMER_GOODS FINANCIAL FINTECH FOOD_AND_BEVERAGE "
                  "GOVERNMENT HEALTHCARE HOSPITALITY INSURANCE JEWELRY LEGAL MANUFACTURING MEDIA NOT_FOR_PROFIT OIL_AND_GAS ONLINE RAW_MATERIALS REAL_ESTATE RELIGION "
                  "RETAIL TECHNOLOGY TELECOMMUNICATIONS TRANSPORTATION TRAVEL").split()
BIZ_REGIONS = ("USA_AND_CANADA", "LATIN_AMERICA", "EUROPE", "ASIA", "AFRICA", "AUSTRALIA")
BIZ_POSITIONS = ("CEO", "CFO", "Director", "GM", "VP", "General Counsel", "Other")
BIZ_FIELDS = "name type industry id_type website region street street2 city state zip first last title position email phone".split()     # the EIN itself is never kept


def read_profile(sid):
    """(business details, contacts, address) on a Business Profile, or None if it cannot be read."""
    info, reps, address = {}, [], None
    try:
        for e in trust().customer_profiles(sid).customer_profiles_entity_assignments.list(limit=50):
            if e.object_sid.startswith("IT"):
                u = trust().end_users(e.object_sid).fetch()
                if u.type == "customer_profile_business_information":
                    info = u.attributes or {}
                elif str(u.type).startswith("authorized_representative"):
                    reps.append(u.attributes or {})
            elif e.object_sid.startswith("RD"):
                ids = (trust().supporting_documents(e.object_sid).fetch().attributes or {}).get("address_sids") or []
                for a in [ids] if isinstance(ids, str) else ids:
                    address = client.addresses(a).fetch()
    except Exception:
        log.exception("could not read the business profile")
        return None
    return info, reps, address


def us_rep(reps):
    return next((r for r in reps if re.fullmatch(r"\+1\d{10}", str(r.get("phone_number") or ""))), reps[0] if reps else {})


def profile_checks(details):
    """What Twilio needs on the Business Profile before it accepts Voice Integrity: [(what, value or "", ok, what is wrong)].
    None if it could not be read, so the page never calls something missing that it could not see."""
    if not details or not details[0]:
        return None
    info, reps, address = details
    text = lambda k: str(info.get(k) or "").strip()
    kind, number, site = text("business_registration_identifier"), text("business_registration_number"), text("website_url")
    rep = us_rep(reps)
    place = ", ".join(str(x) for x in (address.street, address.city, address.region, address.postal_code) if x) if address else ""
    return [("Legal business name", text("business_name"), bool(text("business_name")), "Needed, exactly as it is registered."),
            ("EIN or DUNS number", f"{kind}, ending in {number[-4:]}" if number else "", bool(re.search("EIN|DUNS", kind, re.I) and re.fullmatch(r"\d{2}-?\d{7}", number)),
             "Has to be an EIN or a DUNS number, with 9 digits."),
            ("US business address", place, bool(address and address.iso_country == "US" and all((address.street, address.city, address.region, address.postal_code))),
             "Has to be a full street address in the US."),
            ("Contact person with a US phone", " ".join(str(rep.get(k) or "") for k in ("first_name", "last_name", "phone_number")).strip(),
             bool(re.fullmatch(r"\+1\d{10}", str(rep.get("phone_number") or ""))), "Has to have a US phone number."),
            ("Website", site, site.lower().startswith("https://"), "Has to start with https://.")]


def clean_business(v):
    """The same answers written one way, so what you type can be compared with what Twilio has."""
    v = {k: " ".join(str(v.get(k) or "").split())[:200] for k in BIZ_FIELDS + ["number"]}
    v["number"], v["state"], v["phone"] = re.sub(r"[\s-]", "", v["number"]), norm_state(v["state"]), norm_phone(v["phone"]) or ""
    v["id_type"] = next((k for k in ("EIN", "DUNS") if k in v["id_type"].upper()), "")
    if v["website"] and "://" not in v["website"]:
        v["website"] = "https://" + v["website"]
    return v


def on_file(details):
    """The business information Twilio already has, as answers to the form."""
    info, reps, address = details or ({}, [], None)
    rep = us_rep(reps)
    v = {k: info.get(t) for k, t in dict(name="business_name", type="business_type", industry="business_industry", id_type="business_registration_identifier", number="business_registration_number",
                                         website="website_url", region="business_regions_of_operation").items()}
    v.update({k: rep.get(t) for k, t in dict(first="first_name", last="last_name", title="business_title", position="job_position", email="email", phone="phone_number").items()})
    if isinstance(v["region"], list):
        v["region"] = ",".join(v["region"])
    if address and address.iso_country == "US":
        v.update(street=address.street, street2=getattr(address, "street_secondary", ""), city=address.city, state=address.region, zip=address.postal_code)
    return clean_business(v)


def check_business(f, have, complete):
    """(cleaned form, what is wrong with it). A blank number means the one Twilio has. What Twilio already approved is never called wrong."""
    v = clean_business(f)
    if not v["number"] and v["id_type"] == have["id_type"]:
        v["number"] = have["number"]
    wrong = [msg for keys, ok, msg in [
        ("name", v["name"], "the legal business name"), ("street", v["street"] and not re.search(r"\bp\.?\s*o\.?\s*box\b", v["street"], re.I), "the street address, which cannot be a PO box"),
        ("city", v["city"], "the city"), ("state", v["state"], "the state"), ("zip", re.fullmatch(r"\d{5}(-\d{4})?", v["zip"]), "the postal code"),
        ("type", v["type"] in BIZ_TYPES, "the business type"), ("industry", v["industry"] in BIZ_INDUSTRIES, "the business industry"),
        ("id_type number", v["id_type"] and re.fullmatch(r"\d{9}", v["number"]), "the EIN or DUNS number, which has 9 digits"), ("region", v["region"] in BIZ_REGIONS, "the business regions"),
        ("website", re.fullmatch(r"https://[^\s/]+\.[^\s/]+(/\S*)?", v["website"], re.I), "the website, which has to start with https://"),
        ("first last", v["first"] and v["last"], "the representative's first and last name"), ("email", re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v["email"]), "the representative's email"),
        ("phone", v["phone"], "the representative's US phone number"), ("title", v["title"], "the business title"), ("position", v["position"] in BIZ_POSITIONS, "the job position")]
        if not ok and not (complete and all(v[k] == have[k] for k in keys.split()))]
    return v, wrong


def check_calls(f):
    """(the Voice Integrity answers, whether they are complete)."""
    x = {k: " ".join(str(f.get(k) or "").split())[:500] for k in ("use_case", "employees", "volume", "notes")}
    return x, any(x["use_case"] in g for g in USE_CASES.values()) and all(re.fullmatch(r"[1-9]\d{0,6}", x[k]) for k in ("employees", "volume"))


def business_profile(profiles):
    """The business profile RingAt sent to Twilio, if there is one."""
    return next((p for p in profiles if p.sid == get_kv("biz_sid")), None) if get_kv("biz_sid") else None


def can_edit(p):
    return p.status in ("draft", "twilio-rejected")


def evaluation_problems(sid, policy):
    """What Twilio's own check says is wrong, before anything is sent for review."""
    try:
        r = trust().customer_profiles(sid).customer_profiles_evaluations.create(policy_sid=policy)
    except Exception:
        log.exception("could not run Twilio's check")          # a person at Twilio reviews it anyway
        return []
    if r.status != "noncompliant":
        return []
    out = []
    for x in r.results or []:
        if not x.get("passed"):
            out += [str(i.get("failure_reason") or i.get("friendly_name")) for i in x.get("invalid") or []] or [str(x.get("failure_reason") or x.get("friendly_name"))]
    return list(dict.fromkeys(out)) or ["Twilio did not say what is missing."]


UNDER_REVIEW = ("pending-review", "in-review")
def was_sent(p): return bool(p) and not can_edit(p)


@app.post("/numbers/integrity")
def send_integrity():
    """The whole Voice Integrity form: business information and calls together. Twilio only takes Voice Integrity once the business
    information is approved, so if that has to be reviewed first, the rest is kept and goes in by itself afterwards."""
    f = request.form
    calls, good = check_calls(f)
    set_kv("vi_form", json.dumps(calls))
    try:
        with lock:
            profiles = trust().customer_profiles.list(limit=50)
            (main, products), biz = registration_state(profiles), business_profile(profiles)
            if was_sent(products["integrity"]):
                return back("Voice Integrity is already submitted.")
            about = biz if biz and main and main.status == "twilio-approved" else main
            if about and about.status in UNDER_REVIEW:
                if not good:
                    return back("Not saved. Pick a use case, and enter whole numbers for employees and calls a day.")
                set_kv("vi_wait", json.dumps(calls))
                return back("Saved. Your business information is Pending Review, and Voice Integrity is submitted by itself once Twilio approves it.")
            details = read_profile(about.sid) if about else None
            checks = profile_checks(details) if about and about.status == "twilio-approved" else None
            complete, have = bool(checks) and all(c[2] for c in checks), on_file(details)
            v, wrong = check_business(f, have, complete)
            set_kv("biz_form", json.dumps({k: v[k] for k in BIZ_FIELDS}))
            if not good:
                wrong.append("the use case, employee count and call volume")
            if wrong:
                return back("Not submitted. Check " + "; ".join(wrong) + ".")
            if not main:
                return back("Saved, but not submitted. Twilio first needs you to start one business profile on its own site. After that, submit this again here.")
            if complete and v == have:                         # nothing new to review
                msg = run_registration("integrity", calls)
                if SUBMITTED in msg:
                    q("delete from kv where k in ('biz_form', 'vi_wait', 'vi_error')")
                return back(msg)
            if problem := submit_business(v, main, biz):
                return back(problem)
            q("delete from kv where k in ('biz_form', 'vi_error')")
            set_kv("vi_wait", json.dumps(calls))
    except Exception as e:
        log.exception("voice integrity form failed")
        return back(f"This did not go through. Twilio said: {getattr(e, 'msg', e)}")
    return back(f"Submitted. Status: Pending Review. Twilio reviews your business information first. {REVIEW_TIME['profile']} Voice Integrity is then submitted by itself.")


def finish_waiting():
    """Sends Voice Integrity once Twilio has approved the business information it was waiting for."""
    if not get_kv("vi_wait") or live_session():
        return
    with lock:
        profiles = trust().customer_profiles.list(limit=50)
        (main, products), biz = registration_state(profiles), business_profile(profiles)
        if was_sent(products["integrity"]):
            q("delete from kv where k in ('vi_wait', 'vi_error')")
        elif main and main.status == "twilio-approved" and (not biz or biz.status == "twilio-approved"):
            msg = run_registration("integrity", json.loads(get_kv("vi_wait")))
            if SUBMITTED in msg:
                q("delete from kv where k in ('vi_wait', 'vi_error')")
            else:
                set_kv("vi_error", msg)


def submit_business(v, main, biz):
    """Sends business information to Twilio for review. Returns what is wrong, or ""."""
    p = main if can_edit(main) else biz if biz and can_edit(biz) else None      # a draft or rejected one is fixed; an approved one cannot be changed, so a new one goes under the main one
    if not p:
        p = trust().customer_profiles.create(friendly_name=f"RingAt {v['name']}"[:64], email=v["email"], policy_sid=SECONDARY)
        set_kv("biz_sid", p.sid)
    links = trust().customer_profiles(p.sid).customer_profiles_entity_assignments
    old, identity = [], "direct_customer"
    for e in links.list(limit=50):
        if e.object_sid.startswith("RD"):
            old.append(e.sid)
        elif e.object_sid.startswith("IT"):
            u = trust().end_users(e.object_sid).fetch()
            if u.type == "customer_profile_business_information":
                identity = (u.attributes or {}).get("business_identity") or identity
            if u.type in ("customer_profile_business_information", "authorized_representative_1"):
                old.append(e.sid)
    more = {"street_secondary": v["street2"]} if v["street2"] else {}
    place = client.addresses.create(customer_name=v["name"], street=v["street"], city=v["city"], region=v["state"], postal_code=v["zip"], iso_country="US", **more)
    new = [trust().supporting_documents.create(friendly_name="RingAt business address", type="customer_profile_address", attributes={"address_sids": place.sid}),
           trust().end_users.create(friendly_name="RingAt business details", type="customer_profile_business_information", attributes={
               "business_name": v["name"], "business_identity": identity, "business_type": v["type"], "business_industry": v["industry"],
               "business_registration_identifier": v["id_type"], "business_registration_number": v["number"],
               "business_regions_of_operation": v["region"], "website_url": v["website"], "social_media_profile_urls": ""}),
           trust().end_users.create(friendly_name="RingAt contact person", type="authorized_representative_1", attributes={
               "first_name": v["first"], "last_name": v["last"], "email": v["email"], "phone_number": v["phone"], "business_title": v["title"], "job_position": v["position"]})]
    for sid in old:                                    # only once every new piece exists
        links(sid).delete()
    for x in new:
        links.create(object_sid=x.sid)
    if p.sid != main.sid and main.sid not in {e.object_sid for e in links.list(limit=50)}:
        links.create(object_sid=main.sid)
    if bad := evaluation_problems(p.sid, p.policy_sid):
        return ("Not submitted yet. Twilio's check says: " + " ".join(b.rstrip(".") + "." for b in bad))
    trust().customer_profiles(p.sid).update(status="pending-review")
    set_kv(f"sent_{p.sid}", time.time())
    return ""


def add_numbers(assignments, sids):
    """Add numbers to a profile or registration, skipping ones already there. Returns how many were added."""
    have = {a.channel_endpoint_sid for a in assignments.list(limit=1000)}
    for s in (new := [s for s in sids if s not in have]):
        assignments.create(channel_endpoint_type="phone-number", channel_endpoint_sid=s)
    return len(new)


def refuses_numbers(e):
    return "not eligible for ChannelEndpointAssignment" in str(getattr(e, "msg", e))


def profile_with_numbers(sids, first=""):
    """Put the numbers on an approved profile. Some kinds of profile do not take numbers, so try each approved one.
    Returns (profile, None), or (None, a profile that refused)."""
    refused = None
    approved = [p for p in trust().customer_profiles.list(limit=50) if p.status == "twilio-approved"]
    for p in sorted(approved, key=lambda p: (p.sid != first, p.sid != get_kv("profile_sid"), p.sid == get_kv("biz_sid"))):
        try:
            add_numbers(trust().customer_profiles(p.sid).customer_profiles_channel_endpoint_assignment, sids)
        except TwilioRestException as e:
            if not refuses_numbers(e):
                raise
            refused = p
            continue
        if p.sid != first:
            set_kv("profile_sid", p.sid)
        return p, None
    return None, refused


@app.template_filter("option")
def option(o):
    """Twilio's code for a choice, the way Twilio's own form shows it."""
    return {"USA_AND_CANADA": "USA and Canada", "FINTECH": "Financial technology"}.get(o) or (o.replace("_", " ").capitalize() if o.isupper() and len(o) > 4 else o)


def reg_view(x, kind, missing="Not started"):
    """How a profile or registration is doing: Twilio's status, when it was sent and how long the review takes."""
    if not x:
        return dict(status="", label=missing, sent=None, eta="", late=False)
    at = float(get_kv(f"sent_{x.sid}") or 0) or None
    waiting = x.status in ("pending-review", "in-review")
    if waiting and not at and isinstance(d := getattr(x, "date_updated", None), datetime):      # sent before RingAt kept the time
        at = d.timestamp()
    return dict(status=x.status, label=REG_STATUS.get(x.status, x.status), sent=at if waiting else None, eta=REVIEW_TIME[kind], late=bool(waiting and at and time.time() - at > 5 * 86400))


def sent_details(p):
    """What was sent with a registration, to show back while it is reviewed."""
    try:
        for e in trust().trust_products(p.sid).trust_products_entity_assignments.list(limit=50):
            if e.object_sid.startswith("IT"):
                got = trust().end_users(e.object_sid).fetch().attributes or {}
                return [(SHOW_AS[k], got[k]) for k in SHOW_AS if got.get(k)]
    except Exception:
        log.exception("could not read what was sent")
    return []


def profile_rows(details):
    """All the business information Twilio has, to show back. Only the end of the EIN."""
    if not details or not details[0]:
        return []
    v = on_file(details)
    v["number"], v["phone"] = "Ending in " + v["number"][-4:] if v["number"] else "", tel(v["phone"])
    return [(what, option(v[k])) for k, what in dict(name="Legal business name", street="Address Street 1", street2="Address Street 2", city="Address City", state="Address State or Province",
            zip="Address Postal Code", type="Business type", industry="Business industry", id_type="Business registration ID type", number="Business registration number",
            region="Business regions of operations", website="Business website", first="First name", last="Last name", email="Email", phone="Phone number", title="Business title", position="Job position").items() if v[k]]


@app.get("/numbers/registrations")
def registrations():
    if CUSTOMER:
        return "<section><h2>Registrations</h2><p>Registering your numbers against spam labels is not available here yet.</p></section>"
    error, profile, regs, checks, biz, form, values, rows, about, have = "", None, [], None, None, False, {}, [], None, on_file(None)
    own = {r["sid"]: r["phone"] for r in q("select sid, phone from numbers")}
    try:
        finish_waiting()
    except Exception:
        log.exception("could not finish Voice Integrity")
    try:
        profiles = trust().customer_profiles.list(limit=50)
        (profile, products), biz = registration_state(profiles), business_profile(profiles)
        if profile:
            ok, about = profile.status == "twilio-approved", biz if biz and profile.status == "twilio-approved" else profile
            details = read_profile(about.sid)
            rows = profile_rows(details)
            checks, have = profile_checks(details) if about.status == "twilio-approved" else None, on_file(details)
        form = not was_sent(products["integrity"]) and not (about and about.status in UNDER_REVIEW)     # always there until it is submitted
        saved = json.loads(get_kv("biz_form") or "{}")
        values = {k: saved.get(k) or have[k] for k in BIZ_FIELDS}
        for k in ("integrity", "shaken", "cnam"):
            name = REGISTRATIONS[k][0]
            p, there = products[k], set()
            if p:
                there = {a.channel_endpoint_sid for a in trust().trust_products(p.sid).trust_products_channel_endpoint_assignment.list(limit=1000)}
                if k == "shaken" and p.status == "twilio-approved":      # Twilio puts SHAKEN/STIR on every approved main profile, so a number on that profile is covered too
                    for x in profiles:
                        if x.status == "twilio-approved" and x.sid != get_kv("biz_sid"):
                            there |= {a.channel_endpoint_sid for a in trust().customer_profiles(x.sid).customer_profiles_channel_endpoint_assignment.list(limit=1000)}
            fits = {sid: x for sid, x in own.items() if k != "cnam" or x[2:5] not in TOLL_FREE}
            left = sorted(x for sid, x in fits.items() if sid not in there)
            sent = was_sent(p)
            regs.append(dict(reg_view(p, k), kind=k, name=name, on=len(fits) - len(left), can=len(fits), left=left, nums=sorted((x, sid in there) for sid, x in fits.items()), was_sent=sent, rows=sent_details(p) if sent and k != "shaken" else []))
    except Exception as e:
        log.exception("could not read registrations")
        error = f"Could not read your registrations from Twilio: {getattr(e, 'msg', e)}"
    return render_template("registrations.html", error=error, profile=profile, main=reg_view(profile, "profile"), lead=reg_view(about, "profile"), regs=regs,
                           waiting=bool(get_kv("vi_wait")), problem=get_kv("vi_error"), calls=json.loads(get_kv("vi_form") or "{}"), ending=have["number"][-4:],
                           uses=USE_CASES, checks=checks, rows=rows, form=form, v=values, states=sorted(STATE_TZ), types=BIZ_TYPES, industries=BIZ_INDUSTRIES,
                           regions=BIZ_REGIONS, positions=BIZ_POSITIONS, now=time.time())


@app.post("/numbers/register/<kind>")
def register(kind):
    if kind not in REGISTRATIONS:
        abort(404)
    return back(run_registration(kind, request.form))


SUBMITTED = " submitted. Status: Pending Review."


def run_registration(kind, f):
    """Sends one registration to Twilio, or adds numbers to one already sent. Returns what to tell the person."""
    name, policy = REGISTRATIONS[kind]
    display = " ".join(f.get("display", "").split())
    notes = " ".join(f.get("notes", "").split())[:500]
    try:
        with lock:
            profiles = trust().customer_profiles.list(limit=50)
            (profile, products), biz = registration_state(profiles), business_profile(profiles)
            if not profile or profile.status != "twilio-approved":
                return ("Twilio has to approve your Business Profile first.")
            p = products[kind] if products[kind] and products[kind].status != "twilio-rejected" else None
            sent = p and p.status != "draft"
            if not sent and kind == "cnam" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9., ]{0,14}", display):
                return ("Not sent. The name can be up to 15 letters, numbers, spaces, periods and commas, and starts with a letter.")
            if not sent and kind == "integrity" and biz and biz.status != "twilio-approved":
                return "Twilio has to approve your business information first."
            if not sent and kind == "integrity" and not check_calls(f)[1]:
                return ("Not sent. Pick what the calls are for, and enter whole numbers for employees and calls a day.")
            sids = [r["sid"] for r in q("select * from numbers") if kind != "cnam" or r["phone"][2:5] not in TOLL_FREE]
            if not sids:
                return ("You need a phone number first.")
            first = biz.sid if kind == "integrity" and biz and biz.status == "twilio-approved" else ""
            if first and sent and first not in {e.object_sid for e in trust().trust_products(p.sid).trust_products_entity_assignments.list(limit=50)}:
                first = ""                                     # it was registered with the main profile, so new numbers go there too
            profile, refused = profile_with_numbers(sids, first)
            if not profile:
                return (f"Twilio will not let phone numbers be added to your profile {refused.friendly_name} ({refused.sid}). "
                            "This can happen when it is an individual profile and not a business one. Ask Twilio support, and include that code.")
            if not p:
                p = trust().trust_products.create(friendly_name=f"RingAt {name}", email=profile.email, policy_sid=policy)
            box = trust().trust_products(p.sid)
            if not sent:
                for old in [e for e in box.trust_products_entity_assignments.list(limit=50) if e.object_sid.startswith("BU") and e.object_sid != profile.sid]:
                    box.trust_products_entity_assignments(old.sid).delete()      # an earlier try used another profile
                linked = {e.object_sid for e in box.trust_products_entity_assignments.list(limit=50)}
                if profile.sid not in linked:
                    box.trust_products_entity_assignments.create(object_sid=profile.sid)
                if kind != "shaken":
                    for old in [e for e in box.trust_products_entity_assignments.list(limit=50) if e.object_sid.startswith("IT")]:   # details from an earlier try
                        box.trust_products_entity_assignments(old.sid).delete()
                    info = (dict(type="cnam_information", attributes={"cnam_display_name": display}) if kind == "cnam" else
                            dict(type="voice_integrity_information", attributes={"use_case": f["use_case"], "business_employee_count": f["employees"],
                                                                                "average_business_day_call_volume": f["volume"], "notes": notes}))
                    user = trust().end_users.create(friendly_name=f"RingAt {name}", **info)
                    box.trust_products_entity_assignments.create(object_sid=user.sid)
            try:
                n = add_numbers(box.trust_products_channel_endpoint_assignment, sids)
            except TwilioRestException as e:
                if not (refuses_numbers(e) and kind == "shaken" and sent):
                    raise
                set_kv("shaken_auto", p.sid)
                return ("Done. Twilio links SHAKEN/STIR to your Business Profile by itself, and your numbers are now on that profile."
                            + ("" if p.status == "twilio-approved" else " It takes effect once Twilio approves it."))
            if not sent:
                box.update(status="pending-review")
                set_kv(f"sent_{p.sid}", time.time())
    except Exception as e:
        log.exception("registration failed")
        return (f"{name} did not go through. Twilio said: {getattr(e, 'msg', e)}")
    if sent:
        return (f"Added {n} number{'' if n == 1 else 's'} to {name}.")
    return f"{name}{SUBMITTED} {REVIEW_TIME[kind]}"


# ---------- headset page ----------


def api_key():
    """Key that signs the headset page's sign-in. Made once in your Twilio account, then kept on the server's disk."""
    if E("TWILIO_API_KEY") and E("TWILIO_API_SECRET"):
        return E("TWILIO_API_KEY"), E("TWILIO_API_SECRET")
    with lock:
        row = one("select v from kv where k='api_key'")
        if not row:
            k = client.new_keys.create(friendly_name="Dialer headset page")
            q("insert into kv values('api_key',?)", f"{k.sid}:{k.secret}")
            return k.sid, k.secret
        return tuple(row["v"].split(":", 1))


@app.get("/headset")
def headset():
    return redirect("/#settings")


@app.get("/headset/token")
def headset_token():
    if problems():
        return {"error": "Setup is not finished: " + ", ".join(problems())}, 503
    try:
        key, secret = api_key()
    except Exception as e:
        log.exception("could not create API key")
        return {"error": f"Twilio refused the sign-in: {getattr(e, 'msg', e)}"}, 502
    t = AccessToken(SID, key, secret, identity=ME, ttl=4 * 3600)
    t.add_grant(VoiceGrant(incoming_allow=True))
    return {"token": t.to_jwt()}, 200, {"Cache-Control": "no-store"}


@app.get("/headset/state")
def headset_state():
    global headset_seen, rings_seen, callback_busy
    if request.args.get("ready") == "1":
        headset_seen = time.time()
    if request.args.get("rings"):
        rings_seen = time.time() if request.args["rings"] == "1" else 0.0
    if request.args.get("busy"):
        callback_busy = time.time() if request.args["busy"] == "1" else 0.0
    s = live_session()
    c = one("""select c.*, d.name, d.company, d.state from calls c left join leads d on d.id=c.lead_id
               where c.session_id=? order by c.id desc limit 1""", s["id"]) if s else None
    wait = max(0, int(s["start_at"] - time.time())) if s else 0
    return render_template("headset_state.html", s=s, c=c, info=info_on_call(c), about=contact_note(c["phone"]) if c else "", wait=wait, need=unmarked(s, c), modes=MODES,
        results=(names := results()) + [x for x in ("busy", "no answer") if c and c["outcome"] == x and x not in names],
        last=None if s else one("select * from sessions order by id desc limit 1"))


@app.post("/calls/<int:i>/hangup")
def hang_up_lead(i):
    c = one("select * from calls where id=?", i)
    if c and c["sid"] and not c["ended"]:
        s = one("select my_sid from sessions where id=?", c["session_id"])
        if not s or s["my_sid"] != c["sid"]:
            client.calls(c["sid"]).update(status="completed")
    return "", 204


@app.post("/calls/<int:i>/result")
def call_result(i):
    c, out = one("select * from calls where id=?", i), request.form.get("result")
    if c and out in results() + ["busy", "no answer"]:
        with lock:
            mark(c, out)
    return "", 204


def choices(now=""):
    """What a past call can be changed to: the dispositions you have on, the ones Autopilot marks, and what it is now."""
    names = results() + ["voicemail", "conversation", "answered", "no answer", "busy"]
    return list(dict.fromkeys(names + ([now] if now else [])))


@app.context_processor
def give_choices():
    return dict(choices=choices, customer=bool(CUSTOMER))


@app.post("/calls/<int:i>/change")
def change_result(i):
    """Go back to a call and change its disposition. Only the latest call decides what the contact shows."""
    out = request.form.get("result", "")
    with lock:
        c = one("select * from calls where id=?", i)
        if not c or c["outcome"] == "failed" or out not in choices(c["outcome"]):
            return {"ok": False, "text": "Not changed. Refresh the page and try again."}
        listed = bool(one("select 1 from dnc where phone=?", c["phone"]))
        newest = one("select max(id) i from calls where lead_id=? and outcome!='failed'", c["lead_id"])["i"] == i
        if newest or out == "do not call":
            mark(c, out)
        else:
            q("update calls set outcome=?, marked=1 where id=?", out, i)
    text = f"Changed to {label(out)}."
    if out == "do not call":
        text += " This number is on your do-not-call list now."
    elif listed:
        text += " This number is still on your do-not-call list, so it will not be called."
    return {"ok": True, "text": text}


def back(msg=""):
    if msg:
        flash(msg)
    return redirect("/")


def read_csv(f):
    return parse_csv(f.read())


def parse_csv(raw):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return list(csv.reader(io.StringIO(text, newline="")))


COLUMNS = {"phone": ("phone", "phonenumber", "number", "mobile", "cell", "telephone", "businessphone", "workphone", "directphone", "mobilephone"),
           "name": ("name", "fullname", "contact", "contactname"), "first": ("firstname", "first"), "last": ("lastname", "last"),
           "company": ("company", "companyname", "business", "businessname", "organization", "organizationname", "organisation", "account", "accountname", "firm", "firmname", "employer", "dba", "agency", "brokerage"),
           "state": ("state", "region", "province"), "consent": ("consent", "optin", "optedin")}


def from_headings(rows):
    """Some files have a title or empty lines above the column names. Start at the first of the top 10 rows with a phone heading."""
    at = next((i for i, r in enumerate(rows[:10]) if find_columns(r)["phone"] is not None), 0)
    return rows[at:]


LINK_WORDS = ("website", "site", "url", "link", "web", "domain", "facebook", "instagram", "linkedin", "twitter", "youtube", "tiktok", "yelp", "google", "profile", "page")


@app.template_filter("weblink")
def weblink(v, heading=""):
    """The address to open for a value like www.site.com or facebook.com/page, or '' if it is not a link."""
    if re.fullmatch(r"(?i)https?://[^\s\"'<>]+", v):
        return v
    if re.fullmatch(r"(?i)([a-z0-9-]+\.)+[a-z]{2,24}(:\d+)?([/?#][^\s\"'<>]*)?", v) and (v.lower().startswith("www.") or "/" in v or any(w in heading.lower() for w in LINK_WORDS)):
        return "https://" + v
    return ""


def find_columns(first):
    """Which column holds the phone, name and so on, from the headings in the first row."""
    head = [re.sub(r"[^a-z]", "", h.lower()) for h in first]
    return {k: next((head.index(a) for a in names if a in head), None) for k, names in COLUMNS.items()}


def fill_companies():
    """Once: lists uploaded before RingAt knew a heading (Account Name, for example) get their companies from the saved file."""
    if get_kv("companies_filled"):
        return
    for f in q("select f.list_id, f.data from list_files f where exists(select 1 from leads where list_id=f.list_id and company='')"):
        try:
            rows = from_headings(parse_csv(f["data"]))
            col = find_columns(rows[0]) if rows else {}
            if col.get("company") is None or col.get("phone") is None:
                continue
            top = max(col["company"], col["phone"])
            many("update leads set company=? where list_id=? and phone=? and company=''",
                 [(r[col["company"]].strip(), f["list_id"], norm_phone(r[col["phone"]])) for r in rows[1:] if len(r) > top and r[col["company"]].strip()])
        except Exception:
            log.exception("could not read companies from list %s", f["list_id"])
    set_kv("companies_filled", "1")


def read_leads(raw):
    """(rows from the column names on, which column is which, what is wrong with the file or '')."""
    try:
        rows = from_headings(parse_csv(raw))
    except csv.Error:
        rows = []
    if len(rows) < 2:
        return rows, {}, "That file has no leads in it. Save it as CSV and try again."
    col = find_columns(rows[0])
    return rows, col, "" if col["phone"] is not None else "No phone column found. The first row needs the column names, and one of them has to be Phone."


COLUMN_USE = {"phone": "The number to call", "name": "Shown while you call", "first": "Shown while you call", "last": "Shown while you call", "company": "Shown while you call",
              "state": "Sets the right calling hours", "consent": "Lets RingAt call cell phones"}


@app.post("/lists/columns")
def list_columns():
    """The columns of a file, to choose from before anything is saved."""
    f = request.files.get("file")
    rows, col, why = read_leads(f.read()) if f else ([], {}, "Choose a CSV file first.")
    if why:
        return {"error": why}
    use, out = {at: k for k, at in col.items() if at is not None}, []
    for n, h in enumerate(rows[0]):
        example = next((r[n].strip() for r in rows[1:] if n < len(r) and r[n].strip()), "")
        if h.strip() or example:
            out.append(dict(n=n, name=h.strip() or f"Column {letters(n)}, no title", example=example[:80], use=COLUMN_USE.get(use.get(n), ""), phone=n == col["phone"]))
    return {"columns": out, "people": sum(any(x.strip() for x in r) for r in rows[1:]), "file": os.path.basename(f.filename or "")[:80]}


@app.post("/lists")
def add_list():
    f = request.files.get("file")
    if not f or not f.filename:
        return back("Choose a CSV file first.")
    if not request.form.get("scrubbed"):
        return back("Please confirm the Do Not Call check before uploading.")
    raw = f.read()
    rows, col, why = read_leads(raw)
    if why:
        return back(why)
    if "cols" in request.form:                 # only the columns you ticked are kept, in the saved file too
        keep = sorted({int(x) for x in request.form["cols"].split(",") if x.isdigit() and int(x) < len(rows[0])})
        if col["phone"] not in keep:
            return back("Not uploaded. Keep the phone column, so RingAt has a number to call.")
        if len(keep) < len(rows[0]):
            rows = [[r[n] if n < len(r) else "" for n in keep] for r in rows]
            out = io.StringIO()
            csv.writer(out).writerows(rows)
            raw = out.getvalue().encode()
        col = {k: keep.index(at) if at in keep else None for k, at in col.items()}
    with lock:
        lid = q("insert into lists(name,created) values(?,?)", request.form.get("name", "").strip() or f.filename, time.time())
        q("insert or replace into list_files values(?,?,?)", lid, os.path.basename(f.filename.replace("\\", "/"))[:120], raw)
        good, bad, dup, nostate, batch, seen = 0, 0, 0, 0, [], set()
        for row in rows[1:]:
            if not any(x.strip() for x in row):
                continue
            get = lambda k: row[col[k]].strip() if col[k] is not None and col[k] < len(row) else ""
            phone = norm_phone(get("phone"))
            if not phone:
                bad += 1; continue
            if phone in seen:
                dup += 1; continue
            seen.add(phone)
            state = norm_state(get("state"))
            nostate += not state
            batch.append((lid, get("name") or f"{get('first')} {get('last')}".strip(), phone, get("company"), state,
                          int(get("consent").lower() in ("yes", "y", "true", "1"))))
            good += 1
        con = sqlite3.connect(os.path.join(DATA_DIR, "dialer.db"), timeout=20)
        with con:
            con.executemany("insert into leads(list_id,name,phone,company,state,consent) values(?,?,?,?,?,?)", batch)
        con.close()
    msg = f"Added {good} leads. Left out {bad} with bad phone numbers and {dup} duplicates."
    msg += to_stage(request.form.get("stage_id"), [(phone, name, company) for _, name, phone, company, _, _ in batch])
    if nostate:
        msg += f" {nostate} have no state, so they are only called in the hours that are allowed in every US time zone."
    return back(msg)


def list_file(i):
    """(file name, bytes, is it the file you uploaded). Lists from before files were kept are rebuilt from their contacts."""
    l = one("select * from lists where id=?", i)
    if not l:
        abort(404)
    f = one("select * from list_files where list_id=?", i)
    if f:
        return f["name"], f["data"], True
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["phone", "name", "company", "state", "consent"])
    safe = lambda v: "'" + v if v and v[0] in "=+-@" else v
    for d in q("select * from leads where list_id=? order by id", i):
        w.writerow([d["phone"][2:], safe(d["name"]), safe(d["company"]), d["state"], "yes" if d["consent"] else ""])
    return (re.sub(r"[^\w .-]", "", l["name"]).strip() or "leads").removesuffix(".csv") + ".csv", out.getvalue().encode(), False


@app.get("/lists/<int:i>/file")
def view_file(i):
    name, raw, original = list_file(i)
    try:
        rows = [r for r in from_headings(parse_csv(raw)) if any(c.strip() for c in r)]
    except csv.Error:
        rows = []
    page = min(int(request.args["page"]), 10 ** 6) if re.fullmatch(r"[1-9]\d{0,8}", request.args.get("page", "")) else 1
    body, size = rows[1:], 200
    page = min(page, max(1, -(-len(body) // size)))
    return render_template("file.html", i=i, name=name, original=original, head=rows[0] if rows else [], total=len(body), page=page,
                           first=(page - 1) * size + 1, rows=body[(page - 1) * size:page * size])


@app.get("/lists/<int:i>/file.csv")
def open_file(i):
    """The file itself, shown in its own browser tab. As plain text, because browsers download anything marked as CSV."""
    name, raw, _ = list_file(i)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return Response(text, content_type="text/plain; charset=utf-8", headers={
        "X-Content-Type-Options": "nosniff", "Content-Disposition": dump_options_header("inline", {"filename": name})})


@app.post("/lists/<int:i>/delete")
def del_list(i):
    s = live_session()
    if s and s["list_id"] == i:
        return back("Stop the running session first.")
    for c in q("select * from schedules where locked>0"):
        if locked(c) and (c["list_id"] == i and not c["picked"] or c["picked"] and one("select 1 from campaign_leads where campaign_id=? and lead_id in (select id from leads where list_id=?)", c["id"], i)):
            return back("Not deleted. This list is used by a locked campaign. " + lock_message(c))
    q("delete from schedules where list_id=? and picked=0", i)
    q("delete from campaign_leads where lead_id in (select id from leads where list_id=?)", i)
    q("update calls set lead_id=-lead_id where lead_id in (select id from leads where list_id=?)", i)      # ids get used again, so old calls must not point at a new person
    q("delete from leads where list_id=?", i)
    q("delete from lists where id=?", i)
    q("delete from list_files where list_id=?", i)
    return back("List deleted. The call log and do-not-call list are kept.")


@app.post("/lists/<int:i>/start")
def start_now(i):
    n = request.form.get("max_leads", "").strip()
    if n and not (re.fullmatch(r"\d{1,5}", n) and int(n)):
        return back("Enter how many leads to call, or leave it empty for all of them.")
    return back(start_session(i, max_leads=int(n or 0)) or ("Connecting your audio now." if ON_COMPUTER else "Ringing your phone now."))


@app.post("/session/<action>")
def control(action):
    s = live_session()
    if not s:
        return back("No session is running.")
    if action == "stop":
        with lock:
            s = one("select * from sessions where id=?", s["id"])
            end_session(s["id"], "stopped", "Stopped from the dashboard.")
        if s["my_sid"]:
            try:
                client.calls(s["my_sid"]).update(status="completed")
            except Exception:
                log.exception("stop failed")
                return back("No new leads will be dialed, but Twilio did not confirm the hang-up. Please close the dialer page or hang up your phone.")
    elif action in ("pause", "resume"):
        q("update sessions set paused=? where id=?", int(action == "pause"), s["id"])
    return back()


@app.post("/campaigns")
@app.post("/campaigns/<int:i>")
def save_campaign(i=0):
    f, old = request.form, one("select * from schedules where id=?", i) if i else None
    if i and not old:
        return back("That campaign no longer exists.")
    name, n = " ".join(f.get("name", "").split())[:60], f.get("max_leads", "").strip()
    if n and not (re.fullmatch(r"\d{1,5}", n) and int(n)):
        return back("Not saved. Enter how many leads to call, or leave it empty for all of them.")
    picked = bool(old and old["picked"])
    if picked:
        list_id = 0
    elif one("select 1 from lists where id=?", f.get("list_id")):
        list_id = int(f["list_id"])
    else:
        return back("Not saved. Pick a lead list.")
    fresh = int(f.get("who") == "new")
    pool = int(f["pool_id"]) if re.fullmatch(r"-1|\d+", f.get("pool_id", "")) else 0
    if pool > 0 and not one("select 1 from pools where id=?", pool):
        pool = 0
    caller = f.get("pool_id", "") if f.get("pool_id", "").startswith("+") else ""      # one number instead of a pool
    if caller and not one("select 1 from numbers where phone=?", caller):
        return back("Not saved. That number is not on your Twilio account any more. Pick another one under Call from.")
    when = f.get("when") if f.get("when") in ("repeat", "once", "hand") else "once" if f.get("date") else "repeat"
    days = "".join(d for d in f.getlist("days") if d in list("0123456")) if when == "repeat" else ""
    try:
        tz, at = f["tz"], datetime.strptime(f["at"], "%H:%M").strftime("%H:%M")
        ZoneInfo(tz)
        date = datetime.strptime(f["date"], "%Y-%m-%d").date().isoformat() if when == "once" else ""
    except Exception:
        return back("Not saved. Pick a date." if when == "once" and not f.get("date") else "Not saved. Check the date, time and time zone.")
    if when == "repeat" and not days:
        return back("Not saved. Pick at least one day.")
    if date and datetime.fromisoformat(f"{date}T{at}").replace(tzinfo=ZoneInfo(tz)).timestamp() < time.time():
        if not old or (old["date"], old["at"], old["tz"]) != (date, at, tz):
            return back("Not saved. That date and time has already passed.")
    if not name:
        name = old["name"] if old and old["name"] else one("select name from lists where id=?", list_id)["name"] if list_id else "Picked contacts"
    with lock:
        if old and locked(now := one("select * from schedules where id=?", i)):
            return back("Not saved. " + lock_message(now))
        if old:
            q("update schedules set name=?, list_id=?, max_leads=?, days=?, at=?, tz=?, date=?, pool_id=?, fresh=?, caller=? where id=?", name, list_id, int(n or 0), days, at, tz, date, pool, fresh, caller, i)
            if (old["days"], old["at"], old["tz"], old["date"]) != (days, at, tz, date):      # new time: let it run again, even today
                q("update schedules set last_run='', enabled=1 where id=?", i)
        else:
            i = q("insert into schedules(name,list_id,max_leads,days,at,tz,date,pool_id,fresh,caller) values(?,?,?,?,?,?,?,?,?,?)", name, list_id, int(n or 0), days, at, tz, date, pool, fresh, caller)
        now = one("select * from schedules where id=?", i)
        if f.get("lockdown") and when != "hand" and lock_open(now):
            return back(f"{name} saved. It locks again when this session is over.")
        q("update schedules set locked=0, opened=0 where id=?", i)
        if f.get("lockdown") and when != "hand":
            return back(f"{name} saved. " + (lock_message(one("select * from schedules where id=?", i)) if lock_down(i) else "It was not locked, because it has no start ahead."))
    return back(f"{name} saved.")


@app.post("/campaigns/pick")
def pick_contacts():
    """Add contacts to a campaign of picked people (or start one), or take them out."""
    f = request.form
    ids = {int(x) for x in f.get("ids", "").split(",") if x.isdigit()}
    rows = [r for r in q("select id, status, reason from leads") if r["id"] in ids]
    if not rows:
        return back("Tick at least one contact first.")
    if (st := f.get("campaign", "")).startswith("s"):          # a pipeline stage instead of a campaign
        people = [l for l in q("select id, phone, name, company from leads") if l["id"] in ids]
        return back(to_stage(st[1:], [(l["phone"], l["name"], l["company"]) for l in people]).strip() or "That pipeline stage no longer exists.")
    with lock:
        c = one("select * from schedules where id=? and picked=1", f.get("campaign")) if f.get("campaign", "").isdigit() else None
        if f.get("campaign") != "new" and not c:
            return back("That campaign no longer exists.")
        if f.get("do") == "remove":
            if locked(c):
                return back("Not removed. " + lock_message(c))
            if c:
                many("delete from campaign_leads where campaign_id=? and lead_id=?", [(c["id"], r["id"]) for r in rows])
                return back(f"Removed {plural(len(rows))} from {c['name']}.")
            return back("Pick the campaign to remove them from.")
        name = c["name"] if c else " ".join(f.get("name", "").split())[:60]
        if not name:
            return back("Give the new campaign a name.")
        cid = c["id"] if c else q("insert into schedules(name,list_id,days,at,tz,picked) values(?,0,'','09:00',?,1)", name, DEFAULT_TZ)
        many("insert or ignore into campaign_leads values(?,?)", [(cid, r["id"]) for r in rows])
    blocked = sum(r["status"] == "dnc" or (r["status"] == "skipped" and r["reason"] != "failed") for r in rows)
    return back(f"Added {plural(len(rows))} to {name}." + ("" if c else " Open Campaigns to start it or give it a time.")
                + (f" {blocked} of them will not be called, because they asked not to be called or their number was ruled out." if blocked else ""))


# ---------- opportunities: pipelines you make yourself, with a card for each contact ----------
CARDS_SHOWN = 50               # in each stage, until you ask for the rest
FIRST_STAGES = ["New", "Contacted", "Interested", "Won", "Lost"]


def new_pipeline(name, stages):
    i = q("insert into pipelines(name,created) values(?,?)", name, time.time())
    many("insert into stages(pipeline_id,name,pos) values(?,?,?)", [(i, s, n) for n, s in enumerate(stages)])
    set_kv("pipe", i)


def pipelines():
    """[{id, name, stages: [...]}], oldest first. There is always one: the first is already there when you open Opportunities."""
    if not one("select 1 from pipelines"):
        with lock:
            if not one("select 1 from pipelines"):
                new_pipeline("My pipeline", FIRST_STAGES)
    stages = q("select * from stages order by pos, id")
    return [dict(p) | {"stages": [s for s in stages if s["pipeline_id"] == p["id"]]} for p in q("select * from pipelines order by id")]


def short(v, n=60):
    return " ".join((v or "").split())[:n]


def to_stage(stage_id, people):
    """Put (phone, name, company) in a stage, at the bottom. Someone already in that pipeline stays where they are. Returns a sentence, or ''."""
    s = one("select s.*, p.name pipeline from stages s join pipelines p on p.id=s.pipeline_id where s.id=?", stage_id) if str(stage_id or "").isdigit() else None
    if not s:
        return ""
    with lock:
        there = {r["phone"] for r in q("select phone from cards where pipeline_id=?", s["pipeline_id"])}
        new = list({x[0]: x for x in people if x[0] not in there}.values())
        end = one("select coalesce(max(pos),0) n from cards where stage_id=?", s["id"])["n"]
        many("insert or ignore into cards(pipeline_id,stage_id,phone,name,company,pos,moved) values(?,?,?,?,?,?,?)",
             [(s["pipeline_id"], s["id"], phone, name, company, end + n, time.time()) for n, (phone, name, company) in enumerate(new, 1)])
    old = len({x[0] for x in people}) - len(new)
    return f" Put {plural(len(new))} in {s['pipeline']}, under {s['name']}." + (f" {old} {'was' if old == 1 else 'were'} already in that pipeline and did not move." if old else "")


def put_card(card_id, stage_id, after=0):
    """Move a card into a stage: under the card `after`, or to the top."""
    ids = [r["id"] for r in q("select id from cards where stage_id=? and id!=? order by pos, id", stage_id, card_id)]
    ids.insert(ids.index(after) + 1 if after in ids else 0, card_id)
    q("update cards set stage_id=?, moved=? where id=?", stage_id, time.time(), card_id)
    many("update cards set pos=? where id=?", [(n, i) for n, i in enumerate(ids, 1)])


def move_cards(call, outcome):
    """Automated pipeline changes: a call just got this disposition. In each pipeline the person is in, at most one change applies.
    If the same call had another disposition first, and that moved the card, the new one counts from where the card was before the call."""
    with lock:
        for c in q("select * from cards where phone=?", call["phone"]):
            rules = {r["from_stage"]: r["to_stage"] for r in q("select * from rules where enabled=1 and outcome=? and pipeline_id=?", outcome, c["pipeline_id"])}
            if not rules:
                continue
            old = one("select * from rule_moves where call_id=? and pipeline_id=?", call["id"], c["pipeline_id"])
            start = old["was"] if old and old["now"] == c["stage_id"] else c["stage_id"]          # you may have dragged it since
            to = rules.get(start) or rules.get(c["stage_id"]) or rules.get(0)          # 0: from any stage
            if to and to != c["stage_id"]:
                put_card(c["id"], to)
            if to:
                q("insert or replace into rule_moves values(?,?,?,?)", call["id"], c["pipeline_id"], start, to)


def rule_choices():
    """Dispositions that can move a card: yours that are on, and the ones RingAt sets by itself."""
    return list(dict.fromkeys(results() + ["conversation", "answered", "voicemail", "no answer", "busy", "you skipped"]))


PICKS_SHOWN = 100


def leads_outside(pipeline, a):
    """SQL for the leads that match a search and are not in this pipeline yet, each phone number once."""
    where, args = contact_filter(a)
    return f"from leads l where {where} and l.phone not in (select phone from cards where pipeline_id=?) group by l.phone", args + [pipeline]


@app.get("/opportunities/leads")
def leads_for_pipeline():
    p = request.args.get("p", "")
    rest, args = leads_outside(int(p) if p.isdigit() else 0, request.args)
    total = one(f"select count(*) n from (select 1 {rest})", *args)["n"]
    rows = q(f"select max(l.id) id, l.name, l.company, l.phone {rest} order by max(l.id) limit ?", *args, PICKS_SHOWN)
    return render_template("pickleads.html", rows=rows, total=total, any=bool(one("select 1 from leads")), search=bool(request.args.get("q", "").strip()))


@app.get("/opportunities/changes")
def pipeline_changes():
    pipes, names = pipelines(), {s["id"]: s["name"] for s in q("select id, name from stages")}
    rows = [dict(r) | {"from": names.get(r["from_stage"], ""), "to": names.get(r["to_stage"], "")} for r in q("select r.*, p.name pipeline from rules r join pipelines p on p.id=r.pipeline_id order by p.id, r.id")]
    picks = rule_choices()
    return render_template("changes.html", pipes=pipes, rows=rows, picks=picks + [o for o in dict.fromkeys(r["outcome"] for r in rows) if o not in picks], auto=[n for n in picks if n in dict(AUTOMATIC) or n in ("voicemail", "no answer")], at=get_kv("pipe"))


def change_rule(action, f):
    num = lambda k: int(f[k]) if f.get(k, "").isdigit() else 0
    old = one("select * from rules where id=?", num("id"))
    if action in ("change-toggle", "change-delete"):
        q("update rules set enabled=1-enabled where id=?" if action == "change-toggle" else "delete from rules where id=?", num("id"))
        return "", 204
    outcome, frm, to = f.get("outcome", ""), num("from"), one("select * from stages where id=? and pipeline_id=?", num("to"), num("pipeline"))
    if outcome not in rule_choices() and not (old and old["outcome"] == outcome):
        return "Pick a disposition.", 400
    if not to or (frm and not one("select 1 from stages where id=? and pipeline_id=?", frm, num("pipeline"))):
        return "Pick a pipeline, and the stages to move from and to.", 400
    if frm == to["id"]:
        return "Pick two different stages.", 400
    if one("select 1 from rules where outcome=? and pipeline_id=? and from_stage=? and id!=?", outcome, num("pipeline"), frm, old["id"] if old else 0):
        return f"You already have a change for {label(outcome)} from that stage. Edit that one instead.", 400
    if old:
        q("update rules set outcome=?, pipeline_id=?, from_stage=?, to_stage=? where id=?", outcome, num("pipeline"), frm, to["id"], old["id"])
    else:
        q("insert into rules(outcome,pipeline_id,from_stage,to_stage) values(?,?,?,?)", outcome, num("pipeline"), frm, to["id"])
    return "", 204


@app.get("/opportunities")
def opportunities():
    pipes, want = pipelines(), request.args.get("p") or get_kv("pipe")
    now = next((p for p in pipes if str(p["id"]) == want), pipes[0] if pipes else None)
    if now and str(now["id"]) != get_kv("pipe"):
        set_kv("pipe", now["id"])
    board = []
    for s in now["stages"] if now else []:
        total = one("select count(*) n from cards where stage_id=?", s["id"])["n"]
        cards = q("""select c.*, (select id from leads where phone=c.phone order by id desc limit 1) lead_id,
                     coalesce((select nullif(name,'') from leads where phone=c.phone order by id desc limit 1), c.name) title,
                     coalesce((select nullif(company,'') from leads where phone=c.phone order by id desc limit 1), c.company) firm,
                     (select count(*) from calls where phone=c.phone and outcome!='failed') times,
                     (select outcome from calls where phone=c.phone and outcome!='failed' order by at desc, id desc limit 1) result,
                     (select 1 from dnc where phone=c.phone) blocked from cards c where c.stage_id=? order by c.pos, c.id limit ?""",
                  s["id"], -1 if request.args.get("all") == str(s["id"]) else CARDS_SHOWN)
        board.append(dict(s) | {"total": total, "cards": cards, "used": bool(one("select 1 from rules where ? in (from_stage, to_stage)", s["id"]))})
    lists = q("select l.id, l.name, count(d.id) n from lists l left join leads d on d.list_id=l.id group by l.id order by l.id desc")
    return render_template("opportunities.html", pipes=pipes, now=now, board=board, first=FIRST_STAGES, lists=lists)


@app.post("/opportunities/<action>")
def change_opportunities(action):
    f, name = request.form, short(request.form.get("name"))
    if action == "new":
        stages = list(dict.fromkeys(x for x in (short(v) for v in f.getlist("stage")) if x))[:30]
        if not name:
            return back("Not made. Give the pipeline a name.")
        if not stages:
            return back("Not made. Write at least one stage.")
        with lock:
            new_pipeline(name, stages)
        return back(f"{name} is ready.")
    if action in ("rename", "delete"):
        p = one("select * from pipelines where id=?", f.get("id"))
        if not p:
            return back("That pipeline no longer exists.")
        if action == "rename":
            if not name:
                return back("Not saved. Give the pipeline a name.")
            q("update pipelines set name=? where id=?", name, p["id"])
            return back("Saved.")
        with lock:
            for t in ("cards", "stages", "rules", "rule_moves"):
                q(f"delete from {t} where pipeline_id=?", p["id"])
            q("delete from pipelines where id=?", p["id"])
        return back(f"{p['name']} is deleted. Its contacts are still under Leads.")
    # the rest is sent by the board itself, and answers with a message only when something is wrong
    with lock:
        if action in ("change-save", "change-toggle", "change-delete"):
            return change_rule(action, f)
        if action == "stage-add":
            p = one("select * from pipelines where id=?", f.get("id"))
            if not p or not name:
                return "Give the stage a name.", 400
            if one("select count(*) n from stages where pipeline_id=?", p["id"])["n"] >= 30:
                return "A pipeline can have up to 30 stages.", 400
            q("insert into stages(pipeline_id,name,pos) select ?,?,coalesce(max(pos),0)+1 from stages where pipeline_id=?", p["id"], name, p["id"])
            return "", 204
        if action == "remove":
            q("delete from cards where id=?", f.get("card"))
            return "", 204
        s = one("select * from stages where id=?", f.get("stage"))
        if not s:
            return "That stage no longer exists.", 400
        if action == "add":            # leads that are already in RingAt
            if f.get("all"):
                rest, args = leads_outside(s["pipeline_id"], f)
                people = q(f"select max(l.id) id, l.phone, l.name, l.company {rest} order by max(l.id)", *args)
            else:
                ids = {int(x) for x in f.get("ids", "").split(",") if x.isdigit()}
                people = [l for l in q("select id, phone, name, company from leads order by id") if l["id"] in ids]
            if not people:
                return "Tick at least one lead first.", 400
            return to_stage(s["id"], [(l["phone"], l["name"], l["company"]) for l in people]).strip()
        if action == "stage-name":
            if not name:
                return "A stage needs a name.", 400
            q("update stages set name=? where id=?", name, s["id"])
            return "", 204
        row = [r["id"] for r in q("select id from stages where pipeline_id=? order by pos, id", s["pipeline_id"])]
        at = row.index(s["id"])
        if action == "stage-move":
            if "after" in f:           # dragged: right after that stage, or first
                after = int(f["after"]) if f["after"].isdigit() else 0
                if after and (after not in row or after == s["id"]):
                    return "That was not saved. Refresh the page and try again.", 400
                row.remove(s["id"])
                row.insert(row.index(after) + 1 if after else 0, s["id"])
            else:
                row.insert(max(0, min(len(row) - 1, at + (1 if f.get("way") == "right" else -1))), row.pop(at))
            many("update stages set pos=? where id=?", list(enumerate(row)))
            return "", 204
        if action == "stage-delete":
            if len(row) == 1:
                return "A pipeline needs at least one stage.", 400
            other = row[at - 1] if at else row[1]          # its cards go to the stage before it
            end = one("select coalesce(max(pos),0) n from cards where stage_id=?", other)["n"]
            q("update cards set stage_id=?, pos=pos+? where stage_id=?", other, end + 1, s["id"])
            q("delete from stages where id=?", s["id"]); q("delete from rules where ? in (from_stage, to_stage)", s["id"])
            return "", 204
        if action == "move":
            c = one("select * from cards where id=? and pipeline_id=?", f.get("card"), s["pipeline_id"])
            if not c:
                return "That card is not in this pipeline any more.", 400
            put_card(c["id"], s["id"], int(f["after"]) if f.get("after", "").isdigit() else 0)
            return "", 204
    abort(404)


# ---------- calendar: your tasks, and the campaigns that are going to start ----------
HOUR_PX = 48


def minutes(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def calendar_items(first, last):
    """{day: [item]} for every day from first to last. Items without a time come first."""
    out = {first + timedelta(days=n): [] for n in range((last - first).days + 1)}
    for t in q("select * from tasks where day between ? and ?", first.isoformat(), last.isoformat()):
        out[datetime.strptime(t["day"], "%Y-%m-%d").date()].append(dict(t) | {"kind": "task"})
    now, mine = time.time(), ZoneInfo(DEFAULT_TZ)
    for c in q("select s.*, l.name list_name from schedules s left join lists l on l.id=s.list_id where s.enabled=1 and s.at!='' and (s.days!='' or s.date!='')"):
        for n in range(-1, (last - first).days + 2):          # one day more on each side, because a campaign can have another time zone
            d = first + timedelta(days=n)
            if c["last_run"] == d.isoformat() or (c["date"] != d.isoformat() if c["date"] else str(d.weekday()) not in c["days"]):
                continue
            start = datetime(d.year, d.month, d.day, *map(int, c["at"].split(":")), tzinfo=ZoneInfo(c["tz"])).astimezone(mine)
            if start.timestamp() > now and start.date() in out:
                out[start.date()].append(dict(kind="camp", id=c["id"], title=c["name"] or c["list_name"] or "Campaign", at=f"{start:%H:%M}", mins=30, done=0, note=""))
    for items in out.values():
        items.sort(key=lambda x: (x["at"], x["kind"], x["title"].lower()))
    return out


# ---------- Google Calendar: while it is connected, Google keeps the tasks and RingAt shows and changes them there ----------
GC = "https://www.googleapis.com/calendar/v3"
GT = "https://tasks.googleapis.com/tasks/v1"
GC_SCOPES = ["https://www.googleapis.com/auth/calendar.events", "https://www.googleapis.com/auth/calendar.calendarlist.readonly", "https://www.googleapis.com/auth/tasks"]
gc_pass, gc_seen, gc_lock = {"token": "", "until": 0, "for": ""}, {}, threading.RLock()


def gc_on():
    return bool(GOOGLE_ID and get_kv("gc_refresh"))


def gc_token():
    r = get_kv("gc_refresh")
    if not r:
        raise SheetError("Google Calendar is not connected.")
    if gc_pass["for"] != r or gc_pass["until"] < time.time():
        t = google("POST", "https://oauth2.googleapis.com/token", who="gc", data=dict(client_id=GOOGLE_ID, client_secret=GOOGLE_SECRET, refresh_token=r, grant_type="refresh_token"))
        gc_pass.update({"token": t["access_token"], "until": time.time() + int(t.get("expires_in", 3600)) - 120, "for": r})
    return gc_pass["token"]


def gc(method, path, **k):
    return google(method, path if path.startswith("https:") else GC + path, gc_token(), who="gc", **k)


def gc_pages(path, params, most=8):
    out, page = [], None
    for _ in range(most):
        r = gc("GET", path, params=params | ({"pageToken": page} if page else {}))
        out += r.get("items", [])
        page = r.get("nextPageToken")
        if not page:
            break
    return out


def event_path(cal, i=""):
    return f"/calendars/{quote(cal, safe='')}/events" + (f"/{quote(i, safe='')}" if i else "")


def from_event(ev, cal, first, last):
    """[(day, item)] for one Google event: one for each day it is on."""
    a, b, mine = ev.get("start") or {}, ev.get("end") or {}, ZoneInfo(DEFAULT_TZ)
    day = lambda v: datetime.strptime(v, "%Y-%m-%d").date()
    if a.get("date"):
        d1, d2 = day(a["date"]), max(day(a["date"]), day(b.get("date") or a["date"]) - timedelta(days=1))
        parts = [(d1 + timedelta(days=n), "", 30) for n in range((d2 - d1).days + 1)] if (d2 - d1).days < 3700 else []
    elif a.get("dateTime"):
        s, t = (datetime.fromisoformat(x["dateTime"].replace("Z", "+00:00")).astimezone(mine).replace(tzinfo=None) for x in (a, b if b.get("dateTime") else a))
        parts, d = [], s.date()
        while d <= t.date() and len(parts) < 3700:
            lo, hi = max(s, datetime(d.year, d.month, d.day)), min(t, datetime(d.year, d.month, d.day) + timedelta(days=1))
            if hi > lo or d == s.date():
                parts.append((d, f"{lo:%H:%M}", max(5, round((hi - lo).total_seconds() / 60))))
            d += timedelta(days=1)
    else:
        return []
    me = ev.get("organizer", {}).get("self", True)
    edit = cal.get("accessRole") in ("owner", "writer") and me and not [x for x in ev.get("attendees", []) if not x.get("self")] and ev.get("eventType", "default") == "default" and not ev.get("locked")
    item = dict(kind="event", id=ev["id"], cal=cal["id"], title=ev.get("summary") or "(No title)", note=ev.get("description") or "", done=int(((ev.get("extendedProperties") or {}).get("private") or {}).get("ringat_done") == "1"),
                edit=int(bool(edit)), span=int(len(parts) > 1), again=int(bool(ev.get("recurringEventId"))), link=ev.get("htmlLink", ""), calname=cal.get("summary", ""), color=cal.get("backgroundColor", ""))
    return [(d, item | {"day": d.isoformat(), "at": at, "mins": m}) for d, at, m in parts if first <= d <= last]


def google_items(first, last):
    """[(day, item)] from every calendar that is ticked in Google Calendar, and Google Tasks. Kept for a few seconds, because the page asks often."""
    key = (first, last, DEFAULT_TZ, get_kv("gc_refresh"))
    if key in gc_seen and gc_seen[key][0] > time.time() - 25:
        return gc_seen[key][1]
    cals = [c for c in gc_pages("/users/me/calendarList", {"maxResults": 250}) if c.get("selected") or c.get("primary")]
    zone = ZoneInfo(DEFAULT_TZ)
    lo, hi = datetime(first.year, first.month, first.day, tzinfo=zone).isoformat(), datetime(last.year, last.month, last.day, tzinfo=zone).replace(hour=23, minute=59, second=59).isoformat()

    def events(c):
        try:
            return gc_pages(event_path(c["id"]), {"timeMin": lo, "timeMax": hi, "singleEvents": "true", "orderBy": "startTime", "maxResults": 250})
        except SheetError as e:
            if c.get("primary") or getattr(e, "status", 0) not in (403, 404):       # a calendar you follow may be gone. Yours must work
                raise
            return []

    def todos():
        """Google Tasks. Google only tells other apps the day, never the time."""
        try:
            out = []
            for l in gc_pages(GT + "/users/@me/lists", {"maxResults": 100}):
                for t in gc_pages(f"{GT}/lists/{quote(l['id'], safe='')}/tasks", {"dueMin": f"{first}T00:00:00Z", "dueMax": f"{last + timedelta(days=1)}T00:00:00Z", "showCompleted": "true", "showHidden": "true", "maxResults": 100}):
                    d = datetime.strptime(t["due"][:10], "%Y-%m-%d").date() if t.get("due") else None
                    if d and first <= d <= last and not t.get("deleted"):
                        out.append((d, dict(kind="todo", id=t["id"], cal=l["id"], title=t.get("title") or "(No title)", note=t.get("notes") or "", done=int(t.get("status") == "completed"), day=d.isoformat(), at="", mins=30,
                                            edit=1, span=0, again=0, link=t.get("webViewLink", ""), calname="Google Tasks", color="")))
            set_kv("gc_tasks", "")
            return out
        except SheetError as e:
            if getattr(e, "status", 0) not in (400, 401, 403, 404):
                raise
            set_kv("gc_tasks", "off")                 # not allowed, or the Tasks API is not turned on: the calendar itself still works
            return []

    with ThreadPoolExecutor(6) as pool:
        lists, more = [(c, pool.submit(events, c)) for c in sorted(cals, key=lambda c: not c.get("primary"))], pool.submit(todos)
        out, had = [], set()
        for c, job in lists:
            for ev in job.result():
                same = (ev.get("iCalUID"), str(ev.get("start")))
                if ev.get("status") == "cancelled" or ev["id"].startswith("ringatcamp") or ev.get("eventType") == "workingLocation" or same in had:
                    continue                          # campaigns are already there from RingAt itself
                had.add(same)
                out += from_event(ev, c, first, last)
        out += more.result()
    if len(gc_seen) > 30:
        gc_seen.clear()
    gc_seen[key] = (time.time(), out)
    return out


def event_times(day, at, mins):
    """start and end for Google. The empty ones clear what was there, when an event goes from a time to a whole day or back."""
    d = datetime.strptime(day, "%Y-%m-%d")
    if not at:
        return {"start": {"date": day, "dateTime": None, "timeZone": None}, "end": {"date": (d + timedelta(days=1)).date().isoformat(), "dateTime": None, "timeZone": None}}
    s = d + timedelta(minutes=minutes(at))
    return {k: {"dateTime": v.isoformat(), "timeZone": DEFAULT_TZ, "date": None} for k, v in (("start", s), ("end", s + timedelta(minutes=mins)))}


def add_event(gid, title, day, at, mins, note, done):
    body = {"id": gid, "summary": title, "description": note, "extendedProperties": {"private": {"ringat_done": str(done)}}} | event_times(day, at, mins)
    for k in ("start", "end"):
        body[k] = {a: b for a, b in body[k].items() if b is not None}
    try:
        gc("POST", event_path("primary"), json=body)
    except SheetError as e:
        if getattr(e, "status", 0) != 409:
            raise
        gc("PATCH", event_path("primary", gid), json=body | {"status": "confirmed"})          # it is already there: the answer to an earlier try got lost


def push_tasks():
    """Tasks made before connecting move to Google. Each one is removed here only once Google has it."""
    for t in q("select * from tasks order by id limit 200"):
        add_event("ringat" + hashlib.md5(f"{t['id']} {t['created']}".encode()).hexdigest(), t["title"], t["day"], t["at"], t["mins"], t["note"], t["done"])
        q("delete from tasks where id=?", t["id"])


def push_campaigns(everything=True):
    """Campaigns that are switched on, as events in Google. everything=False takes them all out again."""
    kept, want = json.loads(get_kv("gc_camps") or "{}"), {}
    save = lambda: set_kv("gc_camps", json.dumps(kept))
    for c in q("select s.*, l.name list_name from schedules s left join lists l on l.id=s.list_id") if everything else []:
        if c["at"] and (start := next_start(c, time.time())):
            body = {"summary": f"RingAt: {c['name'] or c['list_name'] or 'Campaign'}", "description": "A calling session in RingAt. Change it in RingAt, under Campaigns.",
                    "recurrence": [] if c["date"] else ["RRULE:FREQ=WEEKLY;BYDAY=" + ",".join("MO TU WE TH FR SA SU".split()[int(x)] for x in sorted(c["days"]))]}
            mark = json.dumps([body, c["at"], c["tz"], c["date"]])
            s = datetime.fromtimestamp(start, ZoneInfo(c["tz"])).replace(tzinfo=None)
            want[str(c["id"])] = mark, body | {k: {"dateTime": v.isoformat(), "timeZone": c["tz"]} for k, v in (("start", s), ("end", s + timedelta(minutes=30)))}
        elif c["date"] and c["last_run"] == c["date"]:
            kept.pop(str(c["id"]), None)              # a one-time session that has started stays in Google as history
    for i in list(kept):
        if i not in want or kept[i]["mark"] not in ("", want[i][0]):          # off, deleted or changed: take the old one out
            try:
                gc("DELETE", event_path("primary", kept[i]["id"]))
            except SheetError as e:
                if getattr(e, "status", 0) not in (404, 410):
                    raise
            del kept[i]
            save()
    for i, (mark, body) in want.items():
        if i in kept and kept[i]["mark"]:
            continue
        if i not in kept:
            kept[i] = {"id": "ringatcamp" + uuid.uuid4().hex, "mark": ""}
            save()                                    # first, so a lost answer can not leave two
        try:
            gc("POST", event_path("primary"), json=body | {"id": kept[i]["id"]})
        except SheetError as e:
            if getattr(e, "status", 0) != 409:
                raise
        kept[i]["mark"] = mark
        save()
    save()


def calendar_sync():
    if not gc_on() or not gc_lock.acquire(blocking=False):
        return
    try:
        push_tasks()
        push_campaigns()
        set_kv("gc_error", "")
    except SheetError as e:
        set_kv("gc_error", str(e))
    except Exception:
        log.exception("Google Calendar")
    finally:
        gc_lock.release()


def save_in_google(f, title, day, at, mins, note, done):
    """Save the task box to Google. Only what you changed is sent, so everything else in the event stays."""
    kind, i, cal = f.get("kind", ""), f.get("id", ""), f.get("cal", "")
    tidy = lambda v: (v or "").replace("\r\n", "\n").strip()[:4000]
    note = tidy(note)
    if not i:
        u = f.get("uid", "")
        add_event("ringat" + (u if re.fullmatch(r"[0-9a-f]{32}", u) else uuid.uuid4().hex), title, day, at, mins, note, done)
    elif kind == "todo":
        path = f"{GT}/lists/{quote(cal, safe='')}/tasks/{quote(i, safe='')}"
        t, body = gc("GET", path), {}
        if title != short(t.get("title") or "(No title)", 200):
            body["title"] = title
        if note != tidy(t.get("notes")):
            body["notes"] = note
        if day != t.get("due", "")[:10]:
            body["due"] = f"{day}T00:00:00.000Z"
        if done != int(t.get("status") == "completed"):
            body |= {"status": "completed"} if done else {"status": "needsAction", "completed": None}
        if body:
            gc("PATCH", path, json=body)
    else:
        ev = gc("GET", event_path(cal, i))
        a = Date(1970, 1, 1)
        now = from_event(ev, {"id": cal, "accessRole": "owner"}, a, Date(2200, 1, 1))
        if not now or not now[0][1]["edit"]:
            raise SheetError("This one can only be changed in Google Calendar.")
        was, body = now[0][1], {}
        if title != short(was["title"], 200):
            body["summary"] = title
        if note != tidy(was["note"]):
            body["description"] = note
        if done != was["done"]:
            body["extendedProperties"] = {"private": {"ringat_done": str(done)}}
        if not was["span"] and ((day, at) != (was["day"], was["at"]) or at and mins != was["mins"]):
            body |= event_times(day, at, mins)
        if body:
            gc("PATCH", event_path(cal, i), json=body)


@app.get("/calendar/google")
def calendar_connect():
    if not (GOOGLE_ID and GOOGLE_SECRET):
        return back("Google is not set up on the server yet.")
    state = "cal" + os.urandom(16).hex()
    set_kv("gc_state", state)
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(dict(client_id=GOOGLE_ID, redirect_uri=google_callback(), response_type="code", scope=" ".join(GC_SCOPES), access_type="offline", prompt="consent", state=state)))


def calendar_back():
    state, say = get_kv("gc_state"), lambda ok, text: render_template("gdone.html", ok=ok, text=text, title="Google Calendar is connected" if ok else "Google Calendar is not connected")
    set_kv("gc_state", "")
    if not state or not hmac.compare_digest(state.encode(), request.args["state"].encode()):
        return say(False, "This sign-in has expired. Go back to RingAt and try again.")
    if not request.args.get("code"):
        return say(False, "Permission was not given, so nothing changed.")
    try:
        t = google("POST", "https://oauth2.googleapis.com/token", who="gc", data=dict(code=request.args["code"], client_id=GOOGLE_ID, client_secret=GOOGLE_SECRET, redirect_uri=google_callback(), grant_type="authorization_code"))
        if not set(GC_SCOPES[:2]) <= set(t.get("scope", "").split()) or not t.get("refresh_token"):
            return say(False, "RingAt needs to see your calendars, and see and change your events. Try again and leave the boxes ticked.")
        me = google("GET", GC + "/users/me/calendarList/primary", t["access_token"], who="gc")
    except SheetError as e:
        return say(False, str(e) + (" Turn on the Google Calendar API in Google Cloud, wait a few minutes, and try again." if getattr(e, "status", 0) == 403 else ""))
    if get_kv("gc_email") != me.get("id", ""):
        set_kv("gc_camps", "")                        # another account: its calendar has none of these yet
    set_kv("gc_refresh", t["refresh_token"]); set_kv("gc_email", me.get("id", "")); set_kv("gc_error", "")
    gc_seen.clear()
    calendar_sync()
    return say(True, "Your Google Calendar shows in RingAt now, and what you schedule in RingAt goes to Google." + (f" One thing did not work yet: {get_kv('gc_error')}" if get_kv("gc_error") else ""))


def calendar_disconnect():
    with gc_lock:
        try:
            push_campaigns(False)
            if not get_kv("gs_refresh"):
                requests.post("https://oauth2.googleapis.com/revoke", data={"token": get_kv("gc_refresh")}, timeout=10)
        except (SheetError, requests.RequestException):
            log.warning("Google Calendar was not told about the disconnect")
        for k in ("gc_refresh", "gc_email", "gc_error", "gc_camps", "gc_tasks"):
            set_kv(k, "")
        gc_seen.clear()


def side_by_side(items):
    """Where each timed item goes in a day column. Ones that overlap share the width."""
    out, group, end = [], [], -1
    def close():
        lanes = max((x["lane"] for x in group), default=0) + 1
        for x in group:
            out.append(x | {"left": round(100 * x["lane"] / lanes, 2), "width": round(100 / lanes, 2)})
    for x in (dict(i) for i in items if i["at"]):
        a = minutes(x["at"])
        b = min(1440, a + max(x["mins"], 30))                 # short ones still get room for their text
        if a >= end:
            close()
            group, end = [], -1
        busy = {g["lane"] for g in group if g["b"] > a}
        x |= {"b": b, "lane": next(n for n in range(len(group) + 1) if n not in busy), "top": a * HOUR_PX / 60, "height": (b - a) * HOUR_PX / 60 - 2}
        group.append(x)
        end = max(end, b)
    close()
    return out


@app.get("/calendar")
def calendar_page():
    today, view = goal_today(time.time()), request.args.get("view", "day")
    try:
        at = datetime.strptime(request.args.get("at", ""), "%Y-%m-%d").date()
        at = at if 2000 <= at.year <= 2100 else today
    except ValueError:
        at = today
    sunday = lambda d: d - timedelta(days=(d.weekday() + 1) % 7)
    if view == "month":
        one_ = at.replace(day=1)
        end = (one_ + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        first, last, title = sunday(one_), sunday(end) + timedelta(days=6), f"{at:%B %Y}"
        back_, on = (one_ - timedelta(days=1)).replace(day=1), end + timedelta(days=1)
    elif view == "week":
        first = sunday(at)
        last, back_, on = first + timedelta(days=6), at - timedelta(days=7), at + timedelta(days=7)
        title = f"{first:%B %-d} to {last:%-d}, {last.year}" if first.month == last.month else f"{first:%B %-d} to {last:%B %-d}, {last.year}"
    else:
        view, first, last, title, back_, on = "day", at, at, f"{at:%A, %B %-d, %Y}", at - timedelta(days=1), at + timedelta(days=1)
    found, error = calendar_items(first, last), ""
    if gc_on():
        try:
            if one("select 1 from tasks"):
                calendar_sync()
                found = calendar_items(first, last)
            for d, item in google_items(first, last):
                found[d].append(item)
        except SheetError as e:
            error = str(e)
        for items in found.values():
            items.sort(key=lambda x: (x["at"], x["kind"] == "camp", x["title"].lower()))
    days = [dict(d=d, iso=d.isoformat(), today=d == today, other=view == "month" and d.month != at.month, entries=items, free=[i for i in items if not i["at"]], timed=side_by_side(items) if view != "month" else [])
            for d, items in found.items()]
    now = datetime.now(ZoneInfo(DEFAULT_TZ))
    return render_template("calendar.html", error=error or (get_kv("gc_error") if gc_on() else ""), google=dict(ready=bool(GOOGLE_ID and GOOGLE_SECRET), on=gc_on(), email=get_kv("gc_email"), tasks=get_kv("gc_tasks") != "off", ended=get_kv("gc_email") and not gc_on()), view=view, at=at.isoformat(), today=today.isoformat(), title=title, back=back_.isoformat(), on=on.isoformat(), days=days, px=HOUR_PX,
                           hours=[clock(f"{h:02}:00").replace(":00", "") for h in range(24)], line=round((now.hour * 60 + now.minute) * HOUR_PX / 60))


@app.post("/calendar/<action>")
def change_calendar(action):
    f = request.form
    if action == "disconnect":
        calendar_disconnect()
        return "", 204
    there = gc_on() and (not f.get("id") or f.get("kind") in ("event", "todo"))          # it goes to Google
    old = one("select * from tasks where id=?", f.get("id", "")) if f.get("id") and not there else None
    if f.get("id") and not old and not there:
        return "That task no longer exists.", 400
    if action == "save":
        title, day, at, mins = short(f.get("title"), 200), f.get("day", ""), f.get("at", ""), f.get("mins", "30")
        try:
            ok = 2000 <= datetime.strptime(day, "%Y-%m-%d").year <= 2100 and len(day) == 10
        except ValueError:
            ok = False
        if not title:
            return "Write what the task is.", 400
        if not ok:
            return "Pick a day.", 400
        if at and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
            return "That time is not right.", 400
        if not mins.isdigit() or not 5 <= int(mins) <= 1440:
            return "That length is not right.", 400
        row = (title, day, at, int(mins), f.get("note", "").strip()[:4000], int(bool(f.get("done"))))
        if there:
            try:
                save_in_google(f, *row)
            except SheetError as e:
                return f"Not saved. {e}", 400
            finally:
                gc_seen.clear()
            return "", 204
        if old:
            q("update tasks set title=?, day=?, at=?, mins=?, note=?, done=? where id=?", *row, old["id"])
        else:
            q("insert into tasks(title,day,at,mins,note,done,created) values(?,?,?,?,?,?,?)", *row, time.time())
        return "", 204
    if action == "delete" and there and f.get("id"):
        try:
            gc("DELETE", f"{GT}/lists/{quote(f.get('cal', ''), safe='')}/tasks/{quote(f['id'], safe='')}" if f["kind"] == "todo" else event_path(f.get("cal", ""), f["id"]))
        except SheetError as e:
            if getattr(e, "status", 0) not in (404, 410):
                return f"Not deleted. {e}", 400
        finally:
            gc_seen.clear()
        return "", 204
    if action in ("done", "delete") and old:
        q("update tasks set done=1-done where id=?" if action == "done" else "delete from tasks where id=?", old["id"])
        return "", 204
    abort(404)


def plural(n):
    return f"{n} contact{'' if n == 1 else 's'}"


def many(sql, rows):
    con = sqlite3.connect(os.path.join(DATA_DIR, "dialer.db"), timeout=20)
    with con:
        con.executemany(sql, rows)
    con.close()


@app.post("/campaigns/<int:i>/<action>")
def change_campaign(i, action):
    s = live_session()
    if action == "start":
        return back(start_session(campaign=i) or ("Connecting your audio now." if ON_COMPUTER else "Ringing your phone now."))
    with lock:
        return change_it(i, action, s)


def change_it(i, action, s):
    c = one("select * from schedules where id=?", i)
    if action in ("delete", "toggle", "lockdown", "unlock") and locked(c):
        return back(lock_message(c))
    if action == "unlock":
        q("update schedules set locked=0, opened=0 where id=?", i)
        return back(f"Lockdown mode is off for {c['name'] or 'this campaign'}." if c else "That campaign no longer exists.")
    if action == "lockdown":
        return back(lock_message(one("select * from schedules where id=?", i)) if lock_down(i) else "Not locked. This campaign has no start ahead. Click Edit to give it a time.")
    if action == "delete":
        if s and s["campaign_id"] == i:
            return back("Stop the running session first." if not c or not c["opened"] else "This campaign is calling right now. Click Turn off lockdown mode first, then stop the session, then delete it.")
        q("delete from schedules where id=?", i)
        q("delete from campaign_leads where campaign_id=?", i)
    elif action == "toggle":
        if c and not c["enabled"] and c["date"] and not next_start(dict(c) | {"enabled": 1, "last_run": ""}, time.time()):
            return back("That date and time has passed. Click Edit to pick a new one.")
        q("update schedules set enabled=1-enabled, locked=0, opened=0 where id=?", i)
        if c and c["date"] and not c["enabled"]:
            q("update schedules set last_run='' where id=?", i)
    return back()


@app.post("/dnc")
def add_dnc():
    phones = {norm_phone(request.form.get("phone"))}
    f = request.files.get("file")
    if f and f.filename:
        phones |= {norm_phone(cell) for row in read_csv(f) for cell in row}
    phones.discard(None)
    with lock:
        for p in phones:
            block(p)
    return back(f"{len(phones)} numbers added to your do-not-call list." if phones else "No valid phone numbers found.")


@app.get("/log.csv")
def export():
    out = io.StringIO()
    w = csv.writer(out)
    safe = lambda v: "'" + v if isinstance(v, str) and v[:1] in "=+-@" and v else v
    w.writerow(["time", "name", "company", "phone", "result", "seconds", "note"])
    for c in q("select c.*, d.name, d.company from calls c left join leads d on d.id=c.lead_id order by c.id"):
        w.writerow([when(c["at"]), safe(c["name"]), safe(c["company"]), c["phone"][1:], c["outcome"], c["duration"], safe(c["note"])])
    return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=call-log.csv"})


init_db()
load_settings()
if CUSTOMER:
    FROM = get_kv("main_number") or None
    CUSTOMER.routes(app, back)
else:
    import customers
    try:
        customers.setup(sys.modules[__name__])
    except Exception:                       # your own dialing never depends on this
        log.exception("customer accounts did not start")
fill_companies()
if E("RUN_SCHEDULER", "yes") == "yes":
    threading.Thread(target=run_scheduler, daemon=True).start()
