#!/usr/bin/env python3
"""Clash 订阅节点可达性修复工具（gpu.xltxy.top）

背景
----
FSCloud 等机场的节点域名同时给出两条入口：
  * A 记录 —— 境外 DigitalOcean / Linode 等，**在境内不可达**（SYN 被丢弃）
  * AAAA   —— 阿里云 2604:a880::/32、Hetzner 2a03:4000::/32 等，境内可达

而机场会**频繁轮换入口**（实测半小时内 jp33 的 A/AAAA 就从
165.22.155.156 / 2604:a880:...:f9e9:e001 变成 165.22.155.147 / ...:fa3e:3001），
旧地址随即废弃。

所以本工具**不做静态 hosts 钉死**——钉死的地址一旦轮换就是死地址，
反而会把本来能自动恢复的节点锁死。mihomo v1.19.x 已原生支持
IPv4→IPv6 双栈回退（hysteria2/UDP 同样适用），交给它动态解析即可。

本工具只做一件事：把机场写成**裸 IP**（且该 IP 在境内不可达）的节点，
还原成对应的机场域名。这样这些节点也能用上域名带来的 IPv6 入口。
还原是自校正的——只有当某域名的 A 记录与该裸 IP 完全一致时才替换，
机场改了入口 IP 后就自动不再替换，不会指错后端。

用法
----
    fix_hosts.py [--apply] [--no-restore] [--pin] [配置文件路径]

    --apply       真正写回配置文件（默认只打印）
    --no-restore  不做裸 IP→域名还原
    --pin         额外生成顶层 hosts: 钉死块（默认关闭；会随入口轮换失效，仅供排障参考）
    配置文件路径  默认 ~/.config/clash/config.yaml
"""
import ipaddress
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

DEFAULT_CONFIG = os.path.expanduser("~/.config/clash/config.yaml")
BEGIN = "# >>> ipv6-entry-fix >>>"
END = "# <<< ipv6-entry-fix <<<"
DOMAIN_RE = re.compile(r"server:\s*([a-z0-9.-]+\.dnscloudcloud\.top)")
IP_SERVER_RE = re.compile(r"server:\s*(\d{1,3}(?:\.\d{1,3}){3})\b")
DOMAIN_PARTS_RE = re.compile(r"^([a-z]+?)(\d*)([a-z]*)\.dnscloudcloud\.top$")
EXTRA_PREFIXES = ["de", "jp", "sg", "us", "th", "kr", "lin", "linsg", "linjp", "123"]


def dig(record_type, host, resolver="223.5.5.5"):
    """查询 DNS，失败重试一次（上游偶发丢包会导致域名解析不到）。"""
    for _ in range(2):
        try:
            out = subprocess.run(
                ["dig", "+short", "+time=2", "+tries=1", record_type, host, "@" + resolver],
                capture_output=True, text=True, timeout=8).stdout
        except Exception:
            continue
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ipaddress.ip_address(line)
                return line
            except ValueError:
                continue
    return ""


def ping_ok(ip):
    """ICMP 探测。只要求"有回包"——机场对 ICMP 限速会导致丢包率忽高忽低，
    用严格阈值会误判节点可用性。"""
    family = "-6" if ":" in ip else "-4"
    try:
        r = subprocess.run(
            ["ping", family, "-c", "2", "-W", "1", ip],
            capture_output=True, text=True, timeout=6).stdout
    except Exception:
        return False
    m = re.search(r"(\d+)%\s*packet loss", r)
    return bool(m) and int(m.group(1)) < 100


