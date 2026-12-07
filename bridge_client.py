# -*- coding: utf-8 -*-
"""Hermes→ACP 客户端骨架（M2，离线阶段）。

设计铁律（工程书 §7 红线）：
- 投影：agent 已执行的操作只登记成展示记录，绝不重放执行；
- 权限：默认拒绝（无 Hermes 可见审批 = DeniedOutcome cancelled），只有显式 policy 放行；
- 诚实：如实声明客户端身份，不伪装成编辑器；
- 本阶段零真实调用：只对本目录合成 agent 跑，不连 agy acp。
"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path

from acp import spawn_agent_process
from acp.schema import (
    ClientCapabilities,
    Implementation,
    InitializeResponse,
    NewSessionResponse,
    PromptResponse,
    RequestPermissionResponse,
    AllowedOutcome,
    DeniedOutcome,
    TextContentBlock,
)

CLIENT_INFO = Implementation(name="hermes-acp-bridge", title="Hermes ACP Bridge (skeleton)", version="0.0.1")

M2_STAGE = "GREEN"  # RED=最小骨架（丢工具记录+默认拒绝）；GREEN=完整行为


class HermesAcpBridge:
    def __init__(self, permission_policy=None):
        # permission_policy(options, tool_call) -> option_id 字符串 | None(拒绝)
        self._policy = permission_policy
        self._conn = None
        self._process = None
        self.records: list[dict] = []          # 投影登记（展示用，绝不执行）
        self.permissions_seen: list[dict] = []  # 收到的权限请求存档

    # ---- 生命周期 ----
    async def start(self, agent_command: list[str]):
        # 必须长期持有这个异步上下文生成器：局部变量会被 GC 回收并触发 aclose()
        # → 连接被静默关闭（实测根因，2026-11-17）
        self._agen = spawn_agent_process(lambda _conn: self, *agent_command)
        self._conn, self._process = await self._agen.__aenter__()
        return self

    async def stop(self):
        if getattr(self, "_agen", None) is not None:
            with contextlib.suppress(Exception):
                await self._agen.__aexit__(None, None, None)
            self._agen = None
        if self._process is not None and self._process.returncode is None:
            self._process.terminate()

    # ---- agent 侧请求 ----
    async def initialize(self, **kw) -> InitializeResponse:
        return await self._conn.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(),
            client_info=CLIENT_INFO,  # 如实声明，不伪装编辑器
        )

    async def new_session(self, cwd: str) -> NewSessionResponse:
        return await self._conn.new_session(cwd=cwd)

    async def prompt(self, session_id: str, text: str) -> PromptResponse:
        return await self._conn.prompt(session_id=session_id, prompt=[TextContentBlock(text=text)])

    # ---- client 侧回调（agent 调我们）----
    async def session_update(self, session_id: str, update, **kw) -> None:
        kind = getattr(update, "session_update", None)
        if kind == "agent_message_chunk":
            self.records.append({"kind": "agent_message_chunk", "text": update.content})
        elif kind in ("tool_call", "tool_call_update"):
            # RED 阶段：刻意不登记工具事件（先红后绿的"红"）
            if M2_STAGE == "GREEN":
                self.records.append({
                    "kind": kind,
                    "id": getattr(update, "tool_call_id", None) or getattr(update, "id", None),
                    "status": getattr(update, "status", None),
                    "raw_input": getattr(update, "raw_input", None),
                    "raw_output": getattr(update, "raw_output", None),
                })
        # 其余事件类型（thought/plan/usage...）本阶段只丢弃，不投影

    async def request_permission(self, session_id: str, tool_call, options, **kw) -> RequestPermissionResponse:
        self.permissions_seen.append({
            "options": [{"optionId": o.option_id, "kind": o.kind, "name": o.name} for o in options],
        })
        option_id = self._policy(options, tool_call) if self._policy else None
        if option_id:
            return RequestPermissionResponse(outcome=AllowedOutcome(option_id=option_id))
        # 红线：没有可见审批 = 一律取消
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    # fs/terminal 能力未声明 → agent 不该调；真调了就当场失败（不静默兜底）
    async def write_text_file(self, *a, **kw):
        raise AssertionError("client fs 未声明却被调用")
