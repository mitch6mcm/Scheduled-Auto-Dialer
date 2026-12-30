"""Other people using RingAt. They put one card into RingAt, and it covers their numbers, calls and donations. They never need Twilio or Pledge.
Nothing here runs until you add someone.

Each customer gets their own copy of app.py inside this process: their own database, settings and scheduler, and their own Twilio
subaccount under yours. Their card is kept by Stripe and fills a wallet. Your Twilio and Pledge bills are paid by you, and taken from the wallet.
Money is kept in millionths of a dollar, because one call can cost less than a cent."""
import calendar, hashlib, hmac, importlib.util, json, logging, math, os, re, secrets, sqlite3, sys, threading, time
from base64 import b64decode, b64encode
from datetime import datetime, timedelta, timezone
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlparse

import requests
from flask import abort, redirect, render_template, request
from twilio.rest import Client
from werkzeug.security import check_password_hash, generate_password_hash

log = logging.getLogger("dialer")
main = None                    # your own RingAt (the app module)
copies, locks, tries = {}, {}, {}
starting = threading.RLock()
COOKIE, DAY, USD = "ringat_account", 86400, 1_000_000
STOP_AT = USD                  # dialing stops when the wallet is under $1, because Twilio reports costs a little late
MAX_AUTO = 4                   # automatic charges a card can get in 24 hours
SHARED = ("GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET GOOGLE_API_KEY SPOTIFY_CLIENT_ID SPOTIFY_CLIENT_SECRET PLEDGE_API_KEY PLEDGE_SANDBOX TIMEZONE "
          "SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASSWORD SKIP_CELLS_WITHOUT_CONSENT RUN_SCHEDULER").split()       # never your Twilio keys or password
SCHEMA = """
create table if not exists kv(k text primary key, v text);
create table if not exists customers(id integer primary key, key text unique, email text unique, name text, pw text, status text default 'new', created real,
  sid text default '', token text default '', fee_at real default 0, unpaid int default 0, ending int default 0, auto int default 1, low int default 1000, top int default 2500,
  stripe_test text default '', card_test text default '', cardname_test text default '', stripe_live text default '', card_live text default '', cardname_live text default '',
  card_error text default '', try_at real default 0, used_at real default 0);
create table if not exists invites(code text primary key, email text, name text, customer int default 0, created real, used int default 0);
create table if not exists logins(token text primary key, customer int, at real);
create table if not exists ledger(id integer primary key, customer int, live int, at real, kind text, micro int, note text, ref text unique);
create table if not exists usage(customer int, live int, day text, cost int, billed int, markup int, primary key(customer, live, day));
create table if not exists charges(id integer primary key, customer int, live int, at real, cents int, card text, status text, pi text default '', error text default '');
create table if not exists checkouts(id text primary key, customer int, live int, at real, kind text, done int default 0);
"""


# ---------- storage ----------
def q(sql, *args):
    con = sqlite3.connect(os.path.join(main.DATA_DIR, "customers.db"), timeout=20)
    con.row_factory = sqlite3.Row
    try:
        with con:
            cur = con.execute(sql, args)
            return cur.fetchall() if sql.lstrip().lower().startswith("select") else (cur.lastrowid if sql.lstrip().lower().startswith("insert") else cur.rowcount)
    finally:
        con.close()


def one(sql, *args):
    return next(iter(q(sql, *args)), None)


def get(k, default=""):
    r = one("select v from kv where k=?", k)
    return r["v"] if r else default


def put(k, v):
    q("insert or replace into kv values(?,?)", k, str(v))


def person(cid):
    return one("select * from customers where id=?", cid)


def lock_of(cid):
    return locks.setdefault(cid, threading.RLock())


def dollars(micro):
    v = math.floor(abs(micro) / 10_000 + 0.5) / 100
    return ("-" if micro < 0 and v else "") + f"${v:,.2f}"


def price():
    return int(get("price", "0"))              # cents a month


def markup():
    return int(get("markup", "0"))            # percent on top of what Twilio charges you


def is_open():
    return get("open") == "1"


def missing():
    return [t for ok, t in [(main.client, "connect Twilio"), (stripe_key(), "add STRIPE_SECRET_KEY on your server")] if not ok]


# ---------- Stripe ----------
class StripeNo(Exception):
    """Stripe said no. Nothing was charged."""


class StripeUnsure(Exception):
    """No clear answer. It may have gone through, so ask again with the same key."""


def stripe_key():
    return os.environ.get("STRIPE_SECRET_KEY", "").strip()


