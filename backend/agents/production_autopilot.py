"""Agent 28: Production Autopilot. Keeps single videos and series coming.

Measures for each topic area and language how many finished videos the channels
still have, against what they will post in the next days (amount decided by the
Publishing Strategy Agent), and starts the best fresh idea of the idea lab as a
single video or a series when the stock runs low. See services/autopilot.py.
"""

from __future__ import annotations

from typing import Any

from agents.base import Agent, AgentContext, AgentResult
from services import autopilot


class ProductionAutopilotAgent(Agent):
    def run(self, ctx: AgentContext, payload: dict[str, Any]) -> AgentResult:
        res = autopilot.run(ctx.session, ctx.settings)
        output = res.as_dict()
        ctx.decide("production_autopilot", output, res.summary()[:500])
        return AgentResult(output=output)
