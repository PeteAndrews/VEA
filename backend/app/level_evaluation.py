"""Shared response reading and per-level presentation.

The reading does not depend on the examiner's tentative level. Presentation
only chooses which part of that reading to show.
"""

from __future__ import annotations

from typing import Any

GUIDANCE_RELATIONS = frozenset(
    {"CONSTRAINS", "CLARIFIES", "REJECTS", "APPLIES_TO", "EXTENDS", "ACCEPTS"}
)
REQUIREMENT_EDGE_RELATIONS = frozenset({"CONSTRAINS", "APPLIES_TO"})
ROLE_BY_RELATION = {
    "CONSTRAINS": "requirement",
    "CLARIFIES": "clarification",
    "REJECTS": "limit",
    "APPLIES_TO": "scope",
    "EXTENDS": "extension",
    "ACCEPTS": "alternative",
}
ROLE_LABELS = {
    "requirement": "Requirement",
    "clarification": "Clarification",
    "alternative": "Alternative",
    "credit": "Credit",
    "extension": "Extension",
    "limit": "Limit",
    "scope": "Scope",
}
LEAF_STATUSES = frozenset({"met", "partial", "unmet", "uncertain"})
DESCRIPTOR_FITS = frozenset({"fits", "partial", "does_not_fit", "unclear"})


def guidance_role(relation: str, source: dict[str, Any]) -> str:
    """Map a graph relation to a role. Level-rule text stays a requirement."""
    if source.get("node_type") == "level_rule" and relation in REQUIREMENT_EDGE_RELATIONS:
        return "requirement"
    role = ROLE_BY_RELATION.get(relation, "scope")
    text = str(source.get("text") or "").lower()
    if role in {"scope", "clarification", "extension"} and "credit" in text:
        return "credit"
    return role


def spans_overlap(
    a_start: int | None,
    a_end: int | None,
    b_start: int | None,
    b_end: int | None,
) -> bool:
    if a_start is None or a_end is None or b_start is None or b_end is None:
        return False
    return a_start < b_end and b_start < a_end


def _disagrees(jev_relation: str | None, stance: str) -> bool:
    """Conflict only when a local verdict and a reading disagree about one span."""
    if jev_relation in {"DOES_NOT_SUPPORT", "UNCERTAIN"} and stance == "evident":
        return True
    if jev_relation == "SUPPORTS" and stance == "not_evident":
        return True
    if jev_relation == "PARTIALLY_SUPPORTS" and stance in {"evident", "not_evident"}:
        return True
    return False


