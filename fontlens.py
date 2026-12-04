#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fontlens — 字体残留考古镜 🔍

macOS 字体域只读审计：用户域/本地域/系统域/应用私藏字体仓一次扫清。
纯标准库，零依赖，零联网，唯一写入是 --json 指定的基线文件。删除永远由你决定。

判决编号
  FL-01  用户域字体清单（~/Library/Fonts）
  FL-02  本地域手动字体（/Library/Fonts 内非系统自带）
  FL-03  应用私藏字体仓（app bundle 内 fonts 目录，默认 >10MB 报告）
  FL-04  跨域家族遮蔽（同一字体家族在多个域各一份，应用取哪个取决于注册顺序）
  FL-05  同域多版本（同家族+同子族名在同域出现 2+ 文件）
  FL-06  巨包单字体（单文件 >20MB，多为 CJK 兜底字库）
  FL-07  失主字体目录（--deep：Application Support 下字体仓，宿主 app 已消失）
  FL-08  字体缓存堆积（--deep）
  FL-90/91/92  基线漂移：新增 / 消失 / 增长

用法
  python3 fontlens.py                    # 浅扫：三域 + /Applications 私藏
  python3 fontlens.py --deep             # + Application Support 失主/缓存
  python3 fontlens.py --json base.json   # 存基线
  python3 fontlens.py --baseline base.json
  python3 fontlens.py --min-mb 5         # 私藏仓报告阈值
  python3 fontlens.py --selftest

