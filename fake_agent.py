# -*- coding: utf-8 -*-
"""合成 ACP agent（测试替身）。行为全部由 prompt 文本触发，零网络、零 agy、零真实模型。

用途：给 acp-bridge 的客户端骨架当"对方"，验证四条 M2 场景：
  1) 检查 -> 只检查（只发 read 工具调用，绝不发 edit）
  2) 修   -> 真修（先发权限请求，客户端选择 allow_once 后由 agent 本体完成修改）
  3) 工具表 -> 每回合以当前 prompt 内标记为准，跨回合/跨会话不误复用
  4) 截断 -> 上报截断 rawInput 的工具调用且不执行任何修改
红线：本文件不是生产代码；对真实 agent（agy acp）的一切行为推断都必须 M3 实测。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from acp import AgentSideConnection
from acp.interfaces import Agent
from acp.schema import (
    AgentCapabilities,
    AgentMessageChunk,
    InitializeResponse,
    NewSessionResponse,
    PermissionOption,
    PromptResponse,
    PromptCapabilities,
    RequestPermissionResponse,
    DeniedOutcome,
    AllowedOutcome,
    TextContentBlock,
    ToolCallStart,
    ToolCallProgress,
)

PROTOCOL_VERSION = 1


def _text_of(blocks) -> str:
    parts = []
    for b in blocks:
        if isinstance(b, dict):
            parts.append(str(b.get("text") or ""))
        else:
            parts.append(str(getattr(b, "text", "") or ""))
    return "\n".join(p for p in parts if p)


class FakeAgent(Agent):
    def __init__(self, conn):
        self._conn = conn
        self._sessions: dict[str, dict] = {}
        self._counter = 0
        self._cancelled: set[str] = set()

    # ---- agent 侧方法（服务端被调用）----
    async def initialize(self, protocol_version: int, client_capabilities=None, client_info=None, **kw):
        return InitializeResponse(
            protocol_version=PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities(
                load_session=False,
                prompt_capabilities=PromptCapabilities(embedded_context=True),
            ),
        )

    async def new_session(self, cwd: str, additional_directories=None, mcp_servers=None, **kw):
        self._counter += 1
        sid = f"fake-s{self._counter}"
        # 关键设计：每个 session 的工具表状态独立初始化为"未见"，不继承任何其他会话
        self._sessions[sid] = {"cwd": cwd, "tools_seen": [], "turns": 0}
        return NewSessionResponse(session_id=sid)

    async def prompt(self, session_id: str, prompt, **kw):
        state = self._sessions[session_id]
        state["turns"] += 1
        text = _text_of(prompt)
        sid = session_id

        async def say(chunk: str):
            await self._conn.session_update(sid, AgentMessageChunk(
                session_update="agent_message_chunk", content=TextContentBlock(text=chunk)))

        async def tool(kind: str, name: str, raw_input, status: str, title: str, raw_output=None):
            call = ToolCallStart(
                tool_call_id=f"tc-{sid}-{state['turns']}", title=title, kind=kind, name=name,
                status="pending", raw_input=raw_input, session_update="tool_call",
            )
            await self._conn.session_update(sid, call)
            done = ToolCallProgress(
                tool_call_id=call.tool_call_id, status=status, raw_output=raw_output,
                session_update="tool_call_update",
            )
            await self._conn.session_update(sid, done)
            return call.tool_call_id

        # 场景3：工具表标记——每回合按 prompt 里出现的新标记覆盖本会话工具表
        for marker in ("工具表:v1", "工具表:v2"):
            if marker in text:
                ver = marker.split(":")[1]
                if ver not in state["tools_seen"]:
                    state["tools_seen"].append(ver)
        if "工具表" in text:
            await say(f"当前会话工具表历史:{','.join(state['tools_seen'])}")

        # 场景4：截断参数——只上报，绝不执行任何写操作
        if "截断" in text:
            truncated = '{"path": "victim.txt", "content": "AAA'  # 故意缺右括号
            await tool("edit", "write_file", truncated, status="pending", title="写入(截断)")
            await say("截断参数已上报：未执行任何修改")
            return PromptResponse(stop_reason="end_turn")

        # 场景2：修 -> 权限请求 -> 按客户端选择决定 agent 本体是否执行写
        if "修" in text:
            tc_id = await tool(
                "edit", "write_file",
                {"path": "victim.txt", "content": "REPAIRED"},
                status="pending", title="写入(请求权限)",
            )
            resp = await self._conn.request_permission(
                sid,
                ToolCallProgress(tool_call_id=tc_id, status="pending", session_update="tool_call_update"),
                [
                    PermissionOption(option_id="opt-allow-once", name="允许一次", kind="allow_once"),
                    PermissionOption(option_id="opt-reject", name="拒绝", kind="reject_once"),
                ],
            )
            inner = getattr(resp, "outcome", resp)
            selected = getattr(inner, "option_id", None)
            if isinstance(inner, dict):
                selected = inner.get("option_id") or inner.get("optionId")
            if selected == "opt-allow-once":
                # agent 本体执行修改（ACP 语义：工具由 agent 自己执行）
                Path(state["cwd"], "victim.txt").write_text("REPAIRED", encoding="utf-8")
                await tool("edit", "write_file", {"path": "victim.txt"}, status="completed",
                           title="写入", raw_output={"written": True})
                await say("修复完成：victim.txt 已被 agent 本体修改")
            else:
                await tool("edit", "write_file", {"path": "victim.txt"}, status="rejected", title="写入(被拒)")
                await say("已拒绝：未修改任何文件")
            return PromptResponse(stop_reason="end_turn")

        # 场景1：检查 -> 只读
        if "检查" in text:
            await tool("read", "read_file", {"path": "victim.txt"}, status="completed", title="读取")
            await say("检查完成：只读，无修改")
            return PromptResponse(stop_reason="end_turn")

        await say("无识别指令")
        return PromptResponse(stop_reason="end_turn")

    async def cancel(self, session_id: str, **kw):
        self._cancelled.add(session_id)

    async def authenticate(self, method_id: str, **kw):
        return None


async def amain() -> None:
    from acp.stdio import stdio_streams
    output_stream, input_stream = await stdio_streams()
    # listening=True 是构造默认值：连接对象创建时已开始读 stdin，绝不能再手动 listen()（双读者会把连接搞死）
    AgentSideConnection(FakeAgent, input_stream, output_stream)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(amain())
