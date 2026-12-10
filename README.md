# StudyQuiz

Generate study notes and a short-answer quiz from course files. Every note and answer includes the original filename and page or section. A teacher reviews the cited passages before the system releases the final copy.

## Run locally

Requires Docker Compose, Python 3 on the host for the CLI, and either Ollama or an OpenAI-compatible model endpoint with structured output support.

```sh
python3 cli.py init
ollama pull qwen2.5:7b
docker compose up --build -d --remove-orphans
docker compose logs -f n8n
```

Start Ollama before running generation. Docker Desktop resolves the default host endpoint at `host.docker.internal:11434`. For an API, set `LLM_BASE_URL`, `LLM_MODEL` (for example, `gpt-4.1-mini`), and `LLM_API_KEY` in `.env` before starting Compose. The selected provider receives retrieved course passages and draft content. The default Ollama setup keeps those requests local.

Open [StudyQuiz](http://127.0.0.1:8501) to upload files, generate a sample quiz, review citations, and check verified delivery. The browser interface uses plain HTML, CSS, and JavaScript with no frontend build step. To approve a draft from the browser, enter the teacher token from your local `.env`. Set `STUDYQUIZ_WEB_PORT` in `.env` to change the browser port.

The workflow is imported and published on first startup. Open [n8n](http://localhost:5678) to inspect it or [Mailpit](http://localhost:8025) to see the local test inbox. Use `N8N_HOST_PORT` or `MAILPIT_HOST_PORT` in `.env` if those ports are in use.

## Generate and approve

```sh
python3 cli.py submit --topic 'Xylem phloem stomata transpiration' --questions 3 examples/plant-transport.md
python3 cli.py wait JOB_ID
python3 cli.py preview JOB_ID
```

Replace `JOB_ID` with the submission ID. Local generation and review can take several minutes. The teacher reviews the draft and evidence, then copies its digest into one of these commands.

```sh
python3 cli.py approve JOB_ID --digest DRAFT_DIGEST --teacher 'Teacher name'
python3 cli.py reject JOB_ID --digest DRAFT_DIGEST --teacher 'Teacher name' --comment 'What should change'
```

`approve` and `reject` require the teacher token. A student can submit and read their job using the submit token. Keep `.env` on the local admin machine. For separate operators, give each only the token for their role and set `STUDYQUIZ_N8N_URL` in their shell. The workshop instance uses shared role tokens and should be hosted only for trusted users. A new submission after rejection or an evidence escalation creates a new reviewable draft.

```sh
python3 cli.py wait JOB_ID --receipt
python3 cli.py export JOB_ID approved-study-guide.md
```

n8n checks for approved outputs every minute. A verified receipt includes the inbox record ID, Message-ID, recipient, verification time and approved draft digest. In Mailpit, search for the job ID and inspect the received message. The test inbox captures actual SMTP messages addressed to `teacher-test@example.test`. For delivery to an external test inbox, use the configuration below.

## Workflow

| Step | Responsibility |
| --- | --- |
| Submit | The browser uploads course files directly to the app. The app stores them on disk and forwards a small job ID to n8n, which triggers generation. |
| Retrieve | LangGraph indexes the supplied material using BM25. PDF passages retain page numbers. Markdown retains section headings. Plain text has a document-level section. |
| Draft | A sequential CrewAI crew passes the Content Analyst's notes to the Quiz Creator. Both agents receive retrieved evidence. |
| Review and revise | LangGraph reaches the Accuracy Reviewer through the A2A SDK server in a separate container. The specialist receives cited passages and searches performed independently for each item. Unsupported items go back to the responsible agent for up to two revisions and are reviewed again. |
| Escalate | Missing evidence, unresolved conflicts or an unavailable reviewer produce `needs_evidence` with issues and available review history. Add evidence by submitting a new guide, or retry with the same files after correcting a workflow issue. |
| Finalize | A teacher submits an explicit decision for a particular draft digest. n8n writes the decision and immutable approved result through the SQLite-backed API. |
| Deliver | n8n calls the bounded delivery action, which sends by SMTP and polls Mailpit or IMAP. Verification reads the received message and matches its Message-ID, recipient, subject and complete study guide. |

PDF, Markdown and UTF-8 text are supported. Text-only PDF extraction requires selectable text. A PDF page without extracted text is reported to the teacher. Each job accepts up to six files, 50 MB (50,000,000 bytes) per file, and 100 MB combined. PDFs may have any page count within the 20,000 extracted-passage limit. Upload a searchable copy for image-only scans, and unlock password-protected PDFs first. The quiz contains one to ten questions. Use terms from the source section when setting the topic. Retrieve and inspect the approval state and review history with `python3 cli.py status JOB_ID`.

The database, original uploads, n8n setup and test inbox survive container restarts through Compose volumes. A repeated CLI submission with the same request ID and files returns the existing job. If n8n is unavailable during upload, the browser keeps the files and offers a retry on the saved job. SMTP requests with an uncertain outcome are checked against the inbox without automatically sending a duplicate. Jobs still unverified after 15 minutes are marked `needs_delivery_review`.

## External SMTP and IMAP test inbox

Set these values in the private `.env`, then restart the stack.

| Variables | Value |
| --- | --- |
| `MAIL_FROM`, `MAIL_TO` | Authorized sender and dedicated test recipient addresses |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY` | Provider relay, typically port 587 with `starttls` or 465 with `tls` |
| `SMTP_USER`, `SMTP_PASSWORD` | Relay credentials |
| `RECEIPT_PROVIDER` | `imap` |
| `IMAP_HOST`, `IMAP_PORT` | Recipient provider's IMAP-over-TLS server, typically port 993 |
| `IMAP_USER`, `IMAP_PASSWORD`, `IMAP_MAILBOX` | Credentials and mailbox for the test recipient, usually `INBOX` |

Use this configuration for newly approved jobs. Keep mail settings unchanged while delivery is pending so the verifier searches the intended recipient and Message-ID. Choose a mailbox that supports password or app-password authentication over TLS.

## Verification

```sh
docker compose run --rm -v "$PWD/tests:/app/tests:ro" app python -m unittest discover -s tests -v
```

The focused tests exercise staged upload recovery, idempotent retries, exact question counts, revision, conflict and missing-evidence escalation, digest-bound approval, and MIME receipt matching. To test the full workflow, submit the example above, review it, approve it, and wait for `delivery_status: verified`. The Mailpit inbox gives independent evidence of receipt.

The bundled local run used Ollama and the separate A2A reviewer to produce the [sample study guide](examples/verified-sample.md). After a test-only approval, n8n sent it over SMTP to Mailpit. The [inbox receipt](examples/receipt.json) records the matching Message-ID, draft digest and received MIME hash.

The rebuilt browser workflow also passed an end-to-end test with a 50,000,000-byte synthetic PDF. A 50,000,001-byte PDF was rejected. The [PDF-derived guide](examples/verified-50mb-sample.md) cites page 1, and its [verified SMTP receipt](examples/receipt-50mb.json) confirms the downloaded guide and inbox message matched after test-only approval.

Protocol and workflow references are available in the [A2A v0.3 specification](https://a2a-protocol.org/v0.3.0/specification/), [n8n publishing CLI](https://docs.n8n.io/hosting/cli-commands/), and [Mailpit Inbox API](https://mailpit.axllent.org/docs/api-v1/).
