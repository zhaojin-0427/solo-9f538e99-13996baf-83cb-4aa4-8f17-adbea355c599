#!/usr/bin/env python3
"""补判分页端到端演示脚本（仅用 Python 标准库，驱动真实 HTTP 服务）。

前置：
    1) 播种：python scripts/seed_demo.py
    2) 启动：DATABASE_PATH=data/judging.db / gunicorn 或 python run.py（:8000 或 :5000）
    3) 运行：python scripts/demo_walkthrough.py --base-url http://127.0.0.1:8000

流程覆盖：
    DEMO1 上千备份：首页 30 条 -> 逐页取全并校验排序/总数 -> 旧快照冻结
    -> 读卡员补录 40 条 -> 页面提示新增但旧页不变 -> 裁判“重新核对”纳入
    -> 从末页选一项确认 -> 旧清单因已确认结束并提示原因；
    DEMO2：补录指卡使指卡凑齐 -> 旧备份选择提交被退回并提示重新核对
    -> 重新核对后纯指卡确认 -> 旧清单结束。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
import http.cookiejar


class DemoClient:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def get(self, path: str):
        url = path if path.startswith("http") else self.base + path
        with self.opener.open(url, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, resp.geturl(), body

    def post(self, path: str, data: dict | None = None):
        url = self.base + path
        payload = urllib.parse.urlencode(data or {}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        with self.opener.open(req, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, resp.geturl(), body


def token_from_html(html: str) -> str:
    m = re.search(r'name="list" value="([A-Za-z0-9_-]+)"', html)
    assert m, "页面中未找到分页令牌"
    return m.group(1)


def row_count(html: str) -> int:
    return len(re.findall(r'class="suggestion-row"', html))


def fetch_all_pages(cli: DemoClient, card: str, token: str):
    items, page, counts = [], 1, []
    while True:
        _, _, body = cli.get(
            f"/cards/{card}/suggestions?list={urllib.parse.quote(token)}&page={page}")
        data = json.loads(body)
        if data.get("list_ended"):
            raise AssertionError(f"清单意外结束：{data}")
        counts.append(data["count"])
        items.extend(data["items"])
        if not data["has_next"]:
            return items, counts
        page += 1


def check(cond: bool, msg: str) -> None:
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        raise AssertionError(msg)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    cli = DemoClient(args.base_url)

    print(f"=== 补判分页演示，服务 {args.base_url} ===")
    status, _, _ = cli.post("/role/referee")
    check(status == 200, "切换为裁判身份（session）")

    # ---------- DEMO1：大批备份分页 ----------
    print("\n[DEMO1] 打开补判页（首次打开清单 -> 快照 + 第 1 页）")
    _, url, html = cli.get("/cards/DEMO1")
    token = token_from_html(html)
    n1 = row_count(html)
    check(n1 == 30, f"第 1 页恰好 {n1} 行（上限 30）")
    check("下一页" in html, "首页提供“下一页”分页控件")
    first_row = re.search(r'<tr class="suggestion-row"[^>]*data-backup-id="(\d+)"[^>]*'
                          r'data-position="(\d+)"[^>]*data-sort-seconds="(\d+)"[^>]*'
                          r'data-sort-seq="(\d+)"', html)
    print(f"  首页首行：backup_id={first_row.group(1)} 站次={first_row.group(2)} "
          f"秒数={first_row.group(3)} 编号={first_row.group(4)}")
    check(bool(first_row), "首页首行携带排序/选择数据")

    print("[DEMO1] 逐页拉取全部建议（JSON 接口，同一快照令牌）")
    items, counts = fetch_all_pages(cli, "DEMO1", token)
    keys = [(it["position"], it["seconds"], it["seq_no"]) for it in items]
    check(keys == sorted(keys), f"全部 {len(items)} 项按 (站次,秒数,备份编号) 有序")
    check(all(c <= 30 for c in counts), f"每页不超过 30 条；各页条数分布："
          f"首 {counts[0]} / 末 {counts[-1]} / 共 {len(counts)} 页")
    print(f"  合计可用建议 {len(items)} 条，页数 {len(counts)}；"
          f"末页条数 {counts[-1]}")

    print("[DEMO1] 翻到 HTML 第 3 页核对渲染")
    _, _, h3 = cli.get(f"/cards/DEMO1?list={token}&page=3")
    check(row_count(h3) == 30, f"HTML 第 3 页渲染 {row_count(h3)} 行")
    check(f"list={token}&page=4" in h3, "第 3 页含前往第 4 页的链接")

    print("[DEMO1] 读卡员照常补录 40 条站点备份（批量）")
    new_lines = "\n".join(f"31 {30 + (i % 20)}" for i in range(40))
    status, _, body = cli.post("/cards/DEMO1/readings",
                               {"source": "backup", "bulk": new_lines})
    check("已录入 40 条站点备份读数" in body, "补录 40 条成功")

    print("[DEMO1] 不重新核对，继续用旧令牌翻第 1 页（应沿用打开时读数）")
    _, _, b1 = cli.get(f"/cards/DEMO1/suggestions?list={token}&page=1")
    old_first = json.loads(b1)["items"][0]["backup_id"]
    check(old_first == int(first_row.group(1)),
          f"旧清单首页首项仍是 backup_id={old_first}（新补录未混入）")
    _, _, hp = cli.get(f"/cards/DEMO1?list={token}&page=1")
    check("清单打开后库内新增" in hp and "站点备份 40 条" in hp,
          "补判页提示“清单打开后新增站点备份 40 条”，但本页不变")

    print("[DEMO1] 裁判点击“重新核对”（POST /review -> 新快照第 1 页）")
    status, final_url, body = cli.post("/cards/DEMO1/review")
    new_token = token_from_html(body) if 'name="list"' in body else \
        re.search(r"list=([A-Za-z0-9_-]+)", final_url).group(1)
    check("已按最新入库读数重新核对" in body or new_token != token,
          "重新核对生成新令牌并回到第 1 页")
    new_items, new_counts = fetch_all_pages(cli, "DEMO1", new_token)
    check(len(new_items) == len(items) + 40,
          f"新清单合计 {len(new_items)} 条 = 旧 {len(items)} + 新补录 40")

    print("[DEMO1] 从最后一页选一项提交确认（只核验所选备份+站次）")
    last_page = len(new_counts)
    _, _, lb = cli.get(f"/cards/DEMO1/suggestions?list={new_token}&page={last_page}")
    choice = json.loads(lb)["items"][0]
    status, _, body = cli.post("/cards/DEMO1/adjudicate", {
        "backup_id": choice["backup_id"], "position": choice["position"]})
    check("确认成功" in body,
          f"末页选项 backup_id={choice['backup_id']} 站次={choice['position']} 确认成功")

    print("[DEMO1] 再用旧令牌翻页 -> 卡已确认，旧清单结束并提示原因")
    _, _, eb = cli.get(f"/cards/DEMO1/suggestions?list={token}&page=1")
    ended = json.loads(eb)
    check(ended.get("list_ended") == "confirmed", f"旧令牌接口返回结束原因：{ended.get('list_ended')}")
    _, _, eh = cli.get(f"/cards/DEMO1?list={token}&page=1")
    check('data-list-ended="confirmed"' in eh and "已经裁判确认" in eh,
          "补判页显示“旧补判清单已结束：这张卡已经裁判确认…”")

    # ---------- DEMO2：补录指卡与确认交错、失效退回 ----------
    print("\n[DEMO2] 小卡：打开清单（1 条可用备份补第 3 站次）")
    _, _, html2 = cli.get("/cards/DEMO2")
    t2 = token_from_html(html2)
    _, _, b2 = cli.get(f"/cards/DEMO2/suggestions?list={t2}&page=1")
    ch = json.loads(b2)["items"][0]
    check(ch["position"] == 3 and ch["station"] == "31",
          f"建议为备份 #{ch['seq_no']}（id={ch['backup_id']}）补第 3 站次")

    print("[DEMO2] 读卡员补录缺失指卡 31@50 -> 指卡整条凑齐")
    status, _, body = cli.post("/cards/DEMO2/readings",
                               {"source": "card", "station": "31", "seconds": "50"})
    check("已录入 1 条指卡读数" in body, "指卡补录成功")

    print("[DEMO2] 裁判未重新核对，仍提交旧备份选择 -> 应退回并提示重新核对")
    status, _, body = cli.post("/cards/DEMO2/adjudicate", {
        "backup_id": ch["backup_id"], "position": ch["position"]})
    check("指卡读数已足够" in body and "重新核对" in body,
          "退回：指卡已足够，不接受备份补判，并提示重新核对")

    print("[DEMO2] 裁判点“重新核对” -> 新快照显示纯指卡可确认")
    status, _, body = cli.post("/cards/DEMO2/review")
    check("仅凭指卡读数即可" in body, "新清单/页面显示仅凭指卡即可认定")

    print("[DEMO2] 不带备份提交纯指卡确认")
    status, _, body = cli.post("/cards/DEMO2/adjudicate", {})
    check("确认成功" in body and "仅凭指卡读数即认定" in body, "纯指卡确认成功")
    _, _, eb2 = cli.get(f"/cards/DEMO2/suggestions?list={t2}&page=1")
    check(json.loads(eb2).get("list_ended") == "confirmed", "DEMO2 旧清单同样因已确认结束")

    print("\n=== 演示脚本全部检查通过 ✅ ===")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as e:
        print(f"\n演示检查失败：{e}", file=sys.stderr)
        raise SystemExit(1)
