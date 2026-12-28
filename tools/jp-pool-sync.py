#!/usr/bin/env python3
"""jp-pool-sync: best-cf-ips JP 文本 -> Mihomo proxy-provider，自动同步。

主池每小时 cron 跑一次（--cap 50），第二池每 6 小时（--offset 50）：
  1. 拉 top100-jp.txt + top50-jp-speed.txt（raw 优先，jsDelivr 兜底），合并去重
  2. 注册地排除 HK/CN；活节点反馈保留 + 未试候选轮换；trace 落点 JP 优先、HK 剔除并补位
  3. 模板克隆自运行配置里第一个 vless 节点（uuid/SNI/WS 参数不出路由器）
  4. 原子写 provider 文件；配置缺 provider 时自愈补丁（自动选择/节点选择改 use provider），
     补丁后只提示 LuCI 重启、绝不 API 重载配置（会弄乱 OpenClash 流量接管）；
     已有 provider 则只调 provider 更新 API
失败一律保留旧池不动，打印 FAIL 原因，退出码 1。
"""
import argparse
import fcntl
import ipaddress
import time
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import subprocess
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
# 面板自定义 Proxy IP 出口：只作出口，不进长期存活收藏建议
PANEL_EXITS = {"132.243.30.210", "138.2.21.53", "207.148.108.85"}
API = "http://127.0.0.1:9090"


def fail(msg):
    print(f"FAIL {msg}")
    sys.exit(1)


def http_get(url, timeout=20):
    """GET text via local SOCKS forwarder first, direct as fallback.

    Router direct egress rides the transparent proxy and times out
    when the selected node is slow/dead (30s per fetch, stacked);
    127.0.0.1:1080 is the local authenticated-SOCKS forwarder.
    """
    try:
        out = subprocess.run(
            ["curl", "-fsSL", "--max-time", str(timeout),
             "--socks5-hostname", "127.0.0.1:1080", url],
            capture_output=True, timeout=timeout + 10)
        if out.returncode == 0 and out.stdout:
            return out.stdout.decode("utf-8", "ignore")
        raise RuntimeError(f"curl socks rc={out.returncode}")
    except Exception:
        req = urllib.request.Request(url, headers={"User-Agent": "jp-pool-sync"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "ignore")

def fetch_text(url_override):
    if url_override:
        try:
            if url_override.startswith("file://"):
                return Path(url_override[7:]).read_text(encoding="utf-8")
            return http_get(url_override)
        except Exception as e:  # noqa: BLE001
            fail(f"fetch txt: {e}")
    texts = []
    for fn in FILES:
        last = None
        for base in BASES:
            try:
                texts.append(http_get(base + fn))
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
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if (ip, port) in seen:
            continue
        seen.add((ip, port))
        out.append((ip, port))
    return out



def ordered_candidates(cands, offset, alive_map, prev_pool):
    """候选全序：活节点（按延迟）> 未试候选 > 试过未活；无反馈时静态顺序。

    返回 (全序列表, 活节点名集合)。截断到 cap 在 trace 落点排序之后做，
    这样 HK 节点被剔除时能从储备里补位，而不是池子直接缩水。
    """
    if offset or not alive_map:
        return list(cands[offset:]), set()
    alive = sorted((c for c in cands if f"{c[0]}:{c[1]}" in alive_map),
                   key=lambda c: alive_map[f"{c[0]}:{c[1]}"])[:35]
    prev = set(prev_pool)
    fresh = [c for c in cands if c not in alive and f"{c[0]}:{c[1]}" not in prev]
    retry = [c for c in cands if c not in alive and f"{c[0]}:{c[1]}" in prev]
    return alive + fresh + retry, {f"{c[0]}:{c[1]}" for c in alive}





def fetch_explore(state, core):
    """探索候选：candidates_all + countrymerge/zip 的 JP 条目，每小时轮换取 300 个。

    bestcf 导航里的大列表 JP 条目上千，远多于核心 82 个；拉不到不影响核心池。
    轮换位置存状态文件，约 12 小时扫完一圈。
    """
    pool = []
    def add(ip, port):
        if port not in STD_PORTS or ip.startswith("104."):
            return
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            return
        if (ip, port) not in pool and (ip, port) not in core:
            pool.append((ip, port))
    for base in BASES:
        try:
            text = http_get(base + "candidates_all.txt")
            for m in re.finditer(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})", text):
                add(m.group(1), int(m.group(2)))
            break
        except Exception as e:  # noqa: BLE001
            print(f"WARN explore candidates_all: {e}")
    for url in ("https://countrymerge.pages.dev/all.txt",
                "https://zip.cm.edu.kg/all.txt"):
        try:
            text = http_get(url)
            for m in re.finditer(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})#JP", text):
                add(m.group(1), int(m.group(2)))
        except Exception as e:  # noqa: BLE001
            print(f"WARN explore {url}: {e}")
    if not pool:
        return []
    idx = state.get("explore_idx", 0) % len(pool)
    take = [pool[(idx + i) % len(pool)] for i in range(min(300, len(pool)))]
    state["explore_idx"] = (idx + 300) % len(pool)
    print(f"OK explore {len(take)} of {len(pool)} (offset {idx})")
    return take

