"""Classify closed minutes from successful source reads and verified halt notices."""
from datetime import datetime
from itertools import groupby
import json
import os
from urllib.parse import urlsplit


NOTICE_DOMAINS = {"upbit": "upbit.com", "bithumb": "bithumb.com"}


def halt_notices():
    """Operator-supplied confirmed trading halts, scoped to venue and market."""
    notices = []
    for item in json.loads(os.environ.get("KRW_CONFIRMED_TRADING_HALTS", "[]")):
        start = datetime.fromisoformat(item["start"])
        end = datetime.fromisoformat(item["end"])
        link = urlsplit(item["source"])
        domain = NOTICE_DOMAINS.get(item["exchange"])
        official = domain and (link.hostname == domain or (link.hostname or "").endswith("." + domain))
        if not (start.tzinfo and end.tzinfo and start < end and link.scheme == "https" and official):
            raise ValueError("Invalid confirmed trading halt interval or notice URL")
        notices.append((item["exchange"], item["symbol"], int(start.timestamp()*1000),
                        int(end.timestamp()*1000), item["source"]))
    return notices


def gap_ranges(exchange, symbol, start, end, candles, read_until, notices):
    present = {int(row[0]) for row in candles}
    relevant = [n for n in notices if n[0] == exchange and n[1] in ("*", symbol)]

    def classify(minute):
        if minute in present:
            return ("present", None)
        for _, _, left, right, source in relevant:
            if left <= minute and minute + 60_000 <= right:
                return ("confirmed_trading_halt", source)
        if minute + 60_000 <= read_until:
            return ("source_empty_cause_unknown", None)
        return ("unverified", None)

    minutes = range((start + 59_999)//60_000*60_000, end//60_000*60_000, 60_000)
    for (reason, source), group in groupby(minutes, classify):
        if reason != "present":
            span = list(group)
            yield dict(start_ms=span[0], end_ms=span[-1]+60_000, reason=reason, source=source)
