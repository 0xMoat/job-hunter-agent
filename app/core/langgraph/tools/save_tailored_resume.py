"""Tool for saving a tailored resume (Markdown) onto a kanban card."""

from langchain_core.runnables.config import RunnableConfig
from langchain_core.tools import tool

from app.core.langgraph.tools._resume_fact_check import (
    ResumeFactCheckError,
    check_claims,
    claims_from_markdown,
)
from app.core.langgraph.tools._resume_report import (
    build_change_report,
    format_failure,
    format_rejection,
    format_success,
)
from app.core.langgraph.tools._resume_sources import card_name, load_sources
from app.core.logging import logger
from app.services.job_service import job_service


@tool
async def save_tailored_resume(
    application_id: int,
    content: str,
    config: RunnableConfig,
) -> str:
    """Persist the tailored resume (Markdown text) onto a kanban JD card.

    Call this AFTER the Resume Studio skill has produced a tailored resume
    and the user has agreed with / finalized the content. Stores the full
    Markdown text so the user can review it from the kanban card detail.
    Every line is checked against the user's resume and own messages first;
    nothing is saved if a fact has no evidence.

    Args:
        application_id: The target card's id. Must belong to the current user.
        content: The full tailored resume text in Markdown format.
        config: LangGraph runnable config (injected automatically by the runtime).

    Returns:
        Confirmation plus the actual changes, or the reason nothing was saved.
    """
    user_id = config.get("configurable", {}).get("user_id")
    if not user_id:
        logger.warning("save_tailored_resume_missing_user_id")
        return "Error: user_id not found in execution config."

    try:
        app, sources = await load_sources(user_id, application_id, config)
    except ValueError as e:
        logger.warning("save_tailored_resume_sources_unavailable", application_id=application_id, error=str(e))
        return f"Error: {e}"
    card = card_name(app)

    try:
        checked = await check_claims(claims_from_markdown(content, target_title=app.title), sources, config)
    except ResumeFactCheckError:
        return format_failure(f"{card}：内容核对没有完成，所以没有保存定制简历。请稍后重试。")
    failed = [c for c in checked if not c.ok]
    if failed:
        logger.info("save_tailored_resume_rejected", application_id=application_id, failed_count=len(failed))
        return format_rejection(
            f"{card}：没有保存定制简历，因为有些内容在原简历和你的消息里找不到依据。", failed
        )

    ok = await job_service.update_application_artifacts(
        user_id=user_id,
        application_id=application_id,
        updates={"tailored_resume_text": content},
    )
    if not ok:
        return f"Error: application {application_id} not found or not owned by current user."
    logger.info("tailored_resume_saved", user_id=user_id, application_id=application_id)
    return format_success(
        f"Saved tailored resume to application {application_id}.",
        f"{card}：定制简历已保存到看板卡片。需要 PDF 的话告诉我。",
        build_change_report(checked, sources, content),
    )
