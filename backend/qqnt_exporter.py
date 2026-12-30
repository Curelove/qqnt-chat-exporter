#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
QQNT 聊天记录目录加载、消息解析（Protobuf + 卡片 + 引用）与多格式导出引擎（JSON / TXT / 美化版离线 HTML）。
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Callable
from unicodedata import category

from humanize import naturalsize
from lxml import etree as lxml_etree

import element_pb2
from emojis import emojis as QQ_EMOJIS

MEDIA_ELEMENT_TYPES = {2, 3, 4, 5, 6}


# ── 工具函数 ─────────────────────────────────────────────────────────────────

def sanitize_filename(name: str | None) -> str:
    if name is None:
        return "unknown"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name))
    cleaned = cleaned.rstrip(" .")
    return cleaned or "unknown"


def conversation_filename(
    display_name: str,
    with_id: bool,
    identifier: str | int | None,
    nickname: str | None = None,
    remark: str | None = None,
) -> str:
    base = display_name
    if with_id:
        if nickname and remark and nickname != remark:
            base = f"{remark}（{nickname}）"
        elif remark or nickname:
            base = remark or nickname
        if identifier is not None:
            base = f"{base or 'unknown'}-{identifier}"
    return sanitize_filename(base)


def format_ts(ts: int | None) -> str:
    if not ts:
        return "未知时间"
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "未知时间"


def format_date(ts: int | None) -> str:
    if not ts:
        return "未知日期"
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")
    except Exception:
        return "未知日期"


def readable_size(size: int | None) -> str:
    if not size or size <= 0:
        return ""
    try:
        return naturalsize(int(size), binary=True, format="%.2f")
    except Exception:
        return f"{size} B"


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.as_posix()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ── 本地媒体缓存检索（优先原图 Ori > 720p Thumb > 缩略图 > 旧版 CRC64 缓存） ──

@lru_cache(maxsize=1)
def _qq_crc64_table() -> tuple[int, ...]:
    table = [0] * 256
    for i in range(256):
        v = i
        for _ in range(8):
            v = (v >> 1 ^ -7661587058870466123) if (v & 1) else (v >> 1)
        table[i] = v
    return tuple(table)


def _qq_crc64(value: str) -> int:
    table = _qq_crc64_table()
    result = -1
    for ch in value:
        result = table[(ord(ch) ^ result) & 255] ^ (result >> 8)
    return result


