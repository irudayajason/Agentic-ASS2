const byId = (id) => document.getElementById(id);
const newView = byId("workspace");
const jobView = byId("job-view");
const uploadInput = byId("files");
const fileList = byId("file-list");
const dropzone = byId("dropzone");
const tabs = [...document.querySelectorAll("[data-tab]")];
const pending = new Set(["queued", "running"]);
const ongoingDelivery = new Set(["queued", "submitting", "awaiting_receipt", "uncertain"]);
const states = {
  running: ["In progress", "Generation has started."],
  uploaded: ["Files saved", "The workflow is unavailable. Start generation when n8n is ready."],
  queued: ["Queued for generation", "This guide will start when the generation worker is free."],
  indexing: ["Reading course material", "Extracting text and finding source passages for your topic."],
  drafting: ["Drafting notes and quiz", "The Content Analyst and Quiz Creator are working from retrieved passages."],
  reviewing: ["Checking citations", "The Accuracy Reviewer is verifying the notes and answers."],
  revising: ["Revising the draft", "Unsupported items are revised and checked again."],
  awaiting_teacher: ["Ready for teacher review", "Check the study guide and cited passages before deciding."],
  approved: ["Approved study guide", "The approved copy is ready to download."],
  rejected: ["Draft rejected", "The draft is closed. Start a new study guide to revise it."],
  needs_evidence: ["Human review needed", "Resolve the evidence issue below, then submit a new guide."],
  failed: ["Generation failed", "Check the error below and try a new submission."],
};

let files = [];
let settings = {};
let job = null;
let currentId = null;
let activeTab = "guide";
let viewVersion = 0;
let pollTimer;
let submitting = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function message(id, text = "", error = false) {
  const node = byId(id);
  node.textContent = text;
  node.hidden = !text;
  node.classList.toggle("error", error);
}

function errorDetail(body, status) {
  if (typeof body?.detail === "string") return body.detail;
  if (Array.isArray(body?.detail)) return body.detail.map((item) => item.message).join(" ");
  return `StudyQuiz returned an error (HTTP ${status}). Please try again.`;
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    cache: "no-store",
    headers: { "X-StudyQuiz": "1", ...options.headers },
  });
  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error("The server returned an unexpected response. Please try again.");
  }
  if (!response.ok) {
    const error = new Error(errorDetail(payload, response.status));
    error.status = response.status;
    throw error;
  }
  return payload;
}

function recordLink(id) {
  return `/?job=${encodeURIComponent(id)}`;
}

async function refreshHistory() {
  const history = byId("history");
  try {
    const jobs = await api("/ui/jobs");
    const rows = jobs.map((record) => {
      const row = element("a", undefined, "history-row");
      row.href = recordLink(record.id);
      row.dataset.job = record.id;
      if (record.id === currentId) row.setAttribute("aria-current", "page");
      const title = element("span", record.topic, "title");
      title.title = record.topic;
      row.append(title, element("small", record.delivery_status === "verified"
        ? "Email receipt verified" : states[record.status]?.[0] || record.status));
      return row;
    });
    history.replaceChildren(...(rows.length ? rows : [element("p", "Your recent guides will appear here.", "muted")]));
  } catch {
    history.replaceChildren(element("p", "Recent guides could not be loaded.", "muted"));
  }
}

function renderFiles() {
  fileList.replaceChildren(...files.map((file, index) => {
    const row = element("li", undefined, "file-row");
    const amount = file.size >= 1_000_000 ? `${(file.size / 1_000_000).toFixed(1)} MB`
      : `${Math.max(1, Math.ceil(file.size / 1000))} KB`;
    const remove = element("button", "Remove");
    remove.type = "button";
    remove.setAttribute("aria-label", `Remove ${file.name}`);
    remove.addEventListener("click", () => {
      files.splice(index, 1);
      renderFiles();
    });
    row.append(element("span", file.name), element("span", amount, "size"), remove);
    return row;
  }));
}

