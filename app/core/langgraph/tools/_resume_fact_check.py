"""Evidence check that runs before a tailored resume is rendered or saved.

Every fact in a tailored resume must come from the user's saved resume or from
the user's own words in the conversation. The check has two layers:

1. An LLM judges each claim and must quote the text that supports it.
2. Code verifies the judgement: the quote has to exist in a real source, and
   the claim's numbers and strong wording ("从 0 到 1", "已上线", ...) have to
   appear in the quoted lines. Technology names have to appear in the quoted
   lines or elsewhere in the resume, but a claim about one job or project may
   not borrow them from another one. The LLM alone can therefore never approve them.

Claims that fail are either blanked (optional fields) or rejected (prose),
in which case the caller must not produce the resume.
"""

import asyncio
import re
import unicodedata
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Callable, Literal, Optional

from langchain_core.runnables.config import RunnableConfig
from pydantic import BaseModel, Field
from tenacity import retry, stop_after_attempt, wait_exponential

from app.core.langgraph.tools._analysis_common import load_prompt, structured_llm
from app.core.langgraph.tools._resume_sections import (
    EntryLines,
    ResumeSections,
    has_date_range,
    is_bullet,
    section_kind,
    text_beside_dates,
)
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
    "负责人": re.compile(r"负责人"),
    "端到端": re.compile(r"端到端|end-?to-?end"),
    "策划与执行": re.compile(r"策划(?:与|和|及|并|、)?执行"),
    "谈判": re.compile(r"谈判|negotiat"),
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
# A length of time ("6 年以上", "6+ years"), as opposed to a calendar year.
_DURATION_RE = re.compile(r"(?<![\d.])(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:年|years?\b|yrs?\b)", re.I)
_BOUNDARY_RE = re.compile(r"[^\w]", re.UNICODE)
_NEGATION_RE = re.compile(r"(没有|没|不会|不熟|不懂|未|无|缺乏|(?<![a-z])(?:not|no))\W*\w{0,4}$")
_SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;]?")

# English words that raise a claim. Everyday words are left to the LLM, these are not.
_STRONG_ENGLISH = {
    **dict.fromkeys(("led", "lead", "leads", "leading"), "lead"),
    **dict.fromkeys(("own", "owns", "owned", "owning"), "own"),
    **dict.fromkeys(("manage", "manages", "managed", "managing"), "manage"),
    **dict.fromkeys(("direct", "directed", "directing"), "direct"),
    **dict.fromkeys(("head", "headed", "heading"), "head"),
    **dict.fromkeys(("architect", "architected", "architecting"), "architect"),
    **dict.fromkeys(("launch", "launches", "launched", "launching"), "launch"),
    **dict.fromkeys(("found", "founded", "founding", "founder"), "found"),
    **dict.fromkeys(("pioneer", "pioneered", "pioneering"), "pioneer"),
    **dict.fromkeys(("sole", "solely", "single-handedly", "independently"), "sole"),
    **dict.fromkeys(("expert", "expertise"), "expert"),
}
# Technologies often written in lower case, where spelling does not give them away.
_LOWERCASE_TECH = frozenset(
    "airflow ansible bigquery cassandra databricks dbt django docker elasticsearch excel fastapi flask flink git "
    "golang grafana hadoop hive java javascript jenkins kafka keras kubernetes linux looker matplotlib mongodb mysql "
    "numpy pandas postgres postgresql prometheus pyspark python pytorch rabbitmq react redis redshift scala "
    "scikit-learn snowflake spark sql tableau tensorflow terraform typescript".split()
)
# Words that may open an English sentence without being a name.
_PLAIN_OPENER_RE = re.compile(r"(?!spring$)[a-z]+(?:ed|ing|ly)$")
_PLAIN_OPENERS = frozenset(
    "a an the and as at by for from in of on over to with within across through while built cut drew drove gave grew "
    "held kept made met oversaw put ran rebuilt set sold spoke taught took won wrote experience strong".split()
)
_DATE_WORDS = frozenset(
    "jan january feb february mar march apr april may jun june jul july aug august sep sept september "
    "oct october nov november dec december present now current".split()
)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#]*(?:\.[A-Za-z0-9]+)*")

