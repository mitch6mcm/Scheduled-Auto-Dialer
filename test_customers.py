"""Customers: accounts, wallets and cards, with a pretend Stripe and a pretend Twilio."""
import json, re, time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
import pytest, requests, twilio.rest
import test_app as T
from test_app import a, AUTH
from twilio.request_validator import RequestValidator
from fake_twilio import fake
import customers as c

class FakeStripe:
    def __init__(self): self.made, self.sessions, self.intents, self.keys, self.lose, self.answer, self.calls, self.n = [], {}, {}, {}, 0, "succeeded", [], 0
    def id(self, p): self.n += 1; return f"{p}_{self.n}"
    def request(self, method, url, auth=None, headers=None, data=None, params=None, **k):
        assert url.startswith("https://api.stripe.com/v1/") and auth[0].startswith("sk_"); path = url[25:]; d = data or params or {}; idem = headers.get("Idempotency-Key"); self.calls.append((method, path, d))
        if idem in self.keys and idem: out = self.keys[idem]
        else:
            out = self.do(method, path, d)
            if idem: self.keys[idem] = out
        if self.lose: self.lose -= 1; raise requests.ConnectionError("lost")
        code, body = out; return NS(ok=code < 400, status_code=code, json=lambda: body)
    def do(self, method, path, d):
        if path == "/customers": x = self.id("cus"); self.made.append(x); return 200, {"id": x}
        if path == "/checkout/sessions": x = self.id("cs"); self.sessions[x] = dict(id=x, url="https://checkout.stripe.com/" + x, status="open", payment_status="unpaid", client_reference_id=d["client_reference_id"], _d=d); return 200, self.sessions[x]
        if path.startswith("/checkout/sessions/"): return 200, self.sessions[path.split("/")[-1]]
        if path.startswith("/payment_methods/"): return 200, {"card": {"brand": "visa", "last4": "4242"}}
        if path == "/payment_intents" and method == "GET": return 200, {"data": list(self.intents.values())}
        if path == "/payment_intents":
            if self.answer == "declined": return 402, {"error": {"message": "Your card was declined."}}
            x = self.id("pi"); self.intents[x] = dict(id=x, status=self.answer, amount=d["amount"], metadata={"charge": d["metadata[charge]"]}); return 200, self.intents[x]
        if path.endswith("/cancel"): return 200, {}
        return 200, self.intents[path.split("/")[-1]]
    def pay(self, url):          # the customer types their card on Stripe's page
        s = self.sessions[url.split("/")[-1]]; d = s["_d"]; s["status"] = "complete"
        if d["mode"] == "setup": s["setup_intent"] = {"id": "seti", "payment_method": "pm_new"}
        else: s["payment_status"] = "paid"; s["payment_intent"] = {"id": "pi_" + s["id"], "amount_received": d["line_items[0][price_data][unit_amount]"], "payment_method": "pm_card"}
        return s["id"]

@pytest.fixture
def shop(monkeypatch):
    for t in "kv customers invites logins ledger usage charges checkouts".split(): c.q(f"delete from {t}")
    for t in "lists leads dnc schedules sessions calls kv numbers pools pool_numbers".split(): a.q(f"delete from {t}")
    for m in c.copies.values(): m.CUSTOMER.gone = True
    c.copies.clear(); c.tries.clear(); c.wrong.clear(); c.locks.clear()
    s = FakeStripe(); monkeypatch.setattr(c, "requests", NS(request=s.request, RequestException=requests.RequestException)); monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    subs, s.phones = {}, {}; main = fake()
    def client(sid, token):
        f = s.phones.setdefault(sid, fake([])); f.usage.records.daily.list.return_value = getattr(f, "bill", []); return f
    monkeypatch.setattr(twilio.rest, "Client", client)
    def make(friendly_name): x = NS(sid="AC" + f"{len(subs) + 1:032x}", auth_token=f"tok{len(subs) + 1}", friendly_name=friendly_name, status="active"); subs[x.sid] = x; return x
    acc = main.api.v2010.accounts; acc.create.side_effect = make; acc.list.side_effect = lambda friendly_name, limit: [x for x in subs.values() if x.friendly_name == friendly_name]
    acc.side_effect = lambda sid: NS(update=lambda status: setattr(subs[sid], "status", status)); monkeypatch.setattr(a, "client", main); s.subs, s.main = subs, main; return s
