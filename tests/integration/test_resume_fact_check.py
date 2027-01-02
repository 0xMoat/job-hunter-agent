"""End-to-end tests for the evidence check in front of tailored resumes.

Only fictional data. The judge LLM and the PDF renderer are faked; the tools,
the agents and the database are real. Unless a test says otherwise the judge is
the worst case: it approves everything and quotes the entire resume.
"""

import json
import re

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from app.core.langgraph import plan_execute as pe_mod
from app.core.langgraph.tools import _analysis_common, generate_resume_pdf, resume_pdf, save_tailored_resume
from app.schemas import PlanStep
from app.services.database import database_service
from app.services.job_service import job_service
from tests.integration.test_chat_stream import _ScriptedStreamingFake
from evals.resume_cases import BACKEND
from tests.support.fake_llm import inject_main_llm

RESUME = """测试用户
上海 | test@example.invalid
示例科技 产品经理 2021.03 - 2024.06
负责智能客服，自动解决率从 40% 提升到 62%
负责搜索推荐
项目：RAG 知识库问答
设计评测集，准确率提升 15 个百分点"""

FAKE_URL = "/api/v1/resume/download/aaa.bbb.ccc"


def _resume_json(**overrides) -> dict:
    data = {
        "name_zh": "测试用户",
        "name_en": "",
        "current_focus": "AI 产品经理",
        "contact": {"location": "上海", "phone": "", "email": "test@example.invalid"},
        "skills": [],
        "education": [],
        "summary": "",
        "projects": [
            {
                "name": "RAG 知识库问答",
                "status": "",
                "description": "",
                "points": ["设计评测集，准确率提升 15 个百分点"],
            }
        ],
        "experience": [
            {
                "company": "示例科技",
                "dates": "2021.03 - 2024.06",
                "role": "产品经理",
                "sub_projects": [
                    {"name": "智能客服", "points": ["负责智能客服，自动解决率从 40% 提升到 62%", "负责搜索推荐"]}
                ],
            }
        ],
    }
    return {**data, **overrides}


class _Judge:
    """Stands in for ChatDeepSeek inside the check."""

    def __init__(self):
        self.prompts: list[str] = []
        self.overrides: dict[str, dict] = {}
        self.error: Exception | None = None

    def __call__(self, **_kwargs):
        return self

    def with_structured_output(self, schema):
        async def run(prompt):
            self.prompts.append(prompt)
            if self.error:
                raise self.error
            resume = prompt.rsplit("<resume>\n", 1)[1].split("\n</resume>")[0]
            claims = prompt.rsplit("<claims>\n", 1)[1].split("\n</claims>")[0]
            verdicts = []
            for idx, text in re.findall(r"^\[(\d+)\](.*)$", claims, re.M):
                verdict = {"id": int(idx), "verdict": "supported", "quotes": resume.splitlines()}
                for needle, override in self.overrides.items():
                    if needle in text:
                        verdict |= override
                verdicts.append(verdict)
            return schema.model_validate({"verdicts": verdicts})

        return RunnableLambda(run)


@pytest.fixture
def judge(monkeypatch):
    fake = _Judge()
    monkeypatch.setattr(_analysis_common, "ChatDeepSeek", fake)
    return fake


@pytest.fixture
def rendered(monkeypatch):
    """Capture what reaches the PDF renderer."""
    calls = []

    def fake_generate(data):
        calls.append(data)
        return "resume_abcdef123456", FAKE_URL

    monkeypatch.setattr(resume_pdf._pdf_service, "generate", fake_generate)
    return calls


@pytest.fixture
async def card(test_user):
    await database_service.update_user_resume(test_user.id, RESUME)
    return await job_service.add_application(
        user_id=test_user.id,
        company="虚构公司",
        title="AI 产品经理",
        url=None,
    )


async def _generate(user, card, data, statements=()):
    config = {"configurable": {"user_id": user.id, "user_statements": list(statements)}}
    return await generate_resume_pdf.ainvoke({"application_id": card.id, "resume_json": data}, config=config)


async def test_zero_to_one_claim_blocks_the_pdf(test_user, card, judge, rendered):
    data = _resume_json(summary="负责智能客服和搜索推荐。具备从 0 到 1 的 AI 产品规划与落地经验。")
    result = await _generate(test_user, card, data)

    assert rendered == []
    assert FAKE_URL not in result
    assert "从 0 到 1" in result
    stored = await job_service.get_application_for_user(test_user.id, card.id)
    assert stored.pdf_token is None


async def test_unsupported_status_is_left_blank_and_reported(test_user, card, judge, rendered):
    data = _resume_json()
    data["projects"][0]["status"] = "已上线"
    result = await _generate(test_user, card, data)

    assert len(rendered) == 1
    assert "已上线" not in rendered[0].model_dump_json()
    assert "已上线" in result, "the removal must be reported"
    assert FAKE_URL in result


async def test_original_metrics_survive(test_user, card, judge, rendered):
    result = await _generate(test_user, card, _resume_json())

    final = rendered[0].model_dump_json()
    assert "自动解决率从 40% 提升到 62%" in final
    assert "准确率提升 15 个百分点" in final
    assert FAKE_URL in result


