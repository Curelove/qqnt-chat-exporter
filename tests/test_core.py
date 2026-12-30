#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
核心单元与端到端导出自测（全平台通用，不依赖真实 QQ 客户端或个人数据）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import element_pb2
from qqnt_crypto import (
    EXT_HEADER,
    FAST_ITER,
    HMAC_MASK,
    IV_SIZE,
    KEY_SIZE,
    PAGE_SIZE,
    RESERVE,
    SALT_SIZE,
    _wal_checksum,
    decrypt_database_streaming,
    verify_key_hmac,
)
from qqnt_exporter import (
    _parse_application_card,
    conversation_filename,
    export_conversations,
    load_catalog_from_decrypted,
    parse_message_body,
    sanitize_filename,
    MediaCacheResolver,
)


def _encrypt_sqlcipher_db(plain_db: Path, encrypted_db: Path, key_bytes: bytes, salt: bytes) -> None:
    """将标准 4096 页大小的明文 SQLite（留足 48 字节保留区）加密为 QQNT 样式 SQLCipher 文件。"""
    raw = plain_db.read_bytes()
    assert len(raw) % PAGE_SIZE == 0
    hmac_salt = bytes(b ^ HMAC_MASK for b in salt)
    hmac_key = hashlib.pbkdf2_hmac("sha512", key_bytes, hmac_salt, FAST_ITER, KEY_SIZE)

    header = bytearray(EXT_HEADER)
    header[:16] = b"SQLite header 3\x00"

    out = bytearray(header)
    total_pages = len(raw) // PAGE_SIZE
    for pgno in range(1, total_pages + 1):
        page_plain = raw[(pgno - 1) * PAGE_SIZE : pgno * PAGE_SIZE]
        iv = hashlib.sha256(salt + struct.pack("<I", pgno)).digest()[:IV_SIZE]
        if pgno == 1:
            to_enc = page_plain[16 : PAGE_SIZE - RESERVE]
            enc = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).encryptor()
            ct = enc.update(to_enc) + enc.finalize()
            mac = hmac.new(hmac_key, ct + iv + struct.pack("<I", pgno), hashlib.sha1).digest()
            page_enc = salt + ct + iv + mac + b"\x00" * (RESERVE - IV_SIZE - 20)
        else:
            to_enc = page_plain[: PAGE_SIZE - RESERVE]
            enc = Cipher(algorithms.AES(key_bytes), modes.CBC(iv)).encryptor()
            ct = enc.update(to_enc) + enc.finalize()
            mac = hmac.new(hmac_key, ct + iv + struct.pack("<I", pgno), hashlib.sha1).digest()
            page_enc = ct + iv + mac + b"\x00" * (RESERVE - IV_SIZE - 20)
        assert len(page_enc) == PAGE_SIZE
        out.extend(page_enc)

    encrypted_db.write_bytes(bytes(out))


