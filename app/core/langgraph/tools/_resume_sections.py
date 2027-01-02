"""Finds which lines of a plain-text resume belong to which job or project.

Used to decide where a fact may be reused: a technology stated under one
employer does not show that it was used at another one. When an entry cannot be
located the caller gets nothing back and has to stay strict.
"""

import re
import unicodedata
from dataclasses import dataclass, field

_BULLET_RE = re.compile(r"^\s*(?:[-*+•·●▪>]\s*|\d{1,2}[.)、．]\s*(?!\d))")
_YEAR = r"(?:19|20)\d{2}"
_POINT = rf"(?:[a-z]{{3,9}}\.?\s*)?{_YEAR}(?:\s*[./年-]\s*\d{{1,2}}(?!\d))?\s*[年月]?"
_DATE_RANGE_RE = re.compile(
    rf"{_POINT}\s*(?:[-‐-―−~～至到]+|to)\s*(?:{_POINT}|至今|今|现在|present|now|current)", re.I
)
_DATE_WORD_RE = re.compile(
    rf"{_DATE_RANGE_RE.pattern}|{_POINT}|至今|present|current|\bnow\b|\d+\s*[年月]?|[年月]"
    r"|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\b",
    re.I,
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH_RE = re.compile(
    rf"(?:({'|'.join(_MONTHS)})[a-z]*\.?\s*)?({_YEAR})(?:\s*[./年-]\s*(1[0-2]|0?[1-9])(?!\d))?", re.I
)
_SECTION_KINDS = {
    "work": r"(?:工作|实习|职业|任职)(?:经历|经验|背景)|(?:work|professional|employment)?(?:experience|history)|employment",
    "project": r"(?:个人|主要|重点|核心)?项目(?:经历|经验)?|(?:personal|selected|key)?projects",
    "education": r"教育(?:经历|背景)|学历|education(?:al)?(?:background)?",
    "other": (
        r"(?:专业|核心|职业|个人)?技能(?:特长|清单)?|技术栈|(?:个人|自我|职业)(?:总结|评价|简介|概况|优势|信息)|简介|总结"
        r"|(?:校园|社团|志愿)(?:经历|活动|服务)|(?:证书|荣誉|获奖|奖项|语言|兴趣|爱好)\w{0,6}|求职意向|联系方式"
        r"|(?:technical|core|key)?skills|(?:professional)?(?:summary|profile)|objective|certifications?"
        r"|awards|languages|interests|publications|activities|contact|aboutme"
    ),
}
_SECTION_RES = {kind: re.compile(pattern) for kind, pattern in _SECTION_KINDS.items()}
_PROJECT_PREFIX_RE = re.compile(r"^(?:项目(?:名称)?[一二三四五六七八九十\d]*|project(?:\s*name)?)\s*[:：]\s*", re.I)


def _fold(text: str) -> str:
    return re.sub(r"[\s*`#]+", "", unicodedata.normalize("NFKC", text or "").lower())


def section_kind(line: str) -> str:
    """Return the kind of a section title ("" if the line is not a title)."""
    title = re.sub(r"[^\w]|_", "", _fold(line))
    return next((kind for kind, pattern in _SECTION_RES.items() if pattern.fullmatch(title)), "")


def is_bullet(line: str) -> bool:
    """Whether the line is a list item."""
    return bool(_BULLET_RE.match(line)) and not line.lstrip().startswith("**")


def has_date_range(line: str) -> bool:
    """Whether the line gives a period, as the header of a job or project does."""
    return bool(_DATE_RANGE_RE.search(line))


def _period(line: str) -> tuple[int, int]:
    """Return the first and last month of a dated line, counted in months."""
    found = _DATE_RANGE_RE.search(line)
    points = list(_MONTH_RE.finditer(found[0])) if found else []
    if not points:
        return 0, 0

    def month(match: re.Match, default: int) -> int:
        named = _MONTHS.index(match[1][:3].lower()) + 1 if match[1] else default
        return int(match[2]) * 12 + int(match[3] or named)

    return month(points[0], 1), month(points[1], 12) if len(points) > 1 else 9999 * 12


def text_beside_dates(text: str) -> str:
    """Return what a date field says besides dates, e.g. a city."""
    rest = _DATE_WORD_RE.sub(" ", unicodedata.normalize("NFKC", text or ""))
    return re.sub(r"[\W_]+", " ", re.sub(r"[至到]|\bto\b", " ", rest)).strip()


@dataclass
class _Entry:
    """One job, project or school: the half-open line range it covers."""

    start: int
    end: int
    kind: str
    header: list[str]


@dataclass
class EntryLines:
    """Lines of one entry, and lines that belong to some other entry."""

    own: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)


