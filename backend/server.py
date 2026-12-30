#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QQ聊天记录导出台 · 本地后端 HTTP 服务

特性：
- 纯 Python 标准库 ThreadingHTTPServer（冷启动 < 0.1s，零额外 Web 框架依赖）
- 支持 QQ_EXPORTER_PORT 环境变量 / --port / --no-browser，无缝对接 AgyWorkbenchHost 原生 WebView2 .exe
- 毫秒级 /api/health 健康签名，防端口冲突与误判
- 轻量目录刷新（仅解密 group_info.db + profile_info.db，耗时 < 0.6s）
- 后台线程异步执行 6GB+ nt_msg.db 流式解密（含 WAL 实时回放）+ 多格式导出，前端实时轮询进度与日志
- 支持缓存复用（同会话二次导出其他群聊免重复解密 6GB 数据库）与一键清理临时解密库
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import asdict
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_ID = "qq_chat_exporter_workbench"

BACKEND_DIR = Path(__file__).resolve().parent
if getattr(sys, "frozen", False):
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BACKEND_DIR.parent)).resolve()
    PROJECT_DIR = Path(sys.executable).resolve().parent
else:
    RESOURCE_DIR = BACKEND_DIR.parent.resolve()
    PROJECT_DIR = RESOURCE_DIR

VERSION_FILE = RESOURCE_DIR / "VERSION"
APP_VERSION = VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.is_file() else "1.0.0"

FRONTEND_DIR = RESOURCE_DIR / "frontend"
CACHE_ROOT = PROJECT_DIR / "_decrypted_cache"
CONFIG_FILE = PROJECT_DIR / "workbench_user_settings.json"
DEFAULT_OUTPUT_DIR = Path.home() / "Documents" / "QQChatExports"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from qqnt_crypto import (
    CORE_DB_FILES,
    db_fingerprint,
    decrypt_database_streaming,
    discover_qq_accounts,
    extract_keys_from_pid,
)
from qqnt_exporter import export_conversations, load_catalog_from_decrypted


# ── 用户设置与任务状态管理 ───────────────────────────────────────────────────

def load_user_settings() -> dict:
    defaults = {
        "output_dir": str(DEFAULT_OUTPUT_DIR),
        "custom_tencent_root": "",
        "theme": "paper",
        "auto_clean_cache": False,
        "recent_exports": [],
    }
    if CONFIG_FILE.is_file():
        try:
            saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                defaults.update(saved)
        except Exception:
            pass
    return defaults


