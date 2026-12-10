#!/usr/bin/env python3
"""jp-pool-sync: best-cf-ips JP 文本 -> Mihomo proxy-provider，自动同步。

每 6 小时 cron 跑一次（workflow 更新后 17 分钟）：
  1. 拉 top100-jp.txt（raw 优先，jsDelivr 兜底），取前 50 个标准端口 IP
  2. 模板克隆自运行配置里第一个 vless 节点（uuid/SNI/WS 参数不出路由器）
  3. 原子写 /etc/openclash/proxy_provider/jp-pool.yaml
  4. 配置里没有 jp-pool provider 时自愈补丁：自动选择/节点选择改 use provider，
     补 proxy-providers 段，备份后调 API 重载；已有则只调 provider 更新 API
失败一律保留旧池不动，打印 FAIL 原因，退出码 1。
"""
import argparse
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

FILES = ["best-cf-ip-scanned-top100-jp.txt", "best-cf-ip-scanned-top50-jp-speed.txt"]
BASES = [
    "https://raw.githubusercontent.com/loismlopez/best-cf-ips/main/",
    "https://cdn.jsdelivr.net/gh/loismlopez/best-cf-ips@main/",
]
STD_PORTS = {443, 8443, 2053, 2083, 2087, 2096, 8080, 8880, 2052, 2082, 2086, 2095}
CAP = 50
MIN_OK = 20
API = "http://127.0.0.1:9090"


def fail(msg):
    print(f"FAIL {msg}")
    sys.exit(1)