def parse_ip_list(path):
    """名单文件：每行 IP 或 IP:端口，# 后为注释；返回 [(ip, port|None)] 保序去重。"""
    out, seen = [], set()
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        token = line.split("#")[0].strip()
        if not token:
            continue
        m = re.match(r"^(\d{1,3}(?:\.\d{1,3}){3})(?::(\d{2,5}))?$", token)
        if not m:
            print(f"WARN ip list bad line skipped: {token}")
            continue
        ip, port = m.group(1), int(m.group(2)) if m.group(2) else None
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            print(f"WARN ip list bad ip skipped: {token}")
            continue
        if (ip, port) not in seen:
            seen.add((ip, port))
            out.append((ip, port))
    return out


def apply_ip_lists(cands, blacklist, favorites):
    """拉黑优先于收藏。收藏不在候选里也注入（默认 443），按名单顺序排前列。"""
    def blocked(c):
        return any(c[0] == ip and (port is None or c[1] == port)
                   for ip, port in blacklist)
    kept = [c for c in cands if not blocked(c)]
    fav = []
    for ip, port in favorites:
        cand = (ip, port or 443)
        if not blocked(cand) and cand not in fav:
            fav.append(cand)
    if len(fav) > 60:
        print(f"WARN favorites {len(fav)} > 60, only first 60 pinned")
        fav = fav[:60]
    rest = [c for c in kept if c not in fav]
    print(f"OK ip lists: blacklist {len(cands) - len(kept)} dropped, "
          f"favorites {len(fav)} pinned")
    return fav, rest

def geo_exclude(cands, state):
    """按候选 IP 注册地排除 HK/CN，ip-api 批量查询 + 状态缓存；查询失败不误杀。"""
    cache = state.get("geo", {})
    now = int(time.time())
    def fresh(ip):
        v = cache.get(ip)
        return isinstance(v, list) and len(v) == 2 and now - v[1] < 30 * 86400
    unknown = [ip for ip, _ in cands if not fresh(ip)]
    for i in range(0, len(unknown), 100):
        batch = unknown[i:i + 100]
        try:
            out = subprocess.run(
                ["curl", "-fsSL", "--max-time", "15",
                 "--socks5-hostname", "127.0.0.1:1080",
                 "-H", "Content-Type: application/json",
                 "--data", json.dumps(batch),
                 "http://ip-api.com/batch?fields=query,countryCode"],
                capture_output=True, timeout=25)
            if out.returncode != 0:
                raise RuntimeError(f"geo curl rc={out.returncode}")
            if True:
                for row in json.loads(out.stdout.decode()):
                    cache[row["query"]] = [row.get("countryCode", ""), now]
        except Exception as e:  # noqa: BLE001
            print(f"WARN geo lookup unavailable: {e}")
            break
    state["geo"] = cache
    kept = [(ip, p) for ip, p in cands if (cache.get(ip) or [""])[0] not in ("HK", "CN")]
    print(f"OK geo filter HK/CN: {len(cands)} -> {len(kept)}")
    return kept


def trace_loc(ip, port):
    try:
        raw = socket.create_connection((ip, port), timeout=3)
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(raw, server_hostname="www.cloudflare.com") as ss:
            ss.settimeout(3)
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


JP_COLOS = {"NRT", "KIX", "HND", "NGO", "FUK", "CTS", "OKA", "SDJ", "HIJ"}


