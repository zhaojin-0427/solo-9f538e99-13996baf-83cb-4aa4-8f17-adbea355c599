import hashlib
import json
import secrets
import sqlite3
from functools import wraps

from flask import (
    Blueprint, abort, flash, g, jsonify, redirect, render_template,
    request, session, url_for,
)

from .db import get_db
from .matching import (
    PAGE_SIZE, finger_only_match, full_assignment, skipped_readings,
    suggestions_page,
)

bp = Blueprint("main", __name__)

ROLES = {"reader": "读卡员", "referee": "裁判"}


def current_role() -> str:
    return session.get("role", "reader")


def referee_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_role() != "referee":
            flash("该操作仅限裁判：请先在右上角切换到“裁判”身份。", "error")
            return redirect(url_for("main.card_detail", card_no=kwargs.get("card_no")))
        return view(*args, **kwargs)
    return wrapped


# ---------- 小工具 ----------

def get_route() -> list[str]:
    return [r["station"] for r in get_db()
            .execute("SELECT station FROM course_control ORDER BY position").fetchall()]


def get_card(card_no: str):
    card = get_db().execute("SELECT * FROM card WHERE card_no = ?", (card_no,)).fetchone()
    if card is None:
        abort(404)
    return card


def get_readings(card_no: str, source: str) -> list[dict]:
    rows = get_db().execute(
        "SELECT * FROM reading WHERE card_no = ? AND source = ? ORDER BY seq_no",
        (card_no, source),
    ).fetchall()
    return [dict(r) for r in rows]


def get_verdict(card_no: str):
    return get_db().execute(
        "SELECT * FROM verdict WHERE card_no = ?", (card_no,)
    ).fetchone()


def parse_int(value: str, field: str) -> int:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field}必须是整数")
    if n < 0:
        raise ValueError(f"{field}不能为负")
    return n


def parse_station_list(text: str) -> list[str]:
    parts = [p.strip() for p in text.replace(",", " ").replace("，", " ").split()]
    if not parts:
        raise ValueError("请至少输入一个站号")
    if any(not p for p in parts):
        raise ValueError("站号不能为空")
    return parts


def next_seq_no(card_no: str, source: str) -> int:
    row = get_db().execute(
        "SELECT COALESCE(MAX(seq_no), 0) + 1 AS n FROM reading WHERE card_no = ? AND source = ?",
        (card_no, source),
    ).fetchone()
    return row["n"]


def log_adjudication(card_no: str, action: str, reason: str) -> None:
    get_db().execute(
        "INSERT INTO adjudication_log (card_no, action, reason) VALUES (?, ?, ?)",
        (card_no, action, reason),
    )


# ---------- 补判清单快照与分页 ----------

def route_signature(route: list[str]) -> str:
    """路线有序站号的稳定指纹；站序或站号任一变化都会改变。"""
    return hashlib.sha256("\x1f".join(route).encode("utf-8")).hexdigest()


def parse_page(value) -> int:
    try:
        page = int(str(value).strip())
    except (TypeError, ValueError):
        return 1
    return max(1, page)


def snapshot_to_dict(row: sqlite3.Row) -> dict:
    return {
        "token": row["token"],
        "card_no": row["card_no"],
        "route_sig": row["route_sig"],
        "route": json.loads(row["route_json"]),
        "card_readings": json.loads(row["card_json"]),
        "backup_readings": json.loads(row["backup_json"]),
        "created_at": row["created_at"],
    }


