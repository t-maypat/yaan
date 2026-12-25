"""The deterministic citation validator (9.0): three rules, then clean-up or abstention."""

from app.agent import validator
from app.agent.contract import SCHEMA, Answer

TEXTS = {
    "msg:1": ["Let's revert PR 26 given the new product direction."],
    "pr:26": ["Optimize GraphQL Queries", "https://github.com/salesforce/ainAIX/pull/26"],
}
SEEN = {"msg:1", "pr:26"}


def answer(markdown, citations, abstain=False):
    return {
        "answer_markdown": markdown,
        "citations": [{"n": n, "artifact_id": a, "quote": q} for n, a, q in citations],
        "abstain": abstain,
    }


def test_a_fully_cited_answer_passes():
    a = answer(
        "PR 26 was reverted for the new product direction [1].\n"
        "- https://github.com/salesforce/ainAIX/pull/26 [2]",
        [(1, "msg:1", "revert PR 26 given the new  PRODUCT direction"), (2, "pr:26", "pull/26")],
    )
    assert validator.check(a, SEEN, TEXTS).ok


def test_each_rule_is_reported():
    a = answer(
        "Reverted [1]. Merged later [2]. Nobody objected. Unknown [3].",
        [(1, "msg:1", "we reverted it"), (2, "msg:9", "merged")],
    )
    report = validator.check(a, SEEN, TEXTS)
    assert report.bad == {1, 2}
    text = " ".join(report.problems)
    assert "not word for word in msg:1" in text  # rule 2
    assert "msg:9, which no tool returned" in text  # rule 1
    assert "[3] has no entry in citations" in text
    assert "no valid citation for: 'Nobody objected.'" in text  # rule 3


def test_headings_and_list_intros_need_no_citation():
    a = answer("## PRs\nThe reverted PRs are:\n- pull/26 [1]", [(1, "pr:26", "pull/26")])
    assert validator.check(a, SEEN, TEXTS).ok


def test_an_intro_with_nothing_cited_under_it_is_a_statement():
    """D153: a line ending in ':' or starting with '#' needed no citation wherever it stood, so
    a claim could be made with no quote by writing it as a heading."""
    alone = answer(
        "PR 26 was reverted [1].\n\n## PR 26 also broke the login\nIn short:",
        [(1, "msg:1", "revert PR 26")],
    )
    report = validator.check(alone, SEEN, TEXTS)
    assert report.uncited == ["## PR 26 also broke the login", "In short:"]
    cleaned, dropped = validator.clean(alone, report)
    assert cleaned["answer_markdown"] == "PR 26 was reverted [1]." and len(dropped) == 2
    failed = answer("The reverted PRs are:\n- pull/99 [1]", [(1, "msg:9", "pull/99")])
    report = validator.check(failed, SEEN, TEXTS)  # what stood under it didn't hold
    assert validator.clean(failed, report)[0]["abstain"]


def test_a_teams_headings_are_held_to_what_stands_under_them():
    """D153, org mode: a claim written as a heading over an unrelated cited line."""
    cite = [(1, "msg:1", "revert PR 26")]

    def problems(heading: str, strict: bool = True) -> list[str]:
        a = answer(f"{heading}\n- PR 26 was reverted [1]", cite)
        return validator.check(a, SEEN, TEXTS, strict=strict).uncited

    for false in (
        "## Dana Cole leaked the signing key in March",
        "The outage was caused by Bob and cost the company 9 million dollars:",
        "PR 26 and PR 31 were reverted:",
        "7 pull requests were reverted:",
    ):
        assert problems(false) == [false]
        assert problems(false, strict=False) == []  # the demo: something cited stands under it
    for fine in ("## Reverted pull requests", "Their employee IDs are:", "PR 26 came back out:",
                 "1 pull request was reverted:"):  # fmt: skip
        assert problems(fine) == []
    a = answer("## Dana Cole leaked the signing key\n- PR 26 was reverted [1]", cite)
    cleaned, _ = validator.clean(a, validator.check(a, SEEN, TEXTS, strict=True))
    assert cleaned["answer_markdown"] == "- PR 26 was reverted [1]"  # the cited line stays


