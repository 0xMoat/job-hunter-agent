"""Evidence check that runs before a tailored resume is rendered or saved.

Every fact in a tailored resume must come from the user's saved resume or from
the user's own words in the conversation. The check has two layers:

1. An LLM judges each claim and must quote the text that supports it.
2. Code verifies the judgement: the quote has to exist in a real source, and
   the claim's numbers, technology names and strong wording ("从 0 到 1",
   "已上线", ...) have to appear in the quoted lines. The LLM alone can therefore never approve them.

Claims that fail are either blanked (optional fields) or rejected (prose),
in which case the caller must not produce the resume.
"""

import asyncio
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, Literal, Optional

from langchain_core.runnables.config import RunnableConfig
from pydantic import BaseModel, Field
from tenacity import retry, stop_after_attempt, wait_exponential

from app.core.langgraph.tools._analysis_common import load_prompt, structured_llm
from app.core.logging import logger
from app.schemas.resume import ResumeData

# config["configurable"] key carrying the user's own messages (list[str]).
USER_STATEMENTS_KEY = "user_statements"

_LLM_TIMEOUT_SECONDS = 60

# Wording that upgrades a fact. Allowed only when the quoted source says it too.
_STRONG_WORDING: dict[str, re.Pattern] = {
    "从 0 到 1": re.compile(r"(?<!\d)[0零](到|至|-)[1一](?!\d)|zerotoone|fromscratch"),
    "上线/发布": re.compile(r"上线|投产|已发布|正式发布|launched|inproduction"),
    "落地": re.compile(r"落地"),
    "商用/商业化": re.compile(r"商用|商业化"),
    "主导/牵头": re.compile(r"主导|牵头|spearhead"),
    "独立": re.compile(r"独立(?!站)"),
    "精通": re.compile(r"精通"),
    "获奖": re.compile(r"获奖|荣获|award"),
    "开源": re.compile(r"开源|opensource"),
}

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_NAME_RE = re.compile(r"[a-z][a-z0-9+#]*(?:\.[a-z0-9]+)*")
_MARKUP_RE = re.compile(r"\*\*|`")
_YEAR_MONTH_RE = re.compile(r"((?:19|20)\d{2})\s*[./年-]\s*0?(1[0-2]|[1-9])(?!\d)\s*月?")
_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(%|个?百分点|万|亿|倍)?")
_BOUNDARY_RE = re.compile(r"[^\w]", re.UNICODE)
_NEGATION_RE = re.compile(r"(没有|没|不会|不熟|不懂|未|无|缺乏|not|no)\W*\w{0,4}$")
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")


class ResumeFactCheckError(Exception):
    """The check itself could not be completed (LLM unavailable, timed out, ...)."""


class _ClaimVerdict(BaseModel):
    """Judgement for one claim."""

    id: int = Field(..., description="待核对内容的编号")
    verdict: Literal["supported", "unsupported", "misattributed", "no_claim"]
    quotes: list[str] = Field(default_factory=list, description="逐字复制的依据原文")
    reason: str = Field(default="", description="没有依据或放错位置的具体说法")


class _FactCheck(BaseModel):
    """Judgements for all claims."""

    verdicts: list[_ClaimVerdict]


@dataclass
class Claim:
    """One checkable piece of a tailored resume.

    ``blank`` clears the field when the claim has no evidence. Without it the
    claim is prose: a failure rejects the whole resume instead.
    """

    label: str
    text: str
    blank: Optional[Callable[[], None]] = None
    exact: bool = False


@dataclass
class CheckedClaim:
    """A claim together with the outcome of its check."""

    claim: Claim
    ok: bool
    reason: str = ""
    evidence: list[str] = field(default_factory=list)
    from_user: bool = False
    verbatim: bool = False


@dataclass
class Sources:
    """The texts a claim may rely on, plus the JD, which is never evidence."""

    resume: str
    user_statements: list[str] = field(default_factory=list)
    jd: str = ""

    def resume_lines(self) -> list[str]:
        """Non-empty resume lines."""
        return [line.strip() for line in self.resume.splitlines() if normalize(line)]

    def user_lines(self) -> list[str]:
        """Non-empty lines of user messages, without lines copied from the JD."""
        jd = normalize(self.jd)
        lines = [line.strip() for text in self.user_statements for line in text.splitlines()]
        return [line for line in lines if normalize(line) and not (len(normalize(line)) > 3 and normalize(line) in jd)]