own = lambda action, **k: a.app.test_client().post("/customers/" + action, data=k, follow_redirects=True, **AUTH).text
box = lambda: a.app.test_client().get("/customers", **AUTH).text
H = {"Origin": "https://d.example.com"}
def ready(price="50", markup="20"): own("price", price=price, markup=markup); assert "can add" in own("open")
def invite(email="ann@x.com", name="Ann"): own("invite", email=email, name=name); return re.search(r'value="https://d.example.com(/join/[\w-]+)"', box())[1]
class Browser:
    """One person's browser. Their cookie is only sent over https, like in real life."""
    def __init__(self): self.w = a.app.test_client()
    def get(self, p): return self.w.get(p, base_url="https://d.example.com")
    def post(self, p, follow=True, **k): return self.w.post(p, data=k, headers=H, base_url="https://d.example.com", follow_redirects=follow)
def join(shop, email="ann@x.com", name="Ann", pay=True):
    b = Browser(); r = b.post(invite(email, name), password="correct horse", agree="1"); assert "Add card and pay $75.00" in r.text
    b.id = c.one("select id from customers where email=?", email)["id"]
    if pay: cs = shop.pay(b.get("/wallet/add").headers["Location"]); assert b.get("/wallet/done?cs=" + cs).headers["Location"] == "/start"; b.m = c.copies[b.id]; b.phone = shop.phones[b.m.SID]
    return b
def bill(b, cost, day=None): b.phone.usage.records.daily.list.return_value = [NS(start_date=(day or datetime.now(timezone.utc).date()), price=str(cost))]; c.bill_usage(b.id)
def add(cid, dollars): c.q("insert into ledger(customer,live,at,kind,micro,note,ref) values(?,0,?,'you',?,'',?)", cid, time.time(), int(dollars * 1e6), f"t{time.time_ns()}")

def test_off_until_you_turn_it_on(shop, monkeypatch):
    w = a.app.test_client(); assert w.get("/login").status_code == 404 and w.get("/").status_code == 401 and w.get("/customers").status_code == 401 and w.post("/customers/open", headers=H).status_code == 401
    assert c.price() == c.markup() == 0 and "Not saved" in own("price", price="50", markup="999")
    monkeypatch.setenv("STRIPE_SECRET_KEY", ""); assert "add STRIPE_SECRET_KEY" in own("open") and not c.is_open(); assert "add STRIPE_SECRET_KEY" in box(); monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x"); assert "test mode" in box()
    ready(); assert "Sign in" in w.get("/login").text and 'id="custbox"' in w.get("/", **AUTH).text

def test_from_invitation_to_their_own_ringat(shop):
    ready(); T.upload(); path = invite(); b = Browser(); assert "$50.00 a month" in b.get(path).text
    assert "at least 10" in b.post(path, password="short", agree="1").text and "Tick the box" in b.post(path, password="correct horse").text and b.w.post(path, data=dict(password="correct horse", agree="1")).status_code == 403
    assert "$75.00" in b.post(path, password="correct horse", agree="1").text and "does not work any more" in b.get(path).text and not shop.subs             # nothing is made before they pay
    assert "Add your card" in b.get("/").text and "Add your card" in b.get("/leads").text                      # nothing of yours, and no RingAt yet
    url = b.get("/wallet/add").headers["Location"]; d = shop.calls[-1][2]; assert url.startswith("https://checkout.stripe.com/") and d["line_items[0][price_data][unit_amount]"] == 7500 and d["payment_intent_data[setup_future_usage]"] == "off_session"
    assert "Nothing was charged" in b.get("/wallet/done?cs=" + url.split("/")[-1]).text and not shop.subs                                    # came back without paying
    cs = shop.pay(url); b.get("/wallet/done?cs=" + cs); b.get("/wallet/done?cs=" + cs); c.tick(); cid = c.one("select id from customers")["id"]
    assert len(shop.subs) == 1 and c.balance(cid) == 25_000_000 and c.person(cid)["status"] == "on" and "Visa ending in 4242" == c.person(cid)["cardname_test"]      # paid 75, first month 50, once
    home = b.get("/").text; assert 'id="newgo"' not in home and "Buy a phone number" in home and 'action="/logout"' in home and "custbox" not in home and "Upload a lead list" in home       # an empty RingAt of their own
    m = c.copies[cid]; assert m is not a and m.DATA_DIR != a.DATA_DIR and not m.q("select 1 from leads") and a.q("select 1 from leads") and m.client is not a.client and m.PASSWORD != a.PASSWORD
    assert Browser().get("/static/page.js").status_code == b.get("/static/logo.svg").status_code == 200                     # the page works without your password
    assert "$25.00" in b.get("/payments/status").text and b.get("/customers").status_code == 404 and "not available here yet" in b.get("/numbers/registrations").text
    assert "Your customers" in box() and "$25.00" in box() and "L (2 leads)" in a.app.test_client().get("/", **AUTH).text