class MediaCacheResolver:
    """按需建立本机 QQ 图片与语音缓存索引，并复制命中文件至可移植导出目录。"""

    def __init__(self, account_root: Path, export_media_root: Path, enabled: bool = True):
        self.account_root = account_root
        self.pic_source = account_root / "nt_qq" / "nt_data" / "Pic"
        self.emoji_source = account_root / "nt_qq" / "nt_data" / "Emoji"
        self.voice_sources = [
            account_root / "nt_qq" / "nt_data" / "Ptt",
            account_root / "Audio",
        ]
        self.pic_out = export_media_root / "pic"
        self.voice_out = export_media_root / "voice"
        self.enabled = enabled
        self._pic_index: dict[str, Path] | None = None
        self._voice_index: dict[str, Path] | None = None
        self._copied_pics: dict[str, str] = {}
        self._copied_voices: dict[str, str] = {}
        self.stats = {
            "images_total": 0,
            "images_cached": 0,
            "images_missed": 0,
            "voices_total": 0,
            "voices_cached": 0,
            "voices_missed": 0,
            "videos_total": 0,
            "files_total": 0,
        }

    @staticmethod
    def _pic_rank(path: Path, md5_val: str) -> tuple:
        parts = {p.lower() for p in path.parts}
        name_l = path.name.lower()
        is_ori = "ori" in parts
        is_720 = "_720" in name_l
        is_thumb = "thumb" in parts
        is_temp = "oritemp" in parts or "thumbtemp" in parts
        has_ext = bool(path.suffix)
        return (
            0 if is_ori else (1 if is_720 else (2 if is_thumb else 3)),
            1 if is_temp else 0,
            0 if has_ext else 1,
            0 if path.stem.lower() == md5_val else 1,
        )

    def _ensure_pic_index(self) -> dict[str, Path]:
        if self._pic_index is not None:
            return self._pic_index
        index: dict[str, Path] = {}
        for root_dir in (self.pic_source, self.emoji_source):
            if not root_dir.is_dir():
                continue
            for dirpath, _, filenames in os.walk(root_dir):
                base = Path(dirpath)
                for fn in filenames:
                    if fn.endswith(".tmp"):
                        continue
                    m = re.match(r"(?i)^([0-9a-f]{32})", fn)
                    if not m:
                        continue
                    p = base / fn
                    try:
                        if p.stat().st_size == 0:
                            continue
                    except OSError:
                        continue
                    md5_val = m.group(1).lower()
                    cur = index.get(md5_val)
                    if cur is None or self._pic_rank(p, md5_val) < self._pic_rank(cur, md5_val):
                        index[md5_val] = p
        self._pic_index = index
        return index

    def _ensure_voice_index(self) -> dict[str, Path]:
        if self._voice_index is not None:
            return self._voice_index
        index: dict[str, Path] = {}
        for src in self.voice_sources:
            if not src.is_dir():
                continue
            for dirpath, _, filenames in os.walk(src):
                base = Path(dirpath)
                for fn in filenames:
                    p = base / fn
                    try:
                        if p.is_file() and p.stat().st_size > 0:
                            index.setdefault(fn.lower(), p)
                            index.setdefault(p.stem.lower(), p)
                    except OSError:
                        continue
        self._voice_index = index
        return index

    @staticmethod
    def _sniff_image_ext(path: Path) -> str:
        ext = path.suffix.lower()
        if ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
            return ext
        try:
            with path.open("rb") as f:
                head = f.read(16)
            if head.startswith(b"\xff\xd8\xff"):
                return ".jpg"
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return ".png"
            if head.startswith((b"GIF87a", b"GIF89a")):
                return ".gif"
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                return ".webp"
        except OSError:
            pass
        return ext or ".jpg"

    @staticmethod
    def _copy_file(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_file():
            try:
                if dst.stat().st_size == src.stat().st_size:
                    return
            except OSError:
                pass
        shutil.copy2(src, dst)

    def resolve_image(self, element) -> dict:
        self.stats["images_total"] += 1
        url = (element.imageUrlOrigin or element.imageUrlHigh or element.imageUrlLow or "").strip()
        if url.startswith("/download?appid="):
            url = "https://multimedia.nt.qq.com.cn" + url
        elif url.startswith("download?appid="):
            url = "https://multimedia.nt.qq.com.cn/" + url

        raw_path = (element.imageFilePath or "").strip()
        file_name = (element.fileName or "").strip()
        size_str = readable_size(element.fileSize)
        summary_text = (element.imageText or "").strip()

        rel_saved = ""
        if self.enabled:
            # 1. 先检查数据库记录的直接路径是否在本机存在
            found_src: Path | None = None
            chosen_md5 = ""
            if raw_path:
                cand_p = Path(raw_path)
                if cand_p.is_file() and cand_p.stat().st_size > 0:
                    found_src = cand_p

            # 2. 提取全部候选 MD5
            md5_candidates: list[str] = []
            raw_md5 = bytes(element.md5HexStr)
            if raw_md5:
                md5_candidates.append(raw_md5.hex())
                try:
                    md5_candidates.append(raw_md5.decode("ascii"))
                except UnicodeDecodeError:
                    pass
            md5_candidates.extend([element.originImageMd5, file_name, raw_path, url])
            norm_md5s: list[str] = []
            for v in md5_candidates:
                for m in re.findall(r"(?i)(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", str(v or "")):
                    low = m.lower()
                    if low not in norm_md5s:
                        norm_md5s.append(low)

            if found_src is None:
                # 2a. 旧版 CRC64 路径快查
                folder = "chatimg" if element.original else "chatraw"
                for md5_val in norm_md5s:
                    cache_name = f"Cache_{_qq_crc64(f'{folder}:{md5_val.upper()}'):x}"
                    legacy = self.pic_source / folder / cache_name[-3:] / cache_name
                    if legacy.is_file() and legacy.stat().st_size > 0:
                        found_src = legacy
                        chosen_md5 = md5_val
                        break
                # 2b. 新版 Pic / Emoji 目录索引
                if found_src is None and norm_md5s:
                    idx = self._ensure_pic_index()
                    for md5_val in norm_md5s:
                        if md5_val in idx:
                            found_src = idx[md5_val]
                            chosen_md5 = md5_val
                            break

            if found_src is not None:
                key = chosen_md5 or found_src.stem
                if key in self._copied_pics:
                    rel_saved = self._copied_pics[key]
                else:
                    ext = self._sniff_image_ext(found_src)
                    out_name = sanitize_filename(f"{key}{ext}")
                    dst = self.pic_out / out_name
                    try:
                        self._copy_file(found_src, dst)
                        rel_saved = f"media/pic/{out_name}"
                        self._copied_pics[key] = rel_saved
                    except OSError:
                        rel_saved = ""

        if rel_saved:
            self.stats["images_cached"] += 1
        else:
            self.stats["images_missed"] += 1

        return {
            "type": "image",
            "local_path": rel_saved,
            "cached": bool(rel_saved),
            "file_name": file_name,
            "size": size_str,
            "alt": summary_text or "[图片]",
            "source_path": raw_path,
            "url": url,
        }

    def resolve_voice(self, element) -> dict:
        self.stats["voices_total"] += 1
        file_name = (element.fileName or "").strip()
        voice_len = int(element.voiceLen or 0)
        voice_text = (element.voiceText or "").strip()
        size_str = readable_size(element.fileSize)
        rel_saved = ""

        if self.enabled and file_name:
            idx = self._ensure_voice_index()
            base_name = Path(file_name).name.lower()
            stem_name = Path(file_name).stem.lower()
            src = idx.get(base_name) or idx.get(stem_name)
            if src is not None:
                if base_name in self._copied_voices:
                    rel_saved = self._copied_voices[base_name]
                else:
                    try:
                        with src.open("rb") as f:
                            head = f.read(12)
                        is_silk = head.startswith(b"#!SILK_V3") or head.startswith(b"\x02#!SILK_V3")
                        ext = ".silk" if is_silk else (src.suffix.lower() or ".amr")
                        out_name = sanitize_filename(f"{src.stem}{ext}")
                        dst = self.voice_out / out_name
                        self._copy_file(src, dst)
                        rel_saved = f"media/voice/{out_name}"
                        self._copied_voices[base_name] = rel_saved
                    except OSError:
                        rel_saved = ""

        if rel_saved:
            self.stats["voices_cached"] += 1
        else:
            self.stats["voices_missed"] += 1

        return {
            "type": "voice",
            "duration_sec": voice_len,
            "voice_text": voice_text,
            "file_name": file_name,
            "size": size_str,
            "local_path": rel_saved,
            "cached": bool(rel_saved),
        }


# ── 目录信息读取（群列表 + 好友列表 + 群成员映射） ────────────────────────────

def load_catalog_from_decrypted(cache_dir: Path, account_qq: str | None = None) -> dict:
    """
    快速读取已解密的 group_info.db 与 profile_info.db，返回可供界面搜索勾选的群列表与联系人列表。
    """
    groups: list[dict] = []
    group_db = cache_dir / "group_info.db"
    if group_db.is_file():
        conn = _open_readonly_sqlite(group_db)
        try:
            cols = {r[1] for r in conn.execute('PRAGMA table_info("group_list")').fetchall()}
            sel_cols = []
            for c in ("60001", "60007", "60026", "60006", "60005", "60004"):
                sel_cols.append(f'"{c}"' if c in cols else "NULL")
            sql = f'SELECT {", ".join(sel_cols)} FROM "group_list"'
            for row in conn.execute(sql).fetchall():
                gnum = str(row[0] or "").strip()
                if not gnum:
                    continue
                name = str(row[1] or "").strip()
                remark = str(row[2] or "").strip()
                member_count = int(row[3] or 0)
                max_member = int(row[4] or 0)
                create_time = int(row[5] or 0)
                groups.append(
                    {
                        "id": gnum,
                        "type": "group",
                        "name": name or gnum,
                        "remark": remark,
                        "display_name": remark or name or gnum,
                        "member_count": member_count,
                        "max_member": max_member,
                        "create_time": create_time,
                    }
                )
        finally:
            conn.close()

    contacts: list[dict] = []
    profile_db = cache_dir / "profile_info.db"
    if profile_db.is_file():
        conn = _open_readonly_sqlite(profile_db)
        try:
            cols = {r[1] for r in conn.execute('PRAGMA table_info("profile_info_v6")').fetchall()}
            has_rel = "20072" in cols
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

            # profile_info_v6 会缓存所有群成员资料，只有好友（buddy_list）或带 relation 标记（20072）的才是私聊联系人
            friend_uids: set[str] = set()
            friend_qqs: set[str] = set()
            if "buddy_list" in tables:
                for r in conn.execute('SELECT "1000", "1002" FROM "buddy_list"').fetchall():
                    if r[0]:
                        friend_uids.add(str(r[0]).strip())
                    if r[1]:
                        friend_qqs.add(str(r[1]).strip())

            self_uid = ""
            self_qq = str(account_qq or "").strip()
            if "user_tab_table" in tables:
                row = conn.execute('SELECT "1000" FROM "user_tab_table" LIMIT 1').fetchone()
                if row and row[0]:
                    self_uid = str(row[0]).strip()

            # 筛选有 QQ 号的联系人（有备注的靠前，其次有昵称）
            sql = (
                'SELECT "1000", "1002", "20002", "20009", "20011"'
                + (', "20072"' if has_rel else ", NULL")
                + ' FROM "profile_info_v6" WHERE "1002" IS NOT NULL AND "1002" != 0'
            )
            seen_qq: set[str] = set()
            for row in conn.execute(sql).fetchall():
                uid = str(row[0] or "").strip()
                qq_num = str(row[1] or "").strip()
                rel = row[5] if has_rel else None
                if not qq_num or qq_num in seen_qq:
                    continue
                if uid not in friend_uids and qq_num not in friend_qqs and rel is None:
                    continue
                if (self_uid and uid == self_uid) or (self_qq and qq_num == self_qq):
                    continue
                seen_qq.add(qq_num)
                nickname = str(row[2] or "").strip()
                remark = str(row[3] or "").strip()
                signature = str(row[4] or "").strip()
                contacts.append(
                    {
                        "id": qq_num,
                        "uid": uid,
                        "type": "c2c",
                        "name": nickname or qq_num,
                        "remark": remark,
                        "display_name": remark or nickname or qq_num,
                        "signature": signature[:60],
                        "has_remark": bool(remark),
                    }
                )
        finally:
            conn.close()

    groups.sort(key=lambda g: (g["display_name"].lower(), g["id"]))
    contacts.sort(key=lambda c: (not c["has_remark"], c["display_name"].lower(), c["id"]))

    return {
        "groups": groups,
        "contacts": contacts,
        "group_count": len(groups),
        "contact_count": len(contacts),
    }


def load_lookup_maps(cache_dir: Path) -> tuple[dict[str, dict], dict[tuple[str, str], str], dict[str, dict], dict[str, dict]]:
    """
    返回:
    - group_meta: {group_num_str: {name, remark}}
    - member_names: {(group_num_str, uid_or_qq): display_name}
    - profile_by_uid: {uid: {qq, nickname, remark}}
    - profile_by_qq: {qq_str: {uid, nickname, remark}}
    """
    group_meta: dict[str, dict] = {}
    member_names: dict[tuple[str, str], str] = {}
    profile_by_uid: dict[str, dict] = {}
    profile_by_qq: dict[str, dict] = {}

    group_db = cache_dir / "group_info.db"
    if group_db.is_file():
        conn = _open_readonly_sqlite(group_db)
        try:
            for r in conn.execute('SELECT "60001", "60007", "60026" FROM "group_list"').fetchall():
                g = str(r[0] or "").strip()
                if g:
                    group_meta[g] = {"name": str(r[1] or "").strip(), "remark": str(r[2] or "").strip()}
            try:
                for r in conn.execute('SELECT "60001", "1000", "1002", "64003", "20002" FROM "group_member3"').fetchall():
                    g = str(r[0] or "").strip()
                    uid = str(r[1] or "").strip()
                    qq = str(r[2] or "").strip()
                    card = str(r[3] or "").strip()
                    nick = str(r[4] or "").strip()
                    disp = card or nick or qq
                    if g and disp:
                        if uid:
                            member_names[(g, uid)] = disp
                        if qq:
                            member_names[(g, qq)] = disp
            except sqlite3.DatabaseError:
                pass
        finally:
            conn.close()

    profile_db = cache_dir / "profile_info.db"
    if profile_db.is_file():
        conn = _open_readonly_sqlite(profile_db)
        try:
            for r in conn.execute('SELECT "1000", "1002", "20002", "20009" FROM "profile_info_v6"').fetchall():
                uid = str(r[0] or "").strip()
                qq = str(r[1] or "").strip()
                nick = str(r[2] or "").strip()
                rem = str(r[3] or "").strip()
                info = {"uid": uid, "qq": qq, "nickname": nick, "remark": rem}
                if uid:
                    profile_by_uid[uid] = info
                if qq:
                    profile_by_qq[qq] = info
        finally:
            conn.close()

    return group_meta, member_names, profile_by_uid, profile_by_qq


# ── Protobuf 消息解析 ────────────────────────────────────────────────────────

def _parse_notice_text(info: str, info2: str) -> str:
    if not info and not info2:
        return "系统提示"
    if info:
        cleaned = info.replace(r"\/", "/").replace("\u3000", " ")
        cleaned = "".join(ch for ch in cleaned if category(ch) not in ("Cf", "Cc"))
        try:
            parser = lxml_etree.XMLParser(recover=True)
            root = lxml_etree.fromstring(cleaned.encode("utf-8"), parser=parser)
            texts = [el.get("txt") for el in root.findall(".//nor") if el.get("txt")]
            if texts:
                return " ".join(texts)
        except Exception:
            pass
    if info2:
        try:
            data = json.loads(info2.replace(r"\/", "/"))
            items = data.get("items") or []
            texts = [str(it.get("txt") or "") for it in items if isinstance(it, dict) and it.get("txt")]
            if texts:
                return " ".join(texts)
        except Exception:
            pass
    return "系统提示"


def _parse_application_card(raw: str) -> dict:
    raw_s = (raw or "").strip()
    if not raw_s:
        return {"type": "app", "prompt": "应用卡片", "title": "", "desc": "", "url": ""}
    try:
        data = json.loads(raw_s)
    except Exception:
        return {"type": "app", "prompt": raw_s[:120], "title": "", "desc": "", "url": ""}

    prompt = str(data.get("prompt") or "").strip()
    title = ""
    desc = ""
    url = ""
    meta = data.get("meta")
    if isinstance(meta, dict):
        for key in ("news", "detail_1", "contact", "music", "detail"):
            sub = meta.get(key)
            if isinstance(sub, dict):
                title = title or str(sub.get("title") or sub.get("tag") or "").strip()
                desc = desc or str(sub.get("desc") or "").strip()
                url = url or str(sub.get("jumpUrl") or sub.get("qqdocurl") or sub.get("url") or "").strip()
                if title or desc:
                    break
    return {
        "type": "app",
        "prompt": prompt or title or "应用消息",
        "title": title,
        "desc": desc,
        "url": url,
    }


def _extract_element(element, media: MediaCacheResolver, export_media: bool) -> dict | None:
    etype = int(element.type)
    if not export_media and etype in MEDIA_ELEMENT_TYPES:
        # 仍保留轻文字占位，不复制本地媒体
        if etype == 2:
            return {"type": "image", "local_path": "", "cached": False, "file_name": element.fileName or "", "size": readable_size(element.fileSize), "alt": element.imageText or "[图片]", "source_path": "", "url": ""}
        if etype == 4:
            return {"type": "voice", "duration_sec": int(element.voiceLen or 0), "voice_text": element.voiceText or "", "file_name": element.fileName or "", "size": readable_size(element.fileSize), "local_path": "", "cached": False}
        if etype == 6:
            txt = element.emojiText or QQ_EMOJIS.get(element.emojiId, "表情")
            return {"type": "emoji", "emoji_id": int(element.emojiId), "text": txt}

    if etype == 1:
        text = element.text or ""
        return {"type": "text", "text": text}
    if etype == 2:
        return media.resolve_image(element)
    if etype == 3:
        media.stats["files_total"] += 1
        return {
            "type": "file",
            "file_name": element.fileName or "未命名文件",
            "size": readable_size(element.fileSize),
        }
    if etype == 4:
        return media.resolve_voice(element)
    if etype == 5:
        media.stats["videos_total"] += 1
        secs = int(element.videoLen or 0)
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        dur = f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
        return {
            "type": "video",
            "file_name": element.fileName or "视频",
            "duration": dur,
            "size": readable_size(element.fileSize),
            "path": element.videoPath or "",
        }
    if etype == 6:
        txt = element.emojiText or QQ_EMOJIS.get(element.emojiId, "未知表情")
        return {"type": "emoji", "emoji_id": int(element.emojiId), "text": txt}
    if etype == 7:
        inner = _extract_element(element.quotedElement, media, export_media)
        quote_preview = _element_to_plain_text(inner) if inner else ""
        return {
            "type": "quote",
            "quoted_sender_qq": int(element.senderNum or 0),
            "quoted_timestamp": int(element.quotedTimestamp or 0),
            "preview": quote_preview,
            "inner": inner,
        }
    if etype == 8:
        return {"type": "notice", "text": _parse_notice_text(element.noticeInfo, element.noticeInfo2)}
    if etype == 9:
        return {
            "type": "redpacket",
            "summary": element.redPacket.summary or "红包",
            "prompt": element.redPacket.prompt or "",
        }
    if etype == 10:
        return _parse_application_card(element.applicationMessage)
    if etype == 16:
        # QQNT 合并转发聊天记录
        return {"type": "forward", "text": "[合并转发的聊天记录]"}
    if etype == 21:
        return {"type": "call", "status": element.callStatus or "", "text": element.callText or "音视频通话"}
    if etype == 26:
        return {
            "type": "feed",
            "title": element.feedTitle.text or "",
            "content": element.feedContent.text or "",
            "url": element.feedUrl or "",
        }
    return None


def _element_to_plain_text(el: dict | None) -> str:
    if not el:
        return ""
    t = el.get("type")
    if t == "text":
        return el.get("text") or ""
    if t == "emoji":
        return f"[{el.get('text') or '表情'}]"
    if t == "image":
        if el.get("local_path"):
            return f"[图片: {el['local_path']}]"
        return f"[图片: {el.get('file_name') or el.get('alt') or '未命中本地缓存'}]"
    if t == "voice":
        parts = [f"[语音 {el.get('duration_sec', 0)}″]"]
        if el.get("voice_text"):
            parts.append(el["voice_text"])
        if el.get("local_path"):
            parts.append(f"({el['local_path']})")
        return " ".join(parts)
    if t == "file":
        sz = f" ({el['size']})" if el.get("size") else ""
        return f"[文件: {el.get('file_name')}{sz}]"
    if t == "video":
        return f"[视频: {el.get('file_name')} {el.get('duration', '')}]"
    if t == "quote":
        return f"[引用: {el.get('preview') or '原消息'}]"
    if t == "notice":
        return f"[提示: {el.get('text')}]"
    if t == "redpacket":
        return f"[红包: {el.get('summary')} {el.get('prompt')}]".strip()
    if t == "app":
        extra = f" - {el['desc']}" if el.get("desc") and el["desc"] != el.get("prompt") else ""
        url = f" ({el['url']})" if el.get("url") else ""
        return f"[卡片: {el.get('prompt')}{extra}{url}]"
    if t == "forward":
        return el.get("text") or "[合并转发的聊天记录]"
    if t == "call":
        return f"[通话: {el.get('text')}]"
    if t == "feed":
        return f"[动态: {el.get('title')} {el.get('content')} {el.get('url')}]".strip()
    return ""


def parse_message_body(raw_blob: bytes | None, media: MediaCacheResolver, export_media: bool) -> list[dict]:
    if not raw_blob:
        return []
    elements_pb = element_pb2.Elements()
    try:
        elements_pb.ParseFromString(bytes(raw_blob))
    except Exception:
        return [{"type": "text", "text": "[无法解析的消息结构]"}]

    out: list[dict] = []
    for el in elements_pb.elements:
        parsed = _extract_element(el, media, export_media)
        if parsed is not None:
            out.append(parsed)
    return out


# ── 直接从明文 nt_msg.db 精准查询消息（免 25GB 全表复制！） ────────────────────

def _query_group_rows(
    conn: sqlite3.Connection,
    group_num: str,
    *,
    limit: int = 0,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> list[sqlite3.Row]:
    g_int = int(group_num) if group_num.isdigit() else -1
    cols = '"40001", "40003", "40011", "40013", "40020", "40033", "40050", "40090", "40093", "40800", "40850"'

    # 优先走原生覆盖复合索引 group_msg_table_idx40027_40003（6GB 库约 30ms 秒查）
    where_fast = ['"40027" = ?']
    params_fast: list = [g_int]
    if start_ts is not None:
        where_fast.append('"40050" >= ?')
        params_fast.append(int(start_ts))
    if end_ts is not None:
        where_fast.append('"40050" <= ?')
        params_fast.append(int(end_ts))
    where_fast_sql = " AND ".join(where_fast)

    try:
        if limit and limit > 0:
            sql = f'SELECT {cols} FROM "group_msg_table" WHERE {where_fast_sql} ORDER BY "40003" DESC LIMIT ?'
            rows = conn.execute(sql, (*params_fast, int(limit))).fetchall()
            rows.sort(key=lambda r: (int(r[6] or 0), int(r[1] or 0)))
        else:
            sql = f'SELECT {cols} FROM "group_msg_table" WHERE {where_fast_sql} ORDER BY "40003" ASC'
            rows = conn.execute(sql, params_fast).fetchall()
        if rows:
            return rows
    except sqlite3.DatabaseError:
        pass

    # 若该群号未命中 40027 索引或索引损坏，回退全条件扫描
    where_fb = ['("40027" = ? OR "40021" = ? OR "40030" = ?)']
    params_fb: list = [g_int, group_num, g_int]
    if start_ts is not None:
        where_fb.append('"40050" >= ?')
        params_fb.append(int(start_ts))
    if end_ts is not None:
        where_fb.append('"40050" <= ?')
        params_fb.append(int(end_ts))
    where_fb_sql = " AND ".join(where_fb)

    if limit and limit > 0:
        sql_ni = f'SELECT {cols} FROM "group_msg_table" NOT INDEXED WHERE {where_fb_sql} ORDER BY "40050" DESC, "40003" DESC LIMIT ?'
        rows = conn.execute(sql_ni, (*params_fb, int(limit))).fetchall()
        rows.reverse()
        return rows
    sql_ni = f'SELECT {cols} FROM "group_msg_table" NOT INDEXED WHERE {where_fb_sql} ORDER BY "40050" ASC, "40003" ASC'
    return conn.execute(sql_ni, params_fb).fetchall()


def _query_c2c_rows(
    conn: sqlite3.Connection,
    qq_num: str,
    uid: str | None,
    *,
    limit: int = 0,
    start_ts: int | None = None,
    end_ts: int | None = None,
) -> list[sqlite3.Row]:
    peer_id: int | None = None
    q_int = int(qq_num) if qq_num.isdigit() else -1
    try:
        if q_int > 0:
            r = conn.execute(
                'SELECT "48901", "48902" FROM "nt_uid_mapping_table" WHERE "1002" = ? LIMIT 1',
                (q_int,),
            ).fetchone()
            if r:
                peer_id = int(r[0]) if r[0] is not None else None
                uid = uid or (str(r[1]) if r[1] else None)
        if peer_id is None and uid:
            r = conn.execute(
                'SELECT "48901" FROM "nt_uid_mapping_table" WHERE "48902" = ? LIMIT 1',
                (uid,),
            ).fetchone()
            if r and r[0] is not None:
                peer_id = int(r[0])
    except sqlite3.DatabaseError:
        pass

    cols = '"40001", "40003", "40011", "40013", "40020", "40033", "40050", "40090", "40093", "40800", "40850"'

    # 优先走原生复合索引 c2c_msg_table_idx40027_40050（40027 对应 nt_uid_mapping_table.48901）
    if peer_id is not None:
        where_fast = ['"40027" = ?']
        params_fast: list = [peer_id]
        if start_ts is not None:
            where_fast.append('"40050" >= ?')
            params_fast.append(int(start_ts))
        if end_ts is not None:
            where_fast.append('"40050" <= ?')
            params_fast.append(int(end_ts))
        where_fast_sql = " AND ".join(where_fast)
        try:
            if limit and limit > 0:
                sql = f'SELECT {cols} FROM "c2c_msg_table" WHERE {where_fast_sql} ORDER BY "40050" DESC LIMIT ?'
                rows = conn.execute(sql, (*params_fast, int(limit))).fetchall()
                rows.reverse()
            else:
                sql = f'SELECT {cols} FROM "c2c_msg_table" WHERE {where_fast_sql} ORDER BY "40050" ASC'
                rows = conn.execute(sql, params_fast).fetchall()
            if rows:
                return rows
        except sqlite3.DatabaseError:
            pass

    if uid:
        where_parts = ['("40021" = ? OR "40030" = ?)']
        params: list = [uid, q_int]
    else:
        where_parts = ['"40030" = ?']
        params = [q_int]

    if start_ts is not None:
        where_parts.append('"40050" >= ?')
        params.append(int(start_ts))
    if end_ts is not None:
        where_parts.append('"40050" <= ?')
        params.append(int(end_ts))
    where_sql = " AND ".join(where_parts)

    if limit and limit > 0:
        sql_ni = f'SELECT {cols} FROM "c2c_msg_table" NOT INDEXED WHERE {where_sql} ORDER BY "40050" DESC, "40003" DESC LIMIT ?'
        rows = conn.execute(sql_ni, (*params, int(limit))).fetchall()
        rows.reverse()
        return rows

    sql_ni = f'SELECT {cols} FROM "c2c_msg_table" NOT INDEXED WHERE {where_sql} ORDER BY "40050" ASC, "40003" ASC'
    return conn.execute(sql_ni, params).fetchall()


# ── 美化版离线 HTML 生成器（书卷暖纸 × 现代档案聊天阅读器 · 零外链 CDN） ────

def _avatar_hue(seed_str: str) -> str:
    palette = [
        "#3b6e8c", "#7c5c8a", "#2f7d6e", "#a85d44",
        "#556b8d", "#8c6d3f", "#4b7b57", "#9a5063",
        "#4d6d7a", "#7f6246",
    ]
    h = 0
    for ch in seed_str:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return palette[h % len(palette)]


def _render_pretty_html(meta: dict, messages: list[dict], out_html_path: Path) -> None:
    title = meta["display_name"]
    chat_id = meta["target_id"]
    is_group = meta["chat_type"] == "group"
    time_range = meta.get("time_range") or ["", ""]
    time_span_str = f"{time_range[0]} — {time_range[1]}" if time_range[0] else "无记录"
    media_stats = meta.get("media_stats") or {}

    # 统计发言人列表供筛选
    sender_counts: dict[str, int] = {}
    for m in messages:
        s = m["sender"]
        sender_counts[s] = sender_counts.get(s, 0) + 1
    top_senders = sorted(sender_counts.items(), key=lambda kv: (-kv[1], kv[0]))

    sender_options_html = ['<option value="">全部发言人</option>']
    for s_name, cnt in top_senders:
        esc_s = html_lib.escape(s_name, quote=True)
        sender_options_html.append(f'<option value="{esc_s}">{esc_s} ({cnt})</option>')

    # 构造消息气泡 HTML
    seq_preview_map = {m["seq"]: (m["sender"], m["text_preview"][:80]) for m in messages if m.get("seq")}
    body_chunks: list[str] = []
    last_date = ""

    for idx, m in enumerate(messages):
        cur_date = format_date(m.get("timestamp"))
        if cur_date != last_date:
            last_date = cur_date
            body_chunks.append(f'<div class="date-divider"><span>{html_lib.escape(cur_date)}</span></div>')

        is_self = bool(m.get("is_self"))
        sender_name = str(m.get("sender") or "未知")
        sender_qq = str(m.get("sender_qq") or "")
        initial = sender_name[0].upper() if sender_name else "?"
        hue = _avatar_hue(sender_qq or sender_name)
        has_media = any(el.get("type") in ("image", "voice", "file", "video") for el in m.get("elements") or [])
        search_text = html_lib.escape(f"{sender_name} {sender_qq} {m.get('text_preview', '')}".lower(), quote=True)

        # 判断是否为纯系统提示消息
        els = m.get("elements") or []
        if len(els) == 1 and els[0].get("type") == "notice":
            body_chunks.append(
                f'<div class="notice-row" data-sender="{html_lib.escape(sender_name, quote=True)}" data-search="{search_text}">'
                f'<span>{html_lib.escape(els[0].get("text") or "")}</span>'
                f'</div>'
            )
            continue

        # 渲染引用消息块
        quote_html = ""
        reply_seq = m.get("reply_to_seq")
        if reply_seq and reply_seq in seq_preview_map:
            q_sender, q_prev = seq_preview_map[reply_seq]
            quote_html = (
                f'<div class="quote-box">'
                f'<span class="quote-who">回复 {html_lib.escape(q_sender)}</span>'
                f'<span class="quote-text">{html_lib.escape(q_prev)}</span>'
                f'</div>'
            )

        content_parts: list[str] = []
        for el in els:
            et = el.get("type")
            if et == "text":
                txt = html_lib.escape(el.get("text") or "").replace("\n", "<br>")
                if txt:
                    content_parts.append(f'<span class="el-text">{txt}</span>')
            elif et == "emoji":
                content_parts.append(f'<span class="el-emoji">[{html_lib.escape(el.get("text") or "表情")}]</span>')
            elif et == "quote":
                if not quote_html:
                    prev = html_lib.escape(el.get("preview") or "被引用的消息")
                    quote_html = f'<div class="quote-box"><span class="quote-text">{prev}</span></div>'
            elif et == "image":
                lp = el.get("local_path") or ""
                if lp:
                    rel_src = "../" + lp.replace("\\", "/")
                    esc_src = html_lib.escape(rel_src, quote=True)
                    esc_alt = html_lib.escape(el.get("file_name") or el.get("alt") or "图片", quote=True)
                    content_parts.append(
                        f'<div class="el-image">'
                        f'<img src="{esc_src}" alt="{esc_alt}" loading="lazy" onclick="openLightbox(this.src, this.alt)" />'
                        f'</div>'
                    )
                else:
                    fn = html_lib.escape(el.get("file_name") or "图片")
                    sz = html_lib.escape(el.get("size") or "")
                    meta_tag = f" · {sz}" if sz else ""
                    content_parts.append(
                        f'<div class="el-missed-media">'
                        f'<span class="missed-badge">图片未在本地缓存</span>'
                        f'<span class="missed-name">{fn}{meta_tag}</span>'
                        f'</div>'
                    )
            elif et == "voice":
                dur = el.get("duration_sec") or 0
                vt = html_lib.escape(el.get("voice_text") or "")
                lp = el.get("local_path") or ""
                link_part = (
                    f'<a class="voice-link" href="../{html_lib.escape(lp, quote=True)}" target="_blank">打开语音文件</a>'
                    if lp
                    else '<span class="voice-miss">本地缓存缺失</span>'
                )
                vt_part = f'<div class="voice-transcript">{vt}</div>' if vt else ""
                content_parts.append(
                    f'<div class="el-voice">'
                    f'<div class="voice-top"><span class="voice-tag">语音 {dur}″</span>{link_part}</div>'
                    f'{vt_part}'
                    f'</div>'
                )
            elif et == "file":
                fn = html_lib.escape(el.get("file_name") or "文件")
                sz = html_lib.escape(el.get("size") or "")
                content_parts.append(
                    f'<div class="el-card"><div class="card-kicker">文件</div>'
                    f'<div class="card-title">{fn}</div>'
                    f'<div class="card-meta">{sz}</div></div>'
                )
            elif et == "video":
                fn = html_lib.escape(el.get("file_name") or "视频")
                dur = html_lib.escape(el.get("duration") or "")
                sz = html_lib.escape(el.get("size") or "")
                content_parts.append(
                    f'<div class="el-card"><div class="card-kicker">视频 {dur}</div>'
                    f'<div class="card-title">{fn}</div>'
                    f'<div class="card-meta">{sz}</div></div>'
                )
            elif et == "app":
                pr = html_lib.escape(el.get("title") or el.get("prompt") or "应用消息")
                ds = html_lib.escape(el.get("desc") or "")
                u = el.get("url") or ""
                u_html = f'<a class="card-link" href="{html_lib.escape(u, quote=True)}" target="_blank" rel="noopener">查看原链接 ↗</a>' if u.startswith(("http://", "https://")) else ""
                content_parts.append(
                    f'<div class="el-card"><div class="card-kicker">分享卡片</div>'
                    f'<div class="card-title">{pr}</div>'
                    + (f'<div class="card-desc">{ds}</div>' if ds else "")
                    + u_html
                    + "</div>"
                )
            elif et == "redpacket":
                content_parts.append(
                    f'<div class="el-redpacket"><span class="rp-tag">红包</span>'
                    f'<span>{html_lib.escape(el.get("summary") or "")} {html_lib.escape(el.get("prompt") or "")}</span></div>'
                )
            elif et == "forward":
                content_parts.append('<div class="el-card"><div class="card-kicker">转发</div><div class="card-title">合并转发的聊天记录</div></div>')
            elif et == "call":
                content_parts.append(f'<div class="el-card"><div class="card-kicker">通话</div><div class="card-title">{html_lib.escape(el.get("text") or "通话")}</div></div>')
            elif et == "notice":
                content_parts.append(f'<span class="el-inline-notice">[{html_lib.escape(el.get("text") or "")}]</span>')
            elif et == "feed":
                content_parts.append(
                    f'<div class="el-card"><div class="card-kicker">动态</div>'
                    f'<div class="card-title">{html_lib.escape(el.get("title") or "")}</div>'
                    f'<div class="card-desc">{html_lib.escape(el.get("content") or "")}</div></div>'
                )

        if not content_parts and not quote_html:
            content_parts.append('<span class="el-empty">[空消息或暂不支持的元素]</span>')

        row_cls = "msg-row self" if is_self else "msg-row"
        qq_badge = f'<span class="sender-qq">{html_lib.escape(sender_qq)}</span>' if (is_group and sender_qq) else ""
        body_chunks.append(
            f'<article class="{row_cls}" data-sender="{html_lib.escape(sender_name, quote=True)}" '
            f'data-media="{"1" if has_media else "0"}" data-search="{search_text}">'
            f'<div class="avatar" style="background:{hue}">{html_lib.escape(initial)}</div>'
            f'<div class="msg-main">'
            f'<div class="msg-meta">'
            f'<span class="sender-name">{html_lib.escape(sender_name)}</span>{qq_badge}'
            f'<time class="msg-time">{html_lib.escape(m.get("time") or "")}</time>'
            f'</div>'
            f'<div class="bubble">{quote_html}{"".join(content_parts)}</div>'
            f'</div>'
            f'</article>'
        )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="paper">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html_lib.escape(title)} · QQ聊天记录档案</title>
<style>
  :root {{
    --bg: #f4f1ea;
    --paper: #fcfaf5;
    --surface: #ffffff;
    --surface-self: #e7f0eb;
    --border: rgba(38, 34, 28, 0.11);
    --ink: #23201b;
    --ink-soft: #645e55;
    --ink-faint: #928b80;
    --accent: #245e4f;
    --accent-soft: rgba(36, 94, 79, 0.10);
    --quote-bg: rgba(36, 94, 79, 0.06);
    --shadow: 0 2px 10px rgba(35, 32, 27, 0.05);
  }}
  [data-theme="ink"] {{
    --bg: #15171a;
    --paper: #1c1f24;
    --surface: #23272e;
    --surface-self: #1f332e;
    --border: rgba(235, 230, 220, 0.10);
    --ink: #eae6de;
    --ink-soft: #a5a098;
    --ink-faint: #75716b;
    --accent: #5cb89e;
    --accent-soft: rgba(92, 184, 158, 0.14);
    --quote-bg: rgba(255, 255, 255, 0.05);
    --shadow: 0 2px 12px rgba(0, 0, 0, 0.28);
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: "Microsoft YaHei UI", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 14px;
    line-height: 1.65;
  }}
  .topbar {{
    position: sticky;
    top: 0;
    z-index: 20;
    background: var(--paper);
    border-bottom: 1px solid var(--border);
    padding: 14px 22px;
    box-shadow: var(--shadow);
  }}
  .topbar-inner {{
    max-width: 980px;
    margin: 0 auto;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
  }}
  .title-block h1 {{
    margin: 0;
    font-size: 18px;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 8px;
  }}
  .id-tag {{
    font-size: 12px;
    font-weight: 500;
    color: var(--ink-soft);
    background: var(--bg);
    border: 1px solid var(--border);
    padding: 1px 8px;
    border-radius: 5px;
    font-variant-numeric: tabular-nums;
  }}
  .sub-meta {{
    margin-top: 3px;
    font-size: 12px;
    color: var(--ink-soft);
  }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }}
  .controls input, .controls select, .controls button {{
    height: 32px;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    font-size: 13px;
    padding: 0 10px;
    font-family: inherit;
  }}
  .controls input {{ width: 190px; }}
  .controls select {{ max-width: 170px; }}
  .controls button {{ cursor: pointer; }}
  .controls button.active {{
    background: var(--accent);
    color: #fff;
    border-color: var(--accent);
  }}
  .stream {{
    max-width: 980px;
    margin: 0 auto;
    padding: 20px 22px 64px;
  }}
  .date-divider {{
    text-align: center;
    margin: 22px 0 14px;
    position: relative;
  }}
  .date-divider::before {{
    content: "";
    position: absolute;
    left: 0; right: 0; top: 50%;
    height: 1px;
    background: var(--border);
  }}
  .date-divider span {{
    position: relative;
    background: var(--bg);
    padding: 2px 12px;
    font-size: 12px;
    color: var(--ink-soft);
    font-variant-numeric: tabular-nums;
  }}
  .notice-row {{
    text-align: center;
    margin: 10px 0;
  }}
  .notice-row span {{
    display: inline-block;
    font-size: 12px;
    color: var(--ink-soft);
    background: var(--paper);
    border: 1px solid var(--border);
    padding: 3px 12px;
    border-radius: 6px;
  }}
  .msg-row {{
    display: flex;
    gap: 12px;
    margin-bottom: 14px;
    align-items: flex-start;
  }}
  .msg-row.self {{
    flex-direction: row-reverse;
  }}
  .avatar {{
    width: 34px;
    height: 34px;
    border-radius: 9px;
    flex: 0 0 34px;
    display: flex;
    align-items: center;
    justify-content: center;
    color: #fff;
    font-weight: 600;
    font-size: 14px;
    margin-top: 2px;
  }}
  .msg-main {{
    max-width: min(760px, calc(100% - 54px));
    min-width: 0;
    display: flex;
    flex-direction: column;
    align-items: flex-start;
  }}
  .msg-row.self .msg-main {{
    align-items: flex-end;
  }}
  .msg-meta {{
    display: flex;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 4px;
    font-size: 12px;
    flex-wrap: wrap;
  }}
  .msg-row.self .msg-meta {{
    flex-direction: row-reverse;
  }}
  .sender-name {{
    font-weight: 600;
    color: var(--ink);
  }}
  .sender-qq {{
    color: var(--ink-faint);
    font-variant-numeric: tabular-nums;
  }}
  .msg-time {{
    color: var(--ink-faint);
    font-variant-numeric: tabular-nums;
  }}
  .bubble {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 4px 13px 13px 13px;
    padding: 9px 13px;
    box-shadow: var(--shadow);
    word-break: break-word;
    overflow-wrap: anywhere;
  }}
  .msg-row.self .bubble {{
    background: var(--surface-self);
    border-radius: 13px 4px 13px 13px;
  }}
  .quote-box {{
    margin-bottom: 7px;
    padding: 5px 9px;
    background: var(--quote-bg);
    border-left: 3px solid var(--accent);
    border-radius: 4px;
    font-size: 12px;
    color: var(--ink-soft);
    display: flex;
    flex-direction: column;
    gap: 2px;
  }}
  .quote-who {{ font-weight: 600; color: var(--accent); }}
  .el-emoji {{
    color: var(--accent);
    font-size: 13px;
    padding: 0 2px;
  }}
  .el-image {{
    margin-top: 6px;
  }}
  .el-image img {{
    display: block;
    max-width: min(360px, 100%);
    max-height: 360px;
    border-radius: 8px;
    border: 1px solid var(--border);
    cursor: zoom-in;
    object-fit: contain;
    background: var(--bg);
  }}
  .el-missed-media {{
    margin: 5px 0;
    display: flex;
    width: fit-content;
    max-width: 100%;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding: 5px 10px;
    border-radius: 6px;
    border: 1px dashed var(--border);
    background: var(--bg);
    font-size: 12px;
    color: var(--ink-soft);
  }}
  .missed-badge {{
    color: var(--accent);
    font-weight: 600;
  }}
  .el-voice {{
    margin-top: 6px;
    padding: 7px 10px;
    border-radius: 8px;
    background: var(--accent-soft);
    font-size: 13px;
  }}
  .voice-top {{ display: flex; align-items: center; gap: 10px; }}
  .voice-tag {{ font-weight: 600; color: var(--accent); }}
  .voice-link {{ color: var(--accent); text-decoration: none; font-size: 12px; }}
  .voice-link:hover {{ text-decoration: underline; }}
  .voice-miss {{ color: var(--ink-faint); font-size: 12px; }}
  .voice-transcript {{ margin-top: 4px; color: var(--ink); font-size: 13px; }}
  .el-card {{
    margin-top: 6px;
    padding: 8px 11px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--paper);
    min-width: 210px;
  }}
  .card-kicker {{ font-size: 11px; color: var(--accent); font-weight: 600; }}
  .card-title {{ font-weight: 600; margin-top: 2px; }}
  .card-desc, .card-meta {{ font-size: 12px; color: var(--ink-soft); margin-top: 2px; }}
  .card-link {{ display: inline-block; margin-top: 5px; font-size: 12px; color: var(--accent); text-decoration: none; }}
  .el-redpacket {{
    margin-top: 4px;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 6px 11px;
    border-radius: 8px;
    background: #c84b31;
    color: #fff;
    font-size: 13px;
  }}
  .rp-tag {{ font-weight: 700; }}
  .el-empty, .el-inline-notice {{ color: var(--ink-faint); font-size: 12px; }}
  .status-bar {{
    max-width: 980px;
    margin: 12px auto 0;
    padding: 0 22px;
    font-size: 12px;
    color: var(--ink-soft);
  }}
  .lightbox {{
    position: fixed;
    inset: 0;
    z-index: 99;
    background: rgba(15, 16, 18, 0.86);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 24px;
    cursor: zoom-out;
  }}
  .lightbox.open {{ display: flex; }}
  .lightbox img {{
    max-width: 94vw;
    max-height: 92vh;
    border-radius: 8px;
    box-shadow: 0 12px 48px rgba(0, 0, 0, 0.5);
  }}
  .hidden {{ display: none !important; }}
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <div class="title-block">
      <h1>{html_lib.escape(title)} <span class="id-tag">{"群号" if is_group else "QQ"} {html_lib.escape(str(chat_id))}</span></h1>
      <div class="sub-meta">共 {len(messages)} 条记录 · {html_lib.escape(time_span_str)} · 本地图片命中 {media_stats.get("images_cached", 0)}/{media_stats.get("images_total", 0)} · 语音命中 {media_stats.get("voices_cached", 0)}/{media_stats.get("voices_total", 0)}</div>
    </div>
    <div class="controls">
      <input id="q" type="search" placeholder="搜索聊天内容或发言人..." oninput="applyFilter()" />
      <select id="senderSel" onchange="applyFilter()">{"".join(sender_options_html)}</select>
      <button id="mediaBtn" type="button" onclick="toggleMediaOnly()">仅看含图/文件</button>
      <button id="themeBtn" type="button" onclick="toggleTheme()">切换深色</button>
    </div>
  </div>
