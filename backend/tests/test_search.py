"""FTS indexing rules and the short-id fast path."""


def test_fts_entity_word_not_indexed(fresh_db):
    from app.services import search, work

    work.create_task("Optimize queries")
    assert search.search("task") == []  # entity name is not searchable
    assert search.search("optimize") != []


def test_short_id_jumps_to_the_row(fresh_db):
    from app.services import search, work

    tid = work.create_task("Optimize queries")["id"]
    for q in (f"#{tid}", f"task {tid}", f"Task #{tid}", f"task#{tid}"):
        hits = search.search(q)
        assert (hits[0]["entity"], hits[0]["entity_id"]) == ("task", tid), q


def test_short_id_names_the_entity_kind(fresh_db):
    from app.services import collab, search, work

    qid = collab.ask_question("what latency matters?", asked_by="mira")["id"]
    hits = search.search(f"question {qid}")
    assert (hits[0]["entity"], hits[0]["entity_id"]) == ("question", qid)
    # bare #N means task. Assert it against a REAL collision - a task and a
    # question that share an id - or the negative iterates an empty list and
    # proves nothing
    tid = work.create_task("Fix login")["id"]
    assert tid == qid
    bare = search.search(f"#{qid}")
    assert (bare[0]["entity"], bare[0]["entity_id"]) == ("task", tid)


def test_the_short_id_hit_ranks_first_and_counts_against_the_limit(fresh_db):
    from app.services import search, work

    target = work.create_task("dashboard rebuild final")["id"]
    # decoys whose TEXT contains the same phrase, so FTS returns real
    # competition for the direct hit to be ranked above and counted with
    for n in range(6):
        work.create_task(f"follow-up {n} for task {target}")
    hits = search.search(f"task {target}", limit=3)
    assert len(hits) == 3
    assert (hits[0]["entity"], hits[0]["entity_id"]) == ("task", target)


def test_reindexing_a_record_replaces_its_row(fresh_db):
    from app.services import search, work

    tid = work.create_task("dashboard rebuild")["id"]
    work.update_task(tid, description="dashboard rebuild continues", actor="mira")
    hits = [h for h in search.search("dashboard") if h["entity_id"] == tid]
    assert len(hits) == 1


def test_short_id_unknown_kind_or_missing_id_falls_through(fresh_db):
    from app.services import search, work

    tid = work.create_task("Optimize queries")["id"]
    assert search.search(f"task {tid + 900}") == []
    assert search.search(f"banana {tid}") == []
    # separator required: a literal token like "task42" is not a ref
    assert search.search(f"task{tid}") == []
    # oversized id is an FTS miss, never an integer error
    assert search.search("#" + "9" * 25) == []


def test_short_id_dedupes_against_fts(fresh_db):
    from app.services import search, work

    tid = work.create_task("Optimize queries")["id"]
    work.update_task(tid, description=f"task {tid} tracks the slow dashboard")
    hits = search.search(f"task {tid}")
    assert [(h["entity"], h["entity_id"]) for h in hits].count(("task", tid)) == 1


def test_deindex_removes_the_row_from_search_results(fresh_db):
    from app.services import collab, search

    n = collab.save_note(topic="ghost", content="ectoplasm findings", author="a")
    assert search.search("ectoplasm")
    collab.delete_note(n["id"], actor="a")
    # the docstring's promise: search must never cite a record that no
    # longer exists - the FTS row goes with the record, not only the vector
    assert search.search("ectoplasm") == []


def test_ask_falls_back_to_word_overlap_when_the_phrase_misses(fresh_db):
    from app.services import blockers, search

    blockers.raise_blocker("Vendor contract unsigned", detail="blocks the integration")
    # the phrase matches nothing, so the natural question would come back
    # empty without the fallback - this IS what the `?` prefix buys
    assert search.search("why is the vendor contract blocked") == []
    answer = search.ask("why is the vendor contract blocked")
    assert [c["ref"] for c in answer["citations"]] == ["blocker #1"]
    assert "word overlap" in answer["note"]


def test_ask_does_not_widen_a_question_on_its_function_words(fresh_db):
    from app.services import search, work

    # `every` is all these share with the question. PostgreSQL's own stop list
    # keeps it (and `also` and `must`), so only _STOPWORDS drops it. With `the`
    # this test passes without the list.
    for title in ("Interview every requester", "Build every path", "Rebuild every wiki"):
        work.create_task(title)
    answer = search.ask("why is every pager quiet")
    assert answer["citations"] == []
    assert answer["note"] == "nothing indexed matches - try different words"


def test_ask_keeps_a_status_word_the_team_actually_searches_for(fresh_db):
    from app.services import search, work

    # `done` reads like a function word and is not: it is a task status.
    # Stopwording it would make one of the commonest questions unanswerable.
    work.create_task("Ship the done-list export")
    answer = search.ask("what is done here")
    assert [c["ref"] for c in answer["citations"]] == ["task #1"]


def test_ask_tries_the_one_meaningful_word_left_in_a_question(fresh_db):
    from app.services import collab, search

    collab.save_note(topic="skein", content="many strands, one formation", author="a")
    # "what is skein" strips to a single word. The old guard needed two and
    # skipped the fallback entirely, so a three-word question answered nothing.
    answer = search.ask("what is skein")
    assert [c["ref"] for c in answer["citations"]] == ["note #1"]


