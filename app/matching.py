"""补判核心算法。

读数统一表示为 dict: {"id", "source", "seq_no", "station", "seconds"}。
路线表示为站号列表 route（第 i 项 = 站次 i+1 要求的站号），允许重复站号。

规则：
1. 多余的读数可以跳过（不要求全部用上）。
2. 每个被认定的站次必须使用不同的读数（单源贪心天然满足；跨源拼接时显式去重）。
3. 认定序列的时间必须严格递增（秒数相等的读数不能连续使用）。

补判建议分页（每页最多 PAGE_SIZE 条）：
- 建议的规范顺序为 (站次 position, 备份秒数 seconds, 备份编号 seq_no)，
  与旧版整份 ``backup_suggestions`` 的排序完全一致。
- ``iter_backup_suggestions`` 是惰性生成器：按上述顺序逐个产出通过原规则
  可行性检验的候选项；``suggestions_page`` 只消费到本页末尾所需的候选，
  不会为全部备份演算整份清单。
- 所有页依次取完，其并集就是原规则下的全部可用项（由测试与旧实现对拍保证）。
"""
from __future__ import annotations

from typing import Iterator, Optional

#: 补判建议每页最多条数（需求约定）。
PAGE_SIZE = 30


def _greedy_scan(route: list[str], ordered: list[dict],
                 start_position: int = 1) -> tuple[list[Optional[dict]], int]:
    """在已按 (秒数, id) 排序且已完成时间窗过滤的读数上做贪心匹配。

    从 ``start_position``（1-based）开始匹配路线，保证段内秒数严格递增。
    返回 (按站次对齐的读数列表, 匹配到的站次数)；未匹配的位置为 None。
    """
    assignment: list[Optional[dict]] = []
    pos = start_position
    prev_seconds: Optional[int] = None
    for r in ordered:
        if pos > len(route):
            break
        if prev_seconds is not None and r["seconds"] <= prev_seconds:
            continue  # 同秒/更早读数不能接在上一认定之后（严格递增）
        if r["station"] == route[pos - 1]:
            assignment.append(r)
            prev_seconds = r["seconds"]
            pos += 1
    matched = pos - start_position
    assignment += [None] * (len(route) - start_position + 1 - matched)
    return assignment, matched


def _greedy_match(route: list[str], readings: list[dict],
                  start_position: int = 1,
                  before_seconds: Optional[int] = None,
                  after_seconds: Optional[int] = None,
                  exclude_ids: Optional[set[int]] = None
                  ) -> tuple[list[Optional[dict]], int]:
    """按时间顺序贪心匹配路线 station 的 start_position.. 段。

    跳过所有 seconds <= before_seconds（或 >= after_seconds）以及
    id 在 exclude_ids 中的读数；同时保证段内秒数严格递增。
    返回 (按站次对齐的读数列表, 匹配到的站次数)；未匹配的站次位置为 None。
    空段（start_position > len(route)）返回 ([], 0)。
    """
    exclude_ids = exclude_ids or set()
    if start_position > len(route):
        return [], 0
    usable = [
        r for r in readings
        if r["id"] not in exclude_ids
        and (before_seconds is None or r["seconds"] < before_seconds)
        and (after_seconds is None or r["seconds"] > after_seconds)
    ]
    usable.sort(key=lambda r: (r["seconds"], r["id"]))
    return _greedy_scan(route, usable, start_position)


def finger_only_match(route: list[str], card_readings: list[dict]
                      ) -> Optional[list[dict]]:
    """仅凭指卡读数能否凑齐整条路线。能则返回各站次的读数列表，否则 None。"""
    if not route:
        return []
    assignment, matched = _greedy_match(route, card_readings)
    if matched == len(route):
        return assignment
    return None


def _evaluate_pair(route: list[str], cards_sorted: list[dict],
                   backup: dict, position: int) -> Optional[dict]:
    """检验单个 (备份读数, 候选站次) 是否满足原规则。

    与旧版 ``backup_suggestions`` 内联的两段贪心检验逐条件一致：
    前缀站次 1..p-1 须能用秒数严格小于备份的指卡凑齐（贪心恰好在 p-1 处），
    后缀站次 p+1..n 须能用秒数严格大于备份的指卡凑齐。
    ``cards_sorted`` 为一次性按 (秒数, id) 排好的指卡读数，避免每条备份重排。
    """
    if not (1 <= position <= len(route)):
        return None
    if route[position - 1] != backup["station"]:
        return None

    boundary = backup["seconds"]
    prefix_pool = [r for r in cards_sorted if r["seconds"] < boundary]
    prefix, pre_ok = _greedy_scan(route, prefix_pool, start_position=1)
    if pre_ok != position - 1:
        return None

    suffix_pool = [r for r in cards_sorted if r["seconds"] > boundary]
    suffix, suf_ok = _greedy_scan(route, suffix_pool, start_position=position + 1)
    if suf_ok != len(route) - position:
        return None

    used_ids = {r["id"] for r in prefix if r}
    if any(r and r["id"] in used_ids for r in suffix):  # 防御性去重
        return None
    return {
        "backup": backup,
        "position": position,
        "prefix": prefix,
        "suffix": suffix,
    }


