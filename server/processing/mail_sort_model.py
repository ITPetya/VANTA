"""Detection of advertising in the inbox: features, the model of a user, rules, protections.

Everything in this module is a pure function: no database, no network, no LLM call. The model
is deliberately simple and readable:

* A fixed starting estimate from the features of the mail (the classification ``promotional``,
  List-Unsubscribe, List-Id, Precedence bulk, noreply sender, many links and images).
* Plus what was learned from the answers of the user: a naive Bayes style sum over the sender,
  the domain and the words of subject and text start (``MailSortModel``). Retrained after
  every answer and every night from the stored labels, so the model is a function of the labels.
* Explicit rules (always, never for a sender or domain) beat the model.

The protections (``protection_reason``) are checked before everything else and are never
overridden by the model or by a rule. See docs/MAIL-SORTIEREN.md.
"""

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parseaddr
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from server.ingest.mail import MailRecord
from server.processing.classify import Analysis, is_automatic_sender

MAX_WORDS = 40
TEXT_START_CHARS = 400
MAX_MODEL_TOKENS = 6000
# Evidence limit of the learned part (log odds), so that a few answers cannot decide alone.
MAX_LEARNED = 6.0
# Weight of the kinds of features in the learned part.
WEIGHTS = {"s": 2.0, "d": 1.5, "w": 0.4}
_WORD = re.compile(r"[a-zäöüß]{4,20}")

RuleKind = Literal["sender", "domain"]
RuleVerdict = Literal["always", "never"]


# --- Features ----------------------------------------------------------------------------


def sender_address(sender: str | None) -> str:
    """Lower case address of a sender header, empty if there is none."""
    if not sender:
        return ""
    return parseaddr(sender)[1].strip().lower()


def address_domain(address: str) -> str:
    return address.rsplit("@", 1)[1] if "@" in address else ""


@dataclass(frozen=True)
class MailFeatures:
    address: str
    domain: str
    promotional: bool | None
    unsubscribe: bool
    list_id: bool
    precedence_bulk: bool
    automatic_sender: bool
    link_count: int
    image_count: int
    words: tuple[str, ...]


def extract_features(record: MailRecord, analysis: Analysis | None) -> MailFeatures:
    address = sender_address(record.sender)
    seen: dict[str, None] = {}
    for word in _WORD.findall(f"{record.subject} {record.text[:TEXT_START_CHARS]}".lower()):
        seen.setdefault(word, None)
        if len(seen) >= MAX_WORDS:
            break
    return MailFeatures(
        address=address,
        domain=address_domain(address),
        promotional=analysis.promotional if analysis is not None else None,
        # Mails stored before the single header features existed only have ``bulk``.
        unsubscribe=record.unsubscribe or (record.bulk and not record.precedence_bulk),
        list_id=record.list_id,
        precedence_bulk=record.precedence_bulk,
        automatic_sender=is_automatic_sender(record.sender),
        link_count=record.link_count,
        image_count=record.image_count,
        words=tuple(seen),
    )


def tokens_of(features: MailFeatures) -> list[str]:
    """Learnable features: sender (``s:``), domain (``d:``) and words (``w:``)."""
    result = []
    if features.address:
        result.append(f"s:{features.address}")
    if features.domain:
        result.append(f"d:{features.domain}")
    result.extend(f"w:{word}" for word in features.words)
    return result


# --- Model -------------------------------------------------------------------------------


class SortModel(BaseModel):
    """Counts per feature: in how many labelled advertising mails (``pos``) and how many
    other mails (``neg``) it appeared."""

    model_config = ConfigDict(extra="forbid")

    n_pos: int = Field(default=0, ge=0)
    n_neg: int = Field(default=0, ge=0)
    pos: dict[str, int] = Field(default_factory=dict)
    neg: dict[str, int] = Field(default_factory=dict)


def train(labels: Iterable[tuple[bool, Sequence[str]]]) -> SortModel:
    """The model from the labels (``True``: advertising). Order does not matter."""
    n_pos = n_neg = 0
    pos: Counter[str] = Counter()
    neg: Counter[str] = Counter()
    for is_promotional, tokens in labels:
        unique = set(tokens)
        if is_promotional:
            n_pos += 1
            pos.update(unique)
        else:
            n_neg += 1
            neg.update(unique)
    total = pos + neg
    # Words seen once are noise; senders and domains count from the first answer.
    keep = {t for t, c in total.items() if not t.startswith("w:") or c >= 2}
    if len(keep) > MAX_MODEL_TOKENS:
        ranked = sorted(keep, key=lambda t: (-total[t], t))
        keep = set(ranked[:MAX_MODEL_TOKENS])
    return SortModel(
        n_pos=n_pos,
        n_neg=n_neg,
        pos={t: c for t, c in pos.items() if t in keep},
        neg={t: c for t, c in neg.items() if t in keep},
    )


def learned_logit(model: SortModel, tokens: Iterable[str]) -> float:
    """Evidence from the answers as log odds (positive: advertising)."""
    alpha = 0.5
    total = 0.0
    for token in set(tokens):
        pos = model.pos.get(token, 0)
        neg = model.neg.get(token, 0)
        if pos + neg == 0:
            continue
        rate_pos = (pos + alpha) / (model.n_pos + 2 * alpha)
        rate_neg = (neg + alpha) / (model.n_neg + 2 * alpha)
        total += WEIGHTS.get(token[:1], 0.4) * math.log(rate_pos / rate_neg)
    return max(-MAX_LEARNED, min(MAX_LEARNED, total))


