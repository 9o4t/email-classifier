"""
classifier.py — RAG-over-JSON folder classifier.

This is the brain. Same architecture shxntanu's hackathon entry won with
(BM25 retrieval over a JSON taxonomy + LLM to pick the best leaf), with
two changes for our use case:

  1. Per-mailbox taxonomy. Each mailbox loads its OWN hierarchy file
     from data/hierarchies/<sanitized_mailbox>.json. Falls back to
     data/hierarchies/_default.json. This is how we "train" each
     mailbox without retraining a model — just edit JSON.

  2. OpenAI-compatible LLM client (not hard-locked to Ollama). Set
     LLM_BASE_URL + LLM_MODEL + LLM_API_KEY to point at Ollama
     (http://host:11434/v1), OpenRouter, OpenAI, Together, vLLM, etc.
     Default config points at a local Ollama.

The retriever picks the top-K nodes from the mailbox's taxonomy by
description match, then the LLM is asked to return the leaf id of the
destination folder. Output is a folder name string (e.g.
"1-CRITICAL-X") that the apply step then moves the message into.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from haystack import Document, Pipeline
from haystack.components.builders.prompt_builder import PromptBuilder
from haystack.components.retrievers.in_memory import InMemoryBM25Retriever
from haystack.document_stores.in_memory import InMemoryDocumentStore
from haystack_integrations.components.generators.openai import OpenAIGenerator
from haystack.utils import Secret


HIERARCHY_DIR = Path(__file__).parent / "data" / "hierarchies"
DEFAULT_HIERARCHY = HIERARCHY_DIR / "_default.json"

# Per-mailbox prompt overrides live alongside the hierarchies. Optional —
# if absent, the classifier uses an inlined system prompt. This is how
# you tune voice/edge cases per mailbox without re-training anything.
PROMPT_DIR = Path(__file__).parent / "data" / "prompts"


# --- Per-mailbox utilities ---------------------------------------------------

def sanitize_mailbox(mailbox: str) -> str:
    """Turn an email address into a safe filename stem.

    >>> sanitize_mailbox("dave@9o4t.com")
    'dave_at_9o4t_com'
    """
    return re.sub(r"[^A-Za-z0-9]+", "_", mailbox.strip().lower()).strip("_")


def hierarchy_path_for(mailbox: str) -> Path:
    """Path to this mailbox's hierarchy JSON. Falls back to _default."""
    p = HIERARCHY_DIR / f"{sanitize_mailbox(mailbox)}.json"
    return p if p.exists() else DEFAULT_HIERARCHY


def prompt_path_for(mailbox: str) -> Path | None:
    p = PROMPT_DIR / f"{sanitize_mailbox(mailbox)}.md"
    return p if p.exists() else None


# --- LLM config --------------------------------------------------------------

@dataclass(frozen=True)
class LLMConfig:
    base_url: str   # OpenAI-compatible /v1 endpoint, e.g. http://ollama:11434/v1
    model: str      # e.g. "qwen2.5:7b", "gpt-4o-mini", "openrouter/anthropic/claude-haiku-4-5"
    api_key: str    # any non-empty string for Ollama; real key for hosted

    @classmethod
    def from_env(cls) -> "LLMConfig":
        return cls(
            base_url=os.getenv("LLM_BASE_URL", "http://localhost:11434/v1"),
            model=os.getenv("LLM_MODEL", "qwen2.5:7b"),
            # Ollama accepts any non-empty key. Real providers need a real one.
            api_key=os.getenv("LLM_API_KEY", "ollama"),
        )


# --- The classification pipeline --------------------------------------------

_SYSTEM_PROMPT_FALLBACK = """\
You are the triage classifier for the mailbox owner. You will be given:
  1. A list of destination folders, each with a description.
  2. An inbound email (sender, subject, body, optionally thread context).

Your job is to pick the SINGLE destination folder this email belongs in.
Return ONLY the folder's `id` field — nothing else, no prose, no
markdown, no quotes. The id must be copied verbatim from the
retrieved folder list.
"""


_USER_TEMPLATE = """\
# Destination folders (ranked by relevance)
{% for d in documents %}
---
{{ d.content }}
{% endfor %}
---

# Inbound email
From: {{ sender }}
Subject: {{ subject }}

{{ body }}

{% if thread %}
# Thread context (older messages, oldest first)
{% for m in thread %}
---
From: {{ m.sender }}
At:   {{ m.received }}
{{ m.body }}
{% endfor %}
{% endif %}

# Your verdict
Return ONLY the destination folder's id, verbatim.
"""


