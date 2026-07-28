import json

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import asynccontextmanager
from fastapi.responses import JSONResponse
from langchain_core.messages import HumanMessage

from app.config import get_settings
from app.llm.prompts import RESPONSE_FORMAT
from app.model import MCPConfig, UserQuery
from app.llm.mcp_orchestrator_graph import MCPOrchestrator

CONFIG_PATH = get_settings().mcp_config_path


@asynccontextmanager
async def lifespan(app: FastAPI):
    orchestrator = MCPOrchestrator(
        get_settings(),
        config_path=CONFIG_PATH,
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "MCP_orchestrator",
                "strict": False,
                "schema": RESPONSE_FORMAT,
            },
        },
    )

    app.state.orchestrator = orchestrator
    app.state.mcp_results = await orchestrator.initialize()
    app.state.graph = orchestrator.build_graph()

    print("Connected MCP servers: ", app.state.mcp_results["connected_servers"])
    print("Unreachable MCP servers: ", app.state.mcp_results["unreachable_servers"])
    try:
        yield
    finally:
        await orchestrator.mcp_client.close()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def root():
    return app.state.mcp_results


@app.post("/server/add")
async def add_server(server_config: dict[str, MCPConfig]):
    response = await app.state.orchestrator.refresh_after_add(server_config)
    if "error" in response:
        raise HTTPException(status_code=500, detail=response["error"])
    # keep the root/status snapshot in sync with the live client state
    app.state.mcp_results["connected_servers"] = list(
        set(app.state.mcp_results["connected_servers"]) | set(response.get("connected_servers", []))
    )
    app.state.mcp_results["unreachable_servers"].extend(response.get("unreachable_servers", []))
    return JSONResponse(status_code=200, content=response)


async def _run_query(query: str) -> dict:
    result = await app.state.graph.ainvoke(
        {"messages": [HumanMessage(content=query)]}
    )
    answer_text = result["messages"][-1].content
    return json.loads(answer_text)


@app.post("/user_query")
async def handle_user_query(user_query: UserQuery):
    return JSONResponse(status_code=200, content=await _run_query(user_query.query))


@app.get("/chat")
async def handle_chat_query(user_query: str):
    return JSONResponse(status_code=200, content=await _run_query(user_query))