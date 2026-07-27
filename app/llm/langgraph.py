import httpx
from langchain_openai import AzureChatOpenAI
from langgraph.graph import END, START, StateGraph

from app.config import Settings
from app.model import Sections, State, WorkerState
from langchain.messages import SystemMessage, HumanMessage, ToolMessage
from langgraph.types import Send
from app.config import get_settings

class AzureOpenAILLM:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        verify: bool | str = settings.openai_ca_bundle or settings.openai_verify_ssl
        http_client = httpx.Client(verify=verify)
        self.llm = AzureChatOpenAI(
            api_key=settings.azure_openai_api_key,
            azure_endpoint=settings.azure_openai_endpoint,
            api_version=settings.azure_openai_api_version,
            http_client=http_client,
        )
        self.planner = self.llm.with_structured_output(Sections)

    def orchestrator(self, state: State):
        """Orchestrator that generates a plan for the report"""

        # Generate queries
        report_sections = self.planner.invoke(
            [
                SystemMessage(content="Generate a plan for the report."),
                HumanMessage(content=f"Here is the report topic: {state['topic']}"),
            ]
        )

        return {"sections": report_sections.sections}

    def llm_call(self, state: WorkerState):
        """Worker writes a section of the report"""

        # Generate section
        section = self.llm.invoke(
            [
                SystemMessage(
                    content="Write a report section following the provided name and description. Include no preamble for each section. Use markdown formatting."
                ),
                HumanMessage(
                    content=f"Here is the section name: {state['section'].name} and description: {state['section'].description}"
                ),
            ]
        )

        # Write the updated section to completed sections
        return {"completed_sections": [section.content]}
    
    def synthesizer(self, state: State):
        """Synthesize full report from sections"""

        # List of completed sections
        completed_sections = state["completed_sections"]

        # Format completed section to str to use as context for final sections
        completed_report_sections = "\n\n---\n\n".join(completed_sections)

        return {"final_report": completed_report_sections}

    # Conditional edge function to create llm_call workers that each write a section of the report
    def assign_workers(self, state: State):
        """Assign a worker to each section in the plan"""

        # Kick off section writing in parallel via Send() API
        return [Send("llm_call", {"section": s}) for s in state["sections"]]


agent = AzureOpenAILLM(get_settings())
# Build workflow
orchestrator_worker_builder = StateGraph(State)

# Add the nodes
orchestrator_worker_builder.add_node("orchestrator", agent.orchestrator)
orchestrator_worker_builder.add_node("llm_call", agent.llm_call)
orchestrator_worker_builder.add_node("synthesizer", agent.synthesizer)

# Add edges to connect nodes
orchestrator_worker_builder.add_edge(START, "orchestrator")
orchestrator_worker_builder.add_conditional_edges(
    "orchestrator", agent.assign_workers, ["llm_call"]
)
orchestrator_worker_builder.add_edge("llm_call", "synthesizer")
orchestrator_worker_builder.add_edge("synthesizer", END)