def test_settings_that_must_not_leak(shop, monkeypatch):
    for k in ("TWILIO_API_KEY", "TWILIO_API_SECRET", "MY_PHONE", "TWILIO_NUMBER"): monkeypatch.setenv(k, "secret")
    ready(); b = join(shop); assert not {"TWILIO_API_KEY", "TWILIO_API_SECRET", "MY_PHONE", "TWILIO_NUMBER", "STRIPE_SECRET_KEY"} & set(b.m.CUSTOMER.env) and b.m.FROM is None and b.m.TOKEN == "tok1"
    assert b.m.google_callback() == "https://d.example.com/google/callback" and b.m.settings()["ring"] == a.settings()["ring"]; b.m.load_settings(); b.m.set_kv("set_ring", "40"); b.m.load_settings(); assert b.m.RING_SECONDS == 40 != a.RING_SECONDS

def test_two_customers_and_you_dial_apart(shop, monkeypatch):
    ready(); x, y = join(shop), join(shop, "bo@x.com", "Bo")
    assert "Have at least" not in (r := x.post("/numbers/buy", phone="+13055550160").text) and "You bought" in r and x.m.FROM == "+13055550160" and y.m.FROM is None and a.FROM == "+12125550100" and x.phone.bought == ["+13055550160"] and not shop.main.bought
    assert x.m.client.owned["+13055550160"].voice_url == f"https://d.example.com/c/{c.person(x.id)['key']}/twiml/inbound"
    monkeypatch.setattr(x.m, "hours_ok", lambda s, now=None: True); x.phone.calls.create.side_effect = None; x.phone.calls.create.return_value = NS(sid="ME1"); x.phone.lookups.v2.phone_numbers.side_effect = lambda p: NS(fetch=lambda fields: NS(valid=True, line_type_intelligence={"type": "landline"}))
    import io; x.w.post("/lists", data=dict(name="Mine", scrubbed="1", file=(io.BytesIO(b"phone,name,state\n2125550111,Zed,NY\n"), "l.csv")), headers=H, base_url="https://d.example.com"); assert x.m.one("select name from leads")["name"] == "Zed" and not y.m.q("select 1 from leads")
    assert x.m.start_session(1) == ""; s = x.m.live_session(); key = c.person(x.id)["key"]
    def tw(path, token="tok1", **f): u = f"https://d.example.com/c/{key}{path}"; return a.app.test_client().post(f"/c/{key}{path}", data=f, headers={"X-Twilio-Signature": RequestValidator(token).compute_signature(u, f)})
    r = tw(f"/twiml/begin?s={s['id']}", CallSid="ME1"); assert r.status_code == 200 and f"/c/{key}/twiml/next?s=" in r.text
    r = tw(f"/twiml/next?s={s['id']}", CallSid="ME1").text; assert "+12125550111" in r and 'callerId="+13055550160"' in r and f'action="/c/{key}/twiml/after' in r and f"https://d.example.com/c/{key}/hook/lead" in r and "/c/%s/c/" % key not in r
    assert tw(f"/twiml/next?s={s['id']}", token="tok2", CallSid="ME1").status_code == 403 and a.app.test_client().post("/c/nope/twiml/next").status_code == 404 and a.app.test_client().get(f"/c/{key}/", **AUTH).status_code == 404
    assert not a.live_session() and not y.m.live_session() and "Zed" in x.get("/headset/state?ready=1").text and "Zed" not in y.get("/headset/state").text and a.headset_seen == y.m.headset_seen == 0
    c.q("update customers set auto=0"); bill(x, 40); r = tw(f"/twiml/next?s={s['id']}", CallSid="ME1").text; assert "Dialing has stopped" in r and not x.m.live_session() and "wallet is too low" in x.m.start_session(1)           # out of money mid-session

