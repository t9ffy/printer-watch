"""Склад картриджей, установки и оценка остатка по страницам."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import yaml

from . import db


class InventoryError(RuntimeError):
    pass


def load_catalog(conn: sqlite3.Connection, path: Path) -> int:
    if not path.exists():
        return 0
    data = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    items = data.get("cartridges") or []
    count = 0
    now = db.utc_now_iso()
    with conn:
        for item in items:
            model = str(item.get("model", "")).strip()
            if not model:
                continue
            conn.execute(
                """
                INSERT INTO cartridges(model, kind, color, yield_pages, stock_qty,
                                        min_stock, notes, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model) DO NOTHING
                """,
                (
                    model,
                    str(item.get("kind", "toner")),
                    str(item.get("color", "black")),
                    int(item.get("yield_pages", 0)),
                    int(item.get("stock_qty", 0)),
                    int(item.get("min_stock", 0)),
                    str(item.get("notes", "")),
                    now,
                    now,
                ),
            )
            count += 1
    return count


def list_cartridges(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM cartridges ORDER BY model"))


def find_cartridge(conn: sqlite3.Connection, model: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM cartridges WHERE model=? COLLATE NOCASE", (model.strip(),)
    ).fetchone()


def ensure_cartridge(
    conn: sqlite3.Connection,
    model: str,
    *,
    color: str = "black",
    kind: str = "toner",
    yield_pages: int = 0,
    min_stock: int = 0,
) -> sqlite3.Row:
    model = model.strip()
    if not model:
        raise InventoryError("Не указана модель картриджа")
    row = find_cartridge(conn, model)
    if row:
        return row
    now = db.utc_now_iso()
    with conn:
        conn.execute(
            "INSERT INTO cartridges(model, kind, color, yield_pages, stock_qty, min_stock, "
            "notes, created_at, updated_at) VALUES(?, ?, ?, ?, 0, ?, '', ?, ?)",
            (model, kind, color, yield_pages, min_stock, now, now),
        )
    row = find_cartridge(conn, model)
    assert row is not None
    return row


def add_stock(
    conn: sqlite3.Connection,
    model: str,
    qty: int,
    *,
    reason: str = "purchase",
    note: str = "",
    create: bool = True,
) -> sqlite3.Row:
    if qty == 0:
        raise InventoryError("Количество не может быть нулевым")
    cartridge = find_cartridge(conn, model)
    if not cartridge:
        if not create:
            raise InventoryError(f"Картридж {model} не найден в каталоге")
        cartridge = ensure_cartridge(conn, model)
    new_qty = int(cartridge["stock_qty"]) + qty
    if new_qty < 0:
        raise InventoryError(
            f"На складе только {cartridge['stock_qty']} шт. {cartridge['model']}"
        )
    now = db.utc_now_iso()
    with conn:
        conn.execute(
            "UPDATE cartridges SET stock_qty=?, updated_at=? WHERE id=?",
            (new_qty, now, cartridge["id"]),
        )
        conn.execute(
            "INSERT INTO stock_moves(cartridge_id, ts, qty, reason, note) "
            "VALUES(?, ?, ?, ?, ?)",
            (cartridge["id"], now, qty, reason, note),
        )
    return find_cartridge(conn, model)  # type: ignore[return-value]


def set_stock(
    conn: sqlite3.Connection, model: str, qty: int, note: str = ""
) -> sqlite3.Row:
    if qty < 0:
        raise InventoryError("Остаток не может быть отрицательным")
    cartridge = find_cartridge(conn, model)
    if not cartridge:
        raise InventoryError(f"Картридж {model} не найден в каталоге")
    delta = qty - int(cartridge["stock_qty"])
    if delta == 0:
        return cartridge
    now = db.utc_now_iso()
    with conn:
        conn.execute(
            "UPDATE cartridges SET stock_qty=?, updated_at=? WHERE id=?",
            (qty, now, cartridge["id"]),
        )
        conn.execute(
            "INSERT INTO stock_moves(cartridge_id, ts, qty, reason, note) "
            "VALUES(?, ?, ?, 'inventory', ?)",
            (cartridge["id"], now, delta, note or "инвентаризация"),
        )
    return find_cartridge(conn, model)  # type: ignore[return-value]


def set_stock_many(
    conn: sqlite3.Connection, quantities: dict[str, int], note: str = "веб-страница"
) -> list[sqlite3.Row]:
    """Атомарно выставить остатки по нескольким моделям (страница склада)."""
    if not quantities:
        return []
    now = db.utc_now_iso()
    with conn:
        for model, qty in quantities.items():
            if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
                raise InventoryError(f"Некорректный остаток для {model}: {qty}")
            cartridge = find_cartridge(conn, model)
            if not cartridge:
                raise InventoryError(f"Картридж {model} не найден в каталоге")
            delta = qty - int(cartridge["stock_qty"])
            if delta == 0:
                continue
            conn.execute(
                "UPDATE cartridges SET stock_qty=?, updated_at=? WHERE id=?",
                (qty, now, cartridge["id"]),
            )
            conn.execute(
                "INSERT INTO stock_moves(cartridge_id, ts, qty, reason, note) "
                "VALUES(?, ?, ?, 'inventory', ?)",
                (cartridge["id"], now, delta, note),
            )
    updated: list[sqlite3.Row] = []
    for model in quantities:
        row = find_cartridge(conn, model)
        if row:
            updated.append(row)
    return updated


def current_pages(conn: sqlite3.Connection, printer_id: int) -> int | None:
    snapshot = db.latest_snapshot(conn, printer_id)
    if snapshot and snapshot["page_count"] is not None:
        return int(snapshot["page_count"])
    return None


def open_install(
    conn: sqlite3.Connection, printer_id: int, color: str | None = None
) -> sqlite3.Row | None:
    if color:
        return conn.execute(
            "SELECT * FROM installs WHERE printer_id=? AND color=? AND removed_at IS NULL "
            "ORDER BY id DESC LIMIT 1",
            (printer_id, color),
        ).fetchone()
    return conn.execute(
        "SELECT * FROM installs WHERE printer_id=? AND removed_at IS NULL "
        "ORDER BY id DESC LIMIT 1",
        (printer_id,),
    ).fetchone()


def seed_install(
    conn: sqlite3.Connection,
    printer: sqlite3.Row,
    model: str,
    *,
    color: str = "black",
    notes: str = "первичная ревизия",
) -> bool:
    """Зафиксировать уже установленный картридж без движения склада."""
    cartridge = find_cartridge(conn, model)
    if not cartridge:
        cartridge = ensure_cartridge(conn, model, color=color)
    use_color = (color or cartridge["color"] or "black").lower()
    history = conn.execute(
        "SELECT 1 FROM installs WHERE printer_id=? AND color=? LIMIT 1",
        (printer["id"], use_color),
    ).fetchone()
    if history:
        return False
    now = db.utc_now_iso()
    with conn:
        conn.execute(
            "INSERT INTO installs(printer_id, cartridge_id, model, color, installed_at, "
            "pages_at_install, notes) VALUES(?, ?, ?, ?, ?, NULL, ?)",
            (
                printer["id"],
                cartridge["id"],
                cartridge["model"],
                use_color,
                now,
                notes,
            ),
        )
    return True


def install(
    conn: sqlite3.Connection,
    printer: sqlite3.Row,
    model: str,
    *,
    color: str | None = None,
    installed_at: str | None = None,
    consume_stock: bool = True,
    notes: str = "",
) -> sqlite3.Row:
    cartridge = find_cartridge(conn, model)
    if not cartridge:
        raise InventoryError(
            f"Картридж {model} не найден в каталоге. Добавьте его: "
            f'printerwatch stock add "{model}" 1'
        )
    use_color = (color or cartridge["color"] or "black").lower()
    if open_install(conn, int(printer["id"]), use_color):
        raise InventoryError(
            f"На принтере {printer['ip']} уже установлен {use_color}-картридж. "
            "Используйте replace."
        )
    if consume_stock and int(cartridge["stock_qty"]) <= 0:
        raise InventoryError(
            f"На складе нет {cartridge['model']}. Пополните склад или укажите --no-stock."
        )
    pages = current_pages(conn, int(printer["id"]))
    now = db.utc_now_iso()
    install_ts = installed_at or now
    with conn:
        cur = conn.execute(
            "INSERT INTO installs(printer_id, cartridge_id, model, color, installed_at, "
            "pages_at_install, notes) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                printer["id"],
                cartridge["id"],
                cartridge["model"],
                use_color,
                install_ts,
                pages,
                notes,
            ),
        )
        install_id = int(cur.lastrowid)
        if consume_stock:
            changed = conn.execute(
                "UPDATE cartridges SET stock_qty=stock_qty-1, updated_at=? "
                "WHERE id=? AND stock_qty > 0",
                (now, cartridge["id"]),
            )
            if changed.rowcount == 0:
                raise InventoryError(f"На складе закончился {cartridge['model']}")
            conn.execute(
                "INSERT INTO stock_moves(cartridge_id, ts, qty, reason, printer_id, "
                "install_id, note) VALUES(?, ?, -1, 'install', ?, ?, ?)",
                (
                    cartridge["id"],
                    now,
                    printer["id"],
                    install_id,
                    f"установлен в {printer['ip']}",
                ),
            )
    return conn.execute("SELECT * FROM installs WHERE id=?", (install_id,)).fetchone()  # type: ignore[return-value]


def replace(
    conn: sqlite3.Connection,
    printer: sqlite3.Row,
    model: str,
    *,
    color: str | None = None,
    consume_stock: bool = True,
    notes: str = "",
) -> tuple[sqlite3.Row, sqlite3.Row]:
    cartridge = find_cartridge(conn, model)
    if not cartridge:
        raise InventoryError(
            f"Картридж {model} не найден в каталоге. Добавьте его: "
            f'printerwatch stock add "{model}" 1'
        )
    use_color = (color or cartridge["color"] or "black").lower()
    old = open_install(conn, int(printer["id"]), use_color)
    if not old:
        raise InventoryError(
            f"На принтере {printer['ip']} нет открытой установки для {use_color}. "
            "Используйте install."
        )
    if consume_stock and int(cartridge["stock_qty"]) <= 0:
        raise InventoryError(
            f"На складе нет {cartridge['model']}. Пополните склад или укажите --no-stock."
        )
    pages = current_pages(conn, int(printer["id"]))
    now = db.utc_now_iso()
    with conn:
        conn.execute(
            "UPDATE installs SET removed_at=?, pages_at_remove=? WHERE id=?",
            (now, pages, old["id"]),
        )
        cur = conn.execute(
            "INSERT INTO installs(printer_id, cartridge_id, model, color, installed_at, "
            "pages_at_install, notes) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                printer["id"],
                cartridge["id"],
                cartridge["model"],
                use_color,
                now,
                pages,
                notes,
            ),
        )
        new_id = int(cur.lastrowid)
        if consume_stock:
            changed = conn.execute(
                "UPDATE cartridges SET stock_qty=stock_qty-1, updated_at=? "
                "WHERE id=? AND stock_qty > 0",
                (now, cartridge["id"]),
            )
            if changed.rowcount == 0:
                raise InventoryError(f"На складе закончился {cartridge['model']}")
            conn.execute(
                "INSERT INTO stock_moves(cartridge_id, ts, qty, reason, printer_id, "
                "install_id, note) VALUES(?, ?, -1, 'replace', ?, ?, ?)",
                (
                    cartridge["id"],
                    now,
                    printer["id"],
                    new_id,
                    f"замена в {printer['ip']}",
                ),
            )
    closed = conn.execute("SELECT * FROM installs WHERE id=?", (old["id"],)).fetchone()
    new = conn.execute("SELECT * FROM installs WHERE id=?", (new_id,)).fetchone()
    return closed, new  # type: ignore[return-value]


def estimate(install_row: Any, pages_now: int | None, cartridge: Any) -> dict[str, Any]:
    yield_pages = int(cartridge["yield_pages"]) if cartridge else 0
    pages_at = install_row["pages_at_install"] if install_row else None
    used = None
    remaining = None
    percent = None
    if pages_now is not None and pages_at is not None:
        used = max(0, pages_now - int(pages_at))
        if yield_pages > 0:
            remaining = max(0, yield_pages - used)
            percent = round(remaining * 100.0 / yield_pages, 1)
    return {
        "yield_pages": yield_pages,
        "pages_used": used,
        "pages_remaining": remaining,
        "percent_remaining": percent,
    }


def printer_installs(
    conn: sqlite3.Connection, printer_id: int, open_only: bool = True
) -> list[dict[str, Any]]:
    sql = (
        "SELECT i.*, c.yield_pages, c.stock_qty, c.min_stock "
        "FROM installs i LEFT JOIN cartridges c ON c.id=i.cartridge_id "
        "WHERE i.printer_id=?"
    )
    params: list[Any] = [printer_id]
    if open_only:
        sql += " AND i.removed_at IS NULL"
    sql += " ORDER BY i.installed_at DESC, i.id DESC"
    pages = current_pages(conn, printer_id)
    result: list[dict[str, Any]] = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item.update(estimate(row, pages, row))
        result.append(item)
    return result


# Картриджи, которые ставятся в цветные принтеры (включая чёрный картридж
# цветного аппарата). Список расширяемый: новые семейства добавлять сюда.
COLOR_FAMILIES = ("C822", "TK-5230", "TK-5240", "TK-5250")


def is_color_cartridge(model: str) -> bool:
    return str(model).upper().startswith(COLOR_FAMILIES)


def stock_report(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT c.*,
               (SELECT COUNT(*) FROM installs i
                 WHERE i.cartridge_id=c.id AND i.removed_at IS NULL) AS installed,
               (SELECT MAX(ts) FROM stock_moves m WHERE m.cartridge_id=c.id) AS last_move
        FROM cartridges c ORDER BY c.model
        """
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["group"] = "color" if is_color_cartridge(item["model"]) else "mono"
        result.append(item)
    return result


def stock_moves(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT m.*, c.model, p.ip AS printer_ip
            FROM stock_moves m
            JOIN cartridges c ON c.id=m.cartridge_id
            LEFT JOIN printers p ON p.id=m.printer_id
            ORDER BY m.ts DESC, m.id DESC LIMIT ?
            """,
            (limit,),
        )
    )
