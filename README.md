# QQ聊天记录导出台（QQNT Chat Exporter）

[![Platform](https://img.shields.io/badge/Windows-x64-1f5c4d)](https://github.com/Curelove/qqnt-chat-exporter/releases)
[![QQNT](https://img.shields.io/badge/QQNT-9.9.x-3b6e8c)](https://github.com/Curelove/qqnt-chat-exporter/releases)
[![License](https://img.shields.io/badge/License-MIT-9a6d28)](./LICENSE)

一款纯本地离线运行的 **Windows PC 端 QQNT 聊天记录可视化导出桌面工具**。无需敲命令行、无需关闭 QQ，一键搜群勾选即可将群聊与私聊导出为 **JSON / TXT / 美化版离线 HTML**，并自动打包本机缓存图片与语音。

---

## 立即下载（Windows 免安装便携版）

- **直接下载最新安装包（`v1.0.0-beta.1` · Beta 预发布版）**：[QQChatExporter-win-x64.zip（解压双击即用，无需安装 Python）](https://github.com/Curelove/qqnt-chat-exporter/releases/download/v1.0.0-beta.1/QQChatExporter-win-x64.zip)
- **文件校验值**：[SHA256SUMS.txt](https://github.com/Curelove/qqnt-chat-exporter/releases/download/v1.0.0-beta.1/SHA256SUMS.txt)
- **查看全部版本与更新日志**：[GitHub Releases](https://github.com/Curelove/qqnt-chat-exporter/releases)

> 下载后请解压至任意普通文件夹，保持电脑版 QQ 正常登录，双击 `QQChatExporter.exe` 即可打开使用。

---

## 实机演示

![QQ聊天记录导出台 实机演示](./assets/demo.gif)

---

## 核心特性

- **可视化搜索与多选勾选**：自动识别当前已登录的电脑版 QQNT，按群名、备注、群号或 QQ 号实时检索；支持导出「全部历史」「最近 N 条」或「按日期段」。
- **三格式同步导出 + 美化离线 HTML**：同时生成结构化 `JSON`（适合统计或发给 AI 整理）、轻量 `TXT` 与气泡排版离线 `HTML`（支持关键词搜索、按发言人筛选、深浅主题与点击放大看图）。
- **本机图片与语音自动打包**：自动从本机 QQ 缓存匹配图片与语音并复制到相对路径 `media/`，整个导出文件夹可随意移动且离线不裂图。
- **实时 WAL 补全 + 原生索引秒查**：无需退出 QQ 即可回放已提交的最新聊天记录；缓存就绪后按原生复合索引查询，几 GB 大库也能单群秒级导出。
- **100% 本地只读，零注入零上传**：纯 Python 只读读取本地进程内存密钥并复制到独立目录解密，不注入 DLL、不改动原 QQ 数据、不联网上传任何内容，自动避开 NapCat 等机器人进程。

---

## 极速上手

### 方式一：直接使用便携版（推荐，零环境门槛）

1. 点击顶部链接下载 `QQChatExporter-win-x64.zip` 并解压。
2. 保持电脑版 QQ（QQNT 9.9.x）处于登录状态。
3. 双击 `QQChatExporter.exe`，勾选想导出的群聊或好友，点击底部「开始导出」即可。

### 方式二：从源码运行（Python 3.11+）

```powershell
git clone https://github.com/Curelove/qqnt-chat-exporter.git
cd qqnt-chat-exporter
python -m pip install -r requirements.txt
python run_app.py
```

如需强制使用默认浏览器打开（不启用原生桌面窗口）：

```powershell
python run_app.py --browser
```

---

## 常见问题与边界说明

- **为什么部分历史图片显示“未在本地缓存”？** 本工具仅读取你本机硬盘上仍保留的 QQ 图片与语音缓存，不向服务器批量抓取；未曾打开过或已被 QQ 自动清理的历史媒体会在导出件中如实标出文件名与大小，不影响文字导出。
- **临时解密缓存占硬盘怎么办？** 为避免连续导多个群反复解密整个消息库，导出台会在程序目录下的 `_decrypted_cache` 暂存只读副本；导出完毕后点右上角「缓存」按钮即可一键清空，或直接勾选「导出后自动清理临时解密库」。
- **为什么仅支持 Windows PC 端 QQNT？** 本工具依赖 Windows 进程只读接口提取 QQNT 9.9.x SQLCipher 密钥，暂不支持旧版 QQ、TIM 或手机端。
- **合法与隐私声明**：本工具仅限个人导出本人有权访问的本地聊天记录。导出的记录、图片与语音包含个人隐私，请妥善保存在本地并切勿用于未经授权的数据获取或公开传播。

---

## 开源致谢与许可

本项目基于 [MIT License](./LICENSE) 开源。数据库表结构、Protobuf 消息解析与只读密钥提取原理致谢以下 MIT 开源项目：

- [CRClangMC/QQNT_CHLExport](https://github.com/CRClangMC/QQNT_CHLExport)
- [Tealina28/QQNT_Export](https://github.com/Tealina28/QQNT_Export)
- [xiwangly2/qq_dump_db](https://github.com/xiwangly2/qq_dump_db) / [NapNeko/qq_dump_db](https://github.com/NapNeko/qq_dump_db)