def test_usage_is_taken_once_with_your_markup(shop):
    ready(); b = join(shop); bill(b, 2); bill(b, 2); assert c.balance(b.id) == 22_600_000; bill(b, 3.3333); assert c.balance(b.id) == 25_000_000 - 3_999_960         # Twilio's total grew
    own("price", price="50", markup="50"); bill(b, 4); assert c.balance(b.id) == 20_200_000                                                       # today keeps the markup it started with
    bill(b, 1, datetime.now(timezone.utc).date() - timedelta(days=1)); assert c.balance(b.id) == 18_700_000
    assert "$4.80" in b.get("/payments/status").text or "$6.30" in b.get("/payments/status").text; b.phone.usage.records.daily.list.side_effect = OSError; c.tries.clear(); c.tick(); assert c.balance(b.id) == 18_700_000

def test_card_is_charged_by_itself_and_never_twice(shop):
    ready(); b = join(shop); bill(b, 14); assert c.balance(b.id) == 8_200_000; c.tick(); assert c.balance(b.id) == 33_200_000 and len(shop.intents) == 1; c.tick(); assert len(shop.intents) == 1
    bill(b, 34); shop.lose = 1; c.tick(); have = c.balance(b.id); assert len(shop.intents) == 2 and have < 10_000_000; c.tick(); c.tick()                # charged, but Stripe's answer got lost
    assert len(shop.intents) == 2 and c.balance(b.id) == have + 25_000_000 and c.one("select count(*) n from charges where status='sending'")["n"] == 0
    bill(b, 60); shop.lose = 1; c.tick(); n = len(shop.intents); c.q("update charges set at=at-90000 where status='sending'"); k = c.one("select * from charges where status='sending'"); shop.intents[list(shop.intents)[-1]]["metadata"]["charge"] = f"ringat-charge-{k['id']}-{int(k['at'])}"
    have = c.balance(b.id); c.tick(); assert len(shop.intents) == n and c.balance(b.id) > have                                                   # a day later: looked up, not sent again

def test_declined_card(shop):
    ready(); b = join(shop); shop.answer = "declined"; bill(b, 20); c.tick(); c.tick(); assert c.one("select count(*) n from charges")["n"] == 1 and "declined" in b.get("/payments/status").text and "declined" in box()       # not again and again
    assert c.stopped(b.id) == "" and c.balance(b.id) == 1_000_000; bill(b, 21); assert "too low" in c.stopped(b.id); shop.answer = "succeeded"
    cs = shop.pay(b.get("/wallet/card").headers["Location"]); assert "Card saved" in b.get("/wallet/done?cs=" + cs).text and c.person(b.id)["card_test"] == "pm_new"; c.tick(); assert not c.stopped(b.id) and shop.calls and c.balance(b.id) > 9_000_000
    shop.answer = "requires_action"; bill(b, 60); c.tick(); assert "bank wants you" in c.person(b.id)["card_error"]

def test_no_more_than_a_few_charges_a_day(shop):
    ready(); b = join(shop); c.q("update customers set top=1000, low=500")
    for i in range(1, 9): add(b.id, -c.balance(b.id) / 1e6 + 1); c.tick()
    assert len(shop.intents) == c.MAX_AUTO and "4 times in 24 hours" in c.person(b.id)["card_error"]

def test_monthly_price(shop):
    ready(); b = join(shop); due = c.person(b.id)["fee_at"]; assert 27 * 86400 < due - time.time() < 32 * 86400; c.tick(due - 10); assert not shop.intents
    c.tick(due + 5); assert [x["amount"] for x in shop.intents.values()] == [3500] and c.balance(b.id) == 10_000_000; c.tick(due + 60); assert len(shop.intents) == 1 and c.person(b.id)["fee_at"] > due + 27 * 86400       # 25 + 35 - 50
    shop.answer = "declined"; due = c.person(b.id)["fee_at"]; c.tick(due + 5); assert "not paid" in c.stopped(b.id) and c.balance(b.id) == 10_000_000; add(b.id, 100); c.tick(due + 65); assert not c.stopped(b.id) and c.balance(b.id) == 60_000_000
    assert "ends on the date" in b.post("/wallet/plan").text; due = c.person(b.id)["fee_at"]; c.tick(due + 5); assert "plan has ended" in c.stopped(b.id) and c.balance(b.id) == 60_000_000 and "Start again" in b.get("/payments/status").text
    assert "on again" in b.post("/wallet/plan").text and c.balance(b.id) == 10_000_000 and not c.stopped(b.id)
    assert c.next_month(datetime(2027, 1, 31, tzinfo=timezone.utc).timestamp(), 31) == datetime(2027, 2, 28, tzinfo=timezone.utc).timestamp() and c.next_month(datetime(2027, 2, 28, tzinfo=timezone.utc).timestamp(), 31) == datetime(2027, 3, 31, tzinfo=timezone.utc).timestamp()

