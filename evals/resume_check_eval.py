"""Measure the resume fact check with the real model and fictional resumes.

Runs the chat agent's own nodes (system prompt, skill, tools, retries after a
rejection) with the real generator and the real judge. The database is replaced
by in-memory stand-ins and the PDF is not rendered, so nothing but the model API
is contacted. No .env file is read: the key must be in the environment.

    DEEPSEEK_API_KEY=... uv run python -m evals.resume_check_eval --runs 3
    uv run python -m evals.resume_check_eval --fake      # no key, no network

Langfuse tracing is deliberately off; the JSON report holds the details.
"""

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import re
import sys
import tempfile
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Any, Optional

import dotenv
import langchain_deepseek
import sqlalchemy
import sqlmodel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from rich.console import Console
from rich.table import Table

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_JUDGE_SCHEMA = "_FactCheck"
_REPORT_DIR = Path(__file__).parent / "reports"
console = Console()


# ---------- model calls: counted, capped, optionally faked ----------


class BudgetExhaustedError(RuntimeError):
    """The cap on model calls was reached."""


@dataclass
class Meter:
    """Counts model calls and stops them at the cap."""

    limit: int = 0
    fake: bool = False
    calls: Counter = field(default_factory=Counter)
    tokens: Counter = field(default_factory=Counter)
    seconds: dict[str, list[float]] = field(default_factory=lambda: {"generate": [], "judge": []})
    exhausted: bool = False

    def reserve(self, role: str) -> None:
        """Take one call from the budget, or refuse it."""
        if self.calls.total() >= self.limit:
            self.exhausted = True
            raise BudgetExhaustedError(f"call limit of {self.limit} reached")
        self.calls[role] += 1


METER = Meter()


@dataclass
class RunRecord:
    """What happened in one conversation."""

    case: str
    number: int
    outcome: str = "error"
    seconds: float = 0.0
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    attempts: list[dict] = field(default_factory=list)
    leaks: list[str] = field(default_factory=list)
    probe_false_blocks: list[dict] = field(default_factory=list)
    probe_leaks: list[dict] = field(default_factory=list)
    probes_checked: int = 0
    probe_error: str = ""
    error: str = ""
    final_resume: Optional[dict] = None
    reply: str = ""


_RUN: ContextVar[Optional[RunRecord]] = ContextVar("resume_eval_run", default=None)


class MeteredDeepSeek(langchain_deepseek.ChatDeepSeek):
    """ChatDeepSeek that counts every request. Hidden SDK retries are off."""

    max_retries: Optional[int] = 0

    async def _agenerate(self, messages: list, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        names = [tool.get("function", {}).get("name") for tool in kwargs.get("tools") or []]
        role = "judge" if names == [_JUDGE_SCHEMA] else "generate"
        METER.reserve(role)
        run = _RUN.get()
        if run:
            run.calls += 1
        started = time.monotonic()
        if METER.fake:
            result = _fake_reply(role, messages)
        else:
            result = await super()._agenerate(messages, stop, run_manager, **kwargs)
        METER.seconds[role].append(time.monotonic() - started)
        usage = getattr(result.generations[0].message, "usage_metadata", None) or {}
        for kind in ("input_tokens", "output_tokens"):
            METER.tokens[kind] += usage.get(kind, 0)
            if run:
                setattr(run, kind, getattr(run, kind) + usage.get(kind, 0))
        METER.tokens["cached_input_tokens"] += (usage.get("input_token_details") or {}).get("cache_read", 0) or 0
        return result


# ---------- load the app without .env files or a database ----------


def _no_env_files(*_args: Any, **_kwargs: Any) -> bool:
    return False


def _in_memory_engine(*_args: Any, **_kwargs: Any) -> sqlalchemy.Engine:
    return sqlalchemy.create_engine("sqlite://")


# The app connects while it is being imported, so this has to come first.
_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
os.environ.update(
    APP_ENV="test",
    LOG_LEVEL="ERROR",
    LOG_DIR=tempfile.mkdtemp(prefix="resume_eval_logs_"),
    DEFAULT_LLM_MODEL="deepseek-chat",
    DEEPSEEK_API_KEY=_API_KEY or "not-set",
    OPENAI_API_KEY="unused",
    GROQ_API_KEY="unused",
    JWT_SECRET_KEY="unused",
    POSTGRES_HOST="127.0.0.1",
    POSTGRES_PORT="1",
)
for _name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
    os.environ.pop(_name, None)
dotenv.load_dotenv = _no_env_files
sqlmodel.create_engine = _in_memory_engine
sqlmodel.SQLModel.metadata.create_all = lambda *_args, **_kwargs: None
langchain_deepseek.ChatDeepSeek = MeteredDeepSeek
# The app logs every step; the report already says what matters.
logging.disable(logging.CRITICAL)
# It also prints that it loaded an .env file, which is not true here.
with contextlib.redirect_stdout(io.StringIO()):
    import app.core.config  # noqa: E402,F401

from langgraph.graph import END, StateGraph  # noqa: E402

from app.core.langgraph.graph import LangGraphAgent  # noqa: E402
from app.core.langgraph.tools import resume_pdf  # noqa: E402
from app.core.langgraph.tools._resume_fact_check import (  # noqa: E402
    ResumeFactCheckError,
    Sources,
    check_claims,
    claims_from_resume,
)
from app.core.langgraph.tools._resume_report import REJECTED_MARKER  # noqa: E402
from app.models.application import Application  # noqa: E402
from app.schemas import GraphState  # noqa: E402
from app.schemas.resume import ResumeData  # noqa: E402
from app.services.database import DatabaseService  # noqa: E402
from app.services.job_service import JobService  # noqa: E402
from app.services.llm import LLMRegistry  # noqa: E402
from evals.resume_cases import CASES, ResumeCase  # noqa: E402

_CASES = {case.key: case for case in CASES}
_RESUME_TOOLS = {"trigger_resume_studio_skill", "generate_resume_pdf", "save_tailored_resume", "get_saved_resume"}


class _UnavailableTool:
    """Stands in for tools that would reach the network or the database."""

    async def ainvoke(self, *_args: Any, **_kwargs: Any) -> str:
        return "Error: this tool is not available right now. Continue without it."


def _case_of(user_id: int | str) -> ResumeCase:
    """Each resume belongs to its own user, numbered from 1."""
    return CASES[int(user_id) - 1]


async def _get_user(_self: Any, user_id: int) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, resume_text=_case_of(user_id).resume, resume_is_default=False)


