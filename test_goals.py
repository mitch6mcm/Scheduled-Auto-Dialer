import json, time
from datetime import datetime
from zoneinfo import ZoneInfo
import pytest, requests
from test_app import a, web, AUTH, fresh, upload

T = lambda h, m=0, d=21: datetime(2026, 12, d, h, m, tzinfo=ZoneInfo("America/New_York")).timestamp()      # the 21st is a Monday
def post(p, **d): return web.post(p, data=d, follow_redirects=True, **AUTH).get_data(as_text=True)
def dials(n, at, outcome="no answer"): a.many("insert into calls(phone,outcome,at) values(?,?,?)", [("+12125550111", outcome, at)] * n)
def rows(): return {r["at"]: (r["result"], r["pay"]) for r in a.q("select * from goal_days order by at")}
FORM = dict(at=["14:00", "11:00"], dials=["10", "5"], amount=["7.50", "5"], days=list("01234"), first="Mitch", last="M", email="m@example.com", cap="")

class Ans:
    def __init__(self, code, body=None): self.status_code, self.body, self.text = code, body, json.dumps(body)
    def json(self): return self.body

@pytest.fixture(autouse=True)
def clean(fresh, monkeypatch):
    for t in ("goals", "goal_days"): a.q(f"delete from {t}")
    now = [T(9)]; monkeypatch.setattr(a.time, "time", lambda: now[0])
    sent = []; ans = [Ans(201, {"id": "D1"})]
    def req(method, url, **k):
        sent.append((method, url, k))
        if isinstance(ans[0], Exception): raise ans[0]
        return ans[0]
    monkeypatch.setattr(a.requests, "request", req); monkeypatch.setattr(a, "PLEDGE_KEY", "k")
    return type("X", (), dict(now=now, sent=sent, ans=ans))

def on(real=False, **k):
    assert "Goals saved" in post("/goals", **FORM | k); assert "Dial goals are on" in post("/goals/toggle")
    if real: post("/goals/charity", id="org-1", name="Red Cross"); assert "Real donations are on" in post("/goals/real")

def test_box_and_checks(clean):
    assert 'class="goals"' not in web.get("/", **AUTH).text
    on(); dials(4, T(8)); dials(9, T(8), "failed"); x = web.get("/live", **AUTH).json["goals"]
    assert "<b>4</b> dials today" in x and "1 more dial by 11:00 AM to keep your $5" in x and "6 more to go, or $7.50 goes to charity" in x and "Practice" in x
    dials(1, T(8, 30)); x = web.get("/live", **AUTH).json["goals"]; assert "✓" in x and "5 more dials by 2:00 PM to keep your $7.50" in x
    page = web.get("/", **AUTH).text; assert page.index('id="goals"') < page.index('id="next"')

def test_practice_sends_nothing(clean):
    on(); dials(5, T(10)); dials(5, T(11, 1)); a.check_goals(T(11, 2)); assert rows() == {"11:00": ("met", ""), "14:00": ("", "")}
    a.q("delete from calls where at>?", T(11)); a.check_goals(T(14)); assert rows()["14:00"] == ("missed", "practice"); clean.now[0] = T(14, 1)
    assert not a.donations_due() and "This was practice" in web.get("/live", **AUTH).json["goals"]; a.send_donations(); assert not clean.sent

def test_late_dials_do_not_count(clean):
    on(); dials(4, T(10)); dials(20, T(11)); a.check_goals(T(11, 1)); assert rows()["11:00"][0] == "missed"

def test_real_donation_goes_once(clean):
    on(real=True); a.check_goals(T(11)); a.check_goals(T(11, 1)); clean.now[0] = T(11, 1); assert a.donations_due(); a.send_donations(); a.send_donations()
    [(m, url, k)] = clean.sent; assert (m, url) == ("POST", "https://api.pledge.to/v1/donations") and k["headers"]["Authorization"] == "Bearer k"
    assert k["json"] == {"organization_id": "org-1", "amount": "5.00", "email": "m@example.com", "first_name": "Mitch", "last_name": "M", "metadata": "RingAt dial goal 2026-12-21 11:00"}
    assert rows()["11:00"] == ("missed", "sent") and "Donated to Red Cross" in web.get("/live", **AUTH).json["goals"]

