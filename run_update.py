#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
权益净值播报 · 每日更新入口（本地一条命令完成全流程）

用法：
  GITHUB_TOKEN='ghp_xxx' python3 run_update.py

流程：
  1. 交易日判断（北京时间周末直接跳过；节假日由「当日净值是否披露」自然识别）
  2. 调用 scripts/equity_daily.py --wait 抓数（每 5 分钟重抓、21:30 截止）
  3. 自洽性校验（脚本内置，FAIL 即中止）
  4. 写 equity-data.json / equity.html / index.html（含 output 留档）
  5. 通过 GitHub Contents API 提交推送到 uvinnn/swsmu-equity-daily main 分支
     （沙箱代理下 git 协议 502，API 通道实测可用；与本仓库 scripts/push_pages.py 同法，
      但 token 改从 GITHUB_TOKEN 环境变量读取）

输出约定：
  - 成功：打印「✅ 权益净值已更新」段（净值日期 / 更新时间 / A股披露只数 / 抓取失败数）
  - 周末：打印「周末，跳过更新」
  - 净值未出齐：打印「当日净值未出齐」
  - 数据无变化：打印「数据无变化」
  - 失败：exit 非 0，打印原始错误

规则：净值一律用天天基金接口原始值，禁止反推估算；不打印 token。
"""

import base64
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = "/repos/uvinnn/swsmu-equity-daily"
API = "https://api.github.com"
# 与 workflow 提交清单一致；run_update.py 一并入库，沙箱重置后可从仓库找回
FILES = [
    "equity-data.json",
    "equity.html",
    "index.html",
    "output/equity_daily_summary.txt",
    "run_update.py",
]
CTX = ssl._create_unverified_context()


def bjnow():
    return datetime.now(timezone(timedelta(hours=8)))


def is_trading_day(now):
    """粗口径交易日判断：周一至周五视为交易日。
    法定节假日不做硬判断——节假日当天净值根本不会披露，
    由 --wait 等待逻辑走到截止后「当日净值未出齐」如实报告。"""
    return now.weekday() < 5


def run_fetch():
    """调用 equity_daily.py --wait，透传输出，返回退出码。"""
    script = os.path.join(BASE_DIR, "scripts", "equity_daily.py")
    cmd = [sys.executable, script, "--wait"]
    proc = subprocess.run(cmd)
    return proc.returncode


def api_request(path, method="GET", payload=None, token="", attempts=5):
    """GitHub API 请求，带瞬时故障重试。

    沙箱走 TLS 中间代理，实测会偶发 EOF/502（curl 与 urllib 均遇到过），
    重试即可恢复；每次重建 Request，避免复用已断开的连接。
    404 等确定性 HTTP 错误直接抛给调用方。
    """
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "User-Agent": "equity-nav-update",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    }
    data = json.dumps(payload).encode() if payload is not None else None
    last = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(API + path, data=data,
                                         headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=60, context=CTX) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (502, 503, 504) and attempt < attempts:
                last = e
                print(f"  [推送重试 {attempt}/{attempts}] HTTP {e.code}，稍后重试")
                time.sleep(2 * attempt)
                continue
            raise
        except Exception as exc:  # TLS/网络抖动
            last = exc
            if attempt < attempts:
                print(f"  [推送重试 {attempt}/{attempts}] {type(exc).__name__}，稍后重试")
                time.sleep(2 * attempt)
    raise last


def git_blob_sha(raw):
    """按 git 对象格式计算 blob SHA-1，用于与远端文件的 blob sha 直接比对，
    避免下载大文件内容（实测大文件 GET 容易被沙箱 TLS 代理断连）。"""
    import hashlib
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


def remote_blobs(token):
    """取 main 分支全量 tree（仅元数据，响应很小），返回 {path: blob_sha}。"""
    tree = api_request(REPO + "/git/trees/main?recursive=1", token=token, attempts=6)
    return {x["path"]: x["sha"] for x in tree.get("tree", []) if x.get("type") == "blob"}


def push_files(token, meta):
    """把快照文件经 Contents API 逐个提交到 main 分支。
    返回 (更新文件数, 总文件数)。内容未变的文件跳过（blob sha 比对）。"""
    remote = remote_blobs(token)
    changed = 0
    for rel in FILES:
        path = os.path.join(BASE_DIR, rel)
        with open(path, "rb") as f:
            raw = f.read()
        sha = remote.get(rel)
        if sha and sha == git_blob_sha(raw):
            print("  跳过(无变化):", rel)
            continue
        url = REPO + "/contents/" + urllib.parse.quote(rel, safe="/")
        body = {
            "message": "chore: 权益净值快照 " + meta["generated_at"],
            "content": base64.b64encode(raw).decode(),
            "branch": "main",
        }
        if sha:
            body["sha"] = sha
        r = api_request(url, "PUT", body, token, attempts=8)
        changed += 1
        print("  已提交:", rel, "| commit", r["commit"]["sha"][:10])
    return changed, len(FILES)


def print_success(meta):
    print()
    print("=" * 66)
    print("✅ 权益净值已更新")
    print(f"净值日期: {meta.get('latest_date')}")
    print(f"更新时间: {meta.get('generated_at')}")
    print(f"A股披露只数: {meta.get('a_share_published_count')} / {meta.get('a_share_fund_count')}")
    print(f"抓取失败数: {len(meta.get('fetch_failures', []))}")
    print("=" * 66)


def main():
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("❌ 未设置 GITHUB_TOKEN 环境变量")
        return 1

    now = bjnow()
    if not is_trading_day(now):
        print(f"{now.strftime('%Y-%m-%d')}（周{'六' if now.weekday() == 5 else '日'}）周末，跳过更新")
        return 0

    print(f"[入口] 北京时间 {now.strftime('%Y-%m-%d %H:%M:%S')}，开始每日更新流程")
    code = run_fetch()
    if code == 2:
        print("当日净值未出齐（等待至截止仍未披露，可能为非交易日或披露延迟），本次不推送")
        return 2
    if code != 0:
        print(f"❌ 净值抓取/校验失败，equity_daily.py --wait 退出码 {code}")
        return code

    # ---- 发布前护栏 ----------------------------------------------------
    data_path = os.path.join(BASE_DIR, "equity-data.json")
    with open(data_path, encoding="utf-8") as f:
        data = json.load(f)
    meta = data["meta"]
    today = now.strftime("%Y-%m-%d")
    if not (meta.get("generated_at") or "").startswith(today):
        print(f"❌ generated_at 非今日: {meta.get('generated_at')}，拒绝推送")
        return 1
    if len(data.get("groups", [])) != meta.get("group_count"):
        print("❌ 清单数量异常，拒绝推送")
        return 1
    if meta.get("fetch_failures"):
        print("❌ 存在抓取失败，拒绝推送（保留上一版数据）")
        for x in meta["fetch_failures"]:
            print("   ", x)
        return 1

    # ---- 推送 ----------------------------------------------------------
    print("\n[推送] 经 GitHub Contents API 提交到 uvinnn/swsmu-equity-daily main 分支")
    try:
        changed, total = push_files(token, meta)
    except Exception as exc:
        print(f"❌ 推送失败: {type(exc).__name__}: {exc}")
        print("（可能是 GitHub 网络抖动，稍后可手动重跑）")
        return 1

    if changed == 0:
        print("数据无变化，未产生新提交")
        return 0

    print_success(meta)
    return 0


if __name__ == "__main__":
    sys.exit(main())
