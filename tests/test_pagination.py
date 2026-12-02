"""补判建议分页 / 快照 / 补录与确认交错的端到端与对拍测试。

覆盖需求：
- 按 (站次, 秒数, 备份编号) 排序，每页最多 30 条；
- 各页并集与原规则 ``backup_suggestions`` 完全一致（顺序与成员）；
- 翻页沿用首次打开清单时的读数快照，点“重新核对”才纳入新读数；
- 翻页时路线站序变化或卡已确认 -> 结束旧清单并给出原因；
- 提交只核验所选 (备份, 站次)，以提交时库内读数为准；
- 指卡已足够 / 所选项失效 -> 退回并提示重新核对；
- 上千条备份下的分页性能与逐页完整性。
"""
import random
import re
import time

import pytest

from app.db import get_db
from app.matching import PAGE_SIZE, backup_suggestions, suggestions_page


DEMO_ROUTE = ["31", "32", "31", "33", "34", "35"]
ROUTE4 = ["31", "32", "31", "33"]


# ---------- 小工具 ----------

def set_role(client, role):
    return client.post(f"/role/{role}")


def set_course(client, stations):
    return client.post("/course", data={"stations": " ".join(stations)})


def create_card(client, card_no):
    return client.post("/cards", data={"card_no": card_no})


def add_bulk(client, card_no, source, lines):
    return client.post(
        f"/cards/{card_no}/readings",
        data={"source": source, "bulk": "\n".join(lines)},
    )


def add_one(client, card_no, source, station, seconds):
    return client.post(
        f"/cards/{card_no}/readings",
        data={"source": source, "station": station, "seconds": seconds},
    )


def extract_token(html: str) -> str:
    m = re.search(r'name="list" value="([A-Za-z0-9_-]+)"', html)
    assert m, "页面中找不到分页清单令牌"
    return m.group(1)


def open_list(client, card_no):
    rv = client.get(f"/cards/{card_no}")
    assert rv.status_code == 200
    html = rv.data.decode()
    return extract_token(html), html


def api_page(client, card_no, token, page):
    rv = client.get(f"/cards/{card_no}/suggestions?list={token}&page={page}")
    assert rv.status_code == 200
    return rv.get_json()


def all_api_items(client, card_no, token):
    items, page = [], 1
    while True:
        data = api_page(client, card_no, token, page)
        assert not data.get("list_ended"), data
        items.extend(data["items"])
        if not data["has_next"]:
            return items
        page += 1


def verdict_count(app, card_no):
    with app.app_context():
        return get_db().execute(
            "SELECT COUNT(*) AS c FROM verdict WHERE card_no = ?", (card_no,)
        ).fetchone()["c"]


def oracle_pairs(app, card_no, route):
    """直接按原规则整份演算，作为分页结果的对照基准。"""
    with app.app_context():
        db = get_db()
        cards = [dict(r) for r in db.execute(
            "SELECT * FROM reading WHERE card_no=? AND source='card' ORDER BY seq_no",
            (card_no,),
        )]
        backs = [dict(r) for r in db.execute(
            "SELECT * FROM reading WHERE card_no=? AND source='backup' ORDER BY seq_no",
            (card_no,),
        )]
    sug = backup_suggestions(route, cards, backs)
    return [(s["position"], s["backup"]["id"],
            s["backup"]["seconds"], s["backup"]["seq_no"]) for s in sug]


# ---------- 排序 / 页大小 / 并集完整性 ----------

