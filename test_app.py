import json, io, os, re, tempfile, time
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo
os.environ.update(PUBLIC_URL="https://d.example.com", TWILIO_ACCOUNT_SID="AC" + "0" * 32, TWILIO_AUTH_TOKEN="tok", TWILIO_NUMBER="2125550100",
    MY_PHONE="2125550101", CONNECT_BY="phone", DASHBOARD_PASSWORD="longpassword", RUN_SCHEDULER="no", DATA_DIR=tempfile.mkdtemp())
import pytest
import app as a
from twilio.request_validator import RequestValidator

@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for t in "lists leads dnc schedules sessions calls kv".split(): a.q(f"delete from {t}")
    c = MagicMock(); n = iter(range(1, 99))
    c.calls.create.side_effect = lambda **k: NS(sid=f"ME{next(n)}")
    c.types = {}
    c.lookups.v2.phone_numbers.side_effect = lambda p: NS(fetch=lambda fields: NS(valid=True, line_type_intelligence={"type": c.types.get(p, "landline")}))
    monkeypatch.setattr(a, "client", c); monkeypatch.setattr(a, "headset_seen", 0.0); monkeypatch.setattr(a, "phone_hours", lambda now=None: True); monkeypatch.setattr(a, "hours_ok", lambda s, now=None: True)
    return c

web = a.app.test_client()
AUTH = dict(auth=("me", "longpassword"), headers={"Origin": "https://d.example.com"})
def tw(path, **form):
    sig = RequestValidator("tok").compute_signature("https://d.example.com" + path, form)
    return web.post(path, data=form, headers={"X-Twilio-Signature": sig}).get_data(as_text=True)
def upload(text="phone,name,state\n2125550111,A,NY\n2125550112,B,NY\n"):
    web.post("/lists", data=dict(name="L", scrubbed="1", file=(io.BytesIO(text.encode()), "l.csv")), **AUTH)
    return a.one("select max(id) i from lists")["i"]
def begin():
    assert a.start_session(upload()) == ""
    s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); return s
def nxt(s): return tw(f"/twiml/next?s={s['id']}", CallSid=s["my_sid"])
def last(): return a.one("select * from calls order by id desc limit 1")
def after(s, **f): return tw(f"/twiml/after?s={s['id']}&c={last()['id']}", CallSid=s["my_sid"], **f)

def test_full_run(fresh):
    s = begin(); x = nxt(s)
    assert "+12125550111" in x and 'machineDetection="Enable"' in x and 'hangupOnStar="true"' in x
    c = last()["id"]
    tw(f"/hook/lead?c={c}", CallSid="LEAD1", CallStatus="in-progress")
    tw(f"/hook/amd?c={c}", CallSid="LEAD1", AnsweredBy="machine_start")
    fresh.calls.assert_called_with("LEAD1")                       # voicemail leg hung up, not mine
    x = after(s, DialCallStatus="completed", DialCallDuration="6")
    assert last()["outcome"] == "voicemail" and "Gather" not in x and "/twiml/next" in x
    assert "+12125550112" in nxt(s)
    tw(f"/hook/lead?c={last()['id']}", CallSid="LEAD2", CallStatus="in-progress")
    assert "Gather" in after(s, DialCallStatus="completed", DialCallDuration="60")
    tw(f"/twiml/key?s={s['id']}&c={last()['id']}", CallSid=s["my_sid"], Digits="9")
    assert a.one("select 1 from dnc where phone='+12125550112'")
    assert "No more leads" in nxt(s) and not a.live_session()

def test_amd_never_hangs_up_on_me(fresh):
    s = begin(); nxt(s); tw(f"/hook/amd?c={last()['id']}", CallSid=s["my_sid"], AnsweredBy="machine_start")
    fresh.calls.assert_not_called()

def test_events_out_of_order():
    s = begin(); nxt(s); c = last()["id"]
    tw(f"/hook/lead?c={c}", CallSid="L", CallStatus="completed", CallDuration="5")
    after(s, DialCallStatus="completed", DialCallDuration="5")
    tw(f"/hook/amd?c={c}", CallSid="L", AnsweredBy="machine_start")
    assert last()["outcome"] == "voicemail"

def test_no_answer_and_star_while_ringing():
    s = begin(); nxt(s); after(s, DialCallStatus="no-answer"); assert last()["outcome"] == "no answer"
    nxt(s); after(s, DialCallStatus="completed"); assert last()["outcome"] == "you skipped"

def test_i_do_not_pick_up(fresh):
    a.start_session(upload())
    for i in range(3):
        s = a.live_session(); tw(f"/hook/me?s={s['id']}", CallSid=s["my_sid"]); a.tick(time.time() + 30)
    assert not a.live_session() and fresh.calls.create.call_count == 3 and not a.q("select * from calls")

def test_drop_reconnects_and_stale_call_cannot_dial():
    s = begin(); tw(f"/hook/me?s={s['id']}", CallSid=s["my_sid"])
    assert a.live_session()["status"] == "retrying" and "Dial" not in nxt(s)
    a.tick(time.time() + 30); assert a.live_session()["my_sid"] != s["my_sid"] and "Dial" not in nxt(s)

def test_cells_dnc_and_repeat_calls(fresh):
    fresh.types["+12125550111"] = "mobile"; s = begin()
    assert "+12125550112" in nxt(s)
    assert a.one("select reason from leads where phone='+12125550111'")["reason"] == "cell phone, no consent"
    after(s, DialCallStatus="busy"); assert "No more leads" in nxt(s)   # once per session
    fresh.types["+12125550113"] = "mobile"
    assert a.next_lead(upload("phone,consent\n2125550113,yes\n"))[0]
    a.block("+12125550114"); assert not a.next_lead(upload("phone\n2125550114\n"))[0]

def test_waits_for_start_time():
    a.start_session(upload(), time.time() + 40); s = a.live_session()
    tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); x = nxt(s)
    assert "<Pause" in x and "Dial" not in x

def test_schedule():
    ts = lambda h, m, s=0, d=21: datetime(2026, 12, d, h, m, s, tzinfo=ZoneInfo("America/New_York")).timestamp()
    sch = dict(tz="America/New_York", days="01234", at="09:00", date="", last_run="")
    assert a.due(sch, ts(9, 0)) == ts(9, 0) == a.due(sch, ts(8, 59, 10)); assert not a.due(sch, ts(8, 58)); assert not a.due(sch, ts(9, 6))
    assert not a.due(sch, ts(9, 0, 0, 20)); assert not a.due(dict(sch, last_run="2026-12-21"), ts(9, 1))
    a.q("insert into schedules(list_id,days,at,tz) values(?,?,?,?)", upload(), "01234", "09:00", "America/New_York")
    a.tick(ts(8, 59, 5)); a.tick(ts(9, 0, 5)); assert len(a.q("select * from sessions")) == 1

def test_security():
    assert web.post("/twiml/next?s=1").status_code == 403 and web.get("/").status_code == 401
    assert web.post("/session/stop", auth=("x", "longpassword"), headers={"Origin": "https://evil.com"}).status_code == 403

def test_stop_ends_my_call(fresh):
    s = begin(); web.post("/session/stop", **AUTH); fresh.calls.assert_called_with(s["my_sid"]); assert "Dial" not in nxt(s)

def test_pages():
    s = begin(); nxt(s); r = web.get("/", **AUTH); assert r.status_code == 200 and "Dialing" in r.text; assert web.get("/log.csv", **AUTH).status_code == 200

def test_stops_when_twilio_is_failing():
    a.start_session(upload("phone,state\n" + "".join(f"21255501{i},NY\n" for i in range(20, 30))))
    s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1")
    for _ in range(5): nxt(s); after(s, DialCallStatus="failed")
    assert "stopped" in nxt(s) and not a.live_session()
    assert a.one("select count(*) n from leads where status in ('new','retry')")["n"] == 10

@pytest.fixture
def computer(monkeypatch):
    monkeypatch.setattr(a, "ON_COMPUTER", True); monkeypatch.setattr(a, "PRESS_TO_START", False); monkeypatch.setattr(a, "MY_TRIES", 15)

def test_computer_dials_with_no_key(fresh, computer):
    a.start_session(upload()); s = a.live_session()
    assert fresh.calls.create.call_args.kwargs["to"] == "client:dialer"
    x = tw(f"/twiml/welcome?s={s['id']}", CallSid=s["my_sid"]); assert "Gather" not in x and "/twiml/begin" in x
    x = tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"]); assert "Gather" not in x and "/twiml/next" in x
    assert "+12125550111" in nxt(s); c = last()["id"]
    tw(f"/hook/lead?c={c}", CallSid="LEAD1", CallStatus="in-progress")
    assert "On the line" in web.get("/headset/state?ready=1", **AUTH).text
    web.post(f"/calls/{c}/hangup", **AUTH); fresh.calls.assert_called_with("LEAD1")
    web.post(f"/calls/{c}/result", data={"result": "interested"}, **AUTH)
    x = after(s, DialCallStatus="completed", DialCallDuration="30")
    assert last()["outcome"] == "interested" and "Gather" not in x and "/twiml/next" in x

def test_no_headset_means_no_leads(fresh, computer):
    a.start_session(upload())
    for _ in range(15):
        s = a.live_session(); tw(f"/hook/me?s={s['id']}", CallSid=s["my_sid"]); a.tick(time.time() + 30)
    assert not a.live_session() and not a.q("select * from calls")

def test_token(fresh, computer):
    a.q("delete from kv"); fresh.new_keys.create.return_value = NS(sid="SK1", secret="x" * 32)
    for _ in range(2): assert web.get("/headset/token", **AUTH).json["token"].count(".") == 2
    assert fresh.new_keys.create.call_count == 1 and web.get("/headset/token").status_code == 401

CELL = "+12125550199"
def turn_on():
    a.set_kv("acct_phone", CELL); a.set_kv("acct_ok", CELL); a.set_kv("acct_on", "1")
def rang(fresh): return fresh.calls.create.call_args.kwargs["to"]
def hang_up(s): tw(f"/hook/me?s={s['id']}", CallSid=s["my_sid"])

def test_accountability_calls_phone_over_and_over(fresh, computer):
    turn_on(); a.start_session(upload())
    for i in range(40):                                   # nobody answers: never gives up
        s = a.live_session(); assert rang(fresh) == CELL and s["via"] == "phone"
        hang_up(s); a.tick(time.time() + 20); assert a.live_session()["status"] == "retrying"
        a.tick(time.time() + 31)
    assert fresh.calls.create.call_count == 41 and not a.q("select * from calls")
    s = a.live_session(); assert "Gather" in tw(f"/twiml/welcome?s={s['id']}", CallSid=s["my_sid"])
    tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); assert "+12125550111" in nxt(s)
    after(s, DialCallStatus="busy"); hang_up(s); a.tick(time.time() + 1)      # hangs up partway: called back
    s2 = a.live_session(); assert s2["my_sid"] != s["my_sid"] and rang(fresh) == CELL
    tw(f"/twiml/begin?s={s['id']}", CallSid=s2["my_sid"], Digits="1"); assert "+12125550112" in nxt(s2)
    after(s2, DialCallStatus="busy"); hang_up(s2); n = fresh.calls.create.call_count; a.tick(time.time() + 1)
    assert not a.live_session() and fresh.calls.create.call_count == n         # leads done: calls stop

def test_accountability_prefers_computer(fresh, computer):
    turn_on(); a.headset_seen = time.time(); a.start_session(upload()); s = a.live_session()
    assert rang(fresh) == "client:dialer" and "Gather" not in tw(f"/twiml/welcome?s={s['id']}", CallSid=s["my_sid"])
    a.headset_seen = time.time(); hang_up(s); a.headset_seen = time.time(); a.tick(time.time() + 1); assert rang(fresh) == CELL   # looked connected, did not answer
    s = a.live_session(); hang_up(s); a.headset_seen = time.time() + 31; a.tick(time.time() + 31); assert rang(fresh) == "client:dialer"  # came back

def test_accountability_off_or_unconfirmed(fresh, computer):
    turn_on(); web.post("/accountability/toggle", **AUTH); a.start_session(upload()); assert rang(fresh) == "client:dialer"
    a.set_kv("acct_on", "1"); a.set_kv("acct_ok", ""); assert a.backup_phone() is None

def test_accountability_no_cancel_key_and_night_stops(fresh, computer, monkeypatch):
    turn_on(); a.start_session(upload()); s = a.live_session()
    x = tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="0"); assert "/twiml/welcome" in x and a.live_session()["status"] == "calling_you"
    tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s); after(s, DialCallStatus="completed", DialCallDuration="9", DialBridged="true")
    tw(f"/twiml/key?s={s['id']}&c={last()['id']}", CallSid=s["my_sid"], Digits="0"); assert a.live_session()
    hang_up(a.live_session()); monkeypatch.setattr(a, "phone_hours", lambda now=None: False)
    a.tick(time.time() + 31); assert not a.live_session()

def test_confirming_the_phone(fresh, computer):
    r = web.post("/accountability", data={"phone": "212-555-0199"}, follow_redirects=True, **AUTH); assert "press 1" in r.text
    assert rang(fresh) == CELL and a.backup_phone() is None
    n = a.get_kv("acct_code"); assert "Gather" in tw(f"/twiml/confirm?n={n}")
    tw("/twiml/confirm?n=wrong", Digits="1"); tw(f"/twiml/confirm?n={n}", Digits="2"); assert a.backup_phone() is None
    tw(f"/twiml/confirm?n={n}", Digits="1"); assert a.backup_phone() == CELL
    assert 'aria-checked="true"' in web.get("/", **AUTH).text

def test_upgrades_old_database():
    import sqlite3, os
    con = sqlite3.connect(os.path.join(a.DATA_DIR, "dialer.db"))
    con.execute("alter table sessions drop column via"); con.execute("alter table sessions drop column force_phone"); con.commit(); con.close()
    a.init_db(); a.init_db(); assert a.start_session(upload()) == "" and a.live_session()["via"] == "phone"

def test_contacts_and_history():
    lid = upload("phone,name,company,state\n2125550111,Ann Lee,Acme 100%,NY\n2125550112,Bob <b>,Beta,NY\n"); now = time.time()
    lead = a.one("select id from leads where name='Ann Lee'")["id"]
    for days, out, sec in ((3, "voicemail", 6), (1, "interested", 125), (0, "failed", 0)):
        a.q("insert into calls(lead_id,phone,outcome,duration,at) values(?,?,?,?,?)", lead, "+12125550111", out, sec, now - days * 86400)
    get = lambda **k: web.get("/contacts", query_string=k, **AUTH).text
    x = get(); assert "Ann Lee" in x and ">2</td>" in x and "Never" in x and "Bob &lt;b&gt;" in x and "1 to 2 of 2" in x
    assert "Ann Lee" in get(q="(212) 555-0111") and "Bob" not in get(q="555-0111") and "Ann" in get(q="100%") and "No contacts match" in get(q="%%")
    assert "No contacts match" in get(list="999") and get(sort="most").index("Ann") < get(sort="most").index("Bob") and get(sort="least").index("Bob") < get(sort="least").index("Ann")
    assert "Bob" in get(page="99", list=str(lid), sort="drop table")
    h = web.get(f"/contacts/{lead}/history", **AUTH).text
    assert "Called 2 times" in h and "2 min 5 sec" in h and "not counted" in h and a.fulldate(now - 86400) in h and h.index("Interested") < h.index("Voicemail")
    web.post(f"/lists/{lid}/delete", **AUTH); upload("phone,name\n2125550111,Ann Again\n"); assert ">2</td>" in get()   # history kept
    assert web.get("/contacts").status_code == 401
    upload("phone\n" + "".join(f"21255520{i}\n" for i in range(10, 80))); assert "Next" in get() and "51 to 71 of 71" in get(page=2)

def test_periods():
    from datetime import date
    f = lambda *x: tuple(str(v) for v in a.period(*x))
    assert f("day", 1, date(2027, 1, 1)) == ("2026-12-31", "2027-01-01", "Thursday, December 31, 2026")
    assert f("week", 0, date(2026, 12, 21))[:2] == ("2026-12-21", "2026-12-28") and f("week", 1, date(2026, 12, 27))[2] == "Dec 14 to Dec 20, 2026"
    assert f("month", 0, date(2026, 12, 31))[:2] == ("2026-12-01", "2027-01-01") and f("month", 12, date(2026, 12, 31))[2] == "December 2025"
    assert f("month", 1, date(2026, 3, 31))[:2] == ("2026-02-01", "2026-03-01")

def test_report_totals():
    import re as rx
    now = time.time()
    for days, outs in ((0, ["interested", "voicemail", "voicemail", "failed"]), (1, ["no answer"]), (400, ["busy", "answered"])):
        for o in outs: a.q("insert into calls(phone,outcome,at) values('+12125550111',?,?)", o, now - days * 86400)
    get = lambda **k: web.get("/report", query_string=k, **AUTH).text
    dials = lambda x: int(rx.search(r'<dt>Total dials</dt><dd>([\d,]+)', x)[1])
    x = get(view="day"); assert dials(x) == 3 and "1 more did not go through" in x and "In progress" not in x
    assert dials(get(view="day", back="1")) == 1 and dials(get(view="all")) == 6 and "Total" in get(view="all")
    x = get(view="all"); assert sum(int(v) for v in rx.findall(r"</span></td><td><b>(\d+)</b>", x)) == 6
    assert "<dt>Total dials</dt><dd>0</dd>" in get(view="day", back="5") and get(view="x", back="-1") and get(view="month", back="999999")
    assert web.get("/report").status_code == 401

def test_modes_never_both_never_neither():
    on = lambda: web.get("/", **AUTH).text.split("Dialing mode")[1].split("</section>")[0].count('aria-checked="true"')
    assert a.dial_mode() == "auto" and on() == 1
    for press, want in (("manual", "manual"), ("manual", "auto"), ("auto", "manual"), ("auto", "auto")):
        web.post(f"/mode/{press}", **AUTH); assert a.dial_mode() == want and on() == 1
    assert web.post("/mode/x", **AUTH).status_code == 404

def test_manual_waits_for_result_on_computer(fresh, computer):
    a.set_kv("mode", "manual"); s = begin(); a.set_kv("mode", "auto")       # session keeps its mode
    x = nxt(s); assert "+12125550111" in x and "machineDetection" not in x and "amd" not in x
    c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="LEAD1", CallStatus="in-progress")
    after(s, DialCallStatus="completed", DialCallDuration="40")
    for _ in range(3): x = nxt(s); assert "<Pause" in x and "Dial" not in x
    assert web.get("/headset/state").status_code == 401; t = web.get("/headset/state?ready=1", **AUTH).text; assert "Mark this call" in t and "Not interested" in t and "Manual mode" in t
    web.post(f"/calls/{c}/result", data={"result": "not interested"}, **AUTH); assert "+12125550112" in nxt(s)
    assert a.one("select status from leads where phone='+12125550111'")["status"] == "done"
    c = last()["id"]; web.post(f"/calls/{c}/result", data={"result": "call back"}, **AUTH)       # marked while still talking
    after(s, DialCallStatus="completed", DialCallDuration="9"); assert "No more leads" in nxt(s) and last()["outcome"] == "call back"

def test_manual_no_answer_still_needs_mark_and_failed_does_not(fresh, computer):
    a.set_kv("mode", "manual"); s = begin(); nxt(s); after(s, DialCallStatus="no-answer"); assert "Dial" not in nxt(s)
    web.post(f"/calls/{last()['id']}/result", data={"result": "no answer"}, **AUTH); assert "+12125550112" in nxt(s)
    after(s, DialCallStatus="failed"); assert "No more leads" in nxt(s)

def test_manual_on_phone(fresh, computer):
    turn_on(); a.set_kv("mode", "manual"); s = begin(); assert s["via"] == "phone"; nxt(s); c = last()["id"]
    after(s, DialCallStatus="completed", DialCallDuration="30"); x = nxt(s); assert "Mark this call" in x and "n=1" in x
    x = tw(f"/twiml/next?s={s['id']}&n=1", CallSid=s["my_sid"]); assert "Gather" in x and "<Say" not in x
    tw(f"/twiml/key?s={s['id']}&c={c}", CallSid=s["my_sid"], Digits="7"); assert "Dial" not in nxt(s)
    hang_up(s); a.tick(time.time() + 1); s2 = a.live_session()                      # hung up without marking: asked again
    tw(f"/twiml/begin?s={s['id']}", CallSid=s2["my_sid"], Digits="1"); assert "Mark this call" in nxt(s2)
    tw(f"/twiml/key?s={s['id']}&c={c}", CallSid=s2["my_sid"], Digits="4"); assert "+12125550112" in nxt(s2)

def test_autopilot_goes_straight_on_when_marked(fresh, computer):
    s = begin(); x = nxt(s); assert 'machineDetection="Enable"' in x; c = last()["id"]
    tw(f"/hook/lead?c={c}", CallSid="L", CallStatus="in-progress"); web.post(f"/calls/{c}/result", data={"result": "interested"}, **AUTH)
    assert "<Pause" not in after(s, DialCallStatus="completed", DialCallDuration="30") and "+12125550112" in nxt(s)

def test_adds_mode_to_old_database():
    import sqlite3, os
    con = sqlite3.connect(os.path.join(a.DATA_DIR, "dialer.db")); con.execute("alter table sessions drop column mode"); con.execute("alter table calls drop column marked"); con.commit(); con.close()
    a.init_db(); a.init_db(); assert a.start_session(upload()) == "" and a.live_session()["mode"] == "auto"

def test_blocking_still_works_without_its_section(fresh):
    lid = upload(); x = web.get("/", **AUTH).text; assert 'data-view="blocked"' not in x and "#blocked" not in x
    web.post("/dnc", data={"phone": "2125550111"}, **AUTH)                    # the Do not call button in Recent calls
    s = begin(); assert "+12125550112" in nxt(s) and a.one("select 1 from dnc where phone='+12125550111'")

@pytest.fixture
def clean_settings():
    yield
    a.q("delete from kv"); a.load_settings()
GOOD = dict(hour_start="8", hour_end="18", ring="20", wrap="9", again="45", tz="America/Chicago")

def test_settings_save_apply_and_reset(fresh, computer, clean_settings):
    before = a.settings(); post = lambda **k: web.post("/settings", data=k, follow_redirects=True, **AUTH).text
    assert "Settings saved" in post(**GOOD)
    want = {k: int(v) if v.isdigit() else v for k, v in GOOD.items()}; assert a.settings() == want
    a.load_settings(); assert a.settings() == want                                  # survives a restart
    s = begin(); assert 'timeout="20"' in nxt(s); c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="L", CallStatus="in-progress")
    assert 'length="9"' in after(s, DialCallStatus="completed", DialCallDuration="30")
    for bad in (dict(hour_start="7"), dict(hour_end="22"), dict(hour_start="18"), dict(ring="5"), dict(wrap="x"), dict(again="1"), dict(tz="Mars")):
        assert "Not saved" in post(**(GOOD | bad)) and a.settings() == want
    a.set_kv("mode", "manual"); post(reset="1"); assert a.settings() == before and a.dial_mode() == "manual"

