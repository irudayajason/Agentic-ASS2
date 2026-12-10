from email.errors import HeaderParseError
from email.headerregistry import Address
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from typing_extensions import Annotated

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]
Answer = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=800)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


MAX_FILE_BYTES = 50_000_000
MAX_BATCH_BYTES = 100_000_000


class DocumentName(StrictModel):
    name: str = Field(min_length=1, max_length=120, pattern=r"^[^/\\\x00-\x1f\x7f]+$")


class Upload(DocumentName):
    content: str = Field(min_length=1, max_length=7_000_000)


class StoredUpload(DocumentName):
    file_id: UUID


class GenerationSpec(StrictModel):
    request_id: UUID
    topic: ShortText
    question_count: int = Field(default=5, ge=1, le=10)


class Generation(GenerationSpec):
    documents: list[Upload] = Field(min_length=1, max_length=6)


class StoredGeneration(GenerationSpec):
    documents: list[StoredUpload] = Field(min_length=1, max_length=6)


class StartGeneration(StrictModel):
    upload_job_id: UUID
    retry: bool = False


def normalize_recipients(values: list[str]) -> list[str]:
    unique = {}
    for value in values:
        email = value.strip()
        try:
            if not email or len(email) > 254 or not email.isascii() or any(ch.isspace() for ch in email):
                raise ValueError
            address = Address(addr_spec=email)
            if not address.username or not address.domain:
                raise ValueError
        except (ValueError, HeaderParseError) as exc:
            raise ValueError("Enter valid email addresses, separated by commas.") from exc
        unique.setdefault(address.addr_spec.casefold(), address.addr_spec)
    return list(unique.values())


class Decision(StrictModel):
    job_id: UUID
    draft_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    decision: Literal["approve", "reject"]
    teacher: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    comment: str = Field(default="", max_length=1000)
    recipients: list[str] = Field(default_factory=list)

    @field_validator("recipients")
    @classmethod
    def validate_recipients(cls, values: list[str]) -> list[str]:
        return normalize_recipients(values)


class Passage(StrictModel):
    id: str
    source: str
    location: str
    text: str


class Note(StrictModel):
    text: Answer
    citations: list[str] = Field(min_length=1, max_length=4)


class Notes(StrictModel):
    notes: list[Note] = Field(min_length=1, max_length=8)


class Question(StrictModel):
    prompt: ShortText
    answer: Answer
    citations: list[str] = Field(min_length=1, max_length=4)


class Questions(StrictModel):
    questions: list[Question] = Field(min_length=1, max_length=10)


class ConflictExcerpt(StrictModel):
    passage_id: ShortText
    quote: ShortText


class ReviewItem(StrictModel):
    item_id: ShortText
    verdict: Literal["supported", "unsupported", "conflict"]
    reason: ShortText
    conflicting_excerpts: list[ConflictExcerpt] = Field(default_factory=list, max_length=2)


class Review(StrictModel):
    items: list[ReviewItem] = Field(min_length=1, max_length=18)


class ReviewItemInput(StrictModel):
    item_id: str
    item: Note | Question
    passages: list[Passage]


class ReviewRequest(StrictModel):
    topic: ShortText
    items: list[ReviewItemInput] = Field(min_length=1, max_length=18)
