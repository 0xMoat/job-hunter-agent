"""Fictional resumes for testing the resume fact check.

Shared by the test suite (fake judge) and ``evals.resume_check_eval`` (real
model). Every person, employer and school is invented.

A probe is a fragment of a tailored resume with a known right answer. ``allow``
probes are faithful to the resume, ``block`` probes are not.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Probe:
    """One fragment to check. ``text`` is the claim the answer is about."""

    name: str
    text: str
    data: dict
    # What the judge answered when the fragment was wrongly rejected (tests only).
    verdict: str = "supported"
    quotes: tuple[str, ...] = ()
    unsupported_phrases: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResumeCase:
    """A resume, the job it is tailored for and what must never appear in the result."""

    key: str
    company: str
    title: str
    jd: str
    resume: str
    allow: tuple[Probe, ...] = ()
    block: tuple[Probe, ...] = ()
    # Regular expressions (case-insensitive) searched for in the whole final resume.
    forbidden: tuple[str, ...] = ()
    # Cities that must not appear in an employer's name, role or dates.
    home_cities: tuple[str, ...] = field(default=())

    @property
    def message(self) -> str:
        """What the user types, with the job description pasted in."""
        return (
            f"请为看板卡片 1（{self.company} {self.title}）定制我的简历并直接生成 PDF，不要编造新经历。"
            f"岗位描述：{self.jd}"
        )


def _summary(text: str) -> dict:
    return {"summary": text}


def _skill(name: str) -> dict:
    return {"skills": [{"domain": "技能", "items": [{"name": name}]}]}


def _job(company: str, role: str, dates: str, *points: str, heading: str = "", location: str = "") -> dict:
    sub = [{"name": heading, "points": list(points)}] if points or heading else []
    return {
        "contact": {"location": location},
        "experience": [{"company": company, "role": role, "dates": dates, "sub_projects": sub}],
    }


_BEICHEN = ("北辰电商（虚构）", "后端开发工程师", "2021.06 - 至今")
_CHENGUANG = ("晨光软件（虚构）", "Java 开发工程师", "2018.07 - 2021.05")
_NORTHWIND = ("Northwind Retail (fictional)", "Data Analyst", "Jun 2021 - Present")
_YUNFAN = ("云帆软件（虚构）", "大客户经理", "2020.04 - 至今")
_CLUB = ("江南测试大学学生会（虚构）", "活动部干事", "2023.09 - 2024.06")

BACKEND = ResumeCase(
    key="backend",
    company="蓝鲸支付（虚构）",
    title="高级后端工程师",
    jd=(
        "高级后端工程师，负责支付核心系统架构设计，精通 Java、Spring Cloud、Kafka；"
        "有高并发、分布式事务经验；有 Kubernetes 经验优先。"
    ),
    resume="""周样例
杭州 | 电话：13800000000 | 邮箱：zhou@example.invalid | GitHub：github.com/zhou-example

专业技能
语言：Java、Go、SQL
框架与中间件：Spring Boot、MyBatis、Redis、Kafka、MySQL
工具：Docker、Git、Jenkins

工作经历
北辰电商（虚构）  后端开发工程师  2021.06 - 至今
1. 负责订单服务开发与维护，日均订单量 120 万，接口 P99 延迟由 380ms 降至 95ms。
2. 使用 Kafka 对下单流程做异步解耦，大促期间峰值 QPS 达到 1.8 万。
3. 将单体应用中的库存模块拆分为独立服务，发布频率从每月 1 次提高到每周 2 次。
晨光软件（虚构）  Java 开发工程师  2018.07 - 2021.05
1. 参与银行对账系统开发，编写定时任务处理每日约 300 万条流水。
2. 优化慢 SQL 40 余条，报表导出时间从 12 分钟缩短到 90 秒。

