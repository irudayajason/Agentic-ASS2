import asyncio
import logging
import os

from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.apps import A2AStarletteApplication
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentSkill, DataPart, Part
from a2a.utils import new_agent_parts_message

from .agents import review
from .models import ReviewRequest

logger = logging.getLogger(__name__)


class AccuracyExecutor(AgentExecutor):
    async def execute(self, context: RequestContext, event_queue: EventQueue):
        try:
            parts = context.message.parts if context.message else []
            if len(parts) != 1 or not isinstance(parts[0].root, DataPart):
                raise ValueError("Expected a single A2A DataPart.")
            request = ReviewRequest.model_validate(parts[0].root.data)
            report = await asyncio.to_thread(review, request)
            await event_queue.enqueue_event(new_agent_parts_message([
                Part(root=DataPart(data=report.model_dump())),
            ]))
        except Exception:
            logger.exception("Accuracy review failed")
            await event_queue.enqueue_event(new_agent_parts_message([
                Part(root=DataPart(data={"error": "Accuracy Reviewer could not complete the review."})),
            ]))

    async def cancel(self, context: RequestContext, event_queue: EventQueue):
        raise NotImplementedError("This specialist returns a synchronous Message.")


card = AgentCard(
    name="Accuracy Reviewer",
    description="Checks course notes and quiz questions against retrieved passages.",
    url=os.getenv("A2A_URL", "http://localhost:8001").rstrip("/") + "/",
    version="1.0.0", protocol_version="0.3.0",
    default_input_modes=["application/json"], default_output_modes=["application/json"],
    capabilities=AgentCapabilities(streaming=False, push_notifications=False),
    skills=[AgentSkill(id="accuracy-review", name="Course material accuracy review",
                       description="Classifies claims as supported, unsupported or conflicting.",
                       tags=["education", "grounding"])],
)
app = A2AStarletteApplication(
    agent_card=card,
    http_handler=DefaultRequestHandler(
        agent_executor=AccuracyExecutor(), task_store=InMemoryTaskStore(),
    ),
).build()
