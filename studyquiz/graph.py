import logging
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from . import agents
from .a2a_client import review_remote
from .models import Generation, Note, Passage, Question, ReviewItem, ReviewItemInput, ReviewRequest, StoredGeneration
from .rag import EvidenceError, Retrieval, read_documents

logger = logging.getLogger(__name__)
MAX_REVISIONS = 2


class StudyState(TypedDict, total=False):
    request: Generation | StoredGeneration
    corpus: list[Passage]
    context: list[Passage]
    warnings: list[str]
    items: dict[str, Note | Question]
    review: list[ReviewItem]
    review_history: list[dict]
    review_evidence: set[str]
    revisions: int
    issues: list[str]
    status: str


def retrieve(state: StudyState):
    request = state["request"]
    try:
        corpus, warnings = read_documents(request.documents)
        context = Retrieval(corpus).search(request.topic, limit=6)
        if not context:
            raise EvidenceError(f"No matching passages for {request.topic!r}. Supply relevant material or use a topic stated in the sources.")
    except EvidenceError as exc:
        return {"issues": [str(exc)]}
    return {"corpus": corpus, "context": context, "warnings": warnings,
            "review_history": [], "revisions": 0}


def generate(state: StudyState):
    request = state["request"]
    notes, quiz = agents.generate(request.topic, request.question_count, state["context"])
    unique = {}
    for question in quiz.questions:
        unique.setdefault(question_key(question), question)
    if len(unique) < request.question_count:
        extra = agents.add_questions(request.topic, request.question_count - len(unique),
                                     state["context"], notes, list(unique.values()))
        for question in extra.questions:
            unique.setdefault(question_key(question), question)
    questions = list(unique.values())[:request.question_count]
    items = {f"N{i}": note for i, note in enumerate(notes.notes, 1)}
    items.update({f"Q{i}": question for i, question in enumerate(questions, 1)})
    issues = []
    if len(questions) < request.question_count:
        issues.append(f"Found {len(questions)} distinct questions. Provide more evidence or request fewer questions.")
    return {"items": items, "issues": issues}


def question_key(item):
    return " ".join(item.prompt.casefold().split()).rstrip("?.!")


def item_query(item):
    return item.text if isinstance(item, Note) else f"{item.prompt} {item.answer}"


def vet_conflict(finding, entry):
    if finding.verdict != "conflict":
        return finding
    passages = {p.id: p.text for p in entry.passages}
    excerpts = finding.conflicting_excerpts
    valid = len({excerpt.passage_id for excerpt in excerpts}) == 2 and all(
        len(excerpt.quote) >= 12 and " ".join(excerpt.quote.split()).casefold()
        in " ".join(passages.get(excerpt.passage_id, "").split()).casefold()
        for excerpt in excerpts
    )
    if valid:
        return finding
    return finding.model_copy(update={"verdict": "unsupported", "conflicting_excerpts": []})


def inspect(state: StudyState):
    retrieval = Retrieval(state["corpus"])
    findings = {}
    previously_supported = {item.item_id: item for item in state.get("review", [])
                            if item.verdict == "supported"}
    review_inputs = []
    seen = set()
    topic = state["request"].topic
    for item_id, item in state["items"].items():
        cited = [retrieval.passages[c] for c in item.citations if c in retrieval.passages]
        signature = question_key(item) if isinstance(item, Question) else None
        reason = None
        if len(cited) != len(item.citations):
            reason = "Includes a passage ID that does not exist in the uploaded evidence."
        elif signature is not None and signature in seen:
            reason = "Duplicates an earlier question."
        if signature is not None:
            seen.add(signature)
        if reason:
            findings[item_id] = ReviewItem(item_id=item_id, verdict="unsupported", reason=reason)
            continue
        if item_id in previously_supported:
            findings[item_id] = previously_supported[item_id]
            continue
        cited_ids = set(item.citations)
        extra = [p for p in retrieval.search(item_query(item), limit=8) if p.id not in cited_ids]
        review_inputs.append(ReviewItemInput(item_id=item_id, item=item, passages=cited + extra[:2]))
    batches = []
    batch = []
    passage_words = {}
    for entry in review_inputs:
        next_passages = {p.id: len(p.text.split()) for p in entry.passages}
        if batch and (len(batch) == 6 or sum((passage_words | next_passages).values()) > 1000):
            batches.append(batch)
            batch, passage_words = [], {}
        batch.append(entry)
        passage_words.update(next_passages)
    if batch:
        batches.append(batch)
    try:
        for batch in batches:
            checked = review_remote(ReviewRequest(topic=topic, items=batch)).items
            if sorted(r.item_id for r in checked) != sorted(r.item_id for r in batch):
                raise ValueError("Expected exactly one A2A verdict per requested item.")
            entries = {entry.item_id: entry for entry in batch}
            findings.update({finding.item_id: vet_conflict(finding, entries[finding.item_id])
                             for finding in checked})
    except Exception:
        logger.exception("A2A review could not be completed")
        return {"issues": ["Accuracy Reviewer could not complete verification. Check the specialist and rerun."]}
    ordered = [findings[key] for key in state["items"]]
    checked_evidence = {p.id for entry in review_inputs for p in entry.passages}
    return {"review": ordered, "review_evidence": state.get("review_evidence", set()) | checked_evidence,
            "review_history": [
        *state["review_history"],
        {"round": state["revisions"] + 1, "items": [finding.model_dump() for finding in ordered]},
    ]}


def review_route(state: StudyState):
    if state.get("issues"):
        return "escalate"
    verdicts = {finding.verdict for finding in state["review"]}
    if verdicts == {"supported"}:
        return "teacher_review"
    if "conflict" in verdicts or state["revisions"] >= MAX_REVISIONS:
        return "escalate"
    return "revise"


def revise(state: StudyState):
    items = state["items"].copy()
    retrieval = Retrieval(state["corpus"])
    topic = state["request"].topic
    for finding in state["review"]:
        if finding.verdict != "unsupported":
            continue
        item = items[finding.item_id]
        passages = {p.id: p for p in [
            *retrieval.search(item_query(item), limit=3), *state["context"][:3],
        ]}
        items[finding.item_id] = agents.revise(
            "note" if isinstance(item, Note) else "question", item, finding.reason,
            list(passages.values()), topic,
        )
    return {"items": items, "revisions": state["revisions"] + 1}


def escalate(state: StudyState):
    issues = state.get("issues") or [
        f"{finding.item_id} ({finding.verdict}): {finding.reason}"
        for finding in state.get("review", []) if finding.verdict != "supported"
    ]
    return {"issues": issues, "status": "needs_evidence"}


def teacher_review(_state: StudyState):
    return {"status": "awaiting_teacher"}


def build_graph():
    graph = StateGraph(StudyState)
    for node in (retrieve, generate, inspect, revise, escalate, teacher_review):
        graph.add_node(node.__name__, node)
    graph.add_edge(START, "retrieve")
    for node, successor in (("retrieve", "generate"), ("generate", "inspect")):
        routes = {"escalate": "escalate", "continue": successor}
        graph.add_conditional_edges(node, lambda state: "escalate" if state.get("issues") else "continue", routes)
    graph.add_conditional_edges("inspect", review_route,
                                ["escalate", "teacher_review", "revise"])
    graph.add_edge("revise", "inspect")
    graph.add_edge("escalate", END)
    graph.add_edge("teacher_review", END)
    return graph.compile()


workflow = build_graph()
