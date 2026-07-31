# MCP Agent Orchestrator (Google ADK)

A **Google Agent Development Kit (ADK)** application, built with **FastAPI**, that answers user requests by running a fixed three-stage agent pipeline: an ArcGIS/Esri agent, an MCP domain-agent orchestrator, and a final response formatter.

---

# Workflow

Every request goes through the same three stages, in this order:

![alt text](esri_first_then_mcp_orchestrator_pipeline.png)

```text
                     FastAPI Server
                           │
                           ▼
              User Request to REST API (/user_query)
                           │
                           ▼
                  esri_Arcgis_agent (LlmAgent)
       discovers layers/fields, geocodes addresses,
       builds + validates a query, runs it against
       the live ArcGIS FeatureServer
                           │
                real feature results (or "not applicable")
                           ▼
                   mcp_orchestrator (LlmAgent)
       calls only the MCP domain agents this request
       needs (RAG, email, Outlook, etc.), optionally
       forwarding the ArcGIS result into one of them
                           │
                           ▼
                   formatter_agent (LlmAgent)
       output_schema enforced, no tools - produces the
       final structured, schema-validated response
                           │
                           ▼
                     API Response
```

**Stage 1 - `esri_Arcgis_agent`**
Runs first, for every request. It has its own tools (layer discovery, field/domain lookup, geocoding) and uses them to decide which ArcGIS layer and query parameters answer the request. Once it produces a final query spec, an `after_model_callback` extracts and validates that spec against a Pydantic schema, normalizes it, and executes the real `/query` call against the ArcGIS FeatureServer - so the next stage receives actual feature data, not just a query description.

**Stage 2 - `mcp_orchestrator`**
Runs second and sees stage 1's result already in the conversation/session state. It has one tool per configured MCP server (e.g. RAG, email, Outlook) and calls only the ones the request actually needs. If the request asks for the ArcGIS data to be delivered somewhere (e.g. emailed), it forwards that data into the relevant tool call.

**Stage 3 - `formatter_agent`**
Runs last, has no tools, and has `output_schema` set - so its output is always a structured, schema-validated response, regardless of how many (or how few) tools the earlier stages used.

---

# Folder Structure

```text
mcp_client/
│
├── app/
│   ├── llm/
│   │   ├── prompt.py              # QUERY_AGENT_SYSTEM_PROMPT, ANSWER_PROMPT
│   │   ├── esri_client.py         # EsriClient: layer/field/domain/geocode tools + run_query
│   │   └── esri_agent.py          # build_esri_arcgis_agent + validation/execution callback
│   │
│   ├── mcp_client/
│   │   ├── mcp_client.py
│   │   └── mcp_config.json
│   │
│   ├── model.py                   # AgentResponse / LayerQueryResponse (Pydantic)
│   ├── adk_orchestrator.py        # build_lemur_esri_agent, build_domain_agents,
│   │                               # build_mcp_orchestrator, build_root_agent
│   ├── config.py
│   └── main.py
│
├── .env
├── requirements.txt
└── README.md
```

---

# Prerequisites

* Python 3.10+
* FastAPI 0.115.0
* Uvicorn 0.29.0
* MCP Python SDK 2.0.0b1
* Google Agent Development Kit (`google-adk`)
* LiteLLM (backs the `LiteLlm` model wrapper used for Azure OpenAI)
* Pydantic v2
* An Azure OpenAI deployment with tool/function-calling support
* Access to one or more MCP servers, and to an ArcGIS FeatureServer

---

# Quick Start

## 1. Clone the repository

```bash
git clone https://github.com/PAbhilashTRC/mcp_client_server.git

cd mcp_client_server
```

## 2. Create a virtual environment

Windows

```powershell
python -m venv .venv

.venv\Scripts\Activate.ps1
```

Linux/macOS

```bash
python -m venv .venv

source .venv/bin/activate
```

## 3. Install dependencies

```bash
pip install -r requirements.txt
```

## 4. Configure Environment Variables

Add a `.env` file with:

```
AZURE_OPENAI_API_KEY=...
AZURE_OPENAI_ENDPOINT=...
AZURE_OPENAI_DEPLOYMENT=...
AZURE_OPENAI_API_VERSION=...
MCP_CONFIG=./app/mcp_client/mcp_config.json

# Read internally by LiteLlm (google.adk.models.lite_llm) for the
# "azure/<deployment-name>" model string - keep in sync with the vars above
AZURE_API_KEY=...
AZURE_API_BASE=...
AZURE_API_VERSION=...

# ArcGIS
ESRI_FEATURE_SERVER_URL=...
ESRI_GEOCODE_URL=...
```

---

# MCP Configuration File

`mcp_orchestrator` builds one domain agent per entry in this file - the ArcGIS agent is not part of it and is configured separately.

```json
{
    "mcp_servers": {
        "RAG": {
            "url": "http://localhost:8200/fieldOn_rag/mcp",
            "type": "http",
            "mode": "streamable"
        },
        "outlook": {
            "command": "python",
            "args": ["-m", "outlook_mcp_server"],
            "type": "stdio"
        }
    }
}
```

---

# Supported Transports

## STDIO

For local MCP servers launched as child processes.

```json
{
  "type": "stdio",
  "command": "python",
  "args": ["-m", "gmail_mcp"]
}
```

## Streamable HTTP

For remote MCP servers over HTTP.

```json
{
  "type": "http",
  "mode": "streamable",
  "url": "https://example.com/mcp"
}
```

---

# Running the FastAPI Server

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

```
Application
http://localhost:8000
```

---

# API Endpoints

| Method | Endpoint      | Description                                                                                             |
| ------ | ------------- | --------------------------------------------------------------------------------------------------------- |
| POST   | `/user_query` | Runs the request through `esri_Arcgis_agent` -> `mcp_orchestrator` -> `formatter_agent` and returns the final structured response. |

---

# Limitations

* **`esri_Arcgis_agent` runs on every request, unconditionally.** It's a fixed pipeline stage, not something `mcp_orchestrator` opts into - so even a request with no ArcGIS relevance still passes through this stage. Its prompt should recognize clearly irrelevant requests and return quickly without running its discovery tools, but there is still at least one extra LLM call per request.
* **ADK disables tool use on any agent that sets `output_schema` directly.** This is why ArcGIS query validation happens inside an `after_model_callback` on `esri_Arcgis_agent` rather than via `output_schema` on that agent itself. Only `formatter_agent` (which has no tools) uses `output_schema` directly.
* **Only `/query` endpoints are executed.** Any other generated `url_path` is rejected during normalization, by design.
* MCP servers must be reachable and correctly configured; authentication depends on what each target MCP server supports.
* Tool and agent names must be unique across connected servers to avoid conflicts.
* An invalid MCP configuration file prevents successful startup.
* `mcp_orchestrator` has no ArcGIS tool of its own - it can only reference the result `esri_Arcgis_agent` already produced earlier in the same turn, not issue new ArcGIS queries.