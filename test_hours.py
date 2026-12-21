from datetime import datetime
from zoneinfo import ZoneInfo
import test_app  # sets up test settings
import app as a
REAL = a.hours_ok
def test_hours():
    t = lambda h: datetime(2026, 12, 21, h, 30, tzinfo=ZoneInfo("America/New_York")).timestamp()
    assert REAL("NY", t(9)) and not REAL("CA", t(9)) and REAL("CA", t(12)) and not REAL("NY", t(20)) and not REAL("FL", t(9))
    assert not REAL("", t(9)) and REAL("", t(14))
