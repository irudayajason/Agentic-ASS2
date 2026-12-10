import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from studyquiz import browser, storage
from studyquiz.api import app
from studyquiz.models import StoredGeneration


class BrowserUploadTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        path = self.directory.name
        settings = patch.dict(os.environ, {
            "STUDY_DB": f"{path}/db.sqlite", "STUDY_UPLOADS": f"{path}/uploads",
            "LLM_BASE_URL": "http://localhost:11434/v1", "LLM_API_KEY": "ollama",
        })
        settings.start()
        self.addCleanup(settings.stop)
        storage.initialize()
        self.client = TestClient(app)
        self.job_id = str(uuid4())

    def upload(self, text=b"Orbit means one complete trip around an object.", origin=None):
        headers = {"X-StudyQuiz": "1"}
        if origin:
            headers["Origin"] = origin
        return self.client.post("/ui/jobs", headers=headers, data={
            "topic": "Orbit", "question_count": "1", "request_id": self.job_id,
        }, files={"files": ("lesson.txt", text, "text/plain")})

    def test_staged_upload_survives_a_workflow_outage(self):
        error = browser.HTTPException(503, "Workflow offline.")
        with patch("studyquiz.browser.workflow_call", side_effect=error):
            response = self.upload()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "uploaded")
        self.assertIsNone(storage.claim())
        self.assertEqual(storage.activate(self.job_id), "queued")
        request = storage.claim()
        self.assertIsInstance(request, StoredGeneration)
        self.assertEqual(str(request.request_id), self.job_id)
        self.assertTrue((browser.uploads_directory() / str(request.documents[0].file_id)).is_file())

    def test_same_file_can_retry_but_new_content_cannot_reuse_job_id(self):
        def workflow(_path, body):
            return {"id": body["upload_job_id"], "status": storage.activate(body["upload_job_id"])}

        with patch("studyquiz.browser.workflow_call", side_effect=workflow):
            self.assertEqual(self.upload().status_code, 202)
            self.assertEqual(self.upload().status_code, 202)
            self.assertEqual(self.upload(b"A different document.").status_code, 409)
        self.assertEqual(len(list(browser.uploads_directory().iterdir())), 1)

    def test_cross_origin_submission_is_rejected(self):
        self.assertEqual(self.upload(origin="https://other.example").status_code, 403)
        self.assertIsNone(storage.get_request(self.job_id))


if __name__ == "__main__":
    unittest.main()