def trace_rank(ordered, cap):
    """按 CF 落点排序截断：JP 落点优先，其次其他已知落点，未知殿后，HK 剔除。

    全候选探测（约 80 个、20 并发，每小时一次），HK 被剔后由储备补位，池子不缩水。
    若九成已知落点同为 HK，多半是本地截获失真，整批按原序放行不误杀。
    层内保持原序（活节点即延迟序），url-test 在 JP 层里选最快，不会选到 HK。
    """
    # probe only head (alive-first order); tail keeps order as unknown reserve
    probe = list(ordered[:150])
    rest = list(ordered[150:])
    with ThreadPoolExecutor(max_workers=40) as ex:
        results = list(ex.map(lambda c: trace_loc(c[0], c[1]), probe))
    known = sum(1 for loc, colo in results if loc or colo)
    hk = [c for c, (loc, colo) in zip(probe, results) if loc == "HK" or colo == "HKG"]
    if hk and known >= 3 and len(hk) / known >= 0.9:
        print(f"OK trace rank: HK {len(hk)}/{known} known, suspected interception, keep order")
        return probe[:cap]
    jp, other, unknown = [], [], []
    for c, (loc, colo) in zip(probe, results):
        if loc == "HK" or colo == "HKG":
            continue
        if loc == "JP" or colo in JP_COLOS:
            jp.append(c)
        elif loc or colo:
            other.append(c)
        else:
            unknown.append(c)
    ranked = jp + other + unknown + rest
    print(f"OK trace rank JP {len(jp)} other {len(other)} unknown {len(unknown)} "
          f"drop HK {len(hk)} (known {known}/{len(probe)})")
    return ranked[:cap]


def update_stats(state, prev_pool, alive_map, suggest_path=None):
    """长期存活统计：按上一轮入池名单记账（反馈描述的是上一轮池子）。

    够格线：入池 >=50 轮、存活率 >=80%、平均延迟 <1500ms、48 小时内活过、
    同一 /24 只留一个、面板出口不入建议。
    无反馈（API 不通/B 池旧版不拉反馈）不记账，避免整池误记死亡；
    距上次记账 <30 分钟不重复记，手动连跑不灌水轮次。
    """
    stats = state.setdefault("stats", {})
    now = int(time.time())
    if state.get("stats_v") != 2:
        # v11 以前 B 池不拉反馈、整池误记 rounds 且 alive 恒 0；
        # 从未活过的条目一并清掉，活过的保留（轮次略偏高，可接受）
        for name in [n for n, st in stats.items() if not st.get("alive")]:
            del stats[name]
        state["stats_v"] = 2
    if not alive_map:
        print("OK longlived stats skipped (no feedback this round)")
    elif now - int(state.get("stats_last", 0)) < 1800:
        print("OK longlived stats skipped (<30min since last count)")
    else:
        state["stats_last"] = now
        for name in prev_pool:
            st = stats.setdefault(name, {"rounds": 0, "alive": 0, "delay_sum": 0,
                                         "delay_n": 0, "first": now, "last_alive": 0})
            st["rounds"] += 1
            if name in alive_map:
                st["alive"] += 1
                st["delay_sum"] += alive_map[name]
                st["delay_n"] += 1
                st["last_alive"] = now
    ranked = []
    for name, st in stats.items():
        if st["rounds"] >= 50 and st["alive"] / st["rounds"] >= 0.8 and st["delay_n"] \
                and now - int(st.get("last_alive", 0)) <= 48 * 3600 \
                and name.rsplit(":", 1)[0] not in PANEL_EXITS:
            avg = st["delay_sum"] // st["delay_n"]
            if avg < 1500:
                ranked.append((st["alive"] / st["rounds"], -avg, name, st, avg))
    ranked.sort(reverse=True)
    picked, seen24 = [], set()
    for item in ranked:
        net24 = ".".join(item[2].rsplit(":", 1)[0].split(".")[:3])
        if net24 in seen24:
            continue
        seen24.add(net24)
        picked.append(item)
        if len(picked) >= 60:
            break
    for rate, _neg, name, st, avg in picked:
        print(f"OK longlived {name} alive {st['alive']}/{st['rounds']} "
              f"({rate:.0%}) avg {avg}ms")
    if suggest_path is not None:
        atomic_write(suggest_path, "".join(f"{name}\n"
                                           for _r,_n,name,_s,_a in picked))
        # 真自动收藏（2026-12-15 用户裁决）：达标自动追加进收藏文件，
        # 已有行原样保留不删不改，总数上限 60，黑名单不入
        fav_path = suggest_path.with_name(
            suggest_path.name.replace("-longlived.txt", "-favorites.txt"))
        bl_path = suggest_path.with_name(
            suggest_path.name.replace("-longlived.txt", "-blacklist.txt"))
        existing = fav_path.read_text(encoding="utf-8").splitlines() \
            if fav_path.exists() else []
        have = {l.strip().split(":")[0] for l in existing if l.strip()}
        blocked = {ip for ip, _p in parse_ip_list(bl_path)}
        added = []
        for _r, _n, name, _s, _a in picked:
            ip = name.rsplit(":", 1)[0]
            if name in have or ip in have or ip in blocked:
                continue
            if len([l for l in existing if l.strip()]) + len(added) >= 60:
                print("WARN auto-favorite cap 60 reached, skip rest")
                break
            added.append(name)  # 保留 ip:port
        if added:
            atomic_write(fav_path, "\n".join(
                [l for l in existing] + added) + "\n")
            print(f"OK auto-favorite added {len(added)}: {' '.join(added)}")
    if not picked:
        print("OK longlived none yet (need rounds>=50, alive>=80%, avg<1500ms)")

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


