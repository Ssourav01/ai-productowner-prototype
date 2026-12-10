"""Requirement extraction with origin, parent and provenance tracking.

Stage 1 (deterministic): the structure of the document (headings, labelled
blocks, bullets, tables) is parsed. Every statement keeps its exact source
text, its origin (change request, acceptance criterion, dependency constraint,
proposed story specification, assumption, open question ...) and, where
applicable, the change request it belongs to.

Stage 2 (LLM, fallback only): when a document has no recognisable change-request
structure, the local model proposes requirements. Each proposal must quote the
source text verbatim; anything that does not is flagged for review.

Public contract (unchanged): extract_requirements(document_text) -> list[dict]
"""
import re

import llm_service
from constants import (ACCEPTANCE_CRITERION, ASSUMPTION, CHANGE_REQUEST, DEPENDENCY_CONSTRAINT,
                       OPEN_QUESTION, PROPOSED_STORY_SPECIFICATION, REQUIREMENT_ORIGINS,
                       SCOPE_CONSTRAINT, STORY_REFERENCE, VALID_CATEGORIES)
from json_utils import parse_json_object
from text_utils import containment, jaccard, normalize_text, quote_in_text

MAX_CHUNK_CHARS = 4500

CR_ID_RE = re.compile(r"\b(?:CR|RFC|CHG|ECR)-\d+\b")
# Story references: document labels such as "U7" or Jira-style keys. CR ids are excluded by callers.
STORY_REF_RE = re.compile(r"\b(?:[A-Z][A-Z0-9]+-\d+|[A-Z]{1,3}\d{1,3})\b")
BULLET_RE = re.compile(r"^(?:[-\u2022\u00b7\u25aa\u25cf\*]|\d+[.)])\s+(.*)$")
FIGURE_RE = re.compile(r"[\u20ac$\u00a3]\s?\d[\d,.]*|\d+(?:\.\d+)?\s?%")
ASSUMPTION_HINT_RE = re.compile(r"\b(assum\w+|presum\w+|currently means?|is expected to|wording)\b", re.IGNORECASE)
UNRESOLVED_HINT_RE = re.compile(
    r"\b(must be confirmed|to be confirmed|needs? (?:to be )?(?:confirmed|clarified)|"
    r"requires? (?:clarification|confirmation)|unresolved|tbd)\b", re.IGNORECASE)

STATEMENT_LABELS = {"business requirement", "changed requirement", "change request", "requirement",
                    "business rule"}
CHANGE_NOTE_LABELS = {"change from current behaviour", "change from current behavior",
                      "current behaviour", "current behavior"}
CRITERIA_LABELS = {"expected behaviour", "expected behavior", "acceptance criteria"}
DEPENDENCY_LABELS = {"potential dependency impact", "dependency impact", "dependency change",
                     "dependency changes"}


def story_refs(text: str) -> list:
    """Story labels / Jira keys in a text (change-request ids excluded)."""
    return [r for r in STORY_REF_RE.findall(text or "") if not CR_ID_RE.fullmatch(r)]


# ---------------------------------------------------------------------------
# Chunking / JSON helpers (LLM fallback and backward compatibility)
# ---------------------------------------------------------------------------

def split_document_into_chunks(document_text: str) -> list:
    paragraphs = [p.strip() for p in document_text.splitlines() if p.strip()]
    chunks, current = [], ""
    for paragraph in paragraphs:
        if len(paragraph) > MAX_CHUNK_CHARS:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(paragraph[i:i + MAX_CHUNK_CHARS] for i in range(0, len(paragraph), MAX_CHUNK_CHARS))
            continue
        if len(current) + len(paragraph) + 1 <= MAX_CHUNK_CHARS:
            current += ("\n" + paragraph) if current else paragraph
        else:
            chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return chunks


def parse_json_response(response_text: str) -> dict:
    return parse_json_object(response_text)


# ---------------------------------------------------------------------------
# Document structure parsing
# ---------------------------------------------------------------------------

