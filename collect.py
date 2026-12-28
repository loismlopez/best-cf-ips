#!/usr/bin/env python3
"""收集 IPv4：拉 sources.txt、提 IP:port、去重、分流 104 开头段.

用法：
    python3 collect.py [--sources sources.txt] [--out-dir .]

输出（同一目录）：
    candidates_all.txt     全部去重后 (ip,port)
    candidates_no104.txt   去掉 104.* 后
    candidates_only104.txt 仅 104.* 

格式：每行 `IP:port`，不带 # 注释，scan.py 直接认。
端口保留源文件里的值（443 / 8443 等），没写端口默认 443。
同一 IP 不同端口算两条（CF 优选里 443 和 8443 是不同入口）。
"""
import argparse
import concurrent.futures
import json
import time
import re
import urllib.parse
import urllib.request
from pathlib import Path

IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# 行内 IP 后可选 :port，例如 1.2.3.4:8443#xxx
IP_PORT_RE = re.compile(r"\b((?:\d{1,3}\.){3}\d{1,3})(?::(\d{1,5}))?")
# 行首域名后可选 :port，例如 store.ubi.com:443#企业域名（bestcf domain/all.txt）
DOMAIN_PORT_RE = re.compile(r"^([a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)+)(?::(\d{1,5}))?(?=[#\s]|$)")


STD_PORTS = {443, 8443, 2053, 2083, 2087, 2096, 8080, 8880, 2052, 2082, 2086, 2095}
EXCLUDE_PREFIXES = ("108.162.198.",)  # 整段死 IP，路由器 100+ 輪 alive=0

def excluded(ip: str) -> bool:
    return ip.startswith(EXCLUDE_PREFIXES)

def valid_ip(s: str) -> bool:
    try:
        return all(0 <= int(o) <= 255 for o in s.split("."))
    except ValueError:
        return False


def extract(text: str) -> set[tuple[str, int]]:
    out: set[tuple[str, int]] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for m in IP_PORT_RE.finditer(line):
            ip, port = m.group(1), m.group(2)
            if not valid_ip(ip):
                continue
            p = int(port) if port else 443
            if p in STD_PORTS and not excluded(ip):
                out.add((ip, p))
    return out


def extract_region(text: str, tag: str) -> set[tuple[str, int]]:
    """只提行里带地区标记的 IP（源站自己标的地区优选）。
    注意：这是源站标签，不是实测落点。实测落点由 scan.py 的 trace 定，
    从美国 Runner 测，同一 IP 也可能落 US。"""
    out: set[tuple[str, int]] = set()
    words = {"JP": "日本", "US": "美国", "SG": "新加坡"}
    tag_re = re.compile(r"(?<![A-Za-z])" + tag + r"(?![A-Za-z])", re.I)
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not tag_re.search(line) and words[tag] not in line:
            continue
        for m in IP_PORT_RE.finditer(line):
            ip, port = m.group(1), m.group(2)
            if not valid_ip(ip):
                continue
            p = int(port) if port else 443
            if p in STD_PORTS and not excluded(ip):
                out.add((ip, p))
    return out


def extract_domains(text: str) -> set[tuple[str, int]]:
    """提行首域名:port（精选优选域名，如 bestcf domain/all.txt）。
    域名只作候选来源：解析成 IP 入池再实测，不直接当入口。"""
    out: set[tuple[str, int]] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = DOMAIN_PORT_RE.match(line)
        if not m:
            continue
        domain, port = m.group(1).lower(), m.group(2)
        if IP_RE.fullmatch(domain):
            continue
        p = int(port) if port else 443
        if 1 <= p <= 65535:
            out.add((domain, p))
    return out


