import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk.models.lite_llm import LiteLlm
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from app.config import get_settings
from app.llm.adk_orchestrator import build_root_agent
from app.model import MCPConfig, UserQuery, ArcgisQueryResponse

CONFIG_PATH = Path(get_settings().mcp_config_path)
MODEL = LiteLlm(model=f"azure/{get_settings().azure_openai_deployment}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.session_service = InMemorySessionService()
    app.state.runner = Runner(
        app_name="mcp_orchestrator",
        agent=build_root_agent(CONFIG_PATH, MODEL, ArcgisQueryResponse),
        session_service=app.state.session_service,
    )
    yield


app = FastAPI(lifespan=lifespan)


async def _run_query(query: str, user_id: str = "default") -> dict:
    session = await app.state.session_service.create_session(
        app_name="mcp_orchestrator", user_id=user_id
    )
    content = types.Content(role="user", parts=[types.Part(text=query)])

    final_text = None
    async for event in app.state.runner.run_async(
        user_id=user_id, session_id=session.id, new_message=content
    ):
        if event.is_final_response() and event.content and event.content.parts:
            final_text = event.content.parts[0].text

    if final_text is None:
        raise HTTPException(status_code=502, detail="Agent produced no final response")

    # formatter_agent's output_schema means this should already be
    # schema-conformant JSON text - parse it so /user_query and /chat
    # return real JSON rather than a JSON-encoded string.
    return ArcgisQueryResponse.model_validate_json(final_text).model_dump()


@app.get("/")
async def root():
    return {"app": "mcp_orchestrator", "config_path": str(CONFIG_PATH)}


@app.post("/server/add")
async def add_server(server_config: dict[str, MCPConfig]):
    """
    Merges new servers into mcp_config.json, then rebuilds the agent so the
    new server gets its own sub-agent + McpToolset.

    Note: unlike the LangGraph version's add_mcp_servers, this does not
    eagerly connect to verify reachability - McpToolset connects lazily
    the first time a tool on it is actually invoked. If you need an
    immediate "connected/unreachable" report, keep a lightweight
    OpenAiMCPClient.run_single_server probe here purely for validation
    before writing to the config file.
    """
    try:
        existing = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {"mcp_servers": {}}
        existing.setdefault("mcp_servers", {})
        for name, cfg in server_config.items():
            existing["mcp_servers"][name] = cfg.model_dump(exclude_none=True)
        CONFIG_PATH.write_text(json.dumps(existing, indent=4), encoding="utf-8")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save configuration: {exc}")

    app.state.runner = Runner(
        app_name="mcp_orchestrator",
        agent=build_root_agent(CONFIG_PATH, MODEL, ArcgisQueryResponse),
        session_service=app.state.session_service,
    )
    return JSONResponse(status_code=200, content={"message": "Servers updated successfully"})


@app.post("/user_query")
async def handle_user_query(user_query: UserQuery):
    return JSONResponse(status_code=200, content=await _run_query(user_query.query))


@app.get("/chat")
async def handle_chat_query(user_query: str, user_id: str = "default"):
    return JSONResponse(status_code=200, content=await _run_query(user_query, user_id))