def create_review_snapshot(card_no: str) -> dict:
    """按当前库内读数冻结一份补判清单快照。

    翻页只演算快照内读数；只有裁判点“重新核对”（/review）才会新建快照。
    """
    db = get_db()
    route = get_route()
    snap = {
        "token": secrets.token_urlsafe(18),
        "card_no": card_no,
        "route": route,
        "card_readings": get_readings(card_no, "card"),
        "backup_readings": get_readings(card_no, "backup"),
        "created_at": None,
    }
    db.execute(
        "INSERT INTO review_snapshot "
        "(token, card_no, route_sig, route_json, card_json, backup_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            snap["token"], card_no, route_signature(route),
            json.dumps(route, ensure_ascii=False),
            json.dumps(snap["card_readings"], ensure_ascii=False),
            json.dumps(snap["backup_readings"], ensure_ascii=False),
        ),
    )
    # 轻量保留：每卡只留最新 20 份快照，避免上千备份快照无限堆积；
    # 被清理的旧令牌翻页会得到 not_found 结束提示，引导重新核对。
    db.execute(
        "DELETE FROM review_snapshot WHERE card_no = ? AND token NOT IN ("
        "  SELECT token FROM review_snapshot WHERE card_no = ? "
        "  ORDER BY created_at DESC, rowid DESC LIMIT 20)",
        (card_no, card_no),
    )
    db.commit()
    row = db.execute(
        "SELECT created_at FROM review_snapshot WHERE token = ?", (snap["token"],)
    ).fetchone()
    if row is not None:
        snap["created_at"] = row["created_at"]
    return snap


def resolve_review_list(card_no: str, token: str):
    """校验带 token 的翻页请求能否沿用首次打开的清单。

    返回 (snapshot_or_None, end_code_or_None, message)：
    - end_code=None：清单有效，可按快照读数分页；
    - 'not_found'：令牌不存在/属于别的卡/被新清单取代；
    - 'confirmed'：该卡已确认，旧清单必须结束；
    - 'route_changed'：当前路线站序与打开时不同，旧清单必须结束。
    """
    row = get_db().execute(
        "SELECT * FROM review_snapshot WHERE token = ?", (token,)
    ).fetchone()
    if row is None or row["card_no"] != card_no:
        return None, "not_found", (
            "旧清单链接已失效（可能已被一次新的“重新核对”取代）。"
            "请点击“重新核对”，按最新读数打开新清单。"
        )

    snap = snapshot_to_dict(row)
    if get_verdict(card_no) is not None:
        return snap, "confirmed", (
            "这张卡已经裁判确认，旧补判清单到此结束；最终结果以裁决留痕为准。"
        )

    current_route = get_route()
    if route_signature(current_route) != snap["route_sig"]:
        old_desc = " → ".join(f"{i + 1}:{s}" for i, s in enumerate(snap["route"])) or "（空路线）"
        new_desc = " → ".join(f"{i + 1}:{s}" for i, s in enumerate(current_route)) or "（空路线）"
        return snap, "route_changed", (
            f"路线站序在清单打开后已变更（打开时：{old_desc}；当前：{new_desc}），"
            "旧清单已结束。请点击“重新核对”按新路线生成清单。"
        )

    return snap, None, ""


# ---------- 页面 ----------

@bp.route("/")
def index():
    db = get_db()
    cards = db.execute(
        """SELECT c.card_no,
                  (SELECT COUNT(*) FROM reading r WHERE r.card_no = c.card_no) AS reading_count,
                  v.confirmed_at, v.filled_position,
                  (SELECT station FROM reading WHERE id = v.selected_backup_id) AS backup_station
             FROM card c LEFT JOIN verdict v ON v.card_no = c.card_no
            ORDER BY c.created_at, c.card_no"""
    ).fetchall()
    route = get_route()
    logs = db.execute(
        "SELECT * FROM adjudication_log ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return render_template("index.html", cards=cards, route=route,
                           logs=logs, role=current_role())


@bp.route("/role/<role>", methods=["POST"])
def switch_role(role: str):
    if role not in ROLES:
        abort(400)
    session["role"] = role
    flash(f"已切换为{ROLES[role]}身份。", "info")
    return redirect(request.referrer or url_for("main.index"))


