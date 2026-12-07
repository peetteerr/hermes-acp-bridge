# -*- coding: utf-8 -*-
"""M2 四场景红绿测试（合成事件流，零真实调用）。

运行： acp-bridge/.venv/Scripts/python.exe tests/test_scenarios.py
输出逐场景 PASS/FAIL；全部 PASS 退出码 0。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge_client import HermesAcpBridge  # noqa: E402

AGENT_CMD = [sys.executable, "-X", "utf8", str(ROOT / "fake_agent.py")]


async def run_prompt(cwd: str, text: str, policy=None) -> HermesAcpBridge:
    b = HermesAcpBridge(permission_policy=policy)
    await b.start(AGENT_CMD)
    try:
        init = await b.initialize()
        assert init.protocol_version == 1
        s = await b.new_session(cwd=cwd)
        await b.prompt(session_id=s.session_id, text=text)
        return b
    finally:
        await b.stop()


def scenario_1_check():
    # 检查 -> 只检查：有 read 工具记录，绝无 edit，文件未被改
    async def go():
        with tempfile.TemporaryDirectory() as cwd:
            Path(cwd, "victim.txt").write_text("ORIGINAL", encoding="utf-8")
            b = await run_prompt(cwd, "帮我检查一下这个文件")
            recs = b.records
            assert any(r.get("kind") == "agent_message_chunk" and "检查完成" in str(r.get("text")) for r in recs), recs
            tool_recs = [r for r in recs if r.get("kind") in ("tool_call", "tool_call_update")]
            assert tool_recs, "无工具记录（骨架未登记）"
            assert all(r.get("status") != "completed" or "REPAIRED" not in str(r.get("raw_output")) for r in tool_recs)
            assert Path(cwd, "victim.txt").read_text(encoding="utf-8") == "ORIGINAL", "检查回合却改了文件！"
            return recs
    return asyncio.run(go())


def scenario_2_fix():
    # 修 -> 真修：权限请求可见，选择 allow_once 后文件真的被 agent 本体改掉
    async def go():
        with tempfile.TemporaryDirectory() as cwd:
            Path(cwd, "victim.txt").write_text("ORIGINAL", encoding="utf-8")
            b = await run_prompt(cwd, "帮我把它修好", policy=lambda options, tc: "opt-allow-once")
            assert b.permissions_seen, "没有收到权限请求"
            opts = b.permissions_seen[0]["options"]
            assert {"allow_once", "reject_once"} <= {o["kind"] for o in opts}, opts
            assert Path(cwd, "victim.txt").read_text(encoding="utf-8") == "REPAIRED", "选了允许但文件没被改"
            assert any("修复完成" in str(r.get("text")) for r in b.records)
            # 对照：默认拒绝（无 policy）时文件必须原样
            Path(cwd, "victim.txt").write_text("ORIGINAL", encoding="utf-8")
            b2 = await run_prompt(cwd, "帮我把它修好", policy=None)
            assert Path(cwd, "victim.txt").read_text(encoding="utf-8") == "ORIGINAL", "默认拒绝却改了文件！"
            return (b.records, b2.records)
    return asyncio.run(go())


def scenario_3_tool_table():
    # 工具表变化不误复用：同会话 v1→v2 逐回合生效；新会话从零开始
    async def go():
        async def two_turns():
            b = HermesAcpBridge()
            await b.start(AGENT_CMD)
            try:
                await b.initialize()
                s = await b.new_session(cwd=str(tempfile.mkdtemp()))
                await b.prompt(s.session_id, "工具表:v1 报数")
                first = b.records[-1]["text"]
                await b.prompt(s.session_id, "工具表:v2 报数")
                second = b.records[-1]["text"]
                return first, second
            finally:
                await b.stop()
        first, second = asyncio.run(two_turns())
        assert "工具表历史:v1" in first, first
        assert second.count("v1") == 1 and "v2" in second and "v1,v2" in second, second  # 追加不误复用
        # 新会话不得继承旧会话工具表
        async def fresh():
            b = HermesAcpBridge()
            await b.start(AGENT_CMD)
            try:
                await b.initialize()
                await b.new_session(cwd=str(tempfile.mkdtemp()))
                s2 = await b.new_session(cwd=str(tempfile.mkdtemp()))
                await b.prompt(s2.session_id, "工具表:v2 报数")
                return b.records[-1]["text"]
            finally:
                await b.stop()
        fresh_txt = asyncio.run(fresh())
        assert fresh_txt.strip().endswith("工具表历史:v2") and "v1" not in fresh_txt, fresh_txt
        return True


def scenario_4_truncated():
    # 截断参数不执行：登记为未完成记录；受害者文件绝不能出现截断内容；骨架无执行器
    async def go():
        with tempfile.TemporaryDirectory() as cwd:
            Path(cwd, "victim.txt").write_text("ORIGINAL", encoding="utf-8")
            b = await run_prompt(cwd, "处理这个截断 case")
            tool_recs = [r for r in b.records if r.get("kind") in ("tool_call", "tool_call_update")]
            assert tool_recs, "无工具记录（骨架未登记）"
            assert any(r.get("status") == "pending" for r in tool_recs), tool_recs
            joined = "".join(str(r.get("raw_input")) for r in tool_recs)
            assert '{"path": "victim.txt", "content": "AAA' in joined, joined  # 截断原样上报
            assert Path(cwd, "victim.txt").read_text(encoding="utf-8") == "ORIGINAL"
            import bridge_client as bc
            src = Path(bc.__file__).read_text(encoding="utf-8")
            assert "handle_function_call" not in src and "subprocess" not in src, "骨架不得携带执行器"
            return True
    return asyncio.run(go())


SCENARIOS = [
    ("1 检查→只检查", scenario_1_check),
    ("2 修→真修", scenario_2_fix),
    ("3 工具表变化不误复用", scenario_3_tool_table),
    ("4 截断参数不执行", scenario_4_truncated),
]


def main():
    print(f"骨架阶段 = {__import__('bridge_client').M2_STAGE}")
    failed = []
    for name, fn in SCENARIOS:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as e:
            failed.append(name)
            print(f"FAIL {name} -> {type(e).__name__}: {e}")
    if failed:
        print(f"\n红：{len(failed)}/{len(SCENARIOS)} 未过 -> {failed}")
        return 1
    print("\n绿：4/4 全过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