def _label_of(line: str):
    """Return (label_kind, inline_text) when the line is a block label."""
    text = line.strip()
    candidates = [(normalize_text(text).rstrip(":"), "")]
    match = re.match(r"^([A-Za-z][A-Za-z ]{3,45}?)\s*:\s*(.*)$", text)
    if match:
        candidates.insert(0, (normalize_text(match.group(1)), match.group(2).strip()))
    for label, inline in candidates:
        for kind, names in (("STATEMENT", STATEMENT_LABELS), ("CHANGE_NOTE", CHANGE_NOTE_LABELS),
                            ("CRITERIA", CRITERIA_LABELS), ("DEPENDENCY", DEPENDENCY_LABELS)):
            if label in names:
                return kind, inline
    return None, ""


def _tokenise_document(text: str) -> list:
    """Turn extracted text into typed blocks (heading, bullet, para, table)."""
    lines = text.splitlines()
    has_heading_markers = any(re.match(r"^#{1,6}\s+\S", l) for l in lines)
    blocks, in_table, table_rows = [], False, []
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or re.match(r"^---\s*PAGE\s+\d+\s*---$", line):
            continue
        if line == "[TABLE START]":
            in_table, table_rows = True, []
            continue
        if line == "[TABLE END]":
            in_table = False
            blocks.append({"kind": "table", "rows": table_rows, "line": number})
            continue
        if in_table:
            table_rows.append([c.strip() for c in line.split(" | ")])
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            blocks.append({"kind": "heading", "level": len(heading.group(1)), "text": heading.group(2).strip(),
                           "line": number})
            continue
        if (not has_heading_markers and not line.endswith("?")
                and ((CR_ID_RE.search(line) and re.match(r"^\d+(\.\d+)*\.?\s+", line))
                     or re.match(r"^\d+\.\s+[A-Z][^.]{2,80}$", line))):
            blocks.append({"kind": "heading", "level": 1, "text": line, "line": number})  # PDF heuristic
            continue
        bullet = BULLET_RE.match(line)
        if bullet:
            blocks.append({"kind": "bullet", "text": bullet.group(1).strip(), "line": number})
            continue
        blocks.append({"kind": "para", "text": line, "line": number})
    return blocks


def _classify_category(text: str, default: str = "FUNCTIONAL") -> str:
    lowered = normalize_text(text)
    if re.search(r"\b(performance|latency|response time|throughput|security|encrypt\w*|availability|"
                 r"scalab\w*|usability|audit\w*)\b", lowered):
        return "NON_FUNCTIONAL"
    if re.search(r"[\u20ac$\u00a3]\s?\d|\d\s?%|\bbelow\b|\babove\b|\bthreshold\b|\bonly (?:after|when|if)\b|"
                 r"\bmay only\b|\bmust not\b", lowered):
        return "BUSINESS_RULE"
    return default


def _section_kind(heading: str) -> str:
    lowered = normalize_text(heading)
    if CR_ID_RE.search(heading):
        return "CHANGE_REQUEST"
    if "assumption" in lowered or "open question" in lowered:
        return "OPEN_ITEMS"
    if re.search(r"proposed new (?:user )?stor", lowered):
        return "PROPOSED_STORY"
    if "existing system context" in lowered or lowered.endswith("system context") or "existing stories" in lowered:
        return "CONTEXT"
    if re.search(r"\b(scope|safeguard|constraint)", lowered):
        return "SCOPE"
    if "dependenc" in lowered:
        return "DEPENDENCY"
    return "OTHER"


class _Builder:
    def __init__(self):
        self.records, self.counter = [], 0
        self.change_requests = {}

    def add(self, **fields):
        self.counter += 1
        record = {"requirement_id": f"REQ-{self.counter:03d}", "category": "FUNCTIONAL",
                  "origin": None, "description": "", "source": "", "source_text": "",
                  "section_heading": "", "parent_change_request": None, "parent_requirement_id": None,
                  "extraction_method": "STRUCTURAL", "needs_review": False, "flags": [],
                  "possible_duplicate_of": []}
        record.update(fields)
        record["source_text"] = record["source_text"] or record["description"]
        if record["origin"] not in REQUIREMENT_ORIGINS or record["category"] not in VALID_CATEGORIES:
            raise ValueError(f"Invalid origin/category for extracted requirement: {record['origin']}/{record['category']}")
        self.records.append(record)
        return record


