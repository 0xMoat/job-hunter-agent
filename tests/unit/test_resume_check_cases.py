"""Known false alarms and known fabrications, on four fictional resumes.

The judge LLM is replaced by a fixed answer. For fragments that must be blocked
it is the worst case: it approves everything and quotes the whole resume and
the user's message, so the block comes from the code. For fragments that must pass it gives the
answer that led to the wrong rejection.
"""

import pytest

from app.core.langgraph.tools import _resume_fact_check as fact_check
from app.core.langgraph.tools._analysis_common import load_prompt
from app.core.langgraph.tools._resume_fact_check import (
    Claim,
    Sources,
    _ClaimVerdict,
    _FactCheck,
    check_claims,
    claims_from_markdown,
    claims_from_resume,
)
from app.core.langgraph.tools._resume_sections import ResumeSections, section_kind, text_beside_dates
from app.schemas.resume import ResumeData
from evals.resume_cases import ANALYST, BACKEND, CASES


@pytest.fixture
def judge(monkeypatch):
    """Answer every claim the same way, and record which claims were asked about."""
    asked: list[str] = []

    def use(verdict="supported", quotes=(), unsupported_phrases=()):
        async def run(claims, _sources, _config):
            asked.extend(c.text for c in claims)
            fields = {"verdict": verdict, "quotes": list(quotes)}
            if "unsupported_phrases" in _ClaimVerdict.model_fields:
                fields["unsupported_phrases"] = list(unsupported_phrases)
            return _FactCheck(verdicts=[_ClaimVerdict(id=i, **fields) for i in range(len(claims))])

        monkeypatch.setattr(fact_check, "_judge", run)
        return asked

    return use


def _approve_all(judge, sources):
    return judge(quotes=[*sources.resume.splitlines(), *"\n".join(sources.user_statements).splitlines()])


async def _check(claims, text, sources):
    results = await check_claims(claims, sources)
    return next(r for r in results if r.claim.text == text)


def _probes(kind):
    return [
        pytest.param(case, probe, id=f"{case.key}-{probe.name}") for case in CASES for probe in getattr(case, kind)
    ]


@pytest.mark.parametrize(("case", "probe"), _probes("allow"))
async def test_faithful_wording_passes(case, probe, judge):
    judge(probe.verdict, probe.quotes, probe.unsupported_phrases)
    sources = Sources(resume=case.resume, user_statements=[case.message])
    result = await _check(claims_from_resume(ResumeData.model_validate(probe.data)), probe.text, sources)
    assert result.ok, result.reason


@pytest.mark.parametrize(("case", "probe"), _probes("block"))
async def test_fabrication_is_blocked_even_if_the_judge_approves(case, probe, judge):
    sources = Sources(resume=case.resume, user_statements=[case.message])
    _approve_all(judge, sources)
    result = await _check(claims_from_resume(ResumeData.model_validate(probe.data)), probe.text, sources)
    assert not result.ok


@pytest.mark.parametrize(("case", "probe"), _probes("block"))
async def test_fabrication_is_blocked_when_the_judge_objects(case, probe, judge):
    judge("unsupported")
    sources = Sources(resume=case.resume, user_statements=[case.message])
    result = await _check(claims_from_resume(ResumeData.model_validate(probe.data)), probe.text, sources)
    assert not result.ok


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.key)
async def test_original_sentences_always_pass(case, judge):
    judge("unsupported")
    for line in case.resume.splitlines():
        if line.startswith(("1.", "2.", "3.", "- ")):
            text = line.split(" ", 1)[1]
            assert (await _check([Claim("工作经历", text)], text, Sources(resume=case.resume))).ok


# ---------- where a technology may come from ----------


@pytest.mark.parametrize(
    "message",
    [
        BACKEND.message,
        f"帮我改简历。\n岗位要求：\n\n{BACKEND.jd}\n\n我们提供有竞争力的薪酬。",
        f"JD:\n{BACKEND.jd}",
    ],
)
async def test_pasted_jd_is_not_evidence(message, judge):
    # The card itself has no JD, so only the message shows where the text is from.
    sources = Sources(resume=BACKEND.resume, user_statements=[message])
    _approve_all(judge, sources)
    for text in ("熟悉 Kubernetes 的后端开发工程师。", "熟悉 Spring Cloud 的后端开发工程师。"):
        assert not (await _check([Claim("个人总结", text, general=True)], text, sources)).ok