def test_page_size_ordering_and_union_matches_original_rules(client, app):
    set_course(client, DEMO_ROUTE)
    create_card(client, "P1")
    add_bulk(client, "P1", "card",
             ["31 10", "32 20", "33 60", "34 70", "35 80"])
    lines = []
    for seq in range(1, 1201):
        bucket = seq % 10
        if bucket < 8:
            # 站 31、秒数 21..58：全部落在补第 3 站次的时间窗 (20, 60)
            lines.append(f"31 {21 + (seq * 7) % 38}")
        elif bucket == 8:
            lines.append(f"31 {[5, 8, 65, 120][seq % 4]}")  # 时间窗外观测
        else:
            lines.append(f"{['32', '33', '99'][seq % 3]} {seq % 200}")
    add_bulk(client, "P1", "backup", lines)

    token, first_html = open_list(client, "P1")
    assert len(re.findall(r'class="suggestion-row"', first_html)) == PAGE_SIZE
    assert PAGE_SIZE == 30
    assert "下一页" in first_html
    # 分页链接携带同一快照令牌
    assert f"list={token}&page=2" in first_html

    items = all_api_items(client, "P1", token)
    got = [(it["position"], it["backup_id"], it["seconds"], it["seq_no"])
           for it in items]
    expected = oracle_pairs(app, "P1", DEMO_ROUTE)
    assert got == expected  # 各页合起来列全原规则可用项，顺序一致

    # 规范排序键单调不减
    keys = [(p, sec, seq) for p, _id, sec, seq in got]
    assert keys == sorted(keys)

    # 每个 HTML 页最多 30 行，且页码链接可逐页打开
    page = 1
    while True:
        html = client.get(f"/cards/P1?list={token}&page={page}").data.decode()
        rows = len(re.findall(r'class="suggestion-row"', html))
        assert rows <= PAGE_SIZE
        data = api_page(client, "P1", token, page)
        if not data["has_next"]:
            assert rows == data["count"]
            break
        page += 1
    assert page >= 30  # 约 960 条有效项 -> 至少 32 页


def test_paged_union_parity_fuzz():
    """随机小数据上，任意页大小的分页并集都等于整份原规则结果。"""
    rng = random.Random(20261202)
    for trial in range(80):
        route = [rng.choice(["31", "32", "33"]) for _ in range(rng.randint(1, 8))]
        cards, backs, rid = [], [], 1
        for seq in range(1, rng.randint(0, 40) + 1):
            cards.append({"id": rid, "source": "card", "seq_no": seq,
                          "station": rng.choice(["31", "32", "33", "99"]),
                          "seconds": rng.randint(0, 200)})
            rid += 1
        for seq in range(1, rng.randint(0, 60) + 1):
            backs.append({"id": rid, "source": "backup", "seq_no": seq,
                          "station": rng.choice(["31", "32", "33", "99"]),
                          "seconds": rng.randint(0, 200)})
            rid += 1

        oracle = backup_suggestions(route, cards, backs)
        expected = [(s["position"], s["backup"]["id"]) for s in oracle]

        page_size = rng.choice([1, 2, 7, 30])
        collected, page = [], 1
        while True:
            items, has_next = suggestions_page(
                route, cards, backs, page=page, page_size=page_size)
            assert len(items) <= page_size
            collected.extend((s["position"], s["backup"]["id"]) for s in items)
            if not has_next:
                break
            page += 1
        assert collected == expected, f"trial {trial} page_size {page_size} mismatch"


def test_first_page_computes_only_page_window_at_scale():
    """上千备份 + 大量干扰指卡时，第 1 页按需演算，不做整份清单。"""
    route = ROUTE4
    # 三条骨干指卡留下第 3 站次的 31 缺口；另有 2000 条干扰指卡
    cards = [
        {"id": 1, "source": "card", "seq_no": 1, "station": "31", "seconds": 20},
        {"id": 2, "source": "card", "seq_no": 2, "station": "32", "seconds": 40},
        {"id": 3, "source": "card", "seq_no": 3, "station": "33", "seconds": 80},
    ]
    rng = random.Random(7)
    for i in range(4, 2004):
        # 干扰读数只使用路线外站号，避免随机读数意外凑齐路线
        cards.append({"id": i, "source": "card", "seq_no": i - 3,
                      "station": rng.choice(["88", "99", "77"]),
                      "seconds": rng.randint(0, 5000)})
    backs = []
    for seq in range(1, 1501):
        backs.append({"id": 10000 + seq, "source": "backup", "seq_no": seq,
                     "station": "31", "seconds": 21 + (seq * 13) % 38})

    t0 = time.perf_counter()
    items, has_next = suggestions_page(route, cards, backs, page=1)
    elapsed = time.perf_counter() - t0
    assert len(items) == PAGE_SIZE
    assert has_next is True
    assert elapsed < 3.0  # 宽松上限，防止回归到“整份重算”的实现