def live():
    return int("_live_" in stripe_key())


def mode():
    return "live" if live() else "test"


def stripe(method, path, idem=None, **data):
    if not stripe_key():
        raise StripeNo("Payments are not set up yet.")
    try:
        r = requests.request(method, "https://api.stripe.com/v1" + path, auth=(stripe_key(), ""), timeout=30, allow_redirects=False,
                             headers={"Stripe-Version": "2024-06-20"} | ({"Idempotency-Key": idem} if idem else {}), **{"params" if method == "GET" else "data": data})
        body = r.json()
    except (requests.RequestException, ValueError):
        raise StripeUnsure("Stripe did not answer.")
    if r.ok:
        return body
    if r.status_code in (409, 429) or r.status_code >= 500:
        raise StripeUnsure("Stripe is busy.")
    raise StripeNo((body.get("error") or {}).get("message") or "Stripe said no.")


def checkout(cid, kind, cents=0):
    """A page on Stripe's own site where the card is typed in. Returns its address."""
    c, col = person(cid), "stripe_" + mode()
    if not c[col]:
        made = stripe("POST", "/customers", idem=f"ringat-customer-{c['key']}", email=c["email"], name=c["name"], **{"metadata[ringat]": c["key"]})["id"]
        q(f"update customers set {col}=? where id=?", made, cid)
        c = person(cid)
    data = {"customer": c[col], "mode": "setup" if kind == "card" else "payment", "payment_method_types[0]": "card", "client_reference_id": c["key"],
            "success_url": main.PUBLIC_URL + "/wallet/done?cs={CHECKOUT_SESSION_ID}", "cancel_url": main.PUBLIC_URL + "/wallet/done"}
    if kind != "card":
        data |= {"line_items[0][quantity]": 1, "line_items[0][price_data][currency]": "usd", "line_items[0][price_data][unit_amount]": cents,
                 "line_items[0][price_data][product_data][name]": "RingAt wallet", "payment_intent_data[setup_future_usage]": "off_session", "payment_intent_data[metadata][ringat]": c["key"]}
    s = stripe("POST", "/checkout/sessions", **data)
    q("insert or ignore into checkouts(id,customer,live,at,kind) values(?,?,?,?,?)", s["id"], cid, live(), time.time(), kind)
    return s["url"]


def settle(sid):
    """Look at a finished Stripe page and put the money in the wallet. Safe to run any number of times. Returns 'paid', 'card' or ''."""
    k = one("select * from checkouts where id=?", sid)
    if not k or k["live"] != live():
        return ""
    with lock_of(k["customer"]):
        s, c = stripe("GET", "/checkout/sessions/" + sid, **{"expand[0]": "payment_intent", "expand[1]": "setup_intent"}), person(k["customer"])
        if s.get("client_reference_id") != c["key"]:
            return ""
        if s.get("status") == "expired":
            q("update checkouts set done=1 where id=?", sid)
        if s.get("status") != "complete" or (k["kind"] != "card" and s.get("payment_status") != "paid"):
            return ""
        done = s.get("setup_intent" if k["kind"] == "card" else "payment_intent") or {}
        if k["kind"] != "card":
            credit(c["id"], done["id"], int(done["amount_received"]), "Money you added")
        if not k["done"] and done.get("payment_method"):
            keep_card(c["id"], done["payment_method"])
        q("update checkouts set done=1 where id=?", sid)
        return "card" if k["kind"] == "card" else "paid"


def keep_card(cid, pm):
    try:
        d = stripe("GET", "/payment_methods/" + pm).get("card") or {}
        name = f"{d.get('brand', 'Card').title()} ending in {d.get('last4', '')}"
    except (StripeNo, StripeUnsure):
        name = "Your card"
    q(f"update customers set card_{mode()}=?, cardname_{mode()}=?, card_error='', try_at=0 where id=?", pm, name, cid)


def credit(cid, pi, cents, note):
    if one("select 1 from ledger where ref=?", "pi:" + pi):
        return
    q("insert or ignore into ledger(customer,live,at,kind,micro,note,ref) values(?,?,?,'in',?,?,?)", cid, live(), time.time(), cents * 10_000, note, "pi:" + pi)
    q("update customers set card_error='', try_at=0 where id=?", cid)