def test_first_and_last_dial(monkeypatch):
    tz = ZoneInfo("America/New_York"); t = lambda d, h, m: datetime(2026, 12, d, h, m, tzinfo=tz).timestamp()
    add = lambda at, o="voicemail": a.q("insert into calls(phone,outcome,at) values('+12125550111',?,?)", o, at)
    class Now(datetime):
        @classmethod
        def now(cls, z=None): return datetime(2026, 12, 22, 17, 0, tzinfo=z)
    monkeypatch.setattr(a, "datetime", Now)
    for at in (t(22, 11, 30), t(22, 9, 1), t(21, 10, 15)): add(at)
    add(t(22, 8, 0), "failed")                                             # never went through: not the first dial
    get = lambda v: web.get("/report", query_string={"view": v}, **AUTH).text
    x = get("day"); assert "<dd>9:01 AM</dd>" in x and "<dd>11:30 AM</dd>" in x and "8:00 AM" not in x
    add(t(22, 16, 45), "dialing"); x = get("day"); assert "<dd>9:01 AM</dd>" in x and "<dd>4:45 PM</dd>" in x and "11:30 AM" not in x
    x = get("week"); assert x.count("10:15 AM") == 4 and x.count("9:01 AM") == 2 and x.count("4:45 PM") == 2

def disp(action="", **k): return web.post("/dispositions" + action, data=k, follow_redirects=True, **AUTH).text

def test_custom_disposition_everywhere(fresh, computer):
    assert "Booked Demo added" in disp(name="  Booked   Demo ", then="done") and "Gatekeeper added" in disp(name="gatekeeper", then="retry")
    a.set_kv("mode", "manual"); s = begin(); nxt(s); c = last()["id"]; after(s, DialCallStatus="completed", DialCallDuration="30")
    t = web.get("/headset/state", **AUTH).text; assert 'data-result="Booked Demo"' in t
    web.post(f"/calls/{c}/result", data={"result": "nonsense"}, **AUTH); assert "Dial" not in nxt(s)
    web.post(f"/calls/{c}/result", data={"result": "Booked Demo"}, **AUTH); assert "+12125550112" in nxt(s)
    st = lambda p: a.one("select status from leads where phone=?", p)["status"]; assert st("+12125550111") == "done"
    web.post(f"/calls/{last()['id']}/result", data={"result": "gatekeeper"}, **AUTH); assert st("+12125550112") == "done"
    x = web.get("/report?view=day", **AUTH).text; assert "Booked Demo" in x and "Gatekeeper" in x
    disp("/delete", name="Booked Demo"); assert "Booked Demo" in web.get("/report?view=day", **AUTH).text and "Booked Demo" not in a.results()

def test_disposition_rules():
    for bad in ("", "Interested", "BUSY", "dials", "<b>x</b>", "x" * 31, "_x"): assert "Not added" in disp(name=bad, then="done"), bad
    disp(name="Fine", then="done"); assert "Not added" in disp(name="fine", then="done")
    disp("/toggle", name="do not call"); assert "do not call" in a.results()
    disp("/delete", name="interested"); assert "interested" in a.results()
    for n in ("interested", "not interested", "call back", "voicemail", "no answer"): disp("/toggle", name=n)
    assert a.results() == ["do not call", "Fine"] and "Keep at least one" in disp("/toggle", name="Fine") and "Keep at least one" in disp("/delete", name="Fine")
    disp("/toggle", name="interested"); assert a.results()[0] == "interested"
    for i in range(20): disp(name=f"Own {i}", then="done")
    assert len([d for d in a.dispositions() if d["own"]]) == 12

def test_phone_keys_follow_dispositions(fresh, computer):
    disp(name="Booked", then="done"); key = {d["name"]: d["key"] for d in a.dispositions()}; assert key["Booked"] == "6" and key["interested"] == "1"
    disp("/toggle", name="call back"); key = {d["name"]: d["key"] for d in a.dispositions()}; assert key["Booked"] == "2" and key["call back"] == ""
    for i in range(12): disp(name=f"Own {i}", then="done")
    keys = [d["key"] for d in a.dispositions() if d["key"]]; assert len(keys) == len(set(keys)) == 10
    turn_on(); a.set_kv("mode", "manual"); s = begin(); nxt(s); c = last()["id"]; after(s, DialCallStatus="completed", DialCallDuration="30")
    assert "2 Booked." in nxt(s) and "call back" not in nxt(s)
    tw(f"/twiml/key?s={s['id']}&c={c}", CallSid=s["my_sid"], Digits="2"); assert last()["outcome"] == "Booked"

def test_autopilot_marks_conversations_by_length(fresh, computer):
    s = begin()
    for secs, want in (("59", "answered"), ("60", "conversation")):
        nxt(s); c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="L", CallStatus="in-progress")
        after(s, DialCallStatus="completed", DialCallDuration=secs); assert last()["outcome"] == want
    x = web.get("/report?view=day", **AUTH).text; assert "<dt>Conversations (1 minute or more)</dt><dd>1</dd>" in x
    web.post(f"/calls/{last()['id']}/result", data={"result": "interested"}, **AUTH)      # your own result wins, still a long call
    x = web.get("/report?view=day", **AUTH).text; assert last()["outcome"] == "interested" and "or more)</dt><dd>1</dd>" in x

def test_long_voicemail_is_not_a_conversation(fresh, computer):
    s = begin(); nxt(s); c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="L", CallStatus="in-progress"); tw(f"/hook/amd?c={c}", CallSid="L", AnsweredBy="machine_start")
    after(s, DialCallStatus="completed", DialCallDuration="75"); assert last()["outcome"] == "voicemail"
    assert "or more)</dt><dd>0</dd>" in web.get("/report?view=day", **AUTH).text

def test_old_long_answers_become_conversations():
    a.q("insert into calls(phone,outcome,duration,at) values('+12125550111','answered',90,?)", time.time())
    a.q("insert into calls(phone,outcome,duration,at) values('+12125550111','answered',20,?)", time.time())
    a.init_db(); assert [r["outcome"] for r in a.q("select outcome from calls order by id")] == ["conversation", "answered"]

FIVE = "phone,name,state\n" + "".join(f"212555013{i},P{i},NY\n" for i in range(5))
def camp(path="", **k): return web.post("/campaigns" + path, data=k, follow_redirects=True, **AUTH).text
def new_camp(**k): camp(**({"name": "C", "when": "hand", "at": "09:00", "tz": "America/New_York"} | k)); return a.one("select max(id) i from schedules")["i"]
def go(cid):
    camp(f"/{cid}/start"); s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); return s
def dialed(): return [r["phone"][-1] for r in a.q("select phone from calls order by id")]

def test_number_of_leads_per_session(monkeypatch):
    cid = new_camp(list_id=upload(FIVE), max_leads="2"); s = go(cid)
    nxt(s); after(s, DialCallStatus="failed")                                   # did not go through: not counted
    for _ in range(2): assert "Dial" in nxt(s); after(s, DialCallStatus="no-answer")
    assert "All 2 leads" in nxt(s) and not a.live_session() and dialed() == ["0", "1", "2"]
    s = go(cid); nxt(s); assert dialed()[-1] == "3"                              # next session carries on

def test_limit_from_list_and_when_phone_drops(fresh, computer):
    turn_on(); lid = upload(FIVE); assert "Enter how many" in web.post(f"/lists/{lid}/start", data={"max_leads": "0"}, follow_redirects=True, **AUTH).text
    web.post(f"/lists/{lid}/start", data={"max_leads": "1"}, **AUTH); s = a.live_session()
    tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s); after(s, DialCallStatus="busy"); hang_up(s); a.tick(time.time() + 1)
    assert not a.live_session() and len(dialed()) == 1                          # done: does not ring the mobile again

def test_manual_marks_last_lead_before_limit_ends(fresh, computer):
    a.set_kv("mode", "manual"); s = go(new_camp(list_id=upload(FIVE), max_leads="1")); nxt(s); after(s, DialCallStatus="completed", DialCallDuration="30")
    assert "Dial" not in nxt(s) and a.live_session(); web.post(f"/calls/{last()['id']}/result", data={"result": "interested"}, **AUTH); assert "is done" in nxt(s)

def test_picked_contacts():
    upload(FIVE); upload("phone,name\n2125550141,Other\n"); ids = {r["name"]: r["id"] for r in a.q("select id,name from leads")}
    a.q("update leads set status='done', attempts=3 where name='P3'"); a.block("+12125550134")
    x = camp("/pick", campaign="new", name="Hot", do="add", ids=f"{ids['P1']},{ids['P3']},{ids['P4']},{ids['Other']},999"); assert "Added 4 contacts to Hot" in x and "1 of them will not" in x
    c = a.one("select * from schedules"); assert c["picked"] and a.due(c, time.time()) is None
    assert "Picked" not in camp("/pick", campaign=str(c["id"]), do="add", ids=str(ids["P1"])) and a.one("select count(*) n from campaign_leads")["n"] == 4
    f = lambda: web.get(f"/contacts?list=c{c['id']}", **AUTH).text; assert "Other" in f() and "P0" not in f()
    assert set(web.get(f"/contacts/ids?list=c{c['id']}", **AUTH).json) == {ids[k] for k in ("P1", "P3", "P4", "Other")}
    camp("/pick", campaign=str(c["id"]), do="remove", ids=str(ids["Other"])); assert "Other" not in f()
    camp(f"/{c['id']}", name="Hot 2", when="repeat", days="0", at="10:30", tz="America/Chicago", max_leads="9"); n = a.one("select * from schedules"); assert (n["name"], n["days"], n["picked"], n["max_leads"]) == ("Hot 2", "0", 1, 9)
    s = go(c["id"]); nxt(s); after(s, DialCallStatus="busy"); nxt(s); after(s, DialCallStatus="busy"); assert "No more leads" in nxt(s) and dialed() == ["1", "3"]
    assert "Hot 2" in web.get("/live", **AUTH).json["live"]
    assert "Tick at least" in camp("/pick", campaign="new", name="x", do="add", ids="") and "Give the new" in camp("/pick", campaign="new", do="add", ids=str(ids["P1"]))

def test_campaign_rules_and_schedule():
    lid = upload(FIVE); bad = lambda **k: camp(**({"list_id": lid, "when": "repeat", "days": "0", "at": "09:00", "tz": "America/New_York"} | k))
    for k in (dict(max_leads="-1"), dict(max_leads="x"), dict(list_id="99"), dict(when="once"), dict(when="once", date="2020-01-01"), dict(tz="Mars"), dict(days="")): assert "Not saved" in bad(**k), k
    assert not a.q("select 1 from schedules")
    cid = new_camp(name="", list_id=lid, when="repeat", days=["0", "1", "2", "3", "4"], max_leads="3"); c = a.one("select * from schedules"); assert c["name"] == "L"
    t = datetime(2026, 12, 21, 9, 0, 5, tzinfo=ZoneInfo("America/New_York")).timestamp(); a.tick(t); s = a.live_session(); assert s["campaign_id"] == cid and s["max_leads"] == 3
    assert "Stop the running" in camp(f"/{cid}/delete"); assert a.one("select last_run r from schedules")["r"]
    camp(f"/{cid}", name="N", list_id=lid, when="repeat", days="0", at="15:00", tz="America/New_York"); assert a.one("select last_run r from schedules")["r"] == ""

def test_lockdown_until_it_starts(monkeypatch):
    t = datetime(2026, 12, 21, 8, 0, tzinfo=ZoneInfo("America/New_York")).timestamp(); clock_ = [t]; monkeypatch.setattr(a.time, "time", lambda: clock_[0])
    lid = upload(); get = lambda i: a.one("select * from schedules where id=?", i); form = dict(name="Morning", list_id=lid, when="repeat", days=["0", "1"], at="09:00", tz="America/New_York")
    i = new_camp(**form); x = web.get("/", **AUTH).text; assert f"/campaigns/{i}/lockdown" in x and 'name="lockdown"' in x and "On and locked" not in x
    assert "while its scheduled session is running. Next one: Today at 9:00 AM" in camp(f"/{i}/lockdown"); x = web.get("/", **AUTH).text
    assert "On and locked" in x and all(f'/campaigns/{i}{p}"' not in x for p in ("/toggle", "/delete", "/lockdown", "")) and f"/campaigns/{i}/start" in x
    for p, k in (("/toggle", {}), ("/delete", {}), ("", form | {"when": "hand"}), ("", form | {"at": "23:00"})): assert "lockdown mode" in camp(f"/{i}{p}", **k); c = get(i); assert c["enabled"] and c["at"] == "09:00" and c["days"] == "01"
    assert "Not deleted" in web.post(f"/lists/{lid}/delete", follow_redirects=True, **AUTH).text and a.one("select 1 from lists where id=?", lid)
    clock_[0] = t + 3541; a.tick(); s = a.live_session(); assert s["campaign_id"] == i and not get(i)["locked"]                                       # it starts, and the lock is gone
    web.post("/session/stop", **AUTH); assert not a.live_session(); camp(f"/{i}/toggle"); assert not get(i)["enabled"]; camp(f"/{i}/delete"); assert not get(i)

def test_lockdown_from_the_form_missed_start_and_no_time(monkeypatch):
    t = datetime(2026, 12, 21, 8, 0, tzinfo=ZoneInfo("America/New_York")).timestamp(); clock_ = [t]; monkeypatch.setattr(a.time, "time", lambda: clock_[0]); lid = upload()
    get = lambda i: a.one("select * from schedules where id=?", i); once = dict(list_id=lid, when="once", date="2026-12-22", at="10:00", lockdown="1"); i = new_camp(**once)
    camp(f"/{i}/delete"); assert get(i)["locked"] == t + 26 * 3600; clock_[0] = t + 26 * 3600 + 299; camp(f"/{i}/delete"); assert get(i); clock_[0] += 2; camp(f"/{i}/delete"); assert not get(i)      # server was down: not locked for ever
    h = new_camp(list_id=lid, when="hand", lockdown="1"); assert not get(h)["locked"] and "Not locked" in camp(f"/{h}/lockdown"); camp(f"/{h}/delete"); assert not get(h)
    clock_[0] = t; j = new_camp(list_id=lid, when="repeat", days="0"); camp(f"/{j}/toggle"); assert not get(j)["enabled"]; camp(f"/{j}", name="C", list_id=lid, when="repeat", days="0", at="09:00", tz="America/New_York", lockdown="1"); assert get(j)["enabled"] and get(j)["locked"] == t + 3600
    p = a.one("select id from leads limit 1")["id"]; camp("/pick", campaign="new", name="Hot", do="add", ids=str(p)); k = a.one("select max(id) i from schedules")["i"]; camp(f"/{k}", name="Hot", when="repeat", days="0", at="09:00", tz="America/New_York", lockdown="1")
    assert "Not removed" in camp("/pick", campaign=str(k), do="remove", ids=str(p)) and a.one("select 1 from campaign_leads where campaign_id=?", k)

def test_campaigns_upgrade_old_database():
    import sqlite3, os
    lid = upload(); con = sqlite3.connect(os.path.join(a.DATA_DIR, "dialer.db"))
    for t_, cols in (("schedules", ("name", "max_leads", "picked")), ("sessions", ("campaign_id", "max_leads", "title"))):
        for col in cols: con.execute(f"alter table {t_} drop column {col}")
    con.execute("insert into schedules(list_id,days,at,tz) values(?,'01234','09:00','America/New_York')", (lid,)); con.commit(); con.close()
    a.init_db(); a.init_db(); x = web.get("/", **AUTH).text; assert ">L</h3>" in x and "Calls all of them" in x
    s = go(a.one("select id from schedules")["id"]); assert "+12125550111" in nxt(s)

def test_any_past_result_can_be_called_again():
    lid = upload(FIVE); cid = new_camp(list_id=lid); results = ["interested", "not interested", "voicemail", "call back", "failed"]
    for round_ in range(5):                                       # same day, over and over
        s = go(cid)
        for want, res in zip("01234", results):
            assert f"+1212555013{want}" in nxt(s)
            if res == "failed": after(s, DialCallStatus="failed")
            else: web.post(f"/calls/{last()['id']}/result", data={"result": res}, **AUTH); after(s, DialCallStatus="completed", DialCallDuration="5")
        assert "No more leads" in nxt(s)                           # each person once per session
    assert len(dialed()) == 25

def test_least_recently_called_go_first():
    cid = new_camp(list_id=upload(FIVE), max_leads="2")
    for _ in range(4):
        s = go(cid)
        for _ in range(2): nxt(s); after(s, DialCallStatus="no-answer")
        nxt(s)
    assert dialed() == list("01234012")

def test_requests_hours_and_consent_still_respected(fresh, monkeypatch):
    fresh.types["+12125550131"] = "mobile"; cid = new_camp(list_id=upload(FIVE)); a.block("+12125550130")
    s = go(cid); assert "+12125550132" in nxt(s); web.post(f"/calls/{last()['id']}/result", data={"result": "do not call"}, **AUTH); after(s, DialCallStatus="completed", DialCallDuration="5")
    for _ in range(2): nxt(s); after(s, DialCallStatus="busy")
    nxt(s); s = go(cid); assert "+12125550133" in nxt(s); after(s, DialCallStatus="busy")
    monkeypatch.setattr(a, "hours_ok", lambda st, now=None: False); assert "outside calling hours" in nxt(s)
    assert "plus 3 that cannot be called" in web.get("/", **AUTH).text

def test_three_a_day_where_the_state_limits_it():
    cid = new_camp(list_id=upload("phone,state\n2125550150,FL\n2125550151,NY\n"))
    for n in range(5):
        s = go(cid)
        while "Dial" in nxt(s): after(s, DialCallStatus="busy")
    assert dialed().count("0") == 3 and dialed().count("1") == 5

def test_next_start():
    ts = lambda d, h, m=0, mo=12, y=2026: datetime(y, mo, d, h, m, tzinfo=ZoneInfo("America/New_York")).timestamp()
    c = dict(id=1, enabled=1, days="01234", at="09:00", tz="America/New_York", date="", last_run="")
    assert a.next_start(c, ts(21, 8)) == ts(21, 9) and a.next_start(c, ts(21, 10)) == ts(22, 9) and a.next_start(c, ts(25, 10)) == ts(28, 9)
    assert a.next_start(c | {"last_run": "2026-12-21"}, ts(21, 8, 59)) == ts(22, 9)
    assert a.next_start(c | {"last_run": "2026-12-21"}, ts(21, 8, 59), {"campaign_id": 1, "start_at": ts(21, 9)}) == ts(21, 9)     # connecting early
    assert a.next_start(c | {"days": "0"}, ts(21, 9, 30)) == ts(28, 9) and a.next_start(c | {"days": ""}, ts(21, 8)) is None and a.next_start(c | {"enabled": 0}, ts(21, 8)) is None
    once = c | {"days": "", "date": "2026-12-23"}; assert a.next_start(once, ts(21, 8)) == ts(23, 9) and a.next_start(once, ts(24, 8)) is None
    assert a.next_start(c | {"days": "0123456"}, ts(13, 12, mo=3, y=2027)) == ts(14, 9, mo=3, y=2027)                                # clocks change overnight

def test_countdown_follows_the_switch():
    lid = upload(); every = [str(d) for d in range(7)]
    one_ = new_camp(name="Early", list_id=lid, when="repeat", days=every, at="00:01"); new_camp(name="By hand", list_id=lid)
    nxt_ = lambda: web.get("/live", **AUTH).json["next"]; assert "Early" in nxt_() and "By hand" not in nxt_() and nxt_().count("data-start") == 1
    new_camp(name="Late", list_id=lid, when="repeat", days=every, at="23:59"); assert nxt_().count("data-start") == 2
    for i in (one_, one_ + 2): camp(f"/{i}/toggle")
    assert "No campaign is turned on" in nxt_()
    a.q("insert into schedules(name,list_id,days,at,tz,date,enabled) values('Old',?,'','09:00','America/New_York','2020-01-01',0)", lid)
    assert "has passed" in camp(f"/{a.one('select max(id) i from schedules')['i']}/toggle")

from fake_twilio import fake
@pytest.fixture
def tel(monkeypatch):
    for t in "numbers pools pool_numbers callbacks".split(): a.q(f"delete from {t}")
    c = fake(["+12125550100", "+13055550101", "+17865550102", "+14155550103"]); c.lookups.v2.phone_numbers.side_effect = lambda p: NS(fetch=lambda fields: NS(valid=True, line_type_intelligence={"type": "landline"}))
    n = iter(range(1, 99)); c.calls.create.side_effect = lambda **k: NS(sid=f"ME{next(n)}"); monkeypatch.setattr(a, "client", c); assert a.sync_numbers() == ""
    yield c
    for t in "numbers pools pool_numbers callbacks".split(): a.q(f"delete from {t}")
def post(path, **k): return web.post(path, data=k, follow_redirects=True, **AUTH).text
def pool(name="P", phones=("+12125550100", "+13055550101", "+17865550102", "+14155550103"), **k):
    post("/pools", name=name, phones=list(phones), **k); return a.one("select max(id) i from pools")["i"]
def used(): return [r["from_phone"] for r in a.q("select from_phone from calls order by id")]
def run_all(cid):
    s = go(cid)
    while "Dial" in (x := nxt(s)): assert f'callerId="{used()[-1]}"' in x; after(s, DialCallStatus="no-answer")

def test_pool_spreads_evenly(tel):
    many_ = "phone,state\n" + "".join(f"21255502{i:02},NY\n" for i in range(12)); p = pool()
    run_all(new_camp(list_id=upload(many_), pool_id=str(p))); u = used(); assert len(u) == 12 and all(u.count(x) == 3 for x in set(u)) and len(set(u)) == 4
    a.q("delete from calls"); post("/pools/default", pool_id=str(p)); run_all(new_camp(list_id=upload(many_))); assert len(set(used())) == 4       # default pool
    a.q("delete from calls"); run_all(new_camp(list_id=upload(many_), pool_id="-1")); assert set(used()) == {a.FROM}                               # main number chosen
    post(f"/pools/{p}", delete="1"); assert a.default_pool() == 0 and a.pick_number(p, {"phone": "+12125550111", "state": ""}) == a.FROM