# ---------- 快照冻结与重新核对 ----------

def test_pagination_freezes_open_snapshot_until_recheck(client):
    set_course(client, ROUTE4)
    create_card(client, "F1")
    add_bulk(client, "F1", "card", ["31 20", "32 40", "33 80"])
    # 补第 3 站次（31）的有效时间窗为 (40, 80)：35 条秒数 41..75 全部可用
    add_bulk(client, "F1", "backup", [f"31 {41 + i}" for i in range(35)])

    token, html = open_list(client, "F1")
    p1 = api_page(client, "F1", token, 1)
    p2 = api_page(client, "F1", token, 2)
    assert p1["count"] == 30 and p2["count"] == 5 and p2["has_next"] is False
    first_ids = [it["backup_id"] for it in p1["items"]]

    # 读卡员继续补录 100 条新备份（秒数仍在有效窗内）
    add_bulk(client, "F1", "backup",
             [f"31 {41 + (i % 39)}" for i in range(100)])

    # 旧令牌翻页仍按打开时读数：第 1 页成员不变，第 2 页仍是 5 条
    p1b = api_page(client, "F1", token, 1)
    p2b = api_page(client, "F1", token, 2)
    assert [it["backup_id"] for it in p1b["items"]] == first_ids
    assert p2b["count"] == 5

    # 补录提示出现在补判页
    page_html = client.get(f"/cards/F1?list={token}&page=1").data.decode()
    assert "清单打开后库内新增" in page_html
    assert "站点备份 100 条" in page_html

    # 裁判点“重新核对” -> 新快照纳入全部 135 条
    rv = client.post("/cards/F1/review")
    assert rv.status_code == 302
    new_token = re.search(r"list=([A-Za-z0-9_-]+)", rv.headers["Location"]).group(1)
    items = all_api_items(client, "F1", new_token)
    assert len(items) == 135

    # 旧快照保留，旧令牌仍可翻旧清单
    assert api_page(client, "F1", token, 1)["count"] == 30


def test_recheck_ignores_confirmed_card(client):
    set_course(client, ROUTE4)
    create_card(client, "F2")
    add_bulk(client, "F2", "card", ["31 20", "32 40", "33 80"])
    add_one(client, "F2", "backup", "31", 55)
    set_role(client, "referee")
    token, _ = open_list(client, "F2")
    item = api_page(client, "F2", token, 1)["items"][0]
    client.post("/cards/F2/adjudicate",
                data={"backup_id": item["backup_id"], "position": item["position"]})
    rv = client.post("/cards/F2/review", follow_redirects=True)
    assert "该卡已确认，补判清单已结束" in rv.data.decode()


# ---------- 旧清单结束条件 ----------

def test_route_change_ends_old_list_with_reason(client):
    set_course(client, ROUTE4)
    create_card(client, "R1")
    add_bulk(client, "R1", "card", ["31 20", "32 40", "33 80"])
    add_one(client, "R1", "backup", "31", 55)
    token, _ = open_list(client, "R1")
    assert api_page(client, "R1", token, 1)["count"] == 1

    # 打开后路线被整体替换（站序/站次变化）
    set_course(client, ["31", "32", "33"])

    ended = api_page(client, "R1", token, 1)
    assert ended["list_ended"] == "route_changed"
    assert "路线站序在清单打开后已变更" in ended["message"]

    html = client.get(f"/cards/R1?list={token}&page=1").data.decode()
    assert 'data-list-ended="route_changed"' in html
    assert "旧补判清单已结束" in html
    assert 'class="suggestion-row"' not in html  # 不再展示旧建议

    # 重新核对后按新路线开新清单，结束标记消失
    rv = client.post("/cards/R1/review")
    new_token = re.search(r"list=([A-Za-z0-9_-]+)", rv.headers["Location"]).group(1)
    html2 = client.get(f"/cards/R1?list={new_token}&page=1").data.decode()
    assert 'data-list-ended="' not in html2