@pytest.mark.parametrize("answer,pay", [(requests.ReadTimeout(), "unsure"), (requests.ConnectionError(), "unsure"), (Ans(500), "unsure"), (Ans(422, {"e": 1}), "failed"), (Ans(401), "failed")])
def test_never_sent_twice_by_itself(clean, answer, pay):
    on(real=True); a.check_goals(T(11)); clean.now[0] = T(11, 1); clean.ans[0] = answer; a.send_donations(); assert rows()["11:00"][1] == pay
    clean.now[0] = T(13); assert not a.donations_due(); a.send_donations(); assert len(clean.sent) == 1
    assert "A donation needs a look" in web.get("/live", **AUTH).json["goals"]; clean.ans[0] = Ans(201, {"id": "D"}); d = dict(day="2026-12-21", at="11:00")
    assert "Donation sent" in post("/goals/donation/send", **d) and "already taken care of" in post("/goals/donation/send", **d) and len(clean.sent) == 2

def test_unreachable_is_tried_again(clean):
    on(real=True); a.check_goals(T(11)); clean.now[0] = T(11, 1); clean.ans[0] = requests.ConnectTimeout(); a.send_donations(); assert rows()["11:00"][1] == "waiting" and not a.donations_due()
    clean.now[0] = T(11, 12); clean.ans[0] = Ans(201, {"id": "D"}); assert a.donations_due(); a.send_donations(); assert rows()["11:00"][1] == "sent"

def test_restart_while_sending(clean):
    on(real=True); a.check_goals(T(11)); a.q("update goal_days set pay='sending' where at='11:00'"); a.init_db(); assert rows()["11:00"][1] == "unsure"

def test_monthly_limit(clean):
    on(real=True, cap="6"); a.check_goals(T(11)); a.check_goals(T(14)); assert [p for _, p in rows().values()] == ["waiting", "capped"]

def test_daily_limit(clean):
    on(real=True, daycap="6", cap="100"); a.check_goals(T(11)); a.check_goals(T(14)); assert [p for _, p in rows().values()] == ["waiting", "daycap"]
    clean.now[0] = T(14, 1); assert "because of your daily limit" in web.get("/live", **AUTH).json["goals"]
    a.check_goals(T(0, 1, 22)); a.check_goals(T(11, 0, 22)); assert a.one("select pay from goal_days where day='2026-12-22' and at='11:00'")["pay"] == "waiting"      # a new day starts over
    x = post("/goals", **FORM | dict(daycap="50", cap="20")); assert "cannot be more than the monthly" in x; assert "daily limit must be" in post("/goals", **FORM | dict(daycap="0"))
    assert 'name="daycap" min="1" step="0.01" value="6.00"' in web.get("/", **AUTH).text

def test_server_was_down(clean):
    on(real=True); a.check_goals(T(11, 30)); assert rows()["11:00"] == ("excused", "")
    dials(10, T(12)); a.check_goals(T(15)); assert rows()["14:00"] == ("met", "")       # reached before the time, even if noticed late

