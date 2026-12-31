"""The PDF header separates only the contact fields that have a value."""

import re

import pytest

from app.schemas.resume import ResumeData
from app.services.resume_pdf_service import ResumePDFService

FULL = {"location": "上海", "phone": "100-0000-0000", "email": "test@example.invalid"}


def _header(contact: dict) -> str:
    data = ResumeData.model_validate(
        {
            "name_zh": "测试用户",
            "name_en": "",
            "current_focus": "",
            "contact": contact,
            "skills": [],
            "education": [],
            "summary": "",
            "projects": [],
            "experience": [],
        }
    )
    html = ResumePDFService()._env.get_template("resume.html.j2").render(resume=data)
    contact_html = re.search(r'<div class="contact">(.*?)</div>', html, re.S)[1]
    return " ".join(re.sub(r"<[^>]+>", "", contact_html).split())


def test_all_contact_fields():
    assert _header(FULL) == "上海 | 100-0000-0000 | test@example.invalid"


@pytest.mark.parametrize("missing", ["", "  ", None])
@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("location", "100-0000-0000 | test@example.invalid"),
        ("phone", "上海 | test@example.invalid"),
        ("email", "上海 | 100-0000-0000"),
    ],
)
def test_one_missing_field_leaves_no_separator(field, expected, missing):
    assert _header({**FULL, field: missing}) == expected


@pytest.mark.parametrize("field", ["location", "phone", "email"])
def test_omitted_field_is_accepted(field):
    contact = {k: v for k, v in FULL.items() if k != field}
    assert _header(contact) == " | ".join(contact.values())


def test_only_optional_links():
    assert _header({"github": "example"}) == "GitHub: example"
    assert _header({**FULL, "github": "example", "linkedin": "sample"}).endswith(
        "test@example.invalid | GitHub: example | LinkedIn: sample"
    )


def test_no_contact_at_all():
    assert _header({}) == ""
