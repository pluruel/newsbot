from newsparser.graph.neo4j_client import get_driver


def get_context(entity_name: str, days: int = 7, category: str | None = None) -> list[dict]:
    """Return neighbors within 3 hops updated within last N days, nearest first.
    If category is set, only neighbors in that category."""
    cypher = (
        "MATCH path = (e)-[*1..3]-(related) "
        "WHERE toLower(e.canonical_name) = toLower($name) "
        "AND toLower(related.canonical_name) <> toLower($name) "
        "AND datetime(related.last_seen) >= datetime() - duration({days: $days}) "
    )
    params: dict = {"name": entity_name, "days": days}
    if category is not None:
        cypher += "AND related.category = $category "
        params["category"] = category
    cypher += (
        "WITH related.canonical_name AS name, min(length(path)) AS hops, "
        "  head(collect(labels(related)[0])) AS label, "
        "  max(related.mention_count) AS mentions "
        "RETURN name, label, mentions, hops "
        "ORDER BY hops, mentions DESC LIMIT 40"
    )
    with get_driver().session() as session:
        result = session.run(cypher, **params)
        return [dict(r) for r in result]


def get_influence_chain(entity_name: str, category: str | None = None) -> list[dict]:
    """Return distinct influence chains up to 3 hops, shortest then most recent
    first. If category is set, every hop must match."""
    cypher = (
        "MATCH path = (e)-[:IMPACTS|INFLUENCES*1..3]->(target) "
        "WHERE toLower(e.canonical_name) = toLower($name) "
    )
    params: dict = {"name": entity_name}
    if category is not None:
        cypher += "AND all(n IN nodes(path) WHERE n.category = $category) "
        params["category"] = category
    cypher += (
        "WITH [n IN nodes(path) | n.canonical_name] AS chain, length(path) AS depth, "
        "  max(last(relationships(path)).last_seen) AS seen "
        "RETURN chain, depth ORDER BY depth, seen DESC LIMIT 10"
    )
    with get_driver().session() as session:
        result = session.run(cypher, **params)
        return [dict(r) for r in result]


def get_high_impact_recent(hours: int = 24) -> list[dict]:
    """Return relations with impact_score > 0.7 from last N hours."""
    with get_driver().session() as session:
        result = session.run(
            "MATCH (a)-[r]->(b) "
            "WHERE datetime(r.last_seen) >= datetime() - duration({hours: $hours}) "
            "  AND r.impact_score > 0.7 "
            "RETURN a.canonical_name AS subject, type(r) AS predicate, "
            "  b.canonical_name AS object, r.impact_score AS impact "
            "ORDER BY r.impact_score DESC LIMIT 20",
            hours=hours,
        )
        return [dict(r) for r in result]


def format_context_for_claude(
    entity_name: str,
    neighbors: list[dict],
    chains: list[dict],
) -> str:
    """Format graph context as markdown for Claude prompt."""
    lines = [f"## Graph context for: {entity_name}", ""]
    if neighbors:
        lines.append("### Related entities (within 3 hops, nearest first, recent)")
        for n in neighbors:
            lines.append(f"- {n['label']}: {n['name']} (mentions: {n['mentions']})")
    if chains:
        lines.append("\n### Influence chains")
        for c in chains:
            lines.append(f"- {' → '.join(c['chain'])}")
    return "\n".join(lines)
