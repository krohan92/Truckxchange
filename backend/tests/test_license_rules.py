"""Unit tests for license rules + AAMVA barcode parsing (no network/DB needed).

The helpers live in server.py, which needs the full web stack to import, so the
pure-function section is loaded directly from the source."""
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import List, Optional

from dateutil import parser as dateparser

SRC = (Path(__file__).resolve().parent.parent / "server.py").read_text()
SECTION = SRC[SRC.index("# ------------------------------------------------ license rules + barcode"):
              SRC.index("# =============================================================== AUTH")]
NS = {"re": re, "datetime": datetime, "timezone": timezone, "Optional": Optional, "List": List,
      "dateparser": dateparser, "MIN_RENTER_AGE": 21}
exec(SECTION, NS)
evaluate_license, parse_aamva, names_match = NS["evaluate_license"], NS["parse_aamva"], NS["names_match"]


def d(days):
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


def good(**kw):
    base = {"readable": True, "full_name": "John Smith", "expiry_date": d(400), "date_of_birth": "1985-06-01"}
    base.update(kw)
    return evaluate_license(base, "John Smith")


def test_valid_passes():
    assert good()["passed"] and good()["status"] == "verified"


def test_expired_blocked_with_message():
    r = good(expiry_date=d(-1))
    assert not r["passed"] and r["status"] == "expired" and "expired on" in r["note"]


def test_underage_blocked():
    r = good(date_of_birth=d(-365 * 19))
    assert not r["passed"] and "at least 21" in r["note"]


def test_name_mismatch_blocked():
    r = evaluate_license({"readable": True, "full_name": "Mary Jones", "expiry_date": d(400),
                          "date_of_birth": "1985-06-01"}, "John Smith")
    assert not r["passed"] and "doesn't match" in r["note"]


def test_unreadable_expiry_goes_to_review():
    assert good(expiry_date="???")["status"] == "pending_review"


def test_unreadable_doc_rejected():
    assert good(readable=False)["status"] == "rejected"


def test_names_match_variants():
    assert names_match("SMITH, JOHN ALLEN", "John Smith")
    assert names_match("John Allen Smith", "John A. Smith")
    assert names_match("John Smith", "J Smith")
    assert not names_match("Jane Smith", "John Smith")
    assert not names_match("John Smythe", "John Smith")


def test_parse_us_barcode():
    raw = ("@\n\x1e\rANSI 636014080002DL00410288ZA03290015DL"
           "DAQD1234567\nDCSSMITH\nDACJOHN\nDADALLEN\nDBA01152031\nDBB06011985\nDAJCA\nDCAC\nDCGUSA\r")
    r = parse_aamva(raw)
    assert r["full_name"] == "John Smith" and r["license_number"] == "D1234567"
    assert r["expiry_date"] == "2031-01-15" and r["date_of_birth"] == "1985-06-01"
    assert r["state"] == "CA" and r["is_readable"]


def test_parse_canadian_barcode_date_order():
    raw = "@\n\x1e\rANSI 636000090002DL00310260ZO02900011DLDAQ99887\nDCSTREMBLAY\nDACLUC\nDBA20310115\nDBB19850601\nDCGCAN\r"
    r = parse_aamva(raw)
    assert r["expiry_date"] == "2031-01-15" and r["date_of_birth"] == "1985-06-01"


def test_non_license_barcode_not_readable():
    assert not parse_aamva("https://example.com/promo")["is_readable"]


# ---- security helpers (same loading trick: pure functions only) ----
import time
from collections import defaultdict, deque

_SEC = SRC[SRC.index("# ------------------------------------------------------------ rate limiting ---"):
           SRC.index("# Owner subscriptions are now RigRent's only revenue source")]
_UP = SRC[SRC.index("MAX_UPLOAD_BYTES ="):SRC.index('@api.post("/upload")')]


class _HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code, self.detail = status_code, detail


_ns2 = {"defaultdict": defaultdict, "deque": deque, "time": time, "Optional": Optional,
        "HTTPException": _HTTPException, "Request": object, "jwt": None, "JWT_SECRET": "x", "JWT_ALGO": "HS256"}
exec(_SEC, _ns2)
exec(_UP, _ns2)


def test_rate_limit_blocks_after_limit():
    import pytest
    for _ in range(3):
        _ns2["check_rate"]("t:a", 3, 60)
    with pytest.raises(_HTTPException) as e:
        _ns2["check_rate"]("t:a", 3, 60)
    assert e.value.status_code == 429
    _ns2["check_rate"]("t:other", 3, 60)  # separate key unaffected


def test_upload_sniffing():
    sniff = _ns2["sniff_upload_type"]
    assert sniff(b"\xff\xd8\xff\xe0abc") == "image/jpeg"
    assert sniff(b"\x89PNG\r\n\x1a\nabc") == "image/png"
    assert sniff(b"%PDF-1.7 ...") == "application/pdf"
    assert sniff(b"\x00\x00\x00\x18ftypmp42....") == "video/mp4"
    assert sniff(b"<html><script>alert(1)</script>") is None
    assert sniff(b"MZ\x90\x00 fake exe") is None
