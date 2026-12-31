"""Tool for reading the resume the user saved in Settings."""

from langchain_core.runnables.config import RunnableConfig
from langchain_core.tools import tool

from app.core.logging import logger
from app.core.prompts import resume_status
from app.services.database import database_service


@tool
async def get_saved_resume(config: RunnableConfig) -> str:
    """Read the resume the user saved in Settings.

    Call this whenever answering depends on the user's background or resume,
    e.g. "根据我的简历，我适合什么岗位" or "我的简历有什么问题". Do NOT call it to
    tailor a resume for a job or make a PDF; use `trigger_resume_studio_skill`
    for that.

    Args:
        config: LangGraph runnable config (injected automatically).

    Returns:
        The resume text, or a note that no resume has been saved.
    """
    user_id = config.get("configurable", {}).get("user_id")
    if not user_id:
        return "Error: user_id not found in execution config."

    user = await database_service.get_user(int(user_id))
    status = resume_status(user)
    logger.info("saved_resume_read", user_id=user_id, status=status)
    if status == "missing":
        return "用户还没有保存简历。请提示用户到「设置 → 简历」粘贴并保存。"
    note = "注意：这是系统自带的示例简历，不是用户本人的经历，回答时必须说明。\n\n" if status == "sample" else ""
    return f"{note}===== 用户保存的简历 =====\n{user.resume_text.strip()}\n===== 简历结束 ====="