def heuristic_logit(features: MailFeatures) -> float:
    """Starting estimate without any learning (log odds). Chosen so that the classification
    alone never moves a mail on its own: it needs a second sign."""
    score = -2.5
    if features.promotional is True:
        score += 2.5
    elif features.promotional is False:
        score -= 1.5
    if features.unsubscribe:
        score += 1.5
    if features.list_id:
        score += 0.7
    if features.precedence_bulk:
        score += 0.7
    if features.automatic_sender:
        score += 0.8
    if features.link_count >= 8:
        score += 0.6
    if features.image_count >= 3:
        score += 0.5
    return score


def confidence_of(features: MailFeatures, model: SortModel | None) -> int:
    """Confidence 0 to 100 that the mail is advertising."""
    logit = heuristic_logit(features)
    if model is not None:
        logit += learned_logit(model, tokens_of(features))
    return round(100 / (1 + math.exp(-logit)))


# --- Rules -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    kind: RuleKind
    verdict: RuleVerdict
    value: str


def normalize_rule_value(kind: RuleKind, value: str) -> str:
    cleaned = value.strip().lower()
    return cleaned if kind == "sender" else cleaned.removeprefix("@")


def rule_verdict(rules: Iterable[Rule], address: str) -> RuleVerdict | None:
    """Verdict of the rules for a sender: a rule for the exact address beats one for the
    domain; ``never`` beats ``always`` on the same level."""
    domain = address_domain(address)
    by_level: dict[int, set[str]] = {0: set(), 1: set()}
    for rule in rules:
        if rule.kind == "sender" and rule.value == address and address:
            by_level[0].add(rule.verdict)
        elif rule.kind == "domain" and rule.value == domain and domain:
            by_level[1].add(rule.verdict)
    for level in (0, 1):
        if "never" in by_level[level]:
            return "never"
        if "always" in by_level[level]:
            return "always"
    return None


# --- Protections -------------------------------------------------------------------------


@dataclass(frozen=True)
class SentIndex:
    """What the user wrote: recipients, own Message-IDs and the mails answered."""

    recipients: frozenset[str]
    message_ids: frozenset[str]
    referenced: frozenset[str]

    def wrote_to(self, address: str) -> bool:
        return bool(address) and address in self.recipients

    def in_own_thread(self, record: MailRecord) -> bool:
        """The mail belongs to a thread with an own answer: the user answered it (or a mail of
        its thread), or it answers something the user wrote."""
        if record.message_id and record.message_id in self.referenced:
            return True
        ids = set(record.references)
        if record.in_reply_to:
            ids.add(record.in_reply_to)
        return bool(ids & (self.message_ids | self.referenced))


def build_sent_index(records: Iterable[MailRecord]) -> SentIndex:
    recipients: set[str] = set()
    message_ids: set[str] = set()
    referenced: set[str] = set()
    for record in records:
        for value in (*record.to, *record.cc):
            address = sender_address(value)
            if address:
                recipients.add(address)
        if record.message_id:
            message_ids.add(record.message_id)
        referenced.update(record.references)
        if record.in_reply_to:
            referenced.add(record.in_reply_to)
    return SentIndex(frozenset(recipients), frozenset(message_ids), frozenset(referenced))


def protection_reason(
    record: MailRecord,
    analysis: Analysis | None,
    *,
    verdict: RuleVerdict | None,
    sent: SentIndex,
    received_at: datetime,
    now: datetime,
    min_age: timedelta,
    important: bool = False,
) -> str | None:
    """Why this mail must never be moved, or ``None``. Checked before the model and before
    every rule (an ``always`` rule does not lift it). Senders of the important list
    (``important``) act like the never list. Mails that were restored or answered with
    "keep" never get here: they already have a log row or a question and are not candidates."""
    if verdict == "never":
        return "never_list"
    if important:
        return "important_list"
    if now - received_at < min_age:
        return "too_recent"
    address = sender_address(record.sender)
    if sent.wrote_to(address):
        return "wrote_to_sender"
    if sent.in_own_thread(record):
        return "own_thread"
    if analysis is not None and analysis.action_required:
        return "action_required"
    if analysis is not None and analysis.deadline is not None:
        return "deadline"
    return None


# --- Decision ----------------------------------------------------------------------------

Action = Literal["move", "ask", "none"]


@dataclass(frozen=True)
class Decision:
    action: Action
    confidence: int


def decide(
    confidence: int,
    *,
    verdict: RuleVerdict | None,
    auto_threshold: int,
    ask_threshold: int,
    auto_allowed: bool,
    trial: bool,
) -> Decision:
    """Three levels: high moves, medium asks, low does nothing. An ``always`` rule counts as
    full confidence. ``auto_allowed`` is false without classification or without a synced sent
    folder; in the trial mode nothing is moved automatically (the mail becomes a question)."""
    if verdict == "always":
        confidence = 100
    if confidence >= auto_threshold:
        return Decision("move" if auto_allowed and not trial else "ask", confidence)
    if confidence >= ask_threshold:
        return Decision("ask", confidence)
    return Decision("none", confidence)