async def test_user_can_add_facts_after_a_pasted_jd(judge):
    said = "我在晨光软件用过 Kubernetes"
    sources = Sources(resume=BACKEND.resume, user_statements=[f"{BACKEND.message}\n{said}"])
    judge(quotes=[said])
    claim = Claim("工作经历", "使用 Kubernetes", entry="晨光软件")
    result = await _check([claim], claim.text, sources)
    assert result.ok and result.from_user


async def test_user_message_is_not_searched_without_a_quote(judge):
    sources = Sources(resume=BACKEND.resume, user_statements=["能不能写上 Kubernetes？"])
    judge(quotes=["后端开发工程师"])
    text = "熟悉 Kubernetes 的后端开发工程师"
    assert not (await _check([Claim("个人总结", text, general=True)], text, sources)).ok


async def test_disclaimed_technology_is_not_picked_up(judge):
    judge(quotes=["后端开发工程师"])
    text = "熟悉 Rust 的后端开发工程师"
    sources = Sources(resume="后端开发工程师\n熟悉 Java，不会 Rust")
    assert not (await _check([Claim("个人总结", text, general=True)], text, sources)).ok


async def test_original_sentence_under_another_employer_is_blocked(judge):
    sources = Sources(resume=BACKEND.resume)
    _approve_all(judge, sources)
    text = "使用 Kafka 对下单流程做异步解耦，大促期间峰值 QPS 达到 1.8 万。"
    blocked = await _check([Claim("x", text, entry="晨光软件（虚构）")], text, sources)
    assert not blocked.ok and "另一段经历" in blocked.reason
    assert (await _check([Claim("x", text, entry="北辰电商")], text, sources)).ok


async def test_unlocated_entry_stays_strict(judge):
    judge(quotes=["负责订单服务开发与维护"])
    text = "使用 Kafka 负责订单服务开发与维护"
    sources = Sources(resume=BACKEND.resume)
    assert not (await _check([Claim("x", text, entry="北辰集团")], text, sources)).ok


async def test_markdown_resume_follows_the_same_rules(judge):
    judge(quotes=["负责订单服务开发与维护", "编写定时任务处理每日约 300 万条流水"])
    content = """## 个人总结
Java 后端开发工程师，负责订单服务开发与维护
## 工作经历
### 北辰电商（虚构） | 后端开发工程师 | 2021.06 - 至今
- 使用 Kafka 负责订单服务开发与维护
**晨光软件（虚构）** | Java 开发工程师 | 2018.07 - 2021.05
- 使用 Kafka 编写定时任务"""
    results = await check_claims(claims_from_markdown(content), Sources(resume=BACKEND.resume))
    ok = {r.claim.text: r.ok for r in results}
    assert ok["Java 后端开发工程师，负责订单服务开发与维护"]
    assert ok["使用 Kafka 负责订单服务开发与维护"]
    assert not ok["使用 Kafka 编写定时任务"]


# ---------- English wording ----------


@pytest.mark.parametrize(
    "text",
    [
        "Managed fraud monitoring.",
        "Owned fraud monitoring.",
        "Wrote Airflow models for fraud monitoring.",
        "Wrote pandas models for fraud monitoring.",
        "Kubernetes models for fraud monitoring.",
        "Wrote SQL models for fraud monitoring at Contoso.",
    ],
)
async def test_english_names_and_strong_words_still_need_evidence(text, judge):
    sources = Sources(resume=ANALYST.resume, user_statements=[ANALYST.message])
    _approve_all(judge, sources)
    assert not (await _check([Claim("x", text, entry="Harbour Bank")], text, sources)).ok


async def test_a_verb_is_not_a_technology(judge):
    judge()
    sources = Sources(resume="- Reacted to incidents within 5 minutes")
    assert not (await _check([Claim("技能", "React", general=True)], "React", sources)).ok


async def test_translation_may_not_add_technologies_from_the_jd(judge):
    sources = Sources(resume=BACKEND.resume, jd=BACKEND.jd)
    _approve_all(judge, sources)
    good, bad = "Backend engineer working on the order service", "Backend engineer skilled in Kubernetes"
    claims = [Claim("个人总结", text, general=True) for text in (good, bad)]
    assert [r.ok for r in await check_claims(claims, sources)] == [True, False]


# ---------- quantities ----------


