#!/usr/bin/env python3
"""补判分页演示数据播种脚本（可重复执行）。

在指定 SQLite 库中重建两张演示卡：
- DEMO1：路线 31→32→31→33→34→35，5 条指卡骨干读数 + 1200 条站点备份
  （其中约 986 条可补第 3 站次，产生 33 页建议），用于大批备份翻页演示。
- DEMO2：路线 31→32→31→33，指卡缺第二个 31，1 条可用备份，
  用于“补录指卡 -> 旧选择失效 -> 重新核对 -> 纯指卡确认”的交错演示。

用法（本机 venv）：
    DATABASE_PATH=/workspace/data/judging.db \\
        /tmp/judging-venv/bin/python scripts/seed_demo.py
Docker Compose 环境（沿用 judging-data 卷）：
    docker compose up --build -d
    docker compose exec judging python scripts/seed_demo.py
"""
from __future__ import annotations

import argparse
import os
import random
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from app import create_app  # noqa: E402
from app.db import get_db  # noqa: E402

DEMO1 = "DEMO1"
DEMO2 = "DEMO2"
DEMO_ROUTE = ["31", "32", "31", "33", "34", "35"]
DEMO2_ROUTE = ["31", "32", "31", "33"]


def reset_demo(db) -> None:
    for card in (DEMO1, DEMO2):
        db.execute("DELETE FROM review_snapshot WHERE card_no = ?", (card,))
        db.execute("DELETE FROM adjudication_log WHERE card_no = ?", (card,))
        db.execute("DELETE FROM verdict WHERE card_no = ?", (card,))
        db.execute("DELETE FROM reading WHERE card_no = ?", (card,))
        db.execute("DELETE FROM card WHERE card_no = ?", (card,))
    db.execute("DELETE FROM course_control")
    db.commit()


def set_route(db, route: list[str]) -> None:
    db.executemany(
        "INSERT INTO course_control (position, station) VALUES (?, ?)",
        list(enumerate(route, start=1)),
    )
    db.commit()


def add_readings(db, card_no: str, source: str, rows: list[tuple[str, int]]) -> int:
    for seq, (station, seconds) in enumerate(rows, start=1):
        db.execute(
            "INSERT INTO reading (card_no, source, seq_no, station, seconds) "
            "VALUES (?, ?, ?, ?, ?)",
            (card_no, source, seq, station, seconds),
        )
    db.commit()
    return len(rows)


def seed_demo1(db) -> None:
    db.execute("INSERT INTO card (card_no) VALUES (?)", (DEMO1,))
    # 指卡骨干：第 1/2/4/5/6 站次齐备，第 3 站次（第二个 31）缺失
    cards = [
        ("31", 10), ("32", 20), ("33", 60), ("34", 70), ("35", 80),
    ]
    add_readings(db, DEMO1, "card", cards)

    rng = random.Random(20261202)
    backups: list[tuple[str, int]] = []
    for seq in range(1, 1201):
        bucket = seq % 10
        if bucket < 8:
            # 秒数 21..58：严格落在补第 3 站次的时间窗 (20, 60) 内 -> 可用
            backups.append(("31", rng.randint(21, 58)))
        elif bucket == 8:
            # 时间窗外观测：过早 / 过晚 / 与邻站同秒附近
            backups.append(("31", rng.choice([5, 8, 65, 120, 40])))
        else:
            # 站号不匹配缺口的干扰备份
            backups.append((rng.choice(["32", "33", "99"]), rng.randint(0, 200)))
    n_backup = add_readings(db, DEMO1, "backup", backups)
    print(f"[{DEMO1}] 路线 {' '.join(DEMO_ROUTE)}；指卡 {len(cards)} 条；"
          f"站点备份 {n_backup} 条（近千个可用建议，约 33 页）")


def seed_demo2(db) -> None:
    # 路线是全局的，DEMO2 与 DEMO1 共用 6 站路线；指卡覆盖除第 3 站次外的各站，
    # 一条 31@55 备份正好补第 3 站次。随后补录指卡 31@40 即可让指卡整条凑齐。
    db.execute("INSERT INTO card (card_no) VALUES (?)", (DEMO2,))
    cards = [
        ("31", 10), ("32", 20), ("33", 60), ("34", 70), ("35", 80),
    ]
    add_readings(db, DEMO2, "card", cards)
    add_readings(db, DEMO2, "backup", [("31", 55)])  # 补第 3 站次（时间窗 20<t<60）
    print(f"[{DEMO2}] 共用路线 {' '.join(DEMO_ROUTE)}；指卡 5 条；站点备份 1 条"
          "（备份 #1 站31@55 可补第 3 站次；随后补录指卡 31@40 可使指卡凑齐）")


def main() -> int:
    parser = argparse.ArgumentParser(description="播种补判分页演示数据")
    parser.add_argument("--db", default=os.environ.get(
        "DATABASE_PATH", os.path.join(REPO_ROOT, "data", "judging.db")),
        help="SQLite 路径（默认 $DATABASE_PATH 或仓库 data/judging.db）")
    parser.add_argument("--keep-route", action="store_true",
                        help="不重置路线（默认写入演示路线）")
    args = parser.parse_args()

    app = create_app(db_path=os.path.abspath(args.db))
    with app.app_context():
        db = get_db()
        reset_demo(db)
        if not args.keep_route:
            set_route(db, DEMO_ROUTE)
        seed_demo1(db)
        seed_demo2(db)
        total = db.execute(
            "SELECT COUNT(*) c FROM reading WHERE card_no IN (?, ?)",
            (DEMO1, DEMO2)).fetchone()["c"]
    print(f"播种完成：{args.db}（演示读数共 {total} 条）")
    print("打开补判页：")
    print(f"  http://127.0.0.1:8000/cards/{DEMO1}   # 大批备份分页")
    print(f"  http://127.0.0.1:8000/cards/{DEMO2}   # 补录/确认交错")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