def _parse_dependency_table(rows):
    """Return (column_map, data_rows) when the table lists dependency changes."""
    if len(rows) < 2:
        return None
    header = [normalize_text(c) for c in rows[0]]
    columns = {}
    for index, cell in enumerate(header):
        if "dependent" in cell:
            columns["dependent"] = index
        elif "initial" in cell or "baseline" in cell or "current" in cell:
            columns.setdefault("initial", index)
        elif "proposed" in cell or "after" in cell:
            columns.setdefault("proposed", index)
        elif "change" in cell:
            columns.setdefault("change", index)
    if not {"dependent", "initial", "proposed"} <= set(columns):
        return None
    return columns, rows[1:]


def _link_to_change_requests(text, change_requests, label_to_crs):
    """Link a statement to change requests. Returns (parent_or_None, related_list, basis)."""
    explicit = [c for c in dict.fromkeys(CR_ID_RE.findall(text)) if c in change_requests]
    if explicit:
        return explicit[0], explicit, "EXPLICIT_CR_REFERENCE"
    sets = [set(label_to_crs[l]) for l in story_refs(text) if l in label_to_crs]
    if sets:
        common = set.intersection(*sets)
        pool = sorted(common) if common else sorted(set().union(*sets))
        if len(pool) == 1:
            return pool[0], pool, "STORY_LABEL_REFERENCE"
    figures = set(FIGURE_RE.findall(text))
    if figures:
        holders = [cr_id for cr_id, cr in change_requests.items() if figures & set(FIGURE_RE.findall(cr["text"]))]
        if len(holders) == 1:
            return holders[0], holders, "SHARED_FIGURE"
    scored = sorted(((containment(text, cr["text"]), cr_id) for cr_id, cr in change_requests.items()),
                    reverse=True)
    if scored and scored[0][0] >= 0.4 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.1):
        return None, [scored[0][1]], "LEXICAL_SIMILARITY"
    return None, [], "NONE"


