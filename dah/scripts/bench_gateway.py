import json
import statistics
import time
import urllib.request

BASE = "http://127.0.0.1:8092"


def post(payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/v1/chat/completions",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
    return (time.perf_counter() - t0) * 1000, body


post({"model": "dah-core", "stream": False, "messages": [{"role": "user", "content": "你能做什么"}]})

lat = []
for _ in range(20):
    t0 = time.perf_counter()
    urllib.request.urlopen(BASE + "/v1/models", timeout=5).read()
    lat.append((time.perf_counter() - t0) * 1000)
print("models_ms p50=%.3f p95=%.3f" % (statistics.median(lat), sorted(lat)[int(len(lat) * 0.95) - 1]))

cases = [
    ("capability", "你能做什么"),
    ("failure", "分析这个报错：ModuleNotFoundError: No module named 'requests'"),
    ("design", "给我一个深色数据看板的设计系统"),
    ("spec", "做一个本地记账小工具，需要导入导出 CSV，两周内交付"),
]
results = {}
for name, prompt in cases:
    ts = []
    body = b""
    for _ in range(5):
        dt, body = post({"model": "dah-core", "stream": False, "messages": [{"role": "user", "content": prompt}]})
        ts.append(dt)
    results[name] = {"p50_ms": round(statistics.median(ts), 3), "max_ms": round(max(ts), 3), "bytes": len(body)}
    print(name, results[name])

# 并发吞吐：4 线程 x 10 请求
import concurrent.futures

def one():
    return post({"model": "dah-core-brief", "stream": False, "messages": [{"role": "user", "content": "你能做什么"}]})[0]

t0 = time.perf_counter()
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    times = list(pool.map(lambda _: one(), range(40)))
elapsed = time.perf_counter() - t0
print("qps=%.2f (40 req, 4 workers, %.3fs), p95=%.2fms" % (40 / elapsed, elapsed, sorted(times)[37]))

# 首字延迟（流式）：读第一个含 content/reasoning 的 chunk
def ttft(model, prompt):
    data = json.dumps({
        "model": model,
        "stream": True,
        "messages": [{"role": "user", "content": prompt}],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + "/v1/chat/completions", data=data, headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as r:
        while True:
            line = r.readline()
            if not line:
                return None
            if line.startswith(b"data: ") and b'"delta"' in line:
                return (time.perf_counter() - t0) * 1000

for m in ("dah-core", "dah-core-brief"):
    vals = [ttft(m, "分析这个报错：ModuleNotFoundError: No module named 'requests'") for _ in range(5)]
    vals = [v for v in vals if v is not None]
    print("ttft_%s p50=%.2fms" % (m, statistics.median(vals)))