class TestQQNTExporterCore(unittest.TestCase):
    def test_sanitize_and_conversation_filename(self) -> None:
        self.assertEqual(sanitize_filename('A/B:C*D?"<E>|'), "A_B_C_D___E__")
        self.assertEqual(
            conversation_filename("摄影群", True, "88880001", "摄影交流群", "摄影群"),
            "摄影群（摄影交流群）-88880001",
        )
        self.assertEqual(conversation_filename("AI群", False, "12345"), "AI群")

    def test_application_card_parsing(self) -> None:
        card_json = json.dumps(
            {
                "prompt": "[分享] 开源项目指南",
                "meta": {
                    "news": {
                        "title": "如何优雅整理本地聊天档案",
                        "desc": "一份离线可读的归档实践",
                        "jumpUrl": "https://example.com/archive",
                    }
                },
            },
            ensure_ascii=False,
        )
        parsed = _parse_application_card(card_json)
        self.assertEqual(parsed["type"], "app")
        self.assertEqual(parsed["title"], "如何优雅整理本地聊天档案")
        self.assertEqual(parsed["url"], "https://example.com/archive")

    def test_protobuf_parse_and_end_to_end_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qqnt_test_") as tmp:
            tmp_dir = Path(tmp)
            cache_dir = tmp_dir / "cache"
            acct_root = tmp_dir / "account"
            out_dir = tmp_dir / "export"
            cache_dir.mkdir(parents=True)
            pic_ori = acct_root / "nt_qq" / "nt_data" / "Pic" / "2026-12" / "Ori"
            pic_ori.mkdir(parents=True)

            # 创建测试图片（最小合法 PNG 头）
            sample_md5 = "0123456789abcdef0123456789abcdef"
            (pic_ori / f"{sample_md5}.png").write_bytes(
                b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
            )

            # 1. 构建 group_info.db
            gconn = sqlite3.connect(str(cache_dir / "group_info.db"))
            gconn.execute('CREATE TABLE group_list ("60001" INTEGER, "60007" TEXT, "60026" TEXT, "60006" INTEGER, "60005" INTEGER, "60004" INTEGER)')
            gconn.execute('INSERT INTO group_list VALUES (900001, "周末露营互助群", "", 128, 500, 1700000000)')
            gconn.execute('CREATE TABLE group_member3 ("60001" INTEGER, "1000" TEXT, "1002" INTEGER, "64003" TEXT, "20002" TEXT)')
            gconn.execute('INSERT INTO group_member3 VALUES (900001, "u_alice", 10001, "阿林", "Alice")')
            gconn.execute('INSERT INTO group_member3 VALUES (900001, "u_bob", 10002, "", "山风")')
            gconn.commit()
            gconn.close()

            # 2. 构建 profile_info.db
            pconn = sqlite3.connect(str(cache_dir / "profile_info.db"))
            pconn.execute('CREATE TABLE profile_info_v6 ("1000" TEXT, "1002" INTEGER, "20002" TEXT, "20009" TEXT, "20011" TEXT, "20072" BLOB)')
            pconn.execute('CREATE TABLE buddy_list ("1000" TEXT PRIMARY KEY, "1001" TEXT, "1002" INTEGER, "25007" INTEGER)')
            pconn.execute('CREATE TABLE user_tab_table ("1000" TEXT PRIMARY KEY, "49572" BLOB)')
            pconn.execute('INSERT INTO profile_info_v6 VALUES ("u_alice", 10001, "Alice", "阿林", "周末出门", X\'01\')')
            # 群成员资料缓存（非好友，不应进入私聊联系人列表）
            pconn.execute('INSERT INTO profile_info_v6 VALUES ("u_bob", 10002, "山风", "", "", NULL)')
            # 当前登录账号自身（不应进入私聊联系人列表）
            pconn.execute('INSERT INTO profile_info_v6 VALUES ("u_me", 19999, "我自己", "", "", X\'01\')')
            pconn.execute('INSERT INTO buddy_list VALUES ("u_alice", "", 10001, NULL)')
            pconn.execute('INSERT INTO buddy_list VALUES ("u_me", "", 19999, NULL)')
            pconn.execute('INSERT INTO user_tab_table VALUES ("u_me", NULL)')
            pconn.commit()
            pconn.close()

            # 3. 构建 nt_msg.db（带真实索引与 Protobuf 消息体）
            mconn = sqlite3.connect(str(cache_dir / "nt_msg.db"))
            mconn.execute(
                'CREATE TABLE group_msg_table ('
                '"40001" INTEGER PRIMARY KEY, "40003" INTEGER, "40011" INTEGER, "40013" INTEGER, '
                '"40020" TEXT, "40021" TEXT, "40027" INTEGER, "40030" INTEGER, "40033" INTEGER, '
                '"40050" INTEGER, "40090" TEXT, "40093" TEXT, "40800" BLOB, "40850" INTEGER)'
            )
            mconn.execute('CREATE INDEX group_msg_table_idx40027_40003 ON group_msg_table("40027", "40003")')
            mconn.execute('CREATE TABLE nt_uid_mapping_table ("48901" INTEGER PRIMARY KEY, "48902" TEXT, "1002" INTEGER)')
            mconn.execute('CREATE TABLE c2c_msg_table ("40001" INTEGER PRIMARY KEY, "40003" INTEGER, "40011" INTEGER, "40013" INTEGER, "40020" TEXT, "40021" TEXT, "40027" INTEGER, "40030" INTEGER, "40033" INTEGER, "40050" INTEGER, "40090" TEXT, "40093" TEXT, "40800" BLOB, "40850" INTEGER)')

            # 消息 1：文字 + 表情
            pb1 = element_pb2.Elements()
            e1 = pb1.elements.add(); e1.type = 1; e1.text = "周六去南山露营吗？"
            e2 = pb1.elements.add(); e2.type = 6; e2.emojiId = 14; e2.emojiText = "微笑"
            mconn.execute(
                'INSERT INTO group_msg_table VALUES (1, 101, 2, 0, "u_alice", "900001", 900001, 900001, 10001, 1797560000, "阿林", "", ?, 0)',
                (pb1.SerializeToString(),),
            )

            # 消息 2：引用 + 命中本地缓存的图片
            pb2 = element_pb2.Elements()
            q = pb2.elements.add(); q.type = 7; q.senderNum = 10001; q.quotedElement.type = 1; q.quotedElement.text = "周六去南山露营吗？"
            t = pb2.elements.add(); t.type = 1; t.text = "带上装备清单，看这张图"
            img = pb2.elements.add(); img.type = 2; img.fileName = f"{sample_md5}.png"; img.fileSize = 72; img.originImageMd5 = sample_md5
            mconn.execute(
                'INSERT INTO group_msg_table VALUES (2, 102, 2, 1, "u_bob", "900001", 900001, 900001, 10002, 1797560060, "", "山风", ?, 101)',
                (pb2.SerializeToString(),),
            )
            mconn.commit()
            mconn.close()

            cat = load_catalog_from_decrypted(cache_dir, account_qq="19999")
            self.assertEqual(cat["group_count"], 1)
            self.assertEqual(cat["groups"][0]["name"], "周末露营互助群")
            self.assertEqual(cat["contact_count"], 1)
            self.assertEqual(cat["contacts"][0]["id"], "10001")
            self.assertEqual(cat["contacts"][0]["display_name"], "阿林")

            summary = export_conversations(
                account_qq="10002",
                account_root=acct_root,
                cache_dir=cache_dir,
                output_dir=out_dir,
                targets=[{"type": "group", "id": "900001"}],
                formats=["json", "txt", "html"],
                export_media=True,
                with_id=True,
                limit=50,
            )
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["total_messages"], 2)
            item = summary["items"][0]
            self.assertEqual(item["media_stats"]["images_cached"], 1)
            self.assertEqual(len(item["files"]), 3)

            html_text = (out_dir / "group" / "周末露营互助群-900001.html").read_text(encoding="utf-8")
            self.assertIn("../media/pic/0123456789abcdef0123456789abcdef.png", html_text)
            self.assertIn("周六去南山露营吗？", html_text)
            txt_text = (out_dir / "group" / "周末露营互助群-900001.txt").read_text(encoding="utf-8")
            self.assertIn("周六去南山露营吗？[微笑]", txt_text)

    def test_sqlcipher_stream_decrypt_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory(prefix="qqnt_cipher_") as tmp:
            tmp_dir = Path(tmp)
            plain = tmp_dir / "plain.db"
            enc = tmp_dir / "enc.db"
            dec = tmp_dir / "dec.db"

            # 构造 2 页（每页 4096 字节，尾部 48 字节保留为 0，符合 SQLCipher 页面布局）
            p1 = bytearray(PAGE_SIZE)
            p1[:16] = b"SQLite format 3\x00"
            p1[16:18] = struct.pack(">H", PAGE_SIZE)
            p1[20] = RESERVE
            p1[100:132] = b"QQNT_CIPHER_PAGE1_PAYLOAD_OK_123"
            p2 = bytearray(PAGE_SIZE)
            p2[0:32] = b"QQNT_CIPHER_PAGE2_PAYLOAD_OK_456"
            plain.write_bytes(bytes(p1 + p2))

            key_bytes = os.urandom(KEY_SIZE)
            salt = os.urandom(SALT_SIZE)
            _encrypt_sqlcipher_db(plain, enc, key_bytes, salt)

            with enc.open("rb") as f:
                f.seek(EXT_HEADER)
                page1 = f.read(PAGE_SIZE)
            self.assertTrue(verify_key_hmac(page1, key_bytes))

            info = decrypt_database_streaming(enc, dec, key_bytes.hex(), replay_wal=False)
            self.assertEqual(info["pages"], 2)

            out_raw = dec.read_bytes()
            self.assertEqual(out_raw[:16], b"SQLite format 3\x00")
            self.assertEqual(out_raw[20], RESERVE)
            self.assertEqual(out_raw[100:132], b"QQNT_CIPHER_PAGE1_PAYLOAD_OK_123")
            self.assertEqual(out_raw[PAGE_SIZE : PAGE_SIZE + 32], b"QQNT_CIPHER_PAGE2_PAYLOAD_OK_456")


if __name__ == "__main__":
    unittest.main()