def test_campaign_calls_from_one_number(tel):
    p = pool("Outbound"); post("/pools/default", pool_id=str(p)); many_ = "phone,state\n" + "".join(f"21255502{i:02},NY\n" for i in range(5)); c = new_camp(name="Miami", list_id=upload(many_), pool_id="+13055550101")
    run_all(c); assert used() == ["+13055550101"] * 5
    x = web.get("/", **AUTH).text; assert "Outbound (4 numbers)" in x and "Default: Outbound" in x and '<option value="+13055550101" selected>(305) 555-0101, FL' in x and "Calls from (305) 555-0101." in x and '<option value="+12125550100"' not in x
    sch = lambda: a.one("select pool_id, caller from schedules where id=?", c); f = dict(name="Miami", list_id=a.one("select max(id) i from lists")["i"], when="hand", at="09:00", tz="America/New_York")
    assert "not on your Twilio account" in post(f"/campaigns/{c}", **f, pool_id="+19995550000") and sch()["caller"] == "+13055550101"
    post(f"/campaigns/{c}", **f, pool_id=str(p)); assert tuple(sch()) == (p, "") and "Calls from the Outbound pool." in web.get("/", **AUTH).text
    post(f"/campaigns/{c}", **f, pool_id="-1"); assert tuple(sch()) == (-1, "") and "Calls from your main number." in web.get("/", **AUTH).text
    post(f"/campaigns/{c}", **f, pool_id="+13055550101"); a.q("update sessions set status='done'"); assert "Miami will call from your default instead" in post("/numbers/release", phone="+13055550101") and tuple(sch()) == (0, "") and a.pick_number(0, {"phone": "+12125550111", "state": ""}, "+13055550101") == a.FROM

def test_payments_shows_where_each_company_stands(tel, monkeypatch):
    see = lambda: web.get("/payments/status", **AUTH).text; assert web.get("/payments/status").status_code == 401
    tel.api.v2010.balance.fetch.return_value = NS(balance="42.5", currency="USD"); tel.usage.records.this_month.list.return_value = [NS(price="18.204")]
    x = see(); assert "<b>$42.50</b> left. $18.20 spent this month." in x and "Not connected yet. It needs your Pledge key" in x and "<input" not in x
    tel.api.v2010.balance.fetch.return_value = NS(balance="-1.2", currency="USD"); assert "<b>-$1.20</b> left. Calls stop when" in see()
    tel.usage.records.this_month.list.side_effect = OSError; assert "spent this month" not in see()
    tel.api.v2010.balance.fetch.side_effect = OSError; assert "Could not read your balance" in see()
    monkeypatch.setattr(a, "PLEDGE_KEY", "k"); assert "off, so nothing is charged. $0 donated" in see(); a.set_kv("goal_on", "1"); assert "Dial goals are on. $0 donated" in see(); a.set_kv("goal_on", "")
    monkeypatch.setattr(a, "client", None); assert see().count("Not connected yet") == 1

def test_pool_matches_area(tel):
    p = pool(match="1"); pick = lambda ph, st="": a.pick_number(p, {"phone": ph, "state": st})
    assert pick("+13055559999") == "+13055550101" and pick("+17865559999") == "+17865550102"       # same area code
    assert pick("+18135559999") in ("+13055550101", "+17865550102")                                # Tampa: same state
    assert pick("+16025559999", "CA") == "+14155550103"                                            # moved: goes by the state in the list
    seen = set()
    for i in range(4):
        n = pick("+16025559999"); seen.add(n); a.q("insert into calls(phone,from_phone,at) values('+16025559999',?,?)", n, time.time())
    assert len(seen) == 4                                                                           # nothing nearby: spread over all
    q_ = pool("No match"); assert a.pick_number(q_, {"phone": "+13055559999", "state": "FL"}) is not None

def test_buy_once_and_release(tel):
    x = web.get("/numbers/search?area=305", **AUTH).text; assert "$1.15" in x and "(305) 555-0160" in x and "Enter a 3-digit" in web.get("/numbers/search?area=1", **AUTH).text
    p = pool(); assert "You bought (305) 555-0160 and it is in P" in post("/numbers/buy", phone="+13055550160", pool_id=str(p)); assert "already own" in post("/numbers/buy", phone="+13055550160")
    assert tel.bought == ["+13055550160"] and tel.owned["+13055550160"].voice_url == "https://d.example.com/twiml/inbound"
    assert "main number" in post("/numbers/release", phone=a.FROM); post("/numbers/release", phone="+13055550160"); assert "+13055550160" not in tel.owned and not a.one("select 1 from pool_numbers where phone='+13055550160'")
    tel.incoming_phone_numbers.create = MagicMock(side_effect=Exception("Insufficient funds")); assert "Not bought. Twilio said: Insufficient funds" in post("/numbers/buy", phone="+13055550161")
    assert web.post("/numbers/buy", data={"phone": "+13055550161"}).status_code == 401

def test_callbacks(tel, computer):
    post("/numbers/callbacks", phone="+13055550101"); assert tel.owned["+13055550101"].voice_url.endswith("/twiml/inbound")
    who = dict(From="+12125550111", To="+13055550101"); turn_on(); a.set_kv("acct_on", "0")
    assert "press 9" in tw("/twiml/inbound", **who); x = tw("/twiml/inbound?go=1", **who); assert CELL in x and "<Dial" in x
    tw("/twiml/inbound/done", DialCallStatus="completed", **who); assert a.one("select result from callbacks")["result"] == "connected"
    assert "Sorry we missed you" in tw("/twiml/inbound/done", DialCallStatus="no-answer", **who)
    tw("/twiml/inbound?go=1", Digits="9", **who); assert a.one("select 1 from dnc where phone='+12125550111'")
    assert "<Dial" not in tw("/twiml/inbound?go=1", From=CELL, To="+13055550101")                   # you calling yourself: no loop
    assert web.post("/twiml/inbound", data=who).status_code == 403
    x = web.get("/numbers", **AUTH).text; assert "Recent callbacks" not in x and "(305) 555-0101" in x and 'aria-checked="true"' in x

def test_registrations(tel):
    get = lambda: web.get("/numbers/registrations", **AUTH).text
    assert get().count("Not started") == 3 and "SHAKEN/STIR submitted. Status: Pending Review" in post("/numbers/register/shaken")
    sh = next(iter(tel.products.values())); assert sh.status == "pending-review" and [r.object_sid for r in sh.things.rows] == ["BUprofile"] and len(sh.nums.rows) == 4 and not tel.ends
    assert "Not sent" in post("/numbers/register/cnam", display="1 Bad Name!") and "Not sent" in post("/numbers/register/integrity", use_case="x", employees="1", volume="5") and len(tel.products) == 1
    tel.owned["+18005550199"] = NS(phone_number="+18005550199", sid="PNtollfree", voice_url=""); a.sync_numbers()
    post("/numbers/register/cnam", display="Mitch Sales"); assert tel.ends[0]["attributes"] == {"cnam_display_name": "Mitch Sales"} and len(list(tel.products.values())[1].nums.rows) == 4      # no toll-free
    post("/numbers/register/integrity", use_case="Telemarketing", employees="1", volume="100"); assert tel.ends[1]["type"] == "voice_integrity_information"
    sh.status = "twilio-approved"; assert "Add this number" not in get()                      # the toll-free one went on the approved profile with Voice Integrity
    tel.owned["+13055550177"] = NS(phone_number="+13055550177", sid="PNlater", voice_url=""); a.sync_numbers(); assert "<span>(305) 555-0177</span><span class=\"pill \">Not added yet" in get() and "Add this number" in get() and "Added 2 numbers to SHAKEN/STIR" in post("/numbers/register/shaken") and len(sh.nums.rows) == 6 and sh.status == "twilio-approved" and len(tel.products) == 3

def test_integrity_sends_everything_twilio_asks_for(tel):
    x = web.get("/numbers/registrations", **AUTH).text; assert "Therapy (Individual+Group)" in x and 'name="notes"' in x and sum(map(len, a.USE_CASES.values())) == len({u for g in a.USE_CASES.values() for u in g}) == 45
    assert "Not sent" in post("/numbers/register/integrity", use_case="", employees="3", volume="150") and not tel.ends
    post("/numbers/register/integrity", use_case="Survey/Research", employees="3", volume="150", notes="  We call\r\nbusiness owners ")
    assert tel.ends[0]["attributes"] == {"use_case": "Survey/Research", "business_employee_count": "3", "average_business_day_call_volume": "150", "notes": "We call business owners"}

CALLS = dict(use_case="Telemarketing", employees="2", volume="80", notes="Owners")
BIZ = dict(name="Mitch Sales LLC", type="Limited Liability Corporation", industry="REAL_ESTATE", id_type="EIN", number="12-3456789", website="mitch.example.com", region="USA_AND_CANADA",
    street="5 Oak St", city="Miami", state="FL", zip="33101", first="Mitch", last="M", title="Owner", position="CEO", email="m@example.com", phone="(305) 555-0123", **CALLS)
def regs(): return web.get("/numbers/registrations", **AUTH).text
def vi(tel): return next((p for p in tel.products.values() if p.policy_sid == a.REGISTRATIONS["integrity"][1]), None)
BIZ_LABELS = ("Legal business name", "Address Street 1", "Address City", "Address State or Province", "Address Postal Code", "Business type", "Business industry", "Business registration ID type",
    "Business registration number", "Business regions of operations", "Business website", "First name", "Last name", "Email", "Phone number", "Business title", "Job position", "Use case", "Business employee count", "Average business day call volume", "Notes")
def card(x): return x[x.index("<h3>Voice Integrity</h3>"):x.index("<h3>SHAKEN/STIR</h3>")]

@pytest.mark.parametrize("profile", ["twilio-approved", "draft", "twilio-rejected", None])
def test_business_form_is_always_in_voice_integrity(tel, monkeypatch, profile):
    c = fake(profile=profile); monkeypatch.setattr(a, "client", c); x = card(regs())
    assert all(l in x for l in BIZ_LABELS) and 'action="/numbers/integrity"' in x and 'name="number"' in x and "123456789" not in x
    monkeypatch.setattr(c.trusthub.v1.end_users, "side_effect", Exception("boom")); assert 'name="number"' in card(regs())      # even when Twilio's copy cannot be read

def test_information_twilio_already_approved_goes_straight_in(tel):
    x = card(regs()); assert 'value="Mitch Sales LLC"' in x and "On file, ending in 6789" in x and "This is what Twilio has" in x
    same = dict(CALLS, name="Mitch Sales LLC", id_type="EIN", number="", website="https://example.com", street="1 Main St", city="New York", state="NY", zip="10001", first="Mitch", last="M", phone="2125550123")
    assert "Voice Integrity submitted. Status: Pending Review" in post("/numbers/integrity", **same) and not tel.made and vi(tel).status == "pending-review"
    x = card(regs()); assert ">Pending Review</span>" in x and "24 to 48 business hours" in x and "<dd>Owners</dd>" in x and "<dd>Mitch Sales LLC</dd>" in x and "Ending in 6789" in x and "already submitted" in post("/numbers/integrity", **BIZ)

def test_new_business_information_then_voice_integrity_by_itself(tel):
    x = post("/numbers/integrity", **{**BIZ, "number": "12", "street": "PO Box 5", "website": "http://x.com", "volume": ""}); assert "Not submitted. Check the street address" in x and "EIN or DUNS" in x and "https://" in x and "call volume" in x and not tel.made
    assert "Submitted. Status: Pending Review." in post("/numbers/integrity", **BIZ); b = tel.made["BUbiz0"]
    assert b.status == "pending-review" and b.policy_sid == a.SECONDARY and sorted(r.object_sid for r in b.things.rows) == ["BUprofile", "IT1", "IT2", "RDnew"] and len(tel.profile_things.rows) == 3 and not vi(tel)
    assert tel.ends[0]["attributes"] == {"business_name": "Mitch Sales LLC", "business_identity": "direct_customer", "business_type": "Limited Liability Corporation", "business_industry": "REAL_ESTATE",
        "business_registration_identifier": "EIN", "business_registration_number": "123456789", "business_regions_of_operation": "USA_AND_CANADA", "website_url": "https://mitch.example.com", "social_media_profile_urls": ""}
    assert tel.ends[1]["attributes"]["phone_number"] == "+13055550123" and "123456789" not in str([tuple(r) for r in a.q("select * from kv")])                          # the EIN is not kept
    x = card(regs()); assert ">Pending Review</span>" in x and "Business information: Pending Review" in x and "submits Voice Integrity by itself" in x and "<dd>5 Oak St</dd>" in x and "<dd>Real estate</dd>" in x and "<dd>Telemarketing</dd>" in x and "<form" not in x
    post("/numbers/register/shaken"); assert len(tel.profile_numbers.rows) == 4 and not b.nums.rows                                                                       # the rest stays on the main profile
    a.finish_waiting(); assert not vi(tel)
    b.status = "twilio-approved"; a.finish_waiting(); p = vi(tel); assert p.status == "pending-review" and "BUbiz0" in [r.object_sid for r in p.things.rows] and len(p.nums.rows) == len(b.nums.rows) == 4 and not a.get_kv("vi_wait")
    assert tel.ends[-1]["attributes"] == {"use_case": "Telemarketing", "business_employee_count": "2", "average_business_day_call_volume": "80", "notes": "Owners"}
    n = len(tel.ends); a.finish_waiting(); assert len(tel.ends) == n and "Voice Integrity: Pending Review" in card(regs())

def test_waiting_voice_integrity_shows_a_refusal_and_never_runs_in_a_session(tel, monkeypatch):
    post("/numbers/integrity", **BIZ); b = tel.made["BUbiz0"]; b.status = "twilio-approved"
    monkeypatch.setattr(a, "live_session", lambda: {"id": 1}); a.finish_waiting(); assert not vi(tel); monkeypatch.undo(); monkeypatch.setattr(a, "client", tel)
    make = tel.trusthub.v1.end_users.create.side_effect; tel.trusthub.v1.end_users.create.side_effect = Exception("Bad details"); assert "Twilio said: Bad details" in card(regs()) and a.get_kv("vi_wait")
    tel.trusthub.v1.end_users.create.side_effect = make; x = card(regs()); assert "Bad details" not in x and vi(tel).status == "pending-review"

def test_business_sent_by_the_last_version_still_gets_voice_integrity(tel):
    post("/numbers/integrity", **BIZ); a.q("delete from kv where k='vi_wait'"); x = card(regs()); assert 'name="use_case"' in x and "<dd>5 Oak St</dd>" in x and "Saved." in post("/numbers/integrity", **CALLS) and a.get_kv("vi_wait")

def test_business_information_fixed_and_sent_again(tel):
    tel.evaluation = NS(status="noncompliant", results=[{"passed": False, "failure_reason": "x", "invalid": [{"failure_reason": "Address is not valid"}]}, {"passed": True}])
    assert "Address is not valid." in post("/numbers/integrity", **BIZ) and tel.made["BUbiz0"].status == "draft" and not a.get_kv("vi_wait")
    assert 'value="5 Oak St"' in card(regs()); tel.evaluation = NS(status="compliant", results=[]); post("/numbers/integrity", **BIZ); b = tel.made["BUbiz0"]; assert len(tel.made) == 1 and len(b.things.rows) == 4 and b.status == "pending-review"
    b.status = "twilio-rejected"; x = card(regs()); assert ">Twilio Rejected</span>" in x and 'name="number"' in x; post("/numbers/integrity", **BIZ); assert len(tel.made) == 1 and len(b.things.rows) == 4 and b.status == "pending-review"
    b.status = "twilio-approved"; a.q("delete from kv where k='vi_wait'"); post("/numbers/integrity", **{**BIZ, "city": "Tampa"}); assert len(tel.made) == 2 and a.get_kv("biz_sid") == "BUbiz1"      # approved cannot be edited: a new one

@pytest.mark.parametrize("status", ["draft", "twilio-rejected"])
def test_main_profile_finished_in_ringat(tel, status):
    tel.profile.status = status; assert "Status: Pending Review" in post("/numbers/integrity", **BIZ)
    assert tel.profile.status == "pending-review" and not tel.made and sorted(r.object_sid for r in tel.profile_things.rows) == ["IT1", "IT2", "RDnew"]
    tel.profile.status = "twilio-approved"; a.finish_waiting(); assert vi(tel).status == "pending-review"

def test_business_error_is_shown_and_no_profile(tel, monkeypatch):
    tel.addresses.create.side_effect = Exception("Bad address"); assert "Twilio said: Bad address" in post("/numbers/integrity", **BIZ)
    monkeypatch.setattr(a, "client", fake(profile=None)); assert "Saved, but not submitted" in post("/numbers/integrity", **BIZ) and "No app can do that step" in regs() and 'value="5 Oak St"' in regs()

def test_logo_goes_home():
    x = web.get("/", **AUTH).text; assert '<a id="home" href="/"' in x and x.index('id="home"') < x.index("RingAt</a>") < x.index('data-tab="campaigns"')

def test_statuses_are_twilios_own(tel):
    post("/numbers/register/integrity", **CALLS); p = vi(tel)
    for status, label in a.REG_STATUS.items():
        p.status = status; x = regs(); assert f">{label}</span>" in x and x.count("Not started") == 2
        assert ("24 to 48 business hours" in x) == (status in ("pending-review", "in-review")) and ("<dd>Owners</dd>" in x) == (status not in ("draft", "twilio-rejected"))
    p.status = "in-review"; assert "longer than usual" not in regs(); a.set_kv(f"sent_{p.sid}", time.time() - 6 * 86400); assert "longer than usual" in regs()

def test_registration_can_be_retried_after_an_error(tel):
    make = tel.trusthub.v1.end_users.create; tel.trusthub.v1.end_users.create = MagicMock(side_effect=Exception("Bad details"))
    assert "did not go through. Twilio said: Bad details" in post("/numbers/register/cnam", display="Mitch"); tel.trusthub.v1.end_users.create = make
    post("/numbers/register/cnam", display="Mitch"); p = list(tel.products.values()); assert len(p) == 1 and p[0].status == "pending-review" and len(p[0].things.rows) == 2

def test_registration_needs_business_profile(monkeypatch):
    c = fake(profile="pending-review"); monkeypatch.setattr(a, "client", c); a.sync_numbers()
    assert "approve your Business Profile first" in post("/numbers/register/shaken") and not c.products and "Submit for review</button>" not in web.get("/numbers/registrations", **AUTH).text
    monkeypatch.setattr(a, "client", fake(profile=None)); x = web.get("/numbers/registrations", **AUTH).text; assert "Not started" in x
    c.trusthub.v1.customer_profiles.list.side_effect = Exception("boom"); monkeypatch.setattr(a, "client", c); assert "Could not read" in web.get("/numbers/registrations", **AUTH).text; a.q("delete from numbers")

def shaken_by_twilio(tel, status="twilio-approved"):
    p = tel.trusthub.v1.trust_products.create("Auto", "x", a.REGISTRATIONS["shaken"][1]); p.status = status; p.nums.refuse = True; return p

def test_shaken_added_by_twilio_only_needs_the_profile(tel):
    shaken_by_twilio(tel); get = lambda: web.get("/numbers/registrations", **AUTH).text; assert "Add these 4 numbers" in get()
    assert "Done. Twilio links" in post("/numbers/register/shaken"); assert len(tel.profile_numbers.rows) == 4 and get().count(">Covered</span>") == 4 and "Not added yet" not in get()
    assert "Done." in post("/numbers/register/shaken")                                    # pressing it again is harmless
    tel.owned["+13055550160"] = NS(phone_number="+13055550160", sid="PNnew", voice_url=""); a.sync_numbers(); assert "<span>(305) 555-0160</span><span class=\"pill \">Not added yet" in get() and "Add this number" in get()

def test_number_on_the_approved_profile_is_covered_without_pressing_anything(tel):
    shaken_by_twilio(tel); own = [n.sid for n in tel.owned.values()]; tel.profile_numbers.create(channel_endpoint_sid=own[0]); assert not a.get_kv("shaken_auto")
    s = regs(); s = s[s.index("<h3>SHAKEN/STIR</h3>"):s.index("<h3>CNAM</h3>")]; assert s.count(">Covered</span>") == 1 and s.count("Not added yet") == 3 and "Add these 3 numbers" in s
    [tel.profile_numbers.create(channel_endpoint_sid=n) for n in own[1:]]; s = regs(); assert s.count(">Covered</span>") == 4 and "/numbers/register/shaken" not in s

def test_profile_that_refuses_numbers(tel):
    shaken_by_twilio(tel); tel.profile_numbers.refuse = True; x = post("/numbers/register/shaken"); assert "will not let phone numbers be added to your profile My profile (BUprofile)" in x and "Done" not in x
    good = NS(sid="BUbiz", status="twilio-approved", email="b@example.com", friendly_name="Business"); from fake_twilio import Links; biz = Links("channel_endpoint_sid")
    tel.trusthub.v1.customer_profiles.list.side_effect = lambda limit: [tel.profile, good]
    tel.trusthub.v1.customer_profiles.side_effect = lambda sid: NS(customer_profiles_channel_endpoint_assignment=biz if sid == "BUbiz" else tel.profile_numbers)
    assert "Done." in post("/numbers/register/shaken") and len(biz.rows) == 4 and a.get_kv("profile_sid") == "BUbiz"      # uses the one that works

def test_other_registrations_still_report_a_refusal(tel):
    post("/numbers/register/cnam", display="Mitch"); next(iter(tel.products.values())).nums.refuse = True
    tel.owned["+13055550160"] = NS(phone_number="+13055550160", sid="PNnew", voice_url=""); a.sync_numbers(); assert "CNAM did not go through" in post("/numbers/register/cnam")

def test_list_csv_file():
    raw = "Phone,Name,Notes\n2125550111,Ann <b>,=1+1\n2125550111,Ann again,dup\nbad,Nobody,x\n"
    lid = upload(raw); x = web.get(f"/lists/{lid}/file", **AUTH).text; assert "3 rows" in x and "Ann &lt;b&gt;" in x and "Nobody" in x and "Notes" in x and "exactly as you uploaded" in x
    r = web.get(f"/lists/{lid}/file.csv", **AUTH); assert r.data.decode() == raw and "inline" in r.headers["Content-Disposition"] and r.headers["Content-Type"] == "text/plain; charset=utf-8" and r.headers["X-Content-Type-Options"] == "nosniff" and "l.csv" in r.headers["Content-Disposition"]
    assert ">l.csv</button>" in web.get("/", **AUTH).text and web.get(f"/lists/{lid}/file").status_code == 401 and web.get("/lists/9999/file", **AUTH).status_code == 404
    a.q("delete from list_files"); a.q("update lists set name='Old & list.csv' where id=?", lid); x = web.get(f"/lists/{lid}/file", **AUTH).text; assert "1 row." in x and "rebuilt" in x and "Old  list.csv" in x
    assert web.get(f"/lists/{lid}/file.csv", **AUTH).data.decode().splitlines()[1].startswith("2125550111,Ann")
    big = upload("phone\n" + "".join(f"21255{50000 + i}\n" for i in range(450))); x = web.get(f"/lists/{big}/file?page=3", **AUTH).text; assert "401 to 450 of 450" in x and "Next" not in x
    web.post(f"/lists/{big}/delete", **AUTH); assert not a.q("select 1 from list_files")