def normalize(text: str) -> str:
    """Fold width, case, whitespace, dashes and Markdown emphasis for comparison."""
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = _MARKUP_RE.sub("", text)
    text = re.sub(r"[‐-―−~～]", "-", text)
    return re.sub(r"\s+", "", text)


def numbers(text: str) -> set[str]:
    """Extract numbers with their unit, so 15% and 15 个百分点 stay different."""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    found = {f"{int(m[2])}月/{m[1]}" for m in _YEAR_MONTH_RE.finditer(text)}
    text = _YEAR_MONTH_RE.sub(" ", text)
    return found | {m[1] + (m[2] or "").removeprefix("个") for m in _NUMBER_RE.finditer(text)}


def strong_wording(text: str) -> set[str]:
    """Return the names of the strong expressions used in the text."""
    normalized = normalize(text)
    return {name for name, pattern in _STRONG_WORDING.items() if pattern.search(normalized)}


def latin_names(text: str) -> set[str]:
    """Return Latin-script words, which in Chinese resumes are mostly technologies."""
    return set(_LATIN_NAME_RE.findall(_MARKUP_RE.sub("", unicodedata.normalize("NFKC", text or "").lower())))


def _is_translation(claims: list[Claim], resume: str) -> bool:
    """Whether a Chinese resume was rewritten in English, so words cannot match."""
    in_chinese = sum(bool(_CJK_RE.search(c.text)) for c in claims)
    return bool(_CJK_RE.search(resume)) and in_chinese < len(claims) * 0.3


def split_sentences(text: str) -> list[str]:
    """Split prose into sentences."""
    return [s.strip() for s in _SENTENCE_RE.findall(text or "") if normalize(s)]


def _is_verbatim(text: str, lines: list[str]) -> Optional[str]:
    """Return the line that contains the text as complete clauses, if any."""
    needle = normalize(text).strip("。.;；,，")
    if not needle:
        return None
    for line in lines:
        haystack = normalize(line)
        start = haystack.find(needle)
        while start != -1:
            end = start + len(needle)
            starts_clean = start == 0 or _BOUNDARY_RE.match(haystack[start - 1])
            ends_clean = end == len(haystack) or _BOUNDARY_RE.match(haystack[end])
            if starts_clean and ends_clean:
                return line
            start = haystack.find(needle, start + 1)
    return None


def _find_exact(value: str, lines: list[str]) -> Optional[str]:
    """Find a contact value or link. Phone numbers are compared by digits."""
    needle = normalize(value)
    digits = re.sub(r"\D", "", value)
    is_phone = len(digits) >= 7 and not re.search(r"[a-z@/]", needle)
    for line in lines:
        if needle in normalize(line):
            return line
        if is_phone and digits.removeprefix("86") in re.sub(r"\D", "", line):
            return line
    return None


