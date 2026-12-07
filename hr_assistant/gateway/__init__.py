"""The app's own LLM gateway: named routes, providers, fallback, budgets and the circuit breaker.

Code A's ``ChatOpenAI`` compatibility shim (``get_gateway_llm``) was removed in Stage 5,
together with the legacy agent that used it. All model calls go through
:class:`hr_assistant.gateway.client.LLMGateway`.
"""

from hr_assistant.gateway.routes import GatewayRoute, RouteName, routes_from_settings

__all__ = ["GatewayRoute", "RouteName", "routes_from_settings"]