def iter_backup_suggestions(route: list[str],
                            card_readings: list[dict],
                            backup_readings: list[dict]
                            ) -> Iterator[dict]:
    """按规范顺序惰性产出全部“单条备份即可补齐”的建议。

    顺序：先站次（1..n），同站次内按 (备份秒数, 备份编号 seq_no, id)。
    指卡单独已能凑齐路线时不产出任何建议（沿用原规则）。
    调用方可以随时停止消费——未消费到的候选不会被演算。
    """
    if not route:
        return
    if finger_only_match(route, card_readings) is not None:
        return

    cards_sorted = sorted(card_readings, key=lambda r: (r["seconds"], r["id"]))
    for position in range(1, len(route) + 1):
        wanted_station = route[position - 1]
        candidates = [b for b in backup_readings if b["station"] == wanted_station]
        candidates.sort(key=lambda r: (r["seconds"], r["seq_no"], r["id"]))
        for backup in candidates:
            suggestion = _evaluate_pair(route, cards_sorted, backup, position)
            if suggestion is not None:
                yield suggestion


def backup_suggestions(route: list[str],
                       card_readings: list[dict],
                       backup_readings: list[dict]) -> list[dict]:
    """列出"单条备份即可补齐路线"的候选项（整份，供核对/对拍/小数据使用）。

    返回 [{"backup", "position", "prefix", "suffix"}, ...]，
    按 (站次, 秒数, 备份编号) 排序，同一备份可补多个站次时分行列出。
    分页场景请用 ``suggestions_page`` 按需取页。
    """
    suggestions = list(iter_backup_suggestions(route, card_readings, backup_readings))
    suggestions.sort(key=lambda s: (
        s["position"], s["backup"]["seconds"], s["backup"]["seq_no"]
    ))
    return suggestions


def suggestions_page(route: list[str],
                     card_readings: list[dict],
                     backup_readings: list[dict],
                     page: int = 1,
                     page_size: int = PAGE_SIZE
                     ) -> tuple[list[dict], bool]:
    """取第 ``page`` 页建议（1-based），每页最多 ``page_size`` 条。

    只演算到本页窗口结束所需的候选；返回 (本页建议列表, 是否还有下一页)。
    页码非法时归一到第 1 页；超出末页时返回空列表且 has_next=False。
    """
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    try:
        page_size = int(page_size)
    except (TypeError, ValueError):
        page_size = PAGE_SIZE
    if page_size < 1:
        page_size = PAGE_SIZE

    offset = (page - 1) * page_size
    page_items: list[dict] = []
    has_next = False
    for index, suggestion in enumerate(
        iter_backup_suggestions(route, card_readings, backup_readings)
    ):
        if index < offset:
            continue  # 跳过前面页的有效项（仍需经过其可行性判定以保持顺序）
        page_items.append(suggestion)
        if len(page_items) > page_size:
            has_next = True
            page_items = page_items[:page_size]
            break
    return page_items, has_next


def full_assignment(route: list[str],
                    card_readings: list[dict],
                    backup: Optional[dict],
                    position: int) -> Optional[list[dict]]:
    """认定使用备份 backup 补在站次 position 后的完整过站序列。

    站次 position 用备份，其余站次全部用指卡；时间严格递增且读数不重复。
    无法成立时返回 None。提交确认时只对所选的这一个 (备份, 站次) 调用本函数，
    不再枚举整份建议。
    """
    if not route:
        return None
    if not (1 <= position <= len(route)):
        return None
    if backup is None or route[position - 1] != backup["station"]:
        return None

    prefix, pre_ok = _greedy_match(
        route, card_readings,
        start_position=1, before_seconds=backup["seconds"],
    )
    if pre_ok != position - 1:
        return None
    suffix, suf_ok = _greedy_match(
        route, card_readings,
        start_position=position + 1, after_seconds=backup["seconds"],
    )
    if suf_ok != len(route) - position:
        return None

    used = {r["id"] for r in prefix if r}
    if backup["id"] in used:
        return None
    assignment: list[dict] = [r for r in prefix if r is not None]
    assignment.append(backup)
    for r in suffix:
        if r is None or r["id"] in used:
            return None
        used.add(r["id"])
        assignment.append(r)
    return assignment


def skipped_readings(route: list[str], card_readings: list[dict],
                     backup_readings: list[dict],
                     assignment: list[dict]) -> list[dict]:
    """未被认定使用的多余读数（可跳过的那些）。"""
    used_ids = {r["id"] for r in assignment}
    return [r for r in (*card_readings, *backup_readings) if r["id"] not in used_ids]
