"""LangGraph tool for generating tailored resume PDFs."""

import json
from datetime import UTC, datetime
from pathlib import Path

from langchain_core.runnables.config import RunnableConfig
from langchain_core.tools import tool

from app.core.langgraph.tools._resume_fact_check import (
    ResumeFactCheckError,
    check_claims,
    claims_from_resume,
    drop_blanks,
)
from app.core.langgraph.tools._resume_report import (
    build_change_report,
    format_failure,
    format_rejection,
    format_success,
    resume_as_text,
)
from app.core.langgraph.tools._resume_sources import card_name, load_sources
from app.core.logging import logger
from app.schemas.resume import ResumeData
from app.services.job_service import job_service
from app.services.resume_pdf_service import ResumePDFService

_pdf_service = ResumePDFService()


def _cleanup_pdf_file(pdf_token: str) -> None:
    """Remove an orphan PDF when the card write fails (best-effort)."""
    try:
        Path(f"/tmp/{pdf_token}.pdf").unlink(missing_ok=True)
    except Exception:
        logger.warning("resume_pdf_cleanup_failed", pdf_token=pdf_token)


def _normalize_resume_data(data: dict) -> dict:
    """Normalize common LLM field-name variations before Pydantic validation.

    LLMs don't always follow the exact schema — they use synonyms like
    "category" for "domain", "period" for "dates", plain strings for skill items, etc.
    This function maps those variations to the canonical field names.
    """
    # Top-level aliases
    for alias, canonical in [("focus", "current_focus"), ("title", "current_focus")]:
        if canonical not in data and alias in data:
            data[canonical] = data.pop(alias)

    # Skills: category → domain, string items → {name, accent} objects
    for skill in data.get("skills", []):
        if "category" in skill and "domain" not in skill:
            skill["domain"] = skill.pop("category")
        if "items" in skill:
            skill["items"] = [
                {"name": item, "accent": False} if isinstance(item, str) else item
                for item in skill["items"]
            ]

    # Education: period → dates
    for edu in data.get("education", []):
        if "period" in edu and "dates" not in edu:
            edu["dates"] = edu.pop("period")

    # Projects: highlights → points, subtitle → status
    for proj in data.get("projects", []):
        if "highlights" in proj and "points" not in proj:
            proj["points"] = proj.pop("highlights")
        if "subtitle" in proj and "status" not in proj:
            proj["status"] = proj.pop("subtitle")

    # Experience: period → dates, position/title → role, projects → sub_projects
    for exp in data.get("experience", []):
        if "period" in exp and "dates" not in exp:
            exp["dates"] = exp.pop("period")
        for alias in ("position", "title", "job_title"):
            if alias in exp and "role" not in exp:
                exp["role"] = exp.pop(alias)
                break
        for alias in ("projects", "subprojects", "subProjects"):
            if alias in exp and "sub_projects" not in exp:
                exp["sub_projects"] = exp.pop(alias)
                break

    return data


@tool
async def generate_resume_pdf(
    application_id: int, resume_json: str | dict, config: RunnableConfig
) -> str:
    """Generate a tailored resume PDF from structured JSON data.

    Call this tool ONLY after `trigger_resume_studio_skill` has returned the
    user's resume. Pass the target JD card's id so the PDF is linked to that card.

    Every fact is checked against the user's resume and own messages before
    rendering. Leave out any field the resume does not cover (e.g. a project's
    status) instead of guessing. If prose has no evidence, no PDF is produced
    and the result lists what to remove.

    Args:
        application_id: ID of the target JD kanban card to link the PDF to.
        resume_json: Resume data as a JSON string or dict.
        config: LangGraph runnable config (injected automatically).

    Returns:
        The download URL plus a list of the actual changes, or the reason why
        no PDF was generated. The system shows this to the user as is.
    """
    logger.info("resume_pdf_tool_started")

    try:
        raw = resume_json if isinstance(resume_json, dict) else json.loads(resume_json)
        normalized = _normalize_resume_data(raw)
        data = ResumeData.model_validate(normalized)
        logger.info("resume_pdf_json_validated")
    except Exception as e:
        logger.warning("resume_pdf_invalid_json", error=str(e))
        return f"Error: Invalid resume JSON. Please check the schema and try again. Details: {e}"

    user_id = config.get("configurable", {}).get("user_id")
    if not user_id:
        logger.warning("resume_pdf_missing_user_id")
        return "Error: user_id not found in execution config."

    try:
        app, sources = await load_sources(user_id, application_id, config)
    except ValueError as e:
        logger.warning("resume_pdf_sources_unavailable", application_id=application_id, error=str(e))
        return f"Error: {e}"
    card = card_name(app)

    try:
        checked = await check_claims(claims_from_resume(data, target_title=app.title), sources, config)
    except ResumeFactCheckError:
        return format_failure(f"{card}：内容核对没有完成，所以没有生成 PDF。请稍后重试。")

    failed_prose = [c for c in checked if not c.ok and c.claim.blank is None]
    if failed_prose:
        logger.info("resume_pdf_rejected", application_id=application_id, failed_count=len(failed_prose))
        return format_rejection(
            f"{card}：没有生成 PDF，因为有些内容在原简历和你的消息里找不到依据。",
            [c for c in checked if not c.ok],
        )
    for item in checked:
        if not item.ok:
            item.claim.blank()
    drop_blanks(data)

    try:
        logger.info("resume_pdf_rendering_started")
        pdf_token, download_url = _pdf_service.generate(data)
    except Exception:
        logger.exception("resume_pdf_generation_failed")
        return format_failure(f"{card}：PDF 渲染失败，没有生成文件。请稍后重试。")

    # Persist the token + created_at onto the target card
    try:
        ok = await job_service.update_application_artifacts(
            user_id=user_id,
            application_id=application_id,
            updates={
                "pdf_token": pdf_token,
                "pdf_created_at": datetime.now(UTC),
            },
        )
    except ValueError as e:
        logger.exception("resume_pdf_artifact_write_failed", error=str(e))
        _cleanup_pdf_file(pdf_token)
        return f"Error: {e}"

    if not ok:
        _cleanup_pdf_file(pdf_token)
        return f"Error: application {application_id} not found or not owned by current user."

    logger.info(
        "resume_pdf_tool_success",
        user_id=user_id,
        application_id=application_id,
        pdf_token=pdf_token,
    )
    return format_success(
        f"Resume PDF generated successfully! {download_url}",
        f"{card}：PDF 已生成，[下载简历 PDF]({download_url})",
        build_change_report(checked, sources, resume_as_text(data)),
    )
