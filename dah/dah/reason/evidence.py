"""证据图：证据/假设节点 + 四类关系边（确定性 id、可序列化、可审计）。

OWNED BY teammate: knowledge（reason 包）。设计目标：

- **确定性**：节点/边按插入顺序编号（ev1/ev2…、h1/h2…），同一输入两次构建得到
  完全相同的 id 与 `to_dict()`；
- **可审计**：每条边都带 `rule`（产生该关系的规则 id），据此可回溯「哪条规则用哪条
  证据支持了哪个假设」；
- **可序列化**：`to_dict()`/`from_dict()` 无损往返，便于写入证据链、跨进程传递与
  单测断言。

节点种类：
- `evidence`  证据节点（原始观测/日志片段/门禁输出）；`observation=True` 表示它是
  「需要被解释的正向观测」（最小诊断集的覆盖对象）；
- `hypothesis` 假设节点（候选根因）；`prior` 是 log-odds 先验。

边关系（`RELATIONS`）：
- `supports`   证据 → 假设（支持）
- `contradicts` 证据 → 假设（反驳/降权）
- `explains`   假设 → 证据（假设能解释该观测；最小诊断集按此覆盖）
- `precedes`   任意 → 任意（时序/因果先后，用于审计链）

公开接口：
    EvidenceGraph()
    .add_evidence(text, *, source="", weight=1.0, tags=None, meta=None, node_id="", observation=False) -> str
    .add_hypothesis(text, *, category="", prior=0.0, tags=None, meta=None, node_id="") -> str
    .link(src, dst, relation, *, weight=1.0, rule="") -> bool
    .get(node_id) / .nodes(kind=None) / .edges(...) / .supports(hyp) / .contradicts(hyp)
    .explains(hyp) / .observations() / .to_dict() / EvidenceGraph.from_dict(dict)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

__all__ = ["RELATIONS", "NODE_KINDS", "Node", "Edge", "EvidenceGraph"]

#: 允许的边关系（顺序即文档顺序，不参与排序）。
RELATIONS = ("supports", "contradicts", "explains", "precedes")

#: 节点种类。
NODE_KINDS = ("evidence", "hypothesis")

_DOMAIN_RELATIONS = {
    # relation -> (允许的 src 种类, 允许的 dst 种类)
    "supports": (("evidence", "hypothesis"), ("hypothesis",)),
    "contradicts": (("evidence", "hypothesis"), ("hypothesis",)),
    "explains": (("hypothesis",), ("evidence",)),
    "precedes": (NODE_KINDS, NODE_KINDS),
}

_NUMERIC_SUFFIX_RE = re.compile(r"^(?:ev|h)(\d+)$")


@dataclass
class Node:
    """证据图节点（证据或假设）。"""

    node_id: str
    kind: str = "evidence"
    text: str = ""
    source: str = ""
    category: str = ""
    prior: float = 0.0  # 假设的先验 log-odds（证据节点忽略）
    weight: float = 1.0  # 证据强度（0..2；假设节点忽略）
    tags: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    observation: bool = False  # 是否为「需要被解释的正向观测」

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "text": self.text,
            "source": self.source,
            "category": self.category,
            "prior": round(float(self.prior), 6),
            "weight": round(float(self.weight), 6),
            "tags": list(self.tags),
            "meta": dict(self.meta),
            "observation": bool(self.observation),
        }


@dataclass
class Edge:
    """证据图关系边。"""

    src: str
    dst: str
    relation: str
    weight: float = 1.0
    rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "src": self.src,
            "dst": self.dst,
            "relation": self.relation,
            "weight": round(float(self.weight), 6),
            "rule": self.rule,
        }


class EvidenceGraph:
    """确定性证据图（节点/边插入顺序即 id 顺序）。"""

    def __init__(self) -> None:
        self._nodes: dict[str, Node] = {}
        self._edges: list[Edge] = []
        self._edge_keys: set[tuple[str, str, str]] = set()
        self._ev_seq = 0
        self._h_seq = 0
        #: 图级元数据（如候选探针列表、上游输入摘要）；只放确定性可序列化内容。
        self.meta: dict[str, Any] = {}

    # ---------------------------------------------------------------- 节点
    def _next_evidence_id(self) -> str:
        self._ev_seq += 1
        return f"ev{self._ev_seq}"

    def _next_hypothesis_id(self) -> str:
        self._h_seq += 1
        return f"h{self._h_seq}"

    def _reserve_id(self, node_id: str, prefix: str) -> None:
        match = _NUMERIC_SUFFIX_RE.match(node_id)
        if not match:
            return
        number = int(match.group(1))
        if prefix == "ev" and node_id.startswith("ev"):
            self._ev_seq = max(self._ev_seq, number)
        elif node_id.startswith("h"):
            self._h_seq = max(self._h_seq, number)

    def add_evidence(
        self,
        text: str,
        *,
        source: str = "",
        weight: float = 1.0,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        node_id: str = "",
        observation: bool = False,
    ) -> str:
        """添加证据节点；不传 node_id 时按 ev1/ev2… 自动编号。"""

        return self._add_node(
            "evidence",
            text,
            source=source,
            category="",
            prior=0.0,
            weight=_clamp(weight, 0.0, 2.0),
            tags=tags,
            meta=meta,
            node_id=node_id,
            observation=observation,
        )

    def add_hypothesis(
        self,
        text: str,
        *,
        category: str = "",
        prior: float = 0.0,
        tags: list[str] | None = None,
        meta: dict[str, Any] | None = None,
        node_id: str = "",
        node_source: str = "",
    ) -> str:
        """添加假设节点；`prior` 为 log-odds 先验（0 表示不偏不倚）。"""

        return self._add_node(
            "hypothesis",
            text,
            source=node_source,
            category=category,
            prior=float(prior),
            weight=1.0,
            tags=tags,
            meta=meta,
            node_id=node_id,
            observation=False,
        )

    def _add_node(
        self,
        kind: str,
        text: str,
        *,
        source: str,
        category: str,
        prior: float,
        weight: float,
        tags: list[str] | None,
        meta: dict[str, Any] | None,
        node_id: str,
        observation: bool,
    ) -> str:
        if kind not in NODE_KINDS:
            raise ValueError(f"未知节点种类: {kind!r}")
        if node_id:
            if node_id in self._nodes:
                raise ValueError(f"节点 id 已存在: {node_id!r}")
        else:
            node_id = self._next_evidence_id() if kind == "evidence" else self._next_hypothesis_id()
        self._reserve_id(node_id, "ev" if kind == "evidence" else "h")
        self._nodes[node_id] = Node(
            node_id=node_id,
            kind=kind,
            text=str(text or ""),
            source=str(source or ""),
            category=str(category or ""),
            prior=round(float(prior), 6),
            weight=round(float(weight), 6),
            tags=[str(item) for item in (tags or [])],
            meta=dict(meta or {}),
            observation=bool(observation),
        )
        return node_id

    # ---------------------------------------------------------------- 边
    def link(
        self,
        src: str,
        dst: str,
        relation: str,
        *,
        weight: float = 1.0,
        rule: str = "",
    ) -> bool:
        """添加关系边；非法关系/未知节点/自环/重复边返回 False（不抛异常）。"""

        if relation not in RELATIONS:
            return False
        source_node = self._nodes.get(src)
        target_node = self._nodes.get(dst)
        if source_node is None or target_node is None:
            return False
        if src == dst:
            return False
        allowed_src, allowed_dst = _DOMAIN_RELATIONS[relation]
        if source_node.kind not in allowed_src or target_node.kind not in allowed_dst:
            return False
        key = (src, dst, relation)
        if key in self._edge_keys:
            return False
        self._edge_keys.add(key)
        self._edges.append(
            Edge(
                src=src,
                dst=dst,
                relation=relation,
                weight=round(float(weight), 6),
                rule=str(rule or ""),
            )
        )
        return True

    # ---------------------------------------------------------------- 查询
    def get(self, node_id: str) -> Node | None:
        return self._nodes.get(str(node_id or ""))

    def __contains__(self, node_id: object) -> bool:
        return str(node_id) in self._nodes

    def __len__(self) -> int:
        return len(self._nodes)

    def nodes(self, kind: str | None = None) -> list[Node]:
        """按 id 数字序返回节点（deterministic）。"""

        items = [node for node in self._nodes.values() if kind is None or node.kind == kind]
        items.sort(key=_node_sort_key)
        return items

    def evidence(self) -> list[Node]:
        return self.nodes("evidence")

    def hypotheses(self) -> list[Node]:
        return self.nodes("hypothesis")

    def evidence_ids(self) -> list[str]:
        return [node.node_id for node in self.evidence()]

    def hypothesis_ids(self) -> list[str]:
        return [node.node_id for node in self.hypotheses()]

    def edges(
        self,
        *,
        src: str = "",
        dst: str = "",
        relation: str = "",
    ) -> list[Edge]:
        """按插入顺序过滤返回边（插入顺序确定，故结果确定）。"""

        result: list[Edge] = []
        for edge in self._edges:
            if src and edge.src != src:
                continue
            if dst and edge.dst != dst:
                continue
            if relation and edge.relation != relation:
                continue
            result.append(edge)
        return result

    def outgoing(self, node_id: str, relation: str = "") -> list[str]:
        return [edge.dst for edge in self.edges(src=node_id, relation=relation)]

    def incoming(self, node_id: str, relation: str = "") -> list[str]:
        return [edge.src for edge in self.edges(dst=node_id, relation=relation)]

    def supports(self, hypothesis_id: str) -> list[str]:
        """支持该假设的证据/假设 id（按边插入顺序）。"""

        return self.incoming(hypothesis_id, "supports")

    def contradicts(self, hypothesis_id: str) -> list[str]:
        """反驳该假设的证据/假设 id（按边插入顺序）。"""

        return self.incoming(hypothesis_id, "contradicts")

    def explains(self, hypothesis_id: str) -> list[str]:
        """该假设能解释的观测 id（按边插入顺序）。"""

        return self.outgoing(hypothesis_id, "explains")

    def observations(self) -> list[str]:
        """需要被解释的正向观测（evidence 且 observation=True），按 id 数字序。"""

        items = [node for node in self._nodes.values() if node.kind == "evidence" and node.observation]
        items.sort(key=_node_sort_key)
        return [node.node_id for node in items]

    def has_edge(self, src: str, dst: str, relation: str) -> bool:
        return (str(src), str(dst), str(relation)) in self._edge_keys

    # ---------------------------------------------------------------- 序列化
    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [node.to_dict() for node in self.nodes()],
            "edges": [edge.to_dict() for edge in self._edges],
            "meta": dict(self.meta),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "EvidenceGraph":
        """宽松恢复：非法/缺字段的节点边被跳过，不抛异常。"""

        graph = cls()
        if not isinstance(data, dict):
            return graph
        for raw in data.get("nodes") or []:
            if not isinstance(raw, dict):
                continue
            node_id = str(raw.get("node_id") or "")
            kind = str(raw.get("kind") or "evidence")
            if not node_id or kind not in NODE_KINDS or node_id in graph._nodes:
                continue
            graph._nodes[node_id] = Node(
                node_id=node_id,
                kind=kind,
                text=str(raw.get("text") or ""),
                source=str(raw.get("source") or ""),
                category=str(raw.get("category") or ""),
                prior=round(_as_float(raw.get("prior"), 0.0), 6),
                weight=round(_as_float(raw.get("weight"), 1.0), 6),
                tags=[str(item) for item in (raw.get("tags") or [])],
                meta=dict(raw.get("meta") or {}),
                observation=bool(raw.get("observation")),
            )
            graph._reserve_id(node_id, "ev" if kind == "evidence" else "h")
        for raw in data.get("edges") or []:
            if not isinstance(raw, dict):
                continue
            graph.link(
                str(raw.get("src") or ""),
                str(raw.get("dst") or ""),
                str(raw.get("relation") or ""),
                weight=_as_float(raw.get("weight"), 1.0),
                rule=str(raw.get("rule") or ""),
            )
        meta = data.get("meta")
        if isinstance(meta, dict):
            graph.meta = dict(meta)
        return graph


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _node_sort_key(node: Node) -> tuple[int, int, str]:
    """排序键：证据在前、假设在后，同种类按数字 id（确定性）。"""

    kind_rank = 0 if node.kind == "evidence" else 1
    match = _NUMERIC_SUFFIX_RE.match(node.node_id)
    if match:
        return (kind_rank, int(match.group(1)), node.node_id)
    return (kind_rank, 10**9, node.node_id)


def _clamp(value: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, number))


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default