# Loose words for a large quantity that a large number in the source bears out.
_SCALE_WORDS = {"大批量", "大量", "批量", "high-volume", "highvolume", "large-volume", "largevolume"}
_LARGE_COUNT_RE = re.compile(r"(?:\d+(?:\.\d+)?[万亿]|(?<!\d)\d{5,})(?!\d|元|美元|人民币|块)")

# Start of a job description pasted into a message, and the user speaking again.
_PASTED_JD_RE = re.compile(
    r"(?:岗位描述|职位描述|岗位职责|工作职责|岗位要求|职位要求|任职要求|任职资格|(?<![a-z])jd"
    r"|job\s*description|responsibilities|requirements|qualifications)\s*(?:如下)?\s*(?:[:：]|$)",
    re.I,
)
_USER_SPEAKS_RE = re.compile(r"^\W*(?:(?:另外|此外|还有|其实)\W*)?(?:我(?!们|司|方)|本人|补充|I\b|My\b)")


class ResumeFactCheckError(Exception):
    """The check itself could not be completed (LLM unavailable, timed out, ...)."""


class _ClaimVerdict(BaseModel):
    """Judgement for one claim."""

    id: int = Field(..., description="待核对内容的编号")
    verdict: Literal["supported", "unsupported", "misattributed", "no_claim"]
    quotes: list[str] = Field(default_factory=list, description="逐字复制的依据原文")
    unsupported_phrases: list[str] = Field(
        default_factory=list, description="判为 unsupported 时，内容里所有没有依据的词语，逐字复制"
    )
    reason: str = Field(default="", description="没有依据或放错位置的具体说法")


class _FactCheck(BaseModel):
    """Judgements for all claims."""

    verdicts: list[_ClaimVerdict]


@dataclass
class Claim:
    """One checkable piece of a tailored resume.

    ``blank`` clears the field when the claim has no evidence. Without it the
    claim is prose: a failure rejects the whole resume instead.

    ``entry`` names the job or project the claim is filed under, and
    ``sub_project`` the heading below it. Claims about the person as a whole
    are ``general``. ``places`` are words that must come from that very entry.
    """

    label: str
    text: str
    blank: Optional[Callable[[], None]] = None
    exact: bool = False
    general: bool = False
    entry: str = ""
    sub_project: str = ""
    is_project: bool = False
    is_heading: bool = False
    places: list[str] = field(default_factory=list)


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

    def _split_statements(self) -> tuple[list[str], list[str]]:
        """Separate the user's own words from job descriptions they pasted."""
        jd = normalize(self.jd)
        own: list[str] = []
        pasted: list[str] = []
        for text in self.user_statements:
            in_jd = False
            for line in text.splitlines():
                kept = ""
                for sentence in split_sentences(line):
                    if in_jd and _USER_SPEAKS_RE.match(sentence):
                        in_jd = False
                    marker = None if in_jd else _PASTED_JD_RE.search(sentence)
                    if marker:
                        kept += sentence[: marker.start()]
                        rest = sentence[marker.end() :]
                        in_jd = not _USER_SPEAKS_RE.match(rest)
                        sentence = rest
                    copied = len(normalize(sentence)) > 3 and normalize(sentence) in jd
                    if in_jd or copied:
                        pasted.append(sentence)
                    else:
                        kept += sentence
                if normalize(kept):
                    own.append(kept.strip())
        return own, pasted

    def user_lines(self) -> list[str]:
        """Non-empty lines of user messages, without text copied from a JD."""
        return self._split_statements()[0]

    def jd_text(self) -> str:
        """The JD of the card plus any JD pasted into the conversation."""
        return "\n".join([self.jd, *self._split_statements()[1]])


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
    found |= {f"{m[1]}年" for m in _DURATION_RE.finditer(text)}
    text = _DURATION_RE.sub(" ", text)
    return found | {m[1] + (m[2] or "").removeprefix("个") for m in _NUMBER_RE.finditer(text)}


def strong_wording(text: str) -> set[str]:
    """Return the names of the strong expressions used in the text."""
    normalized = normalize(text)
    return {name for name, pattern in _STRONG_WORDING.items() if pattern.search(normalized)}


