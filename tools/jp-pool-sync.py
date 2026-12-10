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


def parse_ips(text, offset=0, cap=CAP):
    out, seen = [], set()
    for m in re.finditer(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})#JP", text):
        ip, port = m.group(1), int(m.group(2))
        if port not in STD_PORTS or ip.startswith("104."):
            continue
        if (ip, port) in seen:
            continue
        seen.add((ip, port))
        out.append((ip, port))
    out = out[offset:offset + cap]
    if len(out) < MIN_OK:
        fail(f"only {len(out)} usable IPs at offset {offset} (<{MIN_OK}), keep old pool")
    return out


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
            "      url: http://www.gstatic.com/generate_204\n"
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
    ips = parse_ips(fetch_text(args.url), args.offset, args.cap)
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
    if args.no_api or running != str(cfg):
        print(f"VERIFY OK (api skipped, running={running or 'unknown'})")
        return
    m = re.search(r"^secret:\s*(\S+)\s*$", cfg_text, re.M)
    secret = m.group(1) if m else ""
    try:
        if patched:
            st, _ = api("PUT", "/configs?force=true", secret, {"path": str(cfg)})
            print(f"OK reload config HTTP {st}")
        elif changed:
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