@bp.route("/course", methods=["GET", "POST"])
def course_edit():
    db = get_db()
    if request.method == "POST":
        try:
            stations = parse_station_list(request.form.get("stations", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("main.course_edit"))
        db.execute("DELETE FROM course_control")
        db.executemany(
            "INSERT INTO course_control (position, station) VALUES (?, ?)",
            list(enumerate(stations, start=1)),
        )
        db.commit()
        flash(f"路线已保存，共 {len(stations)} 个站次（允许重站）。", "ok")
        return redirect(url_for("main.course_edit"))
    return render_template("course.html", route=get_route(), role=current_role())


@bp.route("/cards", methods=["POST"])
def create_card():
    card_no = request.form.get("card_no", "").strip()
    if not card_no:
        flash("卡号不能为空。", "error")
        return redirect(url_for("main.index"))
    db = get_db()
    try:
        db.execute("INSERT INTO card (card_no) VALUES (?)", (card_no,))
        db.commit()
    except sqlite3.IntegrityError:
        flash(f"卡号 {card_no} 已存在。", "error")
        return redirect(url_for("main.index"))
    flash(f"已建卡 {card_no}。", "ok")
    return redirect(url_for("main.card_detail", card_no=card_no))


@bp.route("/cards/<card_no>")
def card_detail(card_no: str):
    get_card(card_no)
    route = get_route()
    card_readings = get_readings(card_no, "card")
    backup_readings = get_readings(card_no, "backup")
    verdict = get_verdict(card_no)
    assignment = json.loads(verdict["assignment_json"]) if verdict else None

    finger_match = finger_only_match(route, card_readings) if route else None
    skipped = (skipped_readings(route, card_readings, backup_readings, assignment)
               if assignment else [])

    list_token = request.args.get("list", "").strip()
    page_no = parse_page(request.args.get("page", "1"))

    # 分页清单状态：review 为当前页所用快照；list_end_* 表示旧清单被终止及原因。
    review = None
    page_items: list[dict] = []
    has_next = False
    page_overshoot = False
    list_end_code = None
    list_end_message = ""

    if route:
        if list_token:
            review, end_code, end_message = resolve_review_list(card_no, list_token)
            if end_code is not None:
                list_end_code, list_end_message = end_code, end_message
                # 结束态不使用快照渲染建议，页面只展示结束原因与“重新核对”。
            else:
                page_items, has_next = suggestions_page(
                    review["route"], review["card_readings"],
                    review["backup_readings"], page_no, PAGE_SIZE,
                )
                page_overshoot = page_no > 1 and not page_items
        elif verdict is None:
            # 首次打开清单（或不带令牌直接带 ?page= 的访问）：冻结当前读数，
            # 只演算所请求页（无 page 参数时即第 1 页，每页最多 30 条）。
            review = create_review_snapshot(card_no)
            page_items, has_next = suggestions_page(
                review["route"], review["card_readings"],
                review["backup_readings"], page_no, PAGE_SIZE,
            )

    snapshot_finger_ok = False
    new_card_count = 0
    new_backup_count = 0
    if review is not None and list_end_code is None:
        snapshot_finger_ok = (
            finger_only_match(review["route"], review["card_readings"]) is not None
        )
        # 仅提示打开快照之后库内新增的读数；本页仍沿用快照读数。
        new_card_count = max(0, len(card_readings) - len(review["card_readings"]))
        new_backup_count = max(0, len(backup_readings) - len(review["backup_readings"]))

    return render_template(
        "card.html",
        card_no=card_no, route=route,
        card_readings=card_readings, backup_readings=backup_readings,
        verdict=verdict, assignment=assignment, skipped=skipped,
        finger_ok=finger_match is not None,
        review=review, page_items=page_items, page_no=page_no,
        page_size=PAGE_SIZE, has_next=has_next, page_overshoot=page_overshoot,
        list_end_code=list_end_code, list_end_message=list_end_message,
        snapshot_finger_ok=snapshot_finger_ok,
        new_card_count=new_card_count, new_backup_count=new_backup_count,
        role=current_role(),
    )


@bp.route("/cards/<card_no>/review", methods=["POST"])
def review_refresh(card_no: str):
    """裁判点“重新核对”：按数据库最新读数新建快照，清单回到第 1 页。"""
    get_card(card_no)
    if not get_route():
        flash("尚未设置路线，无法核对。", "error")
        return redirect(url_for("main.course_edit"))
    if get_verdict(card_no) is not None:
        flash("该卡已确认，补判清单已结束。", "error")
        return redirect(url_for("main.card_detail", card_no=card_no))
    snap = create_review_snapshot(card_no)
    flash("已按最新入库读数重新核对，新清单从第 1 页开始（每页最多 30 条）。", "ok")
    return redirect(url_for(
        "main.card_detail", card_no=card_no, list=snap["token"], page=1,
    ))


@bp.route("/cards/<card_no>/suggestions")
def suggestions_api(card_no: str):
    """分页建议的只读 JSON 接口（便于脚本/自测逐页取全量并核对顺序）。"""
    get_card(card_no)
    token = request.args.get("list", "").strip()
    page_no = parse_page(request.args.get("page", "1"))

    if token:
        snap, end_code, message = resolve_review_list(card_no, token)
        if end_code is not None:
            return jsonify({
                "card_no": card_no, "list_ended": end_code, "message": message,
            })
    else:
        snap = create_review_snapshot(card_no)

    items, has_next = suggestions_page(
        snap["route"], snap["card_readings"], snap["backup_readings"],
        page_no, PAGE_SIZE,
    )
    return jsonify({
        "card_no": card_no,
        "token": snap["token"],
        "page": page_no,
        "page_size": PAGE_SIZE,
        "count": len(items),
        "has_next": has_next,
        "list_ended": None,
        "items": [
            {
                "backup_id": s["backup"]["id"],
                "seq_no": s["backup"]["seq_no"],
                "station": s["backup"]["station"],
                "seconds": s["backup"]["seconds"],
                "position": s["position"],
            }
            for s in items
        ],
    })


@bp.route("/cards/<card_no>/readings", methods=["POST"])
def add_reading(card_no: str):
    get_card(card_no)
    source = request.form.get("source", "")
    if source not in ("card", "backup"):
        abort(400)
    db = get_db()
    if get_verdict(card_no) is not None:
        # 已确认卡仍允许补录（供核对留痕），但裁决不会再改变
        flash("该卡已确认，补录的读数只留痕，不改变既有裁决。", "info")

    raw_lines = request.form.get("bulk", "").strip()
    entries: list[tuple[str, int]] = []
    try:
        if raw_lines:
            # 批量：每行 "站号 秒数"
            for line in raw_lines.splitlines():
                line = line.strip()
                if not line:
                    continue
                bits = line.replace(",", " ").replace("，", " ").split()
                if len(bits) != 2:
                    raise ValueError(f"批量行“{line}”格式应为：站号 秒数")
                station = bits[0].strip()
                seconds = parse_int(bits[1], "秒数")
                entries.append((station, seconds))
        else:
            station = request.form.get("station", "").strip()
            if not station:
                raise ValueError("站号不能为空")
            seconds = parse_int(request.form.get("seconds", ""), "秒数")
            entries.append((station, seconds))
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("main.card_detail", card_no=card_no))

    for station, seconds in entries:
        seq = next_seq_no(card_no, source)
        db.execute(
            "INSERT INTO reading (card_no, source, seq_no, station, seconds) VALUES (?, ?, ?, ?, ?)",
            (card_no, source, seq, station, seconds),
        )
    db.commit()
    label = "指卡" if source == "card" else "站点备份"
    flash(f"已录入 {len(entries)} 条{label}读数。", "ok")
    return redirect(url_for("main.card_detail", card_no=card_no))