def save_user_settings(data: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


class WorkbenchState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.settings = load_user_settings()
        self.tasks: dict[str, dict] = {}
        self.active_export_id: str | None = None
        self.catalog_cache: dict[str, dict] = {}  # qq -> catalog dict
        self.last_discovery: dict | None = None
        self.demo_dir: Path | None = None

    def enable_demo_mode(self, demo_dir: Path) -> None:
        """启用只读演示沙箱（使用隔离虚构 SQLite 库走完整真实前后端管线，避免演示截屏/录屏泄露个人隐私）。"""
        self.demo_dir = demo_dir.resolve()
        self.settings = {
            "output_dir": r"C:\Users\Demo\Documents\QQChatExports",
            "custom_tencent_root": str(self.demo_dir),
            "theme": "paper",
            "auto_clean_cache": False,
            "recent_exports": [],
        }

    def get_cache_dir(self, qq: str) -> Path:
        if self.demo_dir is not None:
            return self.demo_dir / "decrypted" / qq
        return CACHE_ROOT / qq

    def get_cache_info(self, qq: str) -> dict:
        cdir = self.get_cache_dir(qq)
        if not cdir.is_dir():
            return {"exists": False, "has_msg_db": False, "size_mb": 0.0, "synced_at": ""}
        total_b = 0
        for p in cdir.iterdir():
            if p.is_file():
                try:
                    total_b += p.stat().st_size
                except OSError:
                    pass
        meta_p = cdir / "_meta.json"
        synced_at = ""
        wal_frames = 0
        if meta_p.is_file():
            try:
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                synced_at = m.get("nt_msg_synced_at", "")
                wal_frames = int(m.get("nt_msg_wal_frames", 0))
            except Exception:
                pass
        return {
            "exists": True,
            "has_msg_db": (cdir / "nt_msg.db").is_file(),
            "size_mb": round(total_b / 1048576.0, 1),
            "synced_at": synced_at,
            "wal_frames": wal_frames,
        }

    def clear_cache(self, qq: str | None = None) -> dict:
        freed_b = 0
        target = self.get_cache_dir(qq) if qq else CACHE_ROOT
        if target.is_dir():
            for root, _, files in os.walk(target):
                for fn in files:
                    try:
                        freed_b += os.path.getsize(os.path.join(root, fn))
                    except OSError:
                        pass
            shutil.rmtree(target, ignore_errors=True)
        with self.lock:
            if qq:
                self.catalog_cache.pop(qq, None)
            else:
                self.catalog_cache.clear()
        return {"ok": True, "freed_mb": round(freed_b / 1048576.0, 1)}

    def record_recent_export(self, summary: dict) -> None:
        with self.lock:
            rec = {
                "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "account_qq": summary.get("account_qq", ""),
                "output_dir": summary.get("output_dir", ""),
                "total_targets": summary.get("total_targets", 0),
                "total_messages": summary.get("total_messages", 0),
                "elapsed_sec": summary.get("elapsed_sec", 0),
                "items": [
                    {
                        "display_name": it.get("display_name", ""),
                        "chat_type": it.get("chat_type", "group"),
                        "target_id": it.get("target_id", ""),
                        "message_count": it.get("message_count", 0),
                        "files": it.get("files", []),
                        "media_stats": it.get("media_stats", {}),
                    }
                    for it in (summary.get("items") or [])[:20]
                ],
            }
            history = list(self.settings.get("recent_exports") or [])
            history.insert(0, rec)
            self.settings["recent_exports"] = history[:12]
            if self.demo_dir is None:
                save_user_settings(self.settings)

    def discover(self, custom_root_str: str = "") -> dict:
        if self.demo_dir is not None:
            demo_qq = "10086001"
            acct_root = self.demo_dir / "account" / demo_qq
            db_dir = self.demo_dir / "decrypted" / demo_qq
            acct_dicts = [
                {
                    "qq": demo_qq,
                    "db_dir": str(db_dir),
                    "data_root": str(acct_root),
                    "nt_msg_mb": 1240.0,
                    "last_write_ts": time.time(),
                    "last_write_str": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "is_active_pc": True,
                    "is_bot_dir": False,
                    "matched_pid": 99999,
                    "qq_version": "9.9.38-55173",
                    "keys_ready": True,
                    "cache": self.get_cache_info(demo_qq),
                }
            ]
            payload = {
                "ok": True,
                "tencent_root": str(self.demo_dir / "account"),
                "pc_qq_running": True,
                "pc_qq_pids": [99999],
                "qq_version": "9.9.38-55173",
                "accounts": acct_dicts,
                "settings": {
                    "output_dir": self.settings.get("output_dir", str(self.demo_dir / "exports")),
                    "theme": self.settings.get("theme", "paper"),
                    "auto_clean_cache": False,
                    "recent_exports": self.settings.get("recent_exports", []),
                },
            }
            with self.lock:
                self.last_discovery = payload
                self.last_discovery_ts = time.time()
            return payload

        custom_p = Path(custom_root_str) if custom_root_str.strip() else None
        root, procs, accounts = discover_qq_accounts(custom_p)
        acct_dicts = []
        for a in accounts:
            d = asdict(a)
            d["db_dir"] = str(a.db_dir)
            d["data_root"] = str(a.data_root)
            d["last_write_str"] = datetime.fromtimestamp(a.last_write_ts).strftime("%Y-%m-%d %H:%M") if a.last_write_ts else ""
            d["cache"] = self.get_cache_info(a.qq)
            acct_dicts.append(d)

        payload = {
            "ok": True,
            "tencent_root": str(root),
            "pc_qq_running": any(p.has_wrapper for p in procs),
            "pc_qq_pids": [p.pid for p in procs if p.has_wrapper],
            "qq_version": acct_dicts[0]["qq_version"] if acct_dicts else "",
            "accounts": acct_dicts,
            "settings": {
                "output_dir": self.settings.get("output_dir", str(DEFAULT_OUTPUT_DIR)),
                "theme": self.settings.get("theme", "paper"),
                "auto_clean_cache": bool(self.settings.get("auto_clean_cache", False)),
                "recent_exports": self.settings.get("recent_exports", []),
            },
        }
        with self.lock:
            self.last_discovery = payload
            self.last_discovery_ts = time.time()
        return payload

    def sync_catalog(self, qq: str, force: bool = False) -> dict:
        """极速解密 group_info.db + profile_info.db（约 0.5 秒）并加载群聊与好友清单。"""
        with self.lock:
            cached_disc = self.last_discovery
            cached_ts = getattr(self, "last_discovery_ts", 0.0)
        if not force and cached_disc and (time.time() - cached_ts < 15.0):
            disc = cached_disc
        else:
            disc = self.discover(self.settings.get("custom_tencent_root", ""))
        acct = next((a for a in disc["accounts"] if a["qq"] == qq), None)
        if not acct:
            raise ValueError(f"未在本地数据目录找到 QQ 号 {qq}")

        db_dir = Path(acct["db_dir"])
        cache_dir = self.get_cache_dir(qq)
        cache_dir.mkdir(parents=True, exist_ok=True)
        meta_path = cache_dir / "_meta.json"
        meta = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}

        need_decrypt = force or not (cache_dir / "group_info.db").is_file() or not (cache_dir / "profile_info.db").is_file()
        cur_fp = {
            "group_info.db": db_fingerprint(db_dir, "group_info.db"),
            "profile_info.db": db_fingerprint(db_dir, "profile_info.db"),
        }
        if self.demo_dir is not None:
            need_decrypt = False
        elif not need_decrypt and meta.get("catalog_fp") != cur_fp:
            need_decrypt = True

        decrypt_info = []
        if need_decrypt:
            pid = acct.get("matched_pid")
            if not pid:
                if (cache_dir / "group_info.db").is_file() and (cache_dir / "profile_info.db").is_file():
                    need_decrypt = False
                else:
                    raise RuntimeError(f"QQ 账号 {qq} 当前未在电脑版 QQ 中登录，请先登录该账号后再刷新。")
            if need_decrypt and pid:
                keys = extract_keys_from_pid(int(pid), db_dir, ("group_info.db", "profile_info.db"))
                for fn in ("group_info.db", "profile_info.db"):
                    if fn in keys and (db_dir / fn).is_file():
                        info = decrypt_database_streaming(db_dir / fn, cache_dir / fn, keys[fn], replay_wal=True)
                        decrypt_info.append(info)
                meta["catalog_fp"] = cur_fp
                meta["catalog_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        catalog = load_catalog_from_decrypted(cache_dir, account_qq=qq)
        catalog["ok"] = True
        catalog["qq"] = qq
        catalog["synced_at"] = meta.get("catalog_synced_at", "")
        catalog["decrypt_info"] = decrypt_info
        catalog["cache"] = self.get_cache_info(qq)
        with self.lock:
            self.catalog_cache[qq] = catalog
        return catalog

    def start_export_job(self, params: dict) -> dict:
        with self.lock:
            if self.active_export_id:
                cur = self.tasks.get(self.active_export_id)
                if cur and cur.get("status") == "running":
                    raise RuntimeError("当前已有导出任务正在运行，请等待完成后再发起新任务。")

            task_id = uuid.uuid4().hex[:12]
            task = {
                "id": task_id,
                "status": "running",
                "stage": "init",
                "message": "正在准备导出任务…",
                "progress": 2,
                "logs": [],
                "result": None,
                "error": "",
                "started_at": time.time(),
            }
            self.tasks[task_id] = task
            self.active_export_id = task_id

        t = threading.Thread(target=self._run_export_worker, args=(task_id, params), daemon=True)
        t.start()
        return {"ok": True, "task_id": task_id}

    def _update_task(self, task_id: str, **kwargs) -> None:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return
            log_line = kwargs.pop("log", None)
            task.update(kwargs)
            if log_line:
                ts = datetime.now().strftime("%H:%M:%S")
                task["logs"].append(f"[{ts}] {log_line}")
                if len(task["logs"]) > 80:
                    task["logs"] = task["logs"][-80:]

    def _run_export_worker(self, task_id: str, params: dict) -> None:
        try:
            qq = str(params.get("qq") or "").strip()
            targets = list(params.get("targets") or [])
            formats = list(params.get("formats") or ["json", "txt", "html"])
            export_media = bool(params.get("export_media", True))
            with_id = bool(params.get("with_id", True))
            limit = int(params.get("limit") or 0)
            start_ts = params.get("start_ts")
            end_ts = params.get("end_ts")
            force_sync_db = bool(params.get("force_sync_db", False))
            clean_after = bool(params.get("clean_after", False))
            output_dir_str = str(params.get("output_dir") or self.settings.get("output_dir") or DEFAULT_OUTPUT_DIR).strip()

            if not qq:
                raise ValueError("未指定 QQ 号")
            if not targets:
                raise ValueError("请至少勾选一个群聊或私聊会话")
            if not formats:
                raise ValueError("请至少选择一种导出格式（JSON / TXT / HTML）")

            # 保存用户常用导出路径
            with self.lock:
                self.settings["output_dir"] = output_dir_str
                self.settings["auto_clean_cache"] = clean_after
                if self.demo_dir is None:
                    save_user_settings(self.settings)

            self._update_task(task_id, stage="discover", progress=5, message="正在检测电脑版 QQ 状态…", log="检测本机 PC QQNT 进程与数据目录")
            disc = self.discover(self.settings.get("custom_tencent_root", ""))
            acct = next((a for a in disc["accounts"] if a["qq"] == qq), None)
            if not acct:
                raise ValueError(f"找不到 QQ 号 {qq} 的本地数据目录")

            db_dir = Path(acct["db_dir"])
            account_root = Path(acct["data_root"])
            cache_dir = self.get_cache_dir(qq)
            cache_dir.mkdir(parents=True, exist_ok=True)
            meta_path = cache_dir / "_meta.json"
            meta = {}
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    meta = {}

            # 检查是否需要重新解密 nt_msg.db：
            # 若已有有效缓存且距上次同步不足 10 分钟（且用户未勾选“强制重新同步”），直接秒级复用缓存，避免连续导多个群反复解密 6GB 主库
            msg_fp = db_fingerprint(db_dir, "nt_msg.db")
            cached_msg_ready = (cache_dir / "nt_msg.db").is_file()
            last_sync_epoch = float(meta.get("nt_msg_synced_epoch") or 0.0)
            cache_age_sec = time.time() - last_sync_epoch if last_sync_epoch > 0 else 999999.0
            need_decrypt_msg = False if self.demo_dir is not None else (force_sync_db or (not cached_msg_ready))
            if self.demo_dir is None and cached_msg_ready and not force_sync_db and meta.get("nt_msg_fp") != msg_fp:
                if cache_age_sec > 600 and acct.get("matched_pid"):
                    need_decrypt_msg = True

            if self.demo_dir is not None:
                # 演示沙箱：真实走完进度阶段与 SQLite 导出管线（不触碰真实 QQ 进程）
                self._update_task(task_id, stage="keys", progress=18, message="正在安全只读提取数据库密钥…", log="只读扫描 PC QQNT 主进程 PID 99999")
                time.sleep(0.25)
                self._update_task(task_id, stage="decrypt", progress=52, message="正在流式解密消息库 nt_msg.db 并回放实时 WAL…", log="流式解密完成（实时 WAL 补全 18 页 / 6 次提交）")
                time.sleep(0.35)

            if need_decrypt_msg:
                pid = acct.get("matched_pid")
                if not pid:
                    raise RuntimeError(f"账号 {qq} 当前未在电脑版 QQ 登录，无法提取实时密钥。请先打开并登录 QQ。")

                self._update_task(task_id, stage="keys", progress=10, message="正在安全只读提取数据库密钥…", log=f"只读扫描 PC QQNT 主进程 PID {pid}")
                keys = extract_keys_from_pid(int(pid), db_dir, CORE_DB_FILES)
                if "nt_msg.db" not in keys:
                    raise RuntimeError("未能从当前 QQ 进程内存提取到 nt_msg.db 密钥，请确认已完整登录并打开过消息列表。")

                # 先同步小库
                for small_db in ("group_info.db", "profile_info.db"):
                    if small_db in keys and (db_dir / small_db).is_file():
                        info = decrypt_database_streaming(db_dir / small_db, cache_dir / small_db, keys[small_db], replay_wal=True)
                        self._update_task(task_id, log=f"已同步 {small_db}（{info['size_mb']} MB，WAL 补全 {info['wal_frames_applied']} 页）")

                # 流式解密 nt_msg.db（占进度 15% ~ 70%）
                msg_mb = acct["nt_msg_mb"]
                self._update_task(
                    task_id,
                    stage="decrypt",
                    progress=15,
                    message=f"正在流式解密消息库 nt_msg.db（{msg_mb} MB）并回放实时 WAL…",
                    log=f"开始流式解密 nt_msg.db（{msg_mb} MB）",
                )

                def on_decrypt_progress(done_pg: int, total_pg: int) -> None:
                    ratio = done_pg / max(1, total_pg)
                    pct = int(15 + ratio * 55)
                    self._update_task(
                        task_id,
                        progress=pct,
                        message=f"正在流式解密消息库 nt_msg.db（{int(ratio * 100)}%，{msg_mb} MB）…",
                    )

                msg_info = decrypt_database_streaming(
                    db_dir / "nt_msg.db",
                    cache_dir / "nt_msg.db",
                    keys["nt_msg.db"],
                    replay_wal=True,
                    on_progress=on_decrypt_progress,
                )
                meta["nt_msg_fp"] = msg_fp
                meta["nt_msg_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                meta["nt_msg_synced_epoch"] = time.time()
                meta["nt_msg_wal_frames"] = msg_info["wal_frames_applied"]
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                self._update_task(
                    task_id,
                    progress=72,
                    log=f"nt_msg.db 解密完成，耗时 {msg_info['elapsed_sec']}s（实时 WAL 补全 {msg_info['wal_frames_applied']} 页 / {msg_info['wal_commits_applied']} 次提交）",
                )
            else:
                self._update_task(
                    task_id,
                    stage="decrypt",
                    progress=72,
                    message="命中本地最新解密缓存，直接进入消息导出…",
                    log="复用本地已同步的解密数据库缓存（免重复解密 6GB 库）",
                )

            # 执行消息解析与多格式写出（72% ~ 96%）
            display_output_dir = output_dir_str
            output_dir = (self.demo_dir / "exports") if self.demo_dir is not None else Path(output_dir_str)
            self._update_task(task_id, stage="export", progress=74, message=f"正在导出 {len(targets)} 个会话…")

            def on_export_progress(msg: str, done_cnt: int, total_cnt: int) -> None:
                pct = int(74 + (done_cnt / max(1, total_cnt)) * 22)
                self._update_task(task_id, progress=pct, message=msg, log=msg)

            summary = export_conversations(
                account_qq=qq,
                account_root=account_root,
                cache_dir=cache_dir,
                output_dir=output_dir,
                targets=targets,
                formats=formats,
                export_media=export_media,
                with_id=with_id,
                limit=limit,
                start_ts=int(start_ts) if start_ts else None,
                end_ts=int(end_ts) if end_ts else None,
                on_progress=on_export_progress,
            )

            if clean_after:
                self._update_task(task_id, progress=97, message="正在清理临时解密库以释放空间…", log="按设置清理临时解密库")
                # 仅删除占体积的 nt_msg.db，保留小体积目录缓存供界面浏览
                msg_cache = cache_dir / "nt_msg.db"
                if msg_cache.is_file():
                    msg_cache.unlink(missing_ok=True)

            if self.demo_dir is not None:
                summary["output_dir"] = display_output_dir
            self.record_recent_export(summary)
            summary["cache"] = self.get_cache_info(qq)
            self._update_task(
                task_id,
                status="done",
                stage="done",
                progress=100,
                message=f"导出完成：共 {summary['total_targets']} 个会话、{summary['total_messages']} 条消息（耗时 {summary['elapsed_sec']}s）",
                log=f"全部导出完成 -> {display_output_dir}",
                result=summary,
            )
        except Exception as exc:
            self._update_task(
                task_id,
                status="error",
                stage="error",
                message=f"导出失败：{exc}",
                error=str(exc),
                log=f"错误: {exc}",
            )


STATE = WorkbenchState()


# ── 系统原生文件夹选择与文件直达 ──────────────────────────────────────────────

def pick_folder_dialog(initial_dir: str = "") -> str:
    """唤起原生 Windows 文件夹选择框（独立短命进程避免阻塞主服务）。"""
    init_escaped = initial_dir.replace("'", "''")
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$f.Description = '选择聊天记录导出保存目录'; "
        "$f.ShowNewFolderButton = $true; "
        + (f"if (Test-Path -LiteralPath '{init_escaped}') {{ $f.SelectedPath = '{init_escaped}' }}; " if init_escaped else "")
        + "$top = New-Object System.Windows.Forms.Form; $top.TopMost = $true; "
        "if ($f.ShowDialog($top) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.SelectedPath }"
    )
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-STA", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=0x08000000,
        timeout=180,
        check=False,
    )
    return (res.stdout or "").strip()