function addFiles(items) {
  const errors = [];
  for (const file of items) {
    if (!/\.(pdf|md|txt)$/i.test(file.name) || !file.size) {
      errors.push(`${file.name} is empty or an unsupported file type.`);
    } else if (file.size > 50_000_000) {
      errors.push(`${file.name} exceeds 50 MB.`);
    } else if (files.some((item) => item.name.toLowerCase() === file.name.toLowerCase())) {
      errors.push(`${file.name} is already selected.`);
    } else if (files.length === 6 || files.reduce((sum, item) => sum + item.size, file.size) > 100_000_000) {
      errors.push("Choose up to six files with a combined size of 100 MB.");
      break;
    } else {
      files.push(file);
    }
  }
  renderFiles();
  message("submit-message", errors.join(" "), Boolean(errors.length));
}

uploadInput.addEventListener("change", () => {
  addFiles(uploadInput.files);
  uploadInput.value = "";
});
for (const event of ["dragenter", "dragover"]) {
  dropzone.addEventListener(event, (e) => {
    e.preventDefault();
    dropzone.classList.add("dragging");
  });
}
for (const event of ["dragleave", "drop"]) {
  dropzone.addEventListener(event, (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragging");
    if (event === "drop") addFiles(e.dataTransfer.files);
  });
}
window.addEventListener("dragover", (event) => event.preventDefault());
window.addEventListener("drop", (event) => event.preventDefault());

function uploadData(data) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/ui/jobs");
    xhr.setRequestHeader("X-StudyQuiz", "1");
    xhr.responseType = "json";
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) message("submit-message", `Uploading files… ${Math.round(100 * e.loaded / e.total)}%`);
    };
    xhr.upload.onload = () => message("submit-message", "Files uploaded. Starting the workflow…");
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300 && xhr.response?.id) resolve(xhr.response);
      else reject(new Error(errorDetail(xhr.response, xhr.status)));
    };
    xhr.onerror = () => reject(new Error("The connection dropped during the upload. Please try again."));
    xhr.send(data);
  });
}

async function submitJob(create) {
  if (submitting) return;
  submitting = true;
  byId("generate-button").disabled = true;
  byId("sample").disabled = true;
  try {
    const created = await create();
    byId("generate").reset();
    files = [];
    renderFiles();
    message("submit-message");
    await navigate(created.id);
    if (created.message) message("job-message", created.message, true);
  } catch (error) {
    message("submit-message", error.message, true);
  } finally {
    submitting = false;
    byId("generate-button").disabled = false;
    byId("sample").disabled = false;
  }
}

byId("generate").addEventListener("submit", (event) => {
  event.preventDefault();
  const topic = byId("topic").value.trim();
  if (!topic || !files.length) {
    message("submit-message", "Enter a topic and choose at least one course file.", true);
    (files.length ? byId("topic") : uploadInput).focus();
    return;
  }
  const data = new FormData();
  data.set("topic", topic);
  data.set("question_count", byId("question-count").value);
  for (const file of files) data.append("files", file);
  message("submit-message", "Preparing the upload…");
  submitJob(() => uploadData(data));
});
byId("sample").addEventListener("click", () => {
  message("submit-message", "Starting the example…");
  submitJob(() => api("/ui/sample", { method: "POST" }));
});

function showTab(name, sourceId) {
  activeTab = name;
  for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab.dataset.tab === name));
  const target = byId("sections");
  target.replaceChildren();
  const result = job?.result;
  if (!result) return;
  if (name === "guide") {
    const notes = element("section");
    const studyList = element("ul");
    for (const note of result.notes) {
      const entry = element("li", note.text);
      entry.append(citations(note.citations, result.evidence));
      studyList.append(entry);
    }
    notes.append(element("h2", "Study notes"), studyList);
    const quiz = element("section");
    const quizList = element("ol");
    for (const question of result.questions) {
      const entry = element("li");
      const answer = element("details");
      answer.append(element("summary", "Show answer"), element("p", question.answer),
        citations(question.citations, result.evidence));
      entry.append(element("h3", question.prompt), answer);
      quizList.append(entry);
    }
    quiz.append(element("h2", "Quiz"), quizList);
    target.append(notes, quiz);
  } else if (name === "sources") {
    for (const [key, source] of Object.entries(result.evidence)) {
      const detail = element("details", undefined, "source");
      detail.open = key === sourceId;
      detail.append(element("summary", `${source.source} · ${source.location}`), element("p", source.text));
      target.append(detail);
      if (detail.open) detail.querySelector("summary").focus();
    }
    if (!Object.keys(result.evidence).length) target.append(element("p", "No source passages were recorded."));
  } else {
    for (const round of result.review_history) {
      const section = element("section");
      const list = element("ul");
      for (const item of round.items) {
        const entry = element("li", `${item.item_id} · ${item.verdict}. ${item.reason}`);
        for (const excerpt of item.conflicting_excerpts || []) {
          entry.append(element("p", excerpt.quote),
            citations([excerpt.passage_id], result.evidence));
        }
        list.append(entry);
      }
      section.append(element("h2", `Review round ${round.round}`), list);
      target.append(section);
    }
    if (!result.review_history.length) target.append(element("p", "No accuracy review was recorded."));
  }
}