def requirement_leaf_status(
    *,
    links: list[dict[str, Any]],
    citations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Combine examiner links, local JEV verdicts, and reading citations.

    A partial or unsupported link does not lower the outcome when other
    evidence in the response meets the requirement. Pending JEV is not support.
    """
    conflicted_citations: set[int] = set()
    conflicted_links: set[int] = set()
    for link_index, link in enumerate(links):
        for citation_index, citation in enumerate(citations):
            if not spans_overlap(
                link.get("start_char"),
                link.get("end_char"),
                citation.get("start_char"),
                citation.get("end_char"),
            ):
                continue
            if _disagrees(link.get("jev_relation"), str(citation.get("stance") or "")):
                conflicted_citations.add(citation_index)
                conflicted_links.add(link_index)

    def free_citations(stance: str) -> list[dict[str, Any]]:
        return [
            citation
            for index, citation in enumerate(citations)
            if index not in conflicted_citations and citation.get("stance") == stance
        ]

    def free_links(relation: str) -> list[dict[str, Any]]:
        return [
            link
            for index, link in enumerate(links)
            if index not in conflicted_links and link.get("jev_relation") == relation
        ]

    evident_elsewhere = bool(free_citations("evident") or free_links("SUPPORTS"))
    partial_elsewhere = bool(free_citations("partial") or free_links("PARTIALLY_SUPPORTS"))
    not_evident = any(citation.get("stance") == "not_evident" for citation in citations)
    conflicts = bool(conflicted_citations or conflicted_links)
    weak_mapping = any(
        link.get("jev_relation") in {"DOES_NOT_SUPPORT", "PARTIALLY_SUPPORTS", "UNCERTAIN"}
        for link in links
    )

    if evident_elsewhere:
        status = "met"
    elif conflicts:
        status = "uncertain"
    elif partial_elsewhere:
        status = "partial"
    elif not_evident:
        status = "unmet"
    else:
        status = "uncertain"

    notes: list[str] = []
    if status == "met" and weak_mapping:
        notes.append(
            "A linked span is unsupported or only partial. Other evidence in the response still meets this requirement."
        )
    if not links and status == "met":
        notes.append("This requirement is evident in the response, and it has not been linked.")
    return {
        "status": status,
        "satisfied": status == "met",
        "conflicted": conflicts and not evident_elsewhere,
        "mapping_notes": notes,
        "unmapped": not links,
        "evidence": [
            {
                "start_char": citation.get("start_char"),
                "end_char": citation.get("end_char"),
                "text": citation.get("text"),
                "criterion_id": citation.get("criterion_id"),
                "stance": citation.get("stance"),
            }
            for citation in citations
            if citation.get("text") or citation.get("start_char") is not None
        ],
    }


def combine_statuses(operator: str, statuses: list[str], minimum: int = 1) -> str:
    values = [status if status in LEAF_STATUSES else "uncertain" for status in statuses]
    if not values:
        return "met"
    if operator == "all":
        if any(status == "unmet" for status in values):
            return "unmet"
        if any(status == "uncertain" for status in values):
            return "uncertain"
        if any(status == "partial" for status in values):
            return "partial"
        return "met"
    if operator == "any":
        if any(status == "met" for status in values):
            return "met"
        if any(status == "partial" for status in values):
            return "partial"
        if any(status == "uncertain" for status in values):
            return "uncertain"
        return "unmet"
    if operator == "at_least":
        met = sum(status == "met" for status in values)
        partial = sum(status == "partial" for status in values)
        uncertain = sum(status == "uncertain" for status in values)
        if met >= minimum:
            return "met"
        if met + partial >= minimum:
            return "partial"
        if met + partial + uncertain >= minimum:
            return "uncertain"
        return "unmet"
    raise ValueError(f"Unknown operator: {operator}")


def locate_quote(response_text: str, quote: str) -> tuple[int, int] | None:
    cleaned = " ".join(str(quote or "").split())
    if not cleaned:
        return None
    haystack = response_text or ""
    index = haystack.find(cleaned)
    if index < 0:
        index = haystack.lower().find(cleaned.lower())
    if index < 0:
        return None
    return index, index + len(cleaned)


def _normalise_evidence(response_text: str, evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw in evidence or []:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text") or "").strip()
        start = raw.get("start_char")
        end = raw.get("end_char")
        if (start is None or end is None) and text:
            located = locate_quote(response_text, text)
            if located is not None:
                start, end = located
        stance = str(raw.get("stance") or "evident")
        if stance not in {"evident", "partial", "not_evident"}:
            stance = "evident"
        items.append(
            {
                "start_char": start,
                "end_char": end,
                "text": text,
                "criterion_id": raw.get("criterion_id"),
                "stance": stance,
            }
        )
    return items


def _citations_for_leaf(
    leaf: dict[str, Any],
    citations_by_rule: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    subtree = set(leaf.get("subtree_ids") or [])
    subtree.add(leaf.get("criterion_id"))
    chosen: list[dict[str, Any]] = []
    for citation in citations_by_rule.get(leaf.get("rule_id") or "", []):
        criterion_id = citation.get("criterion_id")
        if criterion_id and criterion_id not in subtree:
            continue
        chosen.append(citation)
    return chosen


def _links_for_leaf(leaf: dict[str, Any], coded_support: list[dict[str, Any]]) -> list[dict[str, Any]]:
    subtree = set(leaf.get("subtree_ids") or [])
    subtree.add(leaf.get("criterion_id"))
    coding_ids = set(leaf.get("coding_ids") or [])
    links = [
        item
        for item in coded_support
        if item.get("criterion_id") in subtree or item.get("coding_id") in coding_ids
    ]
    if links or not coding_ids:
        return links
    return [
        {
            "coding_id": coding_id,
            "criterion_id": leaf.get("criterion_id"),
            "jev_relation": None,
            "start_char": None,
            "end_char": None,
        }
        for coding_id in coding_ids
    ]


def evaluate_requirement_leaves(
    leaves: list[dict[str, Any]],
    coded_support: list[dict[str, Any]],
    reading: dict[str, Any],
    response_text: str,
) -> list[dict[str, Any]]:
    citations_by_rule: dict[str, list[dict[str, Any]]] = {}
    finding_status_by_rule: dict[str, str] = {}
    for level in reading.get("levels") or []:
        if not isinstance(level, dict):
            continue
        for finding in level.get("requirement_findings") or []:
            if not isinstance(finding, dict) or not finding.get("rule_id"):
                continue
            rule_id = str(finding["rule_id"])
            citations_by_rule.setdefault(rule_id, []).extend(
                _normalise_evidence(response_text, list(finding.get("evidence") or []))
            )
            status = str(finding.get("status") or "")
            if status == "unclear":
                status = "uncertain"
            if status in LEAF_STATUSES:
                finding_status_by_rule[rule_id] = status
    evaluated: list[dict[str, Any]] = []
    for leaf in leaves:
        status = requirement_leaf_status(
            links=_links_for_leaf(leaf, coded_support),
            citations=_citations_for_leaf(leaf, citations_by_rule),
        )
        finding_status = finding_status_by_rule.get(str(leaf.get("rule_id") or ""))
        if status["status"] != "met" and not status.get("conflicted") and finding_status in {"unmet", "partial"}:
            if finding_status == "unmet" or status["status"] == "uncertain":
                status = {**status, "status": finding_status, "satisfied": finding_status == "met"}
        evaluated.append({**leaf, **status, "kind": "requires"})
    return evaluated


def assemble_response_evaluation(context: dict[str, Any], reading: dict[str, Any] | None) -> dict[str, Any]:
    reading = reading or {}
    response_text = str(context.get("full_response") or "")
    levels_in: dict[int, dict[str, Any]] = {}
    for item in reading.get("levels") or []:
        if isinstance(item, dict) and item.get("level") is not None:
            levels_in[int(item["level"])] = item
    leaves = evaluate_requirement_leaves(
        list(context.get("requirement_leaves") or []),
        list(context.get("coded_support") or []),
        reading,
        response_text,
    )
    guidance = list(context.get("level_guidance") or [])
    level_entries: list[dict[str, Any]] = []
    for descriptor in context.get("all_level_descriptors") or []:
        level = int(descriptor["level"])
        source = levels_in.get(level) or {}
        fit = str(source.get("descriptor_fit") or "unclear")
        if fit not in DESCRIPTOR_FITS:
            fit = "unclear"
        findings = {
            str(finding.get("rule_id")): finding
            for finding in source.get("requirement_findings") or []
            if isinstance(finding, dict) and finding.get("rule_id")
        }
        level_leaves = [leaf for leaf in leaves if leaf.get("level") == level]
        covered_rules = {leaf.get("rule_id") for leaf in level_leaves}
        requirements: list[dict[str, Any]] = list(level_leaves)
        for item in guidance:
            if item.get("level") != level or item.get("role") != "requirement":
                continue
            if item.get("node_id") in covered_rules:
                continue
            finding = findings.get(str(item.get("node_id"))) or {}
            status = str(finding.get("status") or "uncertain")
            if status == "unclear":
                status = "uncertain"
            if status not in LEAF_STATUSES:
                status = "uncertain"
            requirements.append(
                {
                    "level": level,
                    "rule_id": item.get("node_id"),
                    "criterion_id": None,
                    "criterion_text": item.get("text"),
                    "rule_text": item.get("text"),
                    "text": item.get("text"),
                    "status": status,
                    "satisfied": status == "met",
                    "mapping_notes": [],
                    "unmapped": False,
                    "kind": "textual",
                    "evidence": _normalise_evidence(response_text, list(finding.get("evidence") or [])),
                }
            )
        level_entries.append(
            {
                "level": level,
                "descriptor_fit": fit,
                "descriptor_note": str(source.get("descriptor_note") or "").strip(),
                "descriptor_text": descriptor.get("text"),
                "requirements": requirements,
                "requirement_status": (
                    combine_statuses("all", [item["status"] for item in requirements]) if requirements else "met"
                ),
            }
        )
    higher = reading.get("higher_level_case") if isinstance(reading.get("higher_level_case"), dict) else {}
    characteristics = [
        str(item).strip()
        for item in (higher or {}).get("characteristics") or []
        if str(item).strip()
    ]
    meaningful = bool((higher or {}).get("meaningful")) and len(characteristics) >= 2
    return {
        "levels": level_entries,
        "higher_level_case": {
            "meaningful": meaningful,
            "note": str((higher or {}).get("note") or "").strip(),
            "characteristics": characteristics,
        },
        "uncertainties": [
            str(item).strip() for item in reading.get("uncertainties") or [] if str(item).strip()
        ],
        "reading_evidence": [
            evidence
            for entry in level_entries
            for requirement in entry["requirements"]
            for evidence in requirement.get("evidence") or []
        ],
    }


def key_guidance_for_level(guidance: list[dict[str, Any]], level: int) -> str:
    order = ["requirement", "limit", "clarification", "alternative", "credit", "extension", "scope"]
    parts: list[str] = []
    seen: set[str] = set()
    for role in order:
        for item in guidance:
            if item.get("level") != level or item.get("role") != role:
                continue
            text = " ".join(str(item.get("text") or "").split())
            if not text or text in seen:
                continue
            seen.add(text)
            parts.append(f"{ROLE_LABELS.get(role, role)}: {text}")
    return " ".join(parts[:8])


def _is_clear_fit(entry: dict[str, Any]) -> bool:
    """Descriptor met and requirements met. A partial reading is not a clear fit."""
    return (
        entry.get("descriptor_fit") == "fits"
        and entry.get("requirement_status", "met") == "met"
    )


def _is_borderline_fit(entry: dict[str, Any]) -> bool:
    """A partial descriptor or a partial requirement, still short of a clear fit."""
    if _is_clear_fit(entry):
        return False
    fit = entry.get("descriptor_fit")
    requirement = entry.get("requirement_status", "met")
    if fit == "does_not_fit" or requirement == "unmet":
        return False
    return fit == "partial" or requirement == "partial"


def _alignment(descriptor_fit: str, requirement_status: str) -> str:
    if requirement_status == "unmet" and descriptor_fit == "does_not_fit":
        return "DOES_NOT_ALIGN"
    if requirement_status == "unmet":
        return "PARTIALLY_ALIGNS"
    if requirement_status in {"partial", "uncertain"}:
        if descriptor_fit == "does_not_fit":
            return "DOES_NOT_ALIGN"
        if descriptor_fit == "unclear" and requirement_status == "uncertain":
            return "UNCERTAIN"
        return "PARTIALLY_ALIGNS"
    return {
        "fits": "ALIGNS",
        "partial": "PARTIALLY_ALIGNS",
        "does_not_fit": "DOES_NOT_ALIGN",
        "unclear": "UNCERTAIN",
    }.get(descriptor_fit, "UNCERTAIN")


def _short(text: str, limit: int = 180) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def present_selected_level(
    evaluation: dict[str, Any],
    level: int,
    *,
    guidance: list[dict[str, Any]],
    coded_support: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the panel fields for one tentative level from a shared evaluation."""
    entry = next((item for item in evaluation.get("levels") or [] if item.get("level") == level), None)
    if entry is None:
        entry = {
            "level": level,
            "descriptor_fit": "unclear",
            "descriptor_note": "",
            "descriptor_text": "",
            "requirements": [],
            "requirement_status": "uncertain",
        }
    alignment = _alignment(entry.get("descriptor_fit") or "unclear", entry.get("requirement_status") or "met")
    higher_entries = [item for item in evaluation.get("levels") or [] if item.get("level", 0) > level]
    clear_higher = [item for item in higher_entries if _is_clear_fit(item)]
    # A clear higher fit removes Broadly aligns below it. A borderline higher
    # fit (partial descriptor or partial requirement) does not, so the
    # neighbouring level can still broadly align.
    capped_by_clear_higher = False
    if clear_higher and alignment == "ALIGNS":
        alignment = "DOES_NOT_ALIGN"
        capped_by_clear_higher = True
    requirements = list(entry.get("requirements") or [])
    needs: list[str] = []
    seen: set[str] = set()

    def add(line: str) -> None:
        cleaned = " ".join(line.split())
        if cleaned and cleaned not in seen:
            needs.append(cleaned)
            seen.add(cleaned)

    for requirement in requirements:
        text = _short(requirement.get("criterion_text") or requirement.get("text") or requirement.get("rule_text") or "")
        status = requirement.get("status")
        if status == "unmet":
            add(f"This level: {text} is not evident in the response.")
        elif status == "partial":
            add(f"This level: {text} is only partly evident.")
        elif status == "uncertain":
            add(f"This level: {text} is not yet clear from the response.")
        for note in requirement.get("mapping_notes") or []:
            add(f"Mapping: {note}")

    for note in evaluation.get("uncertainties") or []:
        add(f"Uncertainty: {note}")

    if capped_by_clear_higher:
        add("Higher level: the response fits a higher level more closely than this one.")

    higher = evaluation.get("higher_level_case") or {}
    higher_levels = [item for item in evaluation.get("levels") or [] if item.get("level", 0) > level]
    higher_has_ground = bool(higher_levels) and any(
        item.get("requirement_status") != "unmet" for item in higher_levels
    )
    higher_line = ""
    if alignment == "ALIGNS" and higher.get("meaningful") and higher_has_ground:
        detail = higher.get("note") or "; ".join(higher.get("characteristics") or [])
        higher_line = _short(detail)
        if higher_line:
            add(f"Higher level: {higher_line}")

    direction = None
    intervention_type = "SILENCE"
    message = ""
    label = str(level)
    unmet = next((item for item in requirements if item.get("status") == "unmet"), None)
    partial = next((item for item in requirements if item.get("status") == "partial"), None)
    if alignment == "UNCERTAIN" or (
        entry.get("descriptor_fit") == "unclear" and entry.get("requirement_status") == "uncertain"
    ):
        intervention_type = "REVIEW"
        message = (
            f"The explicit requirements for Level {label} are not yet clear from the response. "
            "This is not a firm challenge while that reading is still open."
        )
    elif capped_by_clear_higher:
        direction = "higher_characteristics"
        intervention_type = "CHALLENGE"
        message = (
            f"The response fits a higher level more closely than Level {label}. "
            "Worth another look before confirming. This is not a recommendation to change the level."
        )
    elif unmet is not None or entry.get("descriptor_fit") == "does_not_fit" or partial is not None:
        direction = "reconsider_fit"
        intervention_type = "CHALLENGE"
        if unmet is not None:
            text = _short(unmet.get("criterion_text") or unmet.get("text") or "")
            message = (
                f"For Level {label}, {text} is not evident in the response. "
                "That is about the response itself. The level remains your decision."
            )
        elif entry.get("descriptor_fit") == "does_not_fit":
            message = (
                f"The response's detail, relevance, or linking does not sit comfortably with the Level {label} descriptor. "
                "Worth another look before confirming. The level remains your decision."
            )
        else:
            text = _short(partial.get("criterion_text") or partial.get("text") or "")
            message = (
                f"For Level {label}, {text} is only partly evident. "
                "Worth another look before confirming. The level remains your decision."
            )
    elif alignment == "ALIGNS" and higher.get("meaningful") and higher_has_ground:
        direction = "higher_characteristics"
        intervention_type = "CHALLENGE"
        detail = higher_line or "several characteristics associated with a higher level"
        message = (
            f"Taken together, {detail}. These are characteristics associated with a higher level, "
            "for you to weigh. This is not a recommendation to change the level."
        )

    from app.level_context import summarize_coded_evidence

    # Only a SUPPORTS verdict is verified support. Pending and partial stay out of the tick list.
    supporting = [item for item in coded_support if item.get("jev_relation") == "SUPPORTS"]
    evidence_mapped = summarize_coded_evidence(supporting)
    reason = message or entry.get("descriptor_note") or ""
    summary = {
        "level": level,
        "descriptor_text": entry.get("descriptor_text"),
        "ai_check_label": {
            "ALIGNS": "Broadly aligns",
            "PARTIALLY_ALIGNS": "Needs review",
            "DOES_NOT_ALIGN": "Does not align",
            "UNCERTAIN": "Needs review",
        }.get(alignment, "Needs review"),
        "alignment": alignment,
        "reason": reason,
        "evidence_mapped": evidence_mapped,
        "needs_attention": needs,
        "key_guidance": key_guidance_for_level(guidance, level),
        "mapped_evidence_detail": [
            {
                "criterion_id": item["criterion_id"],
                "label": item["label"],
                "spans": item["spans"],
            }
            for item in evidence_mapped
        ],
    }
    intervention = {
        "type": intervention_type,
        "reasons": [direction or intervention_type.lower()],
        "message": message,
        "nuance_items": [],
        "direction": direction,
    }
    verdict = {
        "selected_level": level,
        "best_fit_level": None,
        "alignment": alignment,
        "outcome": alignment,
        "dimension_coverage": {},
        "unresolved": list(needs),
        "reason": reason,
        "direction": direction,
    }
    return {
        "summary": summary,
        "intervention": intervention,
        "verdict": verdict,
        "reading_evidence": [
            evidence
            for requirement in requirements
            for evidence in requirement.get("evidence") or []
        ],
    }