def fetch_text(url_override):
    if url_override:
        try:
            if url_override.startswith("file://"):
                return Path(url_override[7:]).read_text(encoding="utf-8")
            req = urllib.request.Request(url_override, headers={"User-Agent": "jp-pool-sync"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "ignore")
        except Exception as e:  # noqa: BLE001
            fail(f"fetch txt: {e}")
    texts = []
    for fn in FILES:
        last = None
        for base in BASES:
            try:
                req = urllib.request.Request(base + fn, headers={"User-Agent": "jp-pool-sync"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    texts.append(r.read().decode("utf-8", "ignore"))
                break
            except Exception as e:  # noqa: BLE001
                last = e
        else:
            fail(f"fetch {fn}: {last}")
    return "\n".join(texts)


def parse_all(text):
    out, seen = [], set()
    for m in re.finditer(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})#JP", text):
        ip, port = m.group(1), int(m.group(2))
        if port not in STD_PORTS or ip.startswith("104."):
            continue
        if (ip, port) in seen:
            continue
        seen.add((ip, port))
        out.append((ip, port))
    return out


def parse_ips(text, offset=0, cap=CAP):
    out = parse_all(text)[offset:offset + cap]
    if len(out) < MIN_OK:
        fail(f"only {len(out)} usable IPs at offset {offset} (<{MIN_OK}), keep old pool")
    return out


def select_pool(cands, offset, cap, alive_map, prev_pool):
    """活节点保留 + 未试候选轮换进池，死节点淘汰。无反馈时退回静态切片。"""
    if offset or not alive_map:
        return cands[offset:offset + cap], 0
    alive = sorted((c for c in cands if f"{c[0]}:{c[1]}" in alive_map),
                   key=lambda c: alive_map[f"{c[0]}:{c[1]}"])[:35]
    prev = set(prev_pool)
    fresh = [c for c in cands if c not in alive and f"{c[0]}:{c[1]}" not in prev]
    retry = [c for c in cands if c not in alive and f"{c[0]}:{c[1]}" in prev]
    pool = (alive + fresh + retry)[:cap]
    return pool, len(alive)



def geo_exclude(cands, state):
    """按候选 IP 注册地排除 HK/CN，ip-api 批量查询 + 状态缓存；查询失败不误杀。"""
    cache = state.get("geo", {})
    unknown = [ip for ip, _ in cands if ip not in cache]
    for i in range(0, len(unknown), 100):
        batch = unknown[i:i + 100]
        try:
            req = urllib.request.Request(
                "http://ip-api.com/batch?fields=query,countryCode",
                data=json.dumps(batch).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "jp-pool-sync"})
            with urllib.request.urlopen(req, timeout=20) as r:
                for row in json.loads(r.read().decode()):
                    cache[row["query"]] = row.get("countryCode", "")
        except Exception as e:  # noqa: BLE001
            print(f"WARN geo lookup unavailable: {e}")
            break
    state["geo"] = cache
    kept = [(ip, p) for ip, p in cands if cache.get(ip) not in ("HK", "CN")]
    print(f"OK geo filter HK/CN: {len(cands)} -> {len(kept)}")
    return kept


def trace_loc(ip, port):
    try:
        raw = socket.create_connection((ip, port), timeout=5)
        ctx = ssl._create_unverified_context()
        with ctx.wrap_socket(raw, server_hostname="www.cloudflare.com") as ss:
            ss.settimeout(5)
            ss.sendall(b"GET /cdn-cgi/trace HTTP/1.1\r\nHost: www.cloudflare.com\r\nConnection: close\r\n\r\n")
            data = b""
            while len(data) < 4096:
                chunk = ss.recv(4096)
                if not chunk:
                    break
                data += chunk
        text = data.decode("utf-8", "ignore")
        loc = re.search(r"^loc=(\w+)", text, re.M)
        colo = re.search(r"^colo=(\w+)", text, re.M)
        return loc.group(1) if loc else "", colo.group(1) if colo else ""
    except Exception:  # noqa: BLE001
        return "", ""


def trace_exclude(pool):
    """按 CF 落点排除 HK；若九成同落 HK 多半是本地截获失真，整批放行不误杀。"""
    with ThreadPoolExecutor(max_workers=20) as ex:
        results = list(ex.map(lambda c: trace_loc(c[0], c[1]), pool))
    hk = [c for c, (loc, colo) in zip(pool, results) if loc == "HK" or colo == "HKG"]
    known = sum(1 for loc, colo in results if loc or colo)
    if hk and len(hk) < max(2, known * 0.9):
        print(f"OK trace filter HK: drop {len(hk)}")
        return [c for c in pool if c not in hk]
    print(f"OK trace filter HK: drop 0 (known {known}/{len(pool)})")
    return pool

def template_params(cfg_text):
    m = re.search(
        r"- name: [^\n]+\n\s+type: vless\n\s+server: [^\n]+\n\s+port: \d+\n"
        r"\s+uuid: (\S+)\n\s+udp: (\S+)\n\s+tls: (\S+)\n\s+servername: (\S+)\n"
        r"\s+client-fingerprint: (\S+)\n\s+network: (\S+)\n\s+ws-opts:\n"
        r"\s+path: (\S+)\n\s+headers:\n\s+Host: (\S+)",
        cfg_text,
    )
    if not m:
        fail("no vless template block in config")
    keys = ["uuid", "udp", "tls", "servername", "fp", "network", "path", "host"]
    return dict(zip(keys, m.groups()))


def render_provider(ips, t):
    lines = ["proxies:"]
    for ip, port in ips:
        lines += [
            f"- name: {ip}:{port}",
            "  type: vless",
            f"  server: {ip}",
            f"  port: {port}",
            f"  uuid: {t['uuid']}",
            f"  udp: {t['udp']}",
            f"  tls: {t['tls']}",
            f"  servername: {t['servername']}",
            f"  client-fingerprint: {t['fp']}",
            f"  network: {t['network']}",
            "  ws-opts:",
            f"    path: {t['path']}",
            "    headers:",
            f"      Host: {t['host']}",
        ]
    return "\n".join(lines) + "\n"


def group_span(lines, name):
    """返回组块 [start, end) 行号；组以 '- name:' 开头，块到下一个同级 '- name:' 或顶层键为止。"""
    starts = [i for i, l in enumerate(lines) if re.match(r"^- name: " + re.escape(name) + r"\s*$", l)]
    if len(starts) != 1:
        fail(f"group {name} found {len(starts)} times")
    s = starts[0]
    e = s + 1
    while e < len(lines):
        if re.match(r"^- name: ", lines[e]) or re.match(r"^[A-Za-z][\w-]*:", lines[e]):
            break
        e += 1
    return s, e


def patch_group(lines, name, keep_auto, provider_name):
    s, e = group_span(lines, name)
    block = lines[s:e]
    if any(provider_name in l for l in block):
        return lines, False
    out, i = [], 0
    while i < len(block):
        if re.match(r"^\s+proxies:\s*$", block[i]):
            i += 1
            while i < len(block) and re.match(r"^\s+- ", block[i]):
                i += 1
            if keep_auto:
                out += ["  proxies:", "  - 自动选择", "  use:", f"  - {provider_name}"]
            else:
                out += ["  use:", f"  - {provider_name}"]
            continue
        out.append(block[i])
        i += 1
    return lines[:s] + out + lines[e:], True


def ensure_config(cfg_path, provider_name, provider_file):
    text = cfg_path.read_text(encoding="utf-8")
    if provider_name in text and re.search(r"^proxy-providers:", text, re.M):
        if "www.gstatic.com/generate_204" in text:
            tmp = cfg_path.with_suffix(".tmp-jppool")
            tmp.write_text(text.replace("www.gstatic.com/generate_204",
                                         "cp.cloudflare.com/generate_204"), encoding="utf-8")
            os.replace(tmp, cfg_path)
            print("OK test url gstatic -> cp.cloudflare")
            return False
        return False
    # 旧节点名在两组之外还有引用就中止，避免重载时 unknown proxy
    old_names = set(re.findall(r"^- name: (\d{1,3}(?:\.\d{1,3}){3}:\d+)\s*$", text, re.M))
    lines = text.splitlines()
    spans = [group_span(lines, "自动选择"), group_span(lines, "节点选择")]
    outside = [l for i, l in enumerate(lines)
               if not any(s <= i < e for s, e in spans) and not l.startswith("- name:")]
    refs = [n for n in old_names if any(n in l for l in outside)]
    if refs:
        fail(f"{len(refs)} old node names referenced outside the two groups, abort patch")
    lines, c1 = patch_group(lines, "自动选择", keep_auto=False, provider_name=provider_name)
    lines, c2 = patch_group(lines, "节点选择", keep_auto=True, provider_name=provider_name)
    new = "\n".join(lines).rstrip() + "\n"
    if not re.search(r"^proxy-providers:", new, re.M):
        new += (
            "\nproxy-providers:\n"
            f"  {provider_name}:\n"
            "    type: file\n"
            f"    path: ./proxy_provider/{provider_file}\n"
            "    health-check:\n"
            "      enable: true\n"
            "      url: http://cp.cloudflare.com/generate_204\n"
            "      interval: 300\n"
            "      lazy: true\n"
        )
    bak = cfg_path.with_suffix(cfg_path.suffix + ".bak-jppool")
    if not bak.exists():
        bak.write_text(text, encoding="utf-8")
    tmp = cfg_path.with_suffix(".tmp-jppool")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, cfg_path)
    print(f"OK config patched (groups {c1}/{c2}), backup {bak.name}")
    return True


