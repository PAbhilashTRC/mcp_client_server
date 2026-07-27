
from typing import Any
from pydantic import BaseModel, Field
class AgentStep(BaseModel):
    tool_name: str
    arguments: dict[str, Any]
    result: dict[str, Any]

class MCPConfig(BaseModel):
    type: str
    url: str | None = None
    mode: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None


class UserQuery(BaseModel):
    query: str