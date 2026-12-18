# 第三方开源致谢与许可声明

本工具（「QQ聊天记录导出台」）仅在本地运行，用于帮助个人用户导出自己有权访问的 PC 端 QQNT 聊天记录。

本工具的数据库字段解析、Protobuf 消息结构定义与表情映射参考并整合自以下 MIT 开源项目：

1. **CRClangMC/QQNT_CHLExport**  
   - 仓库地址：https://github.com/CRClangMC/QQNT_CHLExport  
   - 许可证：MIT License  
   - 使用部分：`element.proto`、`element_pb2.py`、`emojis.py` 及 QQNT 表结构与消息元素解析思路。

2. **Tealina28/QQNT_Export**  
   - 仓库地址：https://github.com/Tealina28/QQNT_Export  
   - 使用部分：原始 QQNT 数据库表字段映射与 Protobuf 定义基础。

3. **xiwangly2/qq_dump_db / NapNeko/qq_dump_db**  
   - 仓库地址：https://github.com/xiwangly2/qq_dump_db  
   - 许可证：MIT License  
   - 使用部分：只读进程内存匹配 `x'<key><salt>'` 提取 SQLCipher 密钥与页解密算法原理（本工具采用纯 Python 重写并限定仅针对正式 PC QQNT 进程，不附带也不调用第三方预编译二进制）。