@dataclass
class Verdict:
    folder: str       # destination folder id (== folder name)
    raw: str          # the LLM's raw reply, for debugging
    retrieved: list[str]  # ids of the top-K folders the retriever surfaced


@lru_cache(maxsize=32)
def _load_hierarchy(path_str: str) -> tuple[Document, ...]:
    """Load a hierarchy JSON file and turn each leaf into a Document.

    Cached so repeated classifications for the same mailbox don't re-parse
    the file. The cache key is the string path (Path objects don't hash
    well across reloads).
    """
    with open(path_str, "r", encoding="utf-8") as f:
        data = json.load(f)
    docs: list[Document] = []
    for node in data.get("nodes", []):
        if not node.get("is_leaf"):
            continue
        nid = node.get("id") or node.get("name")
        content = f"id: {nid}\nname: {node.get('name')}\ndescription: {node.get('description', '')}"
        docs.append(Document(content=content, meta={"id": nid, "name": node.get("name")}))
    return tuple(docs)


@lru_cache(maxsize=32)
def _build_pipeline_for(mailbox: str, llm_base_url: str, llm_model: str, llm_api_key: str) -> Pipeline:
    """One Haystack pipeline per (mailbox, LLM-config). Cached so we don't
    rebuild the BM25 index on every email."""
    docs = _load_hierarchy(str(hierarchy_path_for(mailbox)))

    store = InMemoryDocumentStore()
    store.write_documents(list(docs))
    retriever = InMemoryBM25Retriever(document_store=store, top_k=3)

    sys_prompt = _SYSTEM_PROMPT_FALLBACK
    pp = prompt_path_for(mailbox)
    if pp is not None:
        sys_prompt = pp.read_text(encoding="utf-8")

    builder = PromptBuilder(template=_USER_TEMPLATE)

    generator = OpenAIGenerator(
        api_key=Secret.from_token(llm_api_key),
        api_base_url=llm_base_url,
        model=llm_model,
        system_prompt=sys_prompt,
        generation_kwargs={
            "temperature": 0.1,
            "max_tokens": 64,  # leaf id is short; no reasoning needed
        },
    )

    p = Pipeline()
    p.add_component("retriever", retriever)
    p.add_component("prompt", builder)
    p.add_component("llm", generator)
    p.connect("retriever.documents", "prompt.documents")
    p.connect("prompt.prompt", "llm.prompt")
    return p


def classify(
    mailbox: str,
    sender: str,
    subject: str,
    body: str,
    thread: list[dict[str, Any]] | None = None,
    cfg: LLMConfig | None = None,
) -> Verdict:
    """Classify one email.

    `thread`, if supplied, is a list of dicts with keys: sender, received, body.
    Returns a Verdict whose .folder is the destination folder name (the
    same string the IMAP / Graph apply step uses as a folder display name).
    """
    cfg = cfg or LLMConfig.from_env()
    pipeline = _build_pipeline_for(mailbox, cfg.base_url, cfg.model, cfg.api_key)

    # Build a single query string the retriever can BM25-rank descriptions against.
    retrieval_query = f"From: {sender}\nSubject: {subject}\n\n{body[:4000]}"

    result = pipeline.run(
        {
            "retriever": {"query": retrieval_query},
            "prompt": {
                "sender": sender,
                "subject": subject,
                "body": body[:8000],
                "thread": thread or [],
            },
        }
    )

    raw = result["llm"]["replies"][0].strip()
    # Strip any accidental markdown / quotes the model might wrap around the id.
    cleaned = raw.strip("`'\" \n\t")
    # Some models echo "id: <x>" — peel that off.
    if cleaned.lower().startswith("id:"):
        cleaned = cleaned[3:].strip()
    # If the model returns the whole retrieved block, grab the first id: line.
    if "\n" in cleaned:
        for line in cleaned.splitlines():
            line = line.strip()
            if line:
                cleaned = line
                break

    retrieved_ids = [d.meta.get("id") for d in (result.get("retriever", {}).get("documents") or [])]
    return Verdict(folder=cleaned, raw=raw, retrieved=retrieved_ids)


def list_folders(mailbox: str) -> list[dict[str, Any]]:
    """Return the leaf-folder taxonomy for a mailbox (for the web UI)."""
    with open(hierarchy_path_for(mailbox), "r", encoding="utf-8") as f:
        data = json.load(f)
    return [n for n in data.get("nodes", []) if n.get("is_leaf")]


def invalidate_cache(mailbox: str | None = None) -> None:
    """Drop cached pipelines/hierarchies — call this after editing JSON
    so the next classify() picks up the new taxonomy without a restart."""
    _load_hierarchy.cache_clear()
    _build_pipeline_for.cache_clear()
