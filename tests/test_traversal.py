from unittest.mock import MagicMock, patch

from newsparser.graph import traversal


def _query(call):
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    session.run.return_value = []
    with patch.object(traversal, "get_driver", return_value=driver):
        call()
    (cypher,), params = session.run.call_args
    return cypher, params


def test_neighbors_are_ranked_by_distance_from_the_entity_itself():
    cypher, params = _query(lambda: traversal.get_context("nvidia", 7, category="tech"))

    assert "toLower(e.canonical_name) = toLower($name)" in cypher
    assert "toLower(related.canonical_name) <> toLower($name)" in cypher
    assert "(e)-[*1..2]-(related)" in cypher
    assert "min(length(path)) AS hops" in cypher
    assert "ORDER BY hops, mentions DESC LIMIT 40" in cypher
    assert params == {"name": "nvidia", "days": 7, "category": "tech"}


def test_influence_chains_are_distinct_and_matched_case_insensitively():
    cypher, params = _query(lambda: traversal.get_influence_chain("nvidia", category="tech"))

    assert "toLower(e.canonical_name) = toLower($name)" in cypher
    assert "WITH [n IN nodes(path) | n.canonical_name] AS chain, length(path) AS depth" in cypher
    assert cypher.index("AND all(n IN nodes(path)") < cypher.index("WITH [n IN nodes(path)")
    assert params == {"name": "nvidia", "category": "tech"}


def _link(anchor, name, impact, mentions=10, outgoing=True, type="IMPACTS", label="Company"):
    return {"anchor": anchor, "name": name, "label": label, "mentions": mentions,
            "type": type, "impact": impact, "outgoing": outgoing}


def _ego(rings, **kw):
    with patch.object(traversal, "_links", side_effect=rings) as links, \
         patch.object(traversal, "canonical_of", side_effect=lambda name: name):
        return traversal.get_ego_graph("nvidia", 7, **kw), links


def test_a_lookup_by_alias_runs_on_the_canonical_name():
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    session.run.side_effect = [[{"name": "Samsung Electronics"}], []]
    with patch.object(traversal, "get_driver", return_value=driver):
        traversal.get_influence_chain("삼성전자")

    (resolve, _), (chains, _) = session.run.call_args_list
    assert "any(alias IN coalesce(e.aliases, []) WHERE toLower(alias) = toLower($name))" in resolve[0]
    assert "ORDER BY toLower(e.canonical_name) = toLower($name) DESC" in resolve[0]
    assert session.run.call_args_list[0].kwargs == {"name": "삼성전자"}
    assert session.run.call_args_list[1].kwargs == {"name": "Samsung Electronics"}


def test_an_unknown_name_is_looked_up_as_given():
    driver = MagicMock()
    driver.session.return_value.__enter__.return_value.run.return_value = []
    with patch.object(traversal, "get_driver", return_value=driver):
        assert traversal.canonical_of("없는 회사") == "없는 회사"


def test_ego_graph_attaches_second_ring_entities_to_their_strongest_parent():
    ego, links = _ego([
        [_link("Nvidia", "TSMC", 0.9), _link("Nvidia", "US export controls", 0.8, outgoing=False)],
        [_link("US export controls", "Huawei", 0.7), _link("TSMC", "Huawei", 0.6),
         _link("TSMC", "nvidia", 0.5), _link("TSMC", "US export controls", 0.4),
         _link("TSMC", "ASML", 0.3, outgoing=False, type="INFLUENCES")],
    ], category="tech")

    assert ego["entity"] == "Nvidia"
    assert [(n["name"], n["hops"]) for n in ego["neighbors"]] == [
        ("TSMC", 1), ("US export controls", 1), ("Huawei", 2), ("ASML", 2)]
    assert ego["edges"] == [
        {"source": "Nvidia", "target": "TSMC", "type": "IMPACTS", "impact": 0.9},
        {"source": "US export controls", "target": "Nvidia", "type": "IMPACTS", "impact": 0.8},
        {"source": "US export controls", "target": "Huawei", "type": "IMPACTS", "impact": 0.7},
        {"source": "ASML", "target": "TSMC", "type": "INFLUENCES", "impact": 0.3},
    ]
    assert [c.args for c in links.call_args_list] == [
        (["nvidia"], 7, "tech"), (["tsmc", "us export controls"], 7, "tech")]


def test_ego_graph_caps_each_ring():
    first = [_link("Nvidia", f"A{i}", 1 - i / 100) for i in range(20)]
    second = [_link("A0", f"B{i}", 1 - i / 100) for i in range(10)]
    ego, _ = _ego([first, second])

    assert [n["name"] for n in ego["neighbors"] if n["hops"] == 1] == [f"A{i}" for i in range(12)]
    assert [n["name"] for n in ego["neighbors"] if n["hops"] == 2] == ["B0", "B1", "B2"]


def test_ego_graph_of_an_unknown_entity_is_empty():
    ego, links = _ego([[]])

    assert ego == {"entity": "nvidia", "neighbors": [], "edges": []}
    assert links.call_count == 1


def test_links_skip_message_nodes_and_rank_by_impact():
    cypher, params = _query(lambda: traversal._links(["nvidia"], 7, "tech"))

    assert "toLower(a.canonical_name) IN $anchors" in cypher
    assert "b.canonical_name IS NOT NULL" in cypher
    assert "startNode(r) = a AS outgoing" in cypher
    assert "ORDER BY impact DESC, mentions DESC" in cypher
    assert params == {"anchors": ["nvidia"], "days": 7, "category": "tech"}


def test_overview_keeps_the_strongest_relation_per_pair_and_drops_unlinked_entities():
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    session.run.side_effect = [
        [{"name": "Nvidia", "label": "Company", "mentions": 9},
         {"name": "TSMC", "label": "Company", "mentions": 7},
         {"name": "KOSPI", "label": "Market", "mentions": 5}],
        [{"source": "Nvidia", "target": "TSMC", "type": "INFLUENCES", "impact": 0.9},
         {"source": "TSMC", "target": "Nvidia", "type": "IMPACTS", "impact": 0.4}],
    ]
    with patch.object(traversal, "get_driver", return_value=driver):
        overview = traversal.get_overview(30, category="tech")

    assert [n["name"] for n in overview["nodes"]] == ["Nvidia", "TSMC"]
    assert overview["edges"] == [
        {"source": "Nvidia", "target": "TSMC", "type": "INFLUENCES", "impact": 0.9}]
    (ranking,), ranked = session.run.call_args_list[0]
    (linking,), linked = session.run.call_args_list[1]
    assert "ORDER BY weight DESC LIMIT $limit" in ranking
    assert "AND r.category = $category" in ranking and "AND r.category = $category" in linking
    assert ranked == {"limit": 40, "days": 30, "category": "tech"}
    assert linked == {"names": ["Nvidia", "TSMC", "KOSPI"], "days": 30, "category": "tech"}

