"""End-to-end ledger rules through Flask test client and SQLite."""

import pytest

from app import ledger


CSV = """date,trade_no,side,shares,price_cents
2026-10-08,B1,BUY,1000,1250
2026-10-08,B2,BUY,500,1240
2026-10-09,S1,SELL,800,1300
2026-10-12,B3,BUY,600,1180
2026-10-12,S2,SELL,700,1270
2026-10-15,S3,SELL,300,1310
"""


def import_demo(client):
    resp = client.post("/trades/import", data={"csv": CSV})
    assert resp.status_code == 302


def state(client):
    return client.get("/api/state").get_json()


def test_import_rejects_non_positive_and_non_integer(client):
    for bad in (
        "2026-01-01,X1,BUY,0,100",
        "2026-01-01,X1,BUY,-5,100",
        "2026-01-01,X1,BUY,1.5,100",
        "2026-01-01,X1,BUY,10,0",
        "2026-01-01,X1,BUY,10,1.5",
    ):
        resp = client.post(
            "/trades/import", data={"csv": bad}, follow_redirects=True
        )
        text = resp.get_data(as_text=True)
        assert "必须为正整数" in text, bad
    assert state(client)["trades"] == []


def test_import_rejects_bad_dates_and_duplicate_trade_numbers(client):
    resp = client.post(
        "/trades/import",
        data={"csv": "2026-02-30,X1,BUY,10,100"},
        follow_redirects=True,
    )
    assert "不是有效日期" in resp.get_data(as_text=True)
    resp = client.post(
        "/trades/import",
        data={"csv": "2026-01-01,X1,BUY,10,100\n2026-01-02,X1,BUY,10,100"},
        follow_redirects=True,
    )
    assert "成交号重复" in resp.get_data(as_text=True)
    assert state(client)["trades"] == []


def test_import_is_all_or_nothing_on_oversell(client):
    resp = client.post(
        "/trades/import",
        data={"csv": "2026-01-01,X1,BUY,10,100\n2026-01-02,X2,SELL,11,100"},
        follow_redirects=True,
    )
    assert "超卖" in resp.get_data(as_text=True)
    assert state(client)["trades"] == []


