"""Tests for the active graph workspace layer (Pass 3)."""
import pytest

from fyp2mp3 import db as DB
from fyp2mp3 import graph, registry as R
from fyp2mp3.finder import Track

from steps import case


@pytest.fixture()
def conn():
    c = DB.connect(":memory:")
    DB.initialize(c)
    c.commit()
    yield c
    c.close()


@pytest.fixture()
def sid(conn):
    s = graph.ensure_session(conn, "default")
    return s["id"]


def _seed(conn, sid, vid, title="Seed", artist=""):
    R.upsert_track(conn, vid, title=title, artist=artist, source="seed")
    return graph.add_seed(conn, sid, vid)


def _trk(vid, title=""):
    return Track(id=vid, url=f"https://www.youtube.com/watch?v={vid}",
                 title=title, artist="Artist")


@case("graph.session.ensure",
      "ensure_session creates once and returns the same row",
      "graph", "positive")
def test_ensure_session(conn):
    a = graph.ensure_session(conn, "s1")
    b = graph.ensure_session(conn, "s1")
    assert a["id"] == b["id"]
    names = {s["name"] for s in graph.list_sessions(conn)}
    assert "s1" in names


@case("graph.session.active-resolve",
      "resolve_session uses the active session; explicit name wins",
      "graph", "positive")
def test_resolve_session_active(conn):
    graph.ensure_session(conn, "default")
    graph.ensure_session(conn, "tab2")
    graph.set_active(conn, "tab2")
    # no name given -> the active session
    assert graph.resolve_session(conn)["name"] == "tab2"
    # explicit name wins regardless of active
    assert graph.resolve_session(conn, "default")["name"] == "default"
    # only one session is marked active
    assert len([s for s in graph.list_sessions(conn) if s["active"]]) == 1


@case("graph.session.mint",
      "mint_session creates unique auto-named graph_N sessions",
      "graph", "positive")
def test_mint_session(conn):
    a = graph.mint_session(conn)
    b = graph.mint_session(conn)
    assert a["name"] == "graph_1"
    assert b["name"] == "graph_2"
    names = {s["name"] for s in graph.list_sessions(conn)}
    assert {"graph_1", "graph_2"} <= names


@case("graph.session.content-and-delete",
      "session_has_content + delete_session remove the graph, keep the registry",
      "graph", "positive")
def test_session_content_and_delete(conn):
    s = graph.mint_session(conn)
    sid = s["id"]
    assert graph.session_has_content(conn, sid) is False
    R.upsert_track(conn, "AAAAAAAAAAA", state="downloaded")
    graph.add_seed(conn, sid, "AAAAAAAAAAA")
    graph.discard_track(conn, sid, "BBBBBBBBBBB")
    assert graph.session_has_content(conn, sid) is True

    assert graph.delete_session(conn, s["name"]) is True
    assert graph.get_session(conn, s["name"]) is None
    # workspace gone (cascade), registry untouched
    assert conn.execute("SELECT COUNT(*) FROM graph_nodes WHERE session_id=?",
                        (sid,)).fetchone()[0] == 0
    assert R.track_exists(conn, "AAAAAAAAAAA") is True


@case("graph.nodes.seed",
      "a seed becomes a root node; seeds are unique per session",
      "graph", "positive")
def test_add_seed_and_node(conn, sid):
    R.upsert_track(conn, "AAAAAAAAAAA", title="T")
    a = graph.add_seed(conn, sid, "AAAAAAAAAAA")
    b = graph.add_node(conn, sid, "AAAAAAAAAAA")  # same track -> same node
    assert a == b
    assert [r["track_id"] for r in graph.roots(conn, sid)] == ["AAAAAAAAAAA"]


@case("graph.edges.multi-parent",
      "a node can have several incoming edges (true DAG)",
      "graph", "positive")
def test_multi_parent(conn, sid):
    root1 = _seed(conn, sid, "RRRRRRRRRRR", "R1")
    root2 = _seed(conn, sid, "SSSSSSSSSSS", "R2")
    for t in ("AAAAAAAAAAA", "BBBBBBBBBBB"):
        R.upsert_track(conn, t)
    child = graph.add_node(conn, sid, "AAAAAAAAAAA")
    assert graph.add_edge(conn, sid, root1, child) == "added"
    assert graph.add_edge(conn, sid, root2, child) == "added"
    # only the second root has no parents now; first root -> child still there
    assert [r["track_id"] for r in graph.roots(conn, sid)] == [
        "RRRRRRRRRRR", "SSSSSSSSSSS",
    ]


@case("graph.edges.duplicate",
      "the same parent->child edge is only added once",
      "graph", "positive")
