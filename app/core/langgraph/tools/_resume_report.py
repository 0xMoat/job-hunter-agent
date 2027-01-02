"""What the user is told about a tailored resume.

The text is built from the comparison between the original resume and the final
one, never from the model's own description of its work.
"""

import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from app.core.langgraph.tools._resume_fact_check import CheckedClaim, Sources, normalize, numbers
from app.core.langgraph.tools._resume_sections import section_kind

REPORT_MARKER = "【简历改动核对】"
REJECTED_MARKER = "【简历核对未通过】"
_FOR_ASSISTANT = "【给助手的处理说明】"

_PDF_TOOL = "generate_resume_pdf"
_SAVE_TOOL = "save_tailored_resume"
_RESUME_TOOLS = {_PDF_TOOL, _SAVE_TOOL, "trigger_resume_studio_skill", "get_saved_resume"}

_MAX_ITEMS = 12
# Sentences in which the model talks about the resume itself.
_RESUME_TALK_RE = re.compile(
    r"简历|resume|\bcv\b|pdf|新增|编造|虚构|捏造|改动|改写|没有添加|未添加|原文|fabricat|/resume/download/", re.I
)


@dataclass
class ResumeResult:
    """User-facing outcome of the resume tools for one kanban card."""

    ok: bool
    text: str


def _clip(text: str, limit: int = 160) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _section(title: str, items: list[str]) -> str:
    if not items:
        return ""
    shown = [f"- {item}" for item in items[:_MAX_ITEMS]]
    if len(items) > _MAX_ITEMS:
        shown.append(f"- 另有 {len(items) - _MAX_ITEMS} 处未列出")
    return f"**{title}**\n" + "\n".join(shown)


def build_change_report(checked: list[CheckedClaim], sources: Sources, final_text: str) -> str:
    """Describe how the final resume differs from the original one."""
    kept = [c for c in checked if c.ok]
    blanked = [f"{c.claim.label}：{c.claim.text}（{c.reason}）" for c in checked if not c.ok]
    from_user = [c.claim.text for c in kept if c.from_user]
    reworded = [
        f"原文：{_clip(' / '.join(c.evidence))}\n  现在：{c.claim.text}"
        for c in kept
        if c.evidence and not c.verbatim and not c.from_user
    ]

    used = {normalize(line) for c in kept for line in c.evidence}
    final = normalize(final_text)
    omitted = [
        _clip(line)
        for line in sources.resume_lines()
        if normalize(line) not in used
        and not line.startswith("#")
        and not section_kind(line)
        and len(normalize(line)) > 8
        and normalize(line).lstrip("-*•·") not in final
    ]
    lost = {n for n in numbers(sources.resume) if re.search(r"(%|百分点|万|亿|倍)$", n)} - numbers(final_text)

    sections = [
        _section("已留空或删除（没有依据）", blanked),
        _section("来自你在对话里的补充", from_user),
        _section("改写过的内容", reworded),
        _section("原简历里没有放进来的内容", omitted),
        _section("原简历里没有出现在新版中的数字", sorted(lost)),
    ]
    body = "\n\n".join(s for s in sections if s) or "正文与原简历一致，没有改写、留空或删减。"
    if reworded:
        body += "\n\n投递前请确认改写的内容是否符合实际。"
    return body


def format_success(headline: str, user_text: str, report: str) -> str:
    """Tool result for a resume that passed the check."""
    return f"{headline}\n\n{REPORT_MARKER}\n{user_text}\n\n{report}"


def format_rejection(user_text: str, failed: Iterable[CheckedClaim]) -> str:
    """Tool result for a resume that failed the check. Nothing was produced."""
    problems = _section("没有依据的内容", [f"{c.claim.label}：{c.claim.text}（{c.reason}）" for c in failed])
    return (
        f"Error: the resume was rejected by the fact check.\n\n{REJECTED_MARKER}\n"
        f"{user_text}\n\n{problems}\n\n如果其中有真实经历，请直接告诉我具体情况，我会据此补上。\n\n"
        f"{_FOR_ASSISTANT}\n删掉这些说法，或改回原简历的原句，然后重新调用本工具一次；保留原简历里已有的数字。"
        "不要换个说法重复同样的内容。如果第二次仍未通过，就停止重试。"
    )


def format_failure(user_text: str) -> str:
    """Tool result when nothing was produced for a reason other than the content."""
    return f"Error: no resume was produced.\n\n{REJECTED_MARKER}\n{user_text}"


def parse_result(content: Any) -> Optional[ResumeResult]:
    """Extract the user-facing part of a resume tool result."""
    if not isinstance(content, str):
        return None
    for marker, ok in ((REPORT_MARKER, True), (REJECTED_MARKER, False)):
        head, found, rest = content.partition(marker)
        if found:
            return ResumeResult(ok=ok, text=rest.split(_FOR_ASSISTANT)[0].strip())
    return None


def collect_results(messages: list) -> list[ResumeResult]:
    """Return the latest resume outcome per card in a list of messages.

    The PDF outcome wins over the Markdown one, because the PDF is what the
    user asked for and sends out.
    """
    card_by_call: dict[str, str] = {}
    latest: dict[str, dict[str, Any]] = {}
    for msg in messages:
        for call in getattr(msg, "tool_calls", None) or []:
            args = call.get("args") or {}
            card_by_call[call.get("id")] = str(args.get("application_id"))
        name = getattr(msg, "name", None)
        if getattr(msg, "type", None) == "tool" and name in (_PDF_TOOL, _SAVE_TOOL):
            card = card_by_call.get(msg.tool_call_id, "")
            latest.setdefault(card, {})[name] = msg.content

    results: list[ResumeResult] = []
    for outcomes in latest.values():
        saved = parse_result(outcomes.get(_SAVE_TOOL))
        if _PDF_TOOL not in outcomes:
            result = saved
        else:
            result = parse_result(outcomes[_PDF_TOOL])
            if result is None and saved is not None:
                result = ResumeResult(ok=False, text="PDF 没有生成。")
        if result is not None:
            results.append(result)
    return results


def strip_resume_talk(text: str) -> str:
    """Drop the sentences in which the model describes the resume itself."""
    lines = []
    for line in (text or "").split("\n"):
        parts = re.findall(r"[^。！？!?]+[。！？!?]*|[。！？!?]+", line)
        kept = "".join(p for p in parts if not _RESUME_TALK_RE.search(p))
        if kept.strip() or not line.strip():
            lines.append(kept)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def compose_reply(results: list[ResumeResult], other_text: str = "") -> str:
    """Combine the outcomes with whatever else the reply has to say."""
    parts = [strip_resume_talk(other_text)] + [r.text for r in results]
    return "\n\n---\n\n".join(p for p in parts if p)


def reply_for_turn(turn: list, model_text: str) -> Optional[str]:
    """Build the reply for a chat turn that used the resume tools.

    Returns None when the turn produced no checked resume. The model's own text
    is kept only if the turn also did something else, minus its remarks about
    the resume.
    """
    results = collect_results(turn)
    if not results:
        return None
    did_other_work = any(
        getattr(m, "type", None) == "tool" and getattr(m, "name", None) not in _RESUME_TOOLS for m in turn
    )
    return compose_reply(results, model_text if did_other_work else "")


def resume_as_text(data: Any) -> str:
    """Flatten a resume (model or string) for comparison with the original."""
    if isinstance(data, str):
        return data
    leaves: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str):
            leaves.append(value)

    walk(data.model_dump())
    return "\n".join(leaves)
