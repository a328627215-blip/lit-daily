#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""辅助脚本共用的路径解析。

三个辅助脚本（pdf_oa_download / export_xlsx / keyword_search）都可能被放在
任何工作目录下执行，因此不假设项目结构，只认三件事：

  1. 显式参数（--out / --site / --data）
  2. 配置文件里的 output_dir
  3. 环境变量 LIT_OUTPUT_DIR

配置文件里的相对 output_dir **不按当前工作目录解析**，而是按配置文件所在目录解析
（相对 cwd 在定时任务里一定指到别处去；按配置文件目录则永远指向它旁边那个 digests/）。
若既没有配置文件上下文又给了相对路径，直接报错。
"""

import json
import os
import sys
from pathlib import Path

DEFAULT_OUTPUT_DIR = "daily-literature-digests"

# 最近一次 load_config 的配置文件所在目录，用于解析相对 output_dir
_CONFIG_BASE = None


def load_config(path):
    """读配置文件；path 为空时返回空 dict（各脚本仍可只靠命令行参数工作）。"""
    global _CONFIG_BASE
    if not path:
        return {}
    p = Path(path).expanduser()
    if not p.exists():
        raise SystemExit("找不到配置文件：%s" % p)
    _CONFIG_BASE = p.resolve().parent
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def resolve_output_dir(cfg, override=None):
    """确定输出目录（digests 根目录）。

    绝对路径直接用；相对路径按配置文件所在目录解析（不按 cwd），并打印一行提示，
    这样仓库根的 `config.github.json` 写 "output_dir": "digests" 在任何 cwd 下都指向
    `digests/`，不会飞到别处去。
    """
    raw = override or os.environ.get("LIT_OUTPUT_DIR") or cfg.get("output_dir") or DEFAULT_OUTPUT_DIR
    p = Path(raw).expanduser()
    if not p.is_absolute():
        if _CONFIG_BASE is None:
            raise SystemExit(
                "output_dir 是相对路径（%s），但当前没有配置文件上下文可以锚定它。"
                "请传 --config，或把 output_dir 写成绝对路径。" % raw
            )
        p = _CONFIG_BASE / p
        print("提示：output_dir=%s 按配置文件目录解析为 %s" % (raw, p), file=sys.stderr)
    return p.resolve()


def newest_fetch_json(out_dir):
    """output_dir/data 下最新的抓取 JSON；没有则返回 None。"""
    files = sorted((Path(out_dir) / "data").glob("*.json"))
    return files[-1] if files else None


def load_records(site=None, data=None, out_dir=None):
    """返回 (records, run_day)。

    records 为统一后的列表，每条至少含 doi / title / journal / published_date。
    site 优先（站点数据带中文摘要与创新点），否则读抓取 JSON（只有元数据与英文摘要）。
    """
    if site:
        p = Path(site).expanduser()
        if not p.exists():
            raise SystemExit("找不到站点数据：%s" % p)
        with open(p, encoding="utf-8") as f:
            return json.load(f), ""

    path = Path(data).expanduser() if data else (newest_fetch_json(out_dir) if out_dir else None)
    if not path or not Path(path).exists():
        raise SystemExit(
            "没有可读的数据源：请用 --site 指定站点 data.json，"
            "或用 --data 指定抓取 JSON（daily-literature-digests/data/YYYY-MM-DDTHHMMSSZ.json）。"
        )
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    papers = payload.get("papers") or payload.get("articles") or []
    stamp = str(payload.get("run_stamp") or payload.get("created_utc") or "")
    run_day = stamp[:10] if len(stamp) >= 10 else ""
    for r in papers:
        r.setdefault("article_id", r.get("doi") or "")
        if not r.get("added_at") and run_day:
            r["added_at"] = run_day
    return papers, run_day


def store_path(path, base):
    """尽量写相对 base 的路径，便于整目录搬移；不在 base 下则写绝对路径。"""
    p = Path(path).resolve()
    try:
        return str(p.relative_to(Path(base).resolve())).replace("\\", "/")
    except ValueError:
        return str(p).replace("\\", "/")