def test_a_marker_after_the_full_stop_still_counts():
    a = answer("PR 26 was reverted. [1]", [(1, "msg:1", "revert PR 26")])
    assert validator.check(a, SEEN, TEXTS).ok


def test_clean_drops_what_fails_and_keeps_the_rest():
    a = answer(
        "PR 26 was reverted [1]. It shipped in May [2].\n- pull/26 [3]\n- pull/99 [2]",
        [(1, "msg:1", "revert PR 26"), (2, "msg:1", "shipped in May"), (3, "pr:26", "pull/26")],
    )
    report = validator.check(a, SEEN, TEXTS)
    cleaned, dropped = validator.clean(a, report)
    assert cleaned["answer_markdown"] == "PR 26 was reverted [1].\n- pull/26 [3]"
    assert [c["n"] for c in cleaned["citations"]] == [1, 3] and not cleaned["abstain"]
    assert dropped == ["It shipped in May [2].", "- pull/99 [2]"]


def test_nothing_valid_left_means_abstain():
    a = answer("It shipped in May [1].", [(1, "msg:1", "shipped in May")])
    cleaned, _ = validator.clean(a, validator.check(a, SEEN, TEXTS))
    assert cleaned["abstain"] and cleaned["citations"] == []


def test_an_abstention_is_not_checked():
    a = answer("Not found.", [], abstain=True)
    assert validator.check(a, set(), {}).ok


def test_the_schema_matches_the_model():
    assert set(SCHEMA["properties"]) == set(Answer.model_fields)
    assert SCHEMA["additionalProperties"] is False


def test_a_list_item_is_backed_by_its_cited_sub_items():
    a = answer(
        "Reverted PRs:\n"
        "- https://github.com/salesforce/ainAIX/pull/26\n"
        "  - Reverted for the new product direction [1].\n"
        "- https://github.com/salesforce/ainAIX/pull/99\n"
        "  - No source for this one.",
        [(1, "msg:1", "revert PR 26 given the new product direction")],
    )
    report = validator.check(a, SEEN, TEXTS)
    assert report.uncited == [
        "- https://github.com/salesforce/ainAIX/pull/99",
        "- No source for this one.",
    ]
    cleaned, _ = validator.clean(a, report)
    assert cleaned["answer_markdown"] == (
        "Reverted PRs:\n- https://github.com/salesforce/ainAIX/pull/26\n"
        "  - Reverted for the new product direction [1]."
    )


def test_autocite_cites_lines_that_name_a_returned_artifacts_url():
    from app.agent.validator import autocite, check

    url = "https://github.com/salesforce/W/pull/12"
    answer = {
        "answer_markdown": f"Reverted PRs:\n- PR #12: {url}.\n- PR #99: https://example.com/x\n"
        "  Its revert says it broke the API [1].",
        "citations": [{"n": 1, "artifact_id": "msg:a", "quote": "broke the API"}],
        "abstain": False,
    }
    out, added = autocite(answer, {url: "pr:w12"})
    assert added == [2]
    assert out["answer_markdown"].splitlines()[1] == f"- PR #12: {url} [2]."
    assert out["citations"][-1] == {"n": 2, "artifact_id": "pr:w12", "quote": url}
    assert "example.com/x" in out["answer_markdown"].splitlines()[2]  # unknown url: untouched
    report = check(out, {"msg:a", "pr:w12"}, {"msg:a": ["It broke the API."], "pr:w12": [url]})
    assert not any("PR #12" in p for p in report.problems)
    assert autocite({**answer, "abstain": True}, {url: "pr:w12"})[1] == []


def test_autocite_works_per_sentence_when_another_sentence_on_the_line_is_cited():
    from app.agent.validator import autocite

    url = "https://github.com/salesforce/W/pull/12"
    answer = {
        "answer_markdown": f"  - PR #12: {url}. Its revert says it broke the API [1].",
        "citations": [{"n": 1, "artifact_id": "msg:a", "quote": "broke the API"}],
        "abstain": False,
    }
    out, added = autocite(answer, {url: "pr:w12"})
    assert added == [2]
    assert out["answer_markdown"] == f"  - PR #12: {url} [2]. Its revert says it broke the API [1]."