def candidate_domains(src):
    """从现有域名里提取 (前缀, 数字, 后缀) 组合，生成机场可能使用的域名候选。
    后缀只对"已经出现过该后缀"的前缀生效，否则候选集会翻倍。"""
    prefixes, nums = set(), set()
    suffix_by_prefix = {}
    for h in DOMAIN_RE.findall(src):
        m = DOMAIN_PARTS_RE.match(h)
        if not m:
            continue
        pre, num, suf = m.groups()
        if not pre:
            continue
        prefixes.add(pre)
        if num:
            nums.add(num)
        if suf:
            suffix_by_prefix.setdefault(pre, set()).add(suf)
    prefixes |= set(EXTRA_PREFIXES)
    nums |= {str(i) for i in range(1, 13)}

    cands = set()
    for p in sorted(prefixes):
        for n in sorted(nums, key=int):
            cands.add("%s%s.dnscloudcloud.top" % (p, n))
            for s in suffix_by_prefix.get(p, ()):
                cands.add("%s%s%s.dnscloudcloud.top" % (p, n, s))
    return sorted(cands)


def resolve_domains(domains, wanted_ips):
    """批量解析候选域名，返回 {裸IP: 域名}，只保留 A 记录命中目标 IP 的。"""
    found = {}

    def q(h):
        a = dig("A", h)
        return (h, a) if a in wanted_ips else None

    with ThreadPoolExecutor(max_workers=24) as ex:
        for r in ex.map(q, domains):
            if r:
                h, a = r
                found.setdefault(a, h)
    return found


def restore_domain_servers(src):
    """把不可达的裸 IP 节点还原成机场域名。返回 (新src, 替换说明列表)"""
    raw_ips = sorted(set(IP_SERVER_RE.findall(src)))
    if not raw_ips:
        return src, []

    unreachable = [ip for ip in raw_ips if not ping_ok(ip)]
    if not unreachable:
        return src, []

    mapping = resolve_domains(candidate_domains(src), set(unreachable))

    notes = []
    for ip in unreachable:
        dom = mapping.get(ip)
        if not dom:
            continue
        src = re.sub(r"(server:\s*)%s\b" % re.escape(ip), r"\g<1>" + dom, src)
        notes.append("    %s -> %s" % (ip, dom))
    return src, notes


def build_pin_block(src):
    """仅供排障参考：生成顶层 hosts: 钉死块。
    警告：机场轮换入口后钉死的地址会失效，比不钉更糟。"""
    hosts = sorted(set(DOMAIN_RE.findall(src)))
    lines = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        results = ex.map(_probe, hosts)
        for h, (addr, _kind) in zip(hosts, results):
            if addr:
                lines.append("    %s: %s" % (h, addr))
    return "\n".join(lines)


def _probe(host):
    a = dig("A", host)
    if a and ping_ok(a):
        return a, "v4"
    aaaa = dig("AAAA", host)
    if aaaa:
        return aaaa, "v6"
    return None, None


def main():
    args = sys.argv[1:]
    apply = "--apply" in args
    restore = "--no-restore" not in args
    pin = "--pin" in args
    positional = [a for a in args if not a.startswith("--")]
    config = positional[0] if positional else DEFAULT_CONFIG

    if not os.path.exists(config):
        sys.exit("找不到配置文件: %s" % config)
    src = open(config, encoding="utf-8").read()

    notes = []
    if restore:
        src, notes = restore_domain_servers(src)
        print("=== 裸 IP 节点还原为域名 ===")
        print("\n".join(notes) if notes else "(无可还原的裸 IP 节点)")

    block = ""
    if pin:
        block = build_pin_block(src)
        print("\n=== 顶层 hosts 钉死块 (仅排障参考) ===")
        print(block if block else "(空)")

    if not apply:
        print("\n(试运行，未写入；加 --apply 应用)")
        return

    src = re.sub(r"\n?%s\n.*?%s\n" % (re.escape(BEGIN), re.escape(END)), "\n", src, flags=re.S)
    if block:
        new_block = "%s\nhosts:\n%s\n%s\n" % (BEGIN, block, END)
        idx = src.find("\nproxies:")
        if idx == -1:
            sys.exit("配置里找不到 proxies: 段，放弃写入")
        src = src[:idx + 1] + new_block + src[idx + 1:]

    backup = config + ".bak.fixhosts"
    shutil.copy2(config, backup)
    open(config, "w", encoding="utf-8").write(src)
    print("\n已写入 %s (备份: %s)" % (config, backup))


if __name__ == "__main__":
    main()