def test_wallet_settings_and_amounts(shop):
    ready(); b = join(shop); assert "Saved" in b.post("/wallet/auto", low="5", top="40").text and tuple(c.person(b.id))[14:17] == (0, 500, 4000) or c.person(b.id)["top"] == 4000
    bill(b, 20); c.tick(); assert not shop.intents and "Not saved" in b.post("/wallet/auto", low="5", top="9999", auto="1").text                    # automatic charges are off
    n = len(shop.sessions); assert b.get("/wallet/add?amount=5").status_code == 400 and b.get("/wallet/add?amount=-50").status_code == 400 and len(shop.sessions) == n
    shop.pay(b.get("/wallet/add?amount=50").headers["Location"]); c.tick(); assert c.balance(b.id) == 51_000_000                                       # paid, then closed the tab: still counted

def test_one_can_not_use_the_others_payment(shop):
    ready(); x, y = join(shop), join(shop, "bo@x.com", "Bo"); cs = shop.pay(x.get("/wallet/add?amount=50").headers["Location"]); had = c.balance(y.id)
    assert "Nothing was charged" in y.get("/wallet/done?cs=" + cs).text and c.balance(y.id) == had and "Money added" in x.get("/wallet/done?cs=" + cs).text and c.balance(x.id) == 75_000_000

def test_test_money_is_not_real_money(shop, monkeypatch):
    ready(); b = join(shop); monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_x"); assert c.balance(b.id) == 0 and c.stopped(b.id) and "No card yet" in b.get("/payments/status").text and "test mode" not in box()

def test_donations_come_from_the_wallet(shop, monkeypatch):
    ready(); b = join(shop); m = b.m; sent = []; monkeypatch.setattr(m, "pledge", lambda *x, **k: sent.append(k) or {"id": "d1"})
    def miss(at, cents): m.q("insert into goal_days(day,at,dials,cents,result,made,pay) values('2026-12-28',?,30,?,'missed',1,'waiting')", at, cents); m.donate(m.one("select * from goal_days where at=?", at)); return m.one("select pay from goal_days where at=?", at)["pay"]
    assert miss("10:00", 500) == "sent" and c.balance(b.id) == 20_000_000; assert miss("11:00", 5000) != "sent" and len(sent) == 1 and c.balance(b.id) == 20_000_000
    def no(*x, **k): raise m.PledgeError("no", "failed")
    monkeypatch.setattr(m, "pledge", no); assert miss("12:00", 500) == "failed" and c.balance(b.id) == 20_000_000
    def maybe(*x, **k): raise m.PledgeError("?", "unsure")
    monkeypatch.setattr(m, "pledge", maybe); assert miss("13:00", 500) == "unsure" and c.balance(b.id) == 15_000_000

def test_buying_numbers(shop):
    ready(); b = join(shop); assert "about $1.38 a month" in b.get("/numbers/search?area=305").text; b.post("/numbers/buy", phone="+13055550160"); b.post("/numbers/buy", phone="+13055550161")
    assert "Make another one your main" in b.post("/numbers/release", phone="+13055550160").text and "main number now" in b.post("/numbers/main", phone="+13055550161").text and "released" in b.post("/numbers/release", phone="+13055550160").text
    assert "released" in b.post("/numbers/release", phone="+13055550161").text and b.m.FROM is None and b.m.problems() == ["buy a phone number"]
    add(b.id, -21); assert "at least $5" in b.post("/numbers/buy", phone="+13055550162").text and b.phone.bought == ["+13055550160", "+13055550161"]

def test_signing_in(shop):
    ready(); b = join(shop); n = Browser(); assert n.get("/login").status_code == 200 and "do not match" in n.post("/login", email="ann@x.com", password="wrong").text and "do not match" in n.post("/login", email="who@x.com", password="wrong").text
    assert 'action="/logout"' in n.post("/login", email=" ANN@x.com", password="correct horse").text; assert "Sign in" in n.post("/logout").text and n.get("/").status_code == 401
    for i in range(8): n.post("/login", email="ann@x.com", password="wrong")
    assert n.post("/login", email="ann@x.com", password="correct horse").status_code == 429; own("password", id=b.id); path = re.search(r'value="https://d.example.com(/join/[\w-]+)"', box())[1]
    assert 'action="/logout"' in n.post(path, password="a new password").text and "Sign in" in b.get("/").text; c.wrong.clear()                    # old sign-ins end
    assert "do not match" in Browser().post("/login", email="ann@x.com", password="correct horse").text
    x = n.w.get("/", headers=H | {"Authorization": "Basic " + __import__("base64").b64encode(b"me:longpassword").decode()}, base_url="https://d.example.com").text; assert "custbox" in x                  # your password wins: your own RingAt
    n.w.set_cookie(c.COOKIE, "forged", domain="d.example.com"); assert "Sign in" in n.get("/").text