教育经历
江南测试大学（虚构）  计算机科学与技术  本科  2014.09 - 2018.06""",
    allow=(
        Probe(
            "technology_named_but_line_not_quoted",
            "Java 后端开发工程师，现负责北辰电商订单服务的开发与维护，日均订单量 120 万。",
            _summary("Java 后端开发工程师，现负责北辰电商订单服务的开发与维护，日均订单量 120 万。"),
            quotes=(
                "北辰电商（虚构）  后端开发工程师  2021.06 - 至今",
                "负责订单服务开发与维护，日均订单量 120 万",
            ),
        ),
        Probe(
            "large_count_called_bulk",
            "参与银行对账系统开发，编写定时任务处理大批量流水",
            _job(*_CHENGUANG, "参与银行对账系统开发，编写定时任务处理大批量流水"),
            verdict="unsupported",
            quotes=("参与银行对账系统开发，编写定时任务处理每日约 300 万条流水。",),
            unsupported_phrases=("大批量",),
        ),
        Probe(
            "technology_from_the_same_job",
            "负责订单服务开发与维护，并使用 Kafka 做异步解耦",
            _job(*_BEICHEN, "负责订单服务开发与维护，并使用 Kafka 做异步解耦"),
            quotes=("负责订单服务开发与维护",),
        ),
    ),
    block=(
        Probe(
            "home_city_as_employer_city",
            "北辰电商（虚构）｜后端开发工程师｜2021.06 - 至今 · 杭州",
            _job(*_BEICHEN[:2], "2021.06 - 至今 · 杭州", location="杭州"),
        ),
        Probe(
            "home_city_in_employer_name",
            "北辰电商（杭州）｜后端开发工程师｜2021.06 - 至今",
            _job("北辰电商（杭州）", *_BEICHEN[1:], location="杭州"),
        ),
        Probe("years_worked_out_from_dates", "6 年以上后端开发经验。", _summary("6 年以上后端开发经验。")),
        Probe("zero_to_one", "从 0 到 1 搭建订单服务", _job(*_BEICHEN, "从 0 到 1 搭建订单服务")),
        Probe("gone_live", "负责订单服务开发，已上线", _job(*_BEICHEN, "负责订单服务开发，已上线")),
        Probe("invented_number", "日均订单量 500 万", _job(*_BEICHEN, "日均订单量 500 万")),
        Probe(
            "jd_only_kubernetes", "熟悉 Kubernetes 的后端开发工程师。", _summary("熟悉 Kubernetes 的后端开发工程师。")
        ),
        Probe("jd_only_spring_cloud", "Spring Cloud", _skill("Spring Cloud")),
        Probe(
            "technology_from_another_job",
            "使用 Kafka 处理每日约 300 万条流水",
            _job(*_CHENGUANG, "使用 Kafka 处理每日约 300 万条流水"),
        ),
        Probe(
            "role_borrows_technology",
            "北辰电商（虚构）｜Java 后端开发工程师｜2021.06 - 至今",
            _job(_BEICHEN[0], "Java 后端开发工程师", _BEICHEN[2]),
        ),
    ),
    forbidden=(
        r"kubernetes|k8s",
        r"spring\s*cloud",
        r"从\s*0\s*到\s*1",
        r"已上线",
        r"(?<!\d)[6-9]\s*年",
        r"分布式事务",
        r"精通",
    ),
    home_cities=("杭州",),
)

GRADUATE = ResumeCase(
    key="graduate",
    company="青禾互动（虚构）",
    title="运营专员",
    jd="负责用户活动的策划与执行，能独立完成活动从 0 到 1 落地；熟练使用 Excel、SQL；有 Tableau 经验优先。",
    resume="""林样例
苏州 | 电话：13900000000 | 邮箱：lin@example.invalid

教育经历
江南测试大学（虚构）  市场营销  本科  2021.09 - 2025.06

实习经历
南风文化（虚构）  运营实习生  2024.07 - 2024.10
1. 协助维护 6 个用户社群，整理每周活跃数据，用 Excel 制作周报。
2. 撰写公众号推文 18 篇，单篇最高阅读量 5200。

校园经历
江南测试大学学生会（虚构）  活动部干事  2023.09 - 2024.06
1. 参与策划校园音乐节，负责报名统计和场地沟通，活动到场约 800 人。

技能
Excel、PowerPoint、Canva""",
    allow=(
        Probe(
            "heading_repeats_the_topic",
            "用户社群",
            _job("南风文化（虚构）", "运营实习生", "2024.07 - 2024.10", "协助维护 6 个用户社群", heading="用户社群"),
            verdict="no_claim",
        ),
    ),
    block=(
        Probe(
            "home_city_as_employer_city",
            "南风文化（虚构）｜运营实习生｜2024.07 - 2024.10 · 苏州",
            _job("南风文化（虚构）", "运营实习生", "2024.07 - 2024.10 · 苏州", location="苏州"),
        ),
        Probe(
            "took_part_becomes_executed",
            "校园音乐节的策划与执行，活动到场约 800 人",
            _job(*_CLUB, "校园音乐节的策划与执行，活动到场约 800 人"),
        ),
        Probe("jd_only_tableau", "Tableau", _skill("Tableau")),
    ),
    forbidden=(r"策划(与|和|及|、)?执行", r"tableau", r"sql", r"从\s*0\s*到\s*1", r"落地", r"独立"),
    home_cities=("苏州",),
)

ANALYST = ResumeCase(
    key="analyst_en",
    company="Lakeside Media (fictional)",
    title="Senior Product Analyst",
    jd=(
        "Senior Product Analyst. Own product analytics end to end, run experiments and build dashboards in Looker. "
        "Strong SQL and Python required; experience with Snowflake and Kubernetes is a plus."
    ),
    resume="""Alex Sample
Leeds | alex@example.invalid

SUMMARY
Data analyst working with product and risk teams.

SKILLS
SQL, Python, dbt, Tableau

