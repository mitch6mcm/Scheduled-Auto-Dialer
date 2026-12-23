"""A pretend Twilio for tests: owns numbers, sells numbers and keeps registrations, all in memory."""
from types import SimpleNamespace as NS
from unittest.mock import MagicMock
from twilio.base.exceptions import TwilioRestException


class Links:                                   # numbers or objects attached to a profile or registration
    def __init__(self, field, allowed=None): self.field, self.rows, self.allowed, self.refuse = field, [], allowed, False
    def list(self, limit=0): return list(self.rows)
    def create(self, **k):
        v = k.get("channel_endpoint_sid") or k["object_sid"]
        if self.refuse: raise TwilioRestException(400, "/x", msg="Unable to create record: BUx is not eligible for ChannelEndpointAssignment with channel_endpoint_type: phone-number")
        assert v not in [getattr(r, self.field) for r in self.rows], "added twice"
        assert self.allowed is None or v in [r.channel_endpoint_sid for r in self.allowed.rows], "not on the business profile yet"
        self.rows.append(NS(sid=f"RA{len(self.rows)}{v}", **{self.field: v}))
    def __call__(self, sid): return NS(delete=lambda: self.rows.__delitem__(next(i for i, r in enumerate(self.rows) if r.sid == sid)))


def fake(own=("+12125550100",), profile="twilio-approved"):
    c, owned = MagicMock(), {p: NS(phone_number=p, sid="PN" + p[-10:], voice_url="") for p in own}
    c.owned, c.bought, c.ends = owned, [], []
    class Numbers:
        def list(self, limit=0): return list(owned.values())
        def create(self, phone_number, voice_url, **k):
            c.bought.append(phone_number); owned[phone_number] = NS(phone_number=phone_number, sid="PN" + phone_number[-10:], voice_url=voice_url); return owned[phone_number]
        def __call__(self, sid):
            n = next(x for x in owned.values() if x.sid == sid)
            return NS(update=lambda voice_url, voice_method: setattr(n, "voice_url", voice_url), delete=lambda: owned.pop(n.phone_number))
    c.incoming_phone_numbers = Numbers()
    c.available_phone_numbers.return_value.local.list.side_effect = lambda area_code=305, **k: [NS(phone_number=f"+1{area_code}55501{i}") for i in (60, 61)]
    c.pricing.v1.phone_numbers.countries.return_value.fetch.return_value = NS(phone_number_prices=[{"number_type": "local", "current_price": "1.15"}])
    t = c.trusthub.v1
    c.profile = NS(sid="BUprofile", status=profile, email="me@example.com", friendly_name="My profile"); c.profile_numbers = Links("channel_endpoint_sid"); c.products = {}
    t.customer_profiles.list.side_effect = lambda limit: [c.profile] if profile else []
    t.customer_profiles.return_value.customer_profiles_channel_endpoint_assignment = c.profile_numbers
    class Products:
        def list(self, limit=0): return list(c.products.values())
        def create(self, friendly_name, email, policy_sid):
            p = NS(sid=f"BU{len(c.products)}", status="draft", policy_sid=policy_sid, email=email, things=Links("object_sid"), nums=Links("channel_endpoint_sid", c.profile_numbers)); c.products[p.sid] = p; return p
        def __call__(self, sid):
            p = c.products[sid]
            return NS(trust_products_entity_assignments=p.things, trust_products_channel_endpoint_assignment=p.nums, update=lambda status: setattr(p, "status", status))
    t.trust_products = Products()
    def end(**k): c.ends.append(k); return NS(sid=f"IT{len(c.ends)}")
    t.end_users.create.side_effect = end
    return c