def test_contact_profile(tel):
    lid = upload("Mobile,Name,Company,State,Notes,Email,Budget\n(212) 555-0111,Ann <i>Lee,Acme,NY,Met at expo,ann@example.com,\n2125550112,Bob,Beta,NY,other note,b@x.com,5\n"); cid = new_camp(name="Morning", list_id=lid)
    s = go(cid); nxt(s); c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="L", CallStatus="in-progress"); after(s, DialCallStatus="completed", DialCallDuration="125")
    lead = a.one("select id from leads where phone='+12125550111'")["id"]; now = time.time()
    for d, o, sec in ((3, "voicemail", 90), (5, "interested", 20), (6, "failed", 0)): a.q("insert into calls(lead_id,phone,outcome,duration,at,from_phone) values(?,?,?,?,?,'+13055550101')", lead, "+12125550111", o, sec, now - d * 86400)
    tw("/twiml/inbound", From="+12125550111", To="+13055550101"); get = lambda i: web.get(f"/contacts/{i}", **AUTH)
    x = get(lead).text; assert "Ann &lt;i&gt;Lee" in x and "Met at expo" in x and "ann@example.com" in x and "other note" not in x and "Budget" not in x and "Morning" in x
    assert "<dt>Times called</dt><dd>3</dd>" in x and "1 minute or more</dt><dd>1</dd>" in x and "2 min 25 sec" in x and "Called you back</dt><dd>1</dd>" in x and "They called you" in x
    assert "<b>1</b> Conversation" in x and "From (305) 555-0101" in x and "not counted" in x and x.index("They called you") < x.index('data-was="conversation"') < x.index('data-was="voicemail"') < x.index('data-was="interested"')
    a.q("delete from list_files"); assert "Met at expo" not in get(lead).text and "Acme" in get(lead).text                       # older list without its file
    web.post("/dnc", data={"phone": "+12125550111"}, **AUTH); assert "Asked not to be called" in get(lead).text and get(99999).status_code == 404 and web.get(f"/contacts/{lead}").status_code == 401

def test_notes(fresh, computer):
    note = lambda kind, i, t: web.post(f"/notes/{kind}/{i}", data={"note": t}, **AUTH).status_code
    a.q("delete from contact_notes"); upload(); s = begin(); nxt(s); c = last()["id"]; lead = last()["lead_id"]; get = lambda: web.get(f"/contacts/{lead}", **AUTH).text
    assert note("contact", lead, "Call after <New Year>\r\nHas a dog") == 204 and note("call", c, "=Wants a quote") == 204 and note("call", 9999, "x") == 404 and note("calls; drop", c, "x") == 404
    x = get(); assert "Call after &lt;New Year&gt;\nHas a dog</textarea>" in x and "=Wants a quote</textarea>" in x
    t = web.get("/headset/state", **AUTH).text; assert 'class="about">Call after &lt;New Year' in t and "=Wants a quote</textarea>" in t
    after(s, DialCallStatus="completed", DialCallDuration="20"); assert last()["note"] == "=Wants a quote" and "'=Wants a quote" in web.get("/log.csv", **AUTH).text
    other = upload("phone\n2125550111\n"); i = a.one("select id from leads where list_id=?", other)["id"]; assert "Has a dog" in web.get(f"/contacts/{i}", **AUTH).text      # follows the phone number
    note("contact", lead, "  "); assert not a.q("select * from contact_notes") and note("contact", lead, "z" * 9000) == 204 and len(a.contact_note("+12125550111")) == 5000
    a.q("insert into callbacks(phone,to_phone,at) values('+12125550111','+12125550100',?)", time.time()); b = a.one("select max(id) i from callbacks")["i"]; note("callback", b, "Rang me"); assert "Rang me" in get(); a.q("delete from callbacks"); a.q("delete from contact_notes")
    assert web.post(f"/notes/call/{c}", data={"note": "x"}).status_code == 401

def test_only_people_not_called_before():
    lid = upload(FIVE); now = time.time()
    a.q("insert into calls(phone,outcome,at) values('+12125550130','interested',?)", now - 9e6); a.q("insert into calls(phone,outcome,at) values('+12125550131','failed',?)", now - 9e6)
    cid = new_camp(list_id=lid, who="new", max_leads="2"); before = len(dialed()); assert "Only people not called before: 4 left" in web.get("/", **AUTH).text
    def run():
        s = go(cid)
        while "Dial" in (x := nxt(s)): after(s, DialCallStatus="no-answer")
        return x
    run(); run(); assert dialed()[before:] == ["2", "3", "4", "1"]                         # not 0: called long ago. 1 only failed, so it counts as new
    assert "Everyone here has been called before" in run() and len(dialed()) == before + 4
    camp(f"/{cid}", name="C", list_id=lid, when="hand", at="09:00", tz="America/New_York", who="all"); run(); assert len(dialed()) == before + 9     # switched back: everyone

def test_only_new_people_stops_mobile_calls_when_done(fresh, computer):
    turn_on(); s = go(new_camp(list_id=upload(), who="new"))
    for _ in range(2): nxt(s); after(s, DialCallStatus="busy")
    hang_up(s); a.tick(time.time() + 1); assert not a.live_session()

class FakeGoogle:
    """Just enough of Google Sheets: one file with tabs, dates turned into serial numbers the way Sheets does. A picked file is a second one."""
    def __init__(self, title="RingAt daily numbers"): self.formats, self.locked = [], False; self.grid, self.tab, self.dead, self.made, self.size, self.gone, self.more, self.title, self.picked, self.asked = {}, "Daily", False, 0, [1000, 26], False, {}, title, None, []
    def cell(self, a1):
        import re as rx; m = rx.fullmatch(r"([A-Z]+)(\d+)", a1); c = 0
        for ch in m[1]: c = c * 26 + ord(ch) - 64
        return int(m[2]), c
    def fill(self, rows, tab=None):
        g = {(r, c): v for r, line in enumerate(rows, 1) for c, v in enumerate(line, 1) if v is not None}
        if tab: self.more[tab] = g
        else: self.grid = g
    def read(self, rng, how):
        name, rng = rng.rsplit("!", 1); name = name[1:-1].replace("''", "'"); g = self.grid if name == self.tab else self.more[name]; a_, b = rng.split(":")
        show = lambda v: v if how == "FORMULA" or not str(v).startswith("=") else 0
        if a_.isdigit(): lines = [[show(g.get((r, c), "")) for c in range(1, max([c for x, c in g if x == r], default=0) + 1)] for r in range(int(a_), int(b) + 1)]
        else: assert a_ == b; c = self.cell(a_ + "1")[1]; lines = [[show(g[r, c])] if (r, c) in g else [] for r in range(1, max([r for r, _ in g], default=0) + 1)]
        while lines and not [v for v in lines[-1] if v != ""]: lines.pop()
        return {"values": lines} if lines else {}
    def __call__(self, method, url, token=None, **k):
        from urllib.parse import unquote; from datetime import date
        if "oauth2" in url:
            if self.dead: a.set_kv("gs_refresh", ""); raise a.SheetError("Google ended the connection. Click Connect Google Sheets again.")
            return {"access_token": "T", "refresh_token": "R", "scope": a.GOOGLE_SCOPE}
        assert token == "T"
        if url.startswith(a.SHEETS + "/P"): return self.picked(method, url.replace(a.SHEETS + "/P", a.SHEETS + "/S"), token, **k)
        if method == "POST": self.asked.append(url)
        props = {"spreadsheetId": "S", "spreadsheetUrl": "https://docs.google.com/S", "properties": {"title": self.title}, "sheets": [{"properties": {"sheetId": 7 + i, "title": n, "gridProperties": {"rowCount": self.size[0], "columnCount": self.size[1]}}} for i, n in enumerate([self.tab, *self.more])]}
        if url == a.SHEETS: self.made += 1; self.grid, self.gone = {}, False; return props
        if self.gone: e = a.SheetError("gone"); e.status = 404; raise e
        if "fields=" in url: return props
        if url.endswith("values:batchUpdate"):
            for d in k["json"]["data"]:
                rng = d["range"].rsplit("!", 1); name = rng[0][1:-1].replace("''", "'"); g = self.grid if name == self.tab else self.more[name]; r, c = self.cell(rng[1])
                for i, v in enumerate(d["values"][0]):
                    assert r <= self.size[0] and c + i <= self.size[1], "outside the grid"
                    if isinstance(v, str) and len(v) == 10 and v[4] == "-": v = (date.fromisoformat(v) - date(1899, 12, 30)).days
                    g[r, c + i] = v
            return {}
        if url.endswith(":batchUpdate"):
            for x in k["json"]["requests"]:
                if "repeatCell" in x: self.formats.append(x["repeatCell"]["range"]["startColumnIndex"] + 1); assert self.formats[-1] <= self.size[1]
                elif "updateCells" in x:
                    z = x["updateCells"]["start"]; name = [self.tab, *self.more][z["sheetId"] - 7]; g = self.grid if name == self.tab else self.more[name]
                    for i, v in enumerate(x["updateCells"]["rows"][0]["values"]): assert z["columnIndex"] + i < self.size[1]; g[z["rowIndex"] + 1, z["columnIndex"] + 1 + i] = v["userEnteredValue"]["stringValue"]
                elif "insertDimension" in x and x["insertDimension"]["range"]["dimension"] == "COLUMNS":
                    if self.locked: e = a.SheetError("Google said: That range is protected."); e.status = 400; raise e
                    z = x["insertDimension"]["range"]; n = z["endIndex"] - z["startIndex"]; self.size[1] += n; name = [self.tab, *self.more][z["sheetId"] - 7]; assert z["startIndex"] < self.size[1] - n
                    g = self.grid if name == self.tab else self.more[name]; moved = {(r, c + n if c > z["startIndex"] else c): v for (r, c), v in g.items()}; g.clear(); g.update(moved)
                elif "appendDimension" in x: self.size[x["appendDimension"]["dimension"] == "COLUMNS"] += x["appendDimension"]["length"]
                elif "insertDimension" in x:
                    z = x["insertDimension"]["range"]; n = z["endIndex"] - z["startIndex"]; self.size[0] += n; names = [self.tab, *self.more]; name = names[z["sheetId"] - 7]
                    g = self.grid if name == self.tab else self.more[name]; moved = {(r + n if r > z["startIndex"] else r, c): v for (r, c), v in g.items()}; g.clear(); g.update(moved)
                else: assert "copyPaste" in x
            return {}
        rng, how = url.split("/values/")[1].split("?"); return self.read(unquote(rng), how.split("=")[1].split("&")[0])
    def table(self):
        from datetime import date, timedelta; w = max(c for _, c in self.grid); h = [self.grid.get((1, c), "") for c in range(1, w + 1)]; out = {}
        for r in range(2, max(r for r, _ in self.grid) + 1):
            row = dict(zip(h, [self.grid.get((r, c), "") for c in range(1, w + 1)])); out[(date(1899, 12, 30) + timedelta(days=row["Date"])).isoformat()] = row
        return h, out

@pytest.fixture
def gs(monkeypatch):
    g = FakeGoogle(); monkeypatch.setattr(a, "google", g); monkeypatch.setattr(a.requests, "post", lambda *x, **k: None); monkeypatch.setattr(a, "GOOGLE_ID", "id"); monkeypatch.setattr(a, "GOOGLE_SECRET", "sec"); g.now = ["2026-12-22", "12:00"]
    from datetime import date; monkeypatch.setattr(a, "sheet_today", lambda: (date.fromisoformat(g.now[0]), g.now[1])); return g
def dial(day, hour, outcome="voicemail", secs=0): a.q("insert into calls(phone,outcome,duration,at) values('+12125550111',?,?,?)", outcome, secs, datetime.fromisoformat(f"{day}T{hour}:00").replace(tzinfo=ZoneInfo("America/New_York")).timestamp())
def connect():
    u = web.get("/google/connect", **AUTH).headers["Location"]; assert "drive.file" in u and "access_type=offline" in u and "redirect_uri=https%3A%2F%2Fd.example.com%2Fgoogle%2Fcallback" in u
    new = not a.get_kv("gs_sheet"); x = web.get("/google/callback", query_string={"state": a.get_kv("gs_state"), "code": "c"}, **AUTH).text
    if new: assert "choose which sheet" in x and not a.sheet_due() and "Choose a sheet first" in post("/google/send") and "Your new sheet is ready" in post("/google/new")
    return x

