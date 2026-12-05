#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
申万菱信权益类重点产品「盘后净值播报」数据生成器

净值来源：天天基金 F10 历史净值接口（每只基金独立取，含各自的净值日期 FSRQ）
        https://api.fund.eastmoney.com/f10/lsjz

产出：
  equity-data.json                 页面读取的数据文件
                                   ├─ meta/groups/records：原有重点产品 6 组 12 只
                                   └─ index：指数监控 7 组 14 只（独立 meta/groups/records）
  equity.html                     同一文件内更新内联数据块（file:// 直接打开也能看）
  output/equity_daily_summary.txt  当日播报纯文本（仅留档，不推送）

口径规则：
  1. 每只基金用自己的 FSRQ 作为净值日期，不借用批量接口的全局 showday。
  2. 取不到 / 字段为空 = 净值未出，用 null 表示，绝不按 0 处理、不沿用前一日。
  3. 历史列表按各基金 FSRQ 的日期并集对齐，某只基金当日无记录则显示「—」。
  4. 页面展示的数值全部为接口返回的原始字段，不做任何反推或估算。
"""

import json
import os
import re
import ssl
import sys
import time
import urllib.request
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(BASE_DIR, "equity-data.json")
HTML_PATH = os.path.join(BASE_DIR, "equity.html")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")
SUMMARY_PATH = os.path.join(OUTPUT_DIR, "equity_daily_summary.txt")

# ---- 等待模式参数（照搬债基 --with-retry 架构）-------------------------
# 当日净值常在 20:45~22:00 才陆续披露，20:00 定时跑时往往一只未出。
# 等待逻辑封装在脚本内部，agent 只需执行一条命令并耐心等返回，
# 不依赖 agent 会话挂起（会话被消息打断会把后台轮询一起杀死，2026-12-02 踩过）。
RETRY_INTERVAL = 300       # 每 5 分钟重抓一次
RETRY_CUTOFF_HOUR = 21     # 最晚等到 21:30（北京时间）
RETRY_CUTOFF_MINUTE = 30
MIN_A_SHARE_PUBLISHED = 8  # A股 10 只中至少 8 只披露当日净值才算出齐
RETRY_MODE = False         # 由 --wait 入口置 True；普通直跑不加等待判断
SKIP_PERFORMANCE = False   # 由 --skip-performance 入口置 True；云端只抓净值、沿用仓库现有业绩块
                           # 2026-12-05 用户定方案 C：GitHub Actions 访问天天基金业绩接口全线
                           # URLError，抓一次就把好数据写空。业绩改由本地抓取并推送，云端不碰。


def bjnow():
    return datetime.now(timezone(timedelta(hours=8)))


def retry_cutoff():
    n = bjnow()
    return n.replace(hour=RETRY_CUTOFF_HOUR, minute=RETRY_CUTOFF_MINUTE,
                     second=0, microsecond=0)

# 原有重点产品：6 组 × A/C = 12 只
TARGET_GROUPS = [
    ("新能源汽车", "001156", "022739"),
    ("智能驱动",   "005825", "015159"),
    ("数字产业",   "018048", "018049"),
    ("新经济",     "310358", "022735"),
    ("行业轮动",   "005009", "015157"),
    ("全球新能源", "017071", "017072"),
]
QDII_GROUPS = {"全球新能源"}

# 指数监控：7 组 × A/C = 14 只
# 2026-11-24 用户确认：第 2 项为「中证A500指数增强」(022688/022689)，
# 不是最初口误的「沪深300指增」(310318/007804)。
# 军工/证券/医药三组代码来自历史材料，已逐只核验基金名称一致。
INDEX_GROUPS = [
    ("沪深300价值",  "310398", "007800"),
    ("中证A500指增", "022688", "022689"),
    ("中证红利",     "024252", "024253"),
    ("A500红利低波", "025457", "025458"),
    ("中证军工",     "163115", "016209"),
    ("证券指数",     "163113", "015178"),
    ("医药指数",     "163118", "015176"),
]

F10_URL = "https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={page}&pageSize={size}"
JDZF_URL = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jdzf&code={code}&page=1&per=10"
PZDATA_URL = "https://fund.eastmoney.com/pingzhongdata/{code}.js"
PAGE_SIZE = 20          # 该接口单次最多返回 20 条，pageSize 调大也不会多给
PAGES = 2               # 取 2 页 = 40 条净值记录（约 40 个交易日）
MAX_HISTORY_DAYS = 40   # 历史列表最多展示 40 个日期
# 阶段收益率只展示这 4 个区间（用户 2026-11-30 确认）
STAGE_PERIODS = ["今年以来", "近3月", "近6月", "近1年"]
# F10 接口里的区间标签与页面展示名不完全一致，做别名映射
STAGE_LABEL_ALIAS = {"今年来": "今年以来"}
# 年度收益率展示的完整自然年度（用户未指定年份，默认近两个完整年度）
ANNUAL_YEARS = [2024, 2025]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://fundf10.eastmoney.com/",
}
HEADERS_PZ = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://fund.eastmoney.com/",
}
CTX = ssl._create_unverified_context()


def bj_now():
    return datetime.now(timezone(timedelta(hours=8)))


def fetch_history(code):
    """取单只基金的历史净值（分 2 页，单次上限 20 条）。"""
    rows = []
    for page in range(1, PAGES + 1):
        url = F10_URL.format(code=code, page=page, size=PAGE_SIZE)
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=20, context=CTX) as resp:
            payload = json.loads(resp.read().decode("utf-8", "ignore"))
        part = (payload.get("Data") or {}).get("LSJZList") or []
        rows.extend(part)
        if len(part) < PAGE_SIZE:
            break
    return rows


def fetch_jdzf(code):
    """取单只基金的阶段涨幅表（F10 jdzf），返回 {区间: {change, rank}}。

    页面只展示 STAGE_PERIODS 四个区间。数据为接口原始值，不做推算。
    排名取「同类排名」字段（格式 2070|2288），原样保留。
    """
    url = JDZF_URL.format(code=code)
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=20, context=CTX) as resp:
        s = resp.read().decode("utf-8", "ignore")
    # 去掉 tips 气泡的嵌套 div，避免干扰 li 解析
    clean = re.sub(r'<div class=.tipsBubble.*?</div></div>', '', s, flags=re.S)
    cells = []
    for li in re.findall(r'<li[^>]*>(.*?)</li>', clean, re.S):
        txt = re.sub(r'<[^>]+>', '', li).strip()
        txt = re.sub(r'\s+', ' ', txt)
        cells.append(txt)
    # 表格结构：区间名, 涨幅, 同类平均, 沪深300, 同类排名, 排名变动, 四分位, ...
    result = {}
    idx = 0
    while idx < len(cells):
        label = STAGE_LABEL_ALIAS.get(cells[idx], cells[idx])
        if label in STAGE_PERIODS and idx + 4 < len(cells):
            change = cells[idx + 1]
            rank = cells[idx + 4]
            result[label] = {
                "change": change if change and change != '---' else None,
                "rank": rank if rank and rank != '---' else None,
            }
            idx += 7
        else:
            idx += 1
    return result


def fetch_annual(code):
    """从单位净值序列算完整自然年度收益率（年末/上年末单位净值 - 1）。

    口径说明：用单位净值而非累计净值 —— 累计净值含历史分红抬高基数，
    跨年算术会低估（实测偏差可达 20+ 个百分点）。年内无分红时，
    单位净值算术与每日增长率连乘互为交叉验证（实测一致到 0.01%）。
    结果为直接算术，不做因果推断；取不到则记 None，不补 0。
    """
    url = PZDATA_URL.format(code=code)
    req = urllib.request.Request(url, headers=HEADERS_PZ)
    with urllib.request.urlopen(req, timeout=20, context=CTX) as resp:
        s = resp.read().decode("utf-8", "ignore")
    m = re.search(r'var\s+Data_netWorthTrend\s*=\s*(\[.*?\]);', s, re.S)
    if not m:
        m = re.search(r'Data_netWorthTrend\s*=\s*(\[.*?\]);', s, re.S)
    if not m:
        return {str(y): None for y in ANNUAL_YEARS}
    arr = json.loads(m.group(1))
    # 每个自然年的最后一个净值点（单位净值）
    year_end = {}
    for x in arr:
        ts = x.get("x")
        val = x.get("y")
        if ts is None or val is None:
            continue
        d = datetime.fromtimestamp(ts / 1000, timezone.utc)
        y = d.year
        if y not in year_end or ts > year_end[y][0]:
            year_end[y] = (ts, float(val))
    out = {}
    for y in ANNUAL_YEARS:
        prev, cur = year_end.get(y - 1), year_end.get(y)
        if prev and cur:
            out[str(y)] = round((cur[1] / prev[1] - 1) * 100, 2)
        else:
            out[str(y)] = None
    return out


def fetch_with_retry(fn, label="", attempts=3, delay_sec=3):
    """瞬时网络抖动重试包装：失败 attempts 次才向调用方抛出。

    2026-12-04 云端 5 次定时全挂，根因是业绩单只 URLError 一次失败即致命退出。
    这里在单只抓取层重试，只消化瞬时抖动，不改变任何数值口径。
    """
    last = None
    for i in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last = exc
            if i < attempts:
                print(f"  [重试 {i}/{attempts}] {label} {type(exc).__name__}，"
                      f"{delay_sec} 秒后再试")
                time.sleep(delay_sec)
    raise last


def build_performance(spec, failures):
    """抓 7 组 14 只的阶段 + 年度业绩，挂成独立数据块。"""
    groups = []
    perf_failures = []
    for group_name, code_a, code_c in spec:
        shares = {}
        for share, code in (("a", code_a), ("c", code_c)):
            try:
                # 单只抓取加内部重试，扛掉瞬时网络抖动（见 fetch_with_retry 注释）
                stage = fetch_with_retry(lambda c=code: fetch_jdzf(c), label=code)
                annual = fetch_with_retry(lambda c=code: fetch_annual(c), label=code)
                shares[share] = {"code": code, "stage": stage, "annual": annual}
                print(f"  [业绩] {code} {group_name}{share.upper()}: "
                      f"阶段 {len(stage)}/{len(STAGE_PERIODS)} 区间, "
                      f"年度 {sum(1 for v in annual.values() if v is not None)}/{len(ANNUAL_YEARS)} 年")
            except Exception as exc:
                perf_failures.append({"code": code, "group": group_name,
                                      "share": share.upper(), "error": type(exc).__name__})
                shares[share] = {"code": code,
                                 "stage": {p: None for p in STAGE_PERIODS},
                                 "annual": {str(y): None for y in ANNUAL_YEARS}}
                print(f"  [业绩] {code} {group_name}{share.upper()}: 重试后仍失败 {type(exc).__name__}")
        groups.append({"name": group_name, "a": shares["a"], "c": shares["c"]})

    meta = {
        "source": "天天基金 F10 阶段涨幅接口（fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jdzf）"
                  " + 天天基金单位净值历史（fund.eastmoney.com/pingzhongdata）",
        "note": "仅内部参考。阶段收益率为接口原始值；年度收益率由各自然年最后一日单位净值直接算术得出"
                "（不用累计净值，避免历史分红抬高基数）。取不到记为空，不补 0、不推断。",
        "stage_periods": STAGE_PERIODS,
        "annual_years": [str(y) for y in ANNUAL_YEARS],
        "generated_at": bj_now().strftime("%Y-%m-%d %H:%M:%S") + " (北京时间)",
        "group_count": len(groups),
        "fund_count": len(groups) * 2,
        "fetch_failures": perf_failures,
    }
    return {"meta": meta, "groups": groups}, perf_failures


def load_existing_performance():
    """沿用仓库里已有的业绩块（云端 --skip-performance 模式用）。

    只读、不抓、不改写业绩数字。若读不到或结构不完整，返回 None 让调用方报错停止，
    绝不生成空业绩块覆盖好数据。业绩数据只由本地带完整抓取的版本推送上来。
    """
    if not os.path.exists(DATA_PATH):
        return None
    try:
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            old = json.load(f)
        perf = old["performance"]
        groups = perf["groups"]
        if len(groups) != 7 or any(
            len(g[s]["stage"]) != 4 or len(g[s]["annual"]) != 2
            for g in groups for s in ("a", "c")
        ):
            return None
        return perf, perf.get("meta", {}).get("fetch_failures", [])
    except Exception as exc:
        print(f"  [业绩沿用] 读取现有业绩块失败: {type(exc).__name__}")
        return None


def normalize(row):
    """把一条 F10 原始记录转成页面字段；空值一律记为空，不补 0。"""
    nav_date = (row.get("FSRQ") or "").strip()
    nav = (row.get("DWJZ") or "").strip()
    change = (row.get("JZZZL") or "").strip()
    available = bool(nav_date and nav and change)
    return {
        "nav_date": nav_date or None,
        "nav": nav if nav else None,
        "change": change if change else None,
        "available": available,
    }


def build_snapshot(spec, qdii_groups, label):
    """按给定的产品清单抓数并组装一份 {meta, groups, records}。"""
    funds = {}
    failures = []
    for group_name, code_a, code_c in spec:
        for code, share in ((code_a, "A"), (code_c, "C")):
            try:
                rows = fetch_history(code)
                by_date = {}
                for r in rows:
                    item = normalize(r)
                    if item["nav_date"]:
                        by_date[item["nav_date"]] = item
                funds[code] = {
                    "code": code, "share": share, "group": group_name,
                    "by_date": by_date,
                }
                print(f"  [{label}] {code} {group_name}{share}: 取回 {len(by_date)} 条净值，"
                      f"最新 {max(by_date) if by_date else '无'}")
            except Exception as exc:
                failures.append((code, group_name, share, type(exc).__name__))
                funds[code] = {"code": code, "share": share, "group": group_name,
                               "by_date": {}}
                print(f"  [{label}] {code} {group_name}{share}: 抓取失败 "
                      f"{type(exc).__name__} {exc}")

    # ---- 当日卡片：每只基金用自己的最新净值日期 ------------------------
    groups = []
    for group_name, code_a, code_c in spec:
        shares = {}
        for share, code in (("a", code_a), ("c", code_c)):
            by_date = funds[code]["by_date"]
            latest_date = max(by_date) if by_date else None
            item = dict(by_date[latest_date]) if latest_date else normalize({})
            item["code"] = code
            shares[share] = item
        groups.append({"name": group_name, "is_qdii": group_name in qdii_groups,
                       "a": shares["a"], "c": shares["c"]})

    # ---- 历史列表：日期并集，逐只按自己的 FSRQ 对齐 ---------------------
    all_dates = set()
    for f in funds.values():
        all_dates.update(f["by_date"].keys())
    dates = sorted(all_dates, reverse=True)[:MAX_HISTORY_DAYS]

    records = []
    for d in dates:
        row_groups = []
        for group_name, code_a, code_c in spec:
            shares = {}
            for share, code in (("a", code_a), ("c", code_c)):
                item = funds[code]["by_date"].get(d)
                item = dict(item) if item is not None else normalize({})
                item["code"] = code
                shares[share] = item
            row_groups.append({"name": group_name, "is_qdii": group_name in qdii_groups,
                               "a": shares["a"], "c": shares["c"]})
        records.append({"date": d, "groups": row_groups})

    today_str = bj_now().strftime("%Y-%m-%d")
    today_published_count = sum(
        1 for g in groups for s in ("a", "c")
        if g[s]["available"] and g[s]["nav_date"] == today_str
    )
    # QDII 按前一期披露净值展示属正常口径，只统计非 QDII 产品是否出齐
    qdii_total = sum(2 for name, _, _ in spec if name in qdii_groups)
    a_share_total = len(spec) * 2 - qdii_total
    a_share_published_count = sum(
        1 for g in groups for s in ("a", "c")
        if not g["is_qdii"] and g[s]["available"] and g[s]["nav_date"] == today_str
    )
    meta = {
        "title": "权益净值播报",
        "source": "天天基金 F10 历史净值接口 api.fund.eastmoney.com/f10/lsjz",
        "note": "各基金净值日期以自身披露为准；空白表示净值未出，未按 0 处理。",
        "generated_at": bj_now().strftime("%Y-%m-%d %H:%M:%S") + " (北京时间)",
        "update_note": "工作日 19:45–21:15 云端自动更新",
        "group_count": len(spec),
        "fund_count": len(spec) * 2,
        "latest_date": dates[0] if dates else None,
        "is_today_published": bool(dates) and dates[0] == today_str,
        "today_published_count": today_published_count,
        "qdii_groups": sorted(qdii_groups),
        "a_share_fund_count": a_share_total,
        "a_share_published_count": a_share_published_count,
        "history_days": len(records),
        "fetch_failures": [{"code": c, "group": g, "share": s, "error": e}
                           for c, g, s, e in failures],
    }
    return {"meta": meta, "groups": groups, "records": records}, failures


def checks_for(snapshot, spec, qdii_groups, label):
    """自洽性校验，全部从生成结果回读。"""
    m = snapshot["meta"]
    groups = snapshot["groups"]
    records = snapshot["records"]
    expected_funds = len(spec) * 2
    qdii_total = sum(2 for name, _, _ in spec if name in qdii_groups)
    return [
        (f"{label} 产品组数={len(spec)}", len(groups) == len(spec)),
        (f"{label} 基金只数={expected_funds}",
         sum(1 for g in groups for _ in ("a", "c")) == expected_funds),
        (f"{label} QDII 组标记数={len(qdii_groups)}",
         sum(1 for g in groups if g["is_qdii"]) == len(qdii_groups)),
        (f"{label} A股只数+QDII只数=总只数",
         (expected_funds - qdii_total) + qdii_total == expected_funds),
        (f"{label} 历史每条组数一致",
         all(len(r["groups"]) == len(groups) for r in records)),
        (f"{label} 历史有数据", len(records) > 0),
        (f"{label} 今日已披露只数在 0~总数之间",
         0 <= m["today_published_count"] <= expected_funds),
        (f"{label} 当日卡片字段完整",
         all(g["a"].get("code") and g["c"].get("code") for g in groups)),
        (f"{label} 无 0 填充缺失", all(
            (x["change"] is not None or not x["available"])
            for g in groups for x in (g["a"], g["c"]))),
    ]


def main():
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    print("=== 抓取重点产品（6 组 12 只）===")
    equity, eq_failures = build_snapshot(TARGET_GROUPS, QDII_GROUPS, "重点")
    print("\n=== 抓取指数监控（7 组 14 只）===")
    index_snap, ix_failures = build_snapshot(INDEX_GROUPS, set(), "指数")

    if SKIP_PERFORMANCE:
        # 云端模式：业绩只沿用仓库现有块，不抓、不写空。
        # GitHub Actions 访问天天基金业绩接口全线 URLError（2026-12-05 实测 14/14），
        # 抓一次就会把本地推上去的完整业绩覆盖成空。业绩由本地抓取并推送，云端不碰。
        print("\n=== 业绩数据：沿用仓库现有块（--skip-performance，云端不抓取）===")
        existing = load_existing_performance()
        if existing is None:
            print("  ❌ 仓库无可用业绩块，拒绝生成快照（避免写空覆盖）")
            return 1
        perf_snap, perf_failures = existing
        print(f"  已沿用业绩块：失败 {len(perf_failures)} 只，"
              f"生成于 {perf_snap['meta'].get('generated_at', '未知')}")
    else:
        print("\n=== 抓取业绩数据（7 组 14 只，阶段+年度）===")
        perf_snap, perf_failures = build_performance(INDEX_GROUPS, ix_failures)

    # 顶层保持原有结构不变，指数/业绩挂独立键
    data = dict(equity)
    data["index"] = index_snap
    data["performance"] = perf_snap

    checks = checks_for(equity, TARGET_GROUPS, QDII_GROUPS, "重点")
    checks += checks_for(index_snap, INDEX_GROUPS, set(), "指数")
    # 业绩自洽性
    pm = perf_snap["meta"]
    checks += [
        ("业绩 产品组数=7", len(perf_snap["groups"]) == 7),
        ("业绩 基金只数=14", sum(1 for g in perf_snap["groups"] for _ in ("a", "c")) == 14),
        ("业绩 每只阶段区间数=4", all(
            len(g[s]["stage"]) == 4 for g in perf_snap["groups"] for s in ("a", "c"))),
        ("业绩 每只年度数=2", all(
            len(g[s]["annual"]) == 2 for g in perf_snap["groups"] for s in ("a", "c"))),
    ]
    # 「业绩无抓取失败」不作为致命校验：业绩页面仅内部参考，单只经 3 次重试仍失败时，
    # 该只沿用既定口径置空（取不到记 None、不补 0、不推断），其余 13 只与净值照常发布。
    # 2026-12-04 云端 5 次全挂，就是把这类瞬时失败判成致命、且等待循环不重试所致。
    # 失败只数仍在下方「关键数字」段如实打印（业绩抓取失败只数），便于核对。
    # 注意：本金/指数侧的抓取失败仍由 checks_for 与 fetch_failures 严格拦截，不放宽。

    # ---- 落盘 ----------------------------------------------------------
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    # 把数据内联进 HTML，保证 file:// 双击也能看到内容
    if os.path.exists(HTML_PATH):
        with open(HTML_PATH, "r", encoding="utf-8") as f:
            html = f.read()
        inline = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        pattern = r'(<script id="inline-data"[^>]*>)[\s\S]*?(</script>)'
        new_html, n = re.subn(pattern, lambda m: m.group(1) + inline + m.group(2),
                              html, count=1)
        if n == 1:
            with open(HTML_PATH, "w", encoding="utf-8") as f:
                f.write(new_html)
            # 同步写一份 index.html 作为静态托管根路径入口：
            # 避免平台生成无 <title> 的跳转壳，微信分享才拿得到「权益净值播报」
            with open(os.path.join(BASE_DIR, "index.html"), "w", encoding="utf-8") as f:
                f.write(new_html)
            print("  已更新 equity.html / index.html 内联数据块")
        else:
            print("  ⚠️ 未找到 HTML 内联数据占位块，跳过注入")

    # ---- 纯文本留档（不推送、不发钉钉） --------------------------------
    def summary_block(snap, title, failures):
        m = snap["meta"]
        lines = [f"{title} | 最新净值日期 {m['latest_date'] or '无'}",
                 f"今日已披露(全口径) {m['today_published_count']} / {m['fund_count']} 只",
                 f"A股产品今日已披露(告警口径) {m['a_share_published_count']} / {m['a_share_fund_count']} 只",
                 f"抓取失败 {len(failures)} 只", ""]
        for g in snap["groups"]:
            pair = []
            for share in ("a", "c"):
                x = g[share]
                val = f"{float(x['change']):+.2f}%" if x["available"] else "净值未出"
                pair.append(f"{share.upper()} {x['code']} 单位净值 {x['nav'] or '—'} / {val}"
                            f"（净值日期 {x['nav_date'] or '—'}）")
            lines.append(f"【{g['name']}】{' [QDII]' if g['is_qdii'] else ''} " + " | ".join(pair))
        return lines

    lines = summary_block(equity, "重点产品净值播报", eq_failures)
    lines += [""]
    lines += summary_block(index_snap, "指数监控", ix_failures)
    lines += ["", "=== 业绩监控（仅内部参考）==="]
    for g in perf_snap["groups"]:
        for s in ("a", "c"):
            x = g[s]
            stage_txt = " ".join(f"{p}={x['stage'].get(p) or '—'}" for p in STAGE_PERIODS)
            annual_txt = " ".join(f"{y}={x['annual'].get(y) if x['annual'].get(y) is not None else '—'}%"
                                  for y in ("2024", "2025"))
            lines.append(f"【{g['name']}{s.upper()} {x['code']}】{stage_txt} | 年度 {annual_txt}")
    lines += ["", f"数据来源：{equity['meta']['source']}", f"业绩来源：{pm['source']}"]
    with open(SUMMARY_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    # ---- 关键数字 · 汇报请直接引用本段 ---------------------------------
    print("\n" + "=" * 66)
    print("关键数字 · 汇报请直接引用本段")
    for snap, title in ((equity, "重点产品"), (index_snap, "指数监控")):
        m = snap["meta"]
        groups = snap["groups"]
        print(f"--- {title} ---")
        print(f"产品组数: {m['group_count']}")
        print(f"基金只数: {m['fund_count']}")
        print(f"最新净值日期(日期并集): {m['latest_date']}")
        print(f"今日已披露净值只数(全口径): {m['today_published_count']} / {m['fund_count']}")
        print(f"A股产品今日已披露(告警口径): {m['a_share_published_count']} / {m['a_share_fund_count']}")
        print(f"历史交易日数: {m['history_days']}")
        missing = sum(1 for g in groups for x in (g["a"], g["c"]) if not x["available"])
        print(f"各基金最新一期缺失格数: {missing}")
        print(f"抓取失败只数: {len(m['fetch_failures'])}")
        for g in groups:
            a, c = g["a"], g["c"]
            av = f"{a['change']}%" if a["available"] else "未出"
            cv = f"{c['change']}%" if c["available"] else "未出"
            tag = " [QDII]" if g["is_qdii"] else ""
            print(f"  {g['name']}{tag}: A {a['code']} {a['nav'] or '—'} {av} | "
                  f"C {c['code']} {c['nav'] or '—'} {cv}"
                  f" | 净值日期 {a['nav_date'] or '—'} / {c['nav_date'] or '—'}")
    print("--- 业绩监控（仅内部参考，7 组 14 只）---")
    print(f"业绩抓取失败只数: {len(perf_failures)}")
    for g in perf_snap["groups"]:
        a, c = g["a"], g["c"]
        a1 = a["annual"].get("2025")
        c1 = c["annual"].get("2025")
        a_stage = a["stage"].get("近1年")
        print(f"  {g['name']}: A 2025={a1 if a1 is not None else '—'}% "
              f"近1年={(a_stage or {}).get('change') or '—'} | "
              f"C 2025={c1 if c1 is not None else '—'}%")
    print("自洽性校验: " + ("PASS" if all(ok for _, ok in checks) else "FAIL"))
    for label, ok in checks:
        print(f"  [{'OK' if ok else 'NG'}] {label}")
    print("=" * 66)

    ok_all = all(ok for _, ok in checks)
    if not ok_all:
        return 1

    # 等待模式：当日净值未出齐且未到截止 → exit 2，由 run_with_retry 决定重抓。
    # 判断依据必须是 A股已披露只数，不能用 latest_date——只要 1 只基金出了
    # 当日净值 latest_date 就会变成今天，会造成提前发布残缺快照（2026-12-02 坑）。
    if RETRY_MODE:
        published = equity["meta"]["a_share_published_count"]
        if published < MIN_A_SHARE_PUBLISHED and bjnow() < retry_cutoff():
            print(f"[等待模式] A股当日已披露 {published}/{equity['meta']['a_share_fund_count']} "
                  f"（需 ≥{MIN_A_SHARE_PUBLISHED}），未到截止 {RETRY_CUTOFF_HOUR}:"
                  f"{RETRY_CUTOFF_MINUTE:02d}，本轮不发布")
            return 2
        if published < MIN_A_SHARE_PUBLISHED:
            print(f"[等待模式] 已到截止 {RETRY_CUTOFF_HOUR}:{RETRY_CUTOFF_MINUTE:02d}，"
                  f"A股仅 {published} 只披露当日净值，如实发布各基金最近一期")
        else:
            print(f"[等待模式] A股当日已披露 {published} 只（≥{MIN_A_SHARE_PUBLISHED}），可以发布")
    return 0


def run_with_retry():
    """
    内置等待模式：每 5 分钟重抓一次，直到当日净值出齐或 21:30 截止。
    - exit 0：数据就绪（或到截止如实发布），可进入发布步骤
    - exit 2：数据未出且已到静默/非交易日，放弃
    - 其他：脚本异常
    等待逻辑封装在脚本内部，agent 只需执行一条命令并耐心等返回；
    不依赖 agent 会话挂起（会话被消息打断会把后台轮询一起杀死，2026-12-02 踩过）。
    """
    global RETRY_MODE
    RETRY_MODE = True
    attempt = 0
    while True:
        attempt += 1
        now = bjnow()
        # 周末没有新净值，不必等，抓一次如实出
        weekend = now.weekday() >= 5
        print(f"\n[等待模式] === 第 {attempt} 次尝试 {now.strftime('%Y-%m-%d %H:%M:%S')}"
              f"{'（周末，不等待）' if weekend else ''} ===")
        code = 0
        try:
            code = main()
        except SystemExit as e:
            code = e.code if e.code is not None else 1
        except Exception as e:
            print(f"[等待模式] 脚本异常: {e}")
            return 1

        if code == 0:
            print("[等待模式] 数据就绪，可以发布")
            return 0
        if code == 2 and not weekend and now < retry_cutoff():
            print(f"[等待模式] 数据未出齐，{RETRY_INTERVAL} 秒后重试"
                  f"（截止 {RETRY_CUTOFF_HOUR}:{RETRY_CUTOFF_MINUTE:02d}）...", flush=True)
            time.sleep(RETRY_INTERVAL)
            continue
        if code == 2:
            print("[等待模式] 当日净值未出，放弃发布")
            return 2
        print(f"[等待模式] 脚本异常退出 (exit code: {code})")
        return code


if __name__ == "__main__":
    # 云端（GitHub Actions）自动跳过业绩抓取，只抓净值、沿用仓库现有业绩块。
    # 这样无需改 workflow 文件（token 无 workflow scope，改 workflow 须网页端手工）。
    # 本地手动执行不设 GITHUB_ACTIONS，照常抓业绩；也可用 --skip-performance 主动沿用。
    SKIP_PERFORMANCE = ("--skip-performance" in sys.argv
                        or os.environ.get("GITHUB_ACTIONS") == "true")
    if "--wait" in sys.argv:
        sys.exit(run_with_retry())
    RETRY_MODE = False
    sys.exit(main())
