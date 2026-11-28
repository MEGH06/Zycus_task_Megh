"""Loaders for everything in data/. Policy, KB, users and categories live there, never in code."""
import json
import os
from functools import lru_cache
from pathlib import Path

import yaml

DATA_DIR = Path(os.environ.get("HELPDESK_DATA_DIR", Path(__file__).resolve().parent.parent / "data"))


def _read_json(name):
    with open(DATA_DIR / name, encoding="utf-8") as f:
        return json.load(f)


@lru_cache(maxsize=None)
def load_rules() -> dict:
    with open(DATA_DIR / "rules.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


@lru_cache(maxsize=None)
def load_kb() -> list:
    """List of articles: {"id","title","category","content"}. Content is UNTRUSTED; use kb.build_chunks()."""
    return _read_json("kb.json")["articles"]


@lru_cache(maxsize=None)
def load_directory() -> dict:
    """username -> {"department": ...}"""
    return {u["username"]: {"department": u["department"]} for u in _read_json("directory.json")["users"]}


@lru_cache(maxsize=None)
def load_tickets_seed() -> dict:
    """Raw tickets.json: {"next_ticket_number": int, "open_tickets": [...]}"""
    return _read_json("tickets.json")


@lru_cache(maxsize=None)
def load_categories() -> list:
    return list(_read_json("categories.json")["categories"])