def test_sheet_connect_fills_past_days_then_daily(gs):
    dial("2026-12-20", "09:05"); dial("2026-12-20", "16:30", "interested", 200); dial("2026-12-22", "09:00"); assert "is connected" in connect()
    h, t = gs.table(); assert h[:5] == ["Date", "Dials", "First dial", "Last dial", "Talked 1+ minutes"] and set(t) == {"2026-12-20", "2026-12-22"}
    r = t["2026-12-20"]; assert (r["Dials"], r["First dial"], r["Last dial"], r["Talked 1+ minutes"], r["Interested"], r["Voicemail"], r["Busy"]) == (2, "9:05 AM", "4:30 PM", 1, 1, 1, 0)
    assert not a.sheet_due(); gs.now[1] = "20:00"; assert a.sheet_due(); dial("2026-12-22", "17:00", "busy"); a.daily_sheet(); assert gs.table()[1]["2026-12-22"]["Dials"] == 2 and not a.sheet_due() and gs.made == 1
    dial("2026-12-22", "21:00", "no answer"); dial("2026-12-22", "21:05", "failed"); gs.now[:] = ["2026-12-25", "20:01"]; a.set_kv("gs_tried", ""); assert a.sheet_due(); a.daily_sheet()         # server was off two days
    t = gs.table()[1]; assert list(t) == ["2026-12-20", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"] and t["2026-12-22"]["Dials"] == 3 and t["2026-12-24"]["Dials"] == 0 and t["2026-12-24"]["First dial"] == ""

def test_sheet_can_be_rearranged(gs):
    dial("2026-12-22", "09:00"); connect(); h, _ = gs.table(); gs.tab = "Mitch's numbers"
    order = ["My notes", "Voicemail", "Date"] + [x for x in h if x not in ("Voicemail", "Date")]; old = gs.table()[1]["2026-12-22"]; gs.grid = {}
    for c, x in enumerate(order, 1): gs.grid[1, c] = x; gs.grid[2, c] = "good day" if x == "My notes" else (Date_(2026, 12, 22) if x == "Date" else old[x])
    disp(name="Booked demo", then="done"); dial("2026-12-22", "10:00", "Booked demo", 90); assert "up to date" in post("/google/send"); h, t = gs.table(); r = t["2026-12-22"]
    assert len(t) == 1 and h == order + ["Booked demo"] and r["My notes"] == "good day" and r["Dials"] == 2 and r["Booked demo"] == 1 and r["Voicemail"] == 1
    gs.grid[1, 3] = "When"; assert "cannot find the date column" in post("/google/send")
def Date_(y, m, d): from datetime import date; return (date(y, m, d) - date(1899, 12, 30)).days

RATES = ["Dials per hour", "Unanswered rate", "Answer rate", "Conversation rate", "Not interested rate", "Interested rate", "Dials per unanswered dial", "Dials per answered dial", "Dials per conversation", "Dials per not interested lead", "Dials per interested lead"]
def before_rates(g, *more):
    """The sheet as it was before the rate columns existed: they are gone, and RingAt starts with the new version."""
    h, t = g.table(); keep = [x for x in h if x not in RATES]; g.grid = {}
    for c, x in enumerate(keep, 1):
        g.grid[1, c] = x
        for r, d in enumerate(t, 2): g.grid[r, c] = t[d][x]
    for k in ("gs_ours", "gs_done", "gs_add", "gs_note", "gs_fill"): a.q("delete from kv where k=?", k)
    a.set_kv("gs_seen", a.json.dumps(a.json.loads(a.get_kv("gs_seen")) | {"heads": keep})); a.init_db(); return keep

def test_sheet_has_the_rates_in_order(gs):
    for m in range(5): dial("2026-12-22", f"09:0{m}")
    dial("2026-12-22", "09:10", "no answer"); dial("2026-12-22", "09:20", "not interested", 20); dial("2026-12-22", "09:28", "interested", 120); connect(); h, t = gs.table(); r = t["2026-12-22"]
    assert h[:5] == ["Date", "Dials", "First dial", "Last dial", "Talked 1+ minutes"] and h[5:16] == RATES and h.index("No answer") < h.index("Not interested") < h.index("Interested") == len(h) - 1
    assert [r[x] for x in RATES] == [16, "75%", "25%", "12.5%", "12.5%", "12.5%", 1.3, 4, 8, 8, 8] and gs.formats == list(range(6, 17)) and gs.size[1] >= len(h)
    gs.now[:] = ["2026-12-23", "20:00"]; a.daily_sheet(); r = gs.table()[1]["2026-12-23"]; assert r["Dials"] == 0 and {r[x] for x in RATES} == {""} and not a.sheet_due()      # no dials: empty, not 0%

def test_sheet_in_use_gets_the_rates_once(gs):
    dial("2026-12-20", "09:00", "interested", 90); dial("2026-12-20", "09:10"); dial("2026-12-22", "09:00"); connect(); keep = before_rates(gs); n = len(keep)
    gs.grid[1, n + 1] = "My notes"; gs.grid[2, n + 1] = "good day"; gs.grid[2, 2] = 99                         # your own column, and a number you corrected by hand
    assert "11 new columns next to" in web.get("/google/status", **AUTH).text
    gs.now[1] = "20:00"; assert a.sheet_due(); a.daily_sheet(); h, t = gs.table(); r = t["2026-12-20"]
    assert h == keep[:5] + RATES + keep[5:] + ["My notes"] and r["My notes"] == "good day" and r["Dials"] == 99 and r["Interested rate"] == "50%" and r["Dials per interested lead"] == 2 and r["Voicemail"] == 1 and t["2026-12-22"]["Answer rate"] == "0%"
    assert a.get_kv("gs_last") == "2026-12-22" and not a.get_kv("gs_error") and "does not have" not in web.get("/google/status", **AUTH).text
    post("/google/send"); assert gs.table()[0] == h                               # not twice
    c = h.index("Dials per hour") + 1; gs.grid = {(r_, c_ - (c_ > c)): v for (r_, c_), v in gs.grid.items() if c_ != c}; dial("2026-12-22", "10:00", "interested", 90)      # you delete one: it stays gone
    post("/google/send"); g, t = gs.table(); assert "Dials per hour" not in g and t["2026-12-22"]["Interested rate"] == "50%" and "does not have Dials per hour" in web.get("/google/status", **AUTH).text
    assert "are in your sheet" in post("/google/rates") and gs.table()[0].count("Dials per hour") == 1 and len(gs.table()[0]) == len(h)

def test_picked_sheet_rates(gs):
    dial("2026-12-22", "09:00", "interested", 90); dial("2026-12-22", "09:10")
    pick(gs, ["Date", "Dials", "Interested", "Interested rate", "Mood"], [Date_(2026, 12, 21), 8, 2, "=C2/B2", "ok"], [Date_(2026, 12, 22), "", "", "mine", ""]); post("/google/send")
    assert lines(gs.picked)[2] == [Date_(2026, 12, 22), 2, 1, "mine", ""] and len(lines(gs.picked)[0]) == 5 and "Add 10 columns" in web.get("/google/status", **AUTH).text        # nothing added without asking
    assert "are in your sheet" in post("/google/rates"); g = lines(gs.picked); assert g[0] == ["Date", "Dials", "Interested"] + [x for x in RATES if x != "Interested rate"] + ["Interested rate", "Mood"]
    assert g[1][-2:] == ["=C2/B2", "ok"] and g[2][-2] == "mine" and g[2][5] == "50%" and g[1][3] == ""                                      # your own rate column is still yours

def test_picked_sheet_already_in_use_gets_the_rates(gs):
    dial("2026-12-21", "09:00"); dial("2026-12-22", "09:00"); pick(gs, ["Date", "Dials", "Mood"], [Date_(2026, 12, 21), 1, "ok"]); post("/google/send"); a.q("delete from kv where k in ('gs_add','gs_done','gs_ours')"); a.init_db()
    gs.now[1] = "20:00"; a.daily_sheet(); g = lines(gs.picked); assert g[0] == ["Date", "Dials"] + RATES + ["Mood"] and g[1][-1] == "ok" and g[1][3] == "100%" and g[2][3] == "100%"

def test_rates_that_can_not_be_added_do_not_stop_the_daily_numbers(gs):
    dial("2026-12-22", "09:00"); connect(); before_rates(gs); gs.locked = True; dial("2026-12-22", "10:00"); gs.now[1] = "20:00"; a.daily_sheet()
    assert gs.table()[1]["2026-12-22"]["Dials"] == 2 and not a.sheet_due() and not a.get_kv("gs_error") and "range is protected" in web.get("/google/status", **AUTH).text
    gs.locked = False; assert "are in your sheet" in post("/google/rates") and gs.table()[1]["2026-12-22"]["Unanswered rate"] == "100%" and "protected" not in web.get("/google/status", **AUTH).text

def test_rates_survive_a_lost_answer(gs, monkeypatch):
    dial("2026-12-22", "09:00"); connect(); before_rates(gs); lost = [1]
    def flaky(method, url, *x, **k):
        out = gs(method, url, *x, **k)
        if lost and "insertDimension" in str(k): lost.pop(); raise a.SheetError("Google did not answer. RingAt will try again.")
        return out
    monkeypatch.setattr(a, "google", flaky); assert "did not answer" in post("/google/send"); assert "up to date" in post("/google/send"); h, t = gs.table()
    assert h[5:16] == RATES and h.count("Answer rate") == 1 and t["2026-12-22"]["Unanswered rate"] == "100%"

def test_sheet_problems(gs):
    dial("2026-12-22", "09:00"); connect(); gs.size = [2, 8]; gs.now[:] = ["2026-12-23", "21:00"]; a.set_kv("gs_last", "2026-12-22"); assert "up to date" in post("/google/send") and gs.size[0] > 2                      # sheet was full
    gs.gone = True; assert "up to date" in post("/google/send") and gs.made == 2 and "2026-12-22" in gs.table()[1]                                             # deleted: a new one, with the past days
    gs.dead = True; assert "Google ended the connection" in post("/google/send") and "Connect Google Sheets" in web.get("/google/status", **AUTH).text and not a.sheet_due()
    gs.dead = False; assert "expired" in web.get("/google/callback?state=bad&code=c", **AUTH).text and not a.get_kv("gs_refresh")
    web.get("/google/connect", **AUTH); assert "permission was not given" in web.get("/google/callback", query_string={"state": a.get_kv("gs_state"), "error": "access_denied"}, **AUTH).text
    assert web.get("/google/connect").status_code == 401 and "Saved" in post("/google/time", at="18:30") and a.sheet_time() == "18:30" and "Not saved" in post("/google/time", at="x")

def test_sheet_not_set_up_yet():
    x = web.get("/google/status", **AUTH).text; assert "disabled>Connect Google Sheets" in x and "Coming soon" in x and "client" not in x and 'href="/google/connect"' not in x and not a.sheet_due()
    assert [a.letters(n) for n in (0, 25, 26, 701, 702)] == ["A", "Z", "AA", "ZZ", "AAA"]

def pick(gs, *rows, file="P", tabs={}):
    if rows: gs.picked = FakeGoogle("My sales log"); gs.picked.tab = "Log"; gs.picked.fill(rows); [gs.picked.fill(v, n) for n, v in tabs.items()]
    u = web.get("/google/connect?pick=1", **AUTH).headers["Location"]; assert "trigger_onepick=true" in u and "prompt=consent" in u and "google-apps.spreadsheet" in u and "drive.file" in u
    return web.get("/google/callback", query_string={"state": a.get_kv("gs_state"), "code": "c", "picked_file_ids": file}, **AUTH).text
def lines(g): return [[g.grid.get((r, c), "") for c in range(1, max(c for _, c in g.grid) + 1)] for r in range(1, max(r for r, _ in g.grid) + 1)]

def test_pick_your_own_sheet(gs):
    dial("2026-12-22", "09:00"); connect(); own = lines(gs); D = Date_(2026, 12, 21)
    x = pick(gs, ["Mitch's numbers"], [], ["Date", "Mood", "Total Calls", "VMs", "No Answers", "Contact rate", "Conversations", "DNC", "Calls %"], [D, "ok", 50, 20, 10, "=E4/C4", 3, 0, ""], ["Total", "", "=SUM(C4:C4)"], tabs={"Notes": [["Ideas", "Date"]]})
    assert "Your sheet is connected" in x and "Total Calls, VMs, No Answers, Conversations, DNC" in x and gs.picked.asked == [] and not a.sheet_due()       # nothing written on choosing
    dial("2026-12-22", "10:00", "no answer"); dial("2026-12-22", "11:00", "interested", 90); s_ = web.get("/google/status", **AUTH).text
    assert "My sales log" in s_ and "row 3 of your sheet" in s_ and "Nothing has been written" in s_ and '<option value="o:voicemail" selected' in s_ and s_.count('value="" selected') == 0
    gs.now[1] = "20:00"; assert a.sheet_due(); a.daily_sheet(); g = lines(gs.picked)
    assert g[3] == [D, "ok", 50, 20, 10, "=E4/C4", 3, 0, ""] and g[4] == [D + 1, "", 3, 1, 1, "", 1, 0, ""] and g[5][0] == "Total" and lines(gs) == own and gs.made == 1       # history, totals row and the old sheet untouched
    gs.now[:] = ["2026-12-23", "20:00"]; a.set_kv("gs_tried", ""); a.daily_sheet(); g = lines(gs.picked); assert [r[0] for r in g[3:]] == [D, D + 1, D + 2, "Total"] and g[5][2] == 0

def test_picked_sheet_columns_can_be_changed(gs):
    disp(name="Booked demo", then="done"); pick(gs, ["Day", "Smiles", "Demos", "Booked Demos", "Dials"], ["12/21", 5, 1, 1, 9], ["Dec 22", 7, "", "", "=1+1"]); dial("2026-12-22", "10:00", "Booked demo", 90)
    assert "up to date" in post("/google/send"); assert lines(gs.picked)[2] == ["Dec 22", 7, "", 1, "=1+1"]                      # text dates found, formula kept
    c = lambda *k: web.post("/google/columns", data={"h": ["Day", "Smiles", "Demos", "Booked Demos", "Dials"], "k": list(k)}, follow_redirects=True, **AUTH).text
    assert "Exactly one column" in c("", "dials", "", "", "") and "Not saved" in c("date", "nonsense", "", "", "") and "Saved" in c("date", "dials", "o:Booked demo", "", "")
    post("/google/send"); assert lines(gs.picked)[2] == ["Dec 22", 1, 1, 1, "=1+1"] and lines(gs.picked)[1] == ["12/21", 5, 1, 1, 9]
    gs.picked.grid[1, 6] = "Voicemails"; dial("2026-12-22", "11:00"); post("/google/send"); assert lines(gs.picked)[2][1] == 2 and lines(gs.picked)[2][5] == 1      # a heading added later just works

def test_picked_sheet_tabs_and_blank(gs):
    pick(gs, ["Ideas", "Budget"], tabs={"Calls": [["Date", "Dials", "Interested"]], "Empty": []}); s_ = web.get("/google/status", **AUTH).text; assert '<option value="8" selected>Calls' in s_
    dial("2026-12-22", "10:00", "interested"); post("/google/send"); assert gs.picked.more["Calls"][2, 2] == 1 and gs.picked.more["Calls"][2, 3] == 1 and lines(gs.picked) == [["Ideas", "Budget"]]
    assert "Check the columns" in post("/google/tab", tab="7") and "cannot find the date column" in post("/google/send") and "not in the sheet" in post("/google/tab", tab="99")
    post("/google/tab", tab="9"); assert "This tab is empty" in web.get("/google/status", **AUTH).text; post("/google/send"); assert gs.picked.more["Empty"][1, 1] == "Date" and gs.picked.more["Empty"][2, 2] == 1

def test_picked_sheet_problems(gs):
    dial("2026-12-22", "09:00"); connect(); assert "nothing changed" in pick(gs, ["Date", "Dials"], file="") and not a.get_kv("gs_picked") and a.get_kv("gs_sheet") == "S"
    gs.picked.gone = True; assert "Nothing changed" in pick(gs) and a.get_kv("gs_sheet") == "S"; gs.picked.gone = False; pick(gs); post("/google/send"); gs.picked.gone = True
    assert "pick it again" in post("/google/send") and gs.made == 1; gs.picked.gone = False; a.set_kv("gs_last", "2026-12-20"); pick(gs); assert a.get_kv("gs_last") == "2026-12-20"      # same sheet again: missed days still get filled in
    gs.now[:] = ["2026-12-22", "20:30"]; assert "up to date" in post("/google/send") and len(lines(gs.picked)) == 4; gs.dead = True; post("/google/send"); assert "Reconnect" in web.get("/google/status", **AUTH).text
    gs.dead = False; post("/google/disconnect"); assert a.get_kv("gs_sheet") == "S" and not a.get_kv("gs_picked")

def test_reading_dates_and_headings():
    from datetime import date; n = date(2027, 1, 2); f = lambda v: a.read_date(v, n)
    assert f("12/31") == date(2026, 12, 31) and f("Fri, Jan 1st") == date(2027, 1, 1) and f("Tuesday, December 22, 2026") == date(2026, 12, 22) and f(46378) == date(2026, 12, 22) and f("1/2/27") == n
    assert f("Total") is None and f("") is None and f(12) is None and f("Monday") is None and f("2/30") is None
    assert a.plain("# of No-Answers") == a.plain("no answer") == a.plain("Total no answers")

def test_pick_inside_ringat(gs):
    connect(); assert web.post("/google/picker").status_code == 401 and web.get("/google/picker", **AUTH).status_code == 405; p = web.post("/google/picker", **AUTH).json; assert p == {"token": "T", "app": "id", "key": ""}
    gs.picked = FakeGoogle("My sales log"); gs.picked.fill([["Date", "Dials"]]); assert "will fill in: Date, Dials" in post("/google/pick", id="P") and a.get_kv("gs_picked") and gs.picked.asked == [] and a.get_kv("gs_refresh") == "R"
    assert "No sheet was chosen" in post("/google/pick", id="../x") and a.get_kv("gs_sheet") == "P"; s_ = web.get("/google/status", **AUTH).text; assert "Change sheet" in s_ and "T" != s_
    gs.dead = True; assert web.post("/google/picker", **AUTH).status_code == 409 and "not connected" in post("/google/pick", id="P")

class FakeSpotify:
    def __init__(self): self.playing, self.log, self.fail = True, [], {}
    def __call__(self, method, path):
        self.log.append(method + path.split("?")[0]); k = path.split("?")[0]
        if k in self.fail: e = a.MusicError("Spotify said: no"); e.status = self.fail[k]; raise e
        if method == "GET": return {"is_playing": self.playing, "device": {"id": "MAC"}}
        if k == "/play": assert path == "/play?device_id=MAC"
        self.playing = k == "/play"

@pytest.fixture
def sp(monkeypatch):
    f = FakeSpotify(); monkeypatch.setattr(a, "spotify", f); monkeypatch.setattr(a, "SPOTIFY_ID", "i"); monkeypatch.setattr(a, "SPOTIFY_SECRET", "s"); a.set_kv("sp_refresh", "R"); monkeypatch.setattr(a.time, "sleep", lambda s: None); a.spotify_seen.clear()
    class Now:
        def __init__(self, target, daemon=None, args=()): self.t, self.a = target, args
        def start(self): self.t(*self.a)
    monkeypatch.setattr(a.threading, "Thread", Now); return f
def test_music_stopped_by_you_while_ringing(sp):
    s = begin(); nxt(s); sp.playing = False; sp.fail = {"/pause": 403}; lead("in-progress"); assert sp.log == ["GET", "PUT/pause"]; sp.fail = {}; lead("completed"); assert not sp.playing and not a.get_kv("sp_error")
def lead(st, **f): tw(f"/hook/lead?c={last()['id']}", CallSid="LEAD", CallStatus=st, **f)

def test_music_follows_the_call(sp):
    s = begin(); nxt(s); lead("ringing"); assert sp.playing and sp.log == ["GET"]                     # still plays while it rings
    lead("in-progress"); assert not sp.playing; lead("in-progress"); assert sp.log.count("PUT/pause") == 1
    lead("completed", CallDuration="70"); assert sp.playing; after(s, DialCallStatus="completed", DialCallDuration="70"); assert sp.log.count("PUT/play") == 1
    nxt(s); lead("no-answer"); assert sp.playing and sp.log.count("PUT/pause") == 1                    # nobody picked up: music never stopped

def test_music_leaves_your_choices_alone(sp):
    sp.playing = False; s = begin(); nxt(s); lead("in-progress"); lead("completed"); assert not sp.playing and "PUT/play" not in sp.log       # was not playing before the call
    sp.playing = True; after(s, DialCallStatus="completed"); nxt(s); lead("in-progress"); assert not sp.playing; sp.playing = True; a.sync_music(); assert sp.playing       # you pressed play during the call

def test_music_problems(sp):
    s = begin(); nxt(s); lead("in-progress"); assert not sp.playing; sp.fail = {"/play": 500}; lead("completed"); assert a.get_kv("sp_paused") and "no" in a.get_kv("sp_error")
    sp.fail = {}; a.music_soon(); assert sp.playing and not a.get_kv("sp_paused")                       # tries again
    after(s, DialCallStatus="completed"); nxt(s); lead("in-progress"); tw(f"/hook/me?s={s['id']}", CallSid=s["my_sid"]); a.music_soon(); assert sp.playing      # your own line dropped
    sp.fail = {"/pause": 403}; a.end_session(s["id"], "done", ""); assert "Spotify said" in post("/music/test")

def test_music_settings(sp):
    s_ = web.get("/music/status", **AUTH).text; assert "Test it" in s_ and "Disconnect" in s_ and "It works" in post("/music/test") and sp.playing
    sp.playing = False; assert "Nothing is playing" in post("/music/test"); sp.playing = True; post("/music/toggle"); s = begin(); nxt(s); lead("in-progress"); assert sp.playing
    post("/music/toggle"); assert not sp.playing and "on a call" in post("/music/test"); post("/music/toggle"); lead("completed"); assert sp.playing                 # turned off mid-call: still starts again
    post("/music/disconnect"); x = web.get("/music/status", **AUTH).text; assert 'href="/music/connect"' in x and web.get("/music/connect").status_code == 401

def test_music_connect(monkeypatch):
    x = web.get("/music/status", **AUTH).text; assert "Coming soon" in x and "href" not in x
    monkeypatch.setattr(a, "SPOTIFY_ID", "i"); monkeypatch.setattr(a, "SPOTIFY_SECRET", "s"); calls = []
    class R:
        def __init__(self, code, body): self.status_code, self.ok, self.content, self.body, self.text = code, code < 300, b"x" if body else b"", body, ""
        def json(self): return self.body
    ans = {"token": R(200, {"access_token": "A", "refresh_token": "R1", "expires_in": 3600}), "player": R(204, None)}
    monkeypatch.setattr(a.requests, "post", lambda u, **k: calls.append(k) or ans["token"]); monkeypatch.setattr(a.requests, "request", lambda m, u, **k: calls.append(k) or ans["player"])
    go_ = lambda: web.get("/music/connect", **AUTH).headers["Location"] and web.get("/music/callback", query_string={"state": a.get_kv("sp_state"), "code": "c"}, **AUTH).text
    assert "Spotify is connected" in go_() and a.get_kv("sp_refresh") == "R1" and calls[0]["data"]["redirect_uri"] == "https://d.example.com/music/callback" and calls[1]["headers"]["Authorization"] == "Bearer A"
    assert "expired" in web.get("/music/callback?state=x&code=c", **AUTH).text; ans["player"] = R(403, {"error": {"status": 403, "message": "x", "reason": "PREMIUM_REQUIRED"}}); assert "needs Spotify Premium" in go_() and not a.get_kv("sp_refresh")
    ans["player"] = R(204, None); go_(); a.spotify_pass["until"] = 0; ans["token"] = R(400, {"error": "invalid_grant"})
    with pytest.raises(a.MusicError, match="Connect Spotify again"): a.spotify("GET", "")
    assert not a.get_kv("sp_refresh")

def on_pc():
    assert a.start_session(upload()) == ""; s = a.live_session(); a.q("update sessions set via='computer' where id=?", s["id"]); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); return s
def told(fresh): return [json.loads(k.kwargs["content"]) for k in fresh.calls.return_value.user_defined_messages.create.call_args_list]
def ringing(): return web.get(f"/headset/ringing?c={last()['id']}", **AUTH).json

def test_ringing_sound(fresh, sp):
    a.set_kv("sp_off", "1"); s = on_pc(); nxt(s); lead("in-progress"); assert told(fresh) == []; after(s, DialCallStatus="completed"); assert "Saved" in post("/music/ringing") and 'aria-labelledby="rgl" aria-checked="false"' in web.get("/music/status", **AUTH).text
    x = nxt(s); c = last()["id"]; assert "<Dial" in x and told(fresh) == [{"quiet": c, "ring": False, "wait": False}] and ringing()["ringing"]; fresh.calls.assert_called_with(s["my_sid"])
    lead("in-progress"); assert told(fresh)[-1] == {"loud": c, "answered": True, "ding": False, "music": False} and ringing() == {"ringing": False, "answered": True, "ding": False}; lead("completed"); assert told(fresh)[-1] == {"loud": c} and not ringing()["answered"]
    fresh.calls.return_value.user_defined_messages.create.side_effect = Exception("down"); assert nxt(s)

def test_ding_after_the_music_stops(fresh, sp):
    post("/music/ding"); assert 'aria-labelledby="dgl" aria-checked="true"' in web.get("/music/status", **AUTH).text; s = on_pc(); nxt(s); c = last()["id"]; assert told(fresh) == [{"quiet": c, "ring": True, "wait": True}]
    lead("in-progress"); assert told(fresh)[1:] == [{"loud": c, "answered": True, "ding": True, "music": True}, {"calm": c}] and not sp.playing
    lead("completed"); after(s, DialCallStatus="completed"); sp.playing = False; nxt(s); c = last()["id"]; lead("in-progress"); assert {"loud": c, "answered": True, "ding": True, "music": False} in told(fresh)      # nothing playing: no waiting

def test_spotify_down_never_keeps_a_lead_waiting(fresh, sp):
    s = on_pc(); nxt(s); sp.fail = {"/pause": 500}; lead("in-progress"); assert told(fresh)[-1] == {"calm": last()["id"]}

def test_ringing_stays_on_a_mobile(fresh, sp):
    post("/music/ringing"); post("/music/ding"); s = begin(); a.q("update sessions set via='phone' where id=?", s["id"]); nxt(s); lead("in-progress"); fresh.calls.return_value.user_defined_messages.create.assert_not_called()

def test_open_page_notices_an_update():
    r = web.get("/", **AUTH); v = r.headers["X-Page"]; assert f'page.js?v={v}" data-v="{v}"' in r.text and web.get("/headset/state", **AUTH).headers["X-Page"] == v == a.page_version()

def ungrip(x): return re.sub(r'<dt class="grip".*?<span>(.*?)</span></dt>', r'<dt>\1</dt>', x, flags=re.S)
def test_name_and_company_are_separate():
    lid = upload("phone,name,company,state\n2125550111,Zed,Beta Co,NY\n2125550112,Amy,alpha LLC,NY\n2125550113,Moe,,NY\n"); g = lambda **k: web.get("/contacts", query_string={"list": lid, **k}, **AUTH).text; x = g()
    assert "<th>Name</th><th>Company</th>" in x and '>Beta Co</button></td>' in x and "Not given" in x
    assert re.findall(r">(Zed|Amy|Moe)</button>", g(sort="company")) == ["Amy", "Zed", "Moe"] and re.findall(r">(Zed|Amy|Moe)</button>", g(sort="name")) == ["Amy", "Moe", "Zed"]
    p = ungrip(web.get(f"/contacts/{a.one('select id from leads where name=?', 'Zed')['id']}", **AUTH).text); assert "<dt>Name</dt><dd>Zed <a" in p and "<dt>Company</dt><dd>Beta Co <a" in p

def test_companies_from_older_files():
    lid = upload("Phone,Name,Account Name,State\n2125550111,Ann,Acme,NY\n2125550112,Bob,,NY\n"); f = lambda: [r["company"] for r in a.q("select company from leads where list_id=? order by id", lid)]; assert f() == ["Acme", ""]
    a.q("update leads set company=''"); a.set_kv("companies_filled", ""); a.fill_companies(); assert f() == ["Acme", ""]; a.q("update leads set company=''"); a.fill_companies(); assert f() == ["", ""]

def test_voice_integrity_in_slides(tel):
    x = card(regs()); assert x.count('class="slide"') == 5 and 'class="wiz"' in x and "Not submitted yet." in x and "Add this number</b> button here" in x and x.count('<button class="go">') == 1
    assert len(re.findall(r'<(?:input|select|textarea)[^>]* name="', x)) == 22 and "Numbers this registers" in x
    post("/numbers/integrity", **BIZ); a.q("delete from kv where k='vi_wait'"); x = card(regs()); assert x.count('class="slide"') == 2 and "Save and submit when approved" in x

def test_a_number_bought_later_gets_a_button(tel):
    post("/numbers/register/integrity", **CALLS); p = vi(tel)
    for status in ("pending-review", "twilio-approved"):
        p.status = status; tel.incoming_phone_numbers.create(phone_number="+1305555016" + str(len(status) % 10), voice_url=""); a.sync_numbers()
        x = card(regs()); assert "Not added yet" in x and "Add this number</button>" in x
        assert "Added 1 number to Voice Integrity" in post("/numbers/register/integrity"); x = card(regs()); assert "Not added yet" not in x and "Add this number" not in x

def test_new_campaign_popup(fresh, monkeypatch):
    monkeypatch.setattr(a, "ON_COMPUTER", True)
    page = web.get("/", **AUTH).text; assert 'id="newgo"' not in page       # needs a list first
    upload(); page = web.get("/", **AUTH).text; box = page[page.index('<dialog id="newcamp"'):]
    assert page.index('id="newbox" hidden') < page.index('id="live"') and [page.count(x) for x in ('id="goalbox"', 'id="mobile"', 'id="newbox"', 'id="newgo"')] == [1, 1, 1, 1]
    assert re.findall('data-has="(.*?)"', box) == ["newbox", "modebox", "goalbox", "mobile"]
    a.set_kv("acct_phone", "+13055550199"); x = web.get("/accountability", **AUTH).text; assert "data-unconfirmed" in x and "(212)" in x and x.strip() in web.get("/", **AUTH).text

def test_reporting_shows_everything_without_dials(fresh):
    a.q("delete from calls"); heads = lambda x: re.findall("<th>(.*?)</th>", x)
    page = web.get("/", **AUTH).text; assert ">Reporting</a>" in page and "<h1>Reporting</h1>" in page and "Reports" not in page
    empty = {v: web.get("/report", query_string=v, **AUTH).text for v in ("view=day", "view=day&back=3", "view=week", "view=month", "view=all")}
    for v, x in empty.items(): assert "<dt>Total dials</dt><dd>0</dd>" in x and "<h3>Every disposition</h3>" in x and "<h3>Outcomes by day</h3>" in x and "<h3>Rates by day</h3>" in x and "Voicemail" in x and "<td>0%</td>" in x and "1 minute or more)</dt><dd>0</dd>" in x and heads(x) == heads(empty["view=day" if "day" in v else "view=all"]), v
    assert "<dt>First dial</dt><dd>None yet</dd>" in empty["view=day"] and "<dt>Last dial</dt><dd>None</dd>" in empty["view=day&back=3"] and empty["view=day"].count("<tr>") == 15 and '<tr class="sum">' in empty["view=week"]
    a.q("insert into calls(phone,outcome,at) values('+12125550111','no answer',?)", time.time()); x = web.get("/report?view=day", **AUTH).text; assert "<dt>Total dials</dt><dd>1</dd>" in x and "<dt>First dial</dt><dd>None yet" not in x and heads(x) == heads(empty["view=day"])

