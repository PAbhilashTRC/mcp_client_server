"""
ADK LlmAgent for ArcGIS/Esri, converted from the raw OpenAI pipeline in
esri_client.py's caller (create_query -> validate -> normalize -> run_query
-> generate_natural_answer).

Design:
- The agent's `tools` are the same metadata tools your raw pipeline exposed
  to the model (get_service_layers, get_layer_schema, get_field_domain,
  geocode_address). ADK's LlmAgent already runs the tool-calling loop for
  these, so there's no need to reimplement `complete_with_tools` by hand.
- We do NOT set `output_schema` on this agent - ADK disables tool use when
  output_schema is set (and the workaround it injects is unreliable with
  LiteLlm-backed models). Instead, QUERY_AGENT_SYSTEM_PROMPT still instructs
  the model to end with the RESPONSE_FORMAT-shaped JSON, same as your raw
  pipeline's system prompt did.
- `after_model_callback` fires after every model turn *inside* this agent.
  Turns that are tool calls are passed through untouched. The one turn with
  no function_call (the model's final JSON) is where this callback:
      1. extracts + parses the JSON               (_extract_json_object)
      2. validates it against AgentResponse         (pydantic, strict)
      3. normalizes url_path/params                 (_normalize_generated_query)
      4. executes the real ArcGIS /query call       (esri_client.run_query)
      5. stores the real result in session state     (for other agents/logic)
      6. rewrites the agent's visible output to the *real* result payload,
         so whatever calls this agent (task_orchestrator, another agent,
         etc.) receives actual feature data - not a query spec, and not
         raw unvalidated model text.

This mirrors your raw workflow's steps exactly:
    create_query() -> validate/normalize -> esri_client.run_query()
just slotted into ADK's tool-agent lifecycle instead of a manual function.

`generate_natural_answer` is intentionally NOT done here - that's the next
agent's job (task_orchestrator deciding what to do with the results, or
layout_agent producing the final formatted answer), per your SequentialAgent
design in adk_orchestrator.py.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from app.llm.esri_client import EsriClient
from app.llm.prompt import QUERY_AGENT_SYSTEM_PROMPT
from app.config import Settings
from app.model import ErrorDetail, LayerQuery


# ---------------------------------------------------------------------------
# Steps 1-3 from your raw pipeline: extract, validate, normalize.
# Copied over near-verbatim from esri_client.py's caller; only change is
# `settings` is now passed explicitly instead of read off self.
# ---------------------------------------------------------------------------

def _extract_json_object(raw_content: str) -> dict[str, Any]:
    cleaned = raw_content.strip()
    cleaned = cleaned.replace("```json", "").replace("```", "").strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"Expected JSON object from model, received: {raw_content}")
    return json.loads(cleaned[start : end + 1])


def _normalize_generated_query(query_data: dict[str, Any], settings: Settings) -> dict[str, Any]:
    url_path = str(query_data.get("url_path", "")).strip()
    if not url_path:
        raise ValueError("The model did not return a url_path")

    if url_path.startswith(settings.esri_feature_server_url):
        url_path = url_path.replace(settings.esri_feature_server_url, "", 1)

    if not url_path.startswith("/"):
        url_path = f"/{url_path}"

    if not url_path.endswith("/query"):
        raise ValueError(f"Only /query endpoints are allowed. Received: {url_path}")

    params = dict(query_data.get("params", {}))
    params.setdefault("f", "json")

    if not params.get("returnCountOnly"):
        params.setdefault("resultRecordCount", settings.default_result_record_count)
        params.setdefault("outFields", "*")

    if params.get("returnGeometry"):
        params.setdefault("outSR", 4326)

    return {
        "layer_id": int(query_data["layer_id"]),
        "layer_name": str(query_data.get("layer_name", "")),
        "url_path": url_path,
        "params": params,
        "reasoning_summary": str(query_data.get("reasoning_summary", "")),
        "assumptions": list(query_data.get("assumptions", [])),
    }


def _error_response(callback_context: CallbackContext, message: str) -> LlmResponse:
    callback_context.state["esri_query_error"] = message
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part(text=json.dumps({"error": message}))],
        )
    )


# ---------------------------------------------------------------------------
# Step 4-5 from your raw pipeline: validate -> run_query -> store result.
# Implemented as after_model_callback so it only fires on the model's final
# (non tool-call) turn.
# ---------------------------------------------------------------------------

def build_esri_validation_callback(esri_client: EsriClient, settings: Settings):
    def after_model_callback(
        callback_context: CallbackContext, llm_response: LlmResponse
    ) -> Optional[LlmResponse]:
        if llm_response.content is None:
            return None

        parts = llm_response.content.parts or []

        # Tool-call turns: let ADK's normal flow execute the tool. Only the
        # model's final text turn (the query spec) should be intercepted.
        if any(getattr(part, "function_call", None) for part in parts):
            return None

        raw_text = "".join(part.text or "" for part in parts)
        if not raw_text.strip():
            return None

        # 1-2: extract + validate against the RESPONSE_FORMAT schema.
        try:
            query_data = _extract_json_object(raw_text)
            parsed = LayerQuery.model_validate({"item": query_data})
        except Exception as exc:
            return _error_response(callback_context, str(exc))

        if isinstance(parsed.item, ErrorDetail):
            return _error_response(callback_context, parsed.item.detail)

        # 3-4: normalize, then execute the real ArcGIS /query call.
        try:
            normalized = _normalize_generated_query(parsed.item.model_dump(), settings)
            query_results = esri_client.run_query(
                url_path=normalized["url_path"],
                params=normalized["params"],
            )
        except Exception as exc:
            return _error_response(callback_context, str(exc))

        # 5: store + surface the *real* result, not the query spec.
        payload = {
            "layer_id": normalized["layer_id"],
            "layer_name": normalized["layer_name"],
            "reasoning_summary": normalized["reasoning_summary"],
            "assumptions": normalized["assumptions"],
            "query_params": normalized["params"],
            "results": query_results,
        }
        callback_context.state["esri_query_result"] = payload

        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part(text=json.dumps(payload))],
            )
        )

    return after_model_callback


# ---------------------------------------------------------------------------
# Agent factory - drop-in replacement for build_lemur_esri_agent.
# ---------------------------------------------------------------------------

def build_esri_arcgis_agent(model: LiteLlm, settings: Settings) -> LlmAgent:
    esri_client = EsriClient(settings)
    return LlmAgent(
        model=model,
        name="esri_Arcgis_agent",
        description=(
            "Answers questions about ArcGIS/Esri assets. Decides the correct "
            "layer/query, runs it against the live FeatureServer, and returns "
            "the actual feature results - call this whenever the request "
            "needs asset data, counts, locations, or attributes from GIS."
        ),
        instruction=QUERY_AGENT_SYSTEM_PROMPT.format(default_result_record_count= settings.default_result_record_count),
        tools=[
            esri_client.get_service_layers,
            esri_client.get_layer_schema,
            esri_client.get_field_domain,
            esri_client.geocode_address,
        ],
        after_model_callback=build_esri_validation_callback(esri_client, settings),
        output_key="esri_agent_output",
    )