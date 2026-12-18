#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键 Beta 转正式版发布脚本（供用户手动实测通过后直接升格 Latest 正式版）。

用法：
    python scripts/promote_beta.py           # 去掉 VERSION 的 -beta.N，更新 README 下载直链、跑测试、提交并推送正式标签
    python scripts/promote_beta.py --dry-run # 仅预览将执行的变更，不修改文件也不推送
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = REPO_ROOT / "VERSION"
README_FILE = REPO_ROOT / "README.md"


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=str(REPO_ROOT), check=check)


def main() -> None:
    parser = argparse.ArgumentParser(description="将当前 Beta 预发布版一键升格为 GitHub Latest 正式版")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cur_ver = VERSION_FILE.read_text(encoding="utf-8").strip()
    m = re.match(r"^(\d+\.\d+\.\d+)-beta\.\d+$", cur_ver)
    if not m:
        raise SystemExit(f"当前 VERSION ({cur_ver}) 不是 -beta.N 预发布版本，无需转正。")

    stable_ver = m.group(1)
    old_tag = f"v{cur_ver}"
    new_tag = f"v{stable_ver}"
    print(f"计划升格: {old_tag} -> {new_tag} (Latest 正式版)")

    readme_text = README_FILE.read_text(encoding="utf-8")
    new_readme = readme_text.replace(
        f"/releases/download/{old_tag}/QQChatExporter-win-x64.zip",
        "/releases/latest/download/QQChatExporter-win-x64.zip",
    ).replace(
        f"/releases/download/{old_tag}/SHA256SUMS.txt",
        "/releases/latest/download/SHA256SUMS.txt",
    ).replace(old_tag, new_tag).replace("（Beta 预发布版）", "（正式版）")

    if args.dry_run:
        print("[dry-run] VERSION ->", stable_ver)
        print("[dry-run] README 替换完成，未写盘也未推送。")
        return

    VERSION_FILE.write_text(stable_ver + "\n", encoding="utf-8")
    README_FILE.write_text(new_readme, encoding="utf-8")

    # 1. 运行单元测试
    run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"])

    # 2. 提交主分支并推送
    run(["git", "add", "VERSION", "README.md"])
    run(["git", "commit", "-m", f"release: promote {new_tag} from {old_tag}"])
    run(["git", "push", "origin", "HEAD"])

    # 3. 打正式标签并推送，触发 GitHub Actions 发布 Latest 正式版
    run(["git", "tag", "-a", new_tag, "-m", f"Release {new_tag}"])
    run(["git", "push", "origin", new_tag])
    print(f"\n已完成 {new_tag} 推送，GitHub Actions 将自动打包并发布为 Latest 正式版。")


if __name__ == "__main__":
    main()