def test_change_a_past_disposition(fresh):
    upload(); l = a.one("select * from leads where phone='+12125550111'")
    call = lambda out, at: a.q("insert into calls(lead_id,phone,outcome,at,ended,duration) values(?,?,?,?,1,70)", l["id"], l["phone"], out, at)
    old, new, bad = call("no answer", 1e9), call("interested", 1.1e9), call("failed", 1.2e9); a.set_outcome(new, "interested")
    change = lambda i, r: web.post(f"/calls/{i}/change", data={"result": r}, **AUTH).json
    lead = lambda: a.one("select status, reason from leads where id=?", l["id"]); out = lambda i: a.one("select outcome from calls where id=?", i)["outcome"]
    for page in (f"/contacts/{l['id']}", f"/contacts/{l['id']}/history", "/"):
        x = web.get(page, **AUTH).text; assert x.count('class="res"') == 2 and f'data-outcome="{old}"' in x and f'data-outcome="{bad}"' not in x, page
    assert change(old, "call back")["ok"] and out(old) == "call back" and lead()["reason"] == "interested"          # an older call does not change where they stand
    d = change(new, "call back"); assert d == {"ok": True, "text": "Changed to Call back."} and (lead()["status"], lead()["reason"]) == ("callback", "call back")
    assert "2</b> Call back" in web.get(f"/contacts/{l['id']}", **AUTH).text
    for i, r in ((new, "nonsense"), (bad, "interested"), (999, "interested")): assert not change(i, r)["ok"]
    assert web.post(f"/calls/{new}/change", data={"result": "interested"}).status_code == 401
    assert "do-not-call list now" in change(old, "do not call")["text"] and a.one("select 1 from dnc where phone=?", l["phone"]) and lead()["status"] == "dnc"
    assert "still on your do-not-call list" in change(old, "interested")["text"] and out(old) == "interested" and lead()["status"] == "dnc" and a.one("select 1 from dnc where phone=?", l["phone"])

def test_changed_disposition_is_kept_when_turned_off(fresh):
    assert a.choices("Old one")[-1] == "Old one" and len(a.choices("voicemail")) == len(set(a.choices("voicemail"))) and "dialing" not in a.choices()

def test_rates(fresh):
    a.q("delete from calls"); day = datetime.now(ZoneInfo(a.DEFAULT_TZ)).replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    def add(out, at, sid=1, ans=0, sec=0): a.q("insert into calls(phone,outcome,at,session_id,answered,duration,ended) values('+12125550111',?,?,?,?,?,1)", out, day + at, sid, ans, sec)
    show = lambda v="day": {k: d for k, d in re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", web.get("/report?view=" + v, **AUTH).text)}
    add("no answer", 0); assert show()["Dials per hour"] == "Not yet" and show()["Answer rate"] == "0%" and show()["Dials per answered dial"] == "None yet"
    # one hour in a morning session, 3 hours off, half an hour in the afternoon: 1.5 hours of dialing
    for i in range(10): add("voicemail", 60 * (i + 1), ans=1, sec=20)          # picked up by a machine: not an answer
    add("interested", 3500, ans=1, sec=100); add("not interested", 7200 + 3600 * 2, 2, 1, 30); add("gatekeeper", 14500, 2, 1, 5); add("bad number", 14600, 2)
    add("do not call", 14700, 2, 1, 9); add("busy", 16200, 2); add("failed", 30000, 3); add("interested", 14800, 2)      # interested picked later on a call with no answer still counts
    x = show(); assert x["Dials per hour"] == "12" and x["Answer rate"] == "27.8%" and x["Interested rate"] == "11.1%" and x["Dials per answered dial"] == "3.6" and x["Dials per interested lead"] == "9" and x["Unanswered rate"] == "72.2%" and x["Dials per unanswered dial"] == "1.4" and x["Not interested rate"] == "5.6%" and x["Dials per not interested lead"] == "18", x
    assert {k: v for k, v in show("all").items() if k in x and "dial" not in k[-5:]} == {k: v for k, v in x.items() if "dial" not in k[-5:]}
    t = web.get("/report?view=week", **AUTH).text; assert "1 hr 30 min of dialing" in t and "5 of 18 dials" in t and "9:00 AM" in t and "1:30 PM" in t and "<td>27.8%</td>" in t
    kinds = ["Unanswered", "Answer", "Conversation", "Not interested", "Interested"]; assert [k[:-5] for k in x if k.endswith(" rate")] == kinds
    assert [k for k in x if k.startswith("Dials per") and k != "Dials per hour"] == ["Dials per unanswered dial", "Dials per answered dial", "Dials per conversation", "Dials per not interested lead", "Dials per interested lead"]
    assert re.findall(r"<th>([^<]*?) rate</th>", t) == kinds and x["Conversation rate"] == "5.6%" and x["Dials per conversation"] == "18"      # the interested call of 100 seconds
    names = re.findall(r'<tr><td>([^<]*)</td><td class="wide">', t); assert names[:2] == ["No answer", "Voicemail"] and names[-2:] == ["Not interested", "Interested"] and "Gatekeeper" in names[4:-2]
    row = lambda k: re.search(rf"<td>{k}</td>.*?<b>(\d+)</b></td><td>(.*?)</td><td>(.*?)</td>", t).groups(); assert row("Voicemail") == ("10", "55.6%", "1.8") and row("Gatekeeper") == ("1", "5.6%", "18") and row("Call back") == ("0", "0%", "None")

def test_inbox(tel):
    page = web.get("/", **AUTH).text; part = lambda v: page[page.index(f'data-view="{v}"'):].split('<div data-view=')[0]
    assert re.findall('data-tab="(.*?)"', page)[:4] == ["campaigns", "inbox", "opportunities", "leads"] and 'id="recent"' in part("inbox") and 'id="recent"' not in part("campaigns") and page.count('id="recent"') == 1
    box = lambda: web.get("/live", **AUTH).json["missed"]; a.q("delete from callbacks"); assert "No missed calls." in box()
    who = dict(From="+12125550111", To="+13055550101"); upload(); tw("/twiml/inbound", **who); assert "No missed calls." in box()        # may still be ringing
    a.q("update callbacks set at=at-60"); i = a.one("select max(id) i from leads where phone='+12125550111'")["i"]; x = box(); assert f'data-contact="{i}"' in x and "(212) 555-0111" in x and "(305) 555-0101" in x
    a.q("insert into callbacks(phone,to_phone,at) values('unknown','+13055550101',5)"); a.q("insert into callbacks(phone,to_phone,result,at) values('+13055550177','+13055550101','connected',5)"); x = box()
    assert "Number hidden" in x and "Not in your leads" in x and "(305) 555-0177" not in x       # answered calls are not listed

WHO = dict(From="+12125550111", To="+13055550101")
@pytest.fixture
def rings(tel, computer, monkeypatch):
    monkeypatch.setattr(a, "rings_seen", 0.0); monkeypatch.setattr(a, "callback_busy", 0.0); turn_on(); a.set_kv("acct_on", "0"); return tel
def state(**k): return web.get("/headset/state", query_string=k, **AUTH)
def result(): return a.one("select result from callbacks order by id desc limit 1")["result"]

def test_callback_rings_the_computer_first(rings):
    state(ready=1, rings=1); tw("/twiml/inbound", **WHO); x = tw("/twiml/inbound?go=1", **WHO); i = a.one("select max(id) i from callbacks")["i"]
    assert "<Identity>dialer</Identity>" in x and f'<Parameter name="callback" value="{i}"' in x and CELL not in x and "/twiml/inbound/done?pc=1" in x
    x = tw("/twiml/inbound/done?pc=1", DialCallStatus="no-answer", **WHO); assert "phone=1" in x; x = tw("/twiml/inbound?go=1&phone=1", **WHO); assert CELL in x and "dialer" not in x and result() == "missed"
    assert "Sorry we missed you" in tw("/twiml/inbound/done", DialCallStatus="no-answer", **WHO)
    tw("/twiml/inbound", **WHO); tw("/twiml/inbound/done?pc=1", DialCallStatus="completed", **WHO); assert result() == "connected"

def test_decline_does_not_ring_the_phone(rings):
    state(ready=1, rings=1); tw("/twiml/inbound", **WHO); i = a.one("select max(id) i from callbacks")["i"]; assert web.post(f"/callbacks/{i}/decline", **AUTH).status_code == 204
    x = tw("/twiml/inbound/done?pc=1", DialCallStatus="busy", **WHO); assert "Sorry we missed you" in x and CELL not in x and "phone=1" not in x and result() == "declined"
    a.q("update callbacks set at=at-60"); assert "(212) 555-0111" in web.get("/live", **AUTH).json["missed"]

def test_an_old_page_or_a_full_one_never_gets_the_call(rings):
    go_ = lambda: tw("/twiml/inbound?go=1", **WHO); tw("/twiml/inbound", **WHO)
    state(ready=1); assert "dialer" not in go_() and CELL in go_()                  # a page from before this feature would answer by itself
    state(ready=1, rings=1); assert "dialer" in go_(); state(ready=1, rings=0); assert "dialer" not in go_()      # two calls already: your phone rings

def test_session_waits_for_a_callback_to_end(rings):
    state(ready=1, busy=1); n = rings.calls.create.call_count if hasattr(rings.calls.create, "call_count") else 0; assert a.start_session(upload()) == ""
    s = a.live_session(); assert s["status"] == "retrying" and "called back" in s["message"] and s["tries"] == 0; a.tick(time.time() + 6); assert a.live_session()["tries"] == 0
    state(ready=1, busy="done"); a.tick(time.time() + 12); assert a.live_session()["status"] == "calling_you" and a.live_session()["via"] == "computer"

def test_who_is_calling(rings):
    upload("phone,name,company,state\n2125550111,Ann <b>Lee,Lee Roofing,NY\n"); l = a.one("select id from leads"); web.post(f"/notes/contact/{l['id']}", data={"note": "Wants a quote"}, **AUTH)
    a.q("insert into calls(phone,outcome,at) values('+12125550111','interested',5)"); tw("/twiml/inbound", **WHO); i = a.one("select max(id) i from callbacks")["i"]
    x = web.get(f"/callbacks/{i}", **AUTH).text; assert "Ann &lt;b&gt;Lee" in x and "Lee Roofing" in x and "Wants a quote" in x and "Interested" in x and f"/notes/callback/{i}" in x and "(305) 555-0101" in x
    tw("/twiml/inbound", From="anonymous", To="+13055550101"); assert "Number hidden" in web.get(f"/callbacks/{i + 1}", **AUTH).text and web.get("/callbacks/999", **AUTH).status_code == 404 and web.get(f"/callbacks/{i}").status_code == 401

def test_rings_during_a_session_and_pauses_it(rings, monkeypatch):
    monkeypatch.setattr(a.time, "sleep", lambda n: None); s = begin(); nxt(s); c = last()["id"]; state(ready=1, rings=1); tw("/twiml/inbound", **WHO); assert "dialer" in tw("/twiml/inbound?go=1", **WHO)
    i = a.one("select max(id) i from callbacks")["i"]; ans = lambda: web.post(f"/callbacks/{i}/answer", **AUTH).json; rings.calls.reset_mock()
    tw(f"/hook/lead?c={c}", CallSid="LEAD1", CallStatus="initiated"); assert ans() == {"resume": True} and a.live_session()["paused"]; rings.calls.assert_called_with("LEAD1")      # still ringing: stopped
    after(s, DialCallStatus="canceled"); assert "<Pause" in nxt(s) and last()["id"] == c                                                             # nobody new is dialed
    assert ans() == {"resume": False}; web.post("/session/resume", **AUTH); nxt(s); c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="LEAD2", CallStatus="in-progress"); rings.calls.reset_mock()
    assert ans() == {"resume": True} and last()["ended"] == 0; rings.calls.assert_not_called()                                                     # on the line: on hold, not hung up
    a.q("update sessions set via='phone'"); assert "dialer" not in tw("/twiml/inbound?go=1", **WHO)

def test_answer_without_a_session(rings): assert web.post("/callbacks/1/answer", **AUTH).json == {"resume": False}

# ---------- opportunities ----------
@pytest.fixture
def opp(fresh):
    for t in "pipelines stages cards rules rule_moves".split(): a.q(f"delete from {t}")
    a.q("delete from kv where k='pipe'")
board = lambda p="": web.get("/opportunities" + (f"?p={p}" if p else ""), **AUTH).text
def pipe(name="Sales", stages="New\nTalking\nWon"): post("/opportunities/new", name=name, stage=stages.split("\n")); return a.one("select max(id) i from pipelines")["i"]
def stage(p, name): return a.one("select id from stages where pipeline_id=? and name=?", p, name)["id"]
def where(p): return {s["name"]: [c["name"] for c in a.q("select name from cards where stage_id=? order by pos,id", s["id"])] for s in a.q("select * from stages where pipeline_id=? order by pos,id", p)}
def opp_do(action, **k): r = web.post("/opportunities/" + action, data=k, **AUTH); return r.status_code
PEOPLE = "phone,name,company,state\n2125550111,Ann,Lee Roofing,NY\n3055550122,Bob,,FL\n3055550133,Cy,,FL\n"
def up(text=PEOPLE, **k): return web.post("/lists", data=dict(name="L", scrubbed="1", file=(io.BytesIO(text.encode()), "l.csv"), **k), follow_redirects=True, **AUTH).text

def test_pipelines_and_stages_are_yours(opp):
    x = board(); assert re.findall("<span>(.*?)</span></button> <small>", x) == ["New", "Contacted", "Interested", "Won", "Lost"] and "My pipeline" in x and board() == x and a.one("select count(*) n from pipelines")["n"] == 1       # already made
    assert "Not made" in post("/opportunities/new", name=" ", stage="A") and "at least one stage" in post("/opportunities/new", name="X", stage=[" ", ""])
    p = pipe("Sales", "New\n  Meeting   booked \n\nNew\nWon <3"); assert list(where(p)) == ["New", "Meeting booked", "Won <3"] and "Won &lt;3" in board()
    r = pipe("Recruiting", "Applied\nHired"); assert board().count('name="stage"') == 5 and "<textarea" not in board() and "<span>Applied</span></button>" in board()                                    # a new one opens
    assert "<span>New</span></button>" in board(p) and "<span>New</span></button>" in board()                                           # and it remembers which one you look at
    assert opp_do("stage-add", id=p, name="Lost") == 204 and opp_do("stage-name", stage=stage(p, "New"), name="Fresh") == 204 and opp_do("stage-name", stage=stage(p, "Fresh"), name=" ") == 400
    assert opp_do("stage-move", stage=stage(p, "Lost"), way="left") == 204 and list(where(p)) == ["Fresh", "Meeting booked", "Lost", "Won <3"] and opp_do("stage-move", stage=stage(p, "Fresh"), way="left") == 204 and list(where(p))[0] == "Fresh"
    go_ = lambda s, after: opp_do("stage-move", stage=stage(p, s), after=stage(p, after) if after else ""); assert go_("Won <3", "") == 204 and list(where(p)) == ["Won <3", "Fresh", "Meeting booked", "Lost"] and go_("Won <3", "Meeting booked") == 204 and list(where(p)) == ["Fresh", "Meeting booked", "Won <3", "Lost"]          # dragged
    assert go_("Lost", "Lost") == 400 and opp_do("stage-move", stage=stage(p, "Lost"), after=stage(r, "Hired")) == 400 and go_("Fresh", "Lost") == 204 and go_("Fresh", "") == 204 and list(where(p)) == ["Fresh", "Meeting booked", "Won <3", "Lost"]
    assert "Saved" in post("/opportunities/rename", id=p, name="Deals") and ">Deals</option>" in board() and "deleted" in post("/opportunities/delete", id=r) and "Recruiting" not in board() and opp_do("nonsense") in (400, 404)
    assert web.get("/opportunities").status_code == 401

def test_upload_into_a_pipeline(opp):
    assert 'label="My pipeline"' in web.get("/", **AUTH).text; p, r = pipe(), pipe("Other")
    assert "Put 3 contacts in Sales, under Talking." in up(stage_id=stage(p, "Talking")) and where(p) == {"New": [], "Talking": ["Ann", "Bob", "Cy"], "Won": []} and a.one("select count(*) n from leads")["n"] == 3 and not a.q("select 1 from cards where pipeline_id=?", r)
    x = up(PEOPLE + "2125550144,Dee,,NY\n", stage_id=stage(p, "New")); assert "Put 1 contact in Sales, under New. 3 were already" in x and where(p)["New"] == ["Dee"] and where(p)["Talking"] == ["Ann", "Bob", "Cy"]
    assert " Put " not in (x := up()) and "Added 3 leads" in x and " Put " not in up(stage_id="999"); ids = [l["id"] for l in a.q("select id from leads where name='Bob'")]
    assert "Put 1 contact in Other, under Won" in post("/campaigns/pick", ids=",".join(map(str, ids)), campaign=f"s{stage(r, 'Won')}", do="add") and where(r)["Won"] == ["Bob"]             # the same person can be in more than one
    b = board(p); assert "Lee Roofing" in b and "(212) 555-0111" in b and "Not called yet" in b; i = a.one("select max(id) i from leads where name='Bob'")["i"]; assert f'data-contact="{i}"' in b and "Sales: Talking, Other: Won" in web.get(f"/contacts/{i}", **AUTH).text
    a.q("insert into calls(phone,outcome,at) values('+13055550122','interested',?)", time.time()); a.block("+13055550133"); b = board(p); assert "Interested. Called 1 time<" in b and "Do not call" in b

def test_moving_cards(opp):
    p, r = pipe(), pipe("Other"); up(stage_id=stage(p, "New")); c = {x["name"]: x["id"] for x in a.q("select id,name from cards")}; N, T = stage(p, "New"), stage(p, "Talking")
    assert opp_do("move", card=c["Bob"], stage=T, after="") == 204 and where(p) == {"New": ["Ann", "Cy"], "Talking": ["Bob"], "Won": []}
    opp_do("move", card=c["Cy"], stage=T, after=c["Bob"]); opp_do("move", card=c["Ann"], stage=T, after=c["Bob"]); assert where(p)["Talking"] == ["Bob", "Ann", "Cy"]; opp_do("move", card=c["Cy"], stage=T, after=""); assert where(p)["Talking"] == ["Cy", "Bob", "Ann"]
    assert opp_do("move", card=c["Ann"], stage=stage(r, "New"), after="") == 400 and opp_do("move", card=999, stage=T) == 400 and opp_do("move", card=c["Ann"], stage=999) == 400 and where(p)["Talking"] == ["Cy", "Bob", "Ann"]
    opp_do("move", card=c["Ann"], stage=N, after=""); assert opp_do("stage-delete", stage=T) == 204 and where(p) == {"New": ["Ann", "Cy", "Bob"], "Won": []}                 # a deleted stage never loses cards
    opp_do("stage-delete", stage=N); assert where(p) == {"Won": ["Ann", "Cy", "Bob"]} and opp_do("stage-delete", stage=stage(p, "Won")) == 400
    opp_do("remove", card=c["Cy"]); assert where(p)["Won"] == ["Ann", "Bob"] and a.one("select count(*) n from leads")["n"] == 3
    post(f"/lists/{a.one('select max(id) i from lists')['i']}/delete"); b = board(p); assert "Ann" in b and "Lee Roofing" in b and "data-contact" not in b                  # cards outlive a deleted list
    post("/opportunities/delete", id=p); assert not a.q("select 1 from cards where pipeline_id=?", p) and not a.q("select 1 from stages where pipeline_id=?", p)

def test_long_stages_show_a_part_first(opp):
    p = pipe(); up("phone,name\n" + "".join(f"21255502{i:02},P{i}\n" for i in range(70)), stage_id=stage(p, "New")); b = board(p); assert b.count('class="opcard"') == 50 and "Show all 70" in b
    assert web.get(f"/opportunities?all={stage(p, 'New')}", **AUTH).text.count('class="opcard"') == 70

# ---------- automated pipeline changes ----------
def rule(p, outcome, frm, to, **k): r = web.post("/opportunities/change-save", data={"outcome": outcome, "pipeline": p, "from": stage(p, frm) if frm else 0, "to": stage(p, to)} | k, **AUTH); return r.status_code, r.get_data(as_text=True)
changes = lambda: web.get("/opportunities/changes", **AUTH).text
def ring(phone="+12125550111", outcome="dialing"): return a.q("insert into calls(lead_id,phone,outcome,at) values((select max(id) from leads where phone=?),?,?,?)", phone, phone, outcome, time.time())

def test_changes_are_set_up_with_your_own_words(opp):
    assert "My pipeline" in changes(); p, r = pipe(), pipe("Hiring", "Applied\nHired"); disp(name="Booked demo", then="done"); x = changes()
    assert "Booked demo</option>" in x and "Conversation (set by RingAt)" in x and "None yet" in x and 'href="#changes">Automated pipeline changes</a>' in web.get("/", **AUTH).text
    assert rule(p, "Booked demo", "New", "Won")[0] == 204 and rule(p, "Booked demo", "New", "Talking") == (400, "You already have a change for Booked demo from that stage. Edit that one instead.") and rule(p, "Booked demo", None, "Talking")[0] == 204
    assert "two different" in rule(p, "interested", "New", "New")[1] and rule(p, "nonsense", "New", "Won")[0] == 400 and rule(p, "interested", "New", "Won", pipeline=r)[0] == 400 and opp_do("change-save", outcome="interested", pipeline=p) == 400
    i = a.one("select min(id) i from rules")["i"]; assert rule(p, "interested", "Talking", "Won", id=i)[0] == 204 and a.one("select count(*) n from rules")["n"] == 2; x = changes(); assert "move from <b>any stage</b> to <b>Talking</b>" in x and "move from <b>Talking</b> to <b>Won</b>" in x
    opp_do("change-toggle", id=i); assert 'aria-checked="false"' in changes(); post("/dispositions/delete", name="Booked demo"); assert "Booked demo" not in changes()
    opp_do("stage-delete", stage=stage(p, "Talking")); assert "None yet" in changes(); rule(r, "voicemail", "Applied", "Hired"); post("/opportunities/delete", id=r); assert not a.q("select 1 from rules")
    assert web.get("/opportunities/changes").status_code == 401

def test_a_disposition_moves_the_card(opp):
    p, r = pipe(), pipe("Hiring", "Applied\nHired"); up(stage_id=stage(p, "New")); a.to_stage(stage(r, "Applied"), [("+12125550111", "Ann", "")]); rule(p, "interested", "New", "Won"); rule(r, "interested", None, "Hired")
    a.mark(a.one("select * from calls where id=?", ring()), "interested"); assert where(p) == {"New": ["Bob", "Cy"], "Talking": [], "Won": ["Ann"]} and where(r) == {"Applied": [], "Hired": ["Ann"]}            # each pipeline by its own change
    a.mark(a.one("select * from calls where id=?", ring("+13055550122")), "not interested"); assert where(p)["New"] == ["Bob", "Cy"]
    a.q("update rules set enabled=0"); a.mark(a.one("select * from calls where id=?", ring("+13055550122")), "interested"); assert where(p)["New"] == ["Bob", "Cy"]; a.q("update rules set enabled=1")
    a.mark(a.one("select * from calls where id=?", ring("+19175550100")), "interested")                                                                 # not in any pipeline: nothing happens
    i = a.one("select max(id) i from calls where phone='+13055550122'")["i"]; web.post(f"/calls/{i}/change", data={"result": "not interested"}, **AUTH); web.post(f"/calls/{i}/change", data={"result": "interested"}, **AUTH); assert where(p)["Won"] == ["Bob", "Ann"]       # changed later, in the contact's history