@bp.route("/cards/<card_no>/adjudicate", methods=["POST"])
@referee_required
def adjudicate(card_no: str):
    """裁判确认。

    一律按数据库中最新入账读数处理，且提交时只核验所选的 (备份, 站次)：
    - 指卡已够用 -> 直接确认（若还带了备份选择则退回，提示重新核对）；
    - 指卡不够 -> 必须带备份 id 与站次，并用 ``full_assignment`` 单项核验；
      所选组合在最新读数下不成立即退回，提示重新核对；
    - 已确认过 -> 退回（每卡只能确认一次）。
    翻页快照只用于浏览，不作为提交核验依据。
    """
    get_card(card_no)
    db = get_db()
    route = get_route()
    if not route:
        flash("尚未设置路线，无法裁决。", "error")
        return redirect(url_for("main.course_edit"))

    existing = get_verdict(card_no)
    if existing is not None:
        log_adjudication(card_no, "reject", "该卡已确认过，每卡只能确认一次")
        db.commit()
        flash("退回：该卡已确认过，每卡只能确认一次。", "error")
        return redirect(url_for("main.card_detail", card_no=card_no))

    card_readings = get_readings(card_no, "card")
    backup_readings = get_readings(card_no, "backup")

    # 情况一：指卡单独已够用
    finger = finger_only_match(route, card_readings)
    selected_backup = request.form.get("backup_id", "").strip()
    if finger is not None:
        if selected_backup:
            log_adjudication(card_no, "reject", "指卡读数已足够，不接受备份补判")
            db.commit()
            flash("退回：指卡读数已足够认定整条路线，无需使用备份。"
                  "请点“重新核对”后直接确认纯指卡认定。", "error")
            return redirect(url_for("main.card_detail", card_no=card_no))
        db.execute(
            "INSERT INTO verdict (card_no, selected_backup_id, filled_position, assignment_json) "
            "VALUES (?, NULL, NULL, ?)",
            (card_no, json.dumps(finger)),
        )
        log_adjudication(card_no, "confirm", "指卡读数足够，直接确认")
        db.commit()
        flash("确认成功：仅凭指卡读数即认定整条路线。", "ok")
        return redirect(url_for("main.card_detail", card_no=card_no))

    # 情况二：指卡不够。提交时只核验所选的 (备份, 站次)，
    # 一律以数据库当前入账读数演算，不再枚举整份建议（翻页快照只用于浏览）。
    if not selected_backup:
        log_adjudication(card_no, "reject", "指卡读数不足，且未选择备份")
        db.commit()
        flash("退回：指卡读数凑不齐路线，请在备份建议中选择一项再确认；"
              "若列表是旧读数，请先点“重新核对”。", "error")
        return redirect(url_for("main.card_detail", card_no=card_no))

    try:
        backup_id = parse_int(selected_backup, "备份读数编号")
        position = parse_int(request.form.get("position", ""), "站次")
    except ValueError as e:
        flash(f"退回：{e}。", "error")
        return redirect(url_for("main.card_detail", card_no=card_no))

    backup = next((r for r in backup_readings if r["id"] == backup_id), None)
    assignment = (
        full_assignment(route, card_readings, backup, position)
        if backup is not None else None
    )
    if assignment is None:
        # 所选组合在最新入账读数下不成立：可能站次/站号不符、时间窗失效，
        # 或读卡员补录后原选择已被取代。只核验了这一项，不必重算整份清单。
        log_adjudication(
            card_no, "reject",
            f"所选备份(读数id={backup_id})不能补在站次{position}，"
            "或按最新入账读数该项已失效；提示裁判重新核对",
        )
        db.commit()
        flash("退回：所选备份不能补在指定站次（或读数已更新使该项失效）。"
              "请点“重新核对”，按最新清单重新选择。", "error")
        return redirect(url_for("main.card_detail", card_no=card_no))

    db.execute(
        "INSERT INTO verdict (card_no, selected_backup_id, filled_position, assignment_json) "
        "VALUES (?, ?, ?, ?)",
        (card_no, backup_id, position, json.dumps(assignment)),
    )
    log_adjudication(
        card_no, "confirm",
        f"使用备份读数 #{backup['seq_no']}（站 {backup['station']}）补站次 {position}",
    )
    db.commit()
    flash(f"确认成功：备份读数补在第 {position} 站次。", "ok")
    return redirect(url_for("main.card_detail", card_no=card_no))


@bp.route("/cards/<card_no>/verdict")
def verdict_view(card_no: str):
    get_card(card_no)
    verdict = get_verdict(card_no)
    if verdict is None:
        flash("该卡尚未确认，没有裁决记录。", "info")
        return redirect(url_for("main.card_detail", card_no=card_no))
    db = get_db()
    backup = None
    if verdict["selected_backup_id"]:
        backup = db.execute(
            "SELECT * FROM reading WHERE id = ?", (verdict["selected_backup_id"],)
        ).fetchone()
    logs = db.execute(
        "SELECT * FROM adjudication_log WHERE card_no = ? ORDER BY id", (card_no,)
    ).fetchall()
    return render_template(
        "verdict.html", card_no=card_no, verdict=verdict,
        assignment=json.loads(verdict["assignment_json"]),
        backup=backup, logs=logs, role=current_role(),
    )
