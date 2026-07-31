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

Correction (v3): esri_Arcgis_agent is its own top-level pipeline stage, not
a tool inside mcp_orchestrator. It always runs first, unconditionally, for
every request. mcp_orchestrator (renamed from task_orchestrator) only
chains the *other* domain agents - RAG, email, Outlook - and can forward
esri_Arcgis_agent's already-computed result into one of them. The fixed
order is:

    START -> esri_Arcgis_agent (own tools + validation callback, runs the
              real ArcGIS query)
          -> mcp_orchestrator (calls RAG / email / outlook domain agents
              as needed, may reference esri_Arcgis_agent's result)
          -> formatter_agent (output_schema enforced, no tools)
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
from app.llm.prompt import QUERY_AGENT_SYSTEM_PROMPT, ANSWER_PROMPT, RESPONSE_FORMAT
from app.llm.esri_client import EsriClient
from app.config import get_settings
from app.model import AgentResponse, LayerQueryResponse
from app.llm.esri_agent import build_esri_arcgis_agent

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


def build_lemur_esri_agent(model: LiteLlm) -> LlmAgent:
    """Validated ArcGIS agent: tool-calling loop for layer/field discovery,
    then after_model_callback extracts/validates/normalizes the model's final
    query spec and executes it against the real FeatureServer. Runs as its
    own top-level stage in build_root_agent's SequentialAgent, before
    mcp_orchestrator - not as one of mcp_orchestrator's tools. The result
    the next stage sees is the actual feature data - see esri_agent.py for
    the validation/execution steps."""
    return build_esri_arcgis_agent(model=model, settings=get_settings())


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


def build_mcp_orchestrator(config_path: str | Path, model: LiteLlm) -> LlmAgent:
    """Domain-agent orchestrator. Deliberately does NOT include esri_Arcgis_agent
    as a tool - esri_Arcgis_agent is its own top-level pipeline stage that
    always runs before this agent (see build_root_agent), so its result is
    already present in the conversation/session state by the time this agent
    runs. This agent only chains the *other* domain agents (RAG, email,
    Outlook, etc.), optionally forwarding the ArcGIS result into one of them."""
    domain_agents = build_domain_agents(config_path, model)
    return LlmAgent(
        model=model,
        name="mcp_orchestrator",
        description=(
            "Coordinates MCP domain tools (RAG/knowledge base, email, "
            "Outlook, etc.) and, when needed, forwards ArcGIS results that "
            "were already produced earlier in this turn."
        ),
        instruction=(
            "esri_Arcgis_agent already ran before you. Its result - the "
            "real ArcGIS feature data, or an error - is already present "
            "earlier in this conversation (also in state['esri_query_result']). "
            "You have no ArcGIS tool yourself; do not attempt to query ArcGIS.\n\n"
            "You have one tool per remaining MCP domain (RAG/knowledge base, "
            "email, Outlook, etc). Call only the ones this request actually "
            "needs - do not call every tool by default.\n\n"
            "When the request needs the ArcGIS result delivered somewhere "
            "(e.g. emailed), pass it into that tool's message body verbatim "
            "- keep the data exact, don't summarize away fields the user "
            "explicitly asked for.\n\n"
            "Track which domain agents you actually used - the formatter "
            "step needs that list to report back to the user."
        ),
        tools=[AgentTool(agent=agent) for agent in domain_agents.values()],
    )


def build_root_agent(config_path: str | Path, model: LiteLlm, output_schema) -> SequentialAgent:
    """
    Top-level pipeline - three fixed stages, always in this order:

        esri_Arcgis_agent -> mcp_orchestrator -> formatter_agent

    esri_Arcgis_agent is its own top-level stage, NOT a tool inside
    mcp_orchestrator. It always runs first, for every request. Its
    instruction/callback (see esri_agent.py) should short-circuit quickly
    (no tool calls) when a request clearly doesn't need ArcGIS data, since
    this stage is now unconditional rather than orchestrator-selected.

    mcp_orchestrator runs second, sees esri_Arcgis_agent's result already in
    the conversation/session state, and decides which remaining domain
    agents (RAG, email, Outlook, etc.) - if any - are needed, optionally
    forwarding the ArcGIS result into one of them.

    formatter_agent always runs last (output_schema enforced, no tools) to
    produce the final schema-validated response.

    output_schema: your ArcgisQueryResponse Pydantic model from main.py.
    """
    esri_agent = build_lemur_esri_agent(model=model)
    mcp_orchestrator = build_mcp_orchestrator(config_path, model)
    formatter_agent = LlmAgent(
        model=model,
        name="formatter_agent",
        instruction=ANSWER_PROMPT,
        output_schema=output_schema,  # no tools/sub_agents alongside this
    )
    return SequentialAgent(
        name="root_pipeline",
        sub_agents=[esri_agent, mcp_orchestrator, formatter_agent],
    )