def parse_structured_requirements(document_text: str) -> list:
    """Deterministic structural extraction. Returns [] when no change request is found."""
    blocks = _tokenise_document(document_text)

    # Pre-pass: text of each change-request section, and which labels each CR mentions.
    cr_texts, current_cr = {}, None
    for block in blocks:
        if block["kind"] == "heading":
            current_cr = None
            if _section_kind(block["text"]) == "CHANGE_REQUEST":
                current_cr = CR_ID_RE.search(block["text"]).group(0)
                cr_texts[current_cr] = {"text": block["text"]}
        elif current_cr and block["kind"] in {"para", "bullet"}:
            cr_texts[current_cr]["text"] += "\n" + block["text"]
    if not cr_texts:
        return []
    label_to_crs = {}
    for cr_id, info in cr_texts.items():
        for label in story_refs(info["text"]):
            label_to_crs.setdefault(label, [])
            if cr_id not in label_to_crs[label]:
                label_to_crs[label].append(cr_id)

    builder = _Builder()
    section = {"kind": "OTHER", "heading": "", "label": None}
    cr_state = story_state = None
    expecting = None

    def src(extra=""):
        return f"{section['heading'] or 'document'} / {extra}" if extra else (section["heading"] or "document")

    for block in blocks:
        kind = block["kind"]
        if kind == "heading":
            text, level = block["text"], block["level"]
            expecting = None
            if level >= 2 and section["kind"] == "PROPOSED_STORY" and story_state is None:
                section["heading"] = f"{section['heading']} > {text}"
                story_state = {"title": text, "label": section.get("label"), "record": None,
                               "heading_full": section["heading"]}
                continue
            section = {"kind": _section_kind(text), "heading": text, "label": None}
            cr_state = story_state = None
            if section["kind"] == "CHANGE_REQUEST":
                cr_id = CR_ID_RE.search(text).group(0)
                title = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", text)
                title = re.sub(r"^" + re.escape(cr_id) + r"\s*[\u2013\u2014-]?\s*", "", title).strip()
                cr_state = {"id": cr_id, "title": title, "record": None}
                builder.change_requests[cr_id] = {"text": cr_texts[cr_id]["text"], "title": title}
            elif section["kind"] == "PROPOSED_STORY":
                labels = story_refs(text)
                section["label"] = labels[0] if labels else None
            continue

        # ----- Existing system context: story label list ---------------------------------
        if section["kind"] == "CONTEXT" and kind == "bullet":
            match = re.match(r"^(\S+)\s*[\u2013\u2014:-]\s*(.+)$", block["text"])
            if match and STORY_REF_RE.fullmatch(match.group(1)) and not CR_ID_RE.fullmatch(match.group(1)):
                builder.add(category="CONTEXT", origin=STORY_REFERENCE, description=block["text"],
                            story_label=match.group(1), story_title=match.group(2).strip(),
                            section_heading=section["heading"], source=src("story list"),
                            line_number=block["line"])
            continue

        # ----- Change request sections ---------------------------------------------------
        if section["kind"] == "CHANGE_REQUEST" and cr_state and kind in {"para", "bullet"}:
            label_kind, inline = _label_of(block["text"])
            if label_kind and (kind == "para" or inline):
                expecting = label_kind
                if inline:
                    _handle_cr_text(builder, section, cr_state, expecting, inline, block, src)
                continue
            if kind == "para":
                _handle_cr_text(builder, section, cr_state, expecting or "STATEMENT", block["text"], block, src)
            else:
                mode = expecting if expecting in {"CRITERIA", "DEPENDENCY"} else "CRITERIA"
                _handle_cr_text(builder, section, cr_state, mode, block["text"], block, src)
            continue

        # ----- Proposed story section ----------------------------------------------------
        if section["kind"] == "PROPOSED_STORY" and kind in {"para", "bullet"}:
            if story_state is None:
                story_state = {"title": section["heading"], "label": section.get("label"), "record": None,
                               "heading_full": section["heading"]}
            related = label_to_crs.get(story_state["label"], []) if story_state["label"] else []
            introduced = related[0] if len(related) == 1 else None
            if kind == "para":
                label_kind, _ = _label_of(block["text"])
                if label_kind == "CRITERIA":
                    expecting = "CRITERIA"
                    continue
                dep = re.match(r"^proposed dependency\s*:", block["text"], flags=re.IGNORECASE)
                parent = story_state["record"]
                if dep:
                    builder.add(category="CONSTRAINT", origin=DEPENDENCY_CONSTRAINT, description=block["text"],
                                parent_requirement_id=parent["requirement_id"] if parent else None,
                                parent_change_request=introduced, related_change_requests=related,
                                section_heading=story_state["heading_full"],
                                source=f"{story_state['heading_full']} / proposed dependency",
                                line_number=block["line"], candidate_label=story_state["label"])
                elif parent is None:
                    story_state["record"] = builder.add(
                        category="FUNCTIONAL", origin=PROPOSED_STORY_SPECIFICATION, description=block["text"],
                        section_heading=story_state["heading_full"], source=f"{story_state['heading_full']} / story",
                        line_number=block["line"], candidate_label=story_state["label"],
                        candidate_title=story_state["title"], needs_review=True,
                        parent_change_request=introduced, related_change_requests=related)
                continue
            parent = story_state["record"]
            builder.add(category=_classify_category(block["text"]), origin=ACCEPTANCE_CRITERION,
                        description=block["text"], section_heading=story_state["heading_full"],
                        source=f"{story_state['heading_full']} / acceptance criteria",
                        parent_requirement_id=parent["requirement_id"] if parent else None,
                        parent_change_request=introduced, parent_story_candidate=story_state["label"],
                        line_number=block["line"])
            continue

        # ----- Dependency table -----------------------------------------------------------
        if kind == "table":
            parsed = _parse_dependency_table(block["rows"])
            if parsed:
                columns, rows = parsed
                for row in rows:
                    cell = lambda name, row=row: row[columns[name]] if name in columns and columns[name] < len(row) else ""
                    raw = " | ".join(row)
                    crs = [c for c in dict.fromkeys(CR_ID_RE.findall(raw)) if c in builder.change_requests]
                    builder.add(category="CONSTRAINT", origin=DEPENDENCY_CONSTRAINT,
                                description=(f"{cell('dependent')}: initial prerequisites {cell('initial')}; "
                                             f"proposed prerequisites {cell('proposed')}; change: {cell('change')}"),
                                source_text=raw, section_heading=section["heading"],
                                source=src("dependency table row"), line_number=block["line"],
                                parent_change_request=crs[0] if crs else None,
                                table_row={"dependent": cell("dependent"), "initial": cell("initial"),
                                           "proposed": cell("proposed"), "change": cell("change")})
            continue

        # ----- Assumptions / open questions ------------------------------------------------
        if section["kind"] == "OPEN_ITEMS" and kind in {"bullet", "para"}:
            _add_open_item(builder, section, block, src, label_to_crs)
            continue

        # ----- Scope constraints -----------------------------------------------------------
        if section["kind"] == "SCOPE" and kind == "bullet":
            builder.add(category="CONSTRAINT", origin=SCOPE_CONSTRAINT, description=block["text"],
                        section_heading=section["heading"], source=src("scope"), line_number=block["line"])
        # Anything else (purpose, narrative, outcome description) is context, not a requirement.

    if not any(r["origin"] == CHANGE_REQUEST for r in builder.records):
        return []
    return builder.records