def open_local_path(target_path: str, reveal_in_explorer: bool = False) -> None:
    p = Path(target_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"路径不存在: {p}")
    if reveal_in_explorer and p.is_file():
        subprocess.Popen(["explorer.exe", f"/select,{p}"])
    elif p.is_dir():
        subprocess.Popen(["explorer.exe", str(p)])
    else:
        os.startfile(str(p))


# ── HTTP 请求处理器 ──────────────────────────────────────────────────────────

class WorkbenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        # 保持后台静默简洁，仅在环境变量开启时输出详细访问日志
        if os.environ.get("QQ_EXPORTER_VERBOSE") == "1":
            super().log_message(format, *args)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 4 * 1024 * 1024))
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _serve_static(self, rel_path: str) -> None:
        if not rel_path or rel_path == "/":
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        target = (FRONTEND_DIR / rel_path).resolve()
        if not str(target).startswith(str(FRONTEND_DIR.resolve())) or not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return
        mime, _ = mimetypes.guess_type(str(target))
        content = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8" if (mime or "").startswith("text/") or (mime or "").endswith("javascript") else (mime or "application/octet-stream"))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/favicon.ico":
            ico = RESOURCE_DIR / "qq_chat_exporter.ico"
            if not ico.is_file():
                ico = PROJECT_DIR / "qq_chat_exporter.ico"
            if ico.is_file():
                data = ico.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/x-icon")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(204)
            self.end_headers()
            return

        if path == "/api/health":
            self._send_json({"ok": True, "app": APP_ID, "version": APP_VERSION, "pid": os.getpid()})
            return

        if path.startswith("/demo-exports/") and STATE.demo_dir is not None:
            rel = urllib.parse.unquote(path[len("/demo-exports/") :]).lstrip("/")
            base = (STATE.demo_dir / "exports").resolve()
            target = (base / rel).resolve()
            if str(target).startswith(str(base)) and target.is_file():
                mime, _ = mimetypes.guess_type(str(target))
                content = target.read_bytes()
                self.send_response(200)
                ct = f"{mime}; charset=utf-8" if (mime or "").startswith("text/") else (mime or "application/octet-stream")
                self.send_header("Content-Type", ct)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Demo export file not found")
            return

        if path == "/api/bootstrap":
            try:
                custom_root = (qs.get("root") or [""])[0]
                data = STATE.discover(custom_root)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/catalog":
            try:
                qq = (qs.get("qq") or [""])[0].strip()
                force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                if not qq:
                    self._send_json({"ok": False, "error": "缺少 qq 参数"}, status=400)
                    return
                data = STATE.sync_catalog(qq, force=force)
                self._send_json(data)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path.startswith("/api/tasks/"):
            task_id = path.rsplit("/", 1)[-1]
            with STATE.lock:
                task = STATE.tasks.get(task_id)
                if not task:
                    self._send_json({"ok": False, "error": "任务不存在"}, status=404)
                    return
                snapshot = dict(task)
            self._send_json({"ok": True, "task": snapshot})
            return

        self._serve_static(path)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/api/export":
            try:
                res = STATE.start_export_job(body)
                self._send_json(res)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/settings":
            with STATE.lock:
                for k in ("output_dir", "theme", "auto_clean_cache", "custom_tencent_root"):
                    if k in body:
                        STATE.settings[k] = body[k]
                if STATE.demo_dir is None:
                    save_user_settings(STATE.settings)
                cur = dict(STATE.settings)
            self._send_json({"ok": True, "settings": cur})
            return

        if path == "/api/cache/clear":
            qq = str(body.get("qq") or "").strip() or None
            res = STATE.clear_cache(qq)
            self._send_json(res)
            return

        if path == "/api/pick-folder":
            try:
                chosen = pick_folder_dialog(str(body.get("initial") or ""))
                self._send_json({"ok": True, "path": chosen})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/open-path":
            try:
                target = str(body.get("path") or "").strip()
                reveal = bool(body.get("reveal", False))
                if not target:
                    raise ValueError("路径为空")
                open_local_path(target, reveal_in_explorer=reveal)
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=400)
            return

        if path == "/api/shutdown":
            self._send_json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json({"ok": False, "error": "未知接口"}, status=404)


def create_server(host: str = "127.0.0.1", port: int = 18928) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), WorkbenchHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="QQ聊天记录导出台本地服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("QQ_EXPORTER_PORT") or 18928))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--demo-dir", default="", help="启用隔离演示沙箱目录（仅用于功能测试与演示录制）")
    args = parser.parse_args()

    if args.demo_dir:
        STATE.enable_demo_mode(Path(args.demo_dir))

    server = create_server(args.host, args.port)
    actual_port = server.server_address[1]
    print(f"[{APP_ID}] listening on http://{args.host}:{actual_port}/ (pid={os.getpid()})", flush=True)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
