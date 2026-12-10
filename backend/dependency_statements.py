"""Deterministic extraction of dependency statements from requirement records.

Direction convention everywhere: DEPENDENT depends on PREREQUISITE
(the prerequisite must be completed first).

Supported evidence (all generic, no domain content):
  * a dependency table (dependent | initial prerequisites | proposed prerequisites | change)
  * "X gains a (new) dependency on Y"
  * "X's dependency on Y becomes conditional: <condition>"
  * "X continues to depend on Y [and Z]"
  * "Y is required by X for <condition>"
  * "X no longer requires/depends on Y"
"""
import re

from constants import (DEP_ADDED, DEP_CONDITIONAL, DEP_REMOVED, DEP_UNCHANGED, DEPENDENCY_CONSTRAINT)
from requirement_extractor import CR_ID_RE, STORY_REF_RE, story_refs
from story_alias_resolver import resolve_ref
from text_utils import split_sentences

REF = r"(?:[A-Z][A-Z0-9]+-\d+|[A-Z]{1,3}\d{1,3})"
PRIORITY = {DEP_REMOVED: 4, DEP_CONDITIONAL: 3, DEP_ADDED: 2, DEP_UNCHANGED: 1}

_GAINS = re.compile(rf"\b(?P<dep>{REF})\b[^.]*?\bgains?\s+(?:an?\s+)?(?:new\s+)?dependenc(?:y|ies)\s+on\s+(?P<rest>.*)", re.I)
_COND = re.compile(rf"\b(?P<dep>{REF})(?:['\u2019]s)?\s+dependenc(?:y|ies)\s+on\s+(?P<pre>{REF})\s+becomes?\s+conditional(?P<cond>.*)", re.I)
_CONT = re.compile(rf"\b(?P<dep>{REF})\s+continues?\s+to\s+depend\s+on\s+(?P<rest>.*)", re.I)
_REQBY = re.compile(rf"\b(?P<pre>{REF})\s+is\s+required\s+by\s+(?P<dep>{REF})(?:\s+for\s+(?P<cond>.*?))?\.?$", re.I)
_REMOVED = re.compile(rf"\b(?P<dep>{REF})\s+(?:no\s+longer\s+(?:requires?|depends?\s+on)|does\s+not\s+(?:require|depend\s+on))\s+(?P<pre>{REF})", re.I)


def _not_cr(ref):
    return not CR_ID_RE.fullmatch(ref)


def _split_cell(cell: str) -> list:
    """[(ref, conditional_flag)] for a table cell such as 'U2; U3 conditionally'."""
    result = []
    for token in re.split(r"[;,]|\band\b", cell or ""):
        refs = [r for r in STORY_REF_RE.findall(token) if _not_cr(r)]
        if refs:
            result.append((refs[0], bool(re.search(r"conditional", token, re.I))))
    return result


def _statements_from_table(req: dict) -> list:
    row = req.get("table_row") or {}
    dependents = [r for r in story_refs(row.get("dependent", ""))]
    if not dependents:
        return []
    dependent = dependents[0]
    initial = _split_cell(row.get("initial", ""))
    proposed = _split_cell(row.get("proposed", ""))
    initial_refs = {r for r, _ in initial}
    proposed_refs = {r for r, _ in proposed}
    out = []
    for ref, conditional in proposed:
        kind = DEP_CONDITIONAL if conditional else (DEP_UNCHANGED if ref in initial_refs else DEP_ADDED)
        out.append((dependent, ref, kind, None, "TABLE_ROW"))
    for ref, _ in initial:
        if ref not in proposed_refs:
            out.append((dependent, ref, DEP_REMOVED, None, "TABLE_ROW"))
    return out


def _statements_from_sentences(text: str) -> list:
    out = []
    for sentence in split_sentences(text):
        m = _COND.search(sentence)
        if m:
            cond = m.group("cond").lstrip(" :;,-\u2013").strip().rstrip(".")
            out.append((m.group("dep"), m.group("pre"), DEP_CONDITIONAL, cond or None, "SENTENCE_CONDITIONAL"))
            continue
        m = _GAINS.search(sentence)
        if m:
            targets = [r for r in STORY_REF_RE.findall(m.group("rest")) if _not_cr(r)]
            if targets:
                out.append((m.group("dep"), targets[0], DEP_ADDED, None, "SENTENCE_GAINS"))
            continue
        m = _CONT.search(sentence)
        if m:
            for target in [r for r in STORY_REF_RE.findall(m.group("rest")) if _not_cr(r)]:
                out.append((m.group("dep"), target, DEP_UNCHANGED, None, "SENTENCE_CONTINUES"))
            continue
        m = _REMOVED.search(sentence)
        if m:
            out.append((m.group("dep"), m.group("pre"), DEP_REMOVED, None, "SENTENCE_REMOVED"))
            continue
        m = _REQBY.search(sentence.split(":", 1)[-1].strip() if sentence.lower().startswith("proposed dependency") else sentence)
        if m:
            out.append((m.group("dep"), m.group("pre"), DEP_ADDED, (m.group("cond") or "").strip() or None,
                        "SENTENCE_REQUIRED_BY"))
    return out


