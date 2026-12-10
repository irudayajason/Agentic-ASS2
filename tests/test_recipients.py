import base64
import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from pydantic import ValidationError

from studyquiz import delivery, storage
from studyquiz.models import Decision, Generation


class RecipientTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = patch.dict(os.environ, {
            "STUDY_DB": f"{directory.name}/test.sqlite",
            "MAIL_FROM": "owner@example.test", "MAIL_TO": "default@example.test",
            "RECEIPT_PROVIDER": "mailpit",
        })
        config.start()
        self.addCleanup(config.stop)
        storage.initialize()
        request = Generation(
            request_id=uuid4(), topic="Example", question_count=1,
            documents=[{"name": "lesson.txt", "content": base64.b64encode(b"Example").decode()}],
        )
        self.job_id = request.request_id
        storage.enqueue(request)
        storage.claim()
        self.result = storage.snapshot({"request": request})
        storage.finish(str(self.job_id), "awaiting_teacher", self.result)

    def decision(self, recipients, choice="approve"):
        return Decision(job_id=self.job_id, draft_digest=storage.digest(self.result),
                        teacher="Fixture teacher", decision=choice, recipients=recipients)

    def test_invalid_addresses_and_header_injection_are_rejected(self):
        for address in ("invalid", "name@example.test\r\nBcc: other@example.test", "a@example.test,b@example.test"):
            with self.subTest(address=address), self.assertRaises(ValidationError):
                self.decision([address])

    def test_rejected_draft_never_queues_recipients(self):
        storage.decide(self.decision(["first@example.test"], "reject"))
        self.assertEqual(storage.pending_deliveries(), [])

    def test_separate_recipients_each_receive_one_message_and_one_receipt(self):
        decision = self.decision(["first@example.test", "second@example.test", "FIRST@example.test"])
        self.assertEqual(storage.decide(decision), "approved")
        self.assertEqual(storage.decide(decision), "approved")
        with self.assertRaises(ValueError):
            storage.decide(self.decision(["new@example.test"]))
        with (
            patch("studyquiz.delivery.submit") as submit,
            patch("studyquiz.delivery.mailpit_receipt", return_value={"provider": "mailpit", "inbox_id": "fixture"}),
        ):
            delivery.check_pending()
            delivery.check_pending()
        messages = [args.args[0] for args in submit.call_args_list]
        self.assertCountEqual([str(message["To"]) for message in messages],
                              ["first@example.test", "second@example.test"])
        self.assertEqual(len({str(message["Message-ID"]) for message in messages}), 2)
        self.assertTrue(all(str(message["From"]) == "owner@example.test" for message in messages))
        job = storage.read(str(self.job_id))
        self.assertEqual(job["delivery_status"], "verified")
        self.assertEqual(len(job["deliveries"]), 2)
        self.assertTrue(all(item["receipt"]["recipient"] == item["recipient"] for item in job["deliveries"]))

    def test_imap_verification_only_runs_for_its_configured_inbox(self):
        storage.decide(self.decision(["test@example.test", "other@example.test"]))
        with (
            patch.dict(os.environ, {"RECEIPT_PROVIDER": "imap", "IMAP_RECEIPT_ADDRESS": "test@example.test"}),
            patch("studyquiz.delivery.submit") as submit,
            patch("studyquiz.delivery.imap_receipt", return_value={"provider": "imap", "inbox_id": "fixture"}) as verify,
        ):
            delivery.check_pending()
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(str(verify.call_args.args[0]["To"]), "test@example.test")
        verify.assert_called_once()
        job = storage.read(str(self.job_id))
        self.assertEqual(job["delivery_status"], "sent_unverified")
        self.assertEqual({item["recipient"]: item["delivery_status"] for item in job["deliveries"]},
                         {"test@example.test": "verified", "other@example.test": "sent_unverified"})