def test_ask_reads_tsquery_operators_as_text(fresh_db):
    """Each word of a question is bound as text. In a tsquery built by hand,
    one of these is a syntax error, and the reader gets a 500."""
    from app.services import search, work

    work.create_task("Quiet the pager")
    answer = search.ask("is !pager:* (still | loud & on")
    assert [c["ref"] for c in answer["citations"]] == ["task #1"]


def test_an_edited_promise_is_found_by_its_new_words(fresh_db):
    from app.services import promises, search

    p = promises.add_promise("send the vendor draft", to_whom="mira")
    promises.edit_promise(p["id"], promise="signed vendor contract")
    assert [(h["entity"], h["entity_id"]) for h in search.search("signed vendor contract")] == [
        ("promise", p["id"])
    ]


def test_an_edited_request_keeps_every_indexed_field(fresh_db):
    """The project class is in the index from the start, so an edit of the
    wording must not remove it."""
    from app.services import intake
    from app.services.search import search

    rid = intake.submit_request("New portal", project_class="diligence", actor="tester")["id"]
    assert [h["entity_id"] for h in search("diligence") if h["entity"] == "intake"] == [rid]
    intake.edit_request(rid, title="New supplier portal", actor="tester")
    assert [h["entity_id"] for h in search("diligence") if h["entity"] == "intake"] == [rid]


def test_an_edited_engagement_keeps_every_indexed_field(fresh_db):
    """Only a rename re-indexed, and its body dropped project_class, so a
    summary edit stayed invisible and a rename lost the class words."""
    from app.services import engagements, search

    e = engagements.create_engagement("Atlas", project_class="migration", summary="old words")
    engagements.update_engagement(e["id"], summary="warehouse cutover")
    assert search.search("warehouse cutover")
    engagements.update_engagement(e["id"], name="Atlas Two")
    assert search.search("migration")


def test_semantic_matches_fill_every_free_slot(fresh_db, monkeypatch):
    """The semantic pass asked for only as many rows as there were free
    slots, then skipped the ones FTS had already found, so hybrid search
    returned fewer rows than it could."""
    from app.services import search, work

    a = work.create_task("alpha plan")["id"]
    b = work.create_task("bravo")["id"]
    c = work.create_task("charlie")["id"]
    ranked = [{"entity": "task", "entity_id": i, "score": 0.9} for i in (a, b, c)]
    monkeypatch.setattr(search, "semantic_search", lambda q, limit=10, entity="": ranked[:limit])
    assert [h["entity_id"] for h in search.search("alpha", limit=3)] == [a, b, c]


def test_a_document_is_found_by_its_current_text_only(fresh_db):
    """Documents were not indexed at all. The index upserts on (entity,
    entity_id), so an old revision's words stop matching once it is replaced."""
    from app.services import documents, scope, search

    doc = documents.create_document("Runbook", "alpha cedar", actor="scribe")["id"]
    documents.edit_document(doc, "cedar", "juniper", actor="scribe")
    viewer = scope.Viewer("mira", True)
    found = [(h["entity"], h["entity_id"]) for h in search.search("juniper", viewer=viewer)]
    assert ("document", doc) in found
    assert ("document", doc) not in [
        (h["entity"], h["entity_id"]) for h in search.search("cedar", viewer=viewer)
    ]


def test_a_private_document_is_never_indexed(client, fresh_db):
    """Also fails if _ENTITY_TABLE loses `document`: the tier lookup then
    finds no table and indexes the private body."""
    from conftest import _strong

    from app import db

    mira = _strong(client, "mira")
    doc = client.post(
        "/api/documents",
        json={"title": "Draft", "content": "hush-private-words", "visibility": "private"},
        headers=mira,
    ).json()["id"]
    client.put(
        f"/api/documents/{doc}",
        json={"content": "hush-private-words again", "base_revision": 1},
        headers=mira,
    )
    assert not db.query(
        "SELECT 1 FROM search_index WHERE entity = 'document' AND entity_id = ?", (doc,)
    )


def test_kind_limits_the_hits_to_one_entity(client, fresh_db):
    """The service filtered by entity for recall; the route exposed no way to."""
    from app.services import collab, work

    work.create_task("renew the vendor contract")
    collab.save_note("vendor", "the vendor contract renews in March", actor="ava")
    hits = client.get("/api/search", params={"q": "vendor contract"}).json()
    assert {h["entity"] for h in hits} == {"task", "note"}
    notes = client.get("/api/search", params={"q": "vendor contract", "kind": "note"}).json()
    assert [h["entity"] for h in notes] == ["note"]
    refused = client.get("/api/search", params={"q": "vendor contract", "kind": "widget"})
    assert refused.status_code == 400 and "widget" not in refused.json()["detail"]
    assert "note" in refused.json()["detail"]
    # comments are never indexed, so the kind is not offered
    assert client.get("/api/search", params={"q": "x", "kind": "comment"}).status_code == 400
    # the short-id jump survives a kind that matches it, and not one that does not
    tid = work.create_task("short id target")["id"]
    assert (
        client.get("/api/search", params={"q": f"task {tid}", "kind": "task"}).json()[0][
            "entity_id"
        ]
        == tid
    )
    assert client.get("/api/search", params={"q": f"task {tid}", "kind": "note"}).json() == []


def test_the_any_word_fallback_is_bounded(fresh_db):
    """One tsquery per word, OR-ed: a 20k-character chat message cost a
    second of search before every turn."""
    from app.services import search

    assert (
        len(search.fallback_terms(" ".join(f"word{i}" for i in range(500))))
        == search.FALLBACK_WORDS
    )
