"""排色阶核心算法。

领域约定
--------
每个比对结论是一条有向边 u -> v，表示布样 u 比 v 浅。
同一对布样可比多次，因此可能存在平行边，甚至方向相反的矛盾边。

* 让全部比对结论无环，等价于找一个最小反馈弧集（minimum FAS）：
  删掉（=重新比对）的边数最少。这是 NP-hard 问题，本场景至多 14 块布样、
  至多 14*13/2=91 对，采用“环上分支 + 贪心界 + 记忆化”的精确分支限界，
  并设置状态数保护；极端情况下回退到贪心解（返回 exact=False）。
* 锁定边（locked）不允许进入重比清单：若仅由锁定边即可成环，
  则问题无解，交由调用方报冲突并停发新单。
* 排序在“未被领走”的有效边（active + locked）上做确定性拓扑排序，
  并按最长路径给出分层，同层布样之间无已知深浅关系。
"""
from __future__ import annotations

import bisect
from dataclasses import dataclass

STATE_LIMIT = 200_000  # 分支限界搜索状态数保护


@dataclass(frozen=True)
class MergedArc:
    u: int
    v: int
    weight: int                 # 该方向上可重比的笔数（=删除代价）
    removable: bool             # 是否存在锁定边；有锁定边则不可删
    record_ids: tuple           # 被列入重比时对应的 comparison.id 集合


def find_cycle(nodes, arcs):
    """在给定边集上找一个环，返回环上节点 id 的有序列表，无环返回 None。

    arcs: 可迭代的 (u, v) 或带 u/v 属性的对象。
    返回形如 [n0, n1, ..., nk]，其中 n0..nk 依次相连，nk -> n0 闭合。
    """
    adj: dict[int, list[int]] = {n: [] for n in nodes}
    for a in arcs:
        u = a.u if hasattr(a, "u") else a[0]
        v = a.v if hasattr(a, "v") else a[1]
        if u in adj and v in adj:
            adj[u].append(v)
    for lst in adj.values():
        lst.sort()

    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in nodes}
    stack: list[int] = []

    def dfs(u: int):
        color[u] = GRAY
        stack.append(u)
        for v in adj[u]:
            if color[v] == GRAY:
                idx = stack.index(v)
                return stack[idx:]
            if color[v] == WHITE:
                found = dfs(v)
                if found is not None:
                    return found
        stack.pop()
        color[u] = BLACK
        return None

    for n in sorted(nodes):
        if color[n] == WHITE:
            found = dfs(n)
            if found is not None:
                return found
    return None


def _cycle_arc_set(cycle_nodes, arc_index):
    """取出环上涉及的有向边 key 集合 {(u,v), ...}。"""
    keys = set()
    k = len(cycle_nodes)
    for i in range(k):
        key = (cycle_nodes[i], cycle_nodes[(i + 1) % k])
        if key in arc_index:
            keys.add(key)
    return keys


def _merge_arcs(raw_arcs):
    """合并平行边。

    同一方向上可能同时存在锁定笔与可重比笔：
    * 只要该方向还有可重比（removable=True）的笔，整边就仍可删；
    * 删除代价 = 可重比笔数（锁定笔无需重比，不计代价）；
    * record_ids 只收集可重比笔，锁定笔不进重比清单。
    """
    merged: dict[tuple[int, int], MergedArc] = {}
    for u, v, weight, removable, rec_ids in raw_arcs:
        key = (u, v)
        old = merged.get(key)
        if old is None:
            merged[key] = MergedArc(
                u, v,
                weight if removable else 0,
                removable,
                tuple(sorted(rec_ids)) if removable else (),
            )
        else:
            merged[key] = MergedArc(
                u, v,
                old.weight + (weight if removable else 0),
                old.removable or removable,
                tuple(sorted(set(old.record_ids) |
                             (set(rec_ids) if removable else set()))),
            )
    return merged


def greedy_feedback_arcs(nodes, merged: dict[tuple[int, int], MergedArc]):
    """贪心：每轮找一个环，删环上代价最小且可删的边，直到无环。

    返回 (删除边 key 集合, 总代价, 是否可行)。遇到不可拆的锁定环返回不可行。
    """
    remaining = set(merged.keys())
    removed: set[tuple[int, int]] = set()
    total = 0
    while True:
        cycle = find_cycle(nodes, [merged[k] for k in remaining])
        if cycle is None:
            return removed, total, True
        candidates = [k for k in _cycle_arc_set(cycle, merged)
                      if k in remaining and merged[k].removable]
        if not candidates:
            return removed, total, False
        best = min(candidates, key=lambda k: (merged[k].weight, k))
        remaining.discard(best)
        removed.add(best)
        total += merged[best].weight