def resolve_domain(domain: str, timeout: int = 10) -> list[str]:
    """DoH 解析 A 记录。失败返回空，不杀整批。"""
    url = "https://cloudflare-dns.com/dns-query?" + urllib.parse.urlencode(
        {"name": domain, "type": "A"})
    req = urllib.request.Request(
        url, headers={"accept": "application/dns-json", "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception:  # noqa: BLE001 - 单域名失败不杀整批
        return []
    return [a["data"] for a in data.get("Answer", [])
            if a.get("type") == 1 and valid_ip(a.get("data", ""))]


MAX_DOMAINS_PER_SOURCE = 2000


def rotate_sample(domains: set[tuple[str, int]]) -> set[tuple[str, int]]:
    """大域名庫（如 bestcf Domain-Checked 6.8 万）每轮轮换抽样：
    按 UTC 6 小时槽偏移，约 34 轮（8.5 天）覆盖全库。"""
    if len(domains) <= MAX_DOMAINS_PER_SOURCE:
        return domains
    ordered = sorted(domains)
    slot = int(time.time()) // (6 * 3600)
    start = (slot * MAX_DOMAINS_PER_SOURCE) % len(ordered)
    picked = [ordered[(start + i) % len(ordered)]
              for i in range(MAX_DOMAINS_PER_SOURCE)]
    print(f"domain rotate sample: {len(picked)}/{len(ordered)} offset={start}")
    return set(picked)


def resolve_domains(domains: set[tuple[str, int]]) -> set[tuple[str, int]]:
    out: set[tuple[str, int]] = set()
    if not domains:
        return out
    with concurrent.futures.ThreadPoolExecutor(max_workers=50) as ex:
        futs = {ex.submit(resolve_domain, d): (d, p) for d, p in domains}
        for fut in concurrent.futures.as_completed(futs):
            _domain, port = futs[fut]
            for ip in fut.result():
                out.add((ip, port))
    return out


def fetch(url: str, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="ignore")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="sources.txt")
    ap.add_argument("--out-dir", default=".")
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    all_ips: set[tuple[str, int]] = set()
    domains: set[tuple[str, int]] = set()
    jp_ips: set[tuple[str, int]] = set()
    us_ips: set[tuple[str, int]] = set()
    sg_ips: set[tuple[str, int]] = set()
    for line in Path(args.sources).read_text(encoding="utf-8").splitlines():
        url = line.strip()
        if not url or url.startswith("#"):
            continue
        try:
            text = fetch(url)
            got = extract(text)
        except Exception as e:  # noqa: BLE001 - 单源失败不杀整批
            print(f"FAIL {url}: {e}")
            continue
        dom = rotate_sample(extract_domains(text))
        print(f"OK {url}: {len(got)}" + (f" +{len(dom)} domains" if dom else ""))
        all_ips |= got
        domains |= dom
        jp_ips |= extract_region(text, "JP")
        us_ips |= extract_region(text, "US")
        sg_ips |= extract_region(text, "SG")

    domain_ips: set[tuple[str, int]] = set()
    if domains:
        resolved = resolve_domains(domains)
        # 只标域名独有来源的 IP；IP 源也有的不标（来源不止域名）
        domain_ips = resolved - all_ips
        print(f"domains: {len(domains)} -> {len(resolved)} ips ({len(domain_ips)} new, marked #域名)")
        all_ips |= resolved

    no104 = {(ip, p) for ip, p in all_ips if not ip.startswith("104.") and not ip.startswith("108.162.198.")}
    only104 = {(ip, p) for ip, p in all_ips if ip.startswith("104.")}
    for name, s in [
        ("candidates_all.txt", all_ips),
        ("candidates_no104.txt", no104),
        ("candidates_only104.txt", only104),
        ("candidates_jp.txt", {(i, p) for i, p in jp_ips if not i.startswith("104.")}),
        ("candidates_us.txt", {(i, p) for i, p in us_ips if not i.startswith("104.")}),
        ("candidates_sg.txt", {(i, p) for i, p in sg_ips if not i.startswith("104.")}),
    ]:
        p = out_dir / name
        p.write_text("".join(
            f"{ip}:{port}#域名\n" if (ip, port) in domain_ips else f"{ip}:{port}\n"
            for ip, port in sorted(s)), encoding="utf-8")
        print(f"{name}: {len(s)}")
    print(f"total unique (ip,port): {len(all_ips)}  no104={len(no104)} only104={len(only104)} jp={len(jp_ips)} us={len(us_ips)} sg={len(sg_ips)}")


if __name__ == "__main__":
    main()