def test_reattribute_moves_a_quote_to_the_one_related_artifact_that_holds_it():
    """D070: a revert PR's words cited on the PR it reverted."""
    texts = {
        "pr:3": ["Add AES-256 encryption at rest"],
        "pr:5": ["Revert PR# 3. This revert is necessary due to a change in product direction."],
        "pr:14": ["Revert PR# 12. This revert is necessary due to a change in product direction."],
    }
    related = {"pr:3": {"pr:5"}, "pr:5": {"pr:3"}, "pr:12": {"pr:14"}, "pr:14": {"pr:12"}}
    a = answer(
        "- PR #3 was reverted for the product direction [1].",
        [(1, "pr:3", "This revert is necessary due to a change in product direction.")],
    )
    out, moved = validator.reattribute(a, related, texts)
    assert moved == [1] and out["citations"][0]["artifact_id"] == "pr:5"
    assert validator.check(out, {"pr:3", "pr:5", "pr:14"}, texts).ok
    # two related artifacts hold the quote: no guess, the citation keeps failing
    both = {"pr:3": {"pr:5", "pr:14"}}
    assert validator.reattribute(a, both, texts) == (a, [])
    # a quote already in its artifact, an unrelated holder, an abstention: untouched
    ok = answer("PR #3 adds encryption [1].", [(1, "pr:3", "AES-256 encryption")])
    assert validator.reattribute(ok, related, texts) == (ok, [])
    assert validator.reattribute(a, {}, texts) == (a, [])
    assert validator.reattribute({**a, "abstain": True}, related, texts)[1] == []


# --- grounding, not just provenance (D099) ---------------------------------------------------
BOB = "eid_e0273792"
GTEXTS = {
    "msg:1": ["The deploy to staging went fine on Tuesday."],
    "msg:2": ["I've determined that this behavior is expected and does not require a fix."],
    "mtg:p1": ["ainAIX_planning_1", "Bob: we should add metrics."],
    "pr:7": ["Add GraphQL schema", "https://github.com/x/y/pull/7"],
    "pr:8": ["Revert PR# 7", "https://github.com/x/y/pull/8"],
}
GSEEN = set(GTEXTS)
GFACTS = {
    "msg:2": {"eid_83b716d4", "Hannah Johnson"},
    "mtg:p1": {BOB, "Bob Davis"},
    "pr:7": {"7", "eid_aaaaaaaa"},
    "pr:8": {"8"},
}
GRELATED = {"pr:7": {"pr:8"}, "pr:8": {"pr:7"}}


def gcheck(markdown, citations):
    return validator.check(answer(markdown, citations), GSEEN, GTEXTS, GFACTS, GRELATED)


def test_a_verbatim_but_empty_quote_is_too_short():
    report = gcheck("Alice approved firing Bob [1].", [(1, "msg:1", "a")])
    assert report.bad == {1} and "too short" in report.problems[0]


def test_a_quote_about_something_else_does_not_back_the_sentence():
    report = gcheck(
        "Alice approved firing Bob [1].", [(1, "msg:1", "The deploy to staging went fine")]
    )
    assert report.unsupported == {"Alice approved firing Bob [1]."}
    cleaned, dropped = validator.clean(
        answer("Alice approved firing Bob [1].", [(1, "msg:1", "The deploy to staging went fine")]),
        report,
    )
    assert cleaned["abstain"] and dropped == ["Alice approved firing Bob [1]."]


def test_a_paraphrase_said_by_the_cited_author_passes():
    # "dismissed" shares no word with the quote, but the sentence names the message's author
    report = gcheck(
        "eid_83b716d4 (Hannah Johnson) dismissed the LIME bug [1].",
        [(1, "msg:2", "does not require a fix")],
    )
    assert report.ok, report.problems