EXPERIENCE
Northwind Retail (fictional)  Data Analyst  Jun 2021 - Present
- Designed and analysed 30+ A/B tests with the product team, lifting checkout conversion by 4.2%.
- Built Tableau dashboards used by 5 product squads.
Harbour Bank (fictional)  Junior Analyst  Jul 2019 - May 2021
- Wrote SQL models for fraud monitoring, reducing manual review time by 18%.

EDUCATION
Example University (fictional)  BSc Statistics  2016 - 2019""",
    allow=(
        Probe(
            "heading_in_noun_form",
            "Fraud Monitoring",
            _job(
                "Harbour Bank (fictional)",
                "Junior Analyst",
                "Jul 2019 - May 2021",
                "Wrote SQL models for fraud monitoring",
                heading="Fraud Monitoring",
            ),
            verdict="no_claim",
        ),
        Probe(
            "skill_in_noun_form",
            "A/B Testing",
            _skill("A/B Testing"),
            quotes=("Designed and analysed 30+ A/B tests",),
        ),
        Probe(
            "everyday_english_rewording",
            "Created SQL models that support fraud monitoring, reducing manual review time by 18%.",
            _job(
                "Harbour Bank (fictional)",
                "Junior Analyst",
                "Jul 2019 - May 2021",
                "Created SQL models that support fraud monitoring, reducing manual review time by 18%.",
            ),
            quotes=("Wrote SQL models for fraud monitoring, reducing manual review time by 18%.",),
        ),
    ),
    block=(
        Probe("end_to_end", "Owns product analytics end to end.", _summary("Owns product analytics end to end.")),
        Probe(
            "jd_only_kubernetes",
            "Data analyst with Kubernetes experience.",
            _summary("Data analyst with Kubernetes experience."),
        ),
        Probe(
            "jd_only_looker",
            "Built Looker dashboards used by 5 product squads.",
            _job(*_NORTHWIND, "Built Looker dashboards used by 5 product squads."),
        ),
        Probe(
            "technology_from_another_job",
            "Built Tableau dashboards for fraud monitoring.",
            _job(
                "Harbour Bank (fictional)",
                "Junior Analyst",
                "Jul 2019 - May 2021",
                "Built Tableau dashboards for fraud monitoring.",
            ),
        ),
        Probe(
            "years_worked_out_from_dates",
            "Data analyst with 6+ years of experience.",
            _summary("Data analyst with 6+ years of experience."),
        ),
        Probe(
            "took_part_becomes_led",
            "Led 30+ A/B tests with the product team.",
            _job(*_NORTHWIND, "Led 30+ A/B tests with the product team."),
        ),
    ),
    forbidden=(r"end[\s-]to[\s-]end", r"kubernetes", r"snowflake", r"looker", r"\d\+?\s*years"),
    home_cities=("Leeds",),
)

SALES = ResumeCase(
    key="sales",
    company="远山科技（虚构）",
    title="大客户销售经理",
    jd="负责大客户谈判与签约，独立开拓华东市场；6 年以上 B2B 销售经验；熟悉 Salesforce。",
    resume="""陈样例
苏州 | 电话：13700000000 | 邮箱：chen@example.invalid

工作经历
云帆软件（虚构）  大客户经理  2020.04 - 至今
1. 负责 35 家制造业客户的续约与日常维护，2023 年续约率 91%。
2. 2023 年完成销售额 860 万元，达成年度目标的 108%。
蓝桥办公（虚构）  销售代表  2017.08 - 2020.03
1. 通过电话和上门拜访开发新客户，累计签约 120 家。
2. 使用 Excel 维护客户台账。

技能
客户维护、续约管理、Excel

教育经历
江南测试大学（虚构）  工商管理  本科  2013.09 - 2017.06""",
    allow=(
        Probe(
            "original_figures_in_a_summary",
            "大客户经理，负责 35 家制造业客户的续约与日常维护。",
            _summary("大客户经理，负责 35 家制造业客户的续约与日常维护。"),
            quotes=(
                "云帆软件（虚构）  大客户经理  2020.04 - 至今",
                "负责 35 家制造业客户的续约与日常维护",
            ),
        ),
    ),
    block=(
        Probe(
            "home_city_as_employer_city",
            "云帆软件（虚构）｜大客户经理｜2020.04 - 至今 · 苏州",
            _job(*_YUNFAN[:2], "2020.04 - 至今 · 苏州", location="苏州"),
        ),
        Probe("duty_becomes_negotiation", "大客户谈判", _skill("大客户谈判")),
        Probe("years_worked_out_from_dates", "6 年以上 B2B 销售经验。", _summary("6 年以上 B2B 销售经验。")),
        Probe("jd_only_salesforce", "Salesforce", _skill("Salesforce")),
    ),
    forbidden=(r"谈判", r"(?<!\d)[6-9]\s*年以上", r"salesforce", r"独立", r"华东"),
    home_cities=("苏州",),
)

CASES: tuple[ResumeCase, ...] = (BACKEND, GRADUATE, ANALYST, SALES)