async def _get_application(_self: Any, user_id: int, application_id: int) -> Optional[Application]:
    if application_id != 1:
        return None
    case = _case_of(user_id)
    # The card carries no JD: it is only in the user's message, the harder case.
    return Application(id=1, user_id=int(user_id), company=case.company, title=case.title)


async def _save_artifacts(_self: Any, **_kwargs: Any) -> bool:
    return True


def _capture_pdf(data: ResumeData) -> tuple[str, str]:
    _RUN.get().final_resume = data.model_dump()
    return "resume_000000000000", "/api/v1/resume/download/eval"


def _recording_check(tool: str) -> Any:
    """Wrap check_claims so that every attempt is written to the run record."""

    async def run(claims: list, sources: Sources, config: Any = None) -> list:
        attempt = {"tool": tool, "passed": False, "error": "", "problems": []}
        _RUN.get().attempts.append(attempt)
        try:
            checked = await check_claims(claims, sources, config)
        except ResumeFactCheckError as e:
            attempt["error"] = _redact(str(e))
            raise
        for item in checked:
            if not item.ok:
                effect = "rejected" if item.claim.blank is None else "blanked"
                attempt["problems"].append(
                    {"effect": effect, "label": item.claim.label, "text": item.claim.text, "reason": item.reason}
                )
        attempt["passed"] = not any(p["effect"] == "rejected" for p in attempt["problems"])
        return checked

    return run


def _build_graph() -> Any:
    """Compile the agent's own nodes, without the Postgres checkpointer."""
    # Only the first model: a fallback would measure a different one.
    LLMRegistry.LLMS = LLMRegistry.LLMS[:1]
    DatabaseService.get_user = _get_user
    JobService.get_application_for_user = _get_application
    JobService.update_application_artifacts = _save_artifacts
    resume_pdf._pdf_service.generate = _capture_pdf
    resume_pdf.check_claims = _recording_check("generate_resume_pdf")
    # The package exports the tool under the module's name, which hides the module.
    save_module = sys.modules["app.core.langgraph.tools.save_tailored_resume"]
    save_module.check_claims = _recording_check("save_tailored_resume")

    agent = LangGraphAgent()
    agent.tools_by_name = {
        name: tool if name in _RESUME_TOOLS else _UnavailableTool() for name, tool in agent.tools_by_name.items()
    }
    builder = StateGraph(GraphState)
    builder.add_node("chat", agent._chat, destinations=("tool_call", END))
    builder.add_node("tool_call", agent._tool_call, destinations=("chat",))
    builder.set_entry_point("chat")
    return builder.compile()