def render_provider(ips, t, labels=None):
    labels = labels or {}
    lines = ["proxies:"]
    for ip, port in ips:
        label = labels.get((ip, port), "")
        lines += [
            f"- name: 🇯🇵{label}{ip}:{port}",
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



def group_use_entries(block):
    """组块 use: 列表的精确条目。"""
    entries, in_use = [], False
    for l in block:
        if re.match(r"^\s+use:\s*$", l):
            in_use = True
            continue
        if in_use:
            m = re.match(r"^\s+-\s+(\S+)\s*$", l)
            if m:
                entries.append(m.group(1))
            elif re.match(r"^\s+\w[\w-]*:", l):
                in_use = False
    return entries


def patch_group(lines, name, keep_auto, provider_name):
    s, e = group_span(lines, name)
    block = lines[s:e]
    if provider_name in group_use_entries(block):
        if keep_auto and any("家宽选择" in x for x in lines) and not any("家宽选择" in x for x in block):
            for i,l in enumerate(block):
                if l.strip() == "- 自动选择":
                    block2 = block[:i+1] + ["  - 家宽选择"] + block[i+1:]
                    return lines[:s] + block2 + lines[e:], True
        return lines, False
    out, i, inserted = [], 0, False
    while i < len(block):
        if re.match(r"^\s+proxies:\s*$", block[i]):
            i += 1
            while i < len(block) and re.match(r"^\s+- ", block[i]):
                i += 1
            if keep_auto:
                out += ["  proxies:", "  - 自动选择"]
                if any("家宽选择" in x for x in lines):
                    out.append("  - 家宽选择")
            out += ["  use:", f"  - {provider_name}"]
            inserted = True
            continue
        if re.match(r"^\s+use:\s*$", block[i]):
            out.append(block[i])
            out.append(f"  - {provider_name}")
            inserted = True
            i += 1
            continue
        out.append(block[i])
        i += 1
    if not inserted:
        out += ["  use:", f"  - {provider_name}"]
    return lines[:s] + out + lines[e:], True


def provider_def_span(lines, provider_name):
    """proxy-providers 段内 provider_name 定义块 [start,end)，无则 None。"""
    top = next((i for i, l in enumerate(lines) if re.match(r"^proxy-providers:\s*$", l)), None)
    if top is None:
        return None
    for i in range(top + 1, len(lines)):
        if re.match(r"^[A-Za-z][\w-]*:", lines[i]):
            break
        if re.match(r"^  " + re.escape(provider_name) + r":\s*$", lines[i]):
            e = i + 1
            while e < len(lines) and (lines[e].startswith("    ") or not lines[e].strip()):
                e += 1
            return i, e
    return None


def plan_config(text, provider_name, provider_file):
    """纯函数：返回 (新文本, 是否变更)。分别检查 provider 定义/路径/两组引用，缺什么补什么。"""
    lines = text.replace("cp.cloudflare.com/generate_204",
                         "www.gstatic.com/generate_204").splitlines()
    old_names = set(re.findall(r"^- name: (\d{1,3}(?:\.\d{1,3}){3}:\d+)\s*$", text, re.M))
    spans = [group_span(lines, "自动选择"), group_span(lines, "节点选择")]
    outside = [l for i, l in enumerate(lines)
               if not any(s <= i < e for s, e in spans) and not l.startswith("- name:")]
    refs = [n for n in old_names if any(n in l for l in outside)]
    if refs:
        fail(f"{len(refs)} old node names referenced outside the two groups, abort patch")
    lines, _ = patch_group(lines, "自动选择", keep_auto=False, provider_name=provider_name)
    lines, _ = patch_group(lines, "节点选择", keep_auto=True, provider_name=provider_name)
    want_path = f"./proxy_provider/{provider_file}"
    span = provider_def_span(lines, provider_name)
    if span is None:
        block = [f"  {provider_name}:", "    type: file", f"    path: {want_path}",
                 "    health-check:", "      enable: true",
                 "      url: http://www.gstatic.com/generate_204",
                 "      interval: 300", "      lazy: true"]
        top = next((i for i, l in enumerate(lines)
                    if re.match(r"^proxy-providers:\s*$", l)), None)
        if top is None:
            lines += ["", "proxy-providers:"] + block
        else:
            lines = lines[:top + 1] + block + lines[top + 1:]
    else:
        s0, e0 = span
        for i in range(s0, e0):
            if re.match(r"^    path:", lines[i]):
                lines[i] = f"    path: {want_path}"
    new = "\n".join(lines).rstrip() + "\n"
    chk = new.splitlines()
    if provider_def_span(chk, provider_name) is None:
        fail("planned config missing provider definition")
    for g in ("自动选择", "节点选择"):
        gs, ge = group_span(chk, g)
        if provider_name not in group_use_entries(chk[gs:ge]):
            fail(f"planned config group {g} does not use {provider_name}")
    return new, new != text


def atomic_write(path, content):
    tmp = path.with_name(path.name + ".tmp-jppool")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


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
    ap.add_argument("--config", default="")  # empty = auto-detect running config
    ap.add_argument("--provider", default="/etc/openclash/proxy_provider/jp-pool.yaml")
    ap.add_argument("--url", default="")
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--cap", type=int, default=CAP)
    ap.add_argument("--provider-name", default="jp-pool")
    ap.add_argument("--no-api", action="store_true")
    ap.add_argument("--patch-only", action="store_true",
                    help="only patch provider definition/group use into config, no fetch")
    args = ap.parse_args()
    if args.offset < 0:
        fail("offset must be >= 0")
    if not MIN_OK <= args.cap <= 100:
        fail(f"cap must be {MIN_OK}..100")
    prov = Path(args.provider)
    cfg = Path(args.config) if args.config else None
    lock_fh = open(f"/tmp/jp-pool-sync-{args.provider_name}.lock", "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fail("another jp-pool-sync instance is running")
    running = ""
    for proc in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = [a.decode("utf-8", "ignore")
                    for a in proc.read_bytes().split(b"\0") if a]
        except Exception:  # noqa: BLE001
            continue
        if not argv or not any(k in Path(argv[0]).name.lower()
                               for k in ("mihomo", "clash")):
            continue
        for i, a in enumerate(argv):
            if a == "-f" and i + 1 < len(argv):
                running = str(Path(argv[i + 1]).resolve())
                break
        if running:
            break
    if cfg is None:
        # auto: follow whichever config the core is actually running,
        # so alive feedback keeps flowing across config switches
        cfg = Path(running) if running else Path(
            "/etc/openclash/cmchrobert_cfapex14.yaml")
        print(f"OK auto config {cfg.name}")
    if not cfg.exists():
        fail(f"config not found: {cfg}")
    cfg_text = cfg.read_text(encoding="utf-8")
    if args.patch_only:
        # Boot-safe: guarantee the generated config references the existing
        # provider file even when the full sync's fetch fails (WAN/proxy not
        # ready yet during OpenClash overwrite). No network, no API.
        new_cfg, patched = plan_config(cfg_text, args.provider_name, prov.name)
        if patched:
            bak = cfg.with_suffix(cfg.suffix + ".bak-jppool")
            if not bak.exists():
                bak.write_text(cfg_text, encoding="utf-8")
            atomic_write(cfg, new_cfg)
        print(f"OK patch-only {args.provider_name} patched={patched}")
        print("VERIFY OK")
        return
    m = re.search(r"^secret:\s*(\S+)\s*$", cfg_text, re.M)
    secret = m.group(1) if m else ""
    alive_map = {}
    if not args.no_api and running == str(cfg):
        try:
            _, body = api("GET", f"/providers/proxies/{args.provider_name}", secret)
            for px in json.loads(body).get("proxies", []):
                hist = px.get("history") or []
                delay = hist[-1].get("delay", 0) if hist else 0
                if px.get("alive") and delay:
                    alive_map[re.sub(r"^[^0-9]+", "", px["name"])] = delay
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
    core = parse_all(fetch_text(args.url))
    explore = [] if args.url else fetch_explore(state, core)
    cands = geo_exclude(core + explore, state)
    fav, cands = apply_ip_lists(
        cands,
        parse_ip_list(prov.parent / (prov.stem + "-blacklist.txt")),
        parse_ip_list(prov.parent / (prov.stem + "-favorites.txt")))
    if not alive_map and prev_pool and not args.offset:
        by_name = {f"{i}:{p}": (i, p) for i, p in cands}
        prev_ips = [by_name[n] for n in prev_pool if n in by_name]
        if len(prev_ips) >= MIN_OK:
            print("OK feedback empty, keep previous pool")
            ordered = prev_ips + [c for c in cands if c not in prev_ips]
            alive_names = set()
        else:
            ordered, alive_names = ordered_candidates(cands, args.offset, alive_map, prev_pool)
    else:
        ordered, alive_names = ordered_candidates(cands, args.offset, alive_map, prev_pool)
    ips = fav[:args.cap] + trace_rank(ordered, args.cap - len(fav[:args.cap]))
    kept = sum(1 for i, p in ips if f"{i}:{p}" in alive_names)
    if len(ips) < MIN_OK:
        fail(f"only {len(ips)} usable IPs (<{MIN_OK}), keep old pool")
    print(f"OK candidates {len(cands)}, alive kept {kept}")
    t = template_params(cfg_text)
    auto_ips = {ip for ip, _port in parse_ip_list(
        prov.parent / (prov.stem + "-longlived.txt"))}
    labels = {}
    for ip, port in ips:
        if (ip, port) in fav:
            labels[(ip, port)] = "★"
        elif ip in auto_ips:
            labels[(ip, port)] = "☆"
    content = render_provider(ips, t, labels)
    if content.count("- name:") != len(ips):
        fail("rendered provider node count mismatch, keep old pool")
    new_cfg, patched = plan_config(cfg_text, args.provider_name, prov.name)
    prov.parent.mkdir(parents=True, exist_ok=True)
    old_prov = prov.read_text(encoding="utf-8") if prov.exists() else None
    changed = old_prov != content
    bak = cfg.with_suffix(cfg.suffix + ".bak-jppool")
    if patched and not bak.exists():
        bak.write_text(cfg_text, encoding="utf-8")
    # 提交：provider + 配置；API 失败回滚两文件
    if changed:
        atomic_write(prov, content)
    if patched:
        atomic_write(cfg, new_cfg)
        print(f"OK config patched, backup {bak.name}")
    print(f"OK provider {len(ips)} nodes, first {ips[0][0]}:{ips[0][1]}, changed={changed}")
    def rollback():
        if old_prov is None:
            prov.unlink(missing_ok=True)
        elif changed:
            atomic_write(prov, old_prov)
        if patched:
            atomic_write(cfg, cfg_text)
        print("WARN rolled back provider/config files")
    update_stats(state, prev_pool, alive_map, prov.parent / (prov.stem + "-longlived.txt"))
    state["pool"] = [f"{i}:{p}" for i, p in ips]
    if args.no_api or running != str(cfg.resolve()):
        atomic_write(state_path, json.dumps(state))
        print(f"LOCAL VERIFY OK; API VERIFY SKIPPED (running={running or 'unknown'})")
        return
    if patched:
        atomic_write(state_path, json.dumps(state))
        print("WARN config patched; restart OpenClash in LuCI to apply (API reload breaks traffic takeover)")
        print("LOCAL VERIFY OK; API VERIFY SKIPPED (config patched)")
        return
    try:
        if changed:
            st, _ = api("PUT", f"/providers/proxies/{args.provider_name}", secret)
            print(f"OK provider update HTTP {st}")
        st, body = api("GET", f"/providers/proxies/{args.provider_name}", secret)
        n = len(json.loads(body).get("proxies", []))
        print(f"VERIFY provider live nodes={n}")
        if n < MIN_OK:
            raise RuntimeError(f"live provider only {n} nodes")
    except Exception as e:  # noqa: BLE001
        rollback()
        fail(f"api: {e} (files rolled back; live state may differ, check LuCI)")
    atomic_write(state_path, json.dumps(state))
    print("VERIFY OK")


if __name__ == "__main__":
    main()
