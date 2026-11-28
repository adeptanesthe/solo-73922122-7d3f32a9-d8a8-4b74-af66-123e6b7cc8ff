"""Reverse-split receivable math and the /splits page flow."""

import pytest

from app import ledger
from app.fifo import Trade
from app.splits import project, round_half_up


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


def history(client):
    return client.get("/api/state").get_json()


def split_form(**overrides):
    form = {
        "effective_date": "2026-11-01",
        "ratio_old": "7",
        "compensation_price_cents": "250",
        "receipt_shares": "42",
        "receipt_cash_cents": "214",
        "note": "demo receipt",
    }
    form.update(overrides)
    return form


# --- pure math -------------------------------------------------------------


def test_round_half_up_rounds_halves_up_and_rejects_negatives():
    assert round_half_up(1500, 7) == 214  # 214.2857
    assert round_half_up(1, 2) == 1
    assert round_half_up(3, 2) == 2
    assert round_half_up(1, 3) == 0
    assert round_half_up(2, 3) == 1
    assert round_half_up(0, 7) == 0
    with pytest.raises(ValueError):
        round_half_up(-1, 2)
    with pytest.raises(ValueError):
        round_half_up(1, 0)


def test_project_ignores_trades_on_or_after_effective_date():
    trades = [
        Trade("B1", "2026-01-01", "BUY", 100, 1000, 1),
        Trade("B2", "2026-02-01", "BUY", 100, 2000, 2),
        Trade("S1", "2026-03-01", "SELL", 50, 3000, 3),
    ]
    result = project(trades, "2026-02-01", 7, 250)
    # Only B1 (100 old shares) is before 2026-02-01; B2 is on the date, excluded.
    assert result.old_shares == 100
    assert result.whole_new_shares == 14
    assert result.remainder_old_shares == 2
    assert result.expected_cash_cents == round_half_up(2 * 250, 7)


def test_project_carves_remainder_from_newest_lots_first():
    trades = [
        Trade("B1", "2026-01-01", "BUY", 1000, 1000, 1),
        Trade("B2", "2026-01-02", "BUY", 50, 2000, 2),
    ]
    # 1050 // 120 = 8 whole, remainder 90: B2 (50) fully, then 40 of B1.
    result = project(trades, "2026-02-01", 120, 100)
    assert result.old_shares == 1050
    assert result.whole_new_shares == 8
    assert result.remainder_old_shares == 90
    assert [(c.trade_no, c.shares, c.price_cents) for c in result.carved] == [
        ("B2", 50, 2000),
        ("B1", 40, 1000),
    ]
    assert result.carved_cost_cents == 50 * 2000 + 40 * 1000
    assert result.total_old_cost_cents == 1000 * 1000 + 50 * 2000
    assert result.whole_cost_cents == result.total_old_cost_cents - result.carved_cost_cents


def test_project_with_no_remainder_carves_nothing():
    trades = [Trade("B1", "2026-01-01", "BUY", 120, 1000, 1)]
    result = project(trades, "2026-02-01", 4, 250)
    assert result.whole_new_shares == 30
    assert result.remainder_old_shares == 0
    assert result.expected_cash_cents == 0
    assert result.carved == []
    assert result.whole_cost_cents == result.total_old_cost_cents


def test_project_effective_date_before_any_trade_yields_zero():
    trades = [Trade("B1", "2026-01-01", "BUY", 100, 1000, 1)]
    result = project(trades, "2026-01-01", 4, 250)
    assert result.old_shares == 0
    assert result.whole_new_shares == 0
    assert result.expected_cash_cents == 0
    assert result.lots == []


# --- HTTP flow -------------------------------------------------------------


def test_split_page_registers_and_reconciles(client):
    import_demo(client)
    resp = client.post("/splits", data=split_form(), follow_redirects=True)
    text = resp.get_data(as_text=True)
    assert resp.status_code == 200
    assert "并股通知 #1" in text
    # 300 remaining old shares -> 42 whole new shares, 6 old shares cash.
    assert "300 旧股 ÷ 7" in text
    assert "¥2.14" in text
    assert "差额为 0" in text

    page = client.get("/splits").get_data(as_text=True)
    assert "2026-11-01" in page
    assert '<input type="date" name="effective_date"' in page


def test_later_correction_before_effective_date_changes_receivable_not_receipt(client):
    import_demo(client)
    client.post("/splits", data=split_form())

    before = client.get("/splits/1").get_data(as_text=True)
    assert "300 旧股 ÷ 7" in before
    assert "¥2.14" in before
    assert "差额为 0" in before

    # Shrink B3 from 600 to 500: 200 old shares remain before 2026-11-01.
    resp = client.post(
        "/corrections", data={"items": "B3,500,", "note": "broker fix"}, follow_redirects=True
    )
    assert "已入账" in resp.get_data(as_text=True)

    after = client.get("/splits/1").get_data(as_text=True)
    # 200 // 7 = 28 whole, remainder 4 -> 4*250/7 = 142.86 -> 143 cents.
    assert "200 旧股 ÷ 7" in after
    assert "¥1.43" in after
    # Receipt keeps its registered values: 42 shares / ¥2.14.
    assert "42" in after
    assert "¥2.14" in after
    assert "存在差额" in after


def test_split_detail_tracks_correction_and_keeps_receipt_values(client, app):
    import_demo(client)
    client.post("/splits", data=split_form())
    client.post("/corrections", data={"items": "B3,500,"})

    with app.app_context():
        from app.db import get_db

        data = ledger.split_detail(get_db(), 1)
    assert data["notice"]["receipt_shares"] == 42
    assert data["notice"]["receipt_cash_cents"] == 214
    assert data["projection"].whole_new_shares == 28
    assert data["projection"].expected_cash_cents == 143
    assert data["diff_shares"] == 42 - 28
    assert data["diff_cash_cents"] == 214 - 143


def test_split_registration_validation(client, app):
    import_demo(client)
    bad_forms = [
        (split_form(effective_date="2026-02-30"), "不是有效日期"),
        (split_form(ratio_old="1"), "并股比例必须大于 1"),
        (split_form(ratio_old="0"), "并股比例必须大于 1"),
        (split_form(ratio_old="abc"), "并股比例必须为正整数"),
        (split_form(compensation_price_cents="-1"), "补偿价"),
        (split_form(receipt_shares="1.5"), "实收股数"),
        (split_form(receipt_cash_cents=""), "实收现金"),
    ]
    for form, expected in bad_forms:
        resp = client.post("/splits", data=form, follow_redirects=True)
        assert expected in resp.get_data(as_text=True), form

    with app.app_context():
        from app.db import get_db

        assert ledger.list_splits(get_db()) == []


def test_split_with_no_prior_holding_shows_zero_receivable(client):
    import_demo(client)
    client.post(
        "/splits",
        data=split_form(
            effective_date="2026-10-01",
            receipt_shares="0",
            receipt_cash_cents="0",
        ),
    )
    page = client.get("/splits/1").get_data(as_text=True)
    assert "生效日前没有剩余持仓" in page
    assert "差额为 0" in page