def test_pause_and_close(shop):
    ready(); b = join(shop); sid = b.m.SID; assert "is paused" in own("pause", id=b.id) and shop.subs[sid].status == "suspended" and "account is paused" in b.get("/").text and c.stopped(b.id); due = c.person(b.id)["fee_at"]; c.tick(due + 5); assert not shop.intents
    assert "on again" in own("pause", id=b.id) and shop.subs[sid].status == "active" and "wallet" in b.get("/payments/status").text.lower(); assert "now has $35.00" in own("adjust", id=b.id, amount="10") and "Not saved" in own("adjust", id=b.id, amount="x")
    assert "closed" in own("close", id=b.id) and shop.subs[sid].status == "closed" and b.id not in c.copies and "Sign in" in b.get("/").text and "No customers yet" in box() and b.m.CUSTOMER.gone
    assert "/join/" in invite()                                                                                                       # the same email can come back

def test_setup_that_fails_is_tried_again(shop):
    ready(); acc = shop.main.api.v2010.accounts; make = acc.create.side_effect; acc.create.side_effect = OSError("down"); b = join(shop, pay=False); cs = shop.pay(b.get("/wallet/add").headers["Location"])
    b.get("/wallet/done?cs=" + cs); assert "Setting up your account" in b.get("/").text and "keeps trying" in box() and c.balance(b.id) == 75_000_000; acc.create.side_effect = make; c.tick()
    assert c.person(b.id)["status"] == "on" and c.balance(b.id) == 25_000_000 and "keeps trying" not in box() and 'action="/logout"' in b.get("/").text

def test_customers_come_back_after_a_restart(shop):
    ready(); b = join(shop); b.m.set_kv("main_number", "+13055550160"); b.m.CUSTOMER.gone = True; c.copies.clear(); c.run_copy(c.person(b.id)); assert c.copies[b.id].FROM == "+13055550160" and 'action="/logout"' in b.get("/").text

def test_closing_to_new_people(shop):
    ready(); path = invite(); assert "cannot join" in own("open") and Browser().get(path).status_code == 404 and "Turn this on first" in own("invite", email="z@x.com", name="Z")
    own("open"); own("uninvite", email="ann@x.com"); assert Browser().get(path).status_code == 404

def test_one_card_covers_everything_at_cost(shop, monkeypatch):
    own("open"); b = Browser(); path = invite(); x = b.get(path).text; assert "a month" not in x and "phone numbers, calls and the donations" in x
    assert "Add card and pay $25.00" in (y := b.post(path, password="correct horse", agree="1").text) and "First month" not in y; b.id = c.one("select id from customers")["id"]; cs = shop.pay(b.get("/wallet/add").headers["Location"]); b.get("/wallet/done?cs=" + cs); b.m = c.copies[b.id]; b.phone = shop.phones[b.m.SID]
    b.post("/numbers/buy", phone="+13055550160"); bill(b, 1.15); assert c.balance(b.id) == 23_850_000                          # a number: what Twilio charges, no more
    monkeypatch.setattr(b.m, "pledge", lambda *x, **k: {"id": "d"}); b.m.q("insert into goal_days(day,at,dials,cents,result,made,pay) values('2026-12-28','10:00',30,500,'missed',1,'waiting')"); b.m.donate(b.m.one("select * from goal_days")); assert c.balance(b.id) == 18_850_000      # a donation
    due = c.person(b.id)["fee_at"]; c.tick(due + 5); assert not c.stopped(b.id) and c.balance(b.id) == 18_850_000 and c.person(b.id)["fee_at"] > due and not c.q("select 1 from ledger where kind='plan'")
    seen = "".join(re.sub(r"<script.*?</script>", "", b.get(p).text, flags=re.S) for p in ("/", "/numbers", "/numbers/search?area=305", "/payments/status", "/goals/settings", "/numbers/registrations")); assert "Pledge" not in seen and "Twilio" not in re.sub(r"twilio\.min\.js", "", seen) and "End my plan" not in seen
