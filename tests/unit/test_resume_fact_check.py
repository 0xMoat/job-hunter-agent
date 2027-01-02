"""Unit tests for the deterministic half of the resume evidence check."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.core.langgraph.tools._resume_fact_check import (
    Claim,
    Sources,
    _apply_verdict,
    _ClaimVerdict,
    _find_exact,
    _find_skill,
    _is_translation,
    _is_verbatim,
    claims_from_markdown,
    claims_from_resume,
    numbers,
    strong_wording,
)
from app.core.langgraph.tools._resume_report import (
    build_change_report,
    format_rejection,
    format_success,
    reply_for_turn,
    strip_resume_talk,
)
from app.schemas.resume import ResumeData
from app.services.resume_pdf_service import ResumePDFService


def test_numbers_keep_their_unit():
    assert numbers("从 40% 提升到 62%") == {"40%", "62%"}
    assert numbers("提升 15 个百分点") == numbers("提升15百分点") == {"15百分点"}
    assert numbers("提升 15%") != numbers("提升 15 个百分点")
    assert numbers("1,000 万") == {"1000万"}
    assert numbers("2021.03") == numbers("2021年3月") == numbers("2021-3")


@pytest.mark.parametrize("text", ["从 0 到 1", "从0到1", "从零到一", "0-1 搭建"])
def test_zero_to_one_variants(text):
    assert "从 0 到 1" in strong_wording(text)


def test_dates_are_not_zero_to_one():
    assert strong_wording("2020-10 至 2020-12") == set()


def test_verbatim_needs_complete_clauses():
    lines = ["没有从 0 到 1 的经验；负责搜索推荐"]
    assert _is_verbatim("负责搜索推荐", lines)
    assert not _is_verbatim("从 0 到 1 的经验", lines)


def test_skill_lookup():
    lines = ["熟悉 JavaScript 和 Python，不会 Go"]
    assert _find_skill("python", lines)
    assert not _find_skill("Java", lines)
    assert not _find_skill("Go", lines)


def test_phone_is_compared_by_digits():
    assert _find_exact("+86 100-0000-0000", ["电话 10000000000"])
    assert not _find_exact("10000000001", ["电话 10000000000"])


def test_user_lines_exclude_text_copied_from_the_jd():
    sources = Sources(resume="x", user_statements=["具备落地经验\n我做过评测"], jd="要求：具备落地经验")
    assert sources.user_lines() == ["我做过评测"]


def test_original_role_in_original_words_is_not_a_change():
    claim = Claim("工作经历", "示例科技｜产品经理")
    verdict = _ClaimVerdict(id=0, verdict="supported", quotes=["示例科技 产品经理"])
    checked = _apply_verdict(claim, verdict, Sources(resume="示例科技 产品经理 2021"))
    assert checked.ok and checked.verbatim


@pytest.mark.parametrize("text", ["熟悉 Kubernetes", "AI 产品经理"])
def test_added_names_fail_even_if_the_judge_approves(text):
    verdict = _ClaimVerdict(id=0, verdict="supported", quotes=["熟悉 RAG 的产品经理"])
    assert not _apply_verdict(Claim("个人总结", text), verdict, Sources(resume="熟悉 RAG 的产品经理")).ok


def test_english_version_of_a_chinese_resume_is_possible():
    claims = [Claim("个人总结", "Responsible for search")]
    assert _is_translation(claims, "负责搜索")
    verdict = _ClaimVerdict(id=0, verdict="supported", quotes=["负责搜索"])
    assert _apply_verdict(claims[0], verdict, Sources(resume="负责搜索"), translated=True).ok


def test_target_role_in_markdown_is_not_a_claim():
    assert claims_from_markdown("求职方向：AI 产品经理", target_title="AI 产品经理") == []


def test_every_factual_field_becomes_a_claim():
    data = ResumeData.model_validate(
        {
            "name_zh": "N1",
            "name_en": "N2",
            "current_focus": "N3",
            "contact": {"location": "N4", "phone": "N5", "email": "N6", "github": "N7", "wechat": "N8"},
            "skills": [{"domain": "分类", "items": [{"name": "N9"}]}],
            "education": [{"school": "N10", "degree": "N11", "dates": "N12"}],
            "summary": "N13",
            "projects": [{"name": "N14", "status": "N15", "url": "N16", "description": "N17", "points": ["N18"]}],
            "experience": [
                {"company": "N19", "dates": "N20", "role": "N21", "sub_projects": [{"name": "N22", "points": ["N23"]}]}
            ],
        }
    )
    text = "\n".join(c.text for c in claims_from_resume(data))
    assert [i for i in range(1, 24) if f"N{i}" not in text.replace("｜", "\n").split("\n")] == []


def test_markdown_claims_carry_their_section():
    claims = claims_from_markdown("# 工作\n## 甲公司\n- 做了 A\n## 乙公司\n1. 做了 B\n---\n")
    assert ("工作 / 甲公司", "做了 A") in [(c.label, c.text) for c in claims]
    assert ("工作 / 乙公司", "做了 B") in [(c.label, c.text) for c in claims]


def test_schema_accepts_missing_facts():
    data = ResumeData.model_validate(
        {"contact": {"phone": None}, "projects": [{"name": "P", "status": None}], "experience": [{"company": "C"}]}
    )
    assert data.projects[0].status == ""
    assert data.contact.phone == ""


def test_template_leaves_no_trace_of_blank_fields():
    data = ResumeData.model_validate({"name_zh": "测试", "projects": [{"name": "RAG 项目"}]})
    html = ResumePDFService()._env.get_template("resume.html.j2").render(resume=data)
    body = html.split("<body>")[1]
    assert "RAG 项目" in body
    assert " — " not in body
    for heading in ("个人总结", "核心技能", "工作经历", "教育背景", "求职方向"):
        assert heading not in body


def test_section_titles_are_not_reported_as_omitted():
    resume = "EDUCATION\nWORK EXPERIENCE\nExample University, BSc Statistics"
    report = build_change_report([], Sources(resume=resume), "")
    assert "EDUCATION" not in report and "WORK EXPERIENCE" not in report
    assert "Example University" in report


def _turn(*results, extra=()):
    messages = [HumanMessage(content="生成 PDF")]
    for i, (name, content) in enumerate(results):
        call = {"name": name, "args": {"application_id": 7}, "id": f"c{i}"}
        messages += [
            AIMessage(content="", tool_calls=[call]),
            ToolMessage(content=content, name=name, tool_call_id=f"c{i}"),
        ]
    return messages + list(extra)


def test_reply_uses_the_last_attempt_only():
    turn = _turn(
        ("generate_resume_pdf", format_rejection("第一次没有通过", [])),
        ("generate_resume_pdf", format_success("ok", "PDF 已生成", "改动 X")),
    )
    assert reply_for_turn(turn, "未新增内容") == "PDF 已生成\n\n改动 X"


def test_reply_is_untouched_without_a_resume_result():
    assert reply_for_turn([HumanMessage(content="hi")], "你好") is None
    assert reply_for_turn(_turn(("generate_resume_pdf", "Error: application 7 not found")), "哪张卡片？") is None


def test_saved_markdown_does_not_hide_a_missing_pdf():
    turn = _turn(
        ("save_tailored_resume", format_success("ok", "已保存", "改动 X")),
        ("generate_resume_pdf", "Error: Invalid resume JSON."),
    )
    assert "PDF 没有生成" in reply_for_turn(turn, "都好了")


def test_other_work_in_the_same_turn_is_kept():
    turn = _turn(
        ("generate_resume_pdf", format_success("ok", "PDF 已生成", "改动 X")),
        ("generate_interview_questions", "..."),
    )
    reply = reply_for_turn(turn, "面试题已写入卡片。简历未新增内容。")
    assert "面试题已写入卡片。" in reply
    assert "未新增内容" not in reply


def test_strip_resume_talk_keeps_unrelated_lines():
    assert strip_resume_talk("已更新 2 张卡片：\n- 甲公司\n- 简历没有新增内容") == "已更新 2 张卡片：\n- 甲公司"
