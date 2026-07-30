"""
Google ADK equivalent of mcp_orchestrator_graph.py.

v2: agents-as-tools, not hierarchical sub_agent delegation.

Why the change: hierarchical sub_agents + transfer_to_agent is a ONE-WAY
handoff - once the coordinator transfers to arcgis_agent, arcgis_agent is
the active agent for the rest of the turn. That's fine for "route once to
the right specialist," but wrong for queries like:

    "how many transformers were newly installed in Naperville this year...
     give me asset id/type/name/voltage class... and email the list to X"

which needs ArcGIS's *output* fed into an email call, in the same turn.
transfer_to_agent can't express "come back to me after you're done."

AgentTool can: it wraps a whole agent (with its own MCP toolset) as an
ordinary callable tool. Calling it returns a result to the caller, exactly
like any function call - so one orchestrator LlmAgent can:
  1. call arcgis_agent (as a tool) -> get the asset list back
  2. decide, from that result, to call email_agent (as a tool), passing
     the list into the message body
  3. only call rag_agent / outlook_agent if the query actually needs them
all within its own normal tool-calling loop - no custom graph required.

SequentialAgent still has a job: always run a layout/formatting step
LAST, after however many domain-agent calls the orchestrator made. That
part genuinely is fixed and unconditional, so SequentialAgent fits it.

    START -> task_orchestrator (calls arcgis_agent / email_agent /
              outlook_agent / rag_agent as needed, in whatever order and
              combination the query calls for)
          -> layout_agent (output_schema enforced, no tools)
          -> END
"""

import json
from pathlib import Path

from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.models.lite_llm import LiteLlm
from google.adk.tools.agent_tool import AgentTool
# from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import (
    SseConnectionParams,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from mcp import StdioServerParameters


def _connection_params_for(server_cfg: dict):
    """Same branch you already have in mcp_client.py's connect(), just
    translated to ADK's connection-params classes instead of raw
    mcp.client.* transports."""
    server_type = server_cfg["type"]

    if server_type == "stdio":
        return StdioConnectionParams(
            server_params=StdioServerParameters(
                command=server_cfg["command"],
                args=server_cfg.get("args", []),
                env=server_cfg.get("env"),
            )
        )
    elif server_type == "http":
        mode = server_cfg.get("mode")
        if mode == "streamable":
            return StreamableHTTPConnectionParams(url=server_cfg["url"])
        elif mode == "sse":
            return SseConnectionParams(url=server_cfg["url"])
        raise ValueError(f"Unsupported http mode: {mode}")
    raise ValueError(f"Unsupported MCP server type: {server_type}")


def build_domain_agents(config_path: str | Path, model: LiteLlm) -> dict[str, LlmAgent]:
    """
    One LlmAgent per configured MCP server, keyed by server name. Each
    agent's `instruction` matters more here than in the delegation version,
    since the orchestrator only sees a short auto-generated tool description
    (derived from this agent's name/instruction) - be specific about what
    kind of result it returns, since that's what the orchestrator reasons
    over when deciding what to feed into the next call.
    """
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    agents: dict[str, LlmAgent] = {}

    for server_name, server_cfg in config.get("mcp_servers", {}).items():
        toolset = McpToolset(connection_params=_connection_params_for(server_cfg))
        print(f"Lazy Registered MCP Server: {server_name}")
        agents[server_name] = LlmAgent(
            model=model,
            name=f"{server_name}_agent",
            description=(
                server_cfg.get("description")
                or f"Handles requests that require the {server_name} MCP server."
            ),
            instruction=(
                f"You are the specialist agent for the {server_name} "
                "MCP servers. Below is every connected server, its tool "
                "names, and its operating instructions - not full tool "
                "parameter schemas, just enough to judge relevance.\n\n"
                "Return the server names actually needed. If the request "
                "needs no tool at all (e.g. a general knowledge question), "
                "return an empty list."
            ),
            tools=[toolset],
        )
    return agents


def build_task_orchestrator(config_path: str | Path, model: LiteLlm) -> LlmAgent:
    domain_agents = build_domain_agents(config_path, model)
    return LlmAgent(
        model=model,
        name="task_orchestrator",
        description="Breaks a request into domain-agent calls and chains their results.",
        instruction=(
            "You have one tool per domain (ArcGIS, RAG/knowledge base, "
            "email, Outlook, etc). Call only the ones a given request "
            "actually needs - do not call every tool by default.\n\n"
            "When a request has multiple steps, chain them: e.g. call the "
            "ArcGIS agent to fetch asset data, then pass that data (asset "
            "id/type/name/voltage class etc.) into the email or Outlook "
            "agent's message body when the user asked you to send it "
            "somewhere. Keep the data exact - don't summarize away fields "
            "the user explicitly asked for.\n\n"
            "Track which domain agents you actually used - the next step "
            "needs that list to report back to the user."
        ),
        tools=[AgentTool(agent=agent) for agent in domain_agents.values()],
    )


def build_root_agent(config_path: str | Path, model: LiteLlm, output_schema) -> SequentialAgent:
    """output_schema: your ArcgisQueryResponse Pydantic model from main.py."""
    layout_agent = LlmAgent(
        model=model,
        name="layout_agent",
        instruction=(
            "Take the orchestrator's result and shape it for the chat UI: "
            "if the request was fulfilled, use the natural_answer + "
            "tools_used shape (tools_used = the domain agents that were "
            "actually called, e.g. ['arcgis_agent', 'email_agent']); "
            "otherwise use the detail shape to explain what happened. "
            "Do not add information that wasn't in the orchestrator's result."
        ),
        output_schema=output_schema,  # no tools/sub_agents alongside this
    )
    return SequentialAgent(
        name="mcp_orchestrator",
        sub_agents=[build_task_orchestrator(config_path, model), layout_agent],
    )