def latin_names(text: str) -> set[str]:
    """Return Latin-script words, which in Chinese resumes are mostly technologies."""
    return set(_LATIN_NAME_RE.findall(_MARKUP_RE.sub("", unicodedata.normalize("NFKC", text or "").lower())))


def _stated_names(lines: list[str]) -> set[str]:
    """Latin names in the lines, leaving out "不会 X" style mentions."""
    names: set[str] = set()
    for line in lines:
        text = _MARKUP_RE.sub("", unicodedata.normalize("NFKC", line).lower())
        names |= {m[0] for m in _LATIN_NAME_RE.finditer(text) if not _NEGATION_RE.search(text[: m.start()])}
    return names


def _stem(word: str) -> str:
    """Cut common English endings, so "testing" and "tests" compare equal."""
    stem = re.sub(r"(?:ing|ment|ed|is|es|s)$", "", word)
    stem = re.sub(r"([b-df-hj-np-tv-z])\1$", r"\1", stem)
    return stem.removesuffix("e")


def _same_word(word: str, source: str, inflect: bool = True) -> bool:
    """Whether two lower-case words are the same, allowing for their endings.

    Only the claim may carry the longer ending: a resume saying "reacted" does
    not mention "React".
    """
    if word == source or (len(min(word, source, key=len)) >= 2 and (word + "s" == source or source + "s" == word)):
        return True
    if not inflect or not re.search(r"(?:ing|ment|ed|is|es)$", word):
        return False
    return len(_stem(word)) >= 4 and _stem(word) == _stem(source)


def _is_english(text: str) -> bool:
    """Whether the text is mainly English."""
    return len(_CJK_RE.findall(text)) < len(_WORD_RE.findall(text))


def _english_names(text: str, is_heading: bool, jd_names: set[str]) -> tuple[set[str], set[str]]:
    """Split the words of an English claim into (names, words that may be names).

    Spelling decides: "SQL", "dbt", or a capital in mid-sentence is a name. A
    capital at the start of a sentence or in a heading proves nothing, so those
    words only have to occur somewhere in the resume. Everyday lower-case words
    are not returned: without this, every reworded English sentence would fail.
    """
    text = _MARKUP_RE.sub("", unicodedata.normalize("NFKC", text))
    names: set[str] = set()
    maybe: set[str] = set()
    for match in _WORD_RE.finditer(text):
        word, lower = match[0], match[0].lower()
        is_article = lower in ("a", "i") and text[match.end() : match.end() + 1] != "/"
        if is_article or lower in _DATE_WORDS:
            continue
        opens = not re.search(r"[^\W_]", re.split(r"[.!?:;|]\s+", text[: match.start()])[-1])
        if re.search(r"[A-Z0-9+#.]", word[1:]) or lower in _LOWERCASE_TECH or lower in jd_names:
            names.add(lower)
        elif not word[0].isupper():
            continue
        elif len(word) > 1 and (is_heading or opens):
            if is_heading or not (lower in _PLAIN_OPENERS or _PLAIN_OPENER_RE.match(lower)):
                maybe.add(lower)
        else:
            names.add(lower)
    return names, maybe


def _strong_english(text: str) -> set[str]:
    """Return the strong English words used in the text, by word family."""
    words = re.findall(r"[a-z]+(?:-[a-z]+)*", unicodedata.normalize("NFKC", text).lower())
    return {_STRONG_ENGLISH[word] for word in words if word in _STRONG_ENGLISH}


def _is_translation(claims: list[Claim], resume: str) -> bool:
    """Whether a Chinese resume was rewritten in English, so words cannot match.

    Judged by sentences only: a list of technologies is in Latin script anyway.
    """
    chinese = sum(bool(_CJK_RE.search(c.text)) for c in claims)
    english = sum(not _CJK_RE.search(c.text) and len(_WORD_RE.findall(c.text)) >= 3 for c in claims)
    return bool(_CJK_RE.search(resume)) and english > 0 and chinese < (chinese + english) * 0.3