function citations(ids, evidence) {
  const block = element("span", undefined, "citation");
  for (const [index, id] of [...new Set(ids)].entries()) {
    if (index) block.append(" · ");
    const source = evidence[id];
    if (!source) {
      block.append(`Unresolved citation ${id}`);
      continue;
    }
    const action = element("button", `${source.source}, ${source.location}`, "inline-link");
    action.type = "button";
    action.addEventListener("click", () => showTab("sources", id));
    block.append(action);
  }
  return block;
}

for (const tab of tabs) tab.addEventListener("click", () => showTab(tab.dataset.tab));

function renderStatus(record) {
  const [title, description] = states[record.status === "running" ? record.phase || "indexing" : record.status]
    || ["Study guide", ""];
  const stateBox = element("div", undefined, "panel-state");
  if (["failed", "needs_evidence", "rejected"].includes(record.status)) stateBox.classList.add("error");
  stateBox.append(element("strong", title), element("p", description, "muted"));
  for (const issue of record.result?.issues || []) stateBox.append(element("p", issue));
  for (const warning of record.result?.warnings || []) stateBox.append(element("p", warning));
  byId("job-status").replaceChildren(stateBox);
  const retry = byId("retry");
  retry.hidden = !["uploaded", "failed", "needs_evidence"].includes(record.status);
  retry.textContent = record.status === "uploaded" ? "Start generation" : "Retry with same files";
}

function renderApproval(record) {
  byId("approval").hidden = record.status !== "awaiting_teacher";
  const decision = record.decision;
  const status = byId("approval-status");
  status.replaceChildren();
  if (decision) {
    status.append(`${decision.teacher} ${decision.decision === "approve" ? "approved" : "rejected"} this draft.`);
    if (decision.comment) status.append(element("p", decision.comment));
  } else {
    status.textContent = record.status === "awaiting_teacher"
      ? "Approval releases this version for email delivery."
      : "The approval form opens when the draft passes accuracy review.";
  }
}

function renderDelivery(record) {
  const status = byId("delivery-status");
  const links = byId("delivery-links");
  links.replaceChildren();
  status.classList.toggle("success-text", record.delivery_status === "verified");
  if (record.delivery_status === "verified") {
    status.textContent = `Receipt verified in ${record.receipt.recipient}.`;
    const details = element("details");
    details.append(element("summary", "Receipt details"),
      element("p", `Message ID ${record.receipt.message_id}`),
      element("p", `Verified ${new Date(record.receipt.verified_at).toLocaleString()}`));
    links.append(details);
  } else if (record.delivery_status === "needs_delivery_review") {
    status.textContent = "Receipt could not be verified. Check the test inbox and application logs.";
  } else if (ongoingDelivery.has(record.delivery_status)) {
    status.textContent = "Delivery queued. The workflow checks the inbox every minute.";
  } else {
    status.textContent = settings.recipient ? `After approval, email goes to ${settings.recipient}.` : "Email is sent after approval.";
  }
  if (record.status === "approved") {
    const download = element("a", "Download Markdown", "button secondary");
    download.href = `/ui/jobs/${record.id}/download`;
    links.append(download);
  }
}