def charge(cid, cents):
    """Charge the saved card without the customer there. Written down first, so an answer that gets lost is asked for again, never charged again."""
    c = person(cid)
    if not c["card_" + mode()]:
        return fail(c, "There is no card on file.")
    if one("select count(*) n from charges where customer=? and live=? and at>? and status!='failed'", cid, live(), time.time() - DAY)["n"] >= MAX_AUTO:
        return fail(c, f"Your card was already charged {MAX_AUTO} times in 24 hours, so automatic charges are paused. You can still add money yourself.")
    q("insert into charges(customer,live,at,cents,card,status) values(?,?,?,?,?,'sending')", cid, live(), time.time(), cents, c["card_" + mode()])
    return finish(one("select * from charges where customer=? order by id desc limit 1", cid))


def finish(k):
    c, name = person(k["customer"]), f"ringat-charge-{k['id']}-{int(k['at'])}"
    try:
        if k["pi"]:
            p = stripe("GET", "/payment_intents/" + k["pi"])
        elif time.time() - k["at"] < 20 * 3600:
            p = stripe("POST", "/payment_intents", idem=name, amount=k["cents"], currency="usd", customer=c["stripe_" + mode()], payment_method=k["card"], off_session="true", confirm="true",
                       description="RingAt wallet", **{"payment_method_types[0]": "card", "metadata[ringat]": c["key"], "metadata[charge]": name})
        else:                                   # too old to ask again with the same key: look it up instead
            p = next((x for x in stripe("GET", "/payment_intents", customer=c["stripe_" + mode()], limit=100)["data"] if (x.get("metadata") or {}).get("charge") == name), None)
            if not p:
                raise StripeNo("The charge never reached Stripe.")
    except StripeUnsure:
        return False                            # still 'sending'
    except StripeNo as e:
        q("update charges set status='failed', error=? where id=?", str(e), k["id"])
        return fail(c, str(e))
    if p["status"] == "succeeded":
        q("update charges set status='paid', pi=? where id=?", p["id"], k["id"])
        credit(c["id"], p["id"], k["cents"], "Automatic recharge")
        return True
    if p["status"] == "processing":
        q("update charges set pi=? where id=?", p["id"], k["id"])
        return False
    q("update charges set status='failed', pi=?, error=? where id=?", p["id"], p["status"], k["id"])
    try:
        stripe("POST", f"/payment_intents/{p['id']}/cancel")
    except (StripeNo, StripeUnsure):
        log.warning("could not cancel a charge that needs approval")
    return fail(c, "Your bank wants you to approve the charge. Add money yourself once.")


def fail(c, why):
    q("update customers set card_error=?, try_at=? where id=?", why, time.time() + DAY, c["id"])
    m = copies.get(c["id"])
    if m and why != c["card_error"]:
        threading.Thread(target=m.send_email, args=("RingAt: your card was not charged", why + " Open Settings, Payments, to fix it."), daemon=True).start()
    return False


# ---------- the wallet ----------
def balance(cid):
    return one("select coalesce(sum(micro),0) n from ledger where customer=? and live=?", cid, live())["n"]


def spent(cid, month, col="billed"):
    return one(f"select coalesce(sum({col}),0) n from usage where customer=? and live=? and day like ?", cid, live(), month + "%")["n"]


def stopped(cid, need=0):
    """Why this customer can not spend anything right now, or ''. need: what the next thing costs, in millionths."""
    c = person(cid)
    if not c or c["status"] in ("paused", "closed"):
        return "Your account is paused."
    if c["status"] == "ended":
        return "Your plan has ended. Start it again in Settings, under Payments."
    if c["unpaid"]:
        return "Your monthly plan is not paid. Add money in Settings, under Payments."
    if balance(cid) < max(STOP_AT, need):
        return "Your wallet is too low. Add money in Settings, under Payments."
    return ""