def _name_forms(name: str) -> list[str]:
    """The name itself, then without a bracketed note."""
    forms = [_fold(name), _fold(re.sub(r"[(（][^)）]*[)）]", "", name))]
    return [form for form in dict.fromkeys(forms) if len(form) >= 2]


def _names_line(name: str, line: str) -> bool:
    text = _fold(_PROJECT_PREFIX_RE.sub("", _BULLET_RE.sub("", line)))
    return any(text.startswith(form) for form in _name_forms(name))


class ResumeSections:
    """Splits a resume into entries by section titles, date ranges and known names."""

    def __init__(self, lines: list[str], employers: list[str]):
        """Split ``lines``. ``employers`` are the company names used in the new resume."""
        self._lines = lines
        self._kinds: list[str] = []
        titles = [section_kind(line) for line in lines]
        kind = ""
        for title in titles:
            kind = title or kind
            self._kinds.append(kind)

        dated = [has_date_range(line) and not is_bullet(line) for line in lines]
        named = [any(_names_line(name, line) and len(line) <= 80 for name in employers) for line in lines]
        starts: set[int] = set()
        job = (0, 0)
        for i, line in enumerate(lines):
            if titles[i] or not (dated[i] or named[i]):
                continue
            # The date may stand on its own line below the name.
            only_date = dated[i] and len(text_beside_dates(line)) < 2
            above = i - 1
            has_name_above = above >= 0 and not titles[above] and not is_bullet(lines[above])
            follows_bullets = i + 1 >= len(lines) or is_bullet(lines[i + 1])
            if dated[i] and above in starts and not dated[above]:
                job = _period(line)
                continue
            # A period inside that of the job above is a project done there.
            first, last = _period(line)
            if self._kinds[i] in ("work", "") and not named[i] and job[0] <= first and last <= job[1]:
                continue
            job = (first, last)
            starts.add(above if only_date and has_name_above and follows_bullets else i)

        self._titles = {i for i, title in enumerate(titles) if title}
        stops = sorted(starts | self._titles | {len(lines)})
        self._entries = []
        for start in sorted(starts):
            end = next(stop for stop in stops if stop > start)
            header = []
            for line in lines[start : min(end, start + 3)]:
                if header and is_bullet(line):
                    break
                header.append(line)
            kind = self._kinds[start]
            if not kind and _PROJECT_PREFIX_RE.match(lines[start]):
                kind = "project"
            self._entries.append(_Entry(start, end, kind, header))

    def _project_range(self, name: str) -> range:
        """Lines of a project that has no date of its own."""
        for i, line in enumerate(self._lines):
            in_project = self._kinds[i] == "project" or _PROJECT_PREFIX_RE.match(line)
            if not (in_project and i not in self._titles and _names_line(name, line)):
                continue
            stops = {e.start for e in self._entries} | self._titles
            stops |= {j for j, other in enumerate(self._lines) if _PROJECT_PREFIX_RE.match(other)}
            return range(i, min((stop for stop in stops if stop > i), default=len(self._lines)))
        return range(0)

    def find(self, name: str, *, project: bool = False, sub_project: str = "") -> EntryLines:
        """Return the lines of an entry, or nothing when it cannot be located.

        ``sub_project`` adds the lines of a project listed elsewhere in the
        resume that the new resume files under this employer.
        """
        kinds = ("project", "") if project else ("work", "education", "")
        forms = _name_forms(name)
        mine = [e for e in self._entries if e.kind in kinds and any(f in _fold(h) for h in e.header for f in forms)]
        own = {i for e in mine for i in range(e.start, e.end)}
        if project and not own:
            own = set(self._project_range(name))
        if not own:
            return EntryLines()
        if sub_project:
            own |= set(self._project_range(sub_project))
            for entry in self._entries:
                if entry.kind == "project" and any(_names_line(sub_project, h) for h in entry.header):
                    own |= set(range(entry.start, entry.end))

        foreign: set[int] = set()
        other_kinds = ("work", "project", "") if project else ("work", "")
        for entry in self._entries:
            lines = set(range(entry.start, entry.end))
            if entry.kind in other_kinds and not lines & own:
                foreign |= lines
        own_lines = [self._lines[i] for i in sorted(own)]
        foreign_lines = [self._lines[i] for i in sorted(foreign)]
        return EntryLines(own_lines, [line for line in foreign_lines if line not in own_lines])
