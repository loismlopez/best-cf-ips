#!/usr/bin/env python3
"""home-pool-sync: extract residential-exit (home) nodes from a local
CFAPEX-Home subscription YAML into a Mihomo file provider, and patch a
target OpenClash YAML so every config carries the home groups.

Secrets boundary: node definitions (signed path, uuid, host) only move
between local files on the router. Nothing is printed except counts.
The subscription source is a local file already downloaded by OpenClash;
this script never fetches a subscription URL and contains no secrets.
"""
import argparse
import os
import re
import sys

HOME_MARKERS = ("家宽", "学术")
PROVIDER_NAME = "home-pool"
PROVIDER_PATH = "./proxy_provider/home-pool.yaml"


def fail(msg):
    print(f"FAIL {msg}")
    sys.exit(1)


def extract_home_nodes(text):
    """Return list of proxy blocks (list of lines) whose name has a home marker."""
    lines = text.splitlines()
    # proxies section bounds
    start = next((i for i, l in enumerate(lines) if re.match(r"^proxies:\s*$", l)), None)
    if start is None:
        fail("source has no proxies section")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^[A-Za-z][\w-]*:", lines[i]):
            end = i
            break
    blocks, cur = [], None
    for l in lines[start + 1:end]:
        if re.match(r"^\s*-\s+name:", l):
            if cur:
                blocks.append(cur)
            cur = [l]
        elif cur is not None:
            cur.append(l)
    if cur:
        blocks.append(cur)
    home = []
    for b in blocks:
        m = re.search(r"name:\s*\"?([^\"\n]+)\"?", b[0])
        name = m.group(1).strip() if m else ""
        if any(k in name for k in HOME_MARKERS):
            # normalize indentation to provider style: "- name:" at col 0
            indent = len(b[0]) - len(b[0].lstrip())
            home.append([l[indent:] if len(l) >= indent else l for l in b])
    return home


def atomic_write(path, content):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


def group_span(lines, name):
    """[start,end) of a proxy-group block by name, or None."""
    in_groups = False
    start = None
    for i, l in enumerate(lines):
        if re.match(r"^proxy-groups:\s*$", l):
            in_groups = True
            continue
        if in_groups and re.match(r"^[A-Za-z][\w-]*:", l):
            if start is not None:
                return start, i
            in_groups = False
        if in_groups and re.match(r"^\s*-\s+name:\s*\"?" + re.escape(name) + r"\"?\s*$", l):
            if start is not None:
                return start, i
            start = i
        elif in_groups and start is not None and re.match(r"^\s*-\s+name:", l):
            return start, i
    if start is not None:
        return start, len(lines)
    return None


def provider_def(lines):
    top = next((i for i, l in enumerate(lines) if re.match(r"^proxy-providers:\s*$", l)), None)
    block = [
        f"  {PROVIDER_NAME}:",
        "    type: file",
        f'    path: "{PROVIDER_PATH}"',
        "    health-check:",
        "      enable: true",
        "      url: http://www.gstatic.com/generate_204",
        "      interval: 600",
        "      lazy: true",
    ]
    if top is None:
        return lines + ["", "proxy-providers:"] + block, True
    # already defined?
    for i in range(top + 1, len(lines)):
        if re.match(r"^[A-Za-z][\w-]*:", lines[i]):
            break
        if re.match(r"^  " + PROVIDER_NAME + r":\s*$", lines[i]):
            return lines, False
    return lines[:top + 1] + block + lines[top + 1:], True


HOME_GROUPS = [
    ["  - name: 家宽自动",
     "    type: url-test",
     f"    use: [{PROVIDER_NAME}]",
     "    url: https://chatgpt.com/",
     "    interval: 600",
     "    lazy: true",
     "    timeout: 10000",
     "    expected-status: 200-302,401"],
    ["  - name: 家宽选择",
     "    type: select",
     "    proxies:",
     "      - 家宽自动",
     f"    use: [{PROVIDER_NAME}]"],
    ["  - name: AI自动",
     "    type: url-test",
     f"    use: [{PROVIDER_NAME}]",
     "    url: https://chatgpt.com/",
     "    interval: 600",
     "    lazy: true",
     "    timeout: 10000",
     "    expected-status: 200-302,401"],
]


def patch_config(text):
    lines = text.splitlines()
    changed = False
    lines, c = provider_def(lines)
    changed |= c
    # insert missing home groups right after proxy-groups:
    gtop = next((i for i, l in enumerate(lines) if re.match(r"^proxy-groups:\s*$", l)), None)
    if gtop is None:
        fail("target has no proxy-groups section")
    # match existing group entry indentation (generated YAML uses col 0,
    # subscription YAML uses 2 spaces; mixing indents in one sequence is invalid)
    indent = "  "
    for l in lines[gtop + 1:]:
        m = re.match(r"^(\s*)-\s+name:", l)
        if m:
            indent = m.group(1)
            break
        if re.match(r"^[A-Za-z][\w-]*:", l):
            break
    for block in reversed(HOME_GROUPS):
        name = block[0].split("name:", 1)[1].strip()
        if group_span(lines, name) is None:
            adj = [indent + l[2:] if l.startswith("  ") else l for l in block]
            lines = lines[:gtop + 1] + adj + lines[gtop + 1:]
            changed = True
    # ensure 节点选择 contains 家宽选择
    span = group_span(lines, "节点选择")
    if span:
        s, e = span
        if not any("家宽选择" in l for l in lines[s:e]):
            for i in range(s, e):
                if re.match(r"^\s*-\s+自动选择\s*$", lines[i]):
                    indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
                    lines = lines[:i + 1] + [f"{indent}- 家宽选择"] + lines[i + 1:]
                    changed = True
                    break
    return "\n".join(lines) + "\n", changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="/etc/openclash/config/home-subscription.yaml")
    ap.add_argument("--provider", default="/etc/openclash/proxy_provider/home-pool.yaml")
    ap.add_argument("--config", default="")
    ap.add_argument("--patch-only", action="store_true",
                    help="only patch --config groups/provider def, do not refresh provider")
    a = ap.parse_args()

    if not a.patch_only:
        try:
            src = open(a.source, encoding="utf-8", errors="ignore").read()
        except OSError as e:
            fail(f"source unreadable: {e}")
        home = extract_home_nodes(src)
        if len(home) < 3:
            fail(f"home nodes {len(home)} < 3, keep previous provider")
        content = "proxies:\n" + "\n".join("\n".join(b) for b in home) + "\n"
        old = ""
        if os.path.exists(a.provider):
            old = open(a.provider, encoding="utf-8", errors="ignore").read()
        if content != old:
            atomic_write(a.provider, content)
        print(f"OK home-pool {len(home)} nodes, changed={content != old}")

    if a.config:
        try:
            text = open(a.config, encoding="utf-8", errors="ignore").read()
        except OSError as e:
            fail(f"config unreadable: {e}")
        new, changed = patch_config(text)
        if changed:
            bak = a.config + ".bak-homepool"
            if not os.path.exists(bak):
                atomic_write(bak, text)
            atomic_write(a.config, new)
        print(f"OK config patched={changed} {a.config}")
    print("VERIFY OK")


if __name__ == "__main__":
    main()