def _jd_technologies(jd: str) -> set[str]:
    """Technology names in a JD, recognised by spelling or a Chinese context."""
    names = set()
    for match in _WORD_RE.finditer(unicodedata.normalize("NFKC", jd)):
        word = match[0]
        if re.search(r"[A-Z0-9+#.]", word[1:]) or word.lower() in _LOWERCASE_TECH:
            names.add(word.lower())
        elif word[0].isupper() and len(word) > 1 and not _is_english(jd):
            names.add(word.lower())
    return names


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


def _find_phrase(phrase: str, lines: list[str]) -> Optional[str]:
    """Find an English phrase word by word, allowing other endings.

    "A/B Testing" is found in "analysed 30+ A/B tests".
    """
    if _CJK_RE.search(phrase):
        return None
    wanted = [m[0].lower() for m in _WORD_RE.finditer(unicodedata.normalize("NFKC", phrase))]
    if not wanted or numbers(phrase):
        return None
    for line in lines:
        text = unicodedata.normalize("NFKC", line)
        words = list(_WORD_RE.finditer(text))
        for i in range(len(words) - len(wanted) + 1):
            run = words[i : i + len(wanted)]
            adjacent = all(re.fullmatch(r"[\s/&-]{1,3}", text[a.end() : b.start()]) for a, b in pairwise(run))
            same = all(_same_word(w, m[0].lower()) for w, m in zip(wanted, run, strict=True))
            if adjacent and same and not _NEGATION_RE.search(text[: run[0].start()].lower()):
                return line
    return None


def _find_heading(heading: str, lines: list[str]) -> Optional[str]:
    """Find a heading that only repeats the topic of a line in its own entry."""
    if numbers(heading) or strong_wording(heading) or _strong_english(heading):
        return None
    if not _CJK_RE.search(heading):
        return _find_phrase(heading, lines)
    needle = normalize(heading)
    for line in lines:
        before, found, _ = normalize(line).partition(needle)
        if found and len(needle) >= 2 and not _NEGATION_RE.search(before):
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


def _locate(claim: Claim, sections: ResumeSections) -> EntryLines:
    """Find the part of the resume that a claim about one job or project is filed under."""
    if not claim.entry:
        return EntryLines()
    return sections.find(claim.entry, project=claim.is_project, sub_project=claim.sub_project)


def _missing_names(
    claim: Claim, resume_evidence: list[str], user_evidence: list[str], sources: Sources, entry: EntryLines
) -> set[str]:
    """Return the names in a claim that nothing backs up.

    The LLM often quotes the sentence but not the line naming the technology,
    so the resume itself is searched as well: all of it for claims about the
    person, only the claim's own entry for claims about one job or project. The
    JD and the user's messages are never searched this way.
    """
    whole = sources.resume_lines()
    searchable = entry.own if claim.entry else whole if claim.general else []
    elsewhere = latin_names("\n".join(entry.foreign)) - latin_names("\n".join(entry.own))
    backed = (latin_names("\n".join(resume_evidence)) - elsewhere) | _stated_names(searchable)
    backed |= latin_names("\n".join(user_evidence))

    if _CJK_RE.search(claim.text) or not _is_english(sources.resume):
        return latin_names(claim.text) - backed
    jd_names = _english_names(sources.jd_text(), False, set())[0]
    names, maybe = _english_names(claim.text, claim.is_heading, jd_names)
    anywhere = backed | _stated_names(whole)
    missing = {n for n in names if not any(_same_word(n, b, inflect=False) for b in backed)}
    return missing | {n for n in maybe if not any(_same_word(n, b) for b in anywhere)}


def _only_objects_to_scale(claim: Claim, verdict: _ClaimVerdict, evidence: list[str]) -> bool:
    """Whether the only objection is to "大批量" and the source gives a large count."""
    phrases = [normalize(p) for p in verdict.unsupported_phrases]
    if verdict.verdict != "unsupported" or not phrases:
        return False
    if not all(p in _SCALE_WORDS and p in normalize(claim.text) for p in phrases):
        return False
    return any(_LARGE_COUNT_RE.search(normalize(line)) for line in evidence)


