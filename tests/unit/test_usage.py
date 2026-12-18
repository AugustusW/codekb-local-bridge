import threading

import pytest

from bridge.usage import UsageLedger

D1, D2 = "2026-12-18", "2026-12-19"


@pytest.fixture
def ledger(tmp_path):
    led = UsageLedger(str(tmp_path / "usage.sqlite3"))
    led.open()
    return led


def test_reserve_blocks_when_daily_limit_would_be_exceeded(ledger):
    assert ledger.reserve(D1, 60, 100, 0) is not None
    assert ledger.reserve(D1, 60, 100, 0) is None
    assert ledger.reserve(D1, 40, 100, 0) is not None  # exactly at the limit is allowed


def test_daily_limit_is_per_day(ledger):
    assert ledger.reserve(D1, 100, 100, 0) is not None
    assert ledger.reserve(D2, 100, 100, 0) is not None


def test_reserve_blocks_on_total_limit(ledger):
    assert ledger.reserve(D1, 80, 1000, 150) is not None
    assert ledger.reserve(D2, 80, 1000, 150) is None
    assert ledger.reserve(D2, 70, 1000, 150) is not None


def test_total_limit_zero_means_unlimited(ledger):
    for day in (D1, D2):
        assert ledger.reserve(day, 1000, 1000, 0) is not None


def test_settle_replaces_reservation(ledger):
    rid = ledger.reserve(D1, 60, 100, 0)
    ledger.settle(rid, 10)
    assert ledger.day_total(D1) == 10
    assert ledger.reserve(D1, 90, 100, 0) is not None


def test_release_returns_budget(ledger):
    rid = ledger.reserve(D1, 60, 100, 0)
    ledger.release(rid)
    assert ledger.day_total(D1) == 0
    assert ledger.reserve(D1, 100, 100, 0) is not None


def test_settle_after_release_is_ignored(ledger):
    rid = ledger.reserve(D1, 60, 100, 0)
    ledger.release(rid)
    ledger.settle(rid, 50)
    assert ledger.day_total(D1) == 0


def test_unsettled_reservation_still_counts(ledger):
    ledger.reserve(D1, 60, 100, 0)
    assert ledger.day_total(D1) == 60
    assert ledger.grand_total() == 60


def test_usage_survives_reopen(tmp_path):
    path = str(tmp_path / "usage.sqlite3")
    a = UsageLedger(path)
    a.open()
    ledger_id = a.reserve(D1, 60, 100, 0)
    a.settle(ledger_id, 25)
    a.reserve(D2, 5, 100, 0)
    a.close()
    b = UsageLedger(path)
    b.open()
    assert b.day_total(D1) == 25
    assert b.grand_total() == 30


def test_concurrent_reserve_never_exceeds_limit(tmp_path):
    path = str(tmp_path / "usage.sqlite3")
    UsageLedger(path).open()
    results = []
    lock = threading.Lock()
    start = threading.Barrier(20)

    def worker():
        led = UsageLedger(path)  # separate connection per thread, like separate requests
        led.open()
        start.wait()
        r = led.reserve(D1, 10, 100, 0)
        with lock:
            results.append(r)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(r is not None for r in results) == 10
    check = UsageLedger(path)
    check.open()
    assert check.day_total(D1) == 100


def test_reserved_total_counts_only_open_reservations(ledger):
    a = ledger.reserve(D1, 60, 1000, 0)
    b = ledger.reserve(D1, 30, 1000, 0)
    ledger.reserve(D1, 10, 1000, 0)
    ledger.settle(a, 50)
    ledger.release(b)
    assert ledger.reserved_total() == 10
    assert ledger.grand_total() == 60  # settled 50 + the open 10
