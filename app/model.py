
from typing import Any, Union

from pydantic import BaseModel, ConfigDict

from typing import Any
from pydantic import BaseModel, ConfigDict, Field

from typing import Any
from pydantic import BaseModel, ConfigDict, Field

# 1. We define a safe structural wrapper for arbitrary JSON structures 
# that forces Azure OpenAI to accept it as an explicitly bounded object.
class StrictDictionary(BaseModel):
    model_config = ConfigDict(extra="forbid")  # Mandatory for Azure OpenAI
    
    # We allow the model to pass unstructured payload keys inside,
    # but the schema object itself satisfies Azure's constraint rules.
    key: str = Field(description="The unique descriptor or parameter name.")
    value: str | int | float | bool | list[str] = Field(description="The parameter value or data payload.")

class Layouts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    
    type: str = Field(
        description="The component type name to render on the frontend UI (e.g., 'table', 'chart')."
    )
    
    # FIX: Swapped generic dict[str, Any] to a strict layout object array or bounded object
    data: list[StrictDictionary] = Field(
        description="List of key-value parameter pairs required to populate this UI layout component."
    )
    
    # FIX: Cleaned up optionals and forced strict schema mapping
    actions: list[StrictDictionary] | None = Field(
        default=None, 
        description="Optional interactive actions or event routes triggered by clicking this element."
    )

class AnswerWithTools(BaseModel):
    model_config = ConfigDict(extra="forbid")
    
    natural_answer: str = Field(
        description="The markdown-formatted conversational answer meant to be read directly by the human user."
    )
    tools_used: list[str] = Field(
        description="A list of the names of the backend tools or agents invoked during this execution step."
    )
    layouts: list[Layouts] | None = Field(
        default=None, 
        description="Optional list of UI structural layout changes if the query requires modifying the screen display."
    )

class DetailOnly(BaseModel):
    model_config = ConfigDict(extra="forbid")
    
    detail: str = Field(
        description="A simple error, clarification, or fallback message when full tool execution is not possible."
    )

class ArcgisQueryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    
    item: AnswerWithTools | DetailOnly = Field(
        description="The wrapped response object. Contains either a complete structural tool answer OR a detail-only fallback message."
    )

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