@pytest.mark.parametrize("bullet", ["自动解决率从 40% 提升到 72%", "准确率提升 15%"])
async def test_changed_metric_blocks_the_pdf(test_user, card, judge, rendered, bullet):
    data = _resume_json()
    data["projects"][0]["points"] = [bullet]
    await _generate(test_user, card, data)
    assert rendered == []


async def test_dropped_metric_is_reported(test_user, card, judge, rendered):
    data = _resume_json()
    data["experience"][0]["sub_projects"][0]["points"] = ["负责智能客服"]
    result = await _generate(test_user, card, data)
    assert "40%" in result and "62%" in result


async def test_invented_quote_is_not_evidence(test_user, card, judge, rendered):
    judge.overrides["带领团队"] = {"quotes": ["带领团队完成交付"]}
    await _generate(test_user, card, _resume_json(summary="带领团队完成交付。"))
    assert rendered == []


async def test_misplaced_original_sentence_blocks_the_pdf(test_user, card, judge, rendered):
    judge.overrides["（项目：RAG 知识库问答）负责搜索推荐"] = {"verdict": "misattributed", "reason": "属于示例科技"}
    data = _resume_json()
    data["projects"][0]["points"] = ["负责搜索推荐"]
    result = await _generate(test_user, card, data)
    assert rendered == []
    assert "属于示例科技" in result


async def test_users_own_words_count_as_evidence(test_user, card, judge, rendered):
    said = "补充一下，RAG 知识库问答项目今年已上线"
    judge.overrides["已上线"] = {"quotes": [said]}
    data = _resume_json()
    data["projects"][0]["status"] = "已上线"
    result = await _generate(test_user, card, data, statements=[said])
    assert rendered[0].projects[0].status == "已上线"
    assert "对话里的补充" in result


async def test_job_description_is_not_evidence(test_user, judge, rendered):
    requirement = "具备从 0 到 1 的 AI 产品规划与落地经验"
    await database_service.update_user_resume(test_user.id, RESUME)
    card = await job_service.add_application(
        user_id=test_user.id, company="虚构公司", title="AI 产品经理", url=None, notes=requirement
    )
    judge.overrides["从 0 到 1"] = {"quotes": [requirement]}
    await _generate(test_user, card, _resume_json(summary=requirement), statements=[f"岗位要求：\n{requirement}"])
    assert rendered == []


async def test_no_pdf_when_the_check_cannot_run(test_user, card, judge, rendered, monkeypatch):
    judge.error = RuntimeError("upstream down")
    result = await _generate(test_user, card, _resume_json())
    assert rendered == []
    assert len(judge.prompts) == 2, "one retry"
    assert "没有生成 PDF" in result


async def test_no_pdf_without_a_saved_resume(test_user, card, judge, rendered):
    await database_service.update_user_resume(test_user.id, None)
    result = await _generate(test_user, card, _resume_json())
    assert result.startswith("Error")
    assert rendered == []


async def test_markdown_resume_is_checked_before_saving(test_user, card, judge):
    config = {"configurable": {"user_id": test_user.id}}
    bad = "## 项目经历\n- RAG 知识库问答（已上线）"
    result = await save_tailored_resume.ainvoke({"application_id": card.id, "content": bad}, config=config)
    assert "已上线" in result
    assert (await job_service.get_application_for_user(test_user.id, card.id)).tailored_resume_text is None

    good = "## 项目经历\n- 设计评测集，准确率提升 15 个百分点"
    await save_tailored_resume.ainvoke({"application_id": card.id, "content": good}, config=config)
    assert (await job_service.get_application_for_user(test_user.id, card.id)).tailored_resume_text == good


async def test_technology_in_the_resume_survives_an_incomplete_quote(test_user, judge, rendered):
    """The reported case: the judge quotes the job but not the line that says "Java"."""
    await database_service.update_user_resume(test_user.id, BACKEND.resume)
    card = await job_service.add_application(
        user_id=test_user.id, company=BACKEND.company, title=BACKEND.title, url=None
    )
    probe = BACKEND.allow[0]
    judge.overrides[probe.text] = {"quotes": list(probe.quotes)}
    data = {"name_zh": "周样例", **probe.data}
    result = await _generate(test_user, card, data, statements=[BACKEND.message])
    assert len(rendered) == 1 and FAKE_URL in result

    # The JD is pasted into the message only; its technologies still do not count.
    data = {"name_zh": "周样例", "summary": "熟悉 Java、Kubernetes 的后端开发工程师。"}
    judge.overrides["Kubernetes"] = {"quotes": [*BACKEND.resume.splitlines(), BACKEND.message]}
    result = await _generate(test_user, card, data, statements=[BACKEND.message])
    assert len(rendered) == 1 and "kubernetes" in result


# ---------- chat reply ----------


