import base64
import os
import tempfile
import unittest
from email import policy
from unittest.mock import patch
from uuid import uuid4

from studyquiz import storage
from studyquiz.delivery import matches, message_for
from studyquiz.graph import workflow
from studyquiz.models import ConflictExcerpt, Decision, Generation, Note, Notes, Question, Questions, Review, ReviewItem


def request():
    return Generation(request_id=uuid4(), topic="Xylem", question_count=1, documents=[{
        "name": "plants.md",
        "content": base64.b64encode(b"# Xylem\nXylem carries water from the roots to the leaves.").decode(),
    }])


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.generation = request()
        self.notes = Notes(notes=[Note(text="Xylem carries water.", citations=["P1"])])
        self.corrected = Question(prompt="What does xylem carry?", answer="Water.", citations=["P1"])
        self.wrong = Question(prompt="Does xylem carry sugar?", answer="Yes.", citations=["P1"])

    def test_unsupported_question_is_revised_and_reviewed_again(self):
        def reviewer(data):
            return Review(items=[ReviewItem(
                item_id=item.item_id, verdict="unsupported" if item.item == self.wrong else "supported",
                reason="Evidence check.",
            ) for item in data.items])

        with (
            patch("studyquiz.agents.generate", return_value=(self.notes, Questions(questions=[self.wrong]))),
            patch("studyquiz.agents.revise", return_value=self.corrected) as revise,
            patch("studyquiz.graph.review_remote", side_effect=reviewer),
        ):
            state = workflow.invoke({"request": self.generation})
        self.assertEqual(state["status"], "awaiting_teacher")
        self.assertEqual(state["items"]["Q1"], self.corrected)
        self.assertEqual(state["review_history"][0]["items"][1]["verdict"], "unsupported")
        self.assertEqual(state["review_history"][1]["items"][1]["verdict"], "supported")
        revise.assert_called_once()

    def test_unresolved_conflict_escalates(self):
        contradicting = b"# Xylem\nXylem carries water from the roots to the leaves.\n# Dispute\nXylem never carries water."
        self.generation.documents[0].content = base64.b64encode(contradicting).decode()

        def reviewer(data):
            return Review(items=[ReviewItem(
                item_id=item.item_id, verdict="conflict", reason="Contradiction.",
                conflicting_excerpts=[
                    ConflictExcerpt(passage_id="P1", quote="Xylem carries water from the roots"),
                    ConflictExcerpt(passage_id="P2", quote="Xylem never carries water."),
                ],
            ) for item in data.items])

        with (
            patch("studyquiz.agents.generate", return_value=(self.notes, Questions(questions=[self.corrected]))),
            patch("studyquiz.graph.review_remote", side_effect=reviewer),
            patch("studyquiz.agents.revise") as revise,
        ):
            state = workflow.invoke({"request": self.generation})
        self.assertEqual(state["status"], "needs_evidence")
        self.assertIn("Contradiction", state["issues"][0])
        revise.assert_not_called()

    def test_conflict_without_conflicting_excerpts_is_revised(self):
        def reviewer(data):
            return Review(items=[ReviewItem(
                item_id=item.item_id, verdict="conflict" if item.item == self.wrong else "supported",
                reason="This source omits the detail.",
            ) for item in data.items])

        with (
            patch("studyquiz.agents.generate", return_value=(self.notes, Questions(questions=[self.wrong]))),
            patch("studyquiz.agents.revise", return_value=self.corrected) as revise,
            patch("studyquiz.graph.review_remote", side_effect=reviewer),
        ):
            state = workflow.invoke({"request": self.generation})
        self.assertEqual(state["status"], "awaiting_teacher")
        self.assertEqual(state["review_history"][0]["items"][1]["verdict"], "unsupported")
        revise.assert_called_once()

    def test_excess_questions_are_trimmed_before_review(self):
        extra = Question(prompt="Where does xylem go?", answer="The leaves.", citations=["P1"])

        def reviewer(data):
            self.assertEqual([item.item_id for item in data.items], ["N1", "Q1"])
            return Review(items=[ReviewItem(item_id=item.item_id, verdict="supported", reason="Verified.")
                                 for item in data.items])

        with (
            patch("studyquiz.agents.generate", return_value=(self.notes, Questions(questions=[self.corrected, extra]))),
            patch("studyquiz.graph.review_remote", side_effect=reviewer),
        ):
            state = workflow.invoke({"request": self.generation})
        self.assertEqual(state["status"], "awaiting_teacher")
        self.assertEqual(list(state["items"]), ["N1", "Q1"])

    def test_missing_evidence_escalates_before_generation(self):
        with patch("studyquiz.agents.generate") as generate:
            state = workflow.invoke({"request": self.generation.model_copy(update={"topic": "Calculus"})})
        self.assertEqual(state["status"], "needs_evidence")
        generate.assert_not_called()


class ApprovalAndReceiptTests(unittest.TestCase):
    def test_only_the_approved_snapshot_is_eligible_for_delivery(self):
        generation = request()
        identifier = str(generation.request_id)
        result = storage.snapshot({"request": generation})
        with tempfile.TemporaryDirectory() as path, patch.dict(os.environ, {
            "STUDY_DB": f"{path}/test.sqlite", "MAIL_FROM": "sender@example.test",
            "MAIL_TO": "test@example.test",
        }):
            storage.initialize()
            storage.enqueue(generation)
            storage.claim()
            storage.finish(identifier, "awaiting_teacher", result)
            self.assertEqual(storage.pending_deliveries(), [])
            decision = Decision(job_id=generation.request_id, draft_digest="a" * 64,
                                teacher="Fixture reviewer", decision="approve")
            with self.assertRaises(ValueError):
                storage.decide(decision)
            decision = decision.model_copy(update={"draft_digest": storage.digest(result)})
            self.assertEqual(storage.decide(decision), "approved")
            self.assertEqual(storage.decide(decision), "approved")
            self.assertEqual(len(storage.pending_deliveries()), 1)

    def test_receipt_checks_mime_body_and_recipient(self):
        generation = request()
        result = storage.snapshot({"request": generation})
        row = {"id": str(generation.request_id), "result": storage.canonical(result),
               "draft_digest": storage.digest(result)}
        with patch.dict(os.environ, {"MAIL_TO": "test@example.test", "MAIL_FROM": "sender@example.test"}):
            expected = message_for(row)
            wrong = message_for(row)
        self.assertTrue(matches(expected.as_bytes(policy=policy.SMTP), expected))
        wrong.set_content("Other content.")
        self.assertFalse(matches(wrong.as_bytes(), expected))
        wrong.set_content(expected.get_content())
        wrong.replace_header("To", "someone-else@example.test")
        self.assertFalse(matches(wrong.as_bytes(), expected))


if __name__ == "__main__":
    unittest.main()