def test_import_accepts_chinese_side_and_original_order(client):
    resp = client.post(
        "/trades/import",
        data={"csv": "2026-01-01,A1,买,10,100\n2026-01-01,A2,买入,10,200\n2026-01-01,A0,卖,10,300"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    replay = state(client)["replay"]
    assert replay["sales"][0]["lots_used"][0]["buy_trade_no"] == "A1"


def test_closing_freezes_first_amounts_and_never_rewrites(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    first = {d["day"]: d for d in state(client)["days"]}
    assert first["2026-10-09"]["frozen_pnl_cents"] == 40000
    assert first["2026-10-12"]["frozen_pnl_cents"] == 19000
    assert first["2026-10-15"]["frozen_pnl_cents"] is None

    # A second closing that only extends to a later day must not touch old days.
    client.post("/closings", data={"cutoff_date": "2026-10-15"})
    second = {d["day"]: d for d in state(client)["days"]}
    assert second["2026-10-09"]["frozen_pnl_cents"] == 40000
    assert second["2026-10-12"]["frozen_pnl_cents"] == 19000
    assert second["2026-10-15"]["frozen_pnl_cents"] == 39000


def test_repeated_closing_of_same_cutoff_is_a_noop(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-09"})
    client.post("/closings", data={"cutoff_date": "2026-10-09"})
    assert len(state(client)["closings"]) == 1
    assert len(state(client)["closed_days"]) == 2


def test_correction_supplement_is_before_after_difference(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    resp = client.post(
        "/corrections",
        data={"items": "B1,850,", "note": "shares fix"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    data = state(client)
    batch = data["batches"][0]
    assert batch["status"] == "applied"
    # Shrinking B1 by 150 pushes 150 of S2's cost basis from B1 @1250 to
    # B3 @1180, lowering cost by 150 * 70 = 10500 cents on 2026-10-12.
    assert batch["total_supplement_cents"] == 10500

    days = {d["day"]: d for d in data["days"]}
    assert days["2026-10-09"]["supplement_cents"] == 0
    assert days["2026-10-12"]["supplement_cents"] == 10500
    # Frozen figures untouched.
    assert days["2026-10-09"]["frozen_pnl_cents"] == 40000
    assert days["2026-10-12"]["frozen_pnl_cents"] == 19000
    assert days["2026-10-12"]["reconciled_diff_cents"] == 0


def test_each_batch_keeps_its_own_historical_supplement(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    client.post("/corrections", data={"items": "B1,850,", "note": "first"})
    client.post("/corrections", data={"items": "S1,800,1295", "note": "second"})

    detail_first = client.get("/corrections/1").get_data(as_text=True)
    detail_second = client.get("/corrections/2").get_data(as_text=True)
    assert "+¥105.00" in detail_first
    assert "-¥40.00" in detail_second
    assert state(client)["batches"][0]["total_supplement_cents"] == -4000
    assert state(client)["batches"][1]["total_supplement_cents"] == 10500

    days = {d["day"]: d for d in state(client)["days"]}
    assert days["2026-10-09"]["supplement_cents"] == -4000
    assert days["2026-10-12"]["supplement_cents"] == 10500
    # Still fully explained.
    assert all(
        d["reconciled_diff_cents"] in (None, 0) for d in state(client)["days"]
    )


def test_correction_that_would_oversell_is_rejected_and_changes_nothing(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    before = state(client)
    resp = client.post(
        "/corrections",
        data={"items": "B1,100,", "note": "bad broker file"},
        follow_redirects=True,
    )
    text = resp.get_data(as_text=True)
    assert "首笔超卖" in text
    after = state(client)

    assert after["batches"][0]["status"] == "rejected"
    assert after["batches"][0]["total_supplement_cents"] == 0
    # No trade row was mutated.
    assert [(t["trade_no"], t["shares"]) for t in after["trades"]] == [
        (t["trade_no"], t["shares"]) for t in before["trades"]
    ]
    # No supplement lines exist.
    assert after["days"] == before["days"]


def test_rejected_batch_identifies_first_oversell_sale(client):
    import_demo(client)
    # Shrinking both 10-08 buys leaves only 600 shares for the 800-share sale.
    client.post(
        "/corrections",
        data={"items": "B1,100,\nB2,500,", "note": "buys too small"},
    )
    batch = state(client)["batches"][0]
    assert batch["status"] == "rejected"
    assert batch["first_oversell_trade_no"] == "S1"
    assert batch["first_oversell_date"] == "2026-10-09"
    assert batch["first_oversell_required"] == 800
    assert batch["first_oversell_available"] == 600


def test_rejected_batch_does_not_block_later_good_batch(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    client.post("/corrections", data={"items": "B1,100,", "note": "bad"})
    client.post("/corrections", data={"items": "B1,900,", "note": "good"})
    batches = state(client)["batches"]
    assert [b["status"] for b in batches] == ["applied", "rejected"]
    assert batches[0]["total_supplement_cents"] != 0


def test_correction_without_effective_change_is_refused(client):
    import_demo(client)
    resp = client.post(
        "/corrections",
        data={"items": "B1,1000,1250"},
        follow_redirects=True,
    )
    assert "没有改变任何股数或单价" in resp.get_data(as_text=True)
    assert state(client)["batches"] == []


def test_unknown_trade_number_is_refused_without_partial_write(client):
    import_demo(client)
    resp = client.post(
        "/corrections",
        data={"items": "B1,900,\nNOPE,10,"},
        follow_redirects=True,
    )
    assert "成交号不存在" in resp.get_data(as_text=True)
    assert state(client)["batches"] == []
    assert [t["shares"] for t in state(client)["trades"]] == [1000, 500, 800, 600, 700, 300]


def test_correction_before_any_closing_creates_no_supplement(client):
    import_demo(client)
    client.post("/corrections", data={"items": "B1,850,"})
    batch = state(client)["batches"][0]
    assert batch["status"] == "applied"
    assert batch["total_supplement_cents"] == 0
    assert batch["line_count"] == 0
    assert batch["closed_day_count"] == 0


def test_correction_only_supplements_days_closed_at_that_time(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-09"})
    # B1 price change affects only 10-09 and 10-12; only 10-09 is closed now.
    client.post("/corrections", data={"items": "B1,1000,1200"})
    batch = state(client)["batches"][0]
    assert batch["total_supplement_cents"] == 800 * 50
    # Only 10-08 and 10-09 were closed when the batch ran.
    assert batch["line_count"] == 2
    # Extending closing later freezes the post-correction amount for 10-12.
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    days = {d["day"]: d for d in state(client)["days"]}
    assert days["2026-10-12"]["frozen_pnl_cents"] == 19000 + 200 * 50
    assert days["2026-10-09"]["frozen_pnl_cents"] == 40000


def test_import_after_closing_must_not_backfill_closed_dates(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    resp = client.post(
        "/trades/import",
        data={"csv": "2026-10-10,NEW1,BUY,10,100"},
        follow_redirects=True,
    )
    text = resp.get_data(as_text=True)
    assert "不能直接导入" in text
    assert len(state(client)["trades"]) == 6
    # A later trade is fine but must not create a new oversell.
    resp = client.post(
        "/trades/import",
        data={"csv": "2026-10-20,NEW2,BUY,10,100"},
        follow_redirects=True,
    )
    assert "导入 1 笔流水" in resp.get_data(as_text=True)
    assert len(state(client)["trades"]) == 7


def test_reset_is_blocked_after_closing(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-09"})
    resp = client.post("/trades/reset", follow_redirects=True)
    assert "已封账" in resp.get_data(as_text=True)
    assert len(state(client)["trades"]) == 6


def test_reset_rebuilds_demo_after_no_closing(client):
    import_demo(client)
    state_before = state(client)
    client.post("/trades/reset")
    state_after = state(client)
    assert len(state_after["trades"]) == 6
    assert state_after["replay"]["total_pnl_cents"] == state_before["replay"]["total_pnl_cents"]


def test_closing_requires_a_valid_date_and_a_nonempty_book(client):
    resp = client.post(
        "/closings", data={"cutoff_date": "2026-10-09"}, follow_redirects=True
    )
    assert "账本为空" in resp.get_data(as_text=True)
    import_demo(client)
    resp = client.post(
        "/closings", data={"cutoff_date": "2026-13-01"}, follow_redirects=True
    )
    assert "不是有效日期" in resp.get_data(as_text=True)


def test_reconciliation_diff_is_zero_after_chained_corrections(client):
    """The headline invariant: frozen + every supplement == current replay."""
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-09"})
    client.post("/corrections", data={"items": "B1,900,"})
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    client.post("/corrections", data={"items": "S1,800,1280"})
    client.post("/corrections", data={"items": "B2,450,", "note": "second buy shrink"})
    client.post("/closings", data={"cutoff_date": "2026-10-15"})
    client.post("/corrections", data={"items": "S3,300,1350"})
    client.post("/corrections", data={"items": "B3,600,1100"})

    data = state(client)
    assert data["replay"]["oversell"] is None
    assert data["frozen_total_cents"] + data["supplement_total_cents"] == (
        data["current_total_cents"]
    )
    assert all(d["reconciled_diff_cents"] == 0 for d in data["days"])
    assert all(b["status"] == "applied" for b in data["batches"])


def test_day_detail_lists_every_batch_touching_that_day(client):
    import_demo(client)
    client.post("/closings", data={"cutoff_date": "2026-10-12"})
    client.post("/corrections", data={"items": "B1,850,"})
    client.post("/corrections", data={"items": "S2,700,1290"})
    page = client.get("/days/2026-10-12").get_data(as_text=True)
    assert "#1" in page and "#2" in page
    assert "待说明差额" in page


def test_api_exposes_remaining_lots_after_correction(client):
    import_demo(client)
    client.post("/corrections", data={"items": "B1,500,"})
    replay = state(client)["replay"]
    assert replay["open_lots"] == [
        {
            "trade_no": "B3",
            "trade_date": "2026-10-12",
            "seq": 4,
            "shares_left": 300,
            "price_cents": 1180,
        }
    ]


def test_parse_items_accepts_dash_as_keep(client):
    items = ledger.parse_items("B1,-,1300\nB2,50,-")
    assert items[0].new_shares is None
    assert items[0].new_price_cents == 1300
    assert items[1].new_shares == 50
    assert items[1].new_price_cents is None


def test_parse_items_rejects_both_blank(client):
    with pytest.raises(ledger.LedgerError):
        ledger.parse_items("B1,,")


def test_correction_rejects_bad_numbers(client):
    import_demo(client)
    for bad in (
        "B1,0,100",
        "B1,-5,",
        "B1,abc,",
        "B1,10,9999999999999",
    ):
        resp = client.post(
            "/corrections", data={"items": bad}, follow_redirects=True
        )
        assert resp.status_code == 200
        assert "正整数" in resp.get_data(as_text=True) or "超出允许范围" in resp.get_data(
            as_text=True
        )
    assert state(client)["batches"] == []