def _apply_verdict(
    claim: Claim,
    verdict: Optional[_ClaimVerdict],
    sources: Sources,
    translated: bool = False,
    sections: Optional[ResumeSections] = None,
) -> CheckedClaim:
    """Accept a verdict only as far as the sources back it up."""
    resume_lines = sources.resume_lines()
    entry = _locate(claim, sections or ResumeSections(resume_lines, [claim.entry] if claim.entry else []))
    for place in claim.places:
        if entry.own and normalize(place) not in normalize("".join(entry.own)):
            return CheckedClaim(claim, ok=False, reason=f"原简历的这段经历里没有写“{place}”")

    verbatim_line = _is_verbatim(claim.text, resume_lines)
    # Copying a full original sentence is always safe, even if the LLM objects.
    # Short optional fields are not: "已上线" may belong to another project.
    if verbatim_line and claim.blank is None and not (verdict and verdict.verdict == "misattributed"):
        if _is_verbatim(claim.text, entry.foreign) and not _is_verbatim(claim.text, entry.own):
            return CheckedClaim(claim, ok=False, reason="放错了位置，原简历里这句话属于另一段经历")
        return CheckedClaim(claim, ok=True, evidence=[verbatim_line], verbatim=True)
    if verdict is None:
        return CheckedClaim(claim, ok=False, reason="没有得到核对结果")

    resume_evidence: list[str] = []
    user_evidence: list[str] = []
    if verdict.verdict != "no_claim":
        for quote in verdict.quotes:
            hits = _lines_for_quote(quote, resume_lines)
            found = resume_evidence if hits else user_evidence
            hits = hits or _lines_for_quote(quote, sources.user_lines())
            found.extend(line for line in hits if line not in found)
    evidence = resume_evidence + user_evidence

    own_evidence = [line for line in resume_evidence if line not in entry.foreign]
    overruled = _only_objects_to_scale(claim, verdict, own_evidence)
    if verdict.verdict in ("unsupported", "misattributed") and not overruled:
        fallback = "放错了位置" if verdict.verdict == "misattributed" else "原简历和你的消息里都没有依据"
        return CheckedClaim(claim, ok=False, reason=verdict.reason or fallback)
    if verdict.verdict == "supported" and not evidence:
        return CheckedClaim(claim, ok=False, reason="原简历和你的消息里都没有依据")

    backing = "\n".join(evidence)
    missing_numbers = numbers(claim.text) - numbers(backing)
    if missing_numbers:
        listed = "、".join(sorted(missing_numbers))
        return CheckedClaim(claim, ok=False, reason=f"数字 {listed} 没有依据")
    missing_wording = strong_wording(claim.text) - strong_wording(backing)
    if not translated:
        missing_wording |= _strong_english(claim.text) - _strong_english(backing)
    if missing_wording:
        listed = "、".join(sorted(missing_wording))
        return CheckedClaim(claim, ok=False, reason=f"“{listed}”的说法没有依据")
    if translated:
        # Ordinary words cannot be compared, but names found only in the JD can.
        known = latin_names("\n".join([*resume_lines, *user_evidence]))
        missing_names = (latin_names(claim.text) & _jd_technologies(sources.jd_text())) - known
    else:
        missing_names = _missing_names(claim, resume_evidence, user_evidence, sources, entry)
    if missing_names:
        listed = "、".join(sorted(missing_names))
        where = "在原简历的这段经历里" if entry.own else ""
        return CheckedClaim(claim, ok=False, reason=f"“{listed}”{where}没有依据")
    # Fields joined for judging (company｜role｜dates) are compared one by one.
    verbatim = bool(evidence) and all(normalize(part) in normalize(backing) for part in claim.text.split("｜"))
    return CheckedClaim(claim, ok=True, evidence=evidence, from_user=bool(user_evidence), verbatim=verbatim)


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
    employers = [c.entry for c in claims if c.entry and not c.is_project]
    sections = ResumeSections(lines, list(dict.fromkeys(employers)))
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
        elif claim.label == "技能" and (hit := _find_skill(claim.text, lines) or _find_phrase(claim.text, lines)):
            checked[id(claim)] = CheckedClaim(claim, ok=True, evidence=[hit], verbatim=True)
        elif claim.is_heading and (hit := _find_heading(claim.text, _locate(claim, sections).own)):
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
            checked[id(claim)] = _apply_verdict(claim, verdicts.get(i), sources, translated, sections)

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
        add("个人总结", sentence, general=True)
    for group in data.skills:
        if numbers(group.domain) or strong_wording(group.domain):
            add("技能分类", group.domain, blank=_blank_attr(group, "domain", "其他"), general=True)
        for item in group.items:
            add("技能", item.name, blank=_blank_attr(item, "name"), general=True)
    for edu in data.education:
        add("教育背景", "｜".join(p for p in (edu.school, edu.degree, edu.dates) if p), entry=edu.school)
    for proj in data.projects:
        where = f"项目：{proj.name}"
        filed = {"entry": proj.name, "is_project": True}
        add("项目名称", proj.name, general=True)
        add(f"{where} / 状态", proj.status, blank=_blank_attr(proj, "status"), **filed)
        add(f"{where} / 链接", proj.url, blank=_blank_attr(proj, "url", None), exact=True)
        for sentence in split_sentences(proj.description):
            add(f"{where} / 简介", sentence, **filed)
        for point in proj.points:
            add(where, point, **filed)
    for exp in data.experience:
        header = "｜".join(p for p in (exp.company, exp.role, exp.dates) if p)
        # The user's own city is easily mistaken for the employer's.
        places = [text_beside_dates(exp.dates), contact.location if contact.location in header else ""]
        add("工作经历", header, entry=exp.company, places=[p for p in places if normalize(p)])
        where = f"工作经历：{exp.company}"
        for sub in exp.sub_projects:
            filed = {"entry": exp.company, "sub_project": sub.name}
            add(f"{where} / 小标题", sub.name, blank=_blank_attr(sub, "name"), is_heading=True, **filed)
            for point in sub.points:
                add(where, point, **filed)
    return claims