def test_confirmation_ends_old_list_with_reason(client, app):
    set_course(client, ROUTE4)
    create_card(client, "C1")
    add_bulk(client, "C1", "card", ["31 20", "32 40", "33 80"])
    add_one(client, "C1", "backup", "31", 55)
    token, _ = open_list(client, "C1")
    item = api_page(client, "C1", token, 1)["items"][0]

    set_role(client, "referee")
    rv = client.post(
        "/cards/C1/adjudicate",
        data={"backup_id": item["backup_id"], "position": item["position"]},
        follow_redirects=True,
    )
    assert "确认成功" in rv.data.decode()
    assert verdict_count(app, "C1") == 1

    ended = api_page(client, "C1", token, 1)
    assert ended["list_ended"] == "confirmed"
    html = client.get(f"/cards/C1?list={token}&page=1").data.decode()
    assert 'data-list-ended="confirmed"' in html
    assert "已经裁判确认" in html


def test_unknown_token_reports_ended(client):
    set_course(client, ROUTE4)
    create_card(client, "X1")
    rv = client.get("/cards/X1?list=does-not-exist&page=1")
    assert rv.status_code == 200
    html = rv.data.decode()
    assert 'data-list-ended="not_found"' in html
    data = client.get("/cards/X1/suggestions?list=does-not-exist").get_json()
    assert data["list_ended"] == "not_found"


# ---------- 提交只核验所选项 + 补录/确认交错 ----------

def test_interleaved_recording_paging_reject_then_recheck_confirm(client, app):
    set_course(client, ROUTE4)
    create_card(client, "I1")
    add_bulk(client, "I1", "card", ["31 20", "32 40", "33 80"])
    # 70 条全部落在补第 3 站次的时间窗 (40, 80) 内 -> 70 个建议 = 30/30/10
    add_bulk(client, "I1", "backup", [f"31 {41 + (i % 39)}" for i in range(70)])

    token, _ = open_list(client, "I1")
    p1 = api_page(client, "I1", token, 1)
    p2 = api_page(client, "I1", token, 2)
    p3 = api_page(client, "I1", token, 3)
    assert (p1["count"], p2["count"], p3["count"]) == (30, 30, 10)
    assert p3["has_next"] is False
    deep_choice = p2["items"][5]  # 裁判停在第 2 页选中的项

    # 读卡员照常补录缺失的第二个 31 指卡读数 -> 指卡现已足够
    set_role(client, "reader")
    add_one(client, "I1", "card", "31", 50)

    # 旧清单翻页不受影响（快照）
    assert api_page(client, "I1", token, 2)["count"] == 30

    # 裁判未重新核对，直接用旧清单第 2 页选择提交：
    # 后端按最新入账读数只核验所选组合 -> 指卡已足够 -> 退回并提示重新核对
    set_role(client, "referee")
    rv = client.post(
        "/cards/I1/adjudicate",
        data={"backup_id": deep_choice["backup_id"], "position": deep_choice["position"]},
        follow_redirects=True,
    )
    body = rv.data.decode()
    assert "指卡读数已足够" in body
    assert "重新核对" in body
    assert verdict_count(app, "I1") == 0

    # 裁判点重新核对：新快照下指卡已足够，页面给出纯指卡确认
    rv = client.post("/cards/I1/review", follow_redirects=True)
    body = rv.data.decode()
    assert "已按最新入库读数重新核对" in body
    assert "仅凭指卡读数即可" in body

    # 不带备份确认纯指卡 -> 成功
    rv = client.post("/cards/I1/adjudicate", data={}, follow_redirects=True)
    assert "确认成功" in rv.data.decode()
    assert verdict_count(app, "I1") == 1

    # 此后旧清单翻页 -> 已确认结束
    assert api_page(client, "I1", token, 1)["list_ended"] == "confirmed"