def _handle_cr_text(builder, section, cr_state, expecting, text, block, src):
    cr_id = cr_state["id"]
    record = cr_state["record"]
    if expecting == "STATEMENT":
        if record is None:
            cr_state["record"] = builder.add(
                category=_classify_category(text), origin=CHANGE_REQUEST, description=text,
                section_heading=section["heading"], source=src("business requirement"),
                parent_change_request=cr_id, change_request_id=cr_id, change_request_title=cr_state["title"],
                line_number=block["line"])
        else:  # further sentence of the same statement: keep it verbatim in the same record
            record["description"] += " " + text
            record["source_text"] = record["description"]
        return
    parent_id = record["requirement_id"] if record else None
    if expecting == "CHANGE_NOTE":
        if record is not None:
            record["change_from_current_behaviour"] = (record.get("change_from_current_behaviour", "") + " " + text).strip()
        return
    if expecting == "CRITERIA":
        builder.add(category=_classify_category(text), origin=ACCEPTANCE_CRITERION, description=text,
                    section_heading=section["heading"], source=src("expected behaviour / acceptance criteria"),
                    parent_change_request=cr_id, parent_requirement_id=parent_id, line_number=block["line"])
        return
    if expecting == "DEPENDENCY":
        if UNRESOLVED_HINT_RE.search(text):
            builder.add(category="OPEN_QUESTION", origin=OPEN_QUESTION, description=text,
                        section_heading=section["heading"], source=src("potential dependency impact"),
                        parent_change_request=cr_id, parent_requirement_id=parent_id,
                        line_number=block["line"], link_basis="EXPLICIT_SECTION", needs_review=True,
                        related_change_requests=[cr_id])
        else:
            builder.add(category="CONSTRAINT", origin=DEPENDENCY_CONSTRAINT, description=text,
                        section_heading=section["heading"], source=src("potential dependency impact"),
                        parent_change_request=cr_id, parent_requirement_id=parent_id, line_number=block["line"])


def _add_open_item(builder, section, block, src, label_to_crs):
    text = block["text"]
    is_question = "?" in text
    question, trailing = text, ""
    if is_question:
        head, _, tail = text.partition("?")
        question, trailing = head.strip() + "?", tail.strip()
    parent_cr, related, basis = _link_to_change_requests(text, builder.change_requests, label_to_crs)
    record = builder.add(
        category="OPEN_QUESTION" if is_question else "ASSUMPTION",
        origin=OPEN_QUESTION if is_question else ASSUMPTION,
        description=question, source_text=text,
        section_heading=section["heading"], source=src("assumptions and open questions"),
        parent_change_request=parent_cr, related_change_requests=related, link_basis=basis,
        line_number=block["line"], needs_review=True)
    if trailing and ASSUMPTION_HINT_RE.search(trailing):   # e.g. "The wording currently means strictly less than 500."
        builder.add(category="ASSUMPTION", origin=ASSUMPTION, description=trailing, source_text=trailing,
                    section_heading=section["heading"], source=src("assumption embedded in open question"),
                    parent_change_request=parent_cr, related_change_requests=related, link_basis=basis,
                    related_open_question=record["requirement_id"], line_number=block["line"],
                    needs_review=True)
    elif trailing:
        record["note"] = trailing


# ---------------------------------------------------------------------------
# LLM fallback for unstructured documents
# ---------------------------------------------------------------------------

