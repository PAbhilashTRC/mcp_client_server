
import operator
from typing import Any, List, Annotated
from pydantic import BaseModel, Field
from langgraph.types import Send
from typing_extensions import TypedDict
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

# Schema for structured output to use in planning
class Section(BaseModel):
    name: str = Field(
        description="Name for this section of the report.",
    )
    description: str = Field(
        description="Brief overview of the main topics and concepts to be covered in this section.",
    )
class Sections(BaseModel):
    sections: List[Section] = Field(
        description="Sections of the report.",
    )

    # Graph state
class State(TypedDict):
    topic: str  # Report topic
    sections: list[Section]  # List of report sections
    completed_sections: Annotated[
        list, operator.add
    ]  # All workers write to this key in parallel
    final_report: str  # Final report


# Worker state
class WorkerState(TypedDict):
    section: Section
    completed_sections: Annotated[list, operator.add]
    