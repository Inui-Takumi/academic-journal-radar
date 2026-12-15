"""Explainable paper relevance filtering."""

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass

from paper_radar.models import Paper, TopicConfig

DEFAULT_EXCLUDED_TITLE_PHRASES = (
    "author correction",
    "publisher correction",
    "correction to",
    "retraction note",
    "retraction:",
    "daily briefing",
    "obituary",
)
FILTER_ALGORITHM_VERSION = "2.0.0"


@dataclass(frozen=True, slots=True)
class FilterResult:
    """An explainable relevance decision for one paper and topic."""

    matched: bool
    score: int
    title_hits: tuple[str, ...] = ()
    abstract_hits: tuple[str, ...] = ()
    excluded_reason: str | None = None
    abstract_missing: bool = False
    normalized_score: float = 0.0
    field_coverage: float = 0.0
    required_hits: tuple[str, ...] = ()
    unmet_required_terms: tuple[str, ...] = ()
    excluded_hits: tuple[str, ...] = ()


class RuleBasedFilter:
    """Score papers using configurable title and abstract term weights."""

    def __init__(
        self,
        excluded_title_phrases: tuple[str, ...] = DEFAULT_EXCLUDED_TITLE_PHRASES,
    ) -> None:
        self.excluded_title_phrases = tuple(
            _normalize_text(phrase)
            for phrase in excluded_title_phrases
            if phrase.strip()
        )

    @property
    def algorithm_version(self) -> str:
        return FILTER_ALGORITHM_VERSION

    def config_hash(self, topic: TopicConfig) -> str:
        """Return a deterministic hash for every rule affecting a decision."""
        payload = {
            "algorithm_version": self.algorithm_version,
            "excluded_title_phrases": self.excluded_title_phrases,
            "topic": {
                "name": topic.name,
                "keywords": topic.keywords,
                "synonyms": topic.synonyms,
                "required_terms": topic.required_terms,
                "excluded_terms": topic.excluded_terms,
                "synonym_groups": topic.synonym_groups,
                "minimum_score": topic.minimum_score,
                "title_weight": topic.title_weight,
                "abstract_weight": topic.abstract_weight,
            },
        }
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(serialized.encode()).hexdigest()

    def evaluate(self, paper: Paper, topic: TopicConfig) -> FilterResult:
        """Evaluate one paper and retain the evidence behind the decision."""
        title = _normalize_text(paper.title)
        abstract = _normalize_text(paper.abstract or "")
        abstract_missing = not bool(abstract)
        field_coverage = 0.5 if abstract_missing else 1.0

        for phrase in self.excluded_title_phrases:
            if phrase in title:
                return FilterResult(
                    matched=False,
                    score=0,
                    excluded_reason=f"title contains excluded phrase: {phrase}",
                    abstract_missing=abstract_missing,
                    field_coverage=field_coverage,
                )

        alias_groups = _alias_groups(topic)
        excluded_hits = _matching_aliases(
            title,
            abstract,
            tuple(_aliases_for(term, alias_groups) for term in topic.excluded_terms),
        )
        if excluded_hits:
            return FilterResult(
                matched=False,
                score=0,
                excluded_reason="contains excluded terms: " + ", ".join(excluded_hits),
                abstract_missing=abstract_missing,
                field_coverage=field_coverage,
                excluded_hits=excluded_hits,
            )

        required_concepts = _concepts(topic.required_terms, alias_groups)
        optional_concepts = tuple(
            concept
            for concept in _concepts(topic.keywords + topic.synonyms, alias_groups)
            if concept not in required_concepts
        )
        concepts = required_concepts + optional_concepts
        title_hits, title_concept_hits = _field_hits(title, concepts)
        abstract_hits, abstract_concept_hits = _field_hits(abstract, concepts)
        required_hits = tuple(
            _first_matching_alias(title, abstract, concept)
            for concept in required_concepts
            if _first_matching_alias(title, abstract, concept) is not None
        )
        unmet_required = tuple(
            concept[0]
            for concept in required_concepts
            if _first_matching_alias(title, abstract, concept) is None
        )
        score = (
            title_concept_hits * topic.title_weight
            + abstract_concept_hits * topic.abstract_weight
        )
        available_weight = topic.title_weight + (
            0 if abstract_missing else topic.abstract_weight
        )
        maximum_score = len(concepts) * available_weight
        normalized_score = (
            round(score / maximum_score * 100, 2) if maximum_score else 0.0
        )
        return FilterResult(
            matched=not unmet_required and score >= topic.minimum_score,
            score=score,
            title_hits=title_hits,
            abstract_hits=abstract_hits,
            abstract_missing=abstract_missing,
            normalized_score=normalized_score,
            field_coverage=field_coverage,
            required_hits=required_hits,
            unmet_required_terms=unmet_required,
        )


def _normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", normalized).split())


def _contains_term(text: str, term: str) -> bool:
    """Match complete terms while still supporting punctuation and CJK text."""
    if not text:
        return False
    normalized_term = _normalize_text(term)
    if not normalized_term:
        return False
    if re.search(r"[\u3400-\u9fff]", normalized_term):
        return normalized_term in text
    pattern = rf"(?<!\w){re.escape(normalized_term)}(?!\w)"
    return re.search(pattern, text) is not None


def paper_content_hash(paper: Paper) -> str:
    """Hash only paper fields that influence filtering decisions."""
    payload = json.dumps(
        {
            "title": _normalize_text(paper.title),
            "abstract": _normalize_text(paper.abstract or ""),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _alias_groups(topic: TopicConfig) -> dict[str, tuple[str, ...]]:
    groups: dict[str, tuple[str, ...]] = {}
    for values in topic.synonym_groups:
        normalized = tuple(dict.fromkeys(_normalize_text(value) for value in values))
        normalized = tuple(value for value in normalized if value)
        for value in normalized:
            groups[value] = normalized
    return groups


def _aliases_for(
    term: str,
    alias_groups: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    normalized = _normalize_text(term)
    return alias_groups.get(normalized, (normalized,))


def _concepts(
    terms: tuple[str, ...],
    alias_groups: dict[str, tuple[str, ...]],
) -> tuple[tuple[str, ...], ...]:
    concepts: list[tuple[str, ...]] = []
    for term in terms:
        aliases = _aliases_for(term, alias_groups)
        if aliases and aliases not in concepts:
            concepts.append(aliases)
    return tuple(concepts)


def _field_hits(
    text: str,
    concepts: tuple[tuple[str, ...], ...],
) -> tuple[tuple[str, ...], int]:
    hits: list[str] = []
    matched_concepts = 0
    for concept in concepts:
        aliases = tuple(alias for alias in concept if _contains_term(text, alias))
        if aliases:
            matched_concepts += 1
            hits.extend(alias for alias in aliases if alias not in hits)
    return tuple(hits), matched_concepts


def _first_matching_alias(
    title: str,
    abstract: str,
    concept: tuple[str, ...],
) -> str | None:
    return next(
        (
            alias
            for alias in concept
            if _contains_term(title, alias) or _contains_term(abstract, alias)
        ),
        None,
    )


def _matching_aliases(
    title: str,
    abstract: str,
    concepts: tuple[tuple[str, ...], ...],
) -> tuple[str, ...]:
    hits: list[str] = []
    for concept in concepts:
        for alias in concept:
            if (
                _contains_term(title, alias) or _contains_term(abstract, alias)
            ) and alias not in hits:
                hits.append(alias)
    return tuple(hits)