</header>
<div class="status-bar" id="filterStatus"></div>
<main class="stream" id="stream">
{"".join(body_chunks)}
</main>
<div class="lightbox" id="lightbox" onclick="closeLightbox()"><img id="lbImg" src="" alt="" /></div>
<script>
  let mediaOnly = false;
  function applyFilter() {{
    const q = document.getElementById('q').value.trim().toLowerCase();
    const sender = document.getElementById('senderSel').value;
    const rows = document.querySelectorAll('.msg-row, .notice-row');
    let shown = 0;
    rows.forEach(r => {{
      const s = r.dataset.sender || '';
      const txt = r.dataset.search || '';
      const m = r.dataset.media === '1';
      const ok = (!q || txt.includes(q)) && (!sender || s === sender) && (!mediaOnly || m);
      r.classList.toggle('hidden', !ok);
      if (ok) shown++;
    }});
    const st = document.getElementById('filterStatus');
    st.textContent = (q || sender || mediaOnly) ? `当前筛选显示 ${{shown}} / ${{rows.length}} 条记录` : '';
  }}
  function toggleMediaOnly() {{
    mediaOnly = !mediaOnly;
    document.getElementById('mediaBtn').classList.toggle('active', mediaOnly);
    applyFilter();
  }}
  function toggleTheme() {{
    const root = document.documentElement;
    const isInk = root.getAttribute('data-theme') === 'ink';
    root.setAttribute('data-theme', isInk ? 'paper' : 'ink');
    document.getElementById('themeBtn').textContent = isInk ? '切换深色' : '切换浅色';
  }}
  function openLightbox(src, alt) {{
    const lb = document.getElementById('lightbox');
    const img = document.getElementById('lbImg');
    img.src = src;
    img.alt = alt || '';
    lb.classList.add('open');
  }}
  function closeLightbox() {{
    document.getElementById('lightbox').classList.remove('open');
  }}
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeLightbox(); }});
</script>
</body>
</html>
"""
    tmp = out_html_path.with_suffix(".html.tmp")
    tmp.write_text(doc, encoding="utf-8")
    tmp.replace(out_html_path)


def _render_txt(meta: dict, messages: list[dict], out_txt_path: Path) -> None:
    lines: list[str] = [
        f"============================================================",
        f"会话名称：{meta['display_name']}",
        f"会话类型：{'群聊' if meta['chat_type'] == 'group' else '私聊'}",
        f"会话号码：{meta['target_id']}",
        f"导出条数：{len(messages)}",
        f"时间跨度：{meta['time_range'][0]} ~ {meta['time_range'][1]}" if meta["time_range"][0] else "时间跨度：无",
        f"导出时间：{meta['exported_at']}",
        f"============================================================",
        "",
    ]
    last_date = ""
    for m in messages:
        d = format_date(m.get("timestamp"))
        if d != last_date:
            last_date = d
            lines.append(f"──────── {d} ────────")
            lines.append("")
        sender_part = f"{m['sender']} ({m['sender_qq']})" if m.get("sender_qq") else m["sender"]
        lines.append(f"[{m['time']}] {sender_part}")
        inline_buf: list[str] = []

        def flush_inline() -> None:
            if inline_buf:
                merged = "".join(inline_buf).strip()
                if merged:
                    lines.append(f"  {merged}")
                inline_buf.clear()

        for el in m.get("elements") or []:
            et = el.get("type")
            txt = _element_to_plain_text(el)
            if not txt:
                continue
            if et in ("text", "emoji"):
                inline_buf.append(txt)
            else:
                flush_inline()
                lines.append(f"  {txt}")
        flush_inline()
        lines.append("")

    tmp = out_txt_path.with_suffix(".txt.tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(out_txt_path)


def _render_json(meta: dict, messages: list[dict], out_json_path: Path) -> None:
    payload = {"meta": meta, "messages": messages}
    tmp = out_json_path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    tmp.replace(out_json_path)


# ── 单会话与批量导出入口 ─────────────────────────────────────────────────────

def export_conversations(
    *,
    account_qq: str,
    account_root: Path,
    cache_dir: Path,
    output_dir: Path,
    targets: list[dict],  # [{"type": "group"|"c2c", "id": "123456", "uid": optional}]
    formats: list[str],   # ["json", "txt", "html"]
    export_media: bool = True,
    with_id: bool = True,
    limit: int = 0,
    start_ts: int | None = None,
    end_ts: int | None = None,
    on_progress: Callable[[str, int, int], None] | None = None,
) -> dict:
    """
    执行单会话或多会话导出，返回包含输出文件清单、消息条数与媒体命中统计的摘要。
    """
    t0 = time.perf_counter()
    output_dir.mkdir(parents=True, exist_ok=True)
    nt_msg_db = cache_dir / "nt_msg.db"
    if not nt_msg_db.is_file():
        raise FileNotFoundError(f"未找到已解密的消息数据库: {nt_msg_db}")

    group_meta, member_names, profile_by_uid, profile_by_qq = load_lookup_maps(cache_dir)
    conn = _open_readonly_sqlite(nt_msg_db)

    exported_items: list[dict] = []
    total_messages = 0
    total_targets = len(targets)

    try:
        for idx, tgt in enumerate(targets, 1):
            chat_type = tgt.get("type", "group")
            target_id = str(tgt.get("id") or "").strip()
            target_uid = str(tgt.get("uid") or "").strip() or None
            if on_progress:
                on_progress(f"正在读取并解析 {target_id} ({idx}/{total_targets})", idx - 1, total_targets)

            media = MediaCacheResolver(account_root, output_dir / "media", enabled=export_media)

            if chat_type == "group":
                rows = _query_group_rows(conn, target_id, limit=limit, start_ts=start_ts, end_ts=end_ts)
                gm = group_meta.get(target_id, {})
                name = gm.get("name") or target_id
                remark = gm.get("remark") or ""
                display_name = remark or name or target_id
                sub_dir = output_dir / "group"
            else:
                prof = profile_by_qq.get(target_id) or (profile_by_uid.get(target_uid) if target_uid else None) or {}
                target_uid = target_uid or prof.get("uid")
                rows = _query_c2c_rows(conn, target_id, target_uid, limit=limit, start_ts=start_ts, end_ts=end_ts)
                name = prof.get("nickname") or target_id
                remark = prof.get("remark") or ""
                display_name = remark or name or target_id
                sub_dir = output_dir / "c2c"

            sub_dir.mkdir(parents=True, exist_ok=True)
            base_fname = conversation_filename(display_name, with_id, target_id, name, remark)

            parsed_messages: list[dict] = []
            for r in rows:
                msg_seq = int(r[1] or 0)
                sender_flag = int(r[3] or 0)
                sender_uid = str(r[4] or "").strip()
                sender_num = str(r[5] or "").strip()
                ts = int(r[6] or 0)
                group_card = str(r[7] or "").strip()
                self_nick = str(r[8] or "").strip()
                body_blob = r[9]
                quoted_seq = int(r[10] or 0)

                if chat_type == "group":
                    is_self = (sender_num == account_qq) or (sender_flag in (1, 2))
                    sender_disp = (
                        group_card
                        or member_names.get((target_id, sender_uid))
                        or member_names.get((target_id, sender_num))
                        or self_nick
                        or (profile_by_uid.get(sender_uid) or {}).get("nickname")
                        or (profile_by_qq.get(sender_num) or {}).get("nickname")
                        or sender_num
                        or "未知成员"
                    )
                else:
                    is_self = sender_flag in (1, 2) or (sender_num == account_qq)
                    if is_self:
                        sender_disp = "我"
                        sender_num = account_qq
                    else:
                        sender_disp = display_name
                        sender_num = target_id

                elements = parse_message_body(body_blob, media, export_media)
                text_preview = " ".join(p for p in (_element_to_plain_text(e) for e in elements) if p).strip()

                parsed_messages.append(
                    {
                        "id": int(r[0] or 0),
                        "seq": msg_seq,
                        "time": format_ts(ts),
                        "timestamp": ts,
                        "sender": sender_disp,
                        "sender_qq": sender_num,
                        "is_self": is_self,
                        "reply_to_seq": quoted_seq if quoted_seq > 0 else None,
                        "elements": elements,
                        "text_preview": text_preview,
                    }
                )

            time_range = (
                [parsed_messages[0]["time"], parsed_messages[-1]["time"]]
                if parsed_messages
                else ["", ""]
            )
            meta = {
                "export_tool": "QQ聊天记录导出台",
                "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "account_qq": account_qq,
                "chat_type": chat_type,
                "target_id": target_id,
                "name": name,
                "remark": remark,
                "display_name": display_name,
                "message_count": len(parsed_messages),
                "limit_applied": int(limit or 0),
                "time_range": time_range,
                "media_stats": dict(media.stats),
            }

            files_written: list[str] = []
            fmt_set = {f.strip().lower() for f in formats}
            if "json" in fmt_set:
                p = sub_dir / f"{base_fname}.json"
                _render_json(meta, parsed_messages, p)
                files_written.append(str(p))
            if "txt" in fmt_set:
                p = sub_dir / f"{base_fname}.txt"
                _render_txt(meta, parsed_messages, p)
                files_written.append(str(p))
            if "html" in fmt_set:
                p = sub_dir / f"{base_fname}.html"
                _render_pretty_html(meta, parsed_messages, p)
                files_written.append(str(p))

            total_messages += len(parsed_messages)
            exported_items.append(
                {
                    "chat_type": chat_type,
                    "target_id": target_id,
                    "display_name": display_name,
                    "message_count": len(parsed_messages),
                    "time_range": time_range,
                    "media_stats": dict(media.stats),
                    "files": files_written,
                }
            )
            if on_progress:
                on_progress(f"已完成 {display_name}（{len(parsed_messages)} 条）", idx, total_targets)
    finally:
        conn.close()

    return {
        "ok": True,
        "account_qq": account_qq,
        "output_dir": str(output_dir),
        "total_targets": len(exported_items),
        "total_messages": total_messages,
        "elapsed_sec": round(time.perf_counter() - t0, 2),
        "items": exported_items,
    }