def api(method, path, secret, body=None):
    req = urllib.request.Request(
        API + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {secret}"} if secret else {})},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read().decode("utf-8", "ignore")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="/etc/openclash/cmchrobert_cfapex14.yaml")
    ap.add_argument("--provider", default="/etc/openclash/proxy_provider/jp-pool.yaml")
    ap.add_argument("--url", default="")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--cap", type=int, default=CAP)
    ap.add_argument("--provider-name", default="jp-pool")
    ap.add_argument("--no-api", action="store_true")
    args = ap.parse_args()
    cfg, prov = Path(args.config), Path(args.provider)
    if not cfg.exists():
        fail(f"config not found: {cfg}")
    cfg_text = cfg.read_text(encoding="utf-8")
    running = ""
    for proc in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            cmd = proc.read_bytes().replace(b"\0", b" ").decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            continue
        m = re.search(r"/etc/openclash/[^ ]+\.yaml", cmd)
        if m:
            running = m.group(0)
            break
    m = re.search(r"^secret:\s*(\S+)\s*$", cfg_text, re.M)
    secret = m.group(1) if m else ""
    alive_map = {}
    if not args.no_api and running == str(cfg) and not args.offset:
        try:
            _, body = api("GET", f"/providers/proxies/{args.provider_name}", secret)
            for px in json.loads(body).get("proxies", []):
                hist = px.get("history") or []
                delay = hist[-1].get("delay", 0) if hist else 0
                if px.get("alive") and delay:
                    alive_map[px["name"]] = delay
        except Exception as e:  # noqa: BLE001
            print(f"WARN feedback unavailable: {e}")
    state_path = prov.parent / (prov.stem + "-state.json")
    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = {}
    prev_pool = state.get("pool", [])
    cands = geo_exclude(parse_all(fetch_text(args.url)), state)
    if not alive_map and prev_pool and not args.offset:
        by_name = {f"{i}:{p}": (i, p) for i, p in cands}
        ips = [by_name[n] for n in prev_pool if n in by_name][:args.cap]
        kept = 0
        if len(ips) < MIN_OK:
            ips, kept = select_pool(cands, args.offset, args.cap, alive_map, prev_pool)
        else:
            print("OK feedback empty, keep previous pool")
    else:
        ips, kept = select_pool(cands, args.offset, args.cap, alive_map, prev_pool)
    ips = trace_exclude(ips)
    if len(ips) < MIN_OK:
        fail(f"only {len(ips)} usable IPs (<{MIN_OK}), keep old pool")
    print(f"OK candidates {len(cands)}, alive kept {kept}")
    t = template_params(cfg_text)
    content = render_provider(ips, t)
    prov.parent.mkdir(parents=True, exist_ok=True)
    changed = not prov.exists() or prov.read_text(encoding="utf-8") != content
    if changed:
        tmp = prov.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, prov)
    print(f"OK provider {len(ips)} nodes, first {ips[0][0]}:{ips[0][1]}, changed={changed}")
    patched = ensure_config(cfg, args.provider_name, prov.name)
    state["pool"] = [f"{i}:{p}" for i, p in ips]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if args.no_api or running != str(cfg):
        print(f"VERIFY OK (api skipped, running={running or 'unknown'})")
        return
    try:
        if patched:
            print("WARN config patched; restart OpenClash in LuCI to apply (API reload breaks traffic takeover)")
            return
        if changed:
            st, _ = api("PUT", f"/providers/proxies/{args.provider_name}", secret)
            print(f"OK provider update HTTP {st}")
        st, body = api("GET", f"/providers/proxies/{args.provider_name}", secret)
        n = len(json.loads(body).get("proxies", []))
        print(f"VERIFY provider live nodes={n}")
        if n < MIN_OK:
            fail(f"live provider only {n} nodes")
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        fail(f"api: {e}")
    print("VERIFY OK")


if __name__ == "__main__":
    main()