def _call(call_id, name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


async def _chat(client, message):
    async with client.stream(
        "POST", "/api/v1/chatbot/chat/stream", json={"messages": [{"role": "user", "content": message}]}
    ) as response:
        assert response.status_code == 200
        body = (await response.aread()).decode()
    events = [json.loads(line[5:]) for line in body.split("\n\n") if line.startswith("data:")]
    return "".join(e["content"] for e in events if e["type"] == "text")


@pytest.fixture
def no_memory(monkeypatch):
    from app.api.v1.chatbot import agent, plan_execute_agent

    async def nothing(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(agent, "_get_relevant_memory", nothing)
    monkeypatch.setattr(agent, "_update_long_term_memory", nothing)
    monkeypatch.setattr(plan_execute_agent, "_get_relevant_memory", nothing)


async def test_chat_reply_states_the_actual_changes(session_client, card, judge, rendered, no_memory, monkeypatch):
    data = _resume_json()
    data["projects"][0]["status"] = "已上线"
    fake = _ScriptedStreamingFake(
        [
            _call("c1", "trigger_resume_studio_skill"),
            _call("c2", "generate_resume_pdf", application_id=card.id, resume_json=data),
            AIMessage(content="PDF 已生成，未新增内容，全部来自原简历。"),
        ]
    )
    inject_main_llm(monkeypatch, fake)

    text = await _chat(session_client, "不要编造新经历，直接给我 PDF")

    assert "未新增内容" not in text
    assert FAKE_URL in text
    assert "已上线" in text and "已留空或删除" in text
    assert "【给助手" not in text
    assert "不要编造新经历" in judge.prompts[0], "the user's own messages must reach the check"

    history = (await session_client.get("/api/v1/chatbot/messages")).json()["messages"]
    assert "未新增内容" not in history[-1]["content"]
    assert "已留空或删除" in history[-1]["content"]


async def test_chat_reply_admits_that_no_pdf_was_made(session_client, card, judge, rendered, no_memory, monkeypatch):
    data = _resume_json(summary="具备从 0 到 1 的 AI 产品规划与落地经验。")
    fake = _ScriptedStreamingFake(
        [
            _call("c1", "generate_resume_pdf", application_id=card.id, resume_json=data),
            AIMessage(content="PDF 已经生成好了，未新增内容。"),
        ]
    )
    inject_main_llm(monkeypatch, fake)

    text = await _chat(session_client, "直接给我 PDF")
    assert rendered == []
    assert "已经生成好了" not in text
    assert "没有生成 PDF" in text and "从 0 到 1" in text


# ---------- Plan-Execute ----------


class _BindableFake(_ScriptedStreamingFake):
    """Scripted executor LLM (create_react_agent calls bind_tools)."""


async def _run_step(monkeypatch, user, script, statements=()):
    monkeypatch.setattr(pe_mod, "ChatDeepSeek", lambda **_kwargs: _BindableFake(script))
    agent = pe_mod.PlanExecuteAgent()
    return await agent._execute_step(
        {
            "step": PlanStep(id="A5", text="定制简历+PDF", depends_on=[]),
            "user_statements": list(statements),
        },
        {"configurable": {"thread_id": "t", "user_id": str(user.id)}},
    )


async def test_plan_execute_blocks_fabricated_pdf(test_user, card, judge, rendered, monkeypatch):
    data = _resume_json(summary="具备从 0 到 1 的 AI 产品规划与落地经验。")
    out = await _run_step(
        monkeypatch,
        test_user,
        [
            _call("c1", "generate_resume_pdf", application_id=card.id, resume_json=data),
            AIMessage(content="已完成，未新增内容。"),
        ],
    )
    assert rendered == []
    assert out["step_status"]["A5"] == "failed"
    assert "未新增内容" not in out["step_results"]["A5"]


async def test_plan_execute_final_answer_lists_the_changes(test_user, card, judge, rendered, monkeypatch):
    data = _resume_json()
    data["projects"][0]["status"] = "已上线"
    out = await _run_step(
        monkeypatch,
        test_user,
        [
            _call("c1", "generate_resume_pdf", application_id=card.id, resume_json=data),
            AIMessage(content="已完成，未新增内容。"),
        ],
        statements=["不要编造新经历"],
    )
    assert out["step_status"]["A5"] == "done"
    assert "不要编造新经历" in judge.prompts[0]

    final = pe_mod._with_resume_reports("✅ 已更新 1 张卡片。定制简历未新增内容。", out["step_results"])
    assert "未新增内容" not in final
    assert "✅ 已更新 1 张卡片。" in final
    assert "已上线" in final and FAKE_URL in final


async def test_card_with_markdown_but_no_pdf_is_not_skipped(test_user, card):
    await job_service.update_application_artifacts(
        user_id=test_user.id, application_id=card.id, updates={"tailored_resume_text": "x"}
    )
    agent = pe_mod.PlanExecuteAgent()
    state = pe_mod.PlanExecuteState(
        input="x",
        plan=[PlanStep(id="A5", text=f"为 application_id={card.id} 定制简历+PDF")],
        step_status={"A5": "pending"},
    )
    config = {"configurable": {"user_id": str(test_user.id)}}
    assert await agent._prune_satisfied_steps(state, config) == {}
