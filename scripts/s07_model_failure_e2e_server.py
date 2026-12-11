"""Loopback-only S07 E2E: emulate provider outage without network/model calls."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api
import uvicorn


def unavailable(_router, _role, _payload, _schema, _system_prompt, validate, fallback):
    content = fallback()
    validate(content)
    return api.DeterministicAssessmentCompletion(content, "provider_unavailable")


api._routed_completion = unavailable
app = api.create_app(Path(os.environ["DATABASE_PATH"]), app_profile="sqlite")
uvicorn.run(app, host="127.0.0.1", port=int(os.environ["API_PORT"]), log_level="error")
