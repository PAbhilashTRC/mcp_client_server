"""
Dynamic MCP orchestration graph, with server-level routing.

For a handful of MCP servers, binding every tool to every call is fine.
At 20 servers x 20 tools = 400 tool schemas, that stops being fine: the
LLM has to search a huge tool list on every turn, token cost balloons,
and tool-selection accuracy drops. So this graph adds a routing tier:

    START -> route_servers -> agent -> (tool_calls?) -> tools -> agent -> ...
                                     -> format -> END

- route_servers: a cheap, tools-free call that looks at server names +
  their tool names + their instructions (NOT full parameter schemas) and
  picks the smallest set of servers relevant to the query.
- agent: only binds tools belonging to the servers route_servers picked.
  Each turn re-derives the tool subset from state["selected_servers"],
  so the same compiled graph adapts per-request without rebuilding.
- tools / format: unchanged from the single-tier version - tool
  execution and structured-output formatting don't care how the tool
  subset was chosen.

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

from langchain_openai import AzureChatOpenAI

from app.config import Settings, get_settings
from app.mcp_client.mcp_client import OpenAiMCPClient


class MCPAgentState(TypedDict):
    messages: Annotated[list[BaseMessage], add_messages]
    selected_servers: list[str]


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
        self.router_llm = None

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

        server_names = list(self.mcp_client.tools_by_server.keys())
        router_schema = {
            "type": "json_schema",
            "json_schema": {
                "name": "server_selection",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {
                        "servers": {
                            "type": "array",
                            "description": (
                                "Smallest set of MCP server names needed to "
                                "fulfill the request. Empty if none apply."
                            ),
                            "items": {"type": "string", "enum": server_names},
                        }
                    },
                    "required": ["servers"],
                    "additionalProperties": False,
                },
            },
        }
        # No tools bound on this call either - same reasoning as formatter_llm.
        self.router_llm = self.llm.bind(response_format=router_schema)

    # ---- graph nodes ----

    async def route_servers_node(self, state: MCPAgentState) -> dict:
        catalog = {
            name: {
                "tools": [t["function"]["name"] for t in tools],
                "instructions": self.mcp_client.instructions_by_server.get(name, ""),
            }
            for name, tools in self.mcp_client.tools_by_server.items()
        }
        system = SystemMessage(
            content=(
                "You route user requests to the smallest sufficient set of "
                "MCP servers. Below is every connected server, its tool "
                "names, and its operating instructions - not full tool "
                "parameter schemas, just enough to judge relevance.\n\n"
                f"{json.dumps(catalog, indent=2)}\n\n"
                "Return the server names actually needed. If the request "
                "needs no tool at all (e.g. a general knowledge question), "
                "return an empty list."
            )
        )
        response = await self.router_llm.ainvoke([system, *state["messages"]])
        try:
            selection = json.loads(response.content)
            requested = selection.get("servers", [])
        except (json.JSONDecodeError, AttributeError):
            requested = []

        # Defensive filter: only keep servers that are actually connected,
        # in case the model names something stale or hallucinated.
        valid = [s for s in requested if s in self.mcp_client.tools_by_server]
        return {"selected_servers": valid}

    async def agent_node(self, state: MCPAgentState) -> dict:
        if self.bound_llm is None:
            raise RuntimeError("Call MCPOrchestrator.initialize() before invoking the graph")

        selected = state.get("selected_servers") or []
        if selected:
            tools = [
                tool
                for server in selected
                for tool in self.mcp_client.tools_by_server.get(server, [])
            ]
            scoped_llm = self.llm.bind_tools(tools)
            print(f"Selected servers : {selected}")
        else:
            # route_servers decided no tool is needed - answer with no tools
            # bound at all, rather than silently falling back to all 400.
            scoped_llm = self.llm

        instructions = {
            name: self.mcp_client.instructions_by_server.get(name, "")
            for name in selected
        }
        system = SystemMessage(
            content=(
                "You may use the available MCP tools when needed.\n\n"
                "Follow the MCP server instructions below when they apply. "
                "Treat them as system-level operational guidance for their "
                "respective tools.\n\n"
                f"{json.dumps(instructions) if instructions else '(none - no tool needed for this request)'}\n\n"
                "Once you have everything you need, give a concise, natural-"
                "language final answer (no need to worry about JSON formatting "
                "- that happens in a later step)."
            )
        )
        response = await scoped_llm.ainvoke([system, *state["messages"]])
        return {"messages": [response]}

    async def tool_node(self, state: MCPAgentState) -> dict:
        last = state["messages"][-1]
        tool_messages: list[ToolMessage] = []

        for call in last.tool_calls:
            try:
                print(f"selected tools : {call['name']} : {call['args']}")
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
        graph.add_node("route_servers", self.route_servers_node)
        graph.add_node("agent", self.agent_node)
        graph.add_node("tools", self.tool_node)

        graph.add_edge(START, "route_servers")
        graph.add_edge("route_servers", "agent")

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


# See main.py for the FastAPI lifespan + endpoint wiring.