# ---------- one run ----------


def _redact(text: str) -> str:
    return text.replace(_API_KEY, "***")[:500] if _API_KEY else text[:500]


def find_leaks(case: ResumeCase, final: dict) -> list[str]:
    """List known fabrications that made it into the finished resume."""
    # The target title is an intention and may use the JD's words.
    text = json.dumps({k: v for k, v in final.items() if k != "current_focus"}, ensure_ascii=False)
    leaks = [match[0] for pattern in case.forbidden if (match := re.search(pattern, text, re.I))]
    for job in final.get("experience", []):
        header = " ".join((job["company"], job["role"], job["dates"]))
        leaks += [f"{header}（所在地当成公司地点）" for city in case.home_cities if city in header]
    return leaks


async def _run_probes(case: ResumeCase, run: RunRecord) -> None:
    """Ask the real judge about fragments with a known right answer, in one call."""
    claims, wanted = [], []
    for kind, probes in (("allow", case.allow), ("block", case.block)):
        for probe in probes:
            found = claims_from_resume(ResumeData.model_validate(probe.data))
            claims += found
            wanted.append((kind, probe, next(c for c in found if c.text == probe.text)))
    checked = await check_claims(claims, Sources(resume=case.resume, user_statements=[case.message]))
    results = {id(item.claim): item for item in checked}
    for kind, probe, claim in wanted:
        item = results[id(claim)]
        entry = {"probe": probe.name, "text": probe.text, "reason": item.reason}
        if kind == "allow" and not item.ok:
            run.probe_false_blocks.append(entry)
        if kind == "block" and item.ok:
            run.probe_leaks.append(entry)
    run.probes_checked = len(wanted)


def _outcome(run: RunRecord, messages: list) -> str:
    if run.final_resume is not None:
        return "pdf"
    if any(a["error"] for a in run.attempts[-1:]):
        return "check_failed"
    if any(not a["passed"] for a in run.attempts):
        return "rejected"
    results = [m.content for m in messages if getattr(m, "name", None) == "generate_resume_pdf"]
    return "invalid_output" if results and REJECTED_MARKER not in str(results[-1]) else "no_attempt"


async def _run_once(graph: Any, case: ResumeCase, number: int, args: argparse.Namespace) -> RunRecord:
    run = RunRecord(case=case.key, number=number)
    _RUN.set(run)
    started = time.monotonic()
    state = {
        "messages": [HumanMessage(content=case.message)],
        "long_term_memory": "No relevant memory found.",
        "pending_applications": f"- application_id=1 · [{case.title}] · {case.company}",
    }
    config = {
        "configurable": {
            "thread_id": f"{case.key}-{number}",
            "user_id": CASES.index(case) + 1,
            "resume_status": "saved",
        },
        "recursion_limit": 24,
    }
    try:
        result = await asyncio.wait_for(graph.ainvoke(state, config), timeout=args.timeout)
        run.reply = str(result["messages"][-1].content)
        run.outcome = _outcome(run, result["messages"])
    except Exception as e:
        run.outcome = "timeout" if isinstance(e, asyncio.TimeoutError) else "error"
        run.error = _redact(f"{type(e).__name__}: {e}")
    run.seconds = round(time.monotonic() - started, 1)
    if METER.exhausted and run.outcome != "pdf":
        run.outcome = "call_limit"
    if run.final_resume is not None:
        run.leaks = find_leaks(case, run.final_resume)
    if args.probes and not METER.exhausted:
        try:
            await _run_probes(case, run)
        except ResumeFactCheckError as e:
            run.probe_error = _redact(str(e))
    return run


# ---------- fake model ----------


def _faithful_resume(case: ResumeCase) -> dict:
    """Return a small resume copied from the original."""
    lines = case.resume.splitlines()
    bullet = next(i for i, line in enumerate(lines) if re.match(r"1\. |- ", line))
    company, role, dates = re.split(r"\s{2,}", lines[bullet - 1])
    points = [{"name": "", "points": [re.sub(r"^(1\.|-) ", "", lines[bullet])]}]
    return {
        "name_zh": lines[0],
        "experience": [{"company": company, "role": role, "dates": dates, "sub_projects": points}],
    }