def test_an_id_held_by_the_cited_record_may_stand_with_a_short_quote():
    ok = gcheck(
        f"Bob Davis ({BOB}) spoke in the planning meeting [1].",
        [(1, "mtg:p1", "ainAIX_planning_1")],
    )
    assert ok.ok, ok.problems
    bare = gcheck(
        "Bob Davis spoke in the planning meeting [1].", [(1, "mtg:p1", "ainAIX_planning_1")]
    )
    assert bare.bad == {1}  # a name isn't an identifier: quote what he said


def test_every_identifier_must_be_in_a_cited_or_related_record():
    related = gcheck("PR #7 was reverted by PR #8 [1].", [(1, "pr:7", "Add GraphQL schema")])
    assert related.ok, related.problems  # #8 reverted #7: one tool row
    stray = gcheck("PR #7 was written by eid_bbbbbbbb [1].", [(1, "pr:7", "Add GraphQL schema")])
    assert any("eid_bbbbbbbb is in none of" in p for p in stray.problems)


def test_autocite_only_cites_a_line_that_says_no_more_than_the_link():
    urls = {"https://github.com/x/y/pull/7": "pr:7"}
    plain = answer("- PR #7, Add GraphQL schema: https://github.com/x/y/pull/7", [])
    _, added = validator.autocite(plain, urls, GTEXTS)
    assert added == [1]
    claim = answer("Revenue fell 40% after https://github.com/x/y/pull/7 shipped.", [])
    _, added = validator.autocite(claim, urls, GTEXTS)
    assert added == []


def test_a_bare_list_number_states_nothing():
    assert not validator.needs_citation("1.")


def test_reports_listed_in_an_issue_row_share_its_companies():
    from app.agent import loop

    out = {
        "issues": [
            {
                "id": "iss:W:1",
                "customers": [{"id": "CUST-0067", "company": "NextGenTech"}],
                "history": [{"artifact_id": "msg:5", "quote": "fixed", "by": "eid_cccccccc"}],
            }
        ]
    }
    facts: dict = {}
    loop.collect(out, set(), {}, facts=facts)
    loop.row_facts(out, facts)
    assert {"CUST-0067", "NextGenTech", "iss:W:1"} <= facts["msg:5"]
    assert "eid_cccccccc" in facts["msg:5"]  # its own record, from collect


def test_a_number_must_come_from_a_quote_or_a_cited_record():
    """Rule 7 (D119): counts, days and years a sentence states come from what it cites."""
    quoted = gcheck("The deploy to staging went fine on Tuesday, 3 times [1].",
                    [(1, "msg:1", "The deploy to staging went fine on Tuesday")])
    assert any("the number 3 is in none" in p for p in quoted.problems)
    texts = {**GTEXTS, "msg:3": ["Shipped 12 fixes."]}
    facts = {**GFACTS, "msg:3": {"2027-02-24T10:00:00Z", "41"}}

    def check(markdown, citations):
        return validator.check(answer(markdown, citations), set(texts), texts, facts, GRELATED)

    assert check("On 24 February 2027 the team shipped 12 fixes [1].",
                 [(1, "msg:3", "Shipped 12 fixes.")]).ok  # the record's date backs the day
    assert check("The team shipped 12 fixes across 41 reviews [1].",
                 [(1, "msg:3", "Shipped 12 fixes.")]).ok  # a count the tool row holds
    made_up = check("The team shipped 12 fixes in 9 days [1].", [(1, "msg:3", "Shipped 12 fixes.")])
    assert any("the number 9 is in none" in p for p in made_up.problems)
    # identifiers aren't numbers here: PR #7's 7 is checked as an id (rule 6)
    assert gcheck("PR #7 adds the GraphQL schema [1].", [(1, "pr:7", "Add GraphQL schema")]).ok


def test_a_not_sentence_is_not_cut_for_lacking_a_not_quote():
    """D119: a negation check was measured on the dev run and rejected (all 25 sentences it cut
    were right). "Approved but not merged" stands on a quote that says approved."""
    report = gcheck("Hannah Johnson said it does not require a fix [1].",
                    [(1, "msg:2", "this behavior is expected")])
    assert report.ok, report.problems
