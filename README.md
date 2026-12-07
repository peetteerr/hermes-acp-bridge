# acp-bridge（M2 脚手架，2026-11-17 建）

ACP 衔接工程的代码与测试落盘处。工程书（范围/状态表/消息映射/红线）为私有文档，未随仓库发布。

状态：M1 ✅、**M2 ✅（2026-11-17）**、M3-M5 等解封。

## M2 产物

| 文件 | 说明 |
|---|---|
| `.venv\` | 隔离 venv（Python 3.11，uv 建）；装 `agent-client-protocol==1.0.0`（导入名 `acp`）；**未触碰 Hermes 生产环境** |
| `fake_agent.py` | 合成 ACP agent（测试替身）：检查→只读；修→权限请求后按客户端选择真修/拒绝；截断→上报不执行；工具表逐回合覆盖、跨会话独立 |
| `bridge_client.py` | 客户端骨架：initialize/session/prompt、事件投影（只登记不重放）、权限默认取消+显式 policy、身份如实声明 |
| `tests\test_scenarios.py` | 四场景红绿测试（先红后绿，4/4 绿） |

运行测试：`./.venv/Scripts/python.exe -X utf8 tests/test_scenarios.py`

## 红线

本目录一切代码在解封前只跑离线合成测试，不连 `agy acp`、不发真实请求、零 OAuth 流量。
SDK 用法坑（GC 掉 spawn 生成器=连接静默关闭、AgentSideConnection 构造即读 stdin 等 6 条）见工程书 §9。
