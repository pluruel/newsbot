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