def test_duplicate_edge(conn, sid):
    parent = _seed(conn, sid, "PPPPPPPPPPP")
    R.upsert_track(conn, "AAAAAAAAAAA")
    child = graph.add_node(conn, sid, "AAAAAAAAAAA")
    assert graph.add_edge(conn, sid, parent, child) == "added"
    assert graph.add_edge(conn, sid, parent, child) == "exists"


@case("graph.edges.cycle",
      "attaching an ancestor as a child is refused (cycle guard)",
      "graph", "positive")
def test_cycle_prevention(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")  # R
    R.upsert_track(conn, "AAAAAAAAAAA")
    child = graph.add_node(conn, sid, "AAAAAAAAAAA")  # C
    assert graph.add_edge(conn, sid, parent, child) == "added"  # R->C
    assert graph.add_edge(conn, sid, child, parent) == "cycle"  # C->R would loop
    assert graph.would_create_cycle(conn, sid, child, parent) is True
    assert graph.would_create_cycle(conn, sid, parent, child) is False


@case("graph.edges.self-loop",
      "a self-loop edge raises ValueError",
      "graph", "negative")
def test_self_loop_rejected(conn, sid):
    n = _seed(conn, sid, "AAAAAAAAAAA")
    with pytest.raises(ValueError):
        graph.add_edge(conn, sid, n, n)


@case("graph.discard.node",
      "discarding a node removes it and blocks re-add this session",
      "graph", "positive")
def test_discard_node(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    R.upsert_track(conn, "AAAAAAAAAAA")
    child = graph.add_node(conn, sid, "AAAAAAAAAAA")
    graph.add_edge(conn, sid, parent, child)
    removed = graph.discard_node(conn, sid, child)
    assert removed == "AAAAAAAAAAA"
    assert graph.find_node_by_track(conn, sid, "AAAAAAAAAAA") is None
    assert graph.is_discarded(conn, sid, "AAAAAAAAAAA") is True
    # re-adding is still possible at the DB level but blocked by discard check
    # in attach_candidates; the registry record is untouched:
    assert R.track_exists(conn, "AAAAAAAAAAA") is True


@case("graph.discard.relink-middle",
      "discarding a middle node re-parents its direct children onto its parent",
      "graph", "positive")
def test_discard_middle_relinks(conn, sid):
    root = _seed(conn, sid, "RRRRRRRRRRR")
    R.upsert_track(conn, "MMMMMMMMMMM")
    mid = graph.add_node(conn, sid, "MMMMMMMMMMM")
    R.upsert_track(conn, "CCCCCCCCCCC")
    child = graph.add_node(conn, sid, "CCCCCCCCCCC")
    graph.add_edge(conn, sid, root, mid)
    graph.add_edge(conn, sid, mid, child)
    assert graph.discard_node(conn, sid, mid) == "MMMMMMMMMMM"
    assert graph.find_node_by_track(conn, sid, "MMMMMMMMMMM") is None
    # the branch survives: root -> child directly
    assert graph.parents_of(conn, sid, child) == [root]
    assert {n["id"] for n in graph.children_of(conn, sid, root)} == {child}


@case("graph.discard.relink-root",
      "discarding a root drops its outgoing edges; children become roots",
      "graph", "positive")
def test_discard_root_relinks(conn, sid):
    root = _seed(conn, sid, "RRRRRRRRRRR")
    R.upsert_track(conn, "AAAAAAAAAAA")
    child = graph.add_node(conn, sid, "AAAAAAAAAAA")
    R.upsert_track(conn, "GGGGGGGGGGG")
    grand = graph.add_node(conn, sid, "GGGGGGGGGGG")
    graph.add_edge(conn, sid, root, child)
    graph.add_edge(conn, sid, child, grand)
    assert graph.discard_node(conn, sid, root) == "RRRRRRRRRRR"
    assert graph.find_node_by_track(conn, sid, "RRRRRRRRRRR") is None
    # the direct child is a top-level root now and keeps its own children
    assert {r["track_id"] for r in graph.roots(conn, sid)} == {"AAAAAAAAAAA"}
    assert graph.parents_of(conn, sid, child) == []
    assert {n["id"] for n in graph.children_of(conn, sid, child)} == {grand}


@case("graph.discard.relink-multi-parent",
      "a multi-parent middle node reconnects children without cycles",
      "graph", "positive")
def test_discard_multi_parent_relinks(conn, sid):
    p1 = _seed(conn, sid, "PPPPPPPPPPP")
    p2 = _seed(conn, sid, "QQQQQQQQQQQ")
    R.upsert_track(conn, "MMMMMMMMMMM")
    mid = graph.add_node(conn, sid, "MMMMMMMMMMM")
    R.upsert_track(conn, "CCCCCCCCCCC")
    child = graph.add_node(conn, sid, "CCCCCCCCCCC")
    graph.add_edge(conn, sid, p1, mid)
    graph.add_edge(conn, sid, p2, mid)
    graph.add_edge(conn, sid, mid, child)
    graph.discard_node(conn, sid, mid)
    assert sorted(graph.parents_of(conn, sid, child)) == sorted([p1, p2])
    # no cycle was introduced anywhere
    for r in graph.roots(conn, sid):
        assert mid not in graph.descendants(conn, sid, r["id"])


@case("graph.clear.workspace-only",
      "clearing the workspace wipes nodes/edges/discards, never the registry",
      "graph", "positive")
def test_clear_session_protects_registry(conn, sid):
    R.upsert_track(conn, "AAAAAAAAAAA", state="downloaded")
    _seed(conn, sid, "AAAAAAAAAAA")
    graph.discard_track(conn, sid, "BBBBBBBBBBB")
    graph.clear_session(conn, sid)
    assert graph.session_stats(conn, sid)["nodes"] == 0
    assert graph.session_stats(conn, sid)["discards"] == 0
    assert R.track_exists(conn, "AAAAAAAAAAA") is True
    assert R.get_track(conn, "AAAAAAAAAAA")["state"] == "downloaded"


@case("graph.subtree",
      "subtree and descendants queries traverse the DAG",
      "graph", "positive")
def test_subtree_queries(conn, sid):
    root = _seed(conn, sid, "RRRRRRRRRRR")
    for vid in ("AAAAAAAAAAA", "BBBBBBBBBBB"):
        R.upsert_track(conn, vid)
        cid = graph.add_node(conn, sid, vid)
        graph.add_edge(conn, sid, root, cid)
    R.upsert_track(conn, "CCCCCCCCCCC")
    grandchild = graph.add_node(conn, sid, "CCCCCCCCCCC")
    graph.add_edge(conn, sid, graph.find_node_by_track(conn, sid, "AAAAAAAAAAA")["id"], grandchild)
    desc = graph.descendants(conn, sid, root)
    assert set(desc) == {
        graph.find_node_by_track(conn, sid, v)["id"]
        for v in ("AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC")
    }
    sub = graph.subtree(conn, sid, root)
    assert len(sub["children"]) == 2
    a_children = sub["children"][0]["children"] if "AAAAAAAAAAA" in \
        sub["children"][0]["node"]["track_id"] else sub["children"][1]["children"]
    assert a_children and a_children[0]["node"]["track_id"] == "CCCCCCCCCCC"


@case("graph.attach.blacklist-swap",
      "a blacklisted candidate's slot is replaced by the next candidate",
      "graph", "positive")
def test_attach_second_tier_swap(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    R.set_state(conn, "BBBXXXXXXXX", "blacklisted")  # blacklist id "BBBXXXXXXXX"
    pool = [_trk("BBBXXXXXXXX", "BLACK"), _trk("OK1XXXXXXXX", "OK1"),
            _trk("OK2XXXXXXXX", "OK2")]
    res = graph.attach_candidates(conn, sid, parent, pool, count=2)
    s = res["summary"]
    assert s["blacklisted_swapped"] == 1
    assert s["attached"] == 2
    assert [t["id"] for t in res["attached"]] == ["OK1XXXXXXXX", "OK2XXXXXXXX"]
    # slot that would've been the blacklisted one got the second-tier candidate
    assert [c["track_id"] for c in graph.children_of(conn, sid, parent)] == [
        "OK1XXXXXXXX", "OK2XXXXXXXX"]


@case("graph.attach.discard-skip",
      "session-discarded candidates are skipped, not attached",
      "graph", "positive")
def test_attach_skips_discarded(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    graph.discard_track(conn, sid, "DDDXXXXXXXX")
    pool = [_trk("DDDXXXXXXXX"), _trk("OK3XXXXXXXX")]
    res = graph.attach_candidates(conn, sid, parent, pool, count=5)
    assert res["summary"]["discarded_skipped"] == 1
    assert [t["id"] for t in res["attached"]] == ["OK3XXXXXXXX"]


@case("graph.attach.duration-filter",
      "an over-long candidate is session-discarded and replaced by the next "
      "track from the parent's own queue",
      "graph", "positive")
def test_attach_duration_filter(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    # a >8:00 hour-long mix appears FIRST in the parent's recommendations.
    pool = [_trk("LONGXXXXXXX", "LONG MIX"),        # 10 minutes
            _trk("ABC1XXXXXXXX", "short one"),       # 3:30
            _trk("ABC2XXXXXXXX", "short two")]       # 4:00
    pool[0].duration = 600
    pool[1].duration = 210
    pool[2].duration = 240
    res = graph.attach_candidates(conn, sid, parent, pool, count=2,
                                  max_duration=480)
    s = res["summary"]
    assert s["duration_filtered"] == 1
    assert s["attached"] == 2
    # the discarded mix is never rendered as a node and block re-add this session
    assert graph.is_discarded(conn, sid, "LONGXXXXXXX") is True
    assert graph.find_node_by_track(conn, sid, "LONGXXXXXXX") is None
    # it is replaced by the next <=8:00 candidates from the PARENT queue
    assert [t["id"] for t in res["attached"]] == ["ABC1XXXXXXXX", "ABC2XXXXXXXX"]
    assert [c["track_id"] for c in graph.children_of(conn, sid, parent)] == [
        "ABC1XXXXXXXX", "ABC2XXXXXXXX"]


@case("graph.attach.duration-filter-disabled",
      "no max duration configured -> long candidates are attached normally",
      "graph", "positive")
def test_attach_duration_filter_off(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    mix = _trk("LONGXXXXXXX", "LONG MIX")
    mix.duration = 6000  # 100 minutes, would exceed any sane limit
    res = graph.attach_candidates(conn, sid, parent, [mix], count=1,
                                  max_duration=None)
    assert res["summary"]["duration_filtered"] == 0
    assert res["summary"]["attached"] == 1
    assert graph.is_discarded(conn, sid, "LONGXXXXXXX") is False


@case("graph.attach.previously-seen",
      "new candidates are recorded as previously_seen but stay downloadable",
      "graph", "positive")
def test_attach_records_seen(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    res = graph.attach_candidates(conn, sid, parent, [_trk("NEWNODE0001")], count=1)
    assert R.get_track(conn, "NEWNODE0001")["state"] == "previously_seen"
    # previously_seen does NOT block a download (duplicate protection is only
    # for tracks already owned / blacklisted)
    assert R.ids_blocking_download(conn, ["NEWNODE0001"]) == set()


@case("graph.attach.multi-parent-reuse",
      "a candidate already in the session is linked as an extra parent",
      "graph", "positive")
def test_attach_reuses_existing_node(conn, sid):
    r1 = _seed(conn, sid, "RRRRRRRRRRR")
    r2 = _seed(conn, sid, "SSSSSSSSSSS")
    res1 = graph.attach_candidates(conn, sid, r1, [_trk("AAAAAAAAAAA")], count=1)
    res2 = graph.attach_candidates(conn, sid, r2, [_trk("AAAAAAAAAAA")], count=1)
    assert res1["summary"]["new_nodes"] == 1
    assert res2["summary"]["reused_nodes"] == 1
    assert res2["summary"]["attached"] == 1
    # A appears as a child of both roots
    assert len(graph.children_of(conn, sid, r1)) == 1
    assert len(graph.children_of(conn, sid, r2)) == 1


@case("graph.attach.title-duplicate",
      "a new id that is the same song as an existing node is skipped",
      "graph", "positive")
def test_attach_skips_title_duplicate(conn, sid):
    parent = _seed(conn, sid, "RRRRRRRRRRR")
    # A and B are the same song under different video ids (official video vs
    # official audio); C is a different song. All share artist "Artist".
    pool = [_trk("AAAAAAAAAAA", "Same Song"),
            _trk("BBBBBBBBBBB", "Same Song (Official Audio)"),
            _trk("CCCCCCCCCCC", "Different Song")]
    res = graph.attach_candidates(conn, sid, parent, pool, count=3)
    summary = res["summary"]
    # A attaches; B is skipped as a duplicate song; C attaches.
    assert summary["duplicate_skipped"] == 1
    attached_ids = {t["id"] for t in res["attached"]}
    assert attached_ids == {"AAAAAAAAAAA", "CCCCCCCCCCC"}
    assert graph.find_node_by_track(conn, sid, "BBBBBBBBBBB") is None


@case("graph.attach.cycle-skip",
      "an ancestor in the candidate pool is skipped, not attached",
      "graph", "positive")
def test_attach_skips_ancestor(conn, sid):
    root = _seed(conn, sid, "RRRRRRRRRRR")
    # root's radio returns the root itself (shouldn't normally, but guard it)
    res = graph.attach_candidates(conn, sid, root, [_trk("RRRRRRRRRRR")], count=1)
    assert res["summary"]["cycle_skipped"] == 1
    assert res["summary"]["attached"] == 0