def test_the_last_disposition_of_a_call_decides(opp):
    p = pipe("Sales", "New\nVM 1\nVM 2\nTalked\nWon"); up(stage_id=stage(p, "New")); rule(p, "conversation", None, "Talked"); rule(p, "interested", "New", "Won"); rule(p, "voicemail", "New", "VM 1"); rule(p, "voicemail", "VM 1", "VM 2")
    c = ring(); a.finish_call(c, "completed", 90); assert where(p)["Talked"] == ["Ann"]; a.mark(a.one("select * from calls where id=?", c), "interested"); assert where(p)["Won"] == ["Ann"] and not where(p)["Talked"]            # Autopilot said conversation, then you said interested
    B = "+13055550122"; c = ring(B); a.q("update calls set amd='machine_start' where id=?", c); a.finish_call(c, "completed", 5); a.finish_call(c, "completed", 5); assert where(p)["VM 1"] == ["Bob"]
    row = lambda: a.one("select * from calls where id=?", c); a.mark(row(), "voicemail"); assert where(p)["VM 1"] == ["Bob"]; a.mark(row(), "busy"); a.mark(row(), "voicemail"); assert where(p)["VM 1"] == ["Bob"]           # one call is one step
    c = ring(B); a.q("update calls set amd='machine_start' where id=?", c); a.finish_call(c, "completed", 5); assert where(p)["VM 2"] == ["Bob"]                               # the next voicemail is the next step
    k = {x["name"]: x["id"] for x in a.q("select id,name from cards")}; opp_do("move", card=k["Bob"], stage=stage(p, "New"), after=""); a.mark(row(), "interested"); assert where(p)["Won"] == ["Bob", "Ann"]                           # you dragged it since: from where it is now

def test_a_broken_change_never_stops_dialing(opp, monkeypatch):
    p = pipe(); up(stage_id=stage(p, "New")); rule(p, "no answer", "New", "Talking"); assert a.start_session(a.one("select max(id) i from lists")["i"]) == ""; s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s); after(s, DialCallStatus="no-answer"); assert where(p)["Talking"] == ["Ann"]     # a real session
    def boom(*x): raise RuntimeError("x")
    monkeypatch.setattr(a, "move_cards", boom); nxt(s); after(s, DialCallStatus="no-answer"); assert last()["outcome"] == "no answer" and "Dial" in nxt(s)

def test_leads_already_here_can_go_into_a_pipeline(opp):
    p = pipe(); see = lambda **k: web.get("/opportunities/leads", query_string={"p": p} | k, **AUTH).text; assert "no leads yet" in see(); up(); up("phone,name,company\n2125550111,Ann B,\n4155550144,Dee,Moss Law\n"); lists = [l["id"] for l in a.q("select id from lists order by id")]
    x = see(); assert "Select all 4<" in x and x.count("data-pk=") == 4; assert see(list=lists[1]).count("data-pk=") == 2 and see(q="moss").count("data-pk=") == 1 and "Dee" in see(q="(415) 555") and "Nobody found" in see(q="zzz")            # each phone number once
    add = lambda **k: web.post("/opportunities/add", data=k, **AUTH); bob = a.one("select id from leads where name='Bob'")["id"]
    assert add(stage=stage(p, "Talking"), ids=f"{bob}").get_data(as_text=True) == "Put 1 contact in Sales, under Talking." and "Bob" not in see() and "Select all 3<" in see() and add(stage=stage(p, "New"), ids="").status_code == 400 and add(stage=999, ids=str(bob)).status_code == 400
    add(stage=stage(p, "Won"), all="1", q="moss"); assert where(p) == {"New": [], "Talking": ["Bob"], "Won": ["Dee"]}; add(stage=stage(p, "New"), all="1", list=str(lists[0])); assert sorted(where(p)["New"]) == ["Ann B", "Cy"] or sorted(where(p)["New"]) == ["Ann", "Cy"]
    assert "Everyone here is already" in see() and add(stage=stage(p, "New"), all="1").status_code == 400 and a.one("select count(*) n from leads")["n"] == 5 and web.get("/opportunities/leads").status_code == 401                # nothing is copied or lost
    up("phone,name\n" + "".join(f"21255503{i:02},P{i}\n" for i in range(99)) + "3055550199,Q\n3055550198,R\n"); x = see(); assert x.count("data-pk=") == 100 and "Select all 101<" in x and "Showing the first 100" in x; assert "Put 101 contacts" in add(stage=stage(p, "New"), all="1").get_data(as_text=True)
    assert board().count("data-oppx") == 3 and "Edit pipeline" not in board()

def test_reporting_shows_the_totals(fresh):
    a.q("delete from calls"); now = time.time() - 5
    for out, secs, ans in (("no answer", 0, 0), ("voicemail", 9, 1), ("busy", 0, 0), ("answered", 20, 1), ("conversation", 80, 1), ("interested", 200, 1), ("interested", 30, 1), ("not interested", 15, 1), ("failed", 0, 0)): a.q("insert into calls(phone,outcome,duration,answered,at) values('+12125550111',?,?,?,?)", out, secs, ans, now)
    tot = lambda x: re.findall("<dt>(.*?)</dt><dd>(.*?)</dd>", x[x.index("<h3>Totals</h3>"):x.index("</dl>")]); want = [("Total dials", "8"), ("Unanswered", "3"), ("Answered", "5"), ("Conversations (1 minute or more)", "2"), ("Not interested", "1"), ("Interested", "2")]
    d, w = (web.get(f"/report?view={v}", **AUTH).text for v in ("day", "all")); assert tot(d) == tot(w) == want and "Totals by day" not in d and "Totals by day" in w
    row = w[w.index("Totals by day"):]; assert re.findall("<td>(?:<b>)?([\\d,]+)", row[:row.index("</table>")])[:6] == ["8", "3", "5", "2", "1", "2"]
    a.q("delete from calls"); assert [n for _, n in tot(web.get("/report?view=day", **AUTH).text)] == ["0"] * 6

def test_no_wait_after_a_call(fresh, monkeypatch):
    base = dict(hour_start="9", hour_end="20", ring="25", again="30", tz=a.DEFAULT_TZ); assert "Settings saved" in post("/settings", **base, wrap="0") and a.WRAP_SECONDS == 0 and 'name="wrap" min="0" max="60" required value="0"' in web.get("/", **AUTH).text
    s = begin(); a.q("update sessions set via='computer'"); nxt(s); c = last()["id"]; tw(f"/hook/lead?c={c}", CallSid="L1", CallStatus="in-progress"); x = after(s, DialCallStatus="completed", DialCallDuration="70"); assert "Pause" not in x and "/twiml/next" in x and last()["outcome"] == "conversation"
    assert "<Dial" in nxt(s); x = after(s, DialCallStatus="no-answer"); assert "Pause" not in x and "/twiml/next" in x
    a.q("update sessions set via='', status='done'"); s = begin(); nxt(s); tw(f"/hook/lead?c={last()['id']}", CallSid="L2", CallStatus="in-progress"); assert "Gather" not in after(s, DialCallStatus="completed", DialCallDuration="20")      # by phone: no key question either
    assert "Not saved" in post("/settings", **base, wrap="-1") and "Settings saved" in post("/settings", **base, wrap="4") and a.WRAP_SECONDS == 4; post("/settings", reset="1")

def test_recent_calls_are_on_the_call_screen_too(fresh):
    live = lambda: web.get("/live", **AUTH).json; assert live()["sess"] == ""; s = begin(); nxt(s); after(s, DialCallStatus="no-answer"); nxt(s); d = live(); assert "<h2>Recent calls</h2>" in d["sess"] and d["sess"] == d["recent"] and d["sess"].count('class="res"') == 2       # the same list as in Inbox
    page = web.get("/", **AUTH).text; box = page[page.index('<div id="sess">'):page.index('<div id="next">')]; assert "Recent calls" in box and page.count("<h2>Recent calls</h2>") == 2 and page.index('id="sess"') < page.index('data-view="inbox"')
    i = a.one("select min(id) i from calls where session_id=?", s["id"])["i"]; assert web.post(f"/calls/{i}/change", data={"result": "interested"}, **AUTH).json["ok"] and 'value="interested" selected' in live()["sess"] and a.live_session() and last()["outcome"] == "dialing"     # the call going on now is not touched
    a.end_session(s["id"], "done", ""); assert live()["sess"]; a.q("update calls set at=at-4000"); assert live()["sess"] == "" and "Recent calls" in live()["recent"]

def test_every_column_of_the_file_shows_while_you_call(fresh, monkeypatch):
    rows = "First Name,Last Name,Phone,Account Name,State,Job Title,Website,Roof age,Mobile,Notes,Empty\nAnn,Lee,212-555-0111,Lee Roofing,NY,Owner,https://lee.example.com,\"12 <b>years</b>\",917-555-0100,Likes email,\nBob,Ray,2125550112,,NY,Manager,javascript:alert(1),3,,,\n"
    lid = upload(rows); assert a.start_session(lid) == ""; s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s); see = lambda: web.get("/headset/state", **AUTH).text; x = see(); box = x[x.index('class="cinfo"'):x.index("</dl>")]
    assert re.findall("<dt>(.*?)</dt>", ungrip(box)) == ["Job Title", "Website", "Roof age", "Mobile", "Notes"] and "Owner" in box and '<a href="https://lee.example.com" target="_blank"' in box and "12 &lt;b&gt;years" in box and "Ann Lee" in x and "Lee Roofing" in x          # no name, phone or state twice
    with monkeypatch.context() as m: m.setattr(a, "file_details", lambda l: 1 / 0); assert see() == x                    # the file is read once, not every second
    after(s, DialCallStatus="no-answer"); nxt(s); y = see(); assert "Manager" in y and "Owner" not in y                                                           # the next person's own details
def test_call_screen_without_extra_columns(fresh): s = begin(); nxt(s); assert "Contact information" not in web.get("/headset/state", **AUTH).text and ">A</button></h2>" in web.get("/headset/state", **AUTH).text
def test_call_screen_never_links_to_scripts(fresh):
    upload("phone,state,Site\n2125550112,NY,javascript:alert(1)\n"); assert a.start_session(a.one("select max(id) i from lists")["i"]) == ""; s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s); x = web.get("/headset/state", **AUTH).text; assert "javascript:alert(1)" in x and all(u.startswith("https://www.google.com/search?q=") for u in re.findall('href="(.*?)"', x))

def test_name_company_and_phone_all_open_the_contact(opp):
    p = pipe(); up("phone,name,company,state\n2125550111,Ann,Lee Roofing,NY\n3055550122,,Ruiz Plumbing,NY\n4155550133,,,NY\n", stage_id=stage(p, "New")); i = {l["phone"]: l["id"] for l in a.q("select id,phone from leads")}
    opens = lambda x, k: re.findall(rf'data-contact="{i[k]}">(.*?)</button>', x); A, R, N = "+12125550111", "+13055550122", "+14155550133"
    x = web.get("/contacts", **AUTH).text; assert opens(x, A) == ["Ann", "Lee Roofing", "(212) 555-0111"] and opens(x, R) == ["No name", "Ruiz Plumbing", "(305) 555-0122"] and opens(x, N) == ["No name", "(415) 555-0133"]
    x = board(p); assert opens(x, A) == ["Ann", "Lee Roofing", "(212) 555-0111"] and opens(x, R) == ["Ruiz Plumbing", "(305) 555-0122"] and opens(x, N) == ["(415) 555-0133"] * 2                      # the company is the title when there is no name
    for k in (A, R): a.q("insert into calls(lead_id,phone,outcome,ended,at) values(?,?,'busy',1,?)", i[k], k, time.time()); a.q("insert into callbacks(phone,to_phone,at) values(?,?,?)", k, a.FROM, time.time() - 99)
    d = web.get("/live", **AUTH).json; assert opens(d["recent"], R) == ["No name", "Ruiz Plumbing", "(305) 555-0122"] and opens(d["missed"], R) == ["Ruiz Plumbing", "(305) 555-0122"] and opens(d["missed"], A) == ["Ann", "(212) 555-0111"]
    assert '<h2 id="ftitle">Ruiz Plumbing</h2>' in web.get(f"/contacts/{i[R]}", **AUTH).text and "<b>Ruiz Plumbing</b><br>" in web.get("/opportunities/leads?p=0", **AUTH).text; a.q("delete from callbacks")
    old = a.one("select max(id) i from lists")["i"]; up("phone,company\n3055550122,Ruiz Plumbing Inc\n"); post(f"/lists/{old}/delete"); j = a.one("select id from leads where phone=?", R)["id"]; x = web.get("/live", **AUTH).json["recent"]; assert f'data-contact="{j}">Ruiz Plumbing Inc</button>' in x and "Ann" not in x           # the list is gone, the person is in another one
    assert a.start_session(a.one("select max(id) i from lists")["i"]) == ""; s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s); x = web.get("/headset/state", **AUTH).text; assert f'<h2 class="lead"><button type="button" class="pl" data-contact="{j}">Ruiz Plumbing Inc</button></h2>' in x and x.count("Ruiz Plumbing Inc") == 1 and f'data-contact="{j}">(305) 555-0122</button>' in x

def test_any_columns_show_in_the_contact(fresh):
    f = "My roofing leads,,,,,,,,,\n\nPhone Number,Company Name,City,State,Facebook Link ID,Instagram Link ID,LinkedIn Profile,Amount of Reviews,Website,Other\n(305) 555-0122,Ruiz Plumbing,St. Petersburg,Florida,facebook.com/ruiz,ruizplumbing,https://www.linkedin.com/company/ruiz,128,ruiz.example,St.Louis\n"
    lid = upload(f); l = a.one("select * from leads where list_id=?", lid); assert (l["phone"], l["company"], l["state"]) == ("+13055550122", "Ruiz Plumbing", "FL")                     # a title above the column names is skipped
    x = web.get(f"/contacts/{l['id']}", **AUTH).text; x = ungrip(x); d = dict(re.findall("<dt>(.*?)</dt><dd>(.*?)</dd>", re.sub(r' <a class="find".*?</a>', "", x[x.index("<h3>Contact information"):], flags=re.S), re.S)); link = lambda k: re.findall('href="(.*?)"', d[k])
    assert d["City"] == "St. Petersburg" and d["Amount of Reviews"] == "128" and d["Instagram Link ID"] == "ruizplumbing" and d["Other"] == "St.Louis"
    assert link("Facebook Link ID") == ["https://facebook.com/ruiz"] and link("LinkedIn Profile") == ["https://www.linkedin.com/company/ruiz"] and link("Website") == ["https://ruiz.example"]
    assert [a.weblink(v, "Website") for v in ("javascript:alert(1)", "a@b.com", "not a site.com", "http://x\"onclick=1", "12.5")] == [""] * 5 and "No phone column" in up("Name,City\nA,B\n")

def test_choose_the_columns_before_uploading(opp):
    f = "Title,,,,,\nPhone Number,Company,State,Reviews,,Website,\n(305) 555-0122,Ruiz,FL,128,x1,ruiz.example,\n3055550123,Moss,FL,,,moss.example,\n,,,,,,\n"; send = lambda path, text=f, **k: web.post(path, data=dict(name="L", scrubbed="1", file=(io.BytesIO(text.encode()), "biz.csv"), **k), follow_redirects=True, **AUTH)
    d = send("/lists/columns").json; assert [(c["n"], c["name"], c["example"], c["phone"]) for c in d["columns"]] == [(0, "Phone Number", "(305) 555-0122", True), (1, "Company", "Ruiz", False), (2, "State", "FL", False), (3, "Reviews", "128", False), (4, "Column E, no title", "x1", False), (5, "Website", "ruiz.example", False)] and d["people"] == 2 and d["file"] == "biz.csv" and "calling hours" in d["columns"][2]["use"]
    assert not a.q("select 1 from leads") and "No phone column" in send("/lists/columns", "Name\nA\n").json["error"] and "no leads" in send("/lists/columns", "").json["error"] and web.post("/lists/columns").status_code == 401
    assert "Keep the phone column" in send("/lists", cols="1,2").text and not a.q("select 1 from leads"); p = pipe(); assert "Put 2 contacts in Sales" in send("/lists", cols="0,1,5,77,x", stage_id=stage(p, "New")).text
    l = a.one("select * from leads where company='Ruiz'"); assert (l["phone"], l["state"]) == ("+13055550122", ""); x = web.get(f"/contacts/{l['id']}", **AUTH).text; x = x[x.index("<h3>Contact information"):]; assert "Website" in x and "ruiz.example" in x and "Reviews" not in x and "128" not in x and "<dt>State" not in ungrip(x)
    raw = bytes(a.one("select data from list_files where list_id=?", l["list_id"])["data"]).decode(); assert raw.splitlines()[0] == "Phone Number,Company,Website" and "128" not in raw                                           # left-out columns are not kept anywhere
    send("/lists", cols="0,1,2,3,4,5,6"); assert "Reviews" in web.get(f"/contacts/{a.one('select max(id) i from leads')['i']}", **AUTH).text or a.one("select state from leads order by id desc")["state"] == "FL"

def test_search_google_for_each_value(fresh):
    lid = upload("phone,name,company,City,Site,Notes\n2125550111,Ann Lee,Lee & Sons,St. Paul,lee.example/a?b=1,\"a \"\"b\"\" <i>\"\n"); assert a.start_session(lid) == ""; s = a.live_session(); tw(f"/twiml/begin?s={s['id']}", CallSid=s["my_sid"], Digits="1"); nxt(s)
    from urllib.parse import unquote; hits = lambda x: [unquote(u) for u in re.findall('class="find" href="https://www.google.com/search\\?q=([^"]*)" target="_blank" rel="noopener noreferrer"', x)]
    x = web.get("/headset/state", **AUTH).text; assert hits(x) == ["St. Paul", "lee.example/a?b=1", 'a "b" <i>'] and 'aria-label="Search Google for St. Paul"' in x and "<i>" not in x
    d = web.get(f"/contacts/{last()['lead_id']}", **AUTH).text; assert "St. Paul" in hits(d) and "Lee & Sons" in hits(d) and len(hits(d)) == 6
    x = web.get("/contacts", **AUTH).text; assert 'class="pl un" data-contact' in x and "Lee &amp; Sons</button>" in x and "link file" not in x and "class=\"find\"" not in x

def test_contact_information_comes_first_with_search(fresh):
    lid = upload("phone,first name,last name,company,state,City\n2125550111,Ann,Lee,Lee Co,NY,Troy\n2125550112,,,Moss,,\n"); i = [l["id"] for l in a.q("select id from leads order by id")]; see = lambda n: web.get(f"/contacts/{i[n]}", **AUTH).text
    rows = lambda x: re.findall('<dt>([^<]*)</dt><dd>([^<]*?)( <a class="find")?(?=<| *$)', ungrip(x[:x.index("Times called")])); x = see(0); assert x.index("Contact information") < x.index("Times called") < x.index("Notes") < x.index("In RingAt") < x.index("History")
    assert [(k, v.strip()) for k, v, f in rows(x)] == [("Name", "Ann Lee"), ("Company", "Lee Co"), ("Phone", "(212) 555-0111"), ("state", "NY"), ("City", "Troy")] and x.count('class="find"') == 5 and "None" not in x[:x.index("In RingAt")]
    y = see(1); assert "Not given" in y and y.count('class="find"') == 2
    a.q("delete from list_files"); x = see(0); assert [(k, v.strip()) for k, v, f in rows(x)] == [("Name", "Ann Lee"), ("Company", "Lee Co"), ("Phone", "(212) 555-0111"), ("State", "NY")] and x.count('class="find"') == 4                 # a list from before files were kept

# ---------- calendar ----------
on_ = lambda y, m, d: datetime(y, m, d).date()
def task(**k): r = web.post("/calendar/save", data={"title": "Call Ann", "day": "2026-12-23", "at": "09:00", "mins": "30"} | k, **AUTH); return r.status_code, r.get_data(as_text=True)
def cal(view="day", at="2026-12-23"): return web.get(f"/calendar?view={view}&at={at}", **AUTH).text
@pytest.fixture
def cald(fresh, monkeypatch): a.q("delete from tasks"); monkeypatch.setattr(a, "goal_today", lambda now: on_(2026, 12, 22)); monkeypatch.setattr(a.time, "time", lambda: datetime(2026, 12, 22, 12, tzinfo=ZoneInfo("America/New_York")).timestamp())

def test_calendar_views(cald):
    page = web.get("/", **AUTH).text; assert re.findall('data-tab="(.*?)"', page)[3:5] == ["leads", "calendar"] and web.get("/calendar").status_code == 401
    d = web.get("/calendar", **AUTH).text; hours = re.findall('<span style="top:\\d+px">(.*?)</span>', d); assert hours[0] == "12 AM" and hours[23] == "11 PM" and len(hours) == 24 and "Tuesday, December 22, 2026" in d and d.count("data-slot") == 1 and "nowline" in d
    w = cal("week"); assert re.findall('data-slot="(.*?)"', w) == [f"2026-12-{n}" for n in range(20, 27)] and "December 20 to 26, 2026" in w and len(re.findall('<span style="top', w)) == 24 and 'data-calat="2026-12-16"' in w and 'data-calat="2026-12-30"' in w
    m = cal("month"); s = re.findall('data-slot="(.*?)"', m); assert s[0] == "2026-11-29" and s[-1] == "2027-01-02" and len(s) == 35 and "December 2026" in m and "12 AM" not in m and 'data-calat="2026-11-01"' in m and 'data-calat="2027-01-01"' in m and m.count("cell other") == 4
    assert "December 27 to January 2, 2027" in cal("week", "2026-12-30") and "Tuesday, December 22" in cal("day", "nonsense") and "February 2027" in cal("month", "2027-02-28") and "Tuesday, December 22" in cal("day", "9999-01-01")

def test_tasks(cald):
    assert task()[0] == 204 and task(title="  Send   <b>quote</b> ", at="", note="By email")[0] == 204; x = cal(); assert "9:00 AM</time> Call Ann" in x and "Send &lt;b&gt;quote&lt;/b&gt;" in x and "top:432.0px;height:22.0px" in x and x.index("quote") < x.index("Call Ann") and "Call Ann" in cal("week") and "Call Ann" in cal("month") and "Call Ann" not in cal("day", "2026-12-24")
    for bad, why in [(dict(title=" "), "what the task is"), (dict(day="2026-02-30"), "Pick a day"), (dict(day=""), "Pick a day"), (dict(at="25:00"), "time is not right"), (dict(mins="0"), "length"), (dict(id="999"), "no longer exists")]: assert task(**bad)[0] == 400 and why in task(**bad)[1], bad
    i = a.one("select id from tasks where title='Call Ann'")["id"]; assert task(id=i, title="Call Bob", day="2026-12-24", at="23:45", mins="60", done="1")[0] == 204 and a.one("select count(*) n from tasks")["n"] == 2; x = cal("day", "2026-12-24"); assert "Call Bob" in x and 'class="ev at done"' in x and "top:1140.0px;height:10.0px" in x         # stops at midnight
    web.post("/calendar/done", data={"id": i}, **AUTH); assert "at done" not in cal("day", "2026-12-24"); assert web.post("/calendar/delete", data={"id": i}, **AUTH).status_code == 204 and "Call Bob" not in cal("day", "2026-12-24") and web.post("/calendar/delete", data={}, **AUTH).status_code == 404
    for n in range(6): task(title=f"T{n}", day="2026-12-25", at="")
    assert "2 more" in cal("month") and len(re.findall(r">T\d<", cal("week"))) == 6