def test_locked_until_the_last_goal(clean):
    on(real=True, daycap="50"); less = FORM | dict(at="11:00", dials="1", amount="1"); before = a.q("select * from goal_days")
    for t in (T(9), T(12), T(13, 59)):
        clean.now[0] = t
        assert "Not saved" in post("/goals", **less) and "Still on" in post("/goals/toggle") and "still on" in post("/goals/real") and "locked until your last goal today, at 2:00 PM" in post("/goals", **less)
        x = post("/settings", hour_start="9", hour_end="20", ring="25", wrap="4", again="30", tz="America/Los_Angeles"); assert "time zone cannot change yet" in x
    assert a.get_kv("goal_on") == a.get_kv("goal_real") == "1" and len(a.q("select * from goals")) == 2 and a.DEFAULT_TZ == "America/New_York"
    x = web.get("/goals/settings", **AUTH).text; assert "Locked now. Opens at 2:00 PM" in x and 'class="plain" disabled' in x and "Save my details" in x
    assert "<b>Locked until 2:00 PM.</b>" in web.get("/live", **AUTH).json["goals"]
    assert "details are saved" in post("/goals", first="New", last="Name", email="n@example.com") and a.get_kv("goal_first") == "New" and len(a.q("select * from goals")) == 2

def test_open_after_the_last_goal(clean):
    on(real=True); clean.now[0] = T(14)            # the very second it is due: decided first, then open
    assert "start tomorrow" in post("/goals", **FORM | dict(at=["11:00", "20:00"], dials=["1", "2"], amount=["1", "1"])) and rows()["14:00"] == ("missed", "waiting") and "20:00" not in rows()
    x = web.get("/goals/settings", **AUTH).text; assert "Open now, until midnight.</b>" in x and 'class="plain">' in x
    clean.now[0] = T(0, 0, 22); assert "Not saved" in post("/goals", **FORM); a.check_goals(); assert [r["dials"] for r in a.q("select dials from goal_days where day='2026-12-22'")] == [1, 2] and "Still on" in post("/goals/toggle")
    a.check_goals(T(20, 0, 22)); clean.now[0] = T(20, 1, 22); assert "are off" in post("/goals/toggle")

def test_locked_before_the_day_is_planned(clean):
    on(); a.check_goals(T(14)); clean.now[0] = T(0, 0, 22); assert a.goal_lock() == (True, T(14, 0, 22))

def test_days_without_goals_are_open(clean):
    on(); a.check_goals(T(14)); clean.now[0] = T(12, 0, 26); a.check_goals(); assert a.goal_lock() == (False, T(0, 0, 28)) and "until midnight on Sunday" in web.get("/live", **AUTH).json["goals"] and "Goals saved" in post("/goals", **FORM)
    assert "are off" in post("/goals/toggle")

def test_other_settings_still_save_while_locked(clean):
    on(); assert "Settings saved" in post("/settings", hour_start="9", hour_end="20", ring="25", wrap="4", again="30", tz="America/New_York")

def test_turned_on_midday_and_days_off(clean):
    clean.now[0] = T(12); on(); assert list(rows()) == ["14:00"]
    clean.now[0] = T(9, 0, 26); a.check_goals(); x = web.get("/live", **AUTH).json["goals"]; assert "No more goals today. Next: Monday" in x

def test_mistakes(clean):
    for bad, why in [(dict(dials=["5", "5"]), "needs more than"), (dict(amount=["0", "5"]), "from $1"), (dict(amount=["nan", "5"]), "from $1"), (dict(at=["11:00", "11:00"]), "two goals"), (dict(days=[]), "at least one day"), (dict(at=["", "11:00"]), "needs a time"), (dict(email="x"), "email"), (dict(at=[], dials=[], amount=[]), "at least one goal")]:
        x = post("/goals", **FORM | bad); assert "Not saved" in x and why in x, bad
    assert "Save at least one goal" in post("/goals/toggle"); post("/goals", **FORM); assert "Still in practice mode" in post("/goals/real") and "choose a charity" in post("/goals/real")

def test_charity_search(clean):
    clean.ans[0] = Ans(200, {"results": [{"id": "o1", "name": "Red <b>Cross", "city": "DC"}]}); x = web.get("/goals/charities?q=red", **AUTH).text; assert "Red &lt;b&gt;Cross" in x and 'value="o1"' in x
    clean.ans[0] = Ans(401); assert "did not accept the API key" in web.get("/goals/charities?q=red", **AUTH).text
