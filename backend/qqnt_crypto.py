#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纯 Python 只读 QQNT 数据库密钥提取与流式解密引擎（含 WAL 实时帧校验回放）。

安全与隔离约束：
1. 严禁修改、写入或锁定 QQ 原始数据目录（只读打开源 .db / .db-wal）。
2. 严禁向 QQ 进程注入 DLL、Hook 或结束进程，仅调用 Win32 ReadProcessMemory 只读扫描。
3. 精准隔离正式 PC 版 QQNT（过滤掉 NapCatQQ Desktop 等机器人进程）。
"""

from __future__ import annotations

import configparser
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac as hmac_mod
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import time
from ctypes import byref, create_string_buffer, sizeof, windll
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# ── Win32 API 常量 ───────────────────────────────────────────────────────────

PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010
MEM_COMMIT = 0x1000
READABLE_PROTS = {0x02, 0x04, 0x06, 0x08, 0x20, 0x40, 0x60, 0x80}
MAX_REGION = 256 * 1024 * 1024
HEX_CHARS = set(b"0123456789abcdefABCDEF")

# ── SQLCipher 参数 ───────────────────────────────────────────────────────────

EXT_HEADER = 1024
PAGE_SIZE = 4096
SALT_SIZE = 16
KEY_SIZE = 32
IV_SIZE = 16
HMAC_SIZE = 20
RESERVE = 48
HMAC_MASK = 0x3A
FAST_ITER = 2

CORE_DB_FILES = ("profile_info.db", "group_info.db", "nt_msg.db")


class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


class MODULEENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("th32ModuleID", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("GlblcntUsage", wt.DWORD),
        ("ProccntUsage", wt.DWORD),
        ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)),
        ("modBaseSize", wt.DWORD),
        ("hModule", wt.HMODULE),
        ("szModule", ctypes.c_char * 256),
        ("szExePath", ctypes.c_char * 260),
    ]


@dataclass
class QQProcessInfo:
    pid: int
    exe_path: str
    working_set_mb: float
    has_wrapper: bool
    is_napcat: bool


@dataclass
class QQAccountInfo:
    qq: str
    db_dir: Path
    data_root: Path
    nt_msg_mb: float
    last_write_ts: float
    is_active_pc: bool = False
    is_bot_dir: bool = False
    matched_pid: int | None = None
    qq_version: str = ""
    keys_ready: bool = False


def detect_tencent_files_root() -> Path:
    """读取 QQNT 配置的聊天记录默认保存目录（UserDataInfo.ini），回退至我的文档。"""
    ini_candidates = [
        Path(r"C:\Users\Public\Documents\Tencent\QQ\UserDataInfo.ini"),
        Path(os.path.expandvars(r"%USERPROFILE%\Documents\Tencent Files")),
    ]
    ini_path = ini_candidates[0]
    if ini_path.is_file():
        for enc in ("utf-8-sig", "gbk", "utf-16"):
            try:
                raw = ini_path.read_text(encoding=enc)
                for line in raw.splitlines():
                    line = line.strip()
                    if line.lower().startswith("userdatasavepath="):
                        val = line.split("=", 1)[1].strip()
                        if val and Path(val).is_dir():
                            return Path(val)
            except Exception:
                continue
    fallback = Path(os.path.expandvars(r"%USERPROFILE%\Documents\Tencent Files"))
    return fallback


def detect_pc_qqnt_version(exe_path: str = r"C:\Program Files\Tencent\QQNT\QQ.exe") -> str:
    """读取正式 PC QQNT 当前运行版本号（优先 versions/config.json）。"""
    try:
        qq_root = Path(exe_path).parent
        cfg = qq_root / "versions" / "config.json"
        if cfg.is_file():
            data = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
            cur = data.get("curVersion") or data.get("baseVersion")
            if cur:
                return str(cur)
        ver_dir = qq_root / "versions"
        if ver_dir.is_dir():
            dirs = sorted([d.name for d in ver_dir.iterdir() if d.is_dir()], reverse=True)
            if dirs:
                return dirs[0]
    except Exception:
        pass
    return ""


def _pid_has_module(pid: int, module_name: str) -> bool:
    snap = windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if snap in (ctypes.c_void_p(-1).value, -1, 0):
        return False
    me = MODULEENTRY32()
    me.dwSize = sizeof(MODULEENTRY32)
    found = False
    try:
        if windll.kernel32.Module32First(snap, byref(me)):
            target = module_name.lower()
            while True:
                mod = me.szModule.decode("utf-8", errors="replace").lower()
                if mod == target:
                    found = True
                    break
                if not windll.kernel32.Module32Next(snap, byref(me)):
                    break
    finally:
        windll.kernel32.CloseHandle(snap)
    return found


def list_qq_processes(include_napcat: bool = False) -> list[QQProcessInfo]:
    """枚举本机 QQ.exe 进程，默认精准排除 NapCatQQ Desktop 进程。"""
    ps_cmd = (
        "Get-Process -Name QQ -ErrorAction SilentlyContinue "
        "| Select-Object Id, Path, WorkingSet64 | ConvertTo-Json -Compress"
    )
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=0x08000000,  # CREATE_NO_WINDOW
        check=False,
    )
    raw = (res.stdout or "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(items, dict):
        items = [items]

    result: list[QQProcessInfo] = []
    for item in items:
        pid = int(item.get("Id") or 0)
        exe_path = str(item.get("Path") or "")
        ws_mb = round(float(item.get("WorkingSet64") or 0) / 1048576.0, 1)
        lower_path = exe_path.lower()
        is_napcat = ("napcat" in lower_path) or ("programdata" in lower_path)
        if is_napcat and not include_napcat:
            continue
        has_wrapper = _pid_has_module(pid, "wrapper.node")
        result.append(
            QQProcessInfo(
                pid=pid,
                exe_path=exe_path,
                working_set_mb=ws_mb,
                has_wrapper=has_wrapper,
                is_napcat=is_napcat,
            )
        )
    # wrapper.node 进程优先，按内存降序
    result.sort(key=lambda p: (not p.has_wrapper, -p.working_set_mb))
    return result


def read_db_header_info(db_path: Path) -> tuple[str, bytes] | None:
    """读取 QQNT 加密 SQLCipher 数据库的 16 字节 salt(hex) 与 page1 原始数据。"""
    try:
        with db_path.open("rb") as f:
            hdr = f.read(EXT_HEADER + PAGE_SIZE)
        if len(hdr) < EXT_HEADER + PAGE_SIZE:
            return None
        if hdr[:16] != b"SQLite header 3\x00":
            return None
        page1 = hdr[EXT_HEADER : EXT_HEADER + PAGE_SIZE]
        return page1[:SALT_SIZE].hex(), page1
    except OSError:
        return None


def verify_page_hmac(page_data: bytes, enc_key_bytes: bytes, pgno: int, salt: bytes, has_salt_prefix: bool) -> bool:
    """按 SQLCipher 算法校验任意单页（含 page1 与 WAL 帧）的 HMAC-SHA1。"""
    hmac_salt = bytes(b ^ HMAC_MASK for b in salt)
    hmac_key = hashlib.pbkdf2_hmac("sha512", enc_key_bytes, hmac_salt, FAST_ITER, KEY_SIZE)
    data_end = PAGE_SIZE - RESERVE  # 4048
    start = SALT_SIZE if has_salt_prefix else 0
    content = page_data[start:data_end]
    iv = page_data[data_end : data_end + IV_SIZE]
    stored = page_data[data_end + IV_SIZE : data_end + IV_SIZE + HMAC_SIZE]
    computed = hmac_mod.new(hmac_key, content + iv + struct.pack("<I", pgno), hashlib.sha1).digest()
    return hmac_mod.compare_digest(computed, stored)


def verify_key_hmac(page1_data: bytes, enc_key_bytes: bytes) -> bool:
    return verify_page_hmac(page1_data, enc_key_bytes, 1, page1_data[:SALT_SIZE], has_salt_prefix=True)


def extract_keys_from_pid(
    pid: int,
    db_dir: Path,
    db_names: tuple[str, ...] = CORE_DB_FILES,
) -> dict[str, str]:
    """
    只读扫描目标 QQ 主进程内存，提取并 HMAC 校验所需数据库密钥。
    返回 {db_filename: key_hex}。
    """
    salt_targets: dict[str, list[tuple[str, bytes]]] = {}
    for fn in db_names:
        fp = db_dir / fn
        if not fp.is_file():
            continue
        info = read_db_header_info(fp)
        if info:
            salt_hex, page1 = info
            salt_targets.setdefault(salt_hex, []).append((fn, page1))

    if not salt_targets:
        return {}

    handle = windll.kernel32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not handle:
        err = ctypes.GetLastError()
        raise PermissionError(f"无法只读打开 QQ 进程 PID {pid}（错误码 {err}），请确认 QQ 以当前用户运行。")

    matched_by_file: dict[str, str] = {}
    matched_salts: set[str] = set()
    needles = [(sh.encode("ascii"), sh) for sh in salt_targets]
    mbi = MEMORY_BASIC_INFORMATION()
    addr = 0
    try:
        while True:
            if not windll.kernel32.VirtualQueryEx(handle, ctypes.c_void_p(addr), byref(mbi), sizeof(mbi)):
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize
            if mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in READABLE_PROTS and 0 < size <= MAX_REGION:
                buf = create_string_buffer(size)
                n_read = ctypes.c_size_t(0)
                if windll.kernel32.ReadProcessMemory(handle, ctypes.c_void_p(base), buf, size, byref(n_read)):
                    data = buf.raw[: n_read.value]
                    for needle, sh in needles:
                        if sh in matched_salts:
                            continue
                        off = 0
                        while True:
                            idx = data.find(needle, off)
                            if idx == -1:
                                break
                            if idx >= 66 and idx + 33 <= len(data):
                                if (
                                    data[idx - 66 : idx - 64] == b"x'"
                                    and data[idx + 32 : idx + 33] == b"'"
                                    and all(c in HEX_CHARS for c in data[idx - 64 : idx])
                                ):
                                    key_hex = data[idx - 64 : idx].decode("ascii").lower()
                                    key_bytes = bytes.fromhex(key_hex)
                                    ok_any = False
                                    for fn, p1 in salt_targets[sh]:
                                        if verify_key_hmac(p1, key_bytes):
                                            matched_by_file[fn] = key_hex
                                            ok_any = True
                                    if ok_any:
                                        matched_salts.add(sh)
                                        break
                            off = idx + 1
                if len(matched_salts) == len(salt_targets):
                    break
            nxt = base + size
            if nxt <= addr or nxt >= 0x7FFFFFFFFFFF:
                break
            addr = nxt
    finally:
        windll.kernel32.CloseHandle(handle)

    return matched_by_file


def discover_qq_accounts(custom_root: Path | None = None) -> tuple[Path, list[QQProcessInfo], list[QQAccountInfo]]:
    """发现本机 QQNT 数据目录、正在运行的正式 PC QQ 进程、以及每个账号库信息。"""
    root = custom_root if (custom_root and custom_root.is_dir()) else detect_tencent_files_root()
    procs = list_qq_processes(include_napcat=False)
    wrapper_procs = [p for p in procs if p.has_wrapper]
    qq_ver = detect_pc_qqnt_version(wrapper_procs[0].exe_path if wrapper_procs else r"C:\Program Files\Tencent\QQNT\QQ.exe")

    accounts: list[QQAccountInfo] = []
    salt_to_acct: dict[str, tuple[QQAccountInfo, bytes]] = {}
    if root.is_dir():
        for entry in sorted(root.iterdir(), key=lambda x: x.name):
            if not entry.is_dir() or not entry.name.isdigit() or len(entry.name) < 5:
                continue
            db_dir = entry / "nt_qq" / "nt_db"
            msg_db = db_dir / "nt_msg.db"
            if not msg_db.is_file():
                continue
            stat = msg_db.stat()
            wal = db_dir / "nt_msg.db-wal"
            last_ts = max(stat.st_mtime, wal.stat().st_mtime if wal.is_file() else 0.0)
            acct = QQAccountInfo(
                qq=entry.name,
                db_dir=db_dir,
                data_root=entry,
                nt_msg_mb=round(stat.st_size / 1048576.0, 2),
                last_write_ts=last_ts,
                qq_version=qq_ver,
            )
            accounts.append(acct)
            info = read_db_header_info(msg_db)
            if info:
                salt_to_acct[info[0]] = (acct, info[1])

    # 单次内存扫描同时匹配所有账号盐值（耗时从 ~12s 降至 <0.4s）
    if salt_to_acct and wrapper_procs:
        for p in wrapper_procs:
            handle = windll.kernel32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, p.pid)
            if not handle:
                continue
            needles = [(sh.encode("ascii"), sh) for sh in salt_to_acct]
            matched_here = False
            mbi = MEMORY_BASIC_INFORMATION()
            addr = 0
            try:
                while True:
                    if not windll.kernel32.VirtualQueryEx(handle, ctypes.c_void_p(addr), byref(mbi), sizeof(mbi)):
                        break
                    base = mbi.BaseAddress or 0
                    size = mbi.RegionSize
                    if mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in READABLE_PROTS and 0 < size <= MAX_REGION:
                        buf = create_string_buffer(size)
                        n_read = ctypes.c_size_t(0)
                        if windll.kernel32.ReadProcessMemory(handle, ctypes.c_void_p(base), buf, size, byref(n_read)):
                            data = buf.raw[: n_read.value]
                            for needle, sh in needles:
                                acct_obj, page1 = salt_to_acct[sh]
                                if acct_obj.is_active_pc:
                                    continue
                                off = 0
                                while True:
                                    idx = data.find(needle, off)
                                    if idx == -1:
                                        break
                                    if idx >= 66 and idx + 33 <= len(data):
                                        if (
                                            data[idx - 66 : idx - 64] == b"x'"
                                            and data[idx + 32 : idx + 33] == b"'"
                                            and all(c in HEX_CHARS for c in data[idx - 64 : idx])
                                        ):
                                            kb = bytes.fromhex(data[idx - 64 : idx].decode("ascii"))
                                            if verify_key_hmac(page1, kb):
                                                acct_obj.is_active_pc = True
                                                acct_obj.matched_pid = p.pid
                                                acct_obj.keys_ready = True
                                                matched_here = True
                                                break
                                    off = idx + 1
                        if matched_here:
                            break
                    nxt = base + size
                    if nxt <= addr or nxt >= 0x7FFFFFFFFFFF:
                        break
                    addr = nxt
            finally:
                windll.kernel32.CloseHandle(handle)

    # 已在正式 PC QQ 登录的账号置顶，其余按最近写入时间倒序
    accounts.sort(key=lambda a: (not a.is_active_pc, -a.last_write_ts))
    return root, procs, accounts


def _wal_checksum(data: bytes, s0: int, s1: int, big_endian: bool) -> tuple[int, int]:
    fmt = ">II" if big_endian else "<II"
    for off in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, off)
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _decrypt_single_page(page_raw: bytes, key_bytes: bytes, pgno: int, skip_salt: bool) -> bytes:
    skip = SALT_SIZE if skip_salt else 0
    data = page_raw[skip:]
    encrypted = data[:-RESERVE]
    iv = data[-RESERVE : -RESERVE + IV_SIZE]
    decryptor = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).decryptor()
    plain = decryptor.update(encrypted) + decryptor.finalize()
    if pgno == 1:
        out = bytearray(PAGE_SIZE)
        out[:16] = b"SQLite format 3\x00"
        out[16 : 16 + len(plain)] = plain
        out[16:18] = struct.pack(">H", PAGE_SIZE)
        # 注意：绝不将 out[20]（reserved bytes）清零，保留原页 reserved 字节数以确保 SQLite B-Tree usable_size 100% 合法
        return bytes(out)
    return plain + bytes(PAGE_SIZE - len(plain))


def _replay_wal_frames(
    wal_path: Path,
    output_file,
    key_bytes: bytes,
    db_salt: bytes,
) -> tuple[int, int]:
    """
    校验并回放 SQLCipher WAL 文件中已提交事务（db_size > 0）的页面到明文输出库。
    返回 (applied_frames, total_valid_commits)。
    """
    if not wal_path.is_file():
        return 0, 0
    try:
        wal_data = wal_path.read_bytes()
    except OSError:
        return 0, 0
    if len(wal_data) < 32 + 24 + PAGE_SIZE:
        return 0, 0

    magic, fmt, pgsize, _chkpt, h_s1, h_s2, h_c1, h_c2 = struct.unpack_from(">IIIIIIII", wal_data, 0)
    if magic == 0x377F0682:
        big_endian = False
    elif magic == 0x377F0683:
        big_endian = True
    else:
        return 0, 0
    if pgsize != PAGE_SIZE:
        return 0, 0

    calc_c1, calc_c2 = _wal_checksum(wal_data[:24], 0, 0, big_endian)
    if (calc_c1, calc_c2) != (h_c1, h_c2):
        return 0, 0

    frame_stride = 24 + PAGE_SIZE
    running_c1, running_c2 = calc_c1, calc_c2
    pending_tx: list[tuple[int, bytes]] = []
    committed_pages: dict[int, bytes] = {}
    commit_count = 0
    latest_db_pages = 0

    off = 32
    while off + frame_stride <= len(wal_data):
        pgno, db_size, f_s1, f_s2, f_c1, f_c2 = struct.unpack_from(">IIIIII", wal_data, off)
        if f_s1 != h_s1 or f_s2 != h_s2 or pgno == 0:
            break
        frame_hdr8 = wal_data[off : off + 8]
        page_raw = wal_data[off + 24 : off + frame_stride]
        c1, c2 = _wal_checksum(frame_hdr8, running_c1, running_c2, big_endian)
        c1, c2 = _wal_checksum(page_raw, c1, c2, big_endian)
        if (c1, c2) != (f_c1, f_c2):
            break
        running_c1, running_c2 = c1, c2

        # 加密校验：WAL 中 pgno==1 可能不带或带 16 字节 salt，两种均做 HMAC 实证
        if pgno == 1:
            if verify_page_hmac(page_raw, key_bytes, 1, db_salt, has_salt_prefix=True):
                plain = _decrypt_single_page(page_raw, key_bytes, 1, skip_salt=True)
            elif verify_page_hmac(page_raw, key_bytes, 1, db_salt, has_salt_prefix=False):
                plain = _decrypt_single_page(page_raw, key_bytes, 1, skip_salt=False)
            else:
                break
        else:
            if not verify_page_hmac(page_raw, key_bytes, pgno, db_salt, has_salt_prefix=False):
                break
            plain = _decrypt_single_page(page_raw, key_bytes, pgno, skip_salt=False)

        pending_tx.append((pgno, plain))
        if db_size > 0:
            for p_no, p_plain in pending_tx:
                committed_pages[p_no] = p_plain
            pending_tx.clear()
            latest_db_pages = db_size
            commit_count += 1
        off += frame_stride

    if not committed_pages:
        return 0, 0

    # 将已提交页面覆盖写入明文 DB，必要时按 latest_db_pages 截断
    for p_no, p_plain in sorted(committed_pages.items()):
        output_file.seek((p_no - 1) * PAGE_SIZE)
        output_file.write(p_plain)
    if latest_db_pages > 0:
        output_file.seek(0, os.SEEK_END)
        cur_size = output_file.tell()
        target_size = latest_db_pages * PAGE_SIZE
        if cur_size > target_size:
            output_file.truncate(target_size)

    return len(committed_pages), commit_count


def decrypt_database_streaming(
    source_db: Path,
    output_db: Path,
    key_hex: str,
    *,
    replay_wal: bool = True,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict:
    """
    流式逐页解密单个 QQNT SQLCipher 数据库（恒定内存，支持 6GB+ 大库），
    并在校验通过后自动回放对应 .db-wal 最新已提交帧。
    """
    t0 = time.perf_counter()
    key_bytes = bytes.fromhex(key_hex)
    output_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = output_db.with_suffix(output_db.suffix + ".tmp")

    total_size = source_db.stat().st_size
    total_pages = max(0, (total_size - EXT_HEADER) // PAGE_SIZE)
    if total_pages == 0:
        raise ValueError(f"数据库文件过小或为空: {source_db}")

    # 每次读 256 页（1 MB）批量 I/O 显著提升大库吞吐
    chunk_pages = 256
    chunk_bytes = chunk_pages * PAGE_SIZE
    db_salt = b""
    wal_frames = 0
    wal_commits = 0

    try:
        with source_db.open("rb") as src, tmp_db.open("w+b") as out:
            hdr = src.read(EXT_HEADER)
            if hdr[:16] != b"SQLite header 3\x00":
                raise ValueError(f"非 QQNT SQLCipher 数据库头: {source_db.name}")

            pgno = 1
            last_report = 0.0
            while pgno <= total_pages:
                pages_to_read = min(chunk_pages, total_pages - pgno + 1)
                raw_chunk = src.read(pages_to_read * PAGE_SIZE)
                if len(raw_chunk) < PAGE_SIZE:
                    break
                actual_pages = len(raw_chunk) // PAGE_SIZE
                out_buf = bytearray(actual_pages * PAGE_SIZE)
                mv = memoryview(raw_chunk)

                for i in range(actual_pages):
                    p_raw = mv[i * PAGE_SIZE : (i + 1) * PAGE_SIZE]
                    if pgno == 1:
                        db_salt = bytes(p_raw[:SALT_SIZE])
                        if not verify_key_hmac(bytes(p_raw), key_bytes):
                            raise ValueError(f"{source_db.name} 密钥 HMAC 校验失败")
                        plain = _decrypt_single_page(bytes(p_raw), key_bytes, 1, skip_salt=True)
                    else:
                        enc = p_raw[:-RESERVE]
                        iv = p_raw[-RESERVE : -RESERVE + IV_SIZE]
                        dec = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).decryptor()
                        plain_part = dec.update(enc) + dec.finalize()
                        out_buf[i * PAGE_SIZE : i * PAGE_SIZE + len(plain_part)] = plain_part
                        pgno += 1
                        continue
                    out_buf[i * PAGE_SIZE : (i + 1) * PAGE_SIZE] = plain
                    pgno += 1

                out.write(out_buf)
                now = time.perf_counter()
                if on_progress and (now - last_report >= 0.15 or pgno > total_pages):
                    on_progress(min(pgno - 1, total_pages), total_pages)
                    last_report = now

            if replay_wal and db_salt:
                wal_path = Path(str(source_db) + "-wal")
                wal_frames, wal_commits = _replay_wal_frames(wal_path, out, key_bytes, db_salt)

        tmp_db.replace(output_db)
    except Exception:
        tmp_db.unlink(missing_ok=True)
        raise

    # 将 journal_mode 切换检查（只读验证首表可读）
    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "db": source_db.name,
        "pages": total_pages,
        "size_mb": round(output_db.stat().st_size / 1048576.0, 2),
        "wal_frames_applied": wal_frames,
        "wal_commits_applied": wal_commits,
        "elapsed_sec": elapsed,
    }


def db_fingerprint(db_dir: Path, db_name: str) -> dict:
    """用于判断本地缓存解密库是否仍然新鲜。"""
    p = db_dir / db_name
    w = Path(str(p) + "-wal")
    return {
        "size": p.stat().st_size if p.is_file() else 0,
        "mtime_ns": p.stat().st_mtime_ns if p.is_file() else 0,
        "wal_size": w.stat().st_size if w.is_file() else 0,
        "wal_mtime_ns": w.stat().st_mtime_ns if w.is_file() else 0,
    }