def test_tasks_at_the_same_time_share_the_width(cald):
    task(title="A", mins="60"); task(title="B", at="09:30"); task(title="C", at="10:00"); task(title="D", at="12:00"); s = {i["title"]: (i["left"], i["width"]) for i in a.side_by_side(a.calendar_items(on_(2026, 12, 23), on_(2026, 12, 23))[on_(2026, 12, 23)])}
    assert s == {"A": (0.0, 50.0), "B": (50.0, 50.0), "C": (0.0, 100.0), "D": (0.0, 100.0)} or s["D"] == (0.0, 100.0) and s["A"] == (0.0, 50.0) and s["B"] == (50.0, 50.0)

def test_campaigns_are_on_the_calendar(cald):
    lid = upload(); row = lambda **k: a.q("insert into schedules(name,list_id,days,at,tz,date,enabled,last_run) values(?,?,?,?,?,?,?,?)", *(dict(name="Morning", list_id=lid, days="01234", at="09:00", tz="America/New_York", date="", enabled=1, last_run="") | k).values())
    row(); row(name="West", days="", at="22:00", tz="America/Los_Angeles", date="2026-12-23"); row(name="Off one", enabled=0); w = cal("week"); assert w.count("Campaign: Morning") == 3 and "Off one" not in w and "Campaign: Morning" not in cal("day", "2026-12-22")             # Wed to Fri: this morning is over
    assert "Campaign: West" in cal("day", "2026-12-24") and "1:00 AM" in cal("day", "2026-12-24") and "Campaign: West" not in cal("day", "2026-12-23") and "Campaign: Morning" in cal("month")                                                      # in your own time zone

# ---------- Google Calendar ----------
class FakeCal:
    """Stands in for Google Calendar and Google Tasks."""
    def __init__(self):
        self.cals = [dict(id="me@x.com", primary=True, selected=True, accessRole="owner", summary="me@x.com", backgroundColor="#123456"), dict(id="hol#1", selected=True, accessRole="reader", summary="Holidays"), dict(id="hidden", accessRole="owner", summary="Hidden")]
        self.ev, self.todo, self.fail, self.scope, self.calls, self.lose = {c["id"]: {} for c in self.cals}, {}, None, None, [], False
    def add(self, id, start, end, cal="me@x.com", **k): self.ev[cal][id] = dict(id=id, iCalUID=id, summary=id, status="confirmed", start=start, end=end, organizer={"self": True}) | k
    def __call__(self, method, url, token=None, who="gs", params=None, json=None, data=None):
        import re, copy; from urllib.parse import unquote; self.calls.append((method, url)); params = params or {}
        def bad(status, text="no"): e = a.SheetError("Google said: " + text); e.status = status; raise e
        if "oauth2" in url: return dict(access_token="T", refresh_token="CR", expires_in=3600, scope=self.scope or " ".join(a.GC_SCOPES))
        assert who == "gc" and token == "T"
        if self.fail: self.fail(method, url)
        if url.endswith("/calendarList"): return {"items": self.cals}
        if url.endswith("/calendarList/primary"): return self.cals[0]
        if url.endswith("/users/@me/lists"): return {"items": [{"id": "L"}]}
        if "tasks.googleapis" in url:
            i = url.split("/tasks/")[-1] if "/tasks/" in url.split("/lists/")[1] else ""
            if not i: return {"items": [t for t in self.todo.values() if params["dueMin"] <= t["due"] < params["dueMax"]]}
            if i not in self.todo: bad(404)
            if method == "DELETE": del self.todo[i]; return {}
            if method == "PATCH": self.todo[i].update(json)
            return dict(self.todo[i])
        c, i = map(lambda x: unquote(x or ""), re.search(r"/calendars/([^/]+)/events(?:/(.+))?$", url).groups()); box = self.ev["me@x.com" if c == "primary" else c]
        if method == "GET" and not i:
            key = lambda v: v.get("date") or v.get("dateTime")
            hit = [e for e in box.values() if key(e["start"])[:10] <= params["timeMax"][:10] and key(e["end"])[:10] >= params["timeMin"][:10]]
            n = int(params.get("pageToken") or 0); return copy.deepcopy({"items": hit[n:n + 2]} | ({"nextPageToken": str(n + 2)} if n + 2 < len(hit) else {}))
        if method == "POST":
            if json["id"] in box: bad(409, "already exists")
            assert re.fullmatch(r"[0-9a-v]{5,1024}", json["id"]); box[json["id"]] = dict(iCalUID=json["id"], status="confirmed", organizer={"self": True}) | copy.deepcopy(json)
            if self.lose: self.lose = False; raise a.SheetError("Google did not answer. Try again in a moment.")
            return {}
        if i not in box: bad(404)
        if method == "DELETE": del box[i]; return {}
        if method == "PATCH":
            for k, v in json.items(): box[i][k] = {x: y for x, y in (box[i].get(k, {}) | v).items() if y is not None} if isinstance(v, dict) else v
        return copy.deepcopy(box[i])

@pytest.fixture
def gcal(cald, monkeypatch):
    a.q("delete from schedules"); g = FakeCal(); a.gc_seen.clear(); a.gc_pass.update({"token": "", "until": 0, "for": ""})
    for k, v in (("google", g), ("GOOGLE_ID", "id"), ("GOOGLE_SECRET", "sec")): monkeypatch.setattr(a, k, v)
    for k in ("gc_refresh", "gc_email", "gc_error", "gc_camps", "gc_tasks", "gc_state", "gs_refresh"): a.set_kv(k, "")
    g.revoked = []; monkeypatch.setattr(a.requests, "post", lambda u, **k: g.revoked.append(k["data"]["token"])); return g
def allow(code="c"):
    u = web.get("/calendar/google", **AUTH).headers["Location"]; assert "calendar.events" in u and "auth%2Ftasks" in u and "access_type=offline" in u and "redirect_uri=https%3A%2F%2Fd.example.com%2Fgoogle%2Fcallback" in u
    return web.get("/google/callback", query_string={"state": a.get_kv("gc_state")} | ({"code": code} if code else {"error": "access_denied"}), **AUTH).text
def look(at="2026-12-22", view="day"):
    import html; a.gc_seen.clear(); x = web.get("/calendar", query_string=dict(view=view, at=at), **AUTH); assert x.status_code == 200
    return x.text, {(t["title"], t["day"]): t for t in (json.loads(html.unescape(m)) for m in re.findall(r"data-task='([^']*)'", x.text))}
def put(what="save", **f): return web.post(f"/calendar/{what}", data=dict(title="Call Ann", day="2026-12-22", at="09:00", mins="30") | f, **AUTH)
def T(day, hour): return {"dateTime": f"{day}T{hour}:00-05:00"}

def test_calendar_connect_button_and_refusals(gcal, monkeypatch):
    assert 'href="/calendar/google"' in look()[0]
    assert "Permission was not given" in allow(None) and not a.gc_on()
    gcal.scope = a.GC_SCOPES[1]; assert "leave the boxes ticked" in allow() and not a.gc_on(); gcal.scope = None
    assert "has expired" in web.get("/google/callback?state=calnope&code=c", **AUTH).text and not a.gc_on()
    assert "Google Calendar is connected" in allow() and a.gc_on(); x = look()[0]; assert "Connected to Google Calendar" in x and "me@x.com" in x and "data-caloff" in x
    monkeypatch.setattr(a, "GOOGLE_ID", ""); assert "disabled>Connect Google Calendar" in look()[0]

def test_everything_in_google_shows(gcal):
    gcal.add("Lunch", T("2026-12-22", "12:00"), T("2026-12-22", "13:00")); gcal.add("From London", {"dateTime": "2026-12-22T14:30:00Z"}, {"dateTime": "2026-12-22T15:00:00Z"})
    gcal.add("Trip", {"date": "2026-12-21"}, {"date": "2026-12-24"}); gcal.add("Night", T("2026-12-22", "23:00"), T("2026-12-23", "01:00")); gcal.add("Christmas", {"date": "2026-12-25"}, {"date": "2026-12-26"}, cal="hol#1")
    gcal.add("Secret", T("2026-12-22", "12:00"), T("2026-12-22", "13:00"), cal="hidden"); gcal.add("Guests", T("2026-12-22", "15:00"), T("2026-12-22", "16:00"), attendees=[{"email": "b@x.com"}])
    gcal.todo["t1"] = dict(id="t1", title="Buy milk", due="2026-12-22T00:00:00.000Z", status="needsAction"); allow(); x, t = look(view="week")
    assert t["Lunch", "2026-12-22"]["at"] == "12:00" and t["Lunch", "2026-12-22"]["mins"] == 60 and t["From London", "2026-12-22"]["at"] == "09:30"
    assert {d for n, d in t if n == "Trip"} == {"2026-12-21", "2026-12-22", "2026-12-23"} and t["Trip", "2026-12-21"]["span"] == 1
    assert (t["Night", "2026-12-22"]["mins"], t["Night", "2026-12-23"]["at"], t["Night", "2026-12-23"]["mins"]) == (60, "00:00", 60)
    assert t["Christmas", "2026-12-25"]["edit"] == 0 and t["Guests", "2026-12-22"]["edit"] == 0 and t["Buy milk", "2026-12-22"]["at"] == "" and not any(n == "Secret" for n, _ in t) and "#123456" in x
    assert "Lunch" in look(view="month")[0]; gcal.add("Added in Google", T("2026-12-22", "17:00"), T("2026-12-22", "18:00")); assert "Added in Google" in look()[0]

def test_ringat_tasks_go_to_google(gcal):
    put(title="Before connecting", note="old"); allow(); assert not a.q("select * from tasks") and [e["summary"] for e in gcal.ev["me@x.com"].values()] == ["Before connecting"]
    assert put(uid="a" * 32).status_code == 204; e = gcal.ev["me@x.com"]["ringat" + "a" * 32]; assert e["start"] == {"dateTime": "2026-12-22T09:00:00", "timeZone": a.DEFAULT_TZ} and not a.q("select * from tasks")
    gcal.lose = True; r = put(uid="b" * 32, title="Lost"); assert r.status_code == 400 and "Not saved" in r.text; assert put(uid="b" * 32, title="Lost, changed").status_code == 204; assert [e["summary"] for e in gcal.ev["me@x.com"].values() if "Lost" in e["summary"]] == ["Lost, changed"]
    assert put(at="", title="All day", uid="c" * 32).status_code == 204 and gcal.ev["me@x.com"]["ringat" + "c" * 32]["end"] == {"date": "2026-12-23"}

def test_changing_google_events_from_ringat(gcal):
    gcal.add("Lunch", T("2026-12-22", "12:00"), T("2026-12-22", "13:00"), location="Cafe", description="x" * 5000); allow(); k = dict(kind="event", id="Lunch", cal="me@x.com"); e = gcal.ev["me@x.com"]["Lunch"]
    assert put(**k, title="Late lunch", at="12:00", mins="60", note="x" * 4000).status_code == 204; assert e["summary"] == "Late lunch" and e["location"] == "Cafe" and len(e["description"]) == 5000 and e["start"] == T("2026-12-22", "12:00")
    put(**k, title="Late lunch", at="14:00", mins="60", note="x" * 4000, done="1"); assert e["start"]["dateTime"] == "2026-12-22T14:00:00" and look()[1]["Late lunch", "2026-12-22"]["done"] == 1
    put(**k, title="Late lunch", at="", note="x" * 4000); assert e["start"] == {"date": "2026-12-22"} and e["end"] == {"date": "2026-12-23"}
    gcal.add("Guests", T("2026-12-22", "15:00"), T("2026-12-22", "16:00"), attendees=[{"email": "b@x.com"}]); r = put(**(k | {"id": "Guests"})); assert r.status_code == 400 and "only be changed in Google" in r.text
    gcal.todo["t1"] = dict(id="t1", title="Buy milk", due="2026-12-22T00:00:00.000Z", status="needsAction"); put(kind="todo", id="t1", cal="L", title="Buy milk", at="", done="1", day="2026-12-23"); assert gcal.todo["t1"]["status"] == "completed" and gcal.todo["t1"]["due"][:10] == "2026-12-23"
    assert put("delete", kind="todo", id="t1", cal="L").status_code == put("delete", **k).status_code == put("delete", **k).status_code == 204 and "Lunch" not in gcal.ev["me@x.com"] and not gcal.todo

def test_campaigns_go_to_google_once(gcal):
    a.q("insert into lists(name) values('L')"); c = a.q("insert into schedules(name,list_id,days,at,tz,enabled,created) values('Morning',1,'01234','14:00','America/New_York',1,1)") if "created" in a.one("select sql from sqlite_master where name='schedules'")["sql"] else a.q("insert into schedules(name,list_id,days,at,tz,enabled) values('Morning',1,'01234','14:00','America/New_York',1)")
    allow(); camps = lambda: [e for i, e in gcal.ev["me@x.com"].items() if i.startswith("ringatcamp")]
    assert [(e["summary"], e["start"]["dateTime"], e["recurrence"]) for e in camps()] == [("RingAt: Morning", "2026-12-22T14:00:00", ["RRULE:FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"])]
    a.calendar_sync(); assert len(camps()) == 1 and look()[0].count("Morning</") + look()[0].count("Morning<span") == 1
    a.q("update schedules set at='15:00' where id=?", c); a.calendar_sync(); assert [e["start"]["dateTime"][11:16] for e in camps()] == ["15:00"]
    a.q("update schedules set enabled=0 where id=?", c); a.calendar_sync(); assert not camps()

def test_google_calendar_trouble(gcal):
    allow(); a.set_kv("gs_refresh", "SHEET")
    def tasks_off(m, u):
        if "tasks.googleapis" in u: e = a.SheetError("Google said: off"); e.status = 403; raise e
    gcal.fail = tasks_off; look(); assert "Google Tasks are not shown" in look()[0]
    def down(m, u): raise a.SheetError("Google did not answer. Try again in a moment.")
    gcal.fail = down; assert "Google did not answer" in look()[0]; r = put(); assert r.status_code == 400 and "Not saved. Google did not answer" in r.text
    gcal.fail = None; put("disconnect"); assert not a.gc_on() and gcal.revoked == [] and a.get_kv("gs_refresh") == "SHEET"; a.set_kv("gs_refresh", "")
    allow(); put("disconnect"); assert gcal.revoked == ["CR"] and "Connect Google Calendar" in look()[0]

def test_ended_calendar_keeps_the_sheet(cald, monkeypatch):
    class R: ok = False; status_code = 400; content = b"x"; json = staticmethod(lambda: {"error": "invalid_grant"})
    monkeypatch.setattr(a.requests, "request", lambda *x, **k: R()); monkeypatch.setattr(a, "GOOGLE_ID", "id"); monkeypatch.setattr(a, "GOOGLE_SECRET", "s"); a.gc_seen.clear(); a.gc_pass["for"] = ""
    a.set_kv("gs_refresh", "SHEET"); a.set_kv("gc_refresh", "CAL"); a.set_kv("gc_email", "me@x.com"); x = look()[0]
    assert "Reconnect Google Calendar" in x and a.get_kv("gs_refresh") == "SHEET" and not a.get_kv("gc_refresh")
    for k in ("gs_refresh", "gc_email"): a.set_kv(k, "")

def test_delete_contacts():
    lid = upload(FIVE); other = upload("phone,name\n2125550131,Twin\n"); ids = {r["name"]: r["id"] for r in a.q("select id,name from leads")}; P = {r["name"]: r["phone"] for r in a.q("select name,phone from leads")}
    rm = lambda *n: post("/contacts/delete", ids=",".join(str(ids[x]) for x in n)); left = lambda: {r["name"] for r in a.q("select name from leads")}
    a.q("delete from cards"); a.q("delete from stages"); a.q("delete from pipelines"); a.new_pipeline("Pipe", ["New"]); st = a.one("select id from stages")["id"]; a.to_stage(st, [(P[n], n, "") for n in ("P0", "P2")])
    camp("/pick", campaign="new", name="Hot", do="add", ids=f"{ids['P0']},{ids['P2']}"); c = a.one("select id from schedules")["id"]
    a.q("insert into calls(lead_id,phone,outcome,at) values(?,?,'busy',1)", ids["Twin"], P["Twin"]); a.block(P["P2"])
    assert "Tick at least" in post("/contacts/delete", ids="") and "already gone" in post("/contacts/delete", ids="9999")
    a.q("update schedules set locked=? where id=?", time.time() + 900, c); assert "Not deleted. A locked campaign" in rm("P1", "P2") and len(left()) == 6; a.q("update schedules set locked=0")
    assert "Deleted P2." in rm("P2") and "P2" not in left() and a.one("select 1 from dnc where phone=?", P["P2"]) and [r["name"] for r in a.q("select name from cards")] == ["P0"] and a.one("select count(*) n from campaign_leads")["n"] == 1
    assert "Deleted 2 contacts." in rm("P3", "Twin") and left() == {"P0", "P1", "P4"} and a.one("select count(*) n from calls")["n"] == 1
    upload("phone,name\n2125550177,Stranger\n"); assert a.one("select id from leads where name='Stranger'")["id"] == ids["Twin"] and not a.one("select 1 from calls where lead_id=?", ids["Twin"])      # the id is used again

def test_the_person_on_the_phone_is_not_deleted():
    lid = upload(FIVE); s = go(new_camp(list_id=lid, when="hand", days=[])); nxt(s); c = a.one("select * from calls order by id desc limit 1")
    assert "calling right now" in post("/contacts/delete", ids=str(c["lead_id"])) and a.one("select 1 from leads where id=?", c["lead_id"])
    other = a.one("select id from leads where id!=? order by id", c["lead_id"])["id"]; assert "Deleted" in post("/contacts/delete", ids=str(other)); after(s, DialCallStatus="busy"); a.q("update calls set ended=1, marked=1"); nxt(s)
    assert a.one("select lead_id from calls order by id desc limit 1")["lead_id"] not in (other, c["lead_id"])

def test_repeating_lockdown_comes_back(monkeypatch):
    t = datetime(2026, 12, 21, 8, 0, tzinfo=ZoneInfo("America/New_York")).timestamp(); clock_ = [t]; monkeypatch.setattr(a.time, "time", lambda: clock_[0]); H, D = 3600, 86400
    lid = upload(); form = dict(name="Morning", list_id=lid, when="repeat", days=list("0123456"), at="09:00", tz="America/New_York"); i = new_camp(**form, lockdown="1"); get = lambda: a.one("select * from schedules where id=?", i)
    def to(x): clock_[0] = x; a.tick()
    page = lambda: web.get("/", **AUTH).text; refused = lambda: "in lockdown mode. You can only" in camp(f"/{i}/toggle") and "in lockdown mode" in camp(f"/{i}", **form | {"at": "11:00"}) and "in lockdown mode" in camp(f"/{i}/unlock") and get()["enabled"] and get()["at"] == "09:00"
    assert get()["locked"] == t + H and refused()
    camp(f"/{i}/start"); assert a.live_session()["campaign_id"] == i and refused(); web.post("/session/stop", **AUTH)                     # started by hand: still locked
    to(t + H); assert a.live_session() and not a.locked(get()) and "Lockdown mode is open" in page() and "Turn off lockdown mode" in page() and "first, then stop" in camp(f"/{i}/delete")
    to(t + 3 * H); assert not a.locked(get()) and a.lock_open(get())                                                                       # a long session: open until it ends
    marks = web.get("/live", **AUTH).json["locks"]; web.post("/session/stop", **AUTH); to(t + 3 * H + 5); assert get()["locked"] == t + H + D and refused() and web.get("/live", **AUTH).json["locks"] != marks
    to(t + H + D); web.post("/session/stop", **AUTH); to(clock_[0] + 500); assert not a.locked(get()); assert "locks again when this session" in camp(f"/{i}", **form | {"at": "10:00", "lockdown": "1"}); to(t + H + D + 601); assert get()["locked"] == t + 2 * H + D and get()["at"] == "10:00"     # over at once: still 10 minutes to change it
    to(t + 5 * D); assert get()["locked"] == t + 5 * D + 2 * H                                                                             # the server was down for days: it is locked again
    to(t + 5 * D + 2 * H); assert "Lockdown mode is off for Morning" in camp(f"/{i}/unlock"); web.post("/session/stop", **AUTH); to(t + 5 * D + 4 * H); assert not a.locked(get()) and not get()["opened"]
    camp(f"/{i}/lockdown"); to(t + 6 * D + 2 * H); camp(f"/{i}/toggle"); web.post("/session/stop", **AUTH); to(t + 6 * D + 5 * H); assert not get()["enabled"] and not a.locked(get())             # turned off in time: stays off

def test_contact_information_order():
    a.set_kv("info_order", ""); upload("phone,name,Email,City,Email\n2125550121,Ann,a@x.com,Troy,b@x.com\n"); upload("phone,name,Website,City\n2125550122,Bob,b.com,Rye\n"); A, B = (a.one("select id from leads where name=?", n)["id"] for n in ("Ann", "Bob"))
    keys = lambda i: re.findall('data-k="(.*?)"', web.get(f"/contacts/{i}", **AUTH).text); put = lambda *k: web.post("/contacts/order", data={"k": list(k)}, **AUTH).status_code
    assert keys(A) == ["name", "company", "phone", "email", "city", "email #2"] and keys(B) == ["name", "company", "phone", "website", "city"] and put() == 400
    assert put("city", "name", "website", "company", "phone") == 204 and keys(B) == ["city", "name", "website", "company", "phone"] and keys(A) == ["city", "name", "company", "phone", "email", "email #2"]
    assert put("email #2", "phone", "city", "name", "company", "email") == 204 and keys(A) == ["email #2", "phone", "city", "name", "company", "email"] and keys(B) == ["phone", "city", "name", "website", "company"]       # Website, which Ann does not have, stays after Name
    c = dict(lead_id=A); assert [r[0] for r in a.info_on_call(c)] == ["email #2", "city", "email"]          # the call screen: the same order
    a.set_kv("info_order", "")
