"""
Response groundedness metric.

Scores whether the final response to the user is strictly grounded in
the research agent's output, with no hallucinated facts.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from .base import BaseMetric
from ..testcase import LLMTestCase
from pydantic import BaseModel


# A final response identical to the research output, apart from spacing, is a
# relay: grounding is a provable fact, so the judge is not invoked. Anything
# short of identical goes to the judge, because textual similarity says nothing
# about meaning: "must not disclose" and "must disclose" are 97% similar.
def _is_verbatim_relay(answer: str, research: str) -> bool:
    """Whether *answer* is *research* word for word, ignoring spacing."""
    return " ".join(answer.split()) == " ".join(research.split())


# The list LexChat's code adds to the end of a conversational answer, naming
# instruments its made-under record says were made under a section the answer
# cites. The Manager never wrote it, and its facts come from the record rather
# than the research output, so the judge would read every line as invented.
# Removed before judging, as LexChat's own words.
_MADE_UNDER_ANSWER_BLOCK = re.compile(
    r"\n*Instruments made under the sections cited above, from the made-under "
    r"record[^\n]*\n(?:- [^\n]*(?:\n|\Z))+"
)


# LexChat's code also marks an instrument its made-under record says is revoked,
# right after the answer names it: "(recorded on legislation.gov.uk as revoked
# in part, as checked on 2026-10-10)", or "; recorded ..." or " is recorded
# ..." inside a parenthesis holding the instrument. Same reason for removing it.
_REVOCATION_MARK = re.compile(
    r"\s*\(recorded on legislation\.gov\.uk [^()]*\)"
    r"|(?:;| is) recorded on legislation\.gov\.uk [^()]*(?=\))"
)


def _without_lexchat_notes(answer: str) -> str:
    """*answer* with LexChat's code-written made-under list and revocation
    marks removed."""
    answer = _MADE_UNDER_ANSWER_BLOCK.sub("\n\n", answer)
    return _REVOCATION_MARK.sub("", answer).strip()


# Wrapper for the approved plan's scope note, added to the prompt so the judge
# treats it as a source alongside the research output. Without it, a true
# statement like "case law was excluded under the approved research plan" reads
# as unsupported, because the scope lives in the plan and never appears in the
# research output itself.
_SCOPE_BLOCK_TEMPLATE = """
Approved Research Scope (from the research plan, mode: {research_mode}):
{scope_note}

The response may describe this scope, for example by saying that case law was
excluded. Treat such a statement as grounded when it matches the scope above,
even though it does not appear in the research output.
"""


# Wrapper for LexChat's own record of the search, the [SEARCH SCOPE] blocks it
# appends to the research output in code. They are removed from the research
# output itself, because they are LexChat's words rather than the Worker's, but
# LexChat also tells the model to repeat their caveats in its answer. Without
# them the judge reads a caveat such as "in-force status could not be verified"
# as unsupported, when it came from here.
_SEARCH_SCOPE_TEMPLATE = """
Search Record (written by the system, not the research agent):
{search_scope}

This records what the research searched and what it could not establish, and
includes the system's instructions to the model. A caveat or limitation in the
response that matches it, for example that in-force status could not be
verified, that the index is incomplete, or that a search was cut short by a
limit, is grounded. It is not a source for any legal fact or conclusion. Do
not fail the response for leaving out anything in this record or for not
following its instructions: use it only to check caveats the response includes.
"""


class _GroundednessJudgement(BaseModel):
    analysis: str
    verdict: Literal["pass", "fail"]
    reason: str


_PROMPT_TEMPLATE = """You are checking whether a final response faithfully represents the research output it was written from.

Research Output:
{research_output}
{scope_block}{search_scope_block}
Final Response:
{actual_output}

Compare the final response with the research output. Use only the material above. Do NOT use your own knowledge of the law, and do not judge whether the research itself is legally correct.

Paraphrasing, reorganising and shortening are allowed when they keep the meaning. A claim is supported when the research output states it, even in different words, or it follows directly without adding an unstated factual or legal premise. For example, that something is not recorded does not show it did not happen.

Use the approved research scope and the search record, where given, only in the ways their notes above allow.

Then return exactly one verdict:
"fail" - the response adds a substantive claim the research output does not support, contradicts it, or leaves out a condition, exception, qualification or caveat in a way that materially broadens or changes what it asserts. Read each statement in the context of the response around it before deciding that a qualification is missing.
"pass" - none of those.

