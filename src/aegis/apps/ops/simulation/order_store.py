import sqlite3

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4


DB_PATH = Path("data") / "orders.sqlite3"


OrderStatus = Literal["pending", "completed"]


@dataclass(frozen=True)
class Order:
    order_id: UUID
    task_id: UUID
    sku: str
    quantity: int
    status: OrderStatus

def init_order_db() -> None:
    DB_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL UNIQUE,
                sku TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK(quantity > 0),
                status TEXT NOT NULL
                    CHECK(status IN ('pending', 'completed'))
            )
        """)
        
def create_order(sku: str, quantity: int) -> Order:
    """创建一笔待处理的业务订单。"""

    if not isinstance(sku, str) or not sku.strip():
        raise ValueError("SKU must not be empty")

    if type(quantity) is not int or quantity <= 0:
        raise ValueError("Quantity must be a positive integer")

    order = Order(
        order_id=uuid4(),
        task_id=uuid4(),
        sku=sku.strip(),
        quantity=quantity,
        status="pending",
    )

    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.execute(
            """
            INSERT INTO orders (
                order_id,
                task_id,
                sku,
                quantity,
                status
            ) VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(order.order_id),
                str(order.task_id),
                order.sku,
                order.quantity,
                order.status,
            ),
        )

    return order

def _row_to_order(row: sqlite3.Row) -> Order:
    """将数据库记录还原为业务订单对象。"""

    return Order(
        order_id=UUID(row["order_id"]),
        task_id=UUID(row["task_id"]),
        sku=row["sku"],
        quantity=row["quantity"],
        status=row["status"],
    )
    
def get_order(order_id: UUID) -> Order | None:
    """根据订单编号查询业务订单。"""

    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            """
            SELECT order_id, task_id, sku, quantity, status
            FROM orders
            WHERE order_id = ?
            """,
            (str(order_id),),
        ).fetchone()

    if row is None:
        return None

    return _row_to_order(row)

def complete_order_by_task_id(
    task_id: UUID,
) -> Order | None:
    """根据已完成的任务编号更新订单状态。"""

    with closing(sqlite3.connect(DB_PATH)) as conn, conn:
        conn.row_factory = sqlite3.Row

        conn.execute(
            """
            UPDATE orders
            SET status = 'completed'
            WHERE task_id = ?
              AND status = 'pending'
            """,
            (str(task_id),),
        )

        row = conn.execute(
            """
            SELECT order_id, task_id, sku, quantity, status
            FROM orders
            WHERE task_id = ?
            """,
            (str(task_id),),
        ).fetchone()

    if row is None:
        return None

    return _row_to_order(row)