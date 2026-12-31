"""Pydantic models for structured resume data."""

from typing import Annotated, Optional

from pydantic import BaseModel, BeforeValidator

# Text that may be missing from the source resume. Missing means blank, so the
# model never has to invent a value just to satisfy the schema.
OptionalText = Annotated[str, BeforeValidator(lambda v: "" if v is None else v)]


class ContactInfo(BaseModel):
    """Contact information for the resume sidebar."""

    location: OptionalText = ""
    phone: OptionalText = ""
    email: OptionalText = ""
    github: Optional[str] = None
    twitter: Optional[str] = None
    youtube: Optional[str] = None
    telegram: Optional[str] = None
    wechat: Optional[str] = None
    linkedin: Optional[str] = None


class SkillItem(BaseModel):
    """A single skill tag."""

    name: str
    accent: bool = False


class SkillGroup(BaseModel):
    """A group of skills under a domain label."""

    domain: str
    items: list[SkillItem]


class Education(BaseModel):
    """Education entry."""

    school: str
    degree: OptionalText = ""
    dates: OptionalText = ""


class Project(BaseModel):
    """Personal project entry."""

    name: str
    status: OptionalText = ""
    url: Optional[str] = None
    description: OptionalText = ""
    points: list[str] = []


class SubProject(BaseModel):
    """Sub-project within a work experience entry."""

    name: OptionalText = ""
    points: list[str]


class Experience(BaseModel):
    """Work experience entry with sub-projects."""

    company: str
    dates: OptionalText = ""
    role: OptionalText = ""
    sub_projects: list[SubProject] = []


class ResumeData(BaseModel):
    """Complete structured resume data for PDF generation."""

    name_zh: OptionalText = ""
    name_en: OptionalText = ""
    current_focus: OptionalText = ""
    contact: ContactInfo = ContactInfo()
    skills: list[SkillGroup] = []
    education: list[Education] = []
    summary: OptionalText = ""
    projects: list[Project] = []
    experience: list[Experience] = []
