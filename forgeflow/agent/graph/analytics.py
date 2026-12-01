"""Explicit read-only LangGraph workflow for LakeForge operational analytics."""

from typing import Any

from langgraph.graph import END, START, StateGraph

from forgeflow.agent.nodes.analytics import AnalyticsNodes
from forgeflow.agent.state.analytics import AnalyticsState
from forgeflow.mcp.runtime import McpToolGateway


def build_analytics_graph(*, tools: McpToolGateway) -> Any:
    nodes = AnalyticsNodes(tools=tools)
    graph: StateGraph[AnalyticsState] = StateGraph(AnalyticsState)
    graph.add_node("resolve_intent", nodes.resolve_intent)
    graph.add_node("list_products", nodes.list_products)
    graph.add_node("describe_product", nodes.describe_product)
    graph.add_node("query_product", nodes.query_product)
    graph.add_node("compute_facts", nodes.compute_facts)
    graph.add_node("write_report", nodes.write_report)
    graph.add_edge(START, "resolve_intent")
    graph.add_edge("resolve_intent", "list_products")
    graph.add_edge("list_products", "describe_product")
    graph.add_edge("describe_product", "query_product")
    graph.add_edge("query_product", "compute_facts")
    graph.add_edge("compute_facts", "write_report")
    graph.add_edge("write_report", END)
    return graph.compile()