@pytest.mark.parametrize(
    ("text", "phrases", "quote"),
    [
        ("处理海量流水", ["海量"], "编写定时任务处理每日约 300 万条流水"),
        ("主导大批量流水处理", ["主导", "大批量"], "编写定时任务处理每日约 300 万条流水"),
        ("处理大批量流水", [], "编写定时任务处理每日约 300 万条流水"),
        ("处理大批量慢 SQL", ["大批量"], "优化慢 SQL 40 余条"),
    ],
)
async def test_only_a_plain_word_for_a_large_count_is_overruled(text, phrases, quote, judge):
    judge("unsupported", [quote], phrases)
    assert not (await _check([Claim("x", text, entry="晨光软件")], text, Sources(resume=BACKEND.resume))).ok


# ---------- resume structure ----------


def test_entries_are_separated_when_the_date_is_on_its_own_line():
    lines = """工作经历
甲公司 后端工程师
2021.06 - 至今
- 使用 Kafka
乙公司 Java 工程师
2018.07 - 2021.05
- 编写报表""".splitlines()
    found = ResumeSections(lines, ["甲公司"]).find("甲公司")
    assert "- 使用 Kafka" in found.own
    assert "乙公司 Java 工程师" in found.foreign and "乙公司 Java 工程师" not in found.own


def test_project_listed_separately_counts_for_the_heading_it_is_filed_under():
    lines = """工作经历
甲公司 后端工程师 2021.06 - 至今
- 负责订单
项目经历
风控平台 2022.01 - 2022.06
- 使用 Flink""".splitlines()
    sections = ResumeSections(lines, ["甲公司"])
    assert "- 使用 Flink" not in sections.find("甲公司").own
    assert "- 使用 Flink" in sections.find("甲公司", sub_project="风控平台").own


def test_dated_project_inside_a_job_belongs_to_that_job():
    lines = """工作经历
甲公司 后端工程师 2021.06 - 至今
风控平台 2022.01 - 2022.06
- 使用 Flink
乙公司 测试工程师 2018.07 - 2021.05
- 使用 Selenium""".splitlines()
    found = ResumeSections(lines, ["甲公司"]).find("甲公司")
    assert "- 使用 Flink" in found.own
    assert found.foreign == lines[4:]


def test_section_separates_english_jobs():
    sections = ResumeSections(ANALYST.resume.splitlines(), ["Northwind Retail", "Harbour Bank"])
    found = sections.find("Harbour Bank")
    assert any("fraud monitoring" in line for line in found.own)
    assert any("Tableau dashboards" in line for line in found.foreign)
    assert not any("EDUCATION" in line for line in found.own)


@pytest.mark.parametrize("line", ["工作经历", "## 教育背景", "EDUCATION", "Work Experience", "专业技能：", "PROJECTS"])
def test_section_titles(line):
    assert section_kind(line)


@pytest.mark.parametrize("line", ["负责教育行业客户", "Experience with SQL", "甲公司 工作经历丰富"])
def test_ordinary_lines_are_not_section_titles(line):
    assert not section_kind(line)


@pytest.mark.parametrize(
    ("dates", "rest"),
    [
        ("2021.06 - 至今", ""),
        ("2021年6月 至 2023年5月", ""),
        ("Jun 2021 - Present", ""),
        ("2021.06 - 至今 · 杭州", "杭州"),
        ("Jun 2021 – Present, Leeds", "Leeds"),
    ],
)
def test_place_in_a_date_field(dates, rest):
    assert text_beside_dates(dates) == rest


async def test_employer_city_written_in_the_resume_is_fine(judge):
    resume = "工作经历\n甲公司 后端工程师 杭州 2021.06 - 至今\n- 负责订单"
    judge(quotes=resume.splitlines())
    data = {"experience": [{"company": "甲公司", "role": "后端工程师", "dates": "2021.06 - 至今 · 杭州"}]}
    claims = claims_from_resume(ResumeData.model_validate(data))
    assert (await check_claims(claims, Sources(resume=resume)))[0].ok


# ---------- what the models are told ----------


def test_rules_are_given_before_generation():
    with open(".agents/skills/resume-studio/SKILL.md", encoding="utf-8") as f:
        skill = f.read()
    assert "起止时间 · 城市" not in skill, "the schema must not ask for an employer's city"
    for rule in ("never write a city next to an employer", "6 年以上", "策划与执行", "大客户谈判", "only in the JD"):
        assert rule in skill


def test_judge_prompt_covers_the_known_mistakes():
    prompt = load_prompt("resume_fact_check.md")
    for example in ("Fraud Monitoring", "A/B Testing", "大批量", "unsupported_phrases"):
        assert example in prompt
    prompt.format(resume="", user_statements="", jd="", claims="")