def extract_dependency_statements(requirements: list, alias_map: dict) -> list:
    """Merge all dependency statements into one record per (dependent, prerequisite)."""
    merged = {}
    for req in requirements:
        if req.get("origin") != DEPENDENCY_CONSTRAINT:
            continue
        found = _statements_from_table(req) if req.get("table_row") else \
            _statements_from_sentences(req.get("source_text") or req.get("description", ""))
        crs = list(dict.fromkeys(([req["parent_change_request"]] if req.get("parent_change_request") else [])
                                 + list(req.get("related_change_requests") or [])))
        for dep_ref, pre_ref, kind, condition, pattern in found:
            dep, pre = resolve_ref(dep_ref, alias_map), resolve_ref(pre_ref, alias_map)
            key = (dep["kind"], dep["id"], pre["kind"], pre["id"])
            item = merged.setdefault(key, {
                "dependent": dep, "prerequisite": pre, "change_type": kind, "condition": None,
                "condition_requirement_id": None, "requirement_ids": [], "evidence": [],
                "parent_change_requests": [], "patterns": [], "conflicting_change_types": []})
            if kind != item["change_type"]:
                if PRIORITY[kind] > PRIORITY[item["change_type"]] and not (
                        pattern == "SENTENCE_REQUIRED_BY" and item["change_type"] in (DEP_ADDED, DEP_CONDITIONAL)):
                    item["conflicting_change_types"].append(item["change_type"]) if item["change_type"] != DEP_UNCHANGED else None
                    item["change_type"] = kind
                elif kind != DEP_UNCHANGED and pattern != "SENTENCE_REQUIRED_BY":
                    item["conflicting_change_types"].append(kind)
            if condition and not item["condition"]:
                item["condition"], item["condition_requirement_id"] = condition, req["requirement_id"]
            if req["requirement_id"] not in item["requirement_ids"]:
                item["requirement_ids"].append(req["requirement_id"])
                item["evidence"].append({"requirement_id": req["requirement_id"],
                                         "text": req.get("source_text") or req.get("description"),
                                         "pattern": pattern})
            for cr in crs:
                if cr not in item["parent_change_requests"]:
                    item["parent_change_requests"].append(cr)
            item["patterns"].append(pattern)
    result = list(merged.values())
    for item in result:
        item["conflicting_change_types"] = sorted(set(item["conflicting_change_types"]))
    return result


def structural_roles(statements: list) -> dict:
    """{(issue_key, change_request_id): role} derived from explicit dependency statements.

    Roles: DEPENDENT_CHANGED, PREREQUISITE_CHANGED, UNCHANGED_PARTICIPANT.
    A story that is both dependent of a changed dependency and a prerequisite keeps DEPENDENT_CHANGED.
    """
    rank = {"DEPENDENT_CHANGED": 3, "PREREQUISITE_CHANGED": 2, "UNCHANGED_PARTICIPANT": 1}
    roles = {}

    def put(issue, cr, role):
        if (issue, cr) not in roles or rank[role] > rank[roles[(issue, cr)]]:
            roles[(issue, cr)] = role

    for s in statements:
        changed = s["change_type"] in (DEP_ADDED, DEP_CONDITIONAL, DEP_REMOVED)
        for cr in s["parent_change_requests"] or [None]:
            if s["dependent"]["kind"] == "ISSUE":
                put(s["dependent"]["id"], cr, "DEPENDENT_CHANGED" if changed else "UNCHANGED_PARTICIPANT")
            if s["prerequisite"]["kind"] == "ISSUE":
                put(s["prerequisite"]["id"], cr, "PREREQUISITE_CHANGED" if changed else "UNCHANGED_PARTICIPANT")
    return roles
