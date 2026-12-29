#!/usr/bin/env python
"""Diagnose decoder throughput per step from DSH v4 session files.

The point of this tool: separate *model generation time* from *tool execution
time*, so "the leader feels slower than a subagent" becomes measurable.

Per step it pairs
    step/start            (time the model request starts)
    assistant/message     (time the assistant answer lands)
    step/end              (token usage of that step)
and reports
    gen_ms      = assistant.time - step.start        (thinking + generation)
    out_tok     = completion tokens (includes reasoning tokens)
    tok/s       = out_tok / gen_ms                    (what the provider bills)
    vis_chars   = characters of visible text
    vis_tok/s   = visible_chars/3.5 / gen_ms          (what the user sees streaming)

If tok/s is flat but vis_tok/s collapses as context grows, the model is
spending the budget on reasoning instead of visible output.

Usage:
    python scripts/diag_session_tps.py DIR [DIR ...]
    python scripts/diag_session_tps.py --buckets DIR ...
    python scripts/diag_session_tps.py --schema DIR
    python scripts/diag_session_tps.py --json DIR ...
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

try:
    import zstandard
except ImportError:  # pragma: no cover
    zstandard = None


# ---------------------------------------------------------------- io
def read_zstd_lines(path: Path) -> list[str]:
    data = path.read_bytes()
    out = bytearray()
    dec = zstandard.ZstdDecompressor()
    while data:
        dobj = dec.decompressobj()
        out += dobj.decompress(data)
        data = dobj.unused_data
    return out.decode("utf-8", "replace").splitlines()


def load_session(path: Path) -> list[dict]:
    recs: list[dict] = []
    for line in read_zstd_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "type" in obj:
            recs.append(obj)
    return recs


def resolve(p: Path) -> Path:
    if p.is_file():
        return p
    cand = p / "session.v4.jsonl.zstd"
    if cand.exists():
        return cand
    hits = sorted(p.rglob("session*.zstd"))
    if not hits:
        raise SystemExit(f"没有 session 文件: {p}")
    return hits[0]


# ---------------------------------------------------------------- helpers
def g(d, *names, default=None):
    for n in names:
        if isinstance(d, dict) and n in d and d[n] is not None:
            return d[n]
    return default


def find_usage(rec: dict) -> dict | None:
    """Token usage may sit on the record itself or nested under data/message."""
    for node in (rec, rec.get("data"), rec.get("data", {}).get("message") if isinstance(rec.get("data"), dict) else None):
        if not isinstance(node, dict):
            continue
        for key in ("usage", "tokens", "metrics"):
            v = node.get(key)
            if isinstance(v, dict) and any(
                k in v for k in ("inputTokens", "promptTokens", "outputTokens", "completionTokens")
            ):
                return v
    return None


def ints(u: dict) -> tuple[int, int, int, int]:
    """(uncached_in, cache_read, out, reasoning)"""
    def n(*names):
        for name in names:
            v = u.get(name)
            if v is not None:
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return 0
        return 0

    return (
        n("inputTokens", "promptTokens", "input_tokens", "prompt_tokens"),
        n("cacheReadTokens", "cachedTokens", "cache_read_tokens", "promptCacheHitTokens"),
        n("outputTokens", "completionTokens", "output_tokens", "completion_tokens"),
        n("reasoningTokens", "reasoning_tokens", "thinkingTokens"),
    )


def visible_chars(msg: dict) -> tuple[int, int]:
    """(visible text chars, tool-call count) of an assistant message."""
    chars = calls = 0
    for part in g(msg, "content", default=[]) or []:
        if not isinstance(part, dict):
            continue
        t = part.get("type")
        if t == "text":
            chars += len(part.get("text") or "")
        elif t in ("tool-call", "tool_use", "toolCall"):
            calls += 1
    return chars, calls


# ---------------------------------------------------------------- analysis
def steps_of(path: Path) -> dict:
    recs = load_session(path)
    meta = {"file": str(path), "origin": "?", "parent": None, "effort": None, "maxTokens": None}
    for r in recs:
        if r.get("type") == "session":
            meta["origin"] = r.get("origin") or "?"
            meta["parent"] = r.get("parentSession")
            meta["id"] = r.get("id")
        elif r.get("type") == "subagent/descriptor":
            d = r.get("data") or {}
            meta["effort"] = d.get("agentReasoningEffort") or meta["effort"]
            meta["model"] = d.get("agentModel") or meta.get("model")
        elif r.get("type") == "request/header":
            cfg = g(r.get("data") or {}, "header", "config", default={}) or {}
            meta["provider"] = cfg.get("provider") or meta.get("provider")
            meta["model"] = cfg.get("model") or meta.get("model")
            meta["effort"] = cfg.get("reasoningEffort") or meta["effort"]
            meta["maxTokens"] = cfg.get("maxTokens") or meta.get("maxTokens")

    starts: dict[tuple, int] = {}
    ends: dict[tuple, dict] = {}
    end_times: dict[tuple, int] = {}
    for r in recs:
        d = r.get("data") or {}
        if not isinstance(d, dict):
            continue
        key = (d.get("turn"), d.get("step"))
        if r["type"] == "step/start":
            starts[key] = r.get("time")
        elif r["type"] == "step/end":
            end_times[key] = r.get("time")
            u = find_usage(r)
            if u:
                ends[key] = u

    steps: list[dict] = []
    for r in recs:
        if r.get("type") != "assistant/message":
            continue
        d = r.get("data") or {}
        key = (d.get("turn"), d.get("step"))
        msg = d.get("message") or {}
        chars, calls = visible_chars(msg)
        u = find_usage(r) or ends.get(key) or {}
        cin, cache, out, reas = ints(u)
        t0, t1 = starts.get(key), r.get("time")
        gen_ms = (t1 - t0) if (t0 and t1 and t1 > t0) else None
        t2 = end_times.get(key)
        wall_ms = (t2 - t0) if (t0 and t2 and t2 > t0) else gen_ms
        tool_ms = (wall_ms - gen_ms) if (wall_ms and gen_ms) else None
        steps.append(
            {
                "turn": key[0],
                "step": key[1],
                "t_ms": t1,
                "prompt": cin + cache,
                "uncached": cin,
                "cache": cache,
                "out": out,
                "reasoning": reas,
                "chars": chars,
                "calls": calls,
                "gen_ms": gen_ms,
                "wall_ms": wall_ms,
                "tool_ms": tool_ms,
                "tps": (out / (gen_ms / 1000)) if (gen_ms and out) else None,
                "e2e_tps": (out / (wall_ms / 1000)) if (wall_ms and out) else None,
                "vis_chars_s": (chars / (gen_ms / 1000)) if (gen_ms and chars) else None,
            }
        )
    meta["steps"] = steps
    return meta


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    vals = sorted(vals)
    k = max(0, min(len(vals) - 1, int(round((p / 100.0) * (len(vals) - 1)))))
    return vals[k]


def trend_report(items: list[dict], window: int = 10) -> None:
    """Median generation speed per turn window, with the context size it ran at.

    A falling tok/s that tracks a rising prompt is context cost; a flat tok/s
    with a rising prompt is not.
    """
    by_turn: dict[int, list[dict]] = {}
    for s in items:
        if s.get("tps") and s.get("turn") is not None:
            by_turn.setdefault(int(s["turn"]), []).append(s)
    turns = sorted(by_turn)
    if not turns:
        return
    print(f"   per-turn trend (每 {window} 轮聚合) — context 涨了速度掉了吗")
    print(f"   {'turns':>12} {'steps':>6} {'prompt med':>11} {'tok/s med':>10} {'e2e med':>8} {'out med':>8}")
    groups: list[list[int]] = [turns[i:i + window] for i in range(0, len(turns), window)]
    for grp in groups:
        sel = [s for t in grp for s in by_turn[t]]
        if not sel:
            continue
        tps = [s["tps"] for s in sel if s.get("tps")]
        e2e = [s["e2e_tps"] for s in sel if s.get("e2e_tps")]
        print(
            f"   {grp[0]:>5}-{grp[-1]:<6} {len(sel):>6} "
            f"{statistics.median([s['prompt'] for s in sel]):>11,.0f} "
            f"{statistics.median(tps):>10.1f} "
            f"{statistics.median(e2e) if e2e else 0:>8.1f} "
            f"{statistics.median([s['out'] for s in sel]):>8,.0f}"
        )
    print()


def bucket_report(items: list[dict], buckets=(0, 50000, 100000, 200000, 300000, 500000)) -> None:
    print("   context-size buckets (prompt tokens → generation speed)")
    print(f"   {'prompt range':>16} {'n':>4} {'tok/s med':>10} {'vis char/s med':>15} {'out med':>8}")
    for lo, hi in zip(buckets, buckets[1:]):
        sel = [s for s in items if lo <= s["prompt"] < hi and s["tps"]]
        if not sel:
            continue
        print(
            f"   {lo:>7,}-{hi:<8,} {len(sel):>4} "
            f"{statistics.median([s['tps'] for s in sel]):>10.1f} "
            f"{statistics.median([s['vis_chars_s'] for s in sel if s['vis_chars_s']] or [0]):>15.0f} "
            f"{statistics.median([s['out'] for s in sel]):>8,.0f}"
        )
    print()


def split_report(steps: list[dict], split_ms: float) -> None:
    """Compare two eras of the same session (e.g. before/after a model switch).

    Bucket-matched comparison is the only fair one: a raw average conflates
    "different model" with "longer context".
    """
    before = [s for s in steps if s.get("t_ms") and s["t_ms"] < split_ms and s.get("tps")]
    after = [s for s in steps if s.get("t_ms") and s["t_ms"] >= split_ms and s.get("tps")]
    for name, sel in (("切换前", before), ("切换后", after)):
        if not sel:
            print(f"   [{name}] 没有数据")
            continue
        tps = [s["tps"] for s in sel]
        print(
            f"   [{name}] n={len(sel):<5} prompt med={statistics.median([s['prompt'] for s in sel]):>9,.0f}  "
            f"tok/s p50={statistics.median(tps):>6.1f}  p10={pct(tps,10):>6.1f}  p90={pct(tps,90):>6.1f}  "
            f"out med={statistics.median([s['out'] for s in sel]):>6,.0f}"
        )
    print("   同上下文规模对照（这才是公平比较）")
    print(f"   {'prompt range':>16} {'切换前 tok/s':>14} {'n':>5} {'切换后 tok/s':>14} {'n':>5} {'倍数':>7}")
    edges = (0, 50000, 100000, 200000, 300000, 500000, 10**9)
    for lo, hi in zip(edges, edges[1:]):
        b = [s["tps"] for s in before if lo <= s["prompt"] < hi]
        a = [s["tps"] for s in after if lo <= s["prompt"] < hi]
        if len(b) < 5 or len(a) < 5:
            continue
        mb, ma = statistics.median(b), statistics.median(a)
        print(f"   {lo:>7,}-{hi:<8,} {mb:>14.1f} {len(b):>5} {ma:>14.1f} {len(a):>5} {mb / ma:>6.2f}x")
    print()


def report(meta: dict, tail: int, buckets: bool, as_json: bool, trend: bool = False,
           split_ms: float | None = None) -> None:
    steps = meta["steps"]
    label = Path(meta["file"]).parent.name
    head = (
        f"== {label}\n"
        f"   origin={meta['origin']}  parent={meta.get('parent')}  "
        f"model={meta.get('model')}  effort={meta['effort']}  maxTokens={meta['maxTokens']}"
    )
    print(head)
    if not steps:
        print("   (无 step 数据)\n")
        return
    prompts = [s["prompt"] for s in steps]
    outs = [s["out"] for s in steps]
    tps = [s["tps"] for s in steps if s["tps"]]
    vis = [s["vis_chars_s"] for s in steps if s["vis_chars_s"]]
    print(f"   steps={len(steps)}  prompt: last={prompts[-1]:,} max={max(prompts):,}")
    print(f"   output: total={sum(outs):,}  median/step={statistics.median(outs):,.0f}")
    if tps:
        print(
            f"   generation tok/s : p50={statistics.median(tps):.1f}  p10={pct(tps,10):.1f}  "
            f"p90={pct(tps,90):.1f}  max={max(tps):.1f}"
        )
    if vis:
        print(f"   visible char/s   : p50={statistics.median(vis):.0f}  p10={pct(vis,10):.0f}  p90={pct(vis,90):.0f}")
    e2e = [s["e2e_tps"] for s in steps if s.get("e2e_tps")]
    if e2e:
        gen_sum = sum(s["gen_ms"] for s in steps if s["gen_ms"])
        wall_sum = sum(s["wall_ms"] for s in steps if s.get("wall_ms"))
        share = 100.0 * gen_sum / wall_sum if wall_sum else 0.0
        agg = sum(s["out"] for s in steps) / (wall_sum / 1000.0) if wall_sum else 0.0
        print(
            f"   end-to-end tok/s : p50={statistics.median(e2e):.1f}  p10={pct(e2e,10):.1f}  p90={pct(e2e,90):.1f}"
            f"   (model generation = {share:.0f}% of step wall time)"
        )
        print(f"   全步累加速率   : {agg:.1f} tok/s  (= 总输出 tokens / 总墙钟，含工具执行)")
    if split_ms:
        split_report(steps, split_ms)
    if trend:
        trend_report(steps)
    if buckets:
        bucket_report([s for s in steps if s["prompt"]])
    if as_json:
        print(json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"   {'turn/step':>10} {'prompt':>9} {'out':>7} {'chars':>7} {'calls':>5} {'gen_ms':>8} {'tok/s':>7} {'ch/s':>7}")
    for s in steps[-tail:]:
        gen = "-" if not s["gen_ms"] else f"{s['gen_ms']:,.0f}"
        tps_s = "-" if not s["tps"] else f"{s['tps']:.1f}"
        chs = "-" if not s["vis_chars_s"] else f"{s['vis_chars_s']:.0f}"
        print(
            f"   {s['turn']}/{s['step']:<8} {s['prompt']:>9,} {s['out']:>7,} {s['chars']:>7,} "
            f"{s['calls']:>5} {gen:>8} {tps_s:>7} {chs:>7}"
        )
    print()


def tool_usage(path: Path) -> list[dict]:
    """How much context each tool has permanently consumed in this session.

    Tool results are never forgotten: every character a tool returns is
    re-sent on every later request.  Ranking tools by cumulative characters
    shows which ones actually drive context growth (and therefore the
    decoder slowdown).
    """
    recs = load_session(path)
    names: dict[str, str] = {}
    call_times: dict[str, float] = {}
    for r in recs:
        if r.get("type") == "tool/call":
            d = r.get("data") or {}
            if d.get("callId"):
                names[d["callId"]] = d.get("name") or "?"
                if r.get("time"):
                    call_times[d["callId"]] = r["time"]
    agg: dict[str, dict] = {}
    for r in recs:
        if r.get("type") != "tool/result":
            continue
        d = r.get("data") or {}
        msg = d.get("message") or {}
        cid = d.get("toolCallId") or (msg.get("source") or {}).get("callId")
        name = names.get(cid, "?")
        chars = 0
        for part in msg.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                chars += len(part.get("text") or "")
        t0, t1 = call_times.get(cid), r.get("time")
        ms = (t1 - t0) if (t0 and t1 and t1 > t0) else 0
        row = agg.setdefault(name, {"name": name, "count": 0, "chars": 0, "max": 0, "ms": 0.0})
        row["count"] += 1
        row["chars"] += chars
        row["max"] = max(row["max"], chars)
        row["ms"] += ms
    rows = sorted(agg.values(), key=lambda x: -x["chars"])
    total = sum(x["chars"] for x in rows) or 1
    for x in rows:
        x["share"] = 100.0 * x["chars"] / total
        x["tok_est"] = int(x["chars"] / 3.5)
    return rows


def report_tool_time(rows: list[dict], top: int = 12) -> None:
    """Which tools own the wall clock (the non-generation share of a turn)."""
    total = sum(x["ms"] for x in rows) or 1
    rows = sorted(rows, key=lambda x: -x["ms"])
    print(f"   工具执行累计墙钟: {total / 1000:.0f}s ({total / 3600000:.2f}h)")
    print(f"   {'tool':>22} {'calls':>6} {'总秒数':>10} {'占比':>7} {'均次ms':>9} {'最慢ms':>10}")
    for x in rows[:top]:
        avg = x["ms"] / x["count"] if x["count"] else 0
        print(
            f"   {x['name'][:22]:>22} {x['count']:>6} {x['ms'] / 1000:>10,.0f} "
            f"{100.0 * x['ms'] / total:>6.1f}% {avg:>9,.0f} {x['max']:>10,}"
        )
    print()


def report_tools(rows: list[dict], top: int = 14) -> None:
    total = sum(x["chars"] for x in rows)
    print(f"   工具输出累计占用上下文: {total:,} 字符 ≈ {int(total / 3.5):,} tokens")
    print(f"   {'tool':>22} {'calls':>6} {'chars':>12} {'≈tokens':>10} {'share':>7} {'max/次':>9}")
    for x in rows[:top]:
        print(
            f"   {x['name'][:22]:>22} {x['count']:>6} {x['chars']:>12,} {x['tok_est']:>10,} "
            f"{x['share']:>6.1f}% {x['max']:>9,}"
        )
    rest = rows[top:]
    if rest:
        print(
            f"   {'(其余 %d 个工具)' % len(rest):>22} {sum(r['count'] for r in rest):>6} "
            f"{sum(r['chars'] for r in rest):>12,} {int(sum(r['chars'] for r in rest) / 3.5):>10,}"
        )
    print()


def report_header(path: Path) -> None:
    """Print the request config(s) the session actually ran with, in order.

    A session can be routed through more than one provider/model (model switch,
    fallback, or plan change).  Ordering by time shows whether throughput
    changed because the route changed.
    """
    recs = load_session(path)
    from datetime import datetime, timezone

    def ts(ms) -> str:
        if not ms:
            return "?"
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone().strftime("%m-%d %H:%M:%S")

    seq: list[tuple[object, str, str, str]] = []
    for r in recs:
        d = r.get("data") or {}
        if r.get("type") == "request/context":
            seq.append((r.get("time"), "context", f"{d.get('provider')} / {d.get('model')}", f"window={d.get('contextWindow')}"))
        elif r.get("type") == "request/header":
            h = d.get("header") or {}
            cfg = h.get("config") or {}
            tools = h.get("tools")
            seq.append(
                (
                    r.get("time"),
                    "header ",
                    f"{cfg.get('provider')} / {cfg.get('model')}",
                    f"effort={cfg.get('reasoningEffort')} maxTokens={cfg.get('maxTokens')} tools={len(tools) if isinstance(tools, list) else '?'}",
                )
            )
    if not seq:
        print("   (没有 request/header 或 request/context 记录)")
        return
    # collapse consecutive identical provider/model pairs
    runs: list[dict] = []
    for t, kind, route, extra in seq:
        if kind == "header " and runs and runs[-1]["route"] == route:
            runs[-1]["count"] += 1
            runs[-1]["last"] = t
            continue
        if kind == "context" and runs and runs[-1]["route"] == route:
            continue
        runs.append({"route": route, "first": t, "last": t, "count": 1 if kind == "header " else 0, "extra": extra})
    for x in runs:
        print(f"   {ts(x['first'])}  {x['route']:<52} {x['extra']}")


def dump_schema(paths: list[Path]) -> None:
    for p in paths:
        f = resolve(p)
        recs = load_session(f)
        print(f"== {f}  ({len(recs)} records)")
        kinds: dict[str, int] = {}
        for r in recs:
            t = str(r.get("type"))
            kinds[t] = kinds.get(t, 0) + 1
        for k, c in sorted(kinds.items(), key=lambda kv: -kv[1]):
            print(f"   {c:6d}  {k}")
        with_usage = [r for r in recs if find_usage(r)]
        print(f"   records carrying usage: {len(with_usage)} ({sorted({r['type'] for r in with_usage})})")
        if with_usage:
            sample = find_usage(with_usage[0])
            print(f"   usage sample: {json.dumps(sample, ensure_ascii=False)[:300]}")
        print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--schema", action="store_true")
    ap.add_argument("--buckets", action="store_true")
    ap.add_argument("--trend", action="store_true")
    ap.add_argument("--tools", action="store_true")
    ap.add_argument("--header", action="store_true")
    ap.add_argument("--split", default=None, help="ISO 时间点，比较该时刻前后的解码速度")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--tail", type=int, default=10)
    a = ap.parse_args(argv)
    paths = [Path(x) for x in a.paths]
    if a.schema:
        dump_schema(paths)
        return 0
    if a.header:
        for p in paths:
            f = resolve(p)
            print(f"== {f.parent.name}")
            report_header(f)
            print()
        return 0
    split_ms = None
    if a.split:
        from datetime import datetime

        split_ms = datetime.fromisoformat(a.split).timestamp() * 1000.0
    for p in paths:
        f = resolve(p)
        if a.tools:
            print(f"== {f.parent.name}")
            rows = tool_usage(f)
            report_tools(rows)
            report_tool_time(rows)
            continue
        report(steps_of(f), a.tail, a.buckets, a.json, a.trend, split_ms)
    return 0


if __name__ == "__main__":
    sys.exit(main())