def _find_skill(name: str, lines: list[str]) -> Optional[str]:
    """Find a skill the resume names outright, ignoring "不会 X" style mentions."""
    needle = unicodedata.normalize("NFKC", name).lower().strip()
    if not needle:
        return None
    pattern = re.compile(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9+#])")
    for line in lines:
        text = unicodedata.normalize("NFKC", line).lower()
        for match in pattern.finditer(text):
            if not _NEGATION_RE.search(text[: match.start()]):
                return line
    return None


def _lines_for_quote(quote: str, lines: list[str]) -> list[str]:
    """Resolve a quote to the source lines it was copied from ([] if invented)."""
    needle = normalize(quote)
    if len(needle) < 2:
        return []
    hits = [line for line in lines if needle in normalize(line)]
    if hits:
        return hits
    # A quote may span several consecutive lines.
    if needle in "".join(normalize(line) for line in lines):
        return [line for line in lines if normalize(line) in needle]
    return []


def _apply_verdict(
    claim: Claim, verdict: Optional[_ClaimVerdict], sources: Sources, translated: bool = False
) -> CheckedClaim:
    """Accept a verdict only as far as the sources back it up."""
    resume_lines = sources.resume_lines()
    verbatim_line = _is_verbatim(claim.text, resume_lines)
    # Copying a full original sentence is always safe, even if the LLM objects.
    # Short optional fields are not: "已上线" may belong to another project.
    if verbatim_line and claim.blank is None and not (verdict and verdict.verdict == "misattributed"):
        return CheckedClaim(claim, ok=True, evidence=[verbatim_line], verbatim=True)
    if verdict is None:
        return CheckedClaim(claim, ok=False, reason="没有得到核对结果")
    if verdict.verdict in ("unsupported", "misattributed"):
        fallback = "放错了位置" if verdict.verdict == "misattributed" else "原简历和你的消息里都没有依据"
        return CheckedClaim(claim, ok=False, reason=verdict.reason or fallback)

    evidence: list[str] = []
    from_user = False
    if verdict.verdict == "supported":
        for quote in verdict.quotes:
            hits = _lines_for_quote(quote, resume_lines)
            if not hits:
                hits = _lines_for_quote(quote, sources.user_lines())
                from_user = from_user or bool(hits)
            evidence.extend(line for line in hits if line not in evidence)
        if not evidence:
            return CheckedClaim(claim, ok=False, reason="原简历和你的消息里都没有依据")

    backing = "\n".join(evidence)
    missing_numbers = numbers(claim.text) - numbers(backing)
    if missing_numbers:
        listed = "、".join(sorted(missing_numbers))
        return CheckedClaim(claim, ok=False, reason=f"数字 {listed} 没有依据")
    missing_wording = strong_wording(claim.text) - strong_wording(backing)
    if missing_wording:
        listed = "、".join(sorted(missing_wording))
        return CheckedClaim(claim, ok=False, reason=f"“{listed}”的说法没有依据")
    missing_names = set() if translated else latin_names(claim.text) - latin_names(backing)
    if missing_names:
        listed = "、".join(sorted(missing_names))
        return CheckedClaim(claim, ok=False, reason=f"“{listed}”没有依据")
    # Fields joined for judging (company｜role｜dates) are compared one by one.
    verbatim = bool(evidence) and all(normalize(part) in normalize(backing) for part in claim.text.split("｜"))
    return CheckedClaim(claim, ok=True, evidence=evidence, from_user=from_user, verbatim=verbatim)


@retry(stop=stop_after_attempt(2), wait=wait_exponential(multiplier=1, min=1, max=4), reraise=True)
async def _judge(claims: list[Claim], sources: Sources, config: Optional[RunnableConfig]) -> _FactCheck:
    """Ask the LLM to judge the claims against the sources."""
    prompt = load_prompt("resume_fact_check.md").format(
        resume=sources.resume or "（无）",
        user_statements="\n---\n".join(sources.user_statements) or "（无）",
        jd=sources.jd or "（无）",
        claims="\n".join(f"[{i}]（{c.label}）{c.text}" for i, c in enumerate(claims)),
    )
    result = await asyncio.wait_for(
        structured_llm(_FactCheck).ainvoke(prompt, config=config), timeout=_LLM_TIMEOUT_SECONDS
    )
    if result is None:
        raise ValueError("fact check returned no structured output")
    return result


async def check_claims(
    claims: list[Claim], sources: Sources, config: Optional[RunnableConfig] = None
) -> list[CheckedClaim]:
    """Check every claim against the sources.

    Raises:
        ResumeFactCheckError: when the LLM check could not be completed.
    """
    lines = sources.resume_lines()
    checked: dict[int, CheckedClaim] = {}
    pending: list[Claim] = []
    for claim in claims:
        if claim.exact:
            hit = _find_exact(claim.text, lines)
            user_hit = None if hit else _find_exact(claim.text, sources.user_lines())
            found = hit or user_hit
            checked[id(claim)] = CheckedClaim(
                claim,
                ok=bool(found),
                reason="" if found else "原简历和你的消息里都没有",
                evidence=[found] if found else [],
                from_user=bool(user_hit),
                verbatim=bool(hit),
            )
        elif claim.label == "技能" and (hit := _find_skill(claim.text, lines)):
            checked[id(claim)] = CheckedClaim(claim, ok=True, evidence=[hit], verbatim=True)
        else:
            pending.append(claim)

    if pending:
        try:
            result = await _judge(pending, sources, config)
        except Exception as e:
            logger.exception("resume_fact_check_llm_failed", claim_count=len(pending))
            raise ResumeFactCheckError(str(e)) from e
        verdicts = {v.id: v for v in result.verdicts}
        translated = _is_translation(pending, sources.resume)
        for i, claim in enumerate(pending):
            checked[id(claim)] = _apply_verdict(claim, verdicts.get(i), sources, translated)

    results = [checked[id(claim)] for claim in claims]
    logger.info(
        "resume_fact_check_completed",
        claim_count=len(results),
        judged_by_llm=len(pending),
        failed_count=sum(not r.ok for r in results),
    )
    return results


def _blank_attr(obj: BaseModel, attr: str, value: object = "") -> Callable[[], None]:
    return lambda: setattr(obj, attr, value)


def claims_from_resume(data: ResumeData, target_title: str = "") -> list[Claim]:
    """List the claims in a structured resume. ``blank`` callbacks edit ``data``."""
    claims: list[Claim] = []

    def add(label: str, text: Optional[str], **kwargs) -> None:
        if normalize(text or ""):
            claims.append(Claim(label, text.strip(), **kwargs))

    add("中文名", data.name_zh, blank=_blank_attr(data, "name_zh"), exact=True)
    add("英文名", data.name_en, blank=_blank_attr(data, "name_en"), exact=True)
    # Aiming at the target role is an intention, not a fact about the user.
    if normalize(data.current_focus) not in normalize(target_title):
        add("求职方向", data.current_focus, blank=_blank_attr(data, "current_focus"))

    contact = data.contact
    add("所在地", contact.location, blank=_blank_attr(contact, "location"))
    contact_labels = {"phone": "电话", "email": "邮箱", "github": "GitHub", "linkedin": "LinkedIn"}
    contact_labels |= {"twitter": "Twitter", "youtube": "YouTube", "telegram": "Telegram", "wechat": "微信"}
    for attr, label in contact_labels.items():
        add(label, getattr(contact, attr), blank=_blank_attr(contact, attr), exact=True)

    for sentence in split_sentences(data.summary):
        add("个人总结", sentence)
    for group in data.skills:
        if numbers(group.domain) or strong_wording(group.domain):
            add("技能分类", group.domain, blank=_blank_attr(group, "domain", "其他"))
        for item in group.items:
            add("技能", item.name, blank=_blank_attr(item, "name"))
    for edu in data.education:
        add("教育背景", "｜".join(p for p in (edu.school, edu.degree, edu.dates) if p))
    for proj in data.projects:
        where = f"项目：{proj.name}"
        add("项目名称", proj.name)
        add(f"{where} / 状态", proj.status, blank=_blank_attr(proj, "status"))
        add(f"{where} / 链接", proj.url, blank=_blank_attr(proj, "url", None), exact=True)
        for sentence in split_sentences(proj.description):
            add(f"{where} / 简介", sentence)
        for point in proj.points:
            add(where, point)
    for exp in data.experience:
        add("工作经历", "｜".join(p for p in (exp.company, exp.role, exp.dates) if p))
        for sub in exp.sub_projects:
            where = f"工作经历：{exp.company}"
            add(f"{where} / 小标题", sub.name, blank=_blank_attr(sub, "name"))
            for point in sub.points:
                add(where, point)
    return claims


def claims_from_markdown(content: str, target_title: str = "") -> list[Claim]:
    """List the claims in a Markdown resume, one per line, labelled by heading."""
    title = normalize(target_title)
    claims: list[Claim] = []
    headings: dict[int, str] = {}
    for line in content.splitlines():
        text = re.sub(r"^\s*(?:[-*+>]\s+|\d+[.)]\s+)*", "", line).strip()
        heading = re.match(r"(#+)\s*(.*)", text)
        if heading:
            level, text = len(heading[1]), heading[2].strip()
            headings = {k: v for k, v in headings.items() if k < level}
        label = " / ".join(headings.values()) or "简历"
        if heading:
            headings[level] = text
        # Aiming at the target role is an intention, not a fact about the user.
        aim = re.sub(r"^(求职方向|求职意向|目标岗位)[:：]", "", normalize(text))
        if re.search(r"\w", text) and not (title and aim == title):
            claims.append(Claim(label, text))
    return claims


def drop_blanks(data: ResumeData) -> None:
    """Remove list entries that were blanked."""
    for group in data.skills:
        group.items = [item for item in group.items if normalize(item.name)]
    data.skills = [group for group in data.skills if group.items]