def test_submit_invalid_selected_pair_rejected_then_valid_deep_page_ok(client, app):
    set_course(client, ROUTE4)
    create_card(client, "V1")
    add_bulk(client, "V1", "card", ["31 20", "32 40", "33 80"])
    add_bulk(client, "V1", "backup", [f"31 {41 + i}" for i in range(35)])
    token, _ = open_list(client, "V1")
    set_role(client, "referee")

    # 同一备份补站次 1 不成立（时间窗不对）-> 只核验这一项后退回
    first = api_page(client, "V1", token, 1)["items"][0]
    rv = client.post(
        "/cards/V1/adjudicate",
        data={"backup_id": first["backup_id"], "position": 1},
        follow_redirects=True,
    )
    body = rv.data.decode()
    assert "不能补在指定站次" in body
    assert "重新核对" in body
    assert verdict_count(app, "V1") == 0

    # 第 2 页（深页）上的合法项同样只需核验该 (备份, 站次)，可直接确认
    page2 = api_page(client, "V1", token, 2)
    choice = page2["items"][0]
    rv = client.post(
        "/cards/V1/adjudicate",
        data={"backup_id": choice["backup_id"], "position": choice["position"]},
        follow_redirects=True,
    )
    assert "确认成功" in rv.data.decode()
    assert verdict_count(app, "V1") == 1
    with app.app_context():
        row = get_db().execute(
            "SELECT selected_backup_id, filled_position FROM verdict WHERE card_no='V1'"
        ).fetchone()
    assert row["selected_backup_id"] == choice["backup_id"]
    assert row["filled_position"] == choice["position"] == 3


def test_reader_role_cannot_confirm_even_with_paginated_choice(client):
    set_course(client, ROUTE4)
    create_card(client, "Q1")
    add_bulk(client, "Q1", "card", ["31 20", "32 40", "33 80"])
    add_one(client, "Q1", "backup", "31", 55)
    token, _ = open_list(client, "Q1")
    item = api_page(client, "Q1", token, 1)["items"][0]
    # 默认读卡员身份提交 -> 门禁退回
    rv = client.post(
        "/cards/Q1/adjudicate",
        data={"backup_id": item["backup_id"], "position": item["position"]},
        follow_redirects=True,
    )
    assert "仅限裁判" in rv.data.decode()


# ---------- 页码参数鲁棒性 ----------

def test_invalid_and_out_of_range_page(client):
    set_course(client, ROUTE4)
    create_card(client, "G1")
    add_bulk(client, "G1", "card", ["31 20", "32 40", "33 80"])
    add_one(client, "G1", "backup", "31", 55)
    token, _ = open_list(client, "G1")

    rv = client.get(f"/cards/G1?list={token}&page=abc")
    assert rv.status_code == 200
    assert len(re.findall(r'class="suggestion-row"', rv.data.decode())) == 1

    rv = client.get(f"/cards/G1?list={token}&page=99")
    assert rv.status_code == 200
    assert "超出清单页数" in rv.data.decode()
    data = api_page(client, "G1", token, 99)
    assert data["count"] == 0 and data["has_next"] is False


def test_plain_card_url_page_two_without_token_works(client):
    """不带令牌直接访问 ?page=2：按当前读数新建快照取第 2 页（数据未变时与令牌一致）。"""
    set_course(client, ROUTE4)
    create_card(client, "G2")
    add_bulk(client, "G2", "card", ["31 20", "32 40", "33 80"])
    add_bulk(client, "G2", "backup", [f"31 {41 + i}" for i in range(35)])
    html = client.get("/cards/G2?page=2").data.decode()
    assert len(re.findall(r'class="suggestion-row"', html)) == 5
