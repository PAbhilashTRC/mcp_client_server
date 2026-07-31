
from typing import Any, List, Literal, Optional, Union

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

"""
Pydantic models equivalent to the OpenAI RESPONSE_FORMAT JSON schema,
adapted for use as a structured output_schema in a Google ADK Agent.

Usage with ADK:

    from google.adk.agents import Agent
    from query_response_models import AgentResponse

    agent = Agent(
        name="arcgis_query_agent",
        model="gemini-2.5-flash",
        instruction="...",
        output_schema=AgentResponse,   # ADK will validate/parse the model output against this
    )
"""

class QueryParams(BaseModel):
    """Mirrors the 'params' object in the original schema."""
    where: Optional[str] = None
    fullText: Optional[str] = None
    objectIds: Optional[str] = None
    outFields: Optional[str] = None
    inSR: Optional[str] = None
    defaultSR: Optional[str] = None
    f: Optional[Literal["json", "pjson"]] = None
    returnGeometry: bool
    maxAllowableOffset: Optional[str] = None
    geometryPrecision: Optional[str] = None
    resultRecordCount: Optional[int] = None
    geometry: Optional[str] = None
    geometryType: Optional[
        Literal[
            "esriGeometryPoint",
            "esriGeometryMultipoint",
            "esriGeometryPolyline",
            "esriGeometryPolygon",
            "esriGeometryEnvelope",
        ]
    ] = None
    spatialRel: Optional[
        Literal[
            "esriSpatialRelIntersects",
            "esriSpatialRelContains",
            "esriSpatialRelCrosses",
            "esriSpatialRelEnvelopeIntersects",
            "esriSpatialRelIndexIntersects",
            "esriSpatialRelOverlaps",
            "esriSpatialRelTouches",
            "esriSpatialRelWithin",
            "esriSpatialRelRelation",
        ]
    ] = None
    distance: Optional[float] = None
    units: Optional[
        Literal[
            "esriSRUnit_Foot",
            "esriSRUnit_Meter",
            "esriSRUnit_Kilometer",
            "esriSRUnit_StatuteMile",
            "esriSRUnit_NauticalMile",
            "esriSRUnit_USNauticalMile",
        ]
    ] = None
    relationParam: Optional[str] = None
    outSR: Optional[str] = None
    havingClause: Optional[str] = None
    gdbVersion: Optional[str] = None
    historicMoment: Optional[int] = Field(
        default=None, description="Epoch timestamp in milliseconds"
    )
    time: Optional[str] = Field(
        default=None, description="Time instant or time extent string/range"
    )
    multipatchOption: Optional[
        Literal["xyFootprint", "stripMaterials", "embedMaterials", "externalizeTextures"]
    ] = None
    returnDistinctValues: bool
    returnExtentOnly: bool
    returnCountOnly: bool
    returnIdsOnly: bool
    returnZ: bool
    returnM: bool


class LayerQueryItem(BaseModel):
    """Successful result branch — mirrors the first 'anyOf' option."""

    layer_id: int
    layer_name: str
    url_path: str = Field(description="Relative path, e.g., /1/query")
    params: QueryParams
    reasoning_summary: str
    assumptions: List[str]
    layouts: Layouts
    tools_used: list[str] = Field(
            description="A list of the names of the backend tools or agents invoked during this execution step."
        )

class LayerQuery(BaseModel):
    layer_id: int
    layer_name: str
    url_path: str = Field(description="Relative path, e.g., /1/query")
    params: QueryParams

class ErrorDetail(BaseModel):
    """Error branch — mirrors the second 'anyOf' option."""

    detail: str

class LayerQueryResponse(BaseModel):
    item: Union[LayerQuery, ErrorDetail]
class AgentResponse(BaseModel):
    """Top-level response object — mirrors the root schema's 'item' wrapper."""

    item: Union[LayerQueryItem, ErrorDetail]

class MCPConfig(BaseModel):
    type: str
    url: str | None = None
    mode: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None

class AgentStep(BaseModel):
    tool_name: str
    arguments: dict[str, Any]
    result: dict[str, Any]

class UserQuery(BaseModel):
    query: str