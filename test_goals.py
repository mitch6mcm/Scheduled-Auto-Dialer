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

def add(at, dials, amount, old=""): return web.post("/goals/add", data=dict(at=at, dials=dials, amount=amount, old=old), **AUTH).json
def drop(at): return web.post("/goals/remove", data=dict(at=at), **AUTH).json
def save(at=(), dials=(), amount=(), **k):      # these goals and no others, then the rest of the settings
    have, said = [g["at"] for g in a.q("select at from goals")], []
    said += [drop(h)["text"] for h in have if h not in at]
    for x in sorted(zip(at, dials, amount)): said.append(add(*x, old=x[0] if x[0] in have else "")["text"])
    return " ".join(said) + post("/goals", **k)
def box(): return web.get("/live", **AUTH).json["goals"]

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

def on(**k):
    assert "Saved." in save(**FORM | k); post("/goals/charity", id="org-1", name="Red Cross"); assert "Dial goals are on" in post("/goals/toggle")

def test_box_and_checks(clean):
    on(); dials(4, T(8)); dials(9, T(8), "failed"); x = box()
    assert "<b>4</b> dials today" in x and "1 more dial by 11:00 AM to keep your $5" in x and "6 more needed" in x and "$7.50 charged if you miss it" in x and "ractice" not in x and "Next:" not in x
    dials(1, T(8, 30)); x = box(); assert "✓" in x and "$5 kept" in x and "5 more dials by 2:00 PM to keep your $7.50" in x
    page = web.get("/", **AUTH).text; assert page.index('id="goals"') < page.index('id="state"' if 'id="state"' in page else 'id="next"')

def test_shown_while_off(clean):
    assert "No goals yet" in box() and "Off: nothing is charged" in box()
    d = add("11:00", "5", "5"); assert d["ok"] and "nothing will be charged" in d["text"]; add("14:00", "10", "7.50"); x = box(); assert "5 more needed" in x and "10 more needed" in x and "$7.50 charged if you miss it" in x
    dials(1, T(8, 30)); x = box(); assert "4 more needed" in x and "9 more needed" in x and "4 more dials by 11:00 AM" in x
    clean.now[0] = T(12); a.check_goals(); a.send_donations(); x = box(); assert "Missed by 4" in x and "$5 not charged, Dial goals is off" in x and not clean.sent and not a.q("select * from goal_days")
    assert drop("11:00")["ok"] and "11:00 AM" not in box() and "2:00 PM" in box()

def test_add_and_remove_one_goal(clean):
    add("11:00", "50", "5"); add("14:00", "100", "5")
    for bad, why in [(("11:00", "60", "5"), "already have"), (("12:00", "50", "5"), "12:00 PM needs more dials than 11:00 AM"), (("12:00", "100", "5"), "2:00 PM needs more"), (("", "5", "5"), "needs a time"), (("12:00", "0", "5"), "how many dials"), (("12:00", "60", "501"), "from $1")]:
        d = add(*bad); assert not d["ok"] and why in d["text"], bad
    assert add("12:00", "60", "6", old="11:00")["ok"] and [tuple(g) for g in a.q("select * from goals order by at")] == [("12:00", 60, 600), ("14:00", 100, 500)]
    save(at=["12:00", "14:00"], dials=["60", "100"], amount=["6", "5"], days=list("01234"), first="M", last="M", email="m@example.com"); post("/goals/charity", id="o", name="C"); post("/goals/toggle"); assert "locked" in add("15:00", "200", "5")["text"] and "locked" in drop("12:00")["text"] and "14:00" in rows()
    clean.now[0] = T(14, 1); assert "starts tomorrow" in add("15:00", "200", "5")["text"]; x = box(); assert "Next: Tuesday" in x and "3:00 PM" in x and "15:00" not in rows()
    drop("12:00"); drop("14:00"); assert "before you remove your last goal" in drop("15:00")["text"]

def test_met_goals_cost_nothing_and_there_is_no_practice(clean):
    on(); dials(5, T(10)); dials(5, T(11, 1)); a.check_goals(T(11, 2)); assert rows() == {"11:00": ("met", ""), "14:00": ("", "")}; a.check_goals(T(14)); assert rows()["14:00"] == ("met", "") and not a.donations_due()
    x = web.get("/", **AUTH).text + web.get("/payments/status", **AUTH).text; assert "ractice" not in x and "Real donations" not in x and web.post("/goals/real", **AUTH).status_code in (404, 405)

def test_goals_left_on_in_practice_are_turned_off_once(clean):
    on(); a.q("delete from kv where k='goal_always'"); a.init_db(); assert a.get_kv("goal_on") == "0"; a.check_goals(T(11)); assert not a.donations_due()          # updating the app never starts charging anyone
    post("/goals/toggle"); a.init_db(); assert a.get_kv("goal_on") == "1"
    a.q("delete from kv where k='goal_always'"); a.set_kv("goal_real", "1"); a.init_db(); assert a.get_kv("goal_on") == "1"                                       # already real: stays on

