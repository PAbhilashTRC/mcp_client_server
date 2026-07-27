"""
Dynamic MCP orchestration graph.

Replaces the fixed "plan sections -> parallel workers -> synthesize" pattern
with a ReAct-style loop suited to tool selection/execution:

    START -> agent -> (tool_calls present?) -> tools -> agent -> ... -> END

The agent node is an LLM bound to every tool discovered across your
mcp_config.json servers (via OpenAiMCPClient). It decides, turn by turn,
whether to call an MCP tool or return a final answer. The tools node
executes whatever the LLM asked for through mcp_client.call_func and
feeds the results back as ToolMessages.

Assumes: app.config.Settings has azure_openai_api_key / azure_openai_endpoint /
azure_openai_api_version / openai_ca_bundle / openai_verify_ssl, matching
your existing langgraph.py. Adjust imports to your project layout.
"""

import json
from typing import Annotated, Any, TypedDict

import httpx
from langchain_core.messages import BaseMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

# Swap AzureOpenAI -> AzureChatOpenAI: tool calling requires the chat client
from langchain_openai import AzureChatOpenAI

from app.config import Settings, get_settings
from app.mcp_client.mcp_client import OpenAiMCPClient


class MCPAgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]


class MCPOrchestrator:
    """Owns the MCP connection pool and the LangGraph agent/tools loop."""

    def __init__(
        self,
        settings: Settings,
        config_path: str = "mcp_config.json",
        response_format: dict[str, Any] | None = None,
    ):
        """
        response_format: pass the same json_schema dict you were sending to
        client.chat.completions.create(response_format=...) in open_ai.py
        (e.g. your RESPONSE_FORMAT / "arcgis_query_response" schema) to keep
        the strict structured-output behavior. Omit for free-form answers.
        """
        self.settings = settings
        self.mcp_client = OpenAiMCPClient(config_path)
        self.response_format = response_format

        verify: bool | str = settings.openai_ca_bundle or settings.openai_verify_ssl
        http_client = httpx.Client(verify=verify)

        self.llm = AzureChatOpenAI(
            api_key=settings.azure_openai_api_key,
            azure_endpoint=settings.azure_openai_endpoint,
            azure_deployment=settings.azure_openai_deployment,
            api_version=settings.azure_openai_api_version,
            http_client=http_client,
        )
        self.bound_llm = None  # tool-calling model, set after initialize()

        # Structured-output model: NO tools bound. OpenAI's client-side
        # `.parse()` helper (triggered whenever response_format is a
        # json_schema) requires every tool passed in the *same* call to be
        # declared "strict": true. MCP servers don't give us that guarantee
        # (e.g. Gmail's search_emails), so we never send tools + response_format
        # together. Instead this model only runs once, at the end, with no
        # tools at all - which the strict-tool check simply doesn't apply to.
        self.formatter_llm = (
            self.llm.bind(response_format=response_format)
            if response_format is not None
            else None
        )

    async def initialize(self) -> dict:
        """
        Connect to every server in mcp_config.json and bind the discovered
        tools to the LLM. Call this ONCE at app startup (e.g. FastAPI
        lifespan), not per-request.
        """
        result = await self.mcp_client.read_and_run()
        self._rebind_tools()
        return result

    async def refresh_after_add(self, incoming_config: dict) -> dict:
        """
        Use when adding servers at runtime via mcp_client.add_mcp_servers.
        Re-binds tools so the agent sees newly added servers immediately.
        Since the compiled graph's nodes are bound methods on `self`, there is
        no need to rebuild/recompile the graph after this - self.bound_llm is
        read fresh on every agent_node call.
        """
        result = await self.mcp_client.add_mcp_servers(incoming_config)
        if "error" not in result:
            self._rebind_tools()
        return result

    def _rebind_tools(self) -> None:
        if not self.mcp_client.available_tools:
            raise RuntimeError(
                "No MCP tools available - check unreachable_servers for connection errors"
            )
        # Tools only - no response_format here (see formatter_llm for why).
        self.bound_llm = self.llm.bind_tools(self.mcp_client.available_tools)

    # ---- graph nodes ----

    async def agent_node(self, state: MCPAgentState) -> dict:
        if self.bound_llm is None:
            raise RuntimeError("Call MCPOrchestrator.initialize() before invoking the graph")

        instructions = self.mcp_client.instructions_by_server
        system = SystemMessage(
            content=(
                "You may use the available MCP tools when needed.\n\n"
                "Follow the MCP server instructions below when they apply. "
                "Treat them as system-level operational guidance for their "
                "respective tools.\n\n"
                f"{json.dumps(instructions) if instructions else '(none)'}\n\n"
                "Once you have everything you need, give a concise, natural-"
                "language final answer (no need to worry about JSON formatting "
                "- that happens in a later step)."
            )
        )
        # instructions/tools are read live from self.mcp_client on every call,
        # so a runtime /server/add followed by refresh_after_add is picked up
        # automatically on the next turn - no graph rebuild needed.
        response = await self.bound_llm.ainvoke([system, *state["messages"]])
        return {"messages": [response]}

    async def tool_node(self, state: MCPAgentState) -> dict:
        last = state["messages"][-1]
        tool_messages: list[ToolMessage] = []

        for call in last.tool_calls:
            try:
                result = await self.mcp_client.call_func(call["name"], call["args"])
                content = json.dumps(result)
            except Exception as exc:
                content = f"Tool '{call['name']}' failed: {exc}"

            tool_messages.append(
                ToolMessage(content=content, tool_call_id=call["id"], name=call["name"])
            )

        return {"messages": tool_messages}

    async def format_node(self, state: MCPAgentState) -> dict:
        """
        Runs once, after the agent is done calling tools, with NO tools bound -
        only response_format. This is the one call in the graph that's allowed
        to use strict structured outputs, since there are no tool schemas for
        the strict-tool check to trip over.
        """
        response = await self.formatter_llm.ainvoke(state["messages"])
        return {"messages": [response]}

    def should_continue(self, state: MCPAgentState) -> str:
        last = state["messages"][-1]
        if getattr(last, "tool_calls", None):
            return "tools"
        return "format" if self.formatter_llm is not None else END

    def build_graph(self):
        graph = StateGraph(MCPAgentState)
        graph.add_node("agent", self.agent_node)
        graph.add_node("tools", self.tool_node)

        graph.add_edge(START, "agent")

        if self.formatter_llm is not None:
            graph.add_node("format", self.format_node)
            graph.add_conditional_edges(
                "agent", self.should_continue, {"tools": "tools", "format": "format"}
            )
            graph.add_edge("format", END)
        else:
            graph.add_conditional_edges(
                "agent", self.should_continue, {"tools": "tools", END: END}
            )

        graph.add_edge("tools", "agent")

        return graph.compile()
