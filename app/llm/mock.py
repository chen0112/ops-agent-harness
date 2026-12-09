"""Offline LLMs.

ScriptedLLM  - returns a fixed sequence of turns (or raises scripted exceptions). Used by tests.
RuleBasedLLM - small deterministic "agent" for demos without an API key:
               search KB -> check each mentioned service -> optionally propose an incident -> answer.
"""
import json
import re
from collections.abc import Iterable

from app.llm.base import LLMTurn, ToolCall
from app.tools.service_status import _services

_SEVERITY = {"major_outage": "critical", "partial_outage": "high", "degraded": "high"}


class ScriptedLLM:
    name = "mock"

    def __init__(self, script: Iterable[LLMTurn | Exception]):
        self.script = list(script)
        self.calls: list[list[dict]] = []  # messages received on each call

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMTurn:
        self.calls.append(json.loads(json.dumps(messages)))
        if not self.script:
            raise AssertionError("ScriptedLLM script exhausted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def call(name: str, args: dict | str, call_id: str = "call_1") -> LLMTurn:
    """Test helper: a turn containing one tool call."""
    return LLMTurn(content=None, tool_calls=[ToolCall(call_id, name, args if isinstance(args, str) else json.dumps(args))])


def answer(text: str) -> LLMTurn:
    return LLMTurn(content=text)


class RuleBasedLLM:
    name = "mock"

    def complete(self, messages: list[dict], tools: list[dict]) -> LLMTurn:
        objective = next(m["content"] for m in messages if m["role"] == "user")
        results = self._tool_results(messages)
        n = len([m for m in messages if m["role"] == "assistant"])
        call_id = f"call_{n + 1}"

        if "search_knowledge_base" not in results:
            return call("search_knowledge_base", {"query": objective[:300]}, call_id)

        mentioned = [s for s in _services() if re.search(rf"\b{re.escape(s)}\b", objective.lower())]
        checked = {r["service_name"] for r in results.get("get_service_status", []) if r}
        for svc in mentioned:
            if svc not in checked and not self._already_called(messages, "get_service_status", svc):
                return call("get_service_status", {"service_name": svc}, call_id)

        statuses = [r for r in results.get("get_service_status", []) if r]
        unhealthy = [r for r in statuses if r["status"] != "operational"]
        wants_incident = "incident" in objective.lower()
        if wants_incident and unhealthy and "create_incident" not in results:
            worst = unhealthy[0]
            return call(
                "create_incident",
                {
                    "title": f"{worst['service_name']} {worst['status'].replace('_', ' ')}",
                    "description": (
                        f"{worst['service_name']} is {worst['status']}: error rate {worst['error_rate']:.0%}, "
                        f"p95 {worst['latency_p95_ms']:.0f} ms, alerts {', '.join(worst['active_alerts']) or 'none'}."
                    ),
                    "severity": _SEVERITY.get(worst["status"], "medium"),
                },
                call_id,
            )

        lines = [f"- {r['service_name']}: {r['status']} (error rate {r['error_rate']:.0%})" for r in statuses]
        kb = results["search_knowledge_base"][0] or {"results": []}
        if kb["results"]:
            lines.append(f"Relevant doc: {kb['results'][0]['id']} {kb['results'][0]['title']}")
        inc = (results.get("create_incident") or [None])[0]
        if inc:
            lines.append(f"Incident opened: {inc['incident_id']}")
        elif "create_incident" in results:
            lines.append("Incident was not created (rejected or failed).")
        return answer("Summary:\n" + ("\n".join(lines) or "No services identified in the objective."))

    @staticmethod
    def _tool_results(messages: list[dict]) -> dict[str, list[dict | None]]:
        names = {}
        for m in messages:
            for tc in m.get("tool_calls") or []:
                names[tc["id"]] = tc["function"]["name"]
        out: dict[str, list] = {}
        for m in messages:
            if m["role"] == "tool":
                body = json.loads(m["content"])
                out.setdefault(names.get(m["tool_call_id"], "?"), []).append(body.get("result") if body.get("ok") else None)
        return out

    @staticmethod
    def _already_called(messages: list[dict], tool: str, svc: str) -> bool:
        return any(
            tc["function"]["name"] == tool and svc in tc["function"]["arguments"]
            for m in messages
            for tc in m.get("tool_calls") or []
        )
