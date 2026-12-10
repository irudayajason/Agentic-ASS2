import os
from uuid import uuid4

import httpx

from .models import Review, ReviewRequest


def review_remote(request: ReviewRequest):
    base_url = os.getenv("A2A_URL", "http://localhost:8001").rstrip("/")
    request_id = str(uuid4())
    with httpx.Client(timeout=httpx.Timeout(210, connect=8)) as client:
        discovery = client.get(f"{base_url}/.well-known/agent-card.json")
        discovery.raise_for_status()
        card = discovery.json()
        if card["protocolVersion"] != "0.3.0" or card["url"] != f"{base_url}/":
            raise ValueError("Unexpected Accuracy Reviewer A2A interface.")
        if not any(skill["id"] == "accuracy-review" for skill in card["skills"]):
            raise ValueError("A2A card does not advertise accuracy review.")
        response = client.post(card["url"], json={
            "jsonrpc": "2.0", "id": request_id, "method": "message/send",
            "params": {
                "message": {
                    "kind": "message", "role": "user", "messageId": request_id,
                    "parts": [{"kind": "data", "data": request.model_dump()}],
                },
                "configuration": {"acceptedOutputModes": ["application/json"], "blocking": True},
            },
        })
        response.raise_for_status()
        envelope = response.json()
    if envelope.get("id") != request_id or "error" in envelope:
        raise ValueError("Accuracy Reviewer returned an A2A error.")
    message = envelope["result"]
    if message["kind"] != "message" or message["role"] != "agent":
        raise ValueError("Accuracy Reviewer returned an unexpected A2A result.")
    parts = message["parts"]
    if len(parts) != 1 or parts[0]["kind"] != "data":
        raise ValueError("Accuracy Reviewer returned an unexpected A2A payload.")
    return Review.model_validate(parts[0]["data"])
