import base64
import binascii
import io
import math
import os
import re
from collections import Counter
from pathlib import Path, PurePath

from pypdf import PdfReader

from .models import MAX_BATCH_BYTES, MAX_FILE_BYTES, Passage, StoredUpload, Upload

TOKEN = re.compile(r"[^\W_]+", re.UNICODE)
STOP_WORDS = set("a an and are as at be but by for from how in is it of on or that the their to what when where which who why with".split())


class EvidenceError(ValueError):
    pass


def tokenize(text):
    return [word for word in TOKEN.findall(text.casefold()) if word not in STOP_WORDS]


def text_sections(text):
    section = "Document"
    lines = []
    for line in text.splitlines():
        heading = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", line)
        if heading:
            if lines:
                yield f"section {section}", "\n".join(lines)
            section, lines = heading.group(1), []
        else:
            lines.append(line)
    if lines:
        yield f"section {section}", "\n".join(lines)


def uploads_directory():
    return Path(os.getenv("STUDY_UPLOADS", "data/uploads"))


def read_documents(documents: list[Upload] | list[StoredUpload]):
    passages = []
    warnings = []
    seen = set()
    total = 0
    for doc in documents:
        key = doc.name.casefold()
        if key in seen:
            raise EvidenceError(f"Upload unique filenames. Duplicate: {doc.name}")
        seen.add(key)
        try:
            data = (uploads_directory().joinpath(str(doc.file_id)).read_bytes()
                    if isinstance(doc, StoredUpload) else base64.b64decode(doc.content, validate=True))
        except (binascii.Error, ValueError, OSError) as exc:
            raise EvidenceError(f"Invalid file encoding for {doc.name}") from exc
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_BATCH_BYTES:
            raise EvidenceError("Uploads may contain up to 50 MB per file and 100 MB total.")
        extension = PurePath(doc.name).suffix.lower()
        try:
            if extension == ".pdf":
                reader = PdfReader(io.BytesIO(data))
                if reader.is_encrypted:
                    raise EvidenceError(f"{doc.name} is encrypted. Upload an unlocked copy.")
                sections = ((f"page {i}", page.extract_text() or "")
                            for i, page in enumerate(reader.pages, 1))
            elif extension in {".md", ".txt"}:
                sections = text_sections(data.decode("utf-8-sig"))
            else:
                raise EvidenceError(f"Unsupported format for {doc.name}. Upload PDF, Markdown or UTF-8 text.")
            before = len(passages)
            for location, text in sections:
                words = text.split()
                if not words and extension == ".pdf":
                    warnings.append(f"{doc.name}, {location} has no extractable text.")
                for start in range(0, len(words), 140):
                    passages.append(Passage(
                        id=f"P{len(passages) + 1}", source=doc.name, location=location,
                        text=" ".join(words[start:start + 175]),
                    ))
                    if len(passages) > 20000:
                        raise EvidenceError("The uploads exceed the 20,000 text passage limit. Upload the relevant chapters as separate jobs.")
                    if start + 175 >= len(words):
                        break
            if len(passages) == before:
                raise EvidenceError(f"No extractable text in {doc.name}. Upload a text-based copy.")
        except EvidenceError:
            raise
        except Exception as exc:
            raise EvidenceError(f"Could not read {doc.name} as {extension}.") from exc
    return passages, warnings


class Retrieval:
    def __init__(self, passages: list[Passage]):
        self.passages = {p.id: p for p in passages}
        self.terms = {p.id: Counter(tokenize(p.text)) for p in passages}
        self.lengths = {key: sum(terms.values()) for key, terms in self.terms.items()}
        self.average = max(1, sum(self.lengths.values()) / max(1, len(passages)))
        self.frequency = Counter(word for terms in self.terms.values() for word in terms)

    def search(self, query: str, limit: int = 8):
        words = set(tokenize(query))
        scores = []
        for key, terms in self.terms.items():
            normalization = 1.5 * (0.25 + 0.75 * self.lengths[key] / self.average)
            score = sum(
                math.log1p((len(self.terms) - self.frequency[word] + 0.5) /
                           (self.frequency[word] + 0.5))
                * (terms[word] * 2.5) / (terms[word] + normalization)
                for word in words if word in terms
            )
            if score:
                scores.append((score, key))
        scores.sort(key=lambda entry: (-entry[0], int(entry[1][1:])))
        return [self.passages[key] for _, key in scores[:limit]]