def _llm_prompt(chunk: str, number: int) -> str:
    return f"""You are a business requirements analyst. Extract requirements from SECTION {number}.

SECTION TEXT:
{chunk}

For every requirement return:
- origin: one of CHANGE_REQUEST, ACCEPTANCE_CRITERION, PROPOSED_STORY_SPECIFICATION, DEPENDENCY_CONSTRAINT,
  ASSUMPTION, OPEN_QUESTION
- category: one of FUNCTIONAL, BUSINESS_RULE, NON_FUNCTIONAL, CONSTRAINT, ASSUMPTION, OPEN_QUESTION
- description: the requirement
- source_text: an EXACT quotation copied from the section text
- source: heading or paragraph reference

Rules: preserve numbers, thresholds, negations and exceptions; never invent requirements; never turn an
assumption or open question into a confirmed requirement; an acceptance criterion is not an independent
change request; the specification of a proposed new story is PROPOSED_STORY_SPECIFICATION.

Return JSON only: {{"requirements": [{{"origin": "...", "category": "...", "description": "...",
"source_text": "...", "source": "..."}}]}}"""


def extract_from_chunk(chunk: str, chunk_number: int) -> list:
    response = llm_service.generate_response(_llm_prompt(chunk, chunk_number), json_mode=True)
    items = parse_json_object(response).get("requirements")
    if not isinstance(items, list):
        raise ValueError(f"Invalid requirements list in section {chunk_number}.")
    valid = []
    for item in items:
        if not isinstance(item, dict):
            continue
        description, origin, category = item.get("description"), item.get("origin"), item.get("category")
        if (not (isinstance(description, str) and description.strip()) or origin not in REQUIREMENT_ORIGINS
                or origin == STORY_REFERENCE or category not in VALID_CATEGORIES):
            continue
        source_text = item.get("source_text") if isinstance(item.get("source_text"), str) else ""
        verified = bool(source_text) and quote_in_text(source_text, chunk)
        valid.append({"origin": origin, "category": category, "description": description.strip(),
                      "source_text": source_text.strip() if verified else description.strip(),
                      "source": str(item.get("source") or f"section {chunk_number}").strip(),
                      "source_text_verified": verified})
    return valid


def _llm_fallback(document_text: str) -> list:
    builder = _Builder()
    for number, chunk in enumerate(split_document_into_chunks(document_text), start=1):
        for item in extract_from_chunk(chunk, number):
            flags = [] if item["source_text_verified"] else ["SOURCE_TEXT_NOT_VERIFIED"]
            builder.add(category=item["category"], origin=item["origin"], description=item["description"],
                        source_text=item["source_text"], source=item["source"], extraction_method="LLM",
                        needs_review=True, flags=flags)
    return builder.records


# ---------------------------------------------------------------------------
# Post-processing
# ---------------------------------------------------------------------------

def flag_duplicates(requirements: list) -> list:
    """Flag exact duplicates and strong overlaps. Nothing is deleted or merged."""
    comparable = [r for r in requirements if r["origin"] in
                  {CHANGE_REQUEST, ACCEPTANCE_CRITERION, PROPOSED_STORY_SPECIFICATION}]
    for index, left in enumerate(comparable):
        for right in comparable[index + 1:]:
            if normalize_text(left["description"]) == normalize_text(right["description"]):
                kind = "EXACT_DUPLICATE"
            elif jaccard(left["description"], right["description"]) >= 0.8:
                kind = "HIGH_OVERLAP"
            else:
                continue
            right["possible_duplicate_of"].append({"requirement_id": left["requirement_id"], "kind": kind})
            right["needs_review"] = True
            if f"{kind}_FLAGGED" not in right["flags"]:
                right["flags"].append(f"{kind}_FLAGGED")
    return requirements


def consolidate_requirements(candidate_requirements: list) -> list:
    """Never discards requirements: duplicates and overlaps are flagged for review."""
    return flag_duplicates(candidate_requirements)


def extract_requirements(document_text: str) -> list:
    """Extract structured, traceable requirements from document text."""
    if not isinstance(document_text, str) or not document_text.strip():
        raise ValueError("Document text cannot be empty.")
    requirements = parse_structured_requirements(document_text)
    if not requirements:
        requirements = _llm_fallback(document_text)
    requirements = consolidate_requirements(requirements)
    counts = {}
    for item in requirements:
        counts[item["origin"]] = counts.get(item["origin"], 0) + 1
    print(f"Requirement extraction completed: {len(requirements)} records {counts}")
    return requirements