async function refreshJob(version = viewVersion) {
  if (version !== viewVersion || !currentId) return;
  try {
    const record = await api(`/ui/jobs/${encodeURIComponent(currentId)}`);
    if (version !== viewVersion) return;
    const changed = !job || job.status !== record.status || job.phase !== record.phase
      || job.delivery_status !== record.delivery_status;
    const contentChanged = !job || job.status !== record.status;
    job = record;
    if (changed) {
      byId("job-title").textContent = record.topic || record.result?.topic || "Study guide";
      renderStatus(record);
      renderApproval(record);
      renderDelivery(record);
      refreshHistory();
    }
    if (contentChanged) {
      byId("results").hidden = !(record.result?.notes.length || record.result?.questions.length || record.result?.review_history.length);
      showTab(activeTab);
    }
    if (pending.has(record.status) || ongoingDelivery.has(record.delivery_status)) {
      pollTimer = window.setTimeout(() => refreshJob(version), 3500);
    }
  } catch (error) {
    if (version !== viewVersion) return;
    message("job-message", error.message, true);
    if (error.status === 404 || error.status === 422) {
      byId("job-status").replaceChildren();
      return;
    }
    pollTimer = window.setTimeout(() => refreshJob(version), 6000);
  }
}

async function navigate(id, push = true) {
  viewVersion++;
  window.clearTimeout(pollTimer);
  currentId = id;
  job = null;
  activeTab = "guide";
  if (push) history.pushState(null, "", id ? recordLink(id) : "/");
  newView.hidden = Boolean(id);
  jobView.hidden = !id;
  if (id) {
    byId("job-title").textContent = "Study guide";
    byId("job-status").replaceChildren(element("p", "Loading the study guide…", "muted"));
    byId("results").hidden = true;
    byId("retry").hidden = true;
    byId("approval").hidden = true;
    byId("approval").reset();
    byId("approval-status").textContent = "";
    byId("delivery-status").textContent = "";
    byId("delivery-links").replaceChildren();
    message("job-message");
    message("approval-message");
    await refreshJob();
  }
  refreshHistory();
}

for (const id of ["new-study", "back"]) {
  byId(id).addEventListener("click", (event) => {
    if (event.metaKey || event.ctrlKey) return;
    event.preventDefault();
    navigate(null);
  });
}
byId("history").addEventListener("click", (event) => {
  const item = event.target.closest("[data-job]");
  if (!item || event.metaKey || event.ctrlKey) return;
  event.preventDefault();
  navigate(item.dataset.job);
});
window.addEventListener("popstate", () => navigate(new URLSearchParams(location.search).get("job"), false));
byId("copy-link").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(location.href);
    message("job-message", "Job link copied.");
  } catch {
    message("job-message", "Copy the job link from the browser address bar.");
  }
});

byId("retry").addEventListener("click", async () => {
  const button = byId("retry");
  button.disabled = true;
  try {
    const created = await api(`/ui/jobs/${currentId}/start`, { method: "POST" });
    message("job-message", created.message, Boolean(created.message));
    await refreshJob();
  } catch (error) {
    message("job-message", error.message, true);
  } finally {
    button.disabled = false;
  }
});

byId("approval").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (job?.status !== "awaiting_teacher") return;
  const name = byId("teacher").value.trim();
  const token = byId("token").value.trim();
  if (!name || !token) {
    message("approval-message", "Enter your teacher name and access token.", true);
    return;
  }
  const version = viewVersion;
  const controls = [...event.currentTarget.querySelectorAll("button")];
  for (const control of controls) control.disabled = true;
  try {
    await api("/ui/decision", {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
      body: JSON.stringify({
        job_id: job.id,
        draft_digest: job.draft_digest,
        teacher: name,
        comment: byId("comment").value,
        decision: event.submitter?.value || "reject",
      }),
    });
    if (version !== viewVersion) return;
    byId("token").value = "";
    message("approval-message");
    await refreshJob(version);
  } catch (error) {
    if (version === viewVersion) message("approval-message", error.message, true);
  } finally {
    for (const control of controls) control.disabled = false;
  }
});

if (window.matchMedia("(max-width: 770px)").matches) byId("history-section").open = false;
api("/ui/settings").then((values) => {
  settings = values;
  if (values.inbox_url) {
    byId("inbox").href = values.inbox_url;
    byId("inbox").hidden = false;
  }
  if (job) renderDelivery(job);
}).catch(() => {});
navigate(new URLSearchParams(location.search).get("job"), false);
