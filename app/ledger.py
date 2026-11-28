"""Core ledger rules: import, FIFO replay, closing, and correction batches.

Design notes
------------
* Money is integer cents, shares are integer units.  No floats.
* ``trades.seq`` preserves the original insertion order; replays sort by
  ``(trade_date, seq)`` so same-day trades keep their original order.
* A trading day is frozen once.  Later corrections never overwrite the
  frozen figure; they produce supplement lines (after - before).
* Every correction batch is evaluated as a whole.  If the replayed result
  contains any oversell the batch is recorded as rejected and no trade rows
  or supplement lines are written.
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone

from . import fifo, splits
from .db import immediate

SHARE_LIMIT = 10**9
PRICE_LIMIT = 10**9
NOTIONAL_LIMIT = 10**16  # shares * price_cents per trade

SIDE_ALIASES = {
    "BUY": "BUY",
    "B": "BUY",
    "买": "BUY",
    "买入": "BUY",
    "SELL": "SELL",
    "S": "SELL",
    "卖": "SELL",
    "卖出": "SELL",
}
HEADER_TOKENS = (
    "trade_date",
    "trade_no",
    "date",
    "side",
    "日期",
    "成交号",
    "方向",
    "股数",
    "单价",
)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
UINT_RE = re.compile(r"^[0-9]+$")
ITEM_HEADER_TOKENS = (
    "trade_no",
    "成交号",
    "交易号",
    "shares",
    "qty",
    "股数",
    "数量",
    "price",
    "单价",
    "价格",
)


class LedgerError(Exception):
    """User-facing validation failure.  Nothing has been written."""


@dataclass(frozen=True)
class ItemRequest:
    trade_no: str
    new_shares: int | None
    new_price_cents: int | None


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _clean_date(value: str, field: str = "日期") -> str:
    value = (value or "").strip()
    if not DATE_RE.match(value):
        raise LedgerError(f"{field}必须为 YYYY-MM-DD 格式：{value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise LedgerError(f"{field}不是有效日期：{value!r}") from exc
    if parsed.isoformat() != value:
        raise LedgerError(f"{field}必须为规范的 YYYY-MM-DD 格式：{value!r}")
    return value


def _positive_int(
    value: str, field: str, *, line: int | None = None, limit: int = 10**12
) -> int:
    raw = (value or "").strip()
    where = f"第 {line} 行 " if line is not None else ""
    if not UINT_RE.match(raw):
        raise LedgerError(f"{where}{field}必须为正整数：{raw!r}")
    number = int(raw)
    if number <= 0:
        raise LedgerError(f"{where}{field}必须为正整数：{raw!r}")
    if number > limit:
        raise LedgerError(f"{where}{field}超出允许范围（最大 {limit}）")
    return number


def _clean_trade_no(value: str, line: int | None = None) -> str:
    trade_no = (value or "").strip()
    where = f"第 {line} 行 " if line is not None else ""
    if not trade_no:
        raise LedgerError(f"{where}成交号不能为空")
    if len(trade_no) > 64:
        raise LedgerError(f"{where}成交号超过 64 个字符")
    if any(ch.isspace() for ch in trade_no) or any(ch in trade_no for ch in ",;\t"):
        raise LedgerError(f"{where}成交号不能包含空白、逗号或分号：{trade_no!r}")
    return trade_no


def _side(value: str, line: int | None = None) -> str:
    key = (value or "").strip().upper()
    if key not in SIDE_ALIASES:
        where = f"第 {line} 行 " if line is not None else ""
        raise LedgerError(f"{where}买卖方向无法识别：{value!r}（用 BUY/SELL 或 买/卖）")
    return SIDE_ALIASES[key]


def _iter_rows(raw: str):
    text = (raw or "").lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return
    first_line = next((ln for ln in text.split("\n") if ln.strip()), "")
    delimiter = "\t" if first_line.count("\t") > first_line.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    for line_no, row in enumerate(reader, start=1):
        if not any(cell.strip() for cell in row):
            continue
        yield line_no, [cell.strip() for cell in row]


def _looks_like_header(cells: list[str], tokens) -> bool:
    if DATE_RE.match(cells[0]):
        return False
    blob = " ".join(cells).lower()
    return any(token in blob for token in tokens)


def parse_import(raw: str) -> list[dict]:
    """Parse and validate an import payload (file order preserved)."""
    parsed: list[dict] = []
    seen: set[str] = set()
    first = True
    for line_no, cells in _iter_rows(raw):
        if len(cells) < 5:
            raise LedgerError(
                f"第 {line_no} 行需要 5 列：日期,成交号,方向,股数,单价(分)"
            )
        if first:
            first = False
            if _looks_like_header(cells, HEADER_TOKENS):
                continue
        trade_date = _clean_date(cells[0], "成交日期")
        trade_no = _clean_trade_no(cells[1], line_no)
        if trade_no in seen:
            raise LedgerError(f"第 {line_no} 行成交号重复：{trade_no}")
        seen.add(trade_no)
        side = _side(cells[2], line_no)
        shares = _positive_int(cells[3], "股数", line=line_no, limit=SHARE_LIMIT)
        price = _positive_int(cells[4], "单价(分)", line=line_no, limit=PRICE_LIMIT)
        if shares * price > NOTIONAL_LIMIT:
            raise LedgerError(f"第 {line_no} 行成交金额过大")
        parsed.append(
            {
                "trade_date": trade_date,
                "trade_no": trade_no,
                "side": side,
                "shares": shares,
                "price_cents": price,
            }
        )
    if not parsed:
        raise LedgerError("没有可导入的流水行")
    return parsed


def parse_items(raw: str) -> list[ItemRequest]:
    """Parse correction lines: trade_no,new_shares,new_price_cents.

    A blank shares or price keeps the current value.  Both blank is an error.
    """
    items: list[ItemRequest] = []
    seen: set[str] = set()
    first = True
    for line_no, cells in _iter_rows(raw):
        if len(cells) > 3:
            raise LedgerError(
                f"第 {line_no} 行最多 3 列：成交号,新股数,新单价(分)；不改的留空"
            )
        while len(cells) < 3:
            cells.append("")
        if first:
            first = False
            if _looks_like_header(cells, ITEM_HEADER_TOKENS):
                continue
        trade_no = _clean_trade_no(cells[0], line_no)
        if trade_no in seen:
            raise LedgerError(f"第 {line_no} 行成交号在同一批更正里重复：{trade_no}")
        seen.add(trade_no)
        shares_cell = "" if cells[1].strip() in ("", "-", "—") else cells[1]
        price_cell = "" if cells[2].strip() in ("", "-", "—") else cells[2]
        shares = (
            _positive_int(shares_cell, "新股数", line=line_no, limit=SHARE_LIMIT)
            if shares_cell
            else None
        )
        price = (
            _positive_int(price_cell, "新单价(分)", line=line_no, limit=PRICE_LIMIT)
            if price_cell
            else None
        )
        if shares is None and price is None:
            raise LedgerError(f"第 {line_no} 行股数和单价至少填一项")
        items.append(ItemRequest(trade_no, shares, price))
    if not items:
        raise LedgerError("没有可执行的更正行")
    return items


def load_trades(db) -> list[fifo.Trade]:
    rows = db.execute(
        "SELECT trade_no, trade_date, side, shares, price_cents, seq "
        "FROM trades ORDER BY seq"
    ).fetchall()
    return [
        fifo.Trade(
            trade_no=r["trade_no"],
            trade_date=r["trade_date"],
            side=r["side"],
            shares=r["shares"],
            price_cents=r["price_cents"],
            seq=r["seq"],
        )
        for r in rows
    ]


def list_trade_rows(db) -> list[dict]:
    """Trades as stored, with both current and original values for audit."""
    return [
        dict(row)
        for row in db.execute(
            "SELECT * FROM trades ORDER BY seq"
        ).fetchall()
    ]


def load_replay(db) -> fifo.Replay:
    return fifo.replay(load_trades(db))


def insert_parsed_trades(db, parsed: list[dict]) -> int:
    """Insert parsed rows; caller owns the transaction."""
    row = db.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM trades").fetchone()
    next_seq = row["s"]
    now = _now()
    for item in parsed:
        next_seq += 1
        db.execute(
            "INSERT INTO trades (trade_no, trade_date, side, shares, price_cents, "
            "original_shares, original_price_cents, seq, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["trade_no"],
                item["trade_date"],
                item["side"],
                item["shares"],
                item["price_cents"],
                item["shares"],
                item["price_cents"],
                next_seq,
                now,
            ),
        )
    return len(parsed)


def _closed_days(db) -> dict[str, dict]:
    return {
        row["day"]: dict(row)
        for row in db.execute("SELECT * FROM closed_days ORDER BY day").fetchall()
    }


def _last_closed_day(db) -> str | None:
    row = db.execute("SELECT MAX(day) AS day FROM closed_days").fetchone()
    return row["day"] if row and row["day"] else None


def import_csv(db, raw: str, *, replace: bool = False) -> dict:
    """Import trades atomically.  Rejects duplicates and post-closing dates."""
    parsed = parse_import(raw)
    with immediate(db):
        if replace:
            if db.execute("SELECT COUNT(*) AS n FROM closed_days").fetchone()["n"]:
                raise LedgerError("已封账，禁止清空账本")
            for table in (
                "supplement_lines",
                "correction_items",
                "correction_batches",
                "closed_days",
                "closings",
                "trades",
            ):
                db.execute(f"DELETE FROM {table}")

        existing = {
            r["trade_no"] for r in db.execute("SELECT trade_no FROM trades").fetchall()
        }
        for item in parsed:
            if item["trade_no"] in existing:
                raise LedgerError(f"成交号已存在：{item['trade_no']}")

        last_closed = _last_closed_day(db)
        if last_closed:
            early = [
                item["trade_no"]
                for item in parsed
                if item["trade_date"] <= last_closed
            ]
            if early:
                raise LedgerError(
                    "以下成交日期不晚于最近封账日 {}，不能直接导入，请走更正：{}".format(
                        last_closed, ", ".join(early[:5])
                    )
                )

        insert_parsed_trades(db, parsed)
        replay_result = fifo.replay(load_trades(db))
        if replay_result.oversell:
            o = replay_result.oversell
            raise LedgerError(
                "导入后出现超卖，已整批回滚：{} {} 卖出 {} 股，当时仅持有 {} 股".format(
                    o.trade_no, o.trade_date, o.required, o.available
                )
            )
    return {"inserted": len(parsed)}


def close_through(db, cutoff: str, note: str = "") -> dict:
    """Freeze every not-yet-closed trading day up to and including cutoff."""
    cutoff = _clean_date(cutoff, "封账截止日")
    with immediate(db):
        trades = load_trades(db)
        if not trades:
            raise LedgerError("账本为空，无法封账")
        replay_result = fifo.replay(trades)
        if replay_result.oversell:
            o = replay_result.oversell
            raise LedgerError(f"流水存在超卖（{o.trade_no}），无法封账")

        closed = _closed_days(db)
        trade_days = sorted({t.trade_date for t in trades if t.trade_date <= cutoff})
        new_days = [d for d in trade_days if d not in closed]
        if not new_days:
            return {
                "new_days": [],
                "frozen_total_cents": 0,
                "cutoff": cutoff,
            }

        now = _now()
        cursor = db.execute(
            "INSERT INTO closings (cutoff_date, note, created_at) VALUES (?, ?, ?)",
            (cutoff, note, now),
        )
        closing_id = cursor.lastrowid
        frozen_total = 0
        for day in new_days:
            amount = replay_result.day_pnl.get(day, 0)
            frozen_total += amount
            db.execute(
                "INSERT INTO closed_days "
                "(day, closing_id, frozen_pnl_cents, frozen_at) VALUES (?, ?, ?, ?)",
                (day, closing_id, amount, now),
            )
    return {
        "new_days": new_days,
        "frozen_total_cents": frozen_total,
        "cutoff": cutoff,
    }


def _insert_items(db, batch_id: int, rows: list[dict]) -> None:
    for row in rows:
        db.execute(
            "INSERT INTO correction_items (batch_id, trade_no, old_shares, "
            "old_price_cents, new_shares, new_price_cents) VALUES (?, ?, ?, ?, ?, ?)",
            (
                batch_id,
                row["trade_no"],
                row["old_shares"],
                row["old_price_cents"],
                row["new_shares"],
                row["new_price_cents"],
            ),
        )


def apply_correction(db, raw: str, note: str = "") -> dict:
    """Apply a whole correction batch atomically; reject it entirely on oversell."""
    requests = parse_items(raw)
    with immediate(db):
        current = load_trades(db)
        if not current:
            raise LedgerError("账本为空，无法更正")
        by_no = {t.trade_no: t for t in current}

        missing = [r.trade_no for r in requests if r.trade_no not in by_no]
        if missing:
            raise LedgerError("成交号不存在：" + ", ".join(missing))

        request_by_no = {r.trade_no: r for r in requests}
        before = fifo.replay(current)
        corrected: list[fifo.Trade] = []
        resolved: list[dict] = []
        effective = 0
        for trade in current:
            request = request_by_no.get(trade.trade_no)
            if request is None:
                corrected.append(trade)
                continue
            new_shares = request.new_shares or trade.shares
            new_price = request.new_price_cents or trade.price_cents
            if new_shares != trade.shares or new_price != trade.price_cents:
                effective += 1
            corrected.append(
                fifo.Trade(
                    trade_no=trade.trade_no,
                    trade_date=trade.trade_date,
                    side=trade.side,
                    shares=new_shares,
                    price_cents=new_price,
                    seq=trade.seq,
                )
            )
            resolved.append(
                {
                    "trade_no": trade.trade_no,
                    "old_shares": trade.shares,
                    "old_price_cents": trade.price_cents,
                    "new_shares": new_shares,
                    "new_price_cents": new_price,
                }
            )
        if effective == 0:
            raise LedgerError("本批更正没有改变任何股数或单价")

        after = fifo.replay(corrected)
        closed = _closed_days(db)
        now = _now()

        insert_batch = (
            "INSERT INTO correction_batches (status, note, created_at, input_text, "
            "first_oversell_trade_no, first_oversell_date, first_oversell_required, "
            "first_oversell_available, reject_reason, total_supplement_cents, "
            "closed_day_count, before_sales_json, after_sales_json, "
            "before_lots_json, after_lots_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        snapshots = (
            _json_sales(before),
            _json_sales(after),
            _json_lots(before),
            _json_lots(after),
        )

        if after.oversell:
            o = after.oversell
            reason = "首笔超卖 {}（{}）：卖出 {} 股，当时仅持有 {} 股".format(
                o.trade_no, o.trade_date, o.required, o.available
            )
            cursor = db.execute(
                insert_batch,
                (
                    "rejected",
                    note,
                    now,
                    raw,
                    o.trade_no,
                    o.trade_date,
                    o.required,
                    o.available,
                    reason,
                    0,
                    len(closed),
                    *snapshots,
                ),
            )
            batch_id = cursor.lastrowid
            _insert_items(db, batch_id, resolved)
            return {
                "status": "rejected",
                "batch_id": batch_id,
                "oversell": {
                    "trade_no": o.trade_no,
                    "trade_date": o.trade_date,
                    "required": o.required,
                    "available": o.available,
                },
                "reason": reason,
                "total_supplement_cents": 0,
                "supplement_lines": [],
            }

        supplement_lines = []
        total_supplement = 0
        for day in sorted(closed):
            before_pnl = before.day_pnl.get(day, 0)
            after_pnl = after.day_pnl.get(day, 0)
            delta = after_pnl - before_pnl
            total_supplement += delta
            supplement_lines.append((day, before_pnl, after_pnl, delta))

        cursor = db.execute(
            insert_batch,
            (
                "applied",
                note,
                now,
                raw,
                None,
                None,
                None,
                None,
                None,
                total_supplement,
                len(closed),
                *snapshots,
            ),
        )
        batch_id = cursor.lastrowid
        _insert_items(db, batch_id, resolved)
        for row in resolved:
            db.execute(
                "UPDATE trades SET shares = ?, price_cents = ? WHERE trade_no = ?",
                (row["new_shares"], row["new_price_cents"], row["trade_no"]),
            )
        for day, before_pnl, after_pnl, delta in supplement_lines:
            db.execute(
                "INSERT INTO supplement_lines "
                "(batch_id, day, before_pnl_cents, after_pnl_cents, delta_cents) "
                "VALUES (?, ?, ?, ?, ?)",
                (batch_id, day, before_pnl, after_pnl, delta),
            )
    return {
        "status": "applied",
        "batch_id": batch_id,
        "oversell": None,
        "reason": None,
        "total_supplement_cents": total_supplement,
        "supplement_lines": [
            {
                "day": d,
                "before_pnl_cents": b,
                "after_pnl_cents": a,
                "delta_cents": delta,
            }
            for d, b, a, delta in supplement_lines
        ],
    }


def _json_sales(replay_result: fifo.Replay) -> str:
    return json.dumps([asdict(s) for s in replay_result.sales], ensure_ascii=False)


def _json_lots(replay_result: fifo.Replay) -> str:
    return json.dumps(replay_result.open_lots, ensure_ascii=False)


def _nonneg_int(
    value: str, field: str, *, limit: int = 10**12, line: int | None = None
) -> int:
    raw = (value or "").strip()
    where = f"第 {line} 行 " if line is not None else ""
    if not UINT_RE.match(raw):
        raise LedgerError(f"{where}{field}必须为不小于 0 的整数：{raw!r}")
    number = int(raw)
    if number > limit:
        raise LedgerError(f"{where}{field}超出允许范围（最大 {limit}）")
    return number


def register_split(db, form: dict) -> int:
    """Register one reverse-split notice plus the broker receipt.

    Only the notice and the receipt are stored.  The receivable side is
    recomputed from the live FIFO book on every read, so corrections dated
    before the effective date are reflected without rewriting the receipt.
    """
    effective_date = _clean_date(form.get("effective_date", ""), "生效日")
    ratio_raw = (form.get("ratio_old", "") or "").strip()
    if not UINT_RE.match(ratio_raw):
        raise LedgerError(f"并股比例必须为正整数：{ratio_raw!r}")
    ratio_old = int(ratio_raw)
    if ratio_old < 2:
        raise LedgerError("并股比例必须大于 1（几股并一股）")
    if ratio_old > SHARE_LIMIT:
        raise LedgerError(f"并股比例超出允许范围（最大 {SHARE_LIMIT}）")
    compensation = _nonneg_int(
        form.get("compensation_price_cents", ""),
        "补偿价(分/新股)",
        limit=PRICE_LIMIT,
    )
    receipt_shares = _nonneg_int(
        form.get("receipt_shares", ""), "实收股数", limit=SHARE_LIMIT
    )
    receipt_cash = _nonneg_int(
        form.get("receipt_cash_cents", ""), "实收现金(分)", limit=NOTIONAL_LIMIT
    )
    note = (form.get("note", "") or "").strip()
    if len(note) > 200:
        raise LedgerError("备注超过 200 个字符")

    with immediate(db):
        cursor = db.execute(
            "INSERT INTO split_notices (effective_date, ratio_old, "
            "compensation_price_cents, receipt_shares, receipt_cash_cents, "
            "note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                effective_date,
                ratio_old,
                compensation,
                receipt_shares,
                receipt_cash,
                note,
                _now(),
            ),
        )
        notice_id = cursor.lastrowid
    return notice_id


def _split_view(db, notice: dict) -> dict:
    projection = splits.project(
        load_trades(db),
        notice["effective_date"],
        notice["ratio_old"],
        notice["compensation_price_cents"],
    )
    return {
        "notice": notice,
        "projection": projection,
        "diff_shares": notice["receipt_shares"] - projection.whole_new_shares,
        "diff_cash_cents": notice["receipt_cash_cents"] - projection.expected_cash_cents,
    }


def list_splits(db) -> list[dict]:
    rows = db.execute("SELECT * FROM split_notices ORDER BY id DESC").fetchall()
    return [_split_view(db, dict(row)) for row in rows]


def split_detail(db, notice_id: int) -> dict:
    row = db.execute(
        "SELECT * FROM split_notices WHERE id = ?", (notice_id,)
    ).fetchone()
    if row is None:
        raise LedgerError("并股通知不存在")
    return _split_view(db, dict(row))


def dashboard_state(db) -> dict:
    trades = load_trades(db)
    replay_result = fifo.replay(trades)
    closed = _closed_days(db)

    supplement_by_day: dict[str, int] = {}
    for row in db.execute(
        "SELECT day, SUM(delta_cents) AS total FROM supplement_lines GROUP BY day"
    ):
        supplement_by_day[row["day"]] = row["total"] or 0

    all_days = sorted({t.trade_date for t in trades})
    days = []
    for day in all_days:
        current = replay_result.day_pnl.get(day, 0)
        freeze = closed.get(day)
        supplement = supplement_by_day.get(day, 0)
        frozen = freeze["frozen_pnl_cents"] if freeze else None
        reconciled = frozen + supplement if freeze else None
        days.append(
            {
                "day": day,
                "current_pnl_cents": current,
                "frozen_pnl_cents": frozen,
                "supplement_cents": supplement,
                "reconciled_pnl_cents": reconciled,
                "reconciled_diff_cents": (current - reconciled) if freeze else None,
                "status": "closed" if freeze else "open",
            }
        )

    closings = [
        dict(row)
        for row in db.execute(
            "SELECT c.*, "
            "  (SELECT COUNT(*) FROM closed_days d WHERE d.closing_id = c.id) AS day_count, "
            "  (SELECT COALESCE(SUM(frozen_pnl_cents), 0) FROM closed_days d "
            "     WHERE d.closing_id = c.id) AS frozen_total_cents "
            "FROM closings c ORDER BY c.id DESC"
        ).fetchall()
    ]

    batches = [
        dict(row)
        for row in db.execute(
            "SELECT b.*, "
            "  (SELECT COUNT(*) FROM correction_items i WHERE i.batch_id = b.id) AS item_count, "
            "  (SELECT COUNT(*) FROM supplement_lines s WHERE s.batch_id = b.id) AS line_count, "
            "  (SELECT COUNT(*) FROM supplement_lines s WHERE s.batch_id = b.id "
            "      AND s.delta_cents <> 0) AS changed_day_count "
            "FROM correction_batches b ORDER BY b.id DESC"
        ).fetchall()
    ]

    frozen_total = sum(row["frozen_pnl_cents"] for row in closed.values())
    current_total = replay_result.total_pnl_cents
    supplement_total = sum(supplement_by_day.values())
    closed_current_total = sum(
        replay_result.day_pnl.get(day, 0) for day in closed
    )
    open_current_total = current_total - closed_current_total

    return {
        "trades": list_trade_rows(db),
        "replay": replay_result,
        "days": days,
        "closed": closed,
        "closings": closings,
        "batches": batches,
        "closed_count": len(closed),
        "open_days": [d["day"] for d in days if d["status"] == "open"],
        "frozen_total_cents": frozen_total,
        "current_total_cents": current_total,
        "supplement_total_cents": supplement_total,
        "closed_current_total_cents": closed_current_total,
        "open_current_total_cents": open_current_total,
        "last_closed_day": _last_closed_day(db),
        "suggested_cutoff": all_days[-1] if all_days else "",
    }


def batch_detail(db, batch_id: int) -> dict:
    batch = db.execute(
        "SELECT * FROM correction_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if batch is None:
        raise LedgerError("更正批次不存在")
    items = [
        dict(row)
        for row in db.execute(
            "SELECT * FROM correction_items WHERE batch_id = ? ORDER BY id",
            (batch_id,),
        ).fetchall()
    ]
    lines = [
        dict(row)
        for row in db.execute(
            "SELECT s.*, d.frozen_pnl_cents FROM supplement_lines s "
            "LEFT JOIN closed_days d ON d.day = s.day "
            "WHERE s.batch_id = ? ORDER BY s.day",
            (batch_id,),
        ).fetchall()
    ]
    before_sales = json.loads(batch["before_sales_json"] or "[]")
    after_sales = json.loads(batch["after_sales_json"] or "[]")
    after_by_no = {s["trade_no"]: s for s in after_sales}
    before_nos = {s["trade_no"] for s in before_sales}

    sale_diffs = []
    for sale in before_sales:
        other = after_by_no.get(sale["trade_no"])
        if other is None:
            sale_diffs.append(
                {
                    "trade_no": sale["trade_no"],
                    "trade_date": sale["trade_date"],
                    "before_pnl_cents": sale["pnl_cents"],
                    "after_pnl_cents": None,
                    "delta_cents": None,
                }
            )
        elif other["pnl_cents"] != sale["pnl_cents"]:
            sale_diffs.append(
                {
                    "trade_no": sale["trade_no"],
                    "trade_date": sale["trade_date"],
                    "before_pnl_cents": sale["pnl_cents"],
                    "after_pnl_cents": other["pnl_cents"],
                    "delta_cents": other["pnl_cents"] - sale["pnl_cents"],
                }
            )
    for sale in after_sales:
        if sale["trade_no"] not in before_nos:
            sale_diffs.append(
                {
                    "trade_no": sale["trade_no"],
                    "trade_date": sale["trade_date"],
                    "before_pnl_cents": None,
                    "after_pnl_cents": sale["pnl_cents"],
                    "delta_cents": None,
                }
            )

    return {
        "batch": dict(batch),
        "items": items,
        "lines": lines,
        "sale_diffs": sale_diffs,
        "before_lots": json.loads(batch["before_lots_json"] or "[]"),
        "after_lots": json.loads(batch["after_lots_json"] or "[]"),
        "net_delta_cents": sum(line["delta_cents"] for line in lines),
        "changed_day_count": sum(1 for line in lines if line["delta_cents"] != 0),
    }


def day_detail(db, day: str) -> dict:
    day = _clean_date(day, "日期")
    closed = db.execute("SELECT * FROM closed_days WHERE day = ?", (day,)).fetchone()
    if closed is None:
        raise LedgerError(f"{day} 尚未封账")
    replay_result = load_replay(db)
    lines = [
        dict(row)
        for row in db.execute(
            "SELECT s.*, b.created_at AS batch_created_at, b.note AS batch_note, "
            "       b.status AS batch_status "
            "FROM supplement_lines s JOIN correction_batches b ON b.id = s.batch_id "
            "WHERE s.day = ? ORDER BY s.batch_id",
            (day,),
        ).fetchall()
    ]
    supplement = sum(line["delta_cents"] for line in lines)
    current = replay_result.day_pnl.get(day, 0)
    return {
        "day": day,
        "closed": dict(closed),
        "current_pnl_cents": current,
        "supplement_cents": supplement,
        "reconciled_pnl_cents": closed["frozen_pnl_cents"] + supplement,
        "diff_cents": current - (closed["frozen_pnl_cents"] + supplement),
        "lines": lines,
        "sales": [s for s in replay_result.sales if s.trade_date == day],
    }
