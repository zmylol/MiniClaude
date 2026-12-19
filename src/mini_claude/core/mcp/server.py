from __future__ import annotations

import asyncio
import logging
import os
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any

from mini_claude.core.config import McpServerConfig
from mini_claude.core.mcp.client import McpClient, McpToolDef
from mini_claude.core.mcp.tool import McpTool
from mini_claude.core.tools.base import ToolContent
from mini_claude.core.tools.registry import ToolRegistry

log = logging.getLogger(__name__)


# 手动授权可选中已有标签页，不能对它启用断开时关组。
def _browser_config(cfg: McpServerConfig) -> McpServerConfig:
    key = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
    token = cfg.env.get(key, os.getenv(key, "")).strip()
    # 隔离模式不兼容用户资料目录，使用自定义配置时也不能继承其他客户端的目录。
    env = {"PLAYWRIGHT_MCP_USER_DATA_DIR": "", **cfg.env, key: token}
    if token:
        return replace(cfg, env=env)
    extension = {"--extension", "--background", "--close-tabs-on-disconnect"}
    args = [arg for arg in cfg.args if arg not in extension]
    return replace(cfg, args=[*args, "--isolated", "--headless"], env=env)


class _RunBrowser(McpClient):
    # 仅在本轮首次获准执行浏览器操作时启动专属进程。
    def __init__(self, cfg: McpServerConfig) -> None:
        super().__init__()
        self._cfg = cfg
        self._connect_lock = asyncio.Lock()
        self._connected = False

    # 同一轮的所有工具共用一个连接和标签组。
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolContent:
        async with self._connect_lock:
            if not self._connected:
                cfg = self._cfg
                await self.connect_stdio(cfg.command, cfg.args, cfg.env)
                self._connected = True
        return await super().call_tool(name, arguments)


# 管理所有 MCP server 连接的生命周期：启动、工具发现、注册、关闭
class McpServerManager:
    def __init__(self) -> None:
        self._clients: dict[str, McpClient] = {}
        self._tools: dict[str, list[McpToolDef]] = {}
        self._browser: McpServerConfig | None = None

    # 依次连接每个 MCP server，发现工具后缓存供后续 registry 使用；失败时记录日志并跳过
    async def start_all(self, servers: list[McpServerConfig]) -> None:
        # 全局和项目配置同名时只连接最后一个，避免混入被覆盖服务的工具。
        by_name = {cfg.name: cfg for cfg in servers}
        for cfg in by_name.values():
            managed = (
                cfg.name == "playwright" and cfg.transport == "stdio"
                and "--extension" in cfg.args and "--close-tabs-on-disconnect" in cfg.args
            )
            if managed:
                cfg = _browser_config(cfg)
            try:
                client = await self._connect(cfg)
                try:
                    tool_defs = await client.list_tools()
                finally:
                    if managed:
                        await client.close()
                if cfg.allowed_tools is not None:
                    tool_defs = [t for t in tool_defs if t.name in cfg.allowed_tools]
                if managed:
                    self._browser = cfg
                self._tools[cfg.name] = tool_defs
                self._clients[cfg.name] = _RunBrowser(cfg) if managed else client
                log.info(
                    "mcp: server '%s' connected, %d tool(s) discovered",
                    cfg.name, len(tool_defs),
                )
            except Exception:
                log.exception("mcp: server '%s' failed to start, skipping", cfg.name)

    # 将所有已发现的 MCP 工具注册到指定 registry
    def register_tools(self, registry: ToolRegistry) -> None:
        for tool in self.get_tools():
            registry.register(tool)

    # 只为当前任务绑定独立的浏览器，其他服务继续复用守护进程的连接。
    def get_tools(self, resources: AsyncExitStack | None = None) -> list[McpTool]:
        clients = self._clients.copy()
        if resources is not None and self._browser is not None:
            browser = _RunBrowser(self._browser)
            resources.push_async_callback(browser.close)
            clients["playwright"] = browser
        return [
            McpTool(clients[name], name, tool)
            for name, definitions in self._tools.items() for tool in definitions
        ]

    # 关闭所有 MCP 连接并终止 stdio 子进程
    async def stop_all(self) -> None:
        for name, client in list(self._clients.items()):
            try:
                await client.close()
                log.info("mcp: server '%s' closed", name)
            except Exception:
                log.warning("mcp: error closing server '%s'", name)
        self._clients.clear()
        self._tools.clear()
        self._browser = None

    # 根据 transport 类型建立连接
    async def _connect(self, cfg: McpServerConfig) -> McpClient:
        client = McpClient()
        if cfg.transport == "stdio":
            if not cfg.command:
                raise ValueError(f"mcp server '{cfg.name}': stdio transport requires 'command'")
            await client.connect_stdio(cfg.command, cfg.args, cfg.env or None)
        elif cfg.transport == "tcp":
            await client.connect_tcp(cfg.host, cfg.port)
        else:
            raise ValueError(f"mcp server '{cfg.name}': unknown transport '{cfg.transport}'")
        return client