def next_month(ts, day):
    d = datetime.fromtimestamp(ts, timezone.utc)
    y, m = (d.year + d.month // 12, d.month % 12 + 1)
    return d.replace(year=y, month=m, day=min(day, calendar.monthrange(y, m)[1])).timestamp()


def monthly(cid, now=None):
    """Take the monthly price from the wallet, charging the card first if there is not enough in it."""
    now = time.time() if now is None else now
    with lock_of(cid):
        c = person(cid)
        if c["status"] != "on" or c["fee_at"] > now:
            return
        if c["ending"]:
            return q("update customers set status='ended', unpaid=0 where id=?", cid)
        fee = price() * 10_000
        if fee and balance(cid) < fee:
            if not c["unpaid"]:
                q("update customers set unpaid=1 where id=?", cid)
            if not (c["auto"] and refill(cid, fee, now)):
                return
        if fee:
            q("insert or ignore into ledger(customer,live,at,kind,micro,note,ref) values(?,?,?,'plan',?,'Monthly plan',?)", cid, live(), now, -fee, f"plan:{cid}:{live()}:{int(c['fee_at'] * 1000)}")
        began = datetime.fromtimestamp(c["created"], timezone.utc).day
        upto = next_month(c["fee_at"], began)
        q("update customers set unpaid=0, fee_at=? where id=?", upto if upto > now else next_month(now, began), cid)       # after a long gap, only the current month is owed


def refill(cid, need=0, now=None):
    """Charge the card if the wallet is under the customer's own limit, or can not cover `need`. True if money came in."""
    now = time.time() if now is None else now
    with lock_of(cid):
        c, have = person(cid), balance(cid)
        if not c["auto"] or c["try_at"] > now or one("select 1 from charges where customer=? and live=? and status='sending'", cid, live()):
            return False
        if have - need >= c["low"] * 10_000:
            return False
        short = math.ceil((need + c["low"] * 10_000 - have) / 10_000)
        return charge(cid, max(c["top"], short))


def bill_usage(cid, now=None):
    """Take what Twilio charged for this customer from their wallet, with your markup. Looks back a few days, because Twilio adds costs late."""
    now, m = time.time() if now is None else now, copies.get(cid)
    if not m:
        return
    today = datetime.fromtimestamp(now, timezone.utc).date()
    rows = m.client.usage.records.daily.list(category="totalprice", start_date=today - timedelta(days=3), end_date=today, limit=20)
    with lock_of(cid):
        for r in rows:
            day, cost = str(r.start_date)[:10], round(abs(float(r.price or 0)) * USD)
            old = one("select * from usage where customer=? and live=? and day=?", cid, live(), day)
            if not cost and not old:
                continue
            up = old["markup"] if old else markup()       # a new markup counts from the next day on, never for days already billed
            billed = math.ceil(cost * (100 + up) / 100)
            q("insert or replace into usage values(?,?,?,?,?,?)", cid, live(), day, cost, billed, up)
            q("insert into ledger(customer,live,at,kind,micro,note,ref) values(?,?,?,'use',?,'Calls and numbers',?) on conflict(ref) do update set micro=excluded.micro",
              cid, live(), datetime.fromisoformat(day + "T12:00:00+00:00").timestamp(), -billed, f"use:{cid}:{live()}:{day}")
        q("update customers set used_at=? where id=?", now, cid)


def gift(cid, ref, cents):
    """Take a donation out of the wallet before it is sent. Returns why not, or ''."""
    with lock_of(cid):
        why = stopped(cid, cents * 10_000)
        if not why:
            q("insert or ignore into ledger(customer,live,at,kind,micro,note,ref) values(?,?,?,'gift',?,'Donation for a missed dial goal',?)", cid, live(), time.time(), -cents * 10_000, f"gift:{cid}:{ref}")
        return why


def ungift(cid, ref):
    q("delete from ledger where ref=?", f"gift:{cid}:{ref}")


# ---------- each customer's own RingAt ----------
class Customer:
    """What app.py sees when it runs for a customer instead of for you."""
    def __init__(self, c):
        self.id, self.gone, self.inside = c["id"], False, secrets.token_urlsafe(32)
        folder = os.path.join(main.DATA_DIR, "customers", c["key"])
        os.makedirs(folder, exist_ok=True)
        self.env = {k: os.environ[k] for k in SHARED if k in os.environ} | dict(PUBLIC_URL=f"{main.PUBLIC_URL}/c/{c['key']}", ROOT_URL=main.PUBLIC_URL, TWILIO_ACCOUNT_SID=c["sid"], TWILIO_AUTH_TOKEN=c["token"],
            DASHBOARD_PASSWORD=self.inside, SECRET_KEY=hashlib.sha256(f"{main.app.secret_key}{c['key']}".encode()).hexdigest(), DATA_DIR=folder, ALERT_EMAIL=c["email"])

    def stopped(self, need=0):
        return stopped(self.id, need)

    def gift(self, ref, cents):
        return gift(self.id, ref, cents)

    def ungift(self, ref):
        ungift(self.id, ref)

    def retail(self, dollars_):
        return f"{math.ceil(float(dollars_) * (100 + markup()) - 1e-6) / 100:.2f}"

    def wallet(self):
        c, month = person(self.id), datetime.now(timezone.utc).strftime("%Y-%m")
        return dict(c=c, balance=dollars(balance(self.id)), stop=stopped(self.id), used=dollars(spent(self.id, month)), price=dollars(price() * 10_000), monthly=price(), card=c["cardname_" + mode()], test=not live(),
                    rows=[dict(r) | {"amount": dollars(r["micro"])} for r in q("select * from ledger where customer=? and live=? order by at desc, id desc limit 40", self.id, live())])

    def routes(self, app, back):
        cid = self.id

        @app.post("/wallet/auto")
        def wallet_auto():
            low, top = (re.sub(r"[$,\s]", "", request.form.get(k, "")) for k in ("low", "top"))
            if not (re.fullmatch(r"\d{1,3}", low) and re.fullmatch(r"\d{1,3}", top) and 2 <= int(low) <= 500 and 10 <= int(top) <= 500):
                return back("Not saved. Use whole dollars: 2 to 500 for when to recharge, and 10 to 500 for how much.")
            q("update customers set auto=?, low=?, top=? where id=?", int(bool(request.form.get("auto"))), int(low) * 100, int(top) * 100, cid)
            return back("Saved.")

        @app.post("/wallet/plan")
        def wallet_plan():
            with lock_of(cid):
                c = person(cid)
                if c["status"] == "ended":
                    q("update customers set status='on', ending=0, fee_at=? where id=?", time.time(), cid)
                    monthly(cid)
                    return back(stopped(cid) or "Your plan is on again.")
                q("update customers set ending=? where id=?", int(not c["ending"]), cid)
            return back("Your plan goes on." if c["ending"] else "Your plan ends on the date shown. You can use RingAt until then.")


def run_copy(c):
    with starting:
        if c["id"] not in copies:
            name = f"ringat_customer_{c['id']}"
            spec = importlib.util.spec_from_file_location(name, main.__file__)
            m = importlib.util.module_from_spec(spec)
            m.CUSTOMER, sys.modules[name] = Customer(c), m
            try:
                spec.loader.exec_module(m)
            except Exception:
                m.CUSTOMER.gone = True
                sys.modules.pop(name, None)
                raise
            copies[c["id"]] = m
        return copies[c["id"]]


def activate(cid):
    """First payment is in: make their Twilio subaccount and start their RingAt. Returns why not, or ''."""
    with lock_of(cid):
        c = person(cid)
        if c["status"] != "new" or balance(cid) <= 0:
            return "" if c["status"] != "new" else "Not paid yet."
        try:
            if not c["sid"]:
                name = f"RingAt customer {c['key']}"          # a lost answer must not leave two
                s = next(iter(main.client.api.v2010.accounts.list(friendly_name=name, limit=1)), None) or main.client.api.v2010.accounts.create(friendly_name=name)
                q("update customers set sid=?, token=? where id=?", s.sid, s.auth_token, cid)
            run_copy(person(cid))
        except Exception as e:
            log.exception("could not set up a customer")
            put("trouble", f"{c['name']} paid, but their account could not be set up: {getattr(e, 'msg', e)}. RingAt keeps trying.")
            return "Your payment went through. Your account is still being set up."
        q("update customers set status='on', fee_at=? where id=? and status='new'", time.time(), cid)
        put("trouble", "")
        monthly(cid)
        return ""


def tick(now=None):
    now = time.time() if now is None else now
    if not stripe_key():
        return
    def safely(f, *a):
        try:
            f(*a)
        except Exception:
            log.exception("customer billing: %s", f.__name__)
    for k in q("select id from checkouts where done=0 and live=? and at>?", live(), now - 2 * DAY):
        safely(settle, k["id"])
    for k in q("select * from charges where status='sending' and live=?", live()):
        with lock_of(k["customer"]):
            k = one("select * from charges where id=?", k["id"])
            if k["status"] == "sending":
                safely(finish, k)
    for c in q("select * from customers where status in ('new','on','ended')"):
        if c["status"] == "new":
            if balance(c["id"]) > 0:
                safely(activate, c["id"])
            continue
        m = copies.get(c["id"])
        if m and now - tries.get(c["id"], 0) > (300 if m.live_session() else 1800):
            tries[c["id"]] = now
            safely(bill_usage, c["id"], now)
        if c["status"] == "on":
            safely(monthly, c["id"], now)
            if not c["ending"]:
                safely(refill, c["id"], 0, now)


def forever():
    while True:
        try:
            tick()
        except Exception:
            log.exception("customers")
        time.sleep(30)


# ---------- signing in ----------
wrong = {}                     # email -> times of recent wrong passwords


def digest(t):
    return hashlib.sha256(t.encode()).hexdigest()


def who(environ):
    """The customer signed in on this browser, or None."""
    try:
        jar = SimpleCookie(environ.get("HTTP_COOKIE", ""))
    except CookieError:
        return None
    if COOKIE not in jar:
        return None
    return one("select c.* from logins l join customers c on c.id=l.customer where l.token=? and l.at>?", digest(jar[COOKIE].value), time.time() - 30 * DAY)


def sign_in(cid, to="/"):
    t = secrets.token_urlsafe(32)
    q("insert into logins values(?,?,?)", digest(t), cid, time.time())
    r = redirect(to)
    r.set_cookie(COOKIE, t, max_age=30 * DAY, secure=main.PUBLIC_URL.startswith("https"), httponly=True, samesite="Lax")
    return r


def is_owner(environ):
    kind, _, v = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
    try:
        return kind.lower() == "basic" and len(main.PASSWORD) >= 10 and hmac.compare_digest(b64decode(v).partition(b":")[2], main.PASSWORD.encode())
    except ValueError:
        return False


OPEN = ("/login", "/logout", "/start", "/wallet/done", "/wallet/add", "/wallet/card")


def public(path):
    return path in OPEN or path.startswith(("/join/", "/static/"))         # static files hold nothing private


class Switch:
    """Sends each request to the right RingAt: Twilio by its address, a customer by their sign-in, everything else to you."""
    def __init__(self, inner):
        self.inner = inner

    def __call__(self, env, start):
        path = env.get("PATH_INFO", "")
        if path.startswith("/c/"):
            hit = re.fullmatch(r"/c/(\w+)(/(?:twiml|hook)/.*)", path)
            c = hit and one("select * from customers where key=?", hit[1])
            if not c or c["id"] not in copies:
                start("404 Not Found", [("Content-Type", "text/plain")])
                return [b"Not found"]
            return copies[c["id"]].app.wsgi_app(env | {"PATH_INFO": hit[2]}, start)
        if "HTTP_COOKIE" in env and COOKIE in env["HTTP_COOKIE"] and not public(path) and path != "/health" and not is_owner(env):
            c = who(env)                        # if you are signed in as the owner in this browser, you always get your own
            if c and c["status"] in ("on", "ended") and c["id"] in copies:
                m = copies[c["id"]]
                return m.app.wsgi_app(env | {"HTTP_AUTHORIZATION": "Basic " + b64encode(b"x:" + m.CUSTOMER.inside.encode()).decode()}, start)
            env = env | {"PATH_INFO": "/start" if c else "/login", "REQUEST_METHOD": "GET"}
        return self.inner(env, start)


def same_site():
    if urlparse(request.headers.get("Origin") or request.headers.get("Referer") or "").netloc not in (request.host, urlparse(main.PUBLIC_URL).netloc):
        abort(403)


def page(name, **k):
    return render_template("account.html", page=name, **k)


def strong(pw):
    return 10 <= len(pw) <= 200


def add_routes(app, back):
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if not is_open() and not one("select 1 from customers"):
            abort(404)
        if request.method == "GET":
            return page("login")
        same_site()
        email, now = request.form.get("email", "").strip().lower(), time.time()
        if len(wrong) > 5000:
            wrong.clear()
        wrong[email] = [t for t in wrong.get(email, []) if t > now - 900]
        if len(wrong[email]) >= 8:
            return page("login", error="Too many tries. Wait 15 minutes and try again.", email=email), 429
        c = one("select * from customers where email=? and status!='closed'", email)
        if not check_password_hash(c["pw"] if c else NOBODY, request.form.get("password", "")) or not c:
            wrong[email].append(now)
            return page("login", error="That email and password do not match.", email=email), 403
        wrong.pop(email, None)
        return sign_in(c["id"])

    @app.post("/logout")
    def logout():
        same_site()
        q("delete from logins where token=?", digest(request.cookies.get(COOKIE, "")))
        r = redirect("/login")
        r.delete_cookie(COOKIE)
        return r

    @app.route("/join/<code>", methods=["GET", "POST"])
    def join(code):
        i = one("select * from invites where code=? and used=0 and created>?", code, time.time() - 7 * DAY)
        if not i or not (i["customer"] or is_open()):
            return page("message", title="This link does not work any more", text="Ask for a new one."), 404
        info = dict(invite=i, monthly=price(), price=dollars(price() * 10_000), again=bool(i["customer"]))
        if request.method == "GET":
            return page("join", **info)
        same_site()
        pw = request.form.get("password", "")
        if not strong(pw):
            return page("join", error="Use a password with at least 10 characters.", **info), 400
        if i["customer"]:
            if q("update invites set used=1 where code=? and used=0", i["code"]):
                q("update customers set pw=? where id=?", generate_password_hash(pw), i["customer"]); q("delete from logins where customer=?", i["customer"])
            return sign_in(i["customer"])
        if not request.form.get("agree"):
            return page("join", error="Tick the box about charges to go on.", **info), 400
        if one("select 1 from customers where email=?", i["email"]):
            return page("message", title="You already have an account", text="Sign in at " + main.PUBLIC_URL + "/login."), 409
        if not q("update invites set used=1 where code=? and used=0", i["code"]):
            abort(409)
        cid = q("insert into customers(key,email,name,pw,created) values(?,?,?,?,?)", secrets.token_hex(12), i["email"], i["name"], generate_password_hash(pw), time.time())
        return sign_in(cid, "/start")

    @app.get("/start")
    def start_page():
        c = who(request.environ)
        if not c:
            return redirect("/login")
        if c["status"] in ("on", "ended") and c["id"] in copies:
            return redirect("/")
        if c["status"] == "paused":
            return page("message", title="Your account is paused", text="Ask the person who invited you.", out=True)
        if c["status"] == "new" and balance(c["id"]) <= 0:
            return page("start", c=c, monthly=price(), price=dollars(price() * 10_000), wallet=dollars(c["top"] * 10_000), first=dollars((price() + c["top"]) * 10_000), test=not live())
        return page("message", title="Setting up your account", text="This takes a moment. The page refreshes by itself.", refresh=True, out=True)

    @app.get("/wallet/<what>")
    def wallet_go(what):
        c = who(request.environ)
        if not c or c["status"] in ("closed", "paused"):
            return redirect("/login")
        if what == "done":
            got, sid = "", request.args.get("cs", "")
            k = one("select * from checkouts where id=? and customer=?", sid, c["id"])
            try:
                got = settle(sid) if k else ""
            except (StripeNo, StripeUnsure):
                log.warning("could not read a finished payment yet")
                return page("message", title="Checking your payment", text="This takes a moment. The page refreshes by itself.", refresh=True)
            if got and c["status"] == "new":
                activate(c["id"])
                return redirect("/start")
            if got == "paid":
                monthly(c["id"])
            return page("message", title={"paid": "Money added", "card": "Card saved"}.get(got, "Nothing was charged"), text="You can close this tab and go back to RingAt.")
        amount = request.args.get("amount", "")
        cents = price() + c["top"] if c["status"] == "new" else int(amount) * 100 if re.fullmatch(r"\d{2,3}", amount) and 10 <= int(amount) <= 500 else 0
        if what not in ("add", "card") or (what == "add" and not cents) or (what == "card" and c["status"] == "new"):
            return page("message", title="Nothing was charged", text="Choose an amount from $10 to $500 and try again."), 400
        try:
            return redirect(checkout(c["id"], "card" if what == "card" else "money", cents))
        except (StripeNo, StripeUnsure) as e:
            log.warning("no Stripe page: %s", e)
            return page("message", title="Payments are not working right now", text="Nothing was charged. Try again in a few minutes."), 502

    # ----- yours -----
    @app.get("/customers")
    def customers_box():
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        rows = [dict(c) | dict(balance=dollars(balance(c["id"])), cost=dollars(spent(c["id"], month, "cost")), billed=dollars(spent(c["id"], month)), stop=stopped(c["id"]) if c["status"] == "on" else "")
                for c in q("select * from customers where status!='closed' order by id desc")]
        return render_template("customers.html", rows=rows, open=is_open(), missing=missing(), price=price() / 100, markup=markup(), live=live(), key=bool(stripe_key()), trouble=get("trouble"),
                               invites=q("select * from invites where used=0 and created>? order by created desc", time.time() - 7 * DAY), root=main.PUBLIC_URL)

    @app.post("/customers/<action>")
    def customers_do(action):
        f = request.form
        if action == "price":
            p, m = (re.sub(r"[$,%\s]", "", f.get(k, "")) or "0" for k in ("price", "markup"))
            if not re.fullmatch(r"\d{1,4}(\.\d\d)?", p) or round(float(p) * 100) > 500_000 or not re.fullmatch(r"\d{1,3}", m) or int(m) > 300:
                return back("Not saved. Use a monthly price up to $5,000, and a percentage from 0 to 300.")
            put("price", round(float(p) * 100)); put("markup", int(m))
            return back("Saved. The monthly price counts from each customer's next month, and the percentage from tomorrow.")
        if action == "open":
            if not is_open() and missing():
                return back("Not turned on yet. First: " + ", ".join(missing()) + ".")
            put("open", "" if is_open() else "1")
            return back("You can add customers now." if is_open() else "New customers cannot join. The ones you have go on as before.")
        if action == "invite":
            email, name = f.get("email", "").strip().lower(), " ".join(f.get("name", "").split())[:80]
            if not is_open():
                return back("Turn this on first.")
            if not name or not re.fullmatch(r"[^@\s]{1,100}@[^@\s]+\.[^@\s]+", email):
                return back("Not made. Enter their name and email.")
            if one("select 1 from customers where email=?", email):
                return back("Someone with that email already has an account.")
            link(email, name)
            return back(f"Copy the link for {name} below and send it to them.")
        if action == "uninvite":
            q("delete from invites where email=? and used=0", f.get("email", ""))
            return back("That link no longer works.")
        c = one("select * from customers where id=? and status!='closed'", f.get("id", ""))
        if not c:
            return back("That customer no longer exists.")
        if action == "password":
            link(c["email"], c["name"], c["id"])
            return back(f"Copy the link for {c['name']} below and send it to them. They choose a new password there.")
        if action == "adjust":
            v = re.sub(r"[$,\s]", "", f.get("amount", ""))
            if not re.fullmatch(r"-?\d{1,3}(\.\d\d)?", v) or not float(v):
                return back("Not saved. Enter an amount like 10 or -10.")
            q("insert into ledger(customer,live,at,kind,micro,note,ref) values(?,?,?,'you',?,?,?)", c["id"], live(), time.time(), round(float(v) * USD), "Changed by RingAt", "you:" + secrets.token_hex(8))
            return back(f"{c['name']} now has {dollars(balance(c['id']))}. No card was charged or refunded.")
        if action in ("pause", "close"):
            m = copies.get(c["id"])
            if m and m.live_session():
                return back("They are on a session right now. Try again when it ends.")
            if action == "pause" and c["status"] not in ("on", "paused"):
                return back("Only a customer with a running plan can be paused.")
            to = "closed" if action == "close" else "active" if c["status"] == "paused" else "suspended"
            if c["sid"]:
                try:
                    if to == "closed" and m:
                        bill_usage(c["id"])
                    main.client.api.v2010.accounts(c["sid"]).update(status=to)
                except Exception as e:
                    return back(f"Not changed. Twilio said: {getattr(e, 'msg', e)}")
            q("update customers set status=? where id=?", {"closed": "closed", "active": "on", "suspended": "paused"}[to], c["id"])
            if to == "closed":
                q("update customers set email=email||' closed '||id where id=?", c["id"]); q("delete from logins where customer=?", c["id"])
                if m:
                    m.CUSTOMER.gone = True; copies.pop(c["id"], None)
            return back(f"{c['name']} is {({'closed': 'closed. Their numbers are gone for good', 'active': 'on again', 'suspended': 'paused. Nothing works for them, and their card is not charged'})[to]}.")
        abort(404)


def link(email, name, cid=0):
    """An invitation, or with cid a link to choose a new password. Shown in the Customers box until it is used."""
    q("delete from invites where email=? and used=0", email)
    code = secrets.token_urlsafe(24)
    q("insert into invites(code,email,name,customer,created) values(?,?,?,?,?)", code, email, name, cid, time.time())


NOBODY = generate_password_hash(secrets.token_hex(16))         # so a wrong email takes as long as a wrong password


def setup(app_module):
    """Called once by your own RingAt when it starts."""
    global main
    main = app_module
    con = sqlite3.connect(os.path.join(main.DATA_DIR, "customers.db"))
    con.execute("pragma journal_mode=wal")
    con.executescript(SCHEMA)
    con.close()
    add_routes(main.app, main.back)
    main.app.wsgi_app = Switch(main.app.wsgi_app)

    def begin():
        for c in q("select * from customers where status in ('on','ended','paused') and sid!=''"):
            try:
                run_copy(c)
            except Exception:
                log.exception("a customer's RingAt did not start")
        forever()
    if main.E("RUN_SCHEDULER", "yes") == "yes":
        threading.Thread(target=begin, daemon=True).start()
