
def warn(*args, **kwargs):
    pass
from asyncio import CancelledError
from contextlib import AsyncExitStack
import json
import warnings

from pathlib import Path
from fastapi.encoders import jsonable_encoder

from app.model import MCPConfig

warnings.warn = warn
warnings.filterwarnings('ignore')

from typing import Any, Dict, List, TypedDict
import os
from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp.client.stdio import stdio_client
from mcp.client.sse import sse_client
import mcp_types as types
from threading import Lock
load_dotenv()
    
CONFIG_LOCK = Lock()
class OpenAiMCPClient():
    def __init__(self, config_path: str | Path):
        self.config_path = Path(config_path)
        self.available_tools: List[dict[str, Any]] = [] # new
        self.tool_to_session: dict[str, ClientSession] = {}
        # self._resources = AsyncExitStack()
        self._server_resources: dict[
            str,
            AsyncExitStack
        ] = {}
        self.connected_servers: list[str] = []
        self.unreachable_servers: list[dict[str, Any]] = []
        self.instructions_by_server: dict[str, str] = {}

    
    async def read_and_run(self) -> dict[str, Any]:
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        return await self.run_all_servers(config)

    async def run_all_servers(self, config: dict[str, Any]) -> dict[str, Any]:
        """Connect to configured servers and return their OpenAI tool definitions."""
        
        # Reset state tracking arrays for a fresh run if needed
        self.available_tools = []
        self.unreachable_servers = []
        self.connected_servers = []

        for server_name, server_config in config.get("mcp_servers", {}).items():
            # 1. Capture the return value from the server initialization
            result = await self.run_single_server(
                server_name=server_name, 
                single_config=MCPConfig(**server_config)
            )

            # 2. Check if the result is a list (meaning an error occurred)
            if isinstance(result, dict):
                # The server failed, and the error was already captured inside run_single_server
                print(f"Skipping processing for failed server: {server_name}")
                continue

            # 3. If it is a tuple, unpack it safely for success logic
            openai_tools, instructions = result
            
            # Register the tool and session mapping globally here
            # tool_name = openai_tool["function"]["name"]
            self.available_tools.extend(openai_tools)
            # self.tool_to_session[tool_name] = session
            self.instructions_by_server[server_name] = instructions

        return {
            "tools": self.available_tools,
            "instructions": self.instructions_by_server,
            "connected_servers": self.connected_servers,
            "unreachable_servers": self.unreachable_servers
        }

    
    async def run_single_server(self, server_name: str, single_config: MCPConfig) -> tuple[list[dict[str, Any]], str] | dict[str, str]:
            try:
                server_type = single_config.type
                open_ai_tools: list[dict[str, Any]] = []
                if server_type not in ("http", "stdio"):
                    raise ValueError(f"Invalid MCP configuration for {server_name}")
                if server_type == "http":
                    url = single_config.url
                    mode = single_config.mode
                    session, tools_result, instructions = await self.connect(server_name=server_name, url=url, mode=mode)
                elif server_type == "stdio":
                    session, tools_result, instructions = await self.connect(server_name=server_name, url=None, 
                                                                             mode=server_type, server_config=single_config)
                if not tools_result.tools:
                    raise RuntimeError(
                        f"No tools found for server '{server_name}'"
                    )
                for tool in tools_result.tools:
                    openai_tool = self.mcp_tools_to_openai([tool])[0]
                    tool_name = openai_tool["function"]["name"]
                    if tool_name in self.tool_to_session:
                        raise ValueError(f"Duplicate MCP tool name: {tool_name}")
                    open_ai_tools.append(openai_tool)
                    # self.available_tools.append(openai_tool)
                    self.tool_to_session[tool_name] = session
                self.connected_servers.append(server_name)
                print(f"Connected to {server_name}: {len(tools_result.tools)} tools")
                return open_ai_tools, instructions or ""
            except CancelledError as exc:
                error_message = str(exc)
                print(f"[MCP UNREACHABLE] "f"{server_name}: {error_message}")
                self.unreachable_servers.append({
                        "server": server_name,
                        "error": error_message
                    })
                return {
                        "server": server_name,
                        "error": error_message
                    }
            except Exception as exc:
                error_message = (
                    f"{type(exc).__name__}: {str(exc)}"
                )

                print(
                    f"[MCP UNREACHABLE] "
                    f"{server_name}: "
                    f"{error_message}"
                )

                self.unreachable_servers.append(
                    {
                        "server": server_name,
                        "error": error_message
                    }
                )
                return {
                        "server": server_name,
                        "error": error_message
                    }

    async def add_mcp_servers(self, incoming_config: dict[str, MCPConfig]) -> dict[str, str]:
        """
        Accepts a dictionary mapping server names to validated MCPConfig models,
        and saves them safely to the shared JSON file.
        """
        # 1. Acquire lock so only one thread modifies the file at a time
        with CONFIG_LOCK:
            try:
                if self.config_path.exists() and self.config_path.stat().st_size > 0:
                    file_data = json.loads(self.config_path.read_text(encoding="utf-8"))
                else:
                    file_data = {"mcp_servers": {}}
            except (FileNotFoundError, json.JSONDecodeError):
                file_data = {"mcp_servers": {}}

            if "mcp_servers" not in file_data:
                file_data["mcp_servers"] = {}

            # 2. Extract and merge the validated data into the file structure
            tools_added: list[dict[str, Any]] = []
            server_names: list[str] = []
            server_instructions: dict[str, str] = {}
            unreachable: list[dict[str, str]] = []
            for server_name, server_details in incoming_config.items():
                # .model_dump(exclude_none=True) drops keys that were not provided
                file_data["mcp_servers"][server_name] = server_details.model_dump(
                    exclude_none=True
                )
                result = await self.run_single_server(
                server_name=server_name, 
                single_config=server_details)
            
                if isinstance(result, dict):
                    # The server failed, and the error was already captured inside run_single_server
                    print(f"Skipping processing for failed server: {server_name}")
                    unreachable.append(result)
                    continue

                # 3. If it is a tuple, unpack it safely for success logic
                openai_tool, instructions = result
                
                # Register the tool and session mapping globally here
                server_names.append(server_name)
                self.available_tools.extend(openai_tool)
                tools_added.extend(openai_tool)
                self.instructions_by_server[server_name] = instructions
                server_instructions[server_name] = instructions
                
            # 3. Perform an atomic swap to protect against partial/failed writes
            temp_path = self.config_path.with_suffix(".tmp")
            try:
                updated_string = json.dumps(file_data, indent=4, ensure_ascii=False)
                temp_path.write_text(updated_string, encoding="utf-8")
                temp_path.replace(self.config_path)
            except Exception as e:
                if temp_path.exists():
                    temp_path.unlink()
                return {"error": f"Failed to save configuration: {str(e)}"}

        return {"message": "Servers updated successfully", "tools": tools_added,
            "instructions": server_instructions,
            "connected_servers": server_names,
            "unreachable_servers": unreachable}     
        

    async def connect(self, server_name: str, url: str | None, mode: str, server_config: MCPConfig | None = None) -> tuple[ClientSession, types.ListToolsResult, str]:
        resources = AsyncExitStack()
        try:
            if mode == "sse":
                read_stream, write_stream = await resources.enter_async_context(sse_client(url, timeout=60.0))
            elif mode == 'streamable':
                read_stream, write_stream = await resources.enter_async_context(streamable_http_client(url))
            elif mode == 'stdio' and server_config != None:
                # server_params = StdioServerParameters(**server_config)
                server_params = StdioServerParameters(
                    command=server_config.command,
                    args=server_config.args,
                    env=server_config.env
                )
                read_stream, write_stream = await resources.enter_async_context(stdio_client(server_params))
            else:
                raise ValueError(f"Unsupported MCP transport mode: {mode}")
            session = await resources.enter_async_context(ClientSession(read_stream, write_stream))
            initialize_result = await session.initialize()
            self._server_resources[server_name] = resources
            return session, await session.list_tools(), initialize_result.instructions or ""
        except BaseException:

        # Critical:
        # close failed transport immediately
        # in the same task where it was created
            try:

                await resources.aclose()

            except BaseException as cleanup_error:

                print(
                    f"Failed to cleanup MCP server "
                    f"{server_name}: "
                    f"{cleanup_error}"
                )

            raise
    
    # async def connect_to_stdio(self, server_config: dict) -> tuple[ClientSession, types.ListToolsResult, str]:
    #     server_params = StdioServerParameters(**server_config)
    #     read_stream, write_stream = await self._resources.enter_async_context(stdio_client(server_params))
    #     session = await self._resources.enter_async_context(ClientSession(read_stream, write_stream))
    #     initialize_result = await session.initialize()
    #     return session, await session.list_tools(), initialize_result.instructions or ""

    async def call_func(self, name: str, parameters: dict[str, Any]) -> list[Any]:
        """Call OpenAI-style function calls: {name: ..., parameters: {...}}."""
        results = []
        session = self.tool_to_session.get(name)
        if not session:
            raise ValueError(f"Unknown MCP tool: {name}")
        raw_results = await session.call_tool(name, arguments=parameters)
        results.append(jsonable_encoder(raw_results))
        return results

    # async def close(self) -> None:
    #     """Close sessions and network transports after all tool calls are complete."""
    #     await self._resources.aclose()
    async def close(self) -> None:
        for server_name, resources in (self._server_resources.items()):
            try:
                await resources.aclose()
                print(f"Closed MCP server: {server_name}")
            except Exception as exc:
                print(f"Error closing MCP server {server_name}: {exc}")
        self._server_resources.clear()
        
    @staticmethod
    def mcp_tools_to_openai(tools: list[types.Tool]) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.input_schema,
        }} for tool in tools]
    