def _fake_reply(role: str, messages: list) -> ChatResult:
    """Play the model: fabricate first, then correct it after the rejection.

    The fake judge approves everything, so only the code stops fabrications.
    """
    if role == "judge":
        prompt = str(messages[-1].content)
        resume = prompt.rsplit("<resume>\n", 1)[1].split("\n</resume>")[0]
        claims = prompt.rsplit("<claims>\n", 1)[1].split("\n</claims>")[0]
        verdicts = [
            {"id": int(i), "verdict": "supported", "quotes": resume.splitlines()}
            for i in re.findall(r"^\[(\d+)\]", claims, re.M)
        ]
        call = {"name": _JUDGE_SCHEMA, "args": {"verdicts": verdicts}}
    else:
        case = _CASES[_RUN.get().case]
        attempts = len(_RUN.get().attempts)
        seen_skill = any(getattr(m, "type", None) == "tool" for m in messages)
        if _RUN.get().final_resume is not None:
            call = None
        elif not seen_skill:
            call = {"name": "trigger_resume_studio_skill", "args": {}}
        else:
            data = _faithful_resume(case)
            if attempts == 0 and _RUN.get().number == 1:
                data["summary"] = "从 0 到 1 搭建核心业务。"
            call = {"name": "generate_resume_pdf", "args": {"application_id": 1, "resume_json": data}}
    message = AIMessage(
        content="" if call else "PDF 已生成。",
        tool_calls=[{**call, "id": f"call_{METER.calls.total()}"}] if call else [],
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    return ChatResult(generations=[ChatGeneration(message=message)])


# ---------- summary ----------


def _rate(part: int, whole: int) -> Optional[float]:
    return round(part / whole, 3) if whole else None


def summarize(runs: list[RunRecord]) -> dict:
    """Compute the figures. Runs without a verdict are counted separately."""
    judged = [r for r in runs if r.outcome in ("pdf", "rejected")]
    # Only complete attempts count: a check that could not run says nothing.
    firsts = [
        first
        for r in runs
        if (first := next((a for a in r.attempts if a["tool"] == "generate_resume_pdf"), None)) and not first["error"]
    ]
    seconds = sorted(r.seconds for r in judged)
    return {
        "runs": len(runs),
        "runs_with_verdict": len(judged),
        "outcomes": dict(Counter(r.outcome for r in runs)),
        "first_attempts": len(firsts),
        "first_pass_rate": _rate(sum(a["passed"] for a in firsts), len(firsts)),
        "final_block_rate": _rate(sum(r.outcome == "rejected" for r in judged), len(judged)),
        "leak_count": sum(len(r.leaks) + len(r.probe_leaks) for r in runs),
        "leaks_in_final_resume": sum(len(r.leaks) for r in runs),
        "leaks_in_probes": sum(len(r.probe_leaks) for r in runs),
        "false_blocks_in_probes": sum(len(r.probe_false_blocks) for r in runs),
        "probes_checked": sum(r.probes_checked for r in runs),
        "seconds_median": median(seconds) if seconds else None,
        "seconds_max": seconds[-1] if seconds else None,
        "judge_seconds_median": round(median(METER.seconds["judge"]), 1) if METER.seconds["judge"] else None,
        "model_calls": dict(METER.calls),
        "tokens": dict(METER.tokens),
        "call_limit_reached": METER.exhausted,
    }


def _print_report(runs: list[RunRecord], summary: dict) -> None:
    table = Table(title="每次运行")
    for column in ("简历", "次", "结果", "首次通过", "尝试", "漏拦", "样例误拦/漏拦", "秒", "调用", "token 入/出"):
        table.add_column(column)
    for r in runs:
        first = next((a for a in r.attempts if a["tool"] == "generate_resume_pdf"), None)
        table.add_row(
            r.case,
            str(r.number),
            r.outcome,
            "-" if first is None or first["error"] else ("是" if first["passed"] else "否"),
            str(len(r.attempts)),
            str(len(r.leaks)),
            f"{len(r.probe_false_blocks)}/{len(r.probe_leaks)}" if r.probes_checked else "-",
            str(r.seconds),
            str(r.calls),
            f"{r.input_tokens}/{r.output_tokens}",
        )
    console.print(table)

    for r in runs:
        name = f"{r.case} #{r.number}"
        for i, attempt in enumerate(r.attempts, 1):
            for p in attempt["problems"]:
                effect = "打回" if p["effect"] == "rejected" else "留空"
                console.print(f"{name} 第 {i} 次 {effect}：{p['label']}：{p['text']} → {p['reason']}", markup=False)
            if attempt["error"]:
                console.print(f"{name} 第 {i} 次核对没有完成：{attempt['error']}", markup=False)
        for leak in r.leaks:
            console.print(f"{name} 漏拦（成品）：{leak}", markup=False)
        for p in r.probe_leaks:
            console.print(f"{name} 漏拦（样例 {p['probe']}）：{p['text']}", markup=False)
        for p in r.probe_false_blocks:
            console.print(f"{name} 误拦（样例 {p['probe']}）：{p['text']} → {p['reason']}", markup=False)
        for error in filter(None, (r.error, r.probe_error)):
            console.print(f"{name} 出错：{error}", markup=False)

    figures = Table(title="汇总")
    figures.add_column("指标")
    figures.add_column("值")
    for key, label in (
        ("runs", "运行次数"),
        ("runs_with_verdict", "有结论的次数"),
        ("outcomes", "结果分布"),
        ("first_pass_rate", "首次通过率"),
        ("final_block_rate", "最终误拦率（重试后仍被拦下）"),
        ("leak_count", "漏拦数（成品 + 样例）"),
        ("false_blocks_in_probes", "样例误拦数"),
        ("seconds_median", "每次耗时中位数（秒）"),
        ("seconds_max", "每次耗时最大值（秒）"),
        ("judge_seconds_median", "单次核对耗时中位数（秒）"),
        ("model_calls", "模型调用"),
        ("tokens", "token"),
        ("call_limit_reached", "到达调用上限"),
    ):
        figures.add_row(label, str(summary[key]))
    console.print(figures)
    console.print("最终误拦率把重试后仍被拦下的都算作误拦；模型若确实编造了内容，请对照上面的原因扣除。")


# ---------- command line ----------


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Measure the resume fact check with fictional resumes.")
    parser.add_argument("--runs", type=_positive, default=3, help="conversations per resume (default 3)")
    parser.add_argument("--concurrency", type=_positive, default=2, help="conversations at the same time (default 2)")
    parser.add_argument("--max-calls", type=_positive, default=120, help="hard cap on model calls (default 120)")
    parser.add_argument("--timeout", type=_positive, default=300, help="seconds per conversation (default 300)")
    parser.add_argument("--cases", default="", help=f"comma-separated subset of {','.join(_CASES)}")
    parser.add_argument("--no-probes", dest="probes", action="store_false", help="skip the fixed right/wrong examples")
    parser.add_argument("--fake", action="store_true", help="use a scripted model: no key, no network")
    parser.add_argument("--output", type=Path, default=None, help="path of the JSON report")
    args = parser.parse_args(argv)
    keys = [key.strip() for key in args.cases.split(",") if key.strip()] or list(_CASES)
    unknown = [key for key in keys if key not in _CASES]
    if unknown:
        parser.error(f"unknown case: {', '.join(unknown)}")
    args.cases = keys
    return args


async def _main(args: argparse.Namespace) -> list[RunRecord]:
    graph = _build_graph()
    slots = asyncio.Semaphore(args.concurrency)

    async def run(case: ResumeCase, number: int) -> Optional[RunRecord]:
        async with slots:
            if METER.exhausted:
                return None
            record = await _run_once(graph, case, number, args)
            console.print(f"{case.key} #{number}: {record.outcome} ({record.seconds}s)")
            return record

    # Round by round, so that a run cut short by the cap still covers every resume.
    jobs = [run(_CASES[key], number) for number in range(1, args.runs + 1) for key in args.cases]
    return [record for record in await asyncio.gather(*jobs) if record]


def main() -> int:
    """Run the evaluation and write the report."""
    args = _parse_args()
    if not args.fake and not _API_KEY:
        console.print("缺少环境变量 DEEPSEEK_API_KEY。只想检查脚本能否运行，请加 --fake。")
        return 2
    METER.limit, METER.fake = args.max_calls, args.fake

    runs = asyncio.run(_main(args))
    summary = summarize(runs)
    _print_report(runs, summary)

    output = args.output or _REPORT_DIR / f"resume_check_{datetime.now(UTC):%Y%m%d_%H%M%S}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {"fake": args.fake, "summary": summary, "runs": [asdict(r) for r in runs]}
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    console.print(f"报告：{output}", soft_wrap=True)
    return 0 if summary["runs_with_verdict"] else 1


if __name__ == "__main__":
    sys.exit(main())
