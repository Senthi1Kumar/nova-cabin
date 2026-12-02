"""Installs the Google account service, the spoken-yes gate and the Workspace actions on the engine.

``engine.google`` is the account service, ``engine.google_gate`` the confirm gate (it also registers the
``workspace_confirm`` action and the first turn intercept) and ``engine.workspace`` the fixed-code Workspace
functions, bound to Google's MCP servers with the signed-in profile's access token.
"""
from __future__ import annotations

from ..orchestration import install_orchestrator
from .account import GoogleAccount
from .foreground_tools import install as install_foreground_tools
from .gate import Gate
from .mcp_http import McpHttp
from .toolkit import GoogleToolkit
from .workspace import Workspace


def install(engine) -> None:
    engine.google = GoogleAccount(engine.cfg, engine.http)
    engine.google_gate = Gate(engine)
    orch = install_orchestrator(engine)
    mcp = McpHttp(engine.http, engine.google.access_token, invalidate=engine.google.invalidate_access)
    engine.google_mcp = mcp
    engine.google_toolkit = GoogleToolkit(mcp, engine.google_gate, guard=getattr(engine, "guard", None), broker=orch.broker)
    engine.workspace = Workspace(mcp, engine.google_gate)
    install_foreground_tools(engine)