def test_late_dials_do_not_count(clean):
    on(); dials(4, T(10)); dials(20, T(11)); a.check_goals(T(11, 1)); assert rows()["11:00"][0] == "missed"

def test_real_donation_goes_once(clean):
    on(); a.check_goals(T(11)); a.check_goals(T(11, 1)); clean.now[0] = T(11, 1); assert a.donations_due(); a.send_donations(); a.send_donations()
    [(m, url, k)] = clean.sent; assert (m, url) == ("POST", "https://api.pledge.to/v1/donations") and k["headers"]["Authorization"] == "Bearer k"
    assert k["json"] == {"organization_id": "org-1", "amount": "5.00", "email": "m@example.com", "first_name": "Mitch", "last_name": "M", "metadata": "RingAt dial goal 2026-12-21 11:00"}
    assert rows()["11:00"] == ("missed", "sent") and "donated to Red Cross" in web.get("/live", **AUTH).json["goals"]

@pytest.mark.parametrize("answer,pay", [(requests.ReadTimeout(), "unsure"), (requests.ConnectionError(), "unsure"), (Ans(500), "unsure"), (Ans(422, {"e": 1}), "failed"), (Ans(401), "failed")])
def test_never_sent_twice_by_itself(clean, answer, pay):
    on(); a.check_goals(T(11)); clean.now[0] = T(11, 1); clean.ans[0] = answer; a.send_donations(); assert rows()["11:00"][1] == pay
    clean.now[0] = T(13); assert not a.donations_due(); a.send_donations(); assert len(clean.sent) == 1
    assert "A donation needs a look" in web.get("/live", **AUTH).json["goals"]; clean.ans[0] = Ans(201, {"id": "D"}); d = dict(day="2026-12-21", at="11:00")
    assert "Donation sent" in post("/goals/donation/send", **d) and "already taken care of" in post("/goals/donation/send", **d) and len(clean.sent) == 2

def test_unreachable_is_tried_again(clean):
    on(); a.check_goals(T(11)); clean.now[0] = T(11, 1); clean.ans[0] = requests.ConnectTimeout(); a.send_donations(); assert rows()["11:00"][1] == "waiting" and not a.donations_due()
    clean.now[0] = T(11, 12); clean.ans[0] = Ans(201, {"id": "D"}); assert a.donations_due(); a.send_donations(); assert rows()["11:00"][1] == "sent"

def test_restart_while_sending(clean):
    on(); a.check_goals(T(11)); a.q("update goal_days set pay='sending' where at='11:00'"); a.init_db(); assert rows()["11:00"][1] == "unsure"

def test_monthly_limit(clean):
    on(cap="6"); a.check_goals(T(11)); a.check_goals(T(14)); assert [p for _, p in rows().values()] == ["waiting", "capped"]

def test_daily_limit(clean):
    on(daycap="6", cap="100"); a.check_goals(T(11)); a.check_goals(T(14)); assert [p for _, p in rows().values()] == ["waiting", "daycap"]
    clean.now[0] = T(14, 1); assert "over your daily limit" in web.get("/live", **AUTH).json["goals"]
    a.check_goals(T(0, 1, 22)); a.check_goals(T(11, 0, 22)); assert a.one("select pay from goal_days where day='2026-12-22' and at='11:00'")["pay"] == "waiting"      # a new day starts over
    x = save(**FORM | dict(daycap="50", cap="20")); assert "cannot be more than the monthly" in x; assert "daily limit must be" in save(**FORM | dict(daycap="0"))
    assert 'name="daycap" min="1" step="0.01" value="6.00"' in web.get("/", **AUTH).text

def test_server_was_down(clean):
    on(); a.check_goals(T(11, 30)); assert rows()["11:00"] == ("excused", "")
    dials(10, T(12)); a.check_goals(T(15)); assert rows()["14:00"] == ("met", "")       # reached before the time, even if noticed late

def test_locked_until_the_last_goal(clean):
    on(daycap="50"); less = FORM | dict(at=["11:00"], dials=["1"], amount=["1"]); before = a.q("select * from goal_days")
    for t in (T(9), T(12), T(13, 59)):
        clean.now[0] = t
        assert "Not saved" in save(**less) and "Still on" in post("/goals/toggle") and "locked until your last goal today, at 2:00 PM" in save(**less)
        x = post("/settings", hour_start="9", hour_end="20", ring="25", wrap="4", again="30", tz="America/Los_Angeles"); assert "time zone cannot change yet" in x
    assert a.get_kv("goal_on") == "1" and len(a.q("select * from goals")) == 2 and a.DEFAULT_TZ == "America/New_York"
    x = web.get("/goals/settings", **AUTH).text; assert "Locked now. Opens at 2:00 PM" in x and 'class="plain" disabled' in x and "Save my details" in x
    assert "<b>Locked until 2:00 PM.</b>" in web.get("/live", **AUTH).json["goals"]
    assert "details are saved" in post("/goals", first="New", last="Name", email="n@example.com") and a.get_kv("goal_first") == "New" and len(a.q("select * from goals")) == 2