def min_feedback_arcs(nodes, raw_arcs):
    """求最小反馈弧集。

    raw_arcs: 列表，元素为 (u, v, weight, removable, record_ids)。
    返回 dict：
      feasible: 是否存在可拆方案（False 表示锁定边自己成环）
      exact:    是否为已证明的最优解
      removed:  被删边 key 集合 {(u, v)}
      cost:     被删边的权重之和（=重比笔数）
      record_ids: 需要重比的 comparison.id 有序列表
    """
    merged = _merge_arcs(raw_arcs)
    node_set = sorted(nodes)

    # 锁定边自身成环 → 无解。注意要在“原始锁定边”上检测：
    # 同一方向上即使另有可重比笔，只要锁定边自己成环，环就拆不掉。
    locked_only = [MergedArc(u, v, 0, False, ())
                   for (u, v, _w, removable, _ids) in raw_arcs
                   if not removable]
    locked_cycle = find_cycle(node_set, locked_only)
    if locked_cycle is not None:
        return {
            "feasible": False, "exact": True, "removed": set(),
            "cost": None, "record_ids": [], "locked_cycle": locked_cycle,
        }

    greedy_removed, greedy_cost, feasible = greedy_feedback_arcs(node_set, merged)
    if not feasible:  # 防御性：正常情况下前面的锁定环检查已覆盖
        return {
            "feasible": False, "exact": True, "removed": set(),
            "cost": None, "record_ids": [], "locked_cycle": None,
        }

    state_count = 0
    aborted = False
    # 记忆化：子问题（剩余边集）→（局部最优代价，局部删除集）。
    # 子问题只依赖 remaining，与到达路径无关，可安全复用，且不与全局界混用。
    memo: dict[frozenset, tuple[int, frozenset]] = {}

    def dfs(remaining: frozenset) -> tuple[int, frozenset]:
        nonlocal state_count, aborted
        if aborted:
            return 10**9, frozenset()
        state_count += 1
        if state_count > STATE_LIMIT:
            aborted = True
            return 10**9, frozenset()
        if remaining in memo:
            return memo[remaining]
        cycle = find_cycle(node_set, [merged[k] for k in remaining])
        if cycle is None:
            memo[remaining] = (0, frozenset())
            return memo[remaining]
        candidates = sorted(
            (k for k in _cycle_arc_set(cycle, merged)
             if k in remaining and merged[k].removable),
            key=lambda k: (merged[k].weight, k),
        )
        local_best_cost = 10**9
        local_best_removed: frozenset = frozenset()
        for key in candidates:
            arc = merged[key]
            sub_cost, sub_removed = dfs(remaining - {key})
            if sub_cost >= 10**9:
                continue
            cost = arc.weight + sub_cost
            if cost < local_best_cost:
                local_best_cost = cost
                local_best_removed = frozenset({key}) | sub_removed
        if local_best_cost < 10**9:
            memo[remaining] = local_best_cost, local_best_removed
        else:
            memo[remaining] = local_best_cost, frozenset()
        return memo[remaining]

    exact_cost, exact_removed = dfs(frozenset(merged.keys()))

    if aborted or exact_cost >= 10**9:
        chosen_removed, chosen_cost, exact = greedy_removed, greedy_cost, False
    else:
        chosen_removed, chosen_cost = set(exact_removed), exact_cost
        exact = True
        # 兜底校验：精确解必须真的让图无环，否则回退贪心
        check_edges = [merged[k] for k in merged if k not in chosen_removed]
        if find_cycle(node_set, check_edges) is not None:
            chosen_removed, chosen_cost, exact = greedy_removed, greedy_cost, False

    record_ids: set[int] = set()
    for key in chosen_removed:
        record_ids.update(merged[key].record_ids)
    return {
        "feasible": True,
        "exact": exact,
        "removed": chosen_removed,
        "cost": chosen_cost,
        "record_ids": sorted(record_ids),
        "locked_cycle": None,
    }


def topo_order(nodes, edges):
    """确定性拓扑排序（Kahn；nodes 已按 code 排序，平局按 id 出队）。

    edges: (u, v) 可迭代。
    返回 (ordered_ids, layers)；layers[node] = 最长路径层数（0 起），
    同层节点之间没有已知道路，页面上标注“同层/顺序未定”。
    若图中有环返回 (None, None)。
    """
    adj: dict[int, set[int]] = {n: set() for n in nodes}
    indeg: dict[int, int] = {n: 0 for n in nodes}
    for u, v in edges:
        if v not in adj or u not in adj:
            continue
        if v not in adj[u]:
            adj[u].add(v)
            indeg[v] += 1

    available = sorted(n for n in nodes if indeg[n] == 0)
    order: list[int] = []
    layer = {n: 0 for n in nodes}
    while available:
        u = available.pop(0)
        order.append(u)
        for v in sorted(adj[u]):
            layer[v] = max(layer[v], layer[u] + 1)
            indeg[v] -= 1
            if indeg[v] == 0:
                bisect.insort(available, v)
    if len(order) != len(nodes):
        return None, None
    layers = {n: layer[n] for n in nodes}
    return order, layers