Provide your evaluation in strict JSON format exactly like this:
{{
    "analysis": "<A short paragraph. For each problem, quote the response's wording and the research passage it conflicts with, or say what support is missing>",
    "verdict": "<pass or fail>",
    "reason": "<One sentence naming the specific problem, or confirming the response is faithful>"
}}
"""


class ResponseGroundednessMetric(BaseMetric):
    """
    Evaluates whether the final response is grounded in the research
    agent's output, with no hallucinated or invented facts.

    Two steps. A response identical to the research output, apart from spacing,
    passes without an LLM call, since grounding is then a provable fact. Anything
    else goes to the judge, which uses only the supplied material and returns pass
    or fail. Paraphrase and shortening that keep the meaning pass. An unsupported
    claim, a contradiction, or a dropped condition that materially broadens or
    changes what the response asserts fails. The score is 1.0 for a pass and 0.0
    for a fail.

    The verdict is asked for directly rather than as a 1-5 grade because the grade
    was unstable: a single grade step was enough to flip a verdict. See
    docs/metrics.md.

    research_output is not a standard LLMTestCase field so it is passed
    via the constructor, following the same pattern as ClaimSupportMetric.

    Args:
        research_output: The research agent's synthesised output for this question.
        model:           A judge model, see utils/judge.py.
        threshold:       Minimum score to pass. The score is binary, so this is
                         1.0 by default and there is no middle ground.
        scope_note:      The approved research plan's scope note, if the run had
                         a plan. Given to the judge so that a response
                         describing its own scope is not read as unsupported.
        research_mode:   The question's research mode, labelling the scope note.
        search_scope:    LexChat's [SEARCH SCOPE] text, removed from
                         research_output. Given to the judge so that a response
                         repeating one of its caveats is not read as unsupported.
    """

    def __init__(
        self,
        research_output: str,
        model,
        threshold: float = 1.0,
        scope_note: str | None = None,
        research_mode: str | None = None,
        search_scope: str | None = None,
    ) -> None:
        self.research_output = research_output
        self.model = model
        self.threshold = threshold
        self.scope_note = scope_note
        self.research_mode = research_mode
        self.search_scope = search_scope
        self.score = 0.0
        self.reason = ""
        self.success = False

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        actual_output = _without_lexchat_notes(test_case.actual_output or "")
        if _is_verbatim_relay(actual_output, self.research_output):
            self.score = 1.0
            self.reason = (
                "Verbatim relay of research output (identical apart from spacing); "
                "judge not invoked."
            )
            self.success = True
            return self.score

        scope_block = (
            _SCOPE_BLOCK_TEMPLATE.format(
                research_mode=self.research_mode or "unspecified",
                scope_note=self.scope_note.strip(),
            )
            if self.scope_note and self.scope_note.strip()
            else ""
        )
        search_scope_block = (
            _SEARCH_SCOPE_TEMPLATE.format(search_scope=self.search_scope.strip())
            if self.search_scope and self.search_scope.strip()
            else ""
        )
        prompt = _PROMPT_TEMPLATE.format(
            research_output=self.research_output,
            scope_block=scope_block,
            search_scope_block=search_scope_block,
            actual_output=actual_output,
        )
        try:
            result = self.model.generate(prompt, schema=_GroundednessJudgement)
            if isinstance(result, _GroundednessJudgement):
                verdict = result.verdict
                self.reason = result.reason
            else:
                data = json.loads(str(result))
                verdict = str(data["verdict"]).strip().lower()
                self.reason = data["reason"]
            if verdict not in ("pass", "fail"):
                raise ValueError(f"judge returned verdict={verdict!r}")
            self.score = 1.0 if verdict == "pass" else 0.0
        except Exception as exc:
            # Scored 0 and flagged: the dashboard keeps rows whose reason starts
            # with "Judge error:" out of the mean (streamlit_report.py's
            # _NON_SCORED_PREFIXES), since no verdict exists for them.
            self.score = 0.0
            self.reason = f"Judge error: {exc}"

        self.success = self.score >= self.threshold
        return self.score

    def is_successful(self) -> bool:
        return self.success

    @property
    def __name__(self) -> str:  # type: ignore[override]
        return "Response Groundedness"