def test_open_after_the_last_goal(clean):
    on(); clean.now[0] = T(14)            # the very second it is due: decided first, then open
    assert "starts tomorrow" in save(**FORM | dict(at=["11:00", "20:00"], dials=["1", "2"], amount=["1", "1"])) and rows()["14:00"] == ("missed", "waiting") and "20:00" not in rows()
    x = web.get("/goals/settings", **AUTH).text; assert "Open now, until midnight.</b>" in x and 'class="plain">' in x
    clean.now[0] = T(0, 0, 22); assert "Not saved" in save(**FORM); a.check_goals(); assert [r["dials"] for r in a.q("select dials from goal_days where day='2026-12-22'")] == [1, 2] and "Still on" in post("/goals/toggle")
    a.check_goals(T(20, 0, 22)); clean.now[0] = T(20, 1, 22); assert "are off" in post("/goals/toggle")

def test_locked_before_the_day_is_planned(clean):
    on(); a.check_goals(T(14)); clean.now[0] = T(0, 0, 22); assert a.goal_lock() == (True, T(14, 0, 22))

def test_days_without_goals_are_open(clean):
    on(); a.check_goals(T(14)); clean.now[0] = T(12, 0, 26); a.check_goals(); assert a.goal_lock() == (False, T(0, 0, 28)) and "until midnight on Sunday" in web.get("/live", **AUTH).json["goals"] and "Saved." in save(**FORM)
    assert "are off" in post("/goals/toggle")

def test_other_settings_still_save_while_locked(clean):
    on(); assert "Settings saved" in post("/settings", hour_start="9", hour_end="20", ring="25", wrap="4", again="30", tz="America/New_York")

def test_turned_on_midday_and_days_off(clean):
    clean.now[0] = T(12); on(); assert list(rows()) == ["14:00"]
    clean.now[0] = T(9, 0, 26); a.check_goals(); x = web.get("/live", **AUTH).json["goals"]; assert "No more goals today." in x and "Next: Monday" in x

def test_mistakes(clean):
    for bad, why in [(dict(days=[]), "at least one day"), (dict(email="x"), "email"), (dict(cap="0"), "monthly limit must")]:
        x = save(**FORM | bad); assert "Not saved" in x and why in x, bad
    for g in ("11:00", "14:00"): drop(g)
    assert "Add at least one goal" in post("/goals/toggle"); save(**FORM); assert "Not turned on yet. First: choose a charity." in post("/goals/toggle") and a.get_kv("goal_on") != "1"; a.set_kv("goal_first", ""); assert "enter your name and email" in post("/goals/toggle") and "Before you can turn this on" in web.get("/goals/settings", **AUTH).text
    post("/goals/charity", id="o", name="C"); save(**FORM); assert "costs you money" in post("/goals/toggle"); clean.now[0] = T(15); assert "Donations need your name" in post("/goals", days=["0"], first="", last="", email="")

def test_charity_search(clean):
    clean.ans[0] = Ans(200, {"results": [{"id": "o1", "name": "Red <b>Cross", "city": "DC"}]}); x = web.get("/goals/charities?q=red", **AUTH).text; assert "Red &lt;b&gt;Cross" in x and 'value="o1"' in x
    clean.ans[0] = Ans(401); assert "did not accept the API key" in web.get("/goals/charities?q=red", **AUTH).text

def test_countdown_to_when_it_can_change(clean):
    get = lambda: web.get("/goals/settings", **AUTH).text; assert "press Add to start the countdown" in get() and 'class="mini"' not in get()
    mark = lambda t: f'data-start="{t}" data-now="{clean.now[0]}"'; save(**FORM)
    for x in (get(), box()): assert "If this was turned on and locked, you could make changes in" in x and mark(T(14)) in x       # shown while off too
    clean.now[0] = T(15); assert "you could make changes now, and it would lock in" in get() and mark(T(0, 0, 22)) in get(); assert a.goal_lock() == (False, 0); clean.now[0] = T(9); post("/goals/charity", id="o", name="C"); post("/goals/toggle")
    for x in (get(), box()): assert "You can make changes in" in x and mark(T(14)) in x
    clean.now[0] = T(14, 1); a.check_goals()
    for x in (get(), box()): assert "Locks again in" in x and mark(T(0, 0, 22)) in x and "You can make changes in" not in x

def test_popular_charities(clean, monkeypatch):
    for key in ("k", ""):          # the list shows before Pledge is connected too
        monkeypatch.setattr(a, "PLEDGE_KEY", key); x = web.get("/goals/settings", **AUTH).text
        assert x.count('data-char="') == sum(map(len, a.POPULAR.values())) and 'data-char="Feeding America"' in x and 'id="charq"' in x
    assert "Pledge is not connected" in web.get("/goals/charities?q=Feeding America", **AUTH).text and not clean.sent
