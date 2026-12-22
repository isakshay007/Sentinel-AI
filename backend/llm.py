"""The agents' LLM: Gemini on Vertex AI, billed to the Google Cloud project like the rest of Sentinel (ADR-0006).

Credentials are the same as for telemetry: Workload Identity on GKE, Application Default Credentials or the
gcloud login locally. No API key to store.
"""

from __future__ import annotations

import os
import warnings

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from backend import telemetry

MODEL = os.getenv("SENTINEL_LLM_MODEL", "gemini-3.5-flash-lite")
LOCATION = os.getenv("SENTINEL_LLM_LOCATION", "global")  # Gemini 3.x is served from the global endpoint
TIMEOUT_S = 60.0

# Gemini 3.x uses fixed sampling, so `temperature` is ignored; the agents still pass one for other models.
warnings.filterwarnings("ignore", message=r".*uses fixed sampling defaults.*")


def get_llm(temperature: float = 0.1, model: str | None = None) -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    if not telemetry.PROJECT:
        raise RuntimeError("SENTINEL_GCP_PROJECT is not set: the agents call Gemini on Vertex AI in that project")
    return ChatGoogleGenerativeAI(
        model=model or MODEL,
        temperature=temperature,
        vertexai=True,
        project=telemetry.PROJECT,
        location=LOCATION,
        credentials=telemetry.credentials(),
        timeout=TIMEOUT_S,
        max_retries=2,
    )


def quick_prompt(prompt: str, system: str | None = None, model: str | None = None) -> str:
    llm = get_llm(model=model)
    messages: list[BaseMessage] = []
    if system:
        messages.append(SystemMessage(content=system))
    messages.append(HumanMessage(content=prompt))
    return llm.invoke(messages).text
