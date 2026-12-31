"""A resume saved in Settings is usable in a new chat. Only fictional data."""

import json

import pytest
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from app.core.langgraph.tools import tools
from app.services.database import database_service
from tests.integration.test_chat_stream import _ScriptedStreamingFake
from tests.support.fake_llm import inject_main_llm

QUESTION = "请根据我的简历，用三句话说说我适合什么方向的 AI 产品经理岗位"
RESUME = "测试用户\n负责智能客服，自动解决率从 40% 提升到 62%"


class _ObedientFake(_ScriptedStreamingFake):
    """Reads the resume if it is told one exists, then answers from the result."""

    def _stream(self, messages, *args, **kwargs):
        self.seen.append(messages)
        system = next(str(m.content) for m in messages if isinstance(m, SystemMessage))
        if isinstance(messages[-1], ToolMessage):
            reply = AIMessage(content=f"依据：{messages[-1].content}")
        elif "已在设置里保存了简历" in system and any(t.name == "get_saved_resume" for t in tools):
            reply = AIMessage(content="", tool_calls=[{"name": "get_saved_resume", "args": {}, "id": "c1"}])
        else:
            reply = AIMessage(content="没有简历信息")
        object.__setattr__(self, "_scripted", [reply])
        yield from super()._stream(messages, *args, **kwargs)


@pytest.fixture
def llm(monkeypatch):
    from app.api.v1.chatbot import agent

    async def nothing(*_args, **_kwargs):
        return ""

    monkeypatch.setattr(agent, "_get_relevant_memory", nothing)
    monkeypatch.setattr(agent, "_update_long_term_memory", nothing)
    fake = _ObedientFake([])
    object.__setattr__(fake, "seen", [])
    inject_main_llm(monkeypatch, fake)
    return fake


async def _ask(client) -> str:
    response = await client.post(
        "/api/v1/chatbot/chat/stream", json={"messages": [{"role": "user", "content": QUESTION}]}
    )
    assert response.status_code == 200
    events = [json.loads(line[5:]) for line in response.text.split("\n\n") if line.startswith("data:")]
    return "".join(e["content"] for e in events if e["type"] == "text")


async def _save_via_api(client, user, text):
    from app.utils.auth import create_access_token

    headers = {"Authorization": f"Bearer {create_access_token(str(user.id)).access_token}"}
    response = await client.put("/api/v1/settings/resume", json={"resume_text": text}, headers=headers)
    assert response.status_code == 200


def _system_prompt(llm) -> str:
    return next(str(m.content) for m in llm.seen[0] if isinstance(m, SystemMessage))


async def test_answers_from_the_saved_resume(session_client, test_user, llm):
    await _save_via_api(session_client, test_user, RESUME)
    assert "40% 提升到 62%" in await _ask(session_client)


async def test_resume_text_is_not_in_the_system_prompt(session_client, test_user, llm):
    await _save_via_api(session_client, test_user, RESUME)
    await _ask(session_client)
    assert "智能客服" not in _system_prompt(llm)


@pytest.mark.parametrize("text", [None, "", "  \n "])
async def test_asks_for_a_resume_only_when_none_is_saved(session_client, test_user, llm, text):
    await _save_via_api(session_client, test_user, text)
    await _ask(session_client)
    assert "还没有保存简历" in _system_prompt(llm)
    assert "设置 → 简历" in _system_prompt(llm)


async def test_custom_system_prompt_also_knows_about_the_resume(session_client, test_user, llm):
    await _save_via_api(session_client, test_user, RESUME)
    await database_service.update_user_system_prompt(test_user.id, "{long_term_memory} {current_date_and_time}")
    assert "40% 提升到 62%" in await _ask(session_client)


async def test_sample_resume_is_not_presented_as_the_users_own(session_client, test_user, llm):
    await database_service.update_user_resume(test_user.id, "示例人物")
    await database_service.set_resume_is_default(test_user.id, True)
    await _ask(session_client)
    assert "不是用户本人的" in _system_prompt(llm)

    tool = next(t for t in tools if t.name == "get_saved_resume")
    result = await tool.ainvoke({}, config={"configurable": {"user_id": test_user.id}})
    assert "示例简历" in result
