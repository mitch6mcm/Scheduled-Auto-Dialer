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
        assert self.allowed is None or v in self.allowed(), "not on the business profile yet"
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
    c.profile = NS(sid="BUprofile", policy_sid="RNprimary", status=profile, email="me@example.com", friendly_name="My profile"); c.profile_numbers = Links("channel_endpoint_sid"); c.products = {}
    c.made, c.profile_things, c.evaluation = {}, Links("object_sid"), NS(status="compliant", results=[])
    t.customer_profiles.list.side_effect = lambda limit: ([c.profile] if profile else []) + list(c.made.values())
    def new_profile(friendly_name, email, policy_sid):
        p = NS(sid=f"BUbiz{len(c.made)}", status="draft", policy_sid=policy_sid, email=email, friendly_name=friendly_name, things=Links("object_sid"), nums=Links("channel_endpoint_sid")); c.made[p.sid] = p; return p
    t.customer_profiles.create.side_effect = new_profile
    def one_profile(sid):
        p = c.made.get(sid) or c.profile
        return NS(customer_profiles_channel_endpoint_assignment=getattr(p, "nums", c.profile_numbers), customer_profiles_entity_assignments=getattr(p, "things", c.profile_things),
                  customer_profiles_evaluations=NS(create=lambda policy_sid: c.evaluation), update=lambda status: setattr(p, "status", status))
    t.customer_profiles.side_effect = one_profile
    c.addresses.create.side_effect = lambda **k: (setattr(c, "address", NS(street=k["street"], city=k["city"], region=k["region"], postal_code=k["postal_code"], iso_country=k["iso_country"])), NS(sid="ADnew"))[1]
    t.supporting_documents.create.side_effect = lambda **k: NS(sid="RDnew")
    for s in ("ITbiz", "ITrep", "RDaddress"): c.profile_things.create(object_sid=s)
    c.biz = {"business_name": "Mitch Sales LLC", "business_registration_identifier": "EIN", "business_registration_number": "123456789", "website_url": "https://example.com"}
    c.rep = {"first_name": "Mitch", "last_name": "M", "phone_number": "+12125550123"}
    c.address = NS(street="1 Main St", city="New York", region="NY", postal_code="10001", iso_country="US")
    t.end_users.side_effect = lambda sid: NS(fetch=lambda: NS(type="customer_profile_business_information", attributes=c.biz) if sid == "ITbiz" else
                                              NS(type="authorized_representative_1", attributes=c.rep) if sid == "ITrep" else NS(**{k: c.ends[int(sid[2:]) - 1][k] for k in ("type", "attributes")}))
    t.supporting_documents.side_effect = lambda sid: NS(fetch=lambda: NS(attributes={"address_sids": "ADx"}))
    c.addresses.side_effect = lambda sid: NS(fetch=lambda: c.address)
    class Products:
        def list(self, limit=0): return list(c.products.values())
        def create(self, friendly_name, email, policy_sid):
            p = NS(sid=f"BU{len(c.products)}", status="draft", policy_sid=policy_sid, email=email, things=Links("object_sid"), nums=None); c.products[p.sid] = p
            p.nums = Links("channel_endpoint_sid", lambda: [r.channel_endpoint_sid for e in p.things.rows if e.object_sid.startswith("BU") for r in getattr(c.made.get(e.object_sid), "nums", c.profile_numbers).rows]); return p
        def __call__(self, sid):
            p = c.products[sid]
            return NS(trust_products_entity_assignments=p.things, trust_products_channel_endpoint_assignment=p.nums, update=lambda status: setattr(p, "status", status))
    t.trust_products = Products()
    def end(**k): c.ends.append(k); return NS(sid=f"IT{len(c.ends)}")
    t.end_users.create.side_effect = end
    return c