退出码 0=干净 1=有判决 2=超阈值
"""
import argparse
import glob
import hashlib
import json
import os
import struct
import sys
import time

VERSION = "1.0.0"
MB = 1000_000
BUNDLE_MB_DEFAULT = 10
BIGFONT_MB = 20

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
CYAN = "\033[36m"
DIM = "\033[2m"
BOLD = "\033[1m"
RESET = "\033[0m"

USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(color, text):
    return f"{color}{text}{RESET}" if USE_COLOR else text


# ---------------------------------------------------------------- sfnt 解析
SFNT_MAGICS = (0x00010000, 0x4F54544F, 0x74727565)  # 1.0 / OTTO / true


def _decode_name_bytes(platform_id, raw):
    if platform_id in (0, 3):
        return raw.decode("utf-16-be", "ignore")
    return raw.decode("mac_roman", "ignore")


def parse_name_table(table):
    """解析 name 表字节流（fmt 0/1），返回 nameID→字符串 映射。损坏返回 {}。"""
    try:
        if len(table) <= 6:
            return {}
        fmt, count, str_off = struct.unpack(">3H", table[:6])
        if fmt not in (0, 1) or count == 0 or count > 256:
            return {}
        out = {}
        for i in range(count):
            rec = table[6 + 12 * i: 6 + 12 * i + 12]
            if len(rec) < 12:
                break
            pid, _eid, _lid, nid, ln, off = struct.unpack(">6H", rec)
            if nid in (1, 2, 4, 6) and nid not in out:
                s, e = str_off + off, str_off + off + ln
                if e <= len(table):
                    out[nid] = _decode_name_bytes(pid, table[s:e])
        return out
    except (struct.error, MemoryError):
        return {}


def _sfnt_names_from_file(f, face_off, fsize):
    """从已打开文件 face_off 处的表目录定位 name 表并解析（两段 seek，不整读文件）。"""
    try:
        f.seek(face_off)
        head = f.read(4096)
        if len(head) < 12:
            return None, None, None
        magic = struct.unpack(">I", head[:4])[0]
        if magic not in SFNT_MAGICS:
            return None, None, None
        num_tables = struct.unpack(">H", head[4:6])[0]
        if num_tables == 0 or num_tables > 512:
            return None, None, None
        for i in range(num_tables):
            rec = head[12 + 16 * i: 12 + 16 * i + 16]
            if len(rec) < 16:
                return None, None, None
            tag, _sum, off, length = struct.unpack(">4sIII", rec)
            if tag == b"name":
                if length <= 6 or off + length > fsize:
                    return None, None, None
                f.seek(face_off + off)
                names = parse_name_table(f.read(min(length, 65536)))
                return names.get(1), names.get(2), names.get(4) or names.get(6)
        return None, None, None
    except (OSError, struct.error):
        return None, None, None


def parse_sfnt_names(buf):
    """从 sfnt(ttf/otf) 字节流提取 (family, subfamily, full_name)。损坏返回 (None,)*3。"""
    try:
        if len(buf) < 12:
            return None, None, None
        magic = struct.unpack(">I", buf[:4])[0]
        if magic not in SFNT_MAGICS:
            return None, None, None
        num_tables = struct.unpack(">H", buf[4:6])[0]
        if num_tables == 0 or num_tables > 512:
            return None, None, None
        for i in range(num_tables):
            rec = buf[12 + 16 * i: 12 + 16 * i + 16]
            if len(rec) < 16:
                return None, None, None
            tag, _sum, off, length = struct.unpack(">4sIII", rec)
            if tag == b"name":
                if length <= 6 or off + length > len(buf):
                    return None, None, None
                names = parse_name_table(buf[off: off + length])
                return names.get(1), names.get(2), names.get(4) or names.get(6)
        return None, None, None
    except (struct.error, MemoryError):
        return None, None, None


def parse_ttc_offsets(buf):
    """ttc 集合头：返回每个 face 在文件内的偏移（最多 9 个）。"""
    try:
        if len(buf) < 12 or buf[:4] != b"ttcf":
            return []
        _ver, n = struct.unpack(">II", buf[4:12])
        if n == 0 or n > 64:
            return []
        out = []
        for i in range(min(n, 9)):
            off = struct.unpack(">I", buf[12 + 4 * i: 16 + 4 * i])[0]
            out.append(off)
        return out
    except struct.error:
        return []


def probe_font(path):
    """探测单个字体文件 → dict(size, families=[(fam, sub, full)...], ok, kind)。
    策略：读头 4KB 拿表目录/ttc 偏移 → seek 定点读 name 表。
    巨包（Apple Color Emoji 192MB）也不整读文件。"""
    info = {"size": 0, "families": [], "ok": False, "kind": ""}
    try:
        info["size"] = os.path.getsize(path)
        fsize = info["size"]
        with open(path, "rb") as f:
            head = f.read(4096)
            if head[:4] == b"ttcf":
                info["kind"] = "ttc"
                fams = []
                for off in parse_ttc_offsets(head):
                    if off >= fsize:
                        continue
                    fam, sub, full = _sfnt_names_from_file(f, off, fsize)
                    if fam:
                        fams.append((fam, sub or "Regular", full or fam))
                info["families"] = fams
                info["ok"] = bool(fams)
            else:
                info["kind"] = "otf" if head[:4] == b"OTTO" else "ttf"
                fam, sub, full = _sfnt_names_from_file(f, 0, fsize)
                info["ok"] = fam is not None
                if fam:
                    info["families"] = [(fam, sub or "Regular", full or fam)]
        return info
    except OSError:
        return info


# ---------------------------------------------------------------- 扫描域
DOMAIN_USER = "user"
DOMAIN_LOCAL = "local"
DOMAIN_SYSTEM = "system"


def default_domains(home):
    return [
        (DOMAIN_USER, os.path.join(home, "Library", "Fonts")),
        (DOMAIN_LOCAL, "/Library/Fonts"),
        (DOMAIN_SYSTEM, "/System/Library/Fonts"),
    ]


def scan_domain(domain, path, recurse=False):
    """返回 [record]；record=dict(path,domain,size,families,ok,kind,mtime)"""
    records = []
    if not os.path.isdir(path):
        return records
    it = os.walk(path) if recurse else [(path, [], os.listdir(path) if os.path.isdir(path) else [])]
    for root, _dirs, files in it:
        for fn in sorted(files):
            if not fn.lower().endswith((".ttf", ".otf", ".ttc")):
                continue
            fp = os.path.join(root, fn)
            try:
                mt = os.path.getmtime(fp)
            except OSError:
                mt = 0
            info = probe_font(fp)
            records.append({
                "path": fp, "domain": domain, "size": info["size"],
                "ok": info["ok"], "kind": info["kind"],
                "families": info["families"], "mtime": int(mt),
            })
    return records


FONT_DIR_NAMES = {"fonts", "font", "typefaces"}


def find_app_bundles(apps_root, min_bytes, max_depth=5):
    """app bundle 内私藏字体目录 → [(dir, total_bytes, n_files, app_name)]"""
    out = []
    if not os.path.isdir(apps_root):
        return out
    for app in sorted(glob.glob(os.path.join(apps_root, "*.app"))):
        app_name = os.path.basename(app)[:-4]
        for root, dirs, files in os.walk(app):
            depth = root[len(app):].count(os.sep)
            if depth > max_depth:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
            if os.path.basename(root).lower() in FONT_DIR_NAMES:
                total = n = 0
                for f in files:
                    if f.lower().endswith((".ttf", ".otf", ".ttc")):
                        try:
                            total += os.path.getsize(os.path.join(root, f))
                            n += 1
                        except OSError:
                            pass
                if total >= min_bytes:
                    out.append((root, total, n, app_name))
    out.sort(key=lambda x: -x[1])
    return out


def find_orphan_font_dirs(support_root, apps_root, min_files=3):
    """--deep：Application Support 下字体目录，其宿主 app 名在 /Applications 已不存在。
    宿主推断：support/<Vendor>/<App>/.../fonts 中路径含的 app-like 段。"""
    out = []
    if not os.path.isdir(support_root):
        return out
    installed = {os.path.basename(p)[:-4].lower() for p in glob.glob(os.path.join(apps_root, "*.app"))}
    for hit in glob.glob(os.path.join(support_root, "**"), recursive=True):
        if os.path.basename(hit).lower() not in FONT_DIR_NAMES or not os.path.isdir(hit):
            continue
        fonts = [f for f in os.listdir(hit) if f.lower().endswith((".ttf", ".otf", ".ttc"))] if os.path.isdir(hit) else []
        if len(fonts) < min_files:
            continue
        # 宿主候选：路径里 Application Support 之后第一个/第二个目录段
        rel = os.path.relpath(hit, support_root)
        segs = rel.split(os.sep)
        owner = segs[0] if segs else ""
        owner_clean = owner.lower().replace(" ", "")
        known = any(owner_clean in a.lower().replace(" ", "") or a.lower() in owner_clean
                    for a in installed if len(a) > 3)
        if not known:
            out.append((hit, len(fonts)))
    return out


def find_font_caches(home, local_caches="/Library/Caches"):
    out = []
    for base in (os.path.join(home, "Library", "Caches"), local_caches):
        for pat in ("*[Ff]ont*", "*[Ff]ontd*", "*Type*"):
            for d in glob.glob(os.path.join(base, pat)):
                if os.path.isdir(d):
                    total = n = 0
                    for root, _dirs, files in os.walk(d):
                        for f in files:
                            try:
                                total += os.path.getsize(os.path.join(root, f))
                                n += 1
                            except OSError:
                                pass
                    if n:
                        out.append((d, n, total))
    return out


# ---------------------------------------------------------------- 判决
def build_verdicts(records, bundles, orphans, caches, min_bundle_bytes):
    """返回 [(code, level, title, detail_lines, recover_bytes)]"""
    v = []

    user_recs = [r for r in records if r["domain"] == DOMAIN_USER]
    local_recs = [r for r in records if r["domain"] == DOMAIN_LOCAL]
    sys_recs = [r for r in records if r["domain"] == DOMAIN_SYSTEM]

    user_mb = sum(r["size"] for r in user_recs) / MB
    v.append(("FL-01", "INFO", f"用户域字体 {len(user_recs)} 个 / {user_mb:.1f}MB（~/Library/Fonts）",
              [f"~ {os.path.basename(r['path'])}  {r['size']/MB:.1f}MB  {fam0(r)}"
               for r in sorted(user_recs, key=lambda x: -x["size"])[:12]]
              or ["用户域 0 个散装字体——干净"], int(user_mb * MB)))

    loc_mb = sum(r["size"] for r in local_recs) / MB
    bad_local = [r for r in local_recs if not looks_apple(r["path"])]
    v.append(("FL-02", "MID" if bad_local else "INFO",
              f"本地域字体 {len(local_recs)} 个 / {loc_mb:.1f}MB，手动安装 {len(bad_local)} 个（/Library/Fonts）",
              [f"~ {os.path.basename(r['path'])}  {r['size']/MB:.1f}MB  {fam0(r)}"
               f"{'  [系统预装]' if not bad_local or r in [x for x in local_recs if x not in bad_local] else ''}"
               for r in sorted(local_recs, key=lambda x: -x["size"])[:12]]
              or ["本地域空"], int(sum(r["size"] for r in bad_local))))

    if bundles:
        tot = sum(b[1] for b in bundles)
        lines = [f"~ {os.path.basename(b[0])}  {b[1]/MB:.1f}MB x{b[2]}  (inside {b[3]})"
                 for b in bundles[:10]]
        v.append(("FL-03", "HIGH", f"应用私藏字体仓 {len(bundles)} 处 / 共 {tot/MB:.1f}MB",
                  lines + ["^ 随 app 一起安装；卸载 app 才能释放，删除前确认不再使用该应用"], tot))
    else:
        v.append(("FL-03", "INFO", "应用私藏字体仓 0 处", ["无 app 私藏超阈值"], 0))

    # FL-04 跨域家族遮蔽
    by_fam = {}
    for r in records:
        for fam, _sub, _full in r["families"]:
            key = fam.strip().lower()
            if key:
                by_fam.setdefault(key, {}).setdefault(r["domain"], []).append(r)
    shadow = {f: d for f, d in by_fam.items() if len(d) > 1}
    if shadow:
        lines = []
        for fam, doms in sorted(shadow.items())[:8]:
            parts = [f"{dm}:{len(rs)}个" for dm, rs in doms.items()]
            lines.append(f"~ {doms[list(doms)[0]][0]['families'][0][0]}  ←  {' + '.join(parts)}")
        v.append(("FL-04", "MID", f"跨域家族遮蔽 {len(shadow)} 组",
                  lines + ["^ 同名家族多个域各一份时，应用实际用哪个取决于字体注册顺序——文案渲染可能与设计稿不符"], 0))
    else:
        v.append(("FL-04", "INFO", "跨域家族遮蔽 0 组", ["无同名家族散布多域"], 0))

    # FL-05 同域多版本（同家族+同子族）
    seen = {}
    for r in records:
        for fam, sub, _full in r["families"]:
            seen.setdefault((r["domain"], fam.strip().lower(), (sub or "").strip().lower()), []).append(r)
    dups = {k: v2 for k, v2 in seen.items() if len(v2) > 1}
    if dups:
        lines = [f"~ {v2[0]['families'][0][0]} ({v2[0]['families'][0][1]}) in {k[0]}: "
                 + " / ".join(os.path.basename(x["path"]) for x in v2[:3])
                 for k, v2 in sorted(dups.items())[:8]]
        dup_mb = int(sum(x["size"] for v2 in dups.values() for x in v2[1:]))
        v.append(("FL-05", "MID", f"同域重复版本 {len(dups)} 组",
                  lines + ["^ 同域同家族同字重的多份拷贝通常来自多次安装，留一份即可"], dup_mb))
    else:
        v.append(("FL-05", "INFO", "同域重复版本 0 组", ["无重复拷贝"], 0))

    big = [r for r in records if r["size"] > BIGFONT_MB * MB]
    if big:
        lines = [f"~ {os.path.basename(r['path'])} [{r['domain']}]  {r['size']/MB:.0f}MB  {fam0(r)}"
                 for r in sorted(big, key=lambda x: -x["size"])[:8]]
        v.append(("FL-06", "INFO", f"巨包单字体 {len(big)} 个（>{BIGFONT_MB}MB，多为 CJK 兜底字库）",
                  lines + [f"^ 系统域巨包属于 macOS，不动；用户/本地域巨包若不用可释放"], int(sum(r["size"] for r in big if r["domain"] != DOMAIN_SYSTEM))))
    else:
        v.append(("FL-06", "INFO", "巨包单字体 0 个", [f"无 >{BIGFONT_MB}MB 单字体"], 0))

    if orphans:
        lines = [f"~ {d.replace(os.path.expanduser('~'), '~')}  {n} 个字体、宿主 app 不在"
                 for d, n in orphans[:8]]
        v.append(("FL-07", "HIGH", f"失主字体目录 {len(orphans)} 处",
                  lines + ["^ 装它的应用已卸载，这些字体成了孤儿——整目录可移入废纸篓观察一周"], 0))
    else:
        v.append(("FL-07", "INFO", "失主字体目录 0 处", ["无孤儿字体仓"], 0))

    if caches:
        tot = sum(x[2] for x in caches)
        lines = [f"~ {d.replace(os.path.expanduser('~'), '~')}  {n} 文件 {t/MB:.1f}MB"
                 for d, n, t in caches[:6]]
        v.append(("FL-08", "LOW", f"字体缓存 {len(caches)} 处 / {tot/MB:.1f}MB",
                  lines + ["^ 缓存可安全清（系统会重建），但收益通常有限"], tot))
    else:
        v.append(("FL-08", "INFO", "字体缓存 0 处", ["无字体缓存堆积"], 0))

    return v


def fam0(r):
    return r["families"][0][0] if r["families"] else "?"


def looks_apple(path):
    """本地域里系统自带的（Supplemental 之外的 Apple 分发字体）粗判：
    Arial/Times 等经典字体在部分系统预装于本地域——按名字集合识别，避免误报。"""
    name = os.path.basename(path).lower()
    APPLE_PREINSTALLED = {
        "arial unicode.ttf", "arial.ttf", "arial bold.ttf", "arial italic.ttf", "arial bold italic.ttf",
        "times new roman.ttf", "courier new.ttf", "verdana.ttf", "georgia.ttf", "trebuchet ms.ttf",
        "comic sans ms.ttf", "impact.ttf", "webdings.ttf", "wingdings.ttf", "wingdings 2.ttf",
        "wingdings 3.ttf", "test drive regular.ttf",
    }
    return name in APPLE_PREINSTALLED


# ---------------------------------------------------------------- 基线
def baseline_snapshot(records, bundles, orphans, caches):
    return {
        "tool": "fontlens", "version": VERSION, "ts": int(time.time()),
        "fonts": [
            {"p": r["path"].replace(os.path.expanduser("~"), "~"), "d": r["domain"],
             "s": r["size"], "fam": fam0(r), "k": r["kind"]}
            for r in sorted(records, key=lambda x: x["path"])
        ],
        "bundles": [{"p": b[0].replace(os.path.expanduser("~"), "~"), "s": b[1], "n": b[2]}
                    for b in bundles],
        "orphans": [d.replace(os.path.expanduser("~"), "~") for d, _n in orphans],
        "caches": [{"p": d.replace(os.path.expanduser("~"), "~"), "n": n, "s": s}
                   for d, n, s in caches],
    }


def diff_baseline(old, records, bundles, orphans, caches):
    v = []
    old_fonts = {f["p"]: f for f in old.get("fonts", [])}
    cur_fonts = {r["path"].replace(os.path.expanduser("~"), "~"):
                 {"p": r["path"].replace(os.path.expanduser("~"), "~"), "d": r["domain"],
                  "s": r["size"], "fam": fam0(r), "k": r["kind"]}
                 for r in records}
    added = [f for p, f in cur_fonts.items() if p not in old_fonts]
    gone = [f for p, f in old_fonts.items() if p not in cur_fonts]
    grown = [f for p, f in cur_fonts.items()
             if p in old_fonts and f["s"] - old_fonts[p]["s"] > MB]
    if added:
        v.append(("FL-90", "MID", f"基线以来新增字体 {len(added)} 个",
                  [f"~ {f['fam']}  {f['s']/MB:.1f}MB  [{f['d']}]  {os.path.basename(f['p'])}"
                   for f in sorted(added, key=lambda x: -x["s"])[:10]], sum(f["s"] for f in added)))
    else:
        v.append(("FL-90", "INFO", "基线以来新增字体 0 个", [], 0))
    if gone:
        v.append(("FL-91", "INFO", f"基线以来消失字体 {len(gone)} 个",
                  [f"~ {f['fam']}  {os.path.basename(f['p'])}" for f in gone[:10]],
                  -sum(f["s"] for f in gone)))
    else:
        v.append(("FL-91", "INFO", "基线以来消失字体 0 个", [], 0))
    if grown:
        v.append(("FL-92", "LOW", f"基线以来明显增长 {len(grown)} 个",
                  [f"~ {f['fam']}  {old_fonts[f['p']]['s']/MB:.0f}MB → {f['s']/MB:.0f}MB"
                   for f in grown[:10]], sum(f["s"] - old_fonts[f["p"]]["s"] for f in grown)))
    else:
        v.append(("FL-92", "INFO", "基线以来无明显增长", [], 0))
    old_b = {b["p"]: b for b in old.get("bundles", [])}
    cur_b = {b[0].replace(os.path.expanduser("~"), "~"): {"s": b[1], "n": b[2]} for b in bundles}
    nb = [p for p in cur_b if p not in old_b]
    if nb:
        v.append(("FL-90", "MID", f"新增应用私藏仓 {len(nb)} 处",
                  [f"~ {os.path.basename(p)}  {cur_b[p]['s']/MB:.1f}MB" for p in nb[:6]],
                  sum(cur_b[p]["s"] for p in nb)))
    return v


# ---------------------------------------------------------------- 输出
LEVEL_STYLE = {
    "HIGH": (RED, "[高]"), "MID": (YELLOW, "[中]"),
    "LOW": (DIM, "[低]"), "INFO": (GREEN, "[信息]"),
}


def print_report(verdicts, elapsed, deep):
    print(c(BOLD, f"\n🔍 fontlens v{VERSION} — 字体残留考古镜"))
    print(c(DIM, f"   只读扫描 · 零依赖 · 零联网 · deep={'on' if deep else 'off'} · {elapsed:.1f}s\n"))
    total_recover = 0
    n_find = 0
    for code, level, title, lines, rec in verdicts:
        color, tag = LEVEL_STYLE[level]
        print(f"{color}{tag}{RESET} {c(BOLD, code)} {title}")
        for ln in lines:
            print(f"    {ln}")
        if rec > 0 and level in ("HIGH", "MID", "LOW"):
            total_recover += rec
            n_find += 1
        print()
    if total_recover:
        print(c(CYAN, f"▶ 可关注体积约 {total_recover/MB/1000:.2f} GB（{n_find} 项；删除永远由你决定）"))
    else:
        print(c(GREEN, "▶ 无高优先发现——字体域干净"))
    print(c(DIM, "删除前把本报告读两遍；系统域字体属于 macOS，永远不碰。"))


# ---------------------------------------------------------------- 主流程
def run(args, home=None):
    home = home or os.path.expanduser("~")
    t0 = time.time()
    domains = default_domains(home)
    records = []
    for dom, path in domains:
        records.extend(scan_domain(dom, path))
    bundles = find_app_bundles("/Applications", (args.min_mb if hasattr(args, "min_mb") else BUNDLE_MB_DEFAULT) * MB)
    orphans, caches = [], []
    if getattr(args, "deep", False):
        orphans = find_orphan_font_dirs(os.path.join(home, "Library", "Application Support"), "/Applications")
        caches = find_font_caches(home)
    verdicts = build_verdicts(records, bundles, orphans, caches,
                              (args.min_mb if hasattr(args, "min_mb") else BUNDLE_MB_DEFAULT) * MB)
    if getattr(args, "baseline", None) and os.path.isfile(args.baseline):
        try:
            old = json.load(open(args.baseline))
            verdicts = diff_baseline(old, records, bundles, orphans, caches) + verdicts
        except (ValueError, KeyError):
            print("warning: baseline unreadable, treating as fresh scan")
    elapsed = time.time() - t0
    if getattr(args, "json_out", None):
        snap = baseline_snapshot(records, bundles, orphans, caches)
        with open(args.json_out, "w") as f:
            json.dump(snap, f, ensure_ascii=False, indent=1)
        print(f"baseline written: {args.json_out}")
    if not getattr(args, "quiet", False):
        print_report(verdicts, elapsed, getattr(args, "deep", False))
    has_find = any(level in ("HIGH", "MID", "LOW") for _c, level, *_ in verdicts)
    return 2 if getattr(args, "threshold_exit", False) and has_find else (1 if has_find else 0)


def main(argv=None):
    ap = argparse.ArgumentParser(description="fontlens — 字体残留考古镜（只读/零依赖）")
    ap.add_argument("--deep", action="store_true", help="加扫 Application Support 失主字体与缓存")
    ap.add_argument("--json", dest="json_out", metavar="FILE", help="把扫描快照写成基线 JSON")
    ap.add_argument("--baseline", metavar="FILE", help="与既有基线对比漂移")
    ap.add_argument("--min-mb", type=int, default=BUNDLE_MB_DEFAULT, help="应用私藏仓报告阈值 MB（默认 10）")
    ap.add_argument("--threshold-exit", action="store_true", help="有发现时退出码 2（接 cron）")
    ap.add_argument("--quiet", action="store_true", help="不打印报告（配合 --json）")
    ap.add_argument("--selftest", action="store_true", help="运行不变量自测")
    ap.add_argument("--version", action="version", version=f"fontlens {VERSION}")
    args = ap.parse_args(argv)
    if args.selftest:
        sys.exit(selftest())
    sys.exit(run(args))


# ---------------------------------------------------------------- 自测
def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def make_ttf_bytes(family="FakeSerif", subfamily="Regular"):
    def utf16(s):
        return s.encode("utf-16-be")
    strings = b""
    records = b""
    offset = 0
    entries = ((1, family), (2, subfamily), (4, f"{family} {subfamily}"),
               (6, family.replace(" ", "") + "-" + subfamily))
    for nid, txt in entries:
        data = utf16(txt)
        records += struct.pack(">6H", 3, 1, 0x409, nid, len(data), offset)
        strings += data
        offset += len(data)
    name = struct.pack(">3H", 0, len(entries), 6 + 12 * len(entries)) + records + strings
    hdr = struct.pack(">IHHHH", 0x00010000, 1, 16, 0, 0)
    rec = struct.pack(">4sIII", b"name", 0, 12 + 16, len(name))
    return hdr + rec + name


def make_ttc_bytes(faces):
    parts = [make_ttf_bytes(*f) for f in faces]
    offsets, pos = [], 12 + 4 * len(parts)
    for p in parts:
        offsets.append(pos)
        pos += len(p)
    hdr = b"ttcf" + struct.pack(">II", 0x00010000, len(parts))
    hdr += b"".join(struct.pack(">I", o) for o in offsets)  # 头部=12字节：tag4+ver4+count4
    return hdr + b"".join(parts)


def selftest():
    import shutil
    import tempfile
    results = []

    def check(name, cond):
        results.append((name, bool(cond)))

    tmp = tempfile.mkdtemp(prefix="fontlens_selftest_")
    try:
        # --- 1..6 sfnt 解析 ---
        buf = make_ttf_bytes("TestSerif", "Bold")
        fam, sub, full = parse_sfnt_names(buf)
        check("T01 ttf family", fam == "TestSerif")
        check("T02 ttf subfamily", sub == "Bold")
        check("T03 ttf fullname", full == "TestSerif Bold")
        garbage = bytes(range(256)) * 4
        check("T04 garbage no crash", parse_sfnt_names(garbage) == (None, None, None))
        check("T05 empty no crash", parse_sfnt_names(b"") == (None, None, None))
        check("T06 truncated header safe", parse_sfnt_names(buf[:8]) == (None, None, None))

        # ttc（新 API：偏移表 + 定点读）
        ttc = make_ttc_bytes([("FamA", "Regular"), ("FamB", "Italic")])
        offs = parse_ttc_offsets(ttc)
        check("T07 ttc two offsets", len(offs) == 2)
        import io as _io
        with _io.BytesIO(ttc) as bf:
            f0 = _sfnt_names_from_file(bf, offs[0], len(ttc))
            f1 = _sfnt_names_from_file(bf, offs[1], len(ttc))
        check("T07b ttc faces named", f0[0] == "FamA" and f1[0] == "FamB")
        check("T08 ttc garbage", parse_ttc_offsets(garbage) == [])

        # 巨包场景：name 表在 4KB 窗口之外（填充到 8KB 后再放 name 表），seek 定点读必须成功
        inner = make_ttf_bytes("DeepFam")
        name_tbl = inner[28:]  # 12B 头 + 16B 表记录 + name 表
        new_head = (struct.pack(">IHHHH", 0x00010000, 1, 16, 0, 0)
                    + struct.pack(">4sIII", b"name", 0, 8192, len(name_tbl)))
        padded = new_head + b"\0" * (8192 - 28) + name_tbl
        assert len(padded) == 8192 + len(name_tbl)
        with _io.BytesIO(padded) as bf:
            deep_names = _sfnt_names_from_file(bf, 0, len(padded))
        check("T06b name beyond 4KB", deep_names[0] == "DeepFam")

        otf = b"OTTO" + make_ttf_bytes("TestSerif", "Bold")[4:]
        fam2, _s, _f = parse_sfnt_names(otf)
        check("T09 otf magic accepted", fam2 == "TestSerif")

        probe = probe_font.__wrapped__ if hasattr(probe_font, "__wrapped__") else probe_font
        # --- probe_font on fake files ---
        fake_ttf = os.path.join(tmp, "x.ttf")
        _write(fake_ttf, make_ttf_bytes("ProbeFam"))
        pi = probe_font(fake_ttf)
        check("T10 probe ok", pi["ok"] and pi["families"][0][0] == "ProbeFam")
        fake_bad = os.path.join(tmp, "bad.ttf")
        _write(fake_bad, b"not a font at all" * 10)
        pi2 = probe_font(fake_bad)
        check("T11 probe bad flagged", pi2["ok"] is False)
        fake_ttc = os.path.join(tmp, "y.ttc")
        _write(fake_ttc, ttc)
        pi3 = probe_font(fake_ttc)
        check("T12 probe ttc", pi3["ok"] and len(pi3["families"]) == 2)

        # --- FakeHome 域扫描与判决 ---
        fh = os.path.join(tmp, "home")
        user_fonts = os.path.join(fh, "Library/Fonts")
        local_fonts = os.path.join(tmp, "LibraryFonts")     # 注入替代 /Library/Fonts
        sys_fonts = os.path.join(tmp, "SystemFonts")
        _write(os.path.join(user_fonts, "MyFont.ttf"), make_ttf_bytes("ShadowFam", "Regular"))
        big = make_ttf_bytes("BigFam") + b"\0" * (22 * MB)
        _write(os.path.join(local_fonts, "BigOne.ttf"), big)
        _write(os.path.join(sys_fonts, "SysShadow.ttf"), make_ttf_bytes("ShadowFam", "Regular"))
        _write(os.path.join(sys_fonts, "SysDup.ttf"), make_ttf_bytes("DupFam", "Regular"))
        _write(os.path.join(sys_fonts, "SysDup2.ttf"), make_ttf_bytes("DupFam", "Regular"))

        recs = []
        recs += scan_domain(DOMAIN_USER, user_fonts)
        recs += scan_domain(DOMAIN_LOCAL, local_fonts)
        recs += scan_domain(DOMAIN_SYSTEM, sys_fonts)
        check("T13 scan counts", len(recs) == 5)
        check("T14 domains tagged", {r["domain"] for r in recs} == {"user", "local", "system"})

        bundles = [("/Applications/FakeApp.app/Contents/Resources/fonts", 12 * MB, 3, "FakeApp")]
        verdicts = build_verdicts(recs, bundles, [], [], BUNDLE_MB_DEFAULT * MB)
        codes = {v0[0]: v0 for v0 in verdicts}
        check("T15 FL-01 counts user", "1 个" in codes["FL-01"][2])
        check("T16 FL-06 flags big", "巨包单字体 1" in codes["FL-06"][2])
        check("T17 FL-04 flags shadow", "遮蔽 1 组" in codes["FL-04"][2])
        check("T18 FL-05 flags dup", "重复版本 1 组" in codes["FL-05"][2])
        check("T19 FL-03 high", codes["FL-03"][1] == "HIGH")
        rec_bytes = sum(v[4] for v in verdicts if v[4] > 0 and v[1] in ("HIGH", "MID", "LOW"))
        check("T20 recover math positive", rec_bytes > 0)

        # FL-07 失主目录
        orphan_dir = os.path.join(fh, "Library/Application Support/GhostApp/fonts")
        for i in range(4):
            _write(os.path.join(orphan_dir, f"g{i}.ttf"), make_ttf_bytes(f"Ghost{i}"))
        found = find_orphan_font_dirs(os.path.join(fh, "Library/Application Support"), tmp)  # apps_root=tmp 无 .app
        check("T21 orphan found", len(found) == 1 and found[0][1] == 4)
        # 宿主存在时不报
        real_app = os.path.join(tmp, "GhostApp.app")
        os.makedirs(real_app, exist_ok=True)
        _write(os.path.join(real_app, "dummy.ttf"), b"")
        found2 = find_orphan_font_dirs(os.path.join(fh, "Library/Application Support"), tmp)
        check("T22 orphan suppressed when host installed", len(found2) == 0)

        # 只读不变量：跑完 run 后全树指纹不变（基线文件除外）
        tree_before = {}
        for root, _d, files in os.walk(tmp):
            for f in files:
                fp = os.path.join(root, f)
                tree_before[fp] = hashlib.sha256(open(fp, "rb").read()).hexdigest()

        class A:
            deep = True
            min_mb = 1
            baseline = None
            json_out = None
            quiet = True
            threshold_exit = False
        rc = run(A(), home=fh)
        check("T23 run returns int", isinstance(rc, int))
        tree_after = {}
        for root, _d, files in os.walk(tmp):
            for f in files:
                fp = os.path.join(root, f)
                tree_after[fp] = hashlib.sha256(open(fp, "rb").read()).hexdigest()
        check("T24 read-only tree unchanged", tree_before == tree_after)

        # 基线漂移：先用当前快照存基线 → 加一个新字体 → diff 报 FL-90
        base_path = os.path.join(tmp, "base.json")
        snap = baseline_snapshot(recs, bundles, [], [])
        with open(base_path, "w") as f:
            json.dump(snap, f)
        _write(os.path.join(user_fonts, "Newcomer.ttf"), make_ttf_bytes("NewFam"))
        recs2 = []
        recs2 += scan_domain(DOMAIN_USER, user_fonts)
        recs2 += scan_domain(DOMAIN_LOCAL, local_fonts)
        recs2 += scan_domain(DOMAIN_SYSTEM, sys_fonts)
        drift = diff_baseline(snap, recs2, [], [], 0)
        check("T25 FL-90 new font", any(d[0] == "FL-90" and "1 个" in d[2] for d in drift))
        # 反向：拿「新状态」当旧基线、拿「旧状态」当当前 → 原有字体全部判为消失
        drift_gone = diff_baseline(baseline_snapshot(recs2, [], [], []), recs, [], [], 0)
        check("T26 FL-91 gone font", any(d[0] == "FL-91" and "1 个" in d[2] for d in drift_gone))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    passed = sum(1 for _n, ok in results if ok)
    for n, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'}  {n}")
    print(f"selftest: {passed}/{len(results)} PASS")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    main()