def _markdown_place(headings: dict[int, str], dated_line: str) -> dict:
    """Work out which job or project a Markdown line is filed under, if any.

    ``dated_line`` is a plain line such as "**甲公司** | 2021.06 - 至今" that
    opens an entry without being a heading.
    """
    titles = [headings[level] for level in sorted(headings)]
    section = next((i for i in range(len(titles) - 1, -1, -1) if section_kind(titles[i])), None)
    if section is None:
        return {}
    kind = section_kind(titles[section])
    if kind == "other":
        return {"general": True}
    below = titles[section + 1 :]
    # Below an undated heading the dated line only gives its role and period.
    if dated_line and (not below or has_date_range(below[0])):
        below = [dated_line]
    if not below:
        return {}
    name = re.split(r"[|｜·—–]|\s{2,}|\s-\s", _MARKUP_RE.sub("", below[0]))[0].strip()
    return {"entry": name, "sub_project": below[1] if len(below) > 1 else "", "is_project": kind == "project"}


def claims_from_markdown(content: str, target_title: str = "") -> list[Claim]:
    """List the claims in a Markdown resume, one per line, labelled by heading."""
    title = normalize(target_title)
    claims: list[Claim] = []
    headings: dict[int, str] = {}
    dated_line = ""
    for line in content.splitlines():
        text = re.sub(r"^\s*(?:[-*+>]\s+|\d+[.)]\s+)*", "", line).strip()
        heading = re.match(r"(#+)\s*(.*)", text)
        if heading:
            level, text = len(heading[1]), heading[2].strip()
            headings = {k: v for k, v in headings.items() if k < level}
            dated_line = ""
        elif has_date_range(text) and not is_bullet(line):
            dated_line = text
        label = " / ".join(headings.values()) or "简历"
        if heading:
            headings[level] = text
        # Aiming at the target role is an intention, not a fact about the user.
        aim = re.sub(r"^(求职方向|求职意向|目标岗位)[:：]", "", normalize(text))
        if re.search(r"\w", text) and not (title and aim == title):
            claims.append(Claim(label, text, **_markdown_place(headings, dated_line)))
    return claims


def drop_blanks(data: ResumeData) -> None:
    """Remove list entries that were blanked."""
    for group in data.skills:
        group.items = [item for item in group.items if normalize(item.name)]
    data.skills = [group for group in data.skills if group.items]
