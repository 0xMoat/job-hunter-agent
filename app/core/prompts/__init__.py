"""This file contains the prompts for the agent."""

import os
from datetime import datetime
from typing import Literal, Optional

from app.core.config import settings
from app.models.user import User

ResumeStatus = Literal["saved", "sample", "missing"]

# Appended to every system prompt, including user-customized ones. Only the
# status is included; the text itself is read on demand by get_saved_resume.
_RESUME_STATUS_SECTIONS: dict[str, str] = {
    "saved": (
        "用户已在设置里保存了简历。问题涉及用户的经历、背景或适合的方向时，先调用 `get_saved_resume` "
        "读取简历再回答，这属于用户明确要求的操作。不要说没有简历信息，也不要让用户重新提供。"
    ),
    "sample": (
        "设置里目前是系统自带的示例简历，不是用户本人的。问题涉及用户的经历时，说明这一点，"
        "并提示用户到「设置 → 简历」换成自己的简历；用户想先用示例体验时，可以调用 `get_saved_resume`。"
    ),
    "missing": "用户还没有保存简历。问题需要依据简历回答时，提示用户到「设置 → 简历」粘贴并保存。",
}


def resume_status(user: Optional[User]) -> ResumeStatus:
    """Tell whether the user has saved a resume of their own."""
    if not user or not (user.resume_text or "").strip():
        return "missing"
    return "sample" if user.resume_is_default else "saved"


def resume_status_section(status: Optional[str]) -> str:
    """Return the system prompt section for a resume status ("" if unknown)."""
    text = _RESUME_STATUS_SECTIONS.get(status or "")
    return f"\n\n# 用户的简历\n{text}" if text else ""


def load_system_prompt(**kwargs):
    """Load the system prompt from the file."""
    with open(os.path.join(os.path.dirname(__file__), "system.md"), "r") as f:
        return f.read().format(
            agent_name=settings.PROJECT_NAME + " Agent",
            current_date_and_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **kwargs,
        )


def load_fact_extraction_prompt():
    """Load the fact extraction prompt from the file."""
    with open(os.path.join(os.path.dirname(__file__), "fact_extraction.md"), "r") as f:
        return f.read()


def load_plan_execute_planner_prompt(**kwargs) -> str:
    """Load the Plan-and-Execute planner system prompt."""
    with open(os.path.join(os.path.dirname(__file__), "plan_execute_planner.md"), "r") as f:
        return f.read().format(
            current_date_and_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            **kwargs,
        )


def load_plan_execute_replanner_prompt(**kwargs) -> str:
    """Load the Plan-and-Execute replanner system prompt.

    If ``user_feedback`` is provided and non-empty, a dedicated section is
    inserted so the LLM treats it as authoritative guidance. Otherwise the
    placeholder resolves to an empty string.
    """
    user_feedback = kwargs.pop("user_feedback", None)
    if user_feedback:
        kwargs["user_feedback_section"] = (
            "\n\n## 用户反馈（修订意见，请优先据此调整）\n" + user_feedback
        )
    else:
        kwargs["user_feedback_section"] = ""
    with open(os.path.join(os.path.dirname(__file__), "plan_execute_replanner.md"), "r") as f:
        return f.read().format(**kwargs)
