"""换灯取证的纯图算法：两条方向相反的比对链与最少装盒集合。

领域约定（与 app.solver 一致）
------------------------------
每条比对结论是一条有向边 ``u -> v``，表示布样 u 比 v 浅。

客户的争议是：同两块布样 x、y 在两盏灯下深浅顺序相反（同色异谱）。
因此需要：

* D65 结论图（原批次 ``active + locked`` 比对）中存在一条
  ``x ->* y`` 或 ``y ->* x`` 的链；
* TL84 结论图（另录比对）中存在一条方向相反的链；
* 装盒布样 = 两条链节点集合的并集，同一块只装一次，且并集块数最少。

最小化做法（本场景每批至多 14 块，子集枚举至多 2**12 = 4096 个含争议点的
集合）：枚举候选盒集合 B（必须含 x、y），分别在两张图的诱导子图 B 上做
可达性判定；取基数最小、再按节点 id 元组字典序、再按方向次序决胜的 B。
随后用确定性 BFS 取出两条最短链。最优性由子集枚举保证，不依赖启发式。

任一灯的结论图成环时，单向深浅链的语义不再可靠，调用方应直接提示环冲突；
本模块在规划入口先做环检测并返回 ``cycle_*`` 原因。
"""
from __future__ import annotations

import itertools
from collections import deque
from dataclasses import dataclass

from .solver import find_cycle

LAMP_D65 = "D65"
LAMP_TL84 = "TL84"


@dataclass(frozen=True)
class EdgeRef:
    """一条可用于成链的比对边；ref_id 是对应表的主键，供页面定位原始笔。"""

    u: int
    v: int
    ref_id: int
    source: str  # LAMP_D65（comparison.id）或 LAMP_TL84（tl84_comparison.id）


@dataclass
class Chain:
    lamp: str
    src: int
    dst: int
    steps: list[EdgeRef]

    @property
    def node_ids(self) -> list[int]:
        """链上有序节点：src, ..., dst。"""
        nodes = [self.src]
        nodes.extend(e.v for e in self.steps)
        return nodes


def find_path(nodes, edges, src: int, dst: int):
    """在给定节点集合的诱导子图上做确定性 BFS，返回 ``EdgeRef`` 有序列表。

    邻接按 ``(目标节点 id, 笔号)`` 排序，保证同一输入 always 得到同一条
    最短链；不可达返回 ``None``。
    """
    allowed = set(nodes)
    if src not in allowed or dst not in allowed:
        return None
    adj: dict[int, list[EdgeRef]] = {n: [] for n in allowed}
    for e in edges:
        if e.u in allowed and e.v in allowed:
            adj[e.u].append(e)
    for lst in adj.values():
        lst.sort(key=lambda e: (e.v, e.ref_id, e.source))

    parent: dict[int, tuple[int, EdgeRef]] = {}
    queue = deque([src])
    while queue:
        u = queue.popleft()
        if u == dst:
            break
        for e in adj[u]:
            if e.v not in parent and e.v != src:
                parent[e.v] = (u, e)
                queue.append(e.v)
    if dst != src and dst not in parent:
        return None

    steps: list[EdgeRef] = []
    cur = dst
    while cur != src:
        prev, edge = parent[cur]
        steps.append(edge)
        cur = prev
    steps.reverse()
    return steps


def cycle_nodes(nodes, edges) -> list[int] | None:
    """在边集上找一个环，返回环上节点 id 有序列表（首尾闭合），无环返回 None。"""
    return find_cycle(sorted(set(nodes)), [(e.u, e.v) for e in edges])


def _reach_map(x: int, y: int, d65_edges, tl84_edges, universe) -> dict[str, bool]:
    return {
        "d65_x_y": find_path(universe, d65_edges, x, y) is not None,
        "d65_y_x": find_path(universe, d65_edges, y, x) is not None,
        "tl_x_y": find_path(universe, tl84_edges, x, y) is not None,
        "tl_y_x": find_path(universe, tl84_edges, y, x) is not None,
    }


def plan_reversal(
    x: int,
    y: int,
    d65_edges: list[EdgeRef],
    tl84_edges: list[EdgeRef],
    all_nodes: list[int],
    *,
    allowed_nodes=None,
) -> dict:
    """求两灯之间证明 x/y 相反深浅的最优双链与最少装盒集合。

    参数
    ----
    x, y: 争议两块布样的 sample.id（顺序不影响结果，方向会自动尝试）。
    d65_edges / tl84_edges: 两灯当前结论边。
    all_nodes: 批次全部布样 id。
    allowed_nodes: 封盒后重核验时传入盒内登记的布样 id，把搜索/成环检测
                   严格限制在盒内；初次规划不传，即全批次范围。

    返回 dict，成功时含：
      ok=True, orientation, d65_chain, tl84_chain, box_nodes(有序),
      shared_nodes(两链共用), reach
    失败时含：
      ok=False, reason_code ∈ {cycle_d65, cycle_tl84, no_opposite_chain},
      cycle（成环节点）或 reach（各方向可达性）。
    """
    universe = sorted(set(all_nodes) if allowed_nodes is None
                      else set(allowed_nodes))
    d65 = [e for e in d65_edges if e.u in universe and e.v in universe]
    tl84 = [e for e in tl84_edges if e.u in universe and e.v in universe]

    cycle_d65 = cycle_nodes(universe, d65)
    if cycle_d65 is not None:
        return {"ok": False, "reason_code": "cycle_d65", "cycle": cycle_d65}
    cycle_tl = cycle_nodes(universe, tl84)
    if cycle_tl is not None:
        return {"ok": False, "reason_code": "cycle_tl84", "cycle": cycle_tl}

    reach = _reach_map(x, y, d65, tl84, universe)

    # 两种方向指派：D65 证 x→y 而 TL84 证 y→x，或反过来。
    orientations = [
        ("d65_x_to_y", x, y, y, x),
        ("d65_y_to_x", y, x, x, y),
    ]

    best_key = None
    best = None  # (orientation_name, d_chain, t_chain, box_tuple)
    others = [n for n in universe if n not in (x, y)]
    for rank, (name, ds, dd, ts, td) in enumerate(orientations):
        # 全局可达性快速闸门，避免无谓枚举。
        if find_path(universe, d65, ds, dd) is None:
            continue
        if find_path(universe, tl84, ts, td) is None:
            continue
        for mask in range(1 << len(others)):
            box_set = {x, y}
            for i, node in enumerate(others):
                if (mask >> i) & 1:
                    box_set.add(node)
            box_tuple = tuple(sorted(box_set))
            path_d = find_path(box_tuple, d65, ds, dd)
            if path_d is None:
                continue
            path_t = find_path(box_tuple, tl84, ts, td)
            if path_t is None:
                continue
            key = (len(box_tuple), box_tuple, rank)
            if best_key is None or key < best_key:
                best_key = key
                best = (
                    name,
                    Chain(LAMP_D65, ds, dd, path_d),
                    Chain(LAMP_TL84, ts, td, path_t),
                    box_tuple,
                )

    if best is None:
        return {"ok": False, "reason_code": "no_opposite_chain", "reach": reach}

    name, d_chain, t_chain, box_tuple = best
    shared = sorted(set(d_chain.node_ids) & set(t_chain.node_ids))
    return {
        "ok": True,
        "reason_code": None,
        "orientation": name,
        "d65_chain": d_chain,
        "tl84_chain": t_chain,
        "box_nodes": list(box_tuple),
        "shared_nodes": shared,
        "reach": reach,
    }
