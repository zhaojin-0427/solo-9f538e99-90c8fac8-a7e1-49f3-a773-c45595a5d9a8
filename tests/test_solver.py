"""核心算法测试：最小反馈弧集、成环检测、拓扑排序。

仅依赖标准库，可在无 Flask 的离线环境运行：
    python3 -m unittest discover -s tests -v
"""
import itertools
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.solver import find_cycle, min_feedback_arcs, topo_order  # noqa: E402


def brute_force_fas(nodes, raw_arcs):
    """枚举全部弧子集求最小删除代价（仅小规模用），返回 (cost, removed_keys)。"""
    merged = {}
    for u, v, w, removable, ids in raw_arcs:
        key = (u, v)
        if key not in merged:
            merged[key] = [w, removable]
        else:
            merged[key][0] += w
            merged[key][1] = merged[key][1] and removable
    keys = list(merged.keys())
    best_cost, best_set = None, None
    for r in range(len(keys) + 1):
        for subset in itertools.combinations(keys, r):
            if any(not merged[k][1] for k in subset):
                continue
            remaining = [k for k in keys if k not in subset]
            if find_cycle(nodes, remaining) is None:
                cost = sum(merged[k][0] for k in subset)
                if best_cost is None or cost < best_cost:
                    best_cost, best_set = cost, set(subset)
    return best_cost, best_set


class SolverTests(unittest.TestCase):

    def test_simple_three_cycle_cost_one(self):
        nodes = [1, 2, 3]
        arcs = [(1, 2, 1, True, [10]),
                (2, 3, 1, True, [11]),
                (3, 1, 1, True, [12])]
        r = min_feedback_arcs(nodes, arcs)
        self.assertTrue(r["feasible"])
        self.assertTrue(r["exact"])
        self.assertEqual(r["cost"], 1)
        self.assertEqual(len(r["record_ids"]), 1)
        # 删除后确实无环
        remaining = [(u, v) for (u, v, *_), k in
                     zip(arcs, [(1, 2), (2, 3), (3, 1)]) if k not in r["removed"]]
        self.assertIsNone(find_cycle(nodes, remaining))

    def test_two_disjoint_cycles_cost_two(self):
        nodes = [1, 2, 3, 4]
        arcs = [(1, 2, 1, True, [1]), (2, 1, 1, True, [2]),
                (3, 4, 1, True, [3]), (4, 3, 1, True, [4])]
        r = min_feedback_arcs(nodes, arcs)
        self.assertEqual(r["cost"], 2)
        self.assertEqual(len(r["record_ids"]), 2)

    def test_weighted_parallel_and_opposite_arcs(self):
        # 1→2 两笔（代价2），2→1 三笔（代价3），最优删 1→2
        nodes = [1, 2]
        arcs = [(1, 2, 1, True, [10]), (1, 2, 1, True, [11]),
                (2, 1, 1, True, [20]), (2, 1, 1, True, [21]),
                (2, 1, 1, True, [22])]
        r = min_feedback_arcs(nodes, arcs)
        self.assertEqual(r["cost"], 2)
        self.assertEqual(set(r["removed"]), {(1, 2)})
        self.assertEqual(sorted(r["record_ids"]), [10, 11])

    def test_locked_cycle_is_infeasible(self):
        nodes = [1, 2, 3]
        arcs = [(1, 2, 1, False, []),
                (2, 3, 1, False, []),
                (3, 1, 1, False, [])]
        r = min_feedback_arcs(nodes, arcs)
        self.assertFalse(r["feasible"])
        self.assertEqual(r["locked_cycle"], [1, 2, 3])

    def test_removable_arc_in_cycle_keeps_feasible(self):
        # 环上只要还有一条可删边，就仍可行（锁定边不会被选入删除集）
        nodes = [1, 2, 3]
        arcs = [(1, 2, 1, False, []),
                (2, 3, 1, False, []),
                (3, 1, 1, True, [9])]
        r = min_feedback_arcs(nodes, arcs)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["cost"], 1)
        self.assertEqual(r["record_ids"], [9])

    def test_locked_edge_forces_removal_elsewhere(self):
        # 1→2 锁定；环 1→2→3→1，只能删 2→3 或 3→1
        nodes = [1, 2, 3]
        arcs = [(1, 2, 1, False, []),
                (2, 3, 1, True, [10]),
                (3, 1, 1, True, [11])]
        r = min_feedback_arcs(nodes, arcs)
        self.assertTrue(r["feasible"])
        self.assertEqual(r["cost"], 1)
        self.assertNotIn((1, 2), r["removed"])

    def test_exhaustive_random_matches_brute_force(self):
        rng = random.Random(20261202)
        for trial in range(60):
            n = rng.randint(2, 5)
            nodes = list(range(n))
            pairs = list(itertools.permutations(nodes, 2))
            rng.shuffle(pairs)
            chosen = pairs[:rng.randint(1, len(pairs))]
            arcs = []
            rid = 0
            for u, v in chosen:
                rid += 1
                removable = rng.random() > 0.25
                arcs.append((u, v, rng.randint(1, 3), removable,
                             [rid] if removable else []))
            r = min_feedback_arcs(nodes, arcs)
            bf_cost, bf_removed = brute_force_fas(nodes, arcs)
            if bf_cost is None:
                self.assertFalse(r["feasible"])
            else:
                self.assertTrue(r["feasible"])
                self.assertEqual(r["cost"], bf_cost,
                                 f"trial {trial}: {arcs}")
                # 结果本身也必须无环
                remaining = [k for k in set((u, v) for u, v, *_ in arcs)
                             if k not in r["removed"]]
                self.assertIsNone(find_cycle(nodes, remaining))

    def test_fourteen_nodes_runs_fast(self):
        import time
        rng = random.Random(7)
        n = 14
        nodes = list(range(n))
        arcs = []
        rid = 0
        for u, v in itertools.combinations(nodes, 2):
            if rng.random() < 0.35:
                rid += 1
                if rng.random() < 0.5:
                    arcs.append((u, v, 1, True, [rid]))
                else:
                    arcs.append((v, u, 1, True, [rid]))
        t0 = time.time()
        r = min_feedback_arcs(nodes, arcs)
        self.assertLess(time.time() - t0, 10)
        if r["feasible"]:
            remaining = [k for k in set((u, v) for u, v, *_ in arcs)
                         if k not in r["removed"]]
            self.assertIsNone(find_cycle(nodes, remaining))

    def test_topo_order_and_layers(self):
        nodes = [1, 2, 3, 4]  # 已按 code 排好序的 id
        edges = [(1, 3), (2, 3), (3, 4)]
        order, layers = topo_order(nodes, edges)
        self.assertEqual(order, [1, 2, 3, 4])
        self.assertEqual(layers[1], 0)
        self.assertEqual(layers[2], 0)   # 1、2 同层，互不可比
        self.assertEqual(layers[3], 1)
        self.assertEqual(layers[4], 2)

    def test_topo_detects_cycle(self):
        order, layers = topo_order([1, 2], [(1, 2), (2, 1)])
        self.assertIsNone(order)
        self.assertIsNone(layers)


if __name__ == "__main__":
    unittest.main()
