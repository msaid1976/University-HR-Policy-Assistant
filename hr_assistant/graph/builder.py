"""Wires the nodes into the Stage 5 graph.

    load_memory → input_guardrails ─blocked→ END
                        └→ contextualize → route ─smalltalk→ smalltalk → output_guardrails
                                             ├─out_of_scope→ out_of_scope → save_memory
                                             └─kb→ hybrid_retrieve → context_guard → grade_evidence
    grade_evidence ─good→ generate → check_groundedness ─pass→ output_guardrails → save_memory → END
                   ├─weak, rewrites left→ rewrite → hybrid_retrieve
                   └─weak→ insufficient → save_memory
    check_groundedness ─fail, one regeneration left→ generate;  ─fail again→ insufficient

Stage 6 (human review): a turn that needs HR goes to request_review → human_review, which
pauses the run (``interrupt()``). The HR decision resumes it:
    load_memory ─escalation accepted→ request_review
    grade_evidence ─weak, sensitive→ request_review
    check_groundedness ─pass, sensitive or a personal decision→ request_review
                       ─fail again, a draft exists→ request_review (low grounding)
    human_review ─approve/edit→ output_guardrails;  ─reject→ save_memory

Stage 7 (answer cache):
    contextualize → cache_lookup ─hit→ save_memory;  ─miss or skipped→ route
    output_guardrails → cache_store (stores only qualifying answers) → save_memory

A blocked turn ends without ``save_memory``: nothing about it is added to the conversation.
"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from hr_assistant.core.settings import Settings
from hr_assistant.graph.nodes import GraphNodes
from hr_assistant.graph.runtime import GraphAdapters
from hr_assistant.graph.state import AgentState, TurnContext

NODES = (
    "load_memory",
    "input_guardrails",
    "contextualize",
    "route",
    "hybrid_retrieve",
    "context_guard",
    "grade_evidence",
    "rewrite",
    "generate",
    "check_groundedness",
    "smalltalk",
    "out_of_scope",
    "insufficient",
    "output_guardrails",
    "save_memory",
    "request_review",
    "human_review",
    "cache_lookup",
    "cache_store",
)


def build_graph(
    adapters: GraphAdapters, settings: Settings, *, checkpointer: Any = None, prompts: Any = None
) -> Any:
    nodes = GraphNodes(adapters, settings, prompts)
    graph = StateGraph(AgentState, context_schema=TurnContext)
    for name in NODES:
        graph.add_node(name, getattr(nodes, name))

    graph.add_edge(START, "load_memory")
    graph.add_conditional_edges(
        "load_memory",
        nodes.after_load,
        {"input_guardrails": "input_guardrails", "request_review": "request_review"},
    )
    graph.add_conditional_edges(
        "input_guardrails", nodes.after_input, {"blocked": END, "contextualize": "contextualize"}
    )
    graph.add_edge("contextualize", "cache_lookup")
    graph.add_conditional_edges(
        "cache_lookup", nodes.after_cache, {"route": "route", "save_memory": "save_memory"}
    )
    graph.add_conditional_edges(
        "route",
        nodes.after_route,
        {"hybrid_retrieve": "hybrid_retrieve", "smalltalk": "smalltalk", "out_of_scope": "out_of_scope"},
    )
    graph.add_edge("hybrid_retrieve", "context_guard")
    graph.add_edge("context_guard", "grade_evidence")
    graph.add_conditional_edges(
        "grade_evidence",
        nodes.after_grade,
        {
            "generate": "generate",
            "rewrite": "rewrite",
            "insufficient": "insufficient",
            "request_review": "request_review",
        },
    )
    graph.add_edge("rewrite", "hybrid_retrieve")
    graph.add_edge("generate", "check_groundedness")
    graph.add_conditional_edges(
        "check_groundedness",
        nodes.after_groundedness,
        {
            "output_guardrails": "output_guardrails",
            "generate": "generate",
            "insufficient": "insufficient",
            "request_review": "request_review",
        },
    )
    graph.add_edge("request_review", "human_review")
    graph.add_conditional_edges(
        "human_review",
        nodes.after_review,
        {"output_guardrails": "output_guardrails", "save_memory": "save_memory"},
    )
    graph.add_edge("smalltalk", "output_guardrails")
    graph.add_edge("out_of_scope", "save_memory")
    graph.add_edge("insufficient", "save_memory")
    graph.add_edge("output_guardrails", "cache_store")
    graph.add_edge("cache_store", "save_memory")
    graph.add_edge("save_memory", END)
    return graph.compile(checkpointer=checkpointer)
