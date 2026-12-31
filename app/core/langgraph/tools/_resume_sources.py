"""Loads what a tailored resume may be checked against."""

from langchain_core.runnables.config import RunnableConfig

from app.core.langgraph.tools._resume_fact_check import USER_STATEMENTS_KEY, Sources
from app.models.application import Application
from app.services.database import database_service
from app.services.job_service import job_service


async def load_sources(user_id: int | str, application_id: int, config: RunnableConfig) -> tuple[Application, Sources]:
    """Load the target card, the saved resume and the user's own messages.

    Raises:
        ValueError: if the card is missing, or there is nothing to check against.
    """
    app = await job_service.get_application_for_user(int(user_id), application_id)
    if not app:
        raise ValueError(f"application {application_id} not found or not owned by current user.")

    user = await database_service.get_user(int(user_id))
    resume_text = ((user.resume_text if user else "") or "").strip()
    if not resume_text:
        raise ValueError("user has not saved a resume yet — ask them to paste it in 设置 → 简历 first.")

    statements = config.get("configurable", {}).get(USER_STATEMENTS_KEY) or []
    jd = "\n".join(part for part in (app.title, app.snippet, app.notes) if part)
    return app, Sources(resume=resume_text, user_statements=list(statements), jd=jd)


def card_name(app: Application) -> str:
    """Short user-facing name of a kanban card."""
    return " · ".join(part for part in (app.company, app.title) if part) or f"卡片 #{app.id}"
