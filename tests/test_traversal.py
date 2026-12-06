from unittest.mock import MagicMock, patch

from newsparser.graph import traversal


def _queries(call):
    driver = MagicMock()
    session = driver.session.return_value.__enter__.return_value
    session.run.return_value = []
    with patch.object(traversal, "get_driver", return_value=driver):
        call()
    return [(c.args[0], c.kwargs) for c in session.run.call_args_list]


def test_entity_is_matched_case_insensitively():
    calls = _queries(lambda: traversal.get_context("nvidia", 7, category="tech"))
    calls += _queries(lambda: traversal.get_influence_chain("nvidia", category="tech"))

    for cypher, params in calls:
        assert "toLower(e.canonical_name) = toLower($name)" in cypher
        assert "canonical_name: $name" not in cypher
        assert cypher.count("WHERE ") == 1 + cypher.count("WHERE n.category")
        assert params["name"] == "nvidia" and params["category"] == "tech"
