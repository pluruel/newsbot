from newsparser.graph.neo4j_client import get_driver

EGO_FIRST_RING = 12
EGO_CHILDREN = 3
OVERVIEW_NODES = 40
OVERVIEW_EDGES = 80


def canonical_of(name: str) -> str:
    with get_driver().session() as session:
        rows = list(session.run(
            "MATCH (e) WHERE e.canonical_name IS NOT NULL "
            "AND (toLower(e.canonical_name) = toLower($name) "
            "  OR any(alias IN coalesce(e.aliases, []) WHERE toLower(alias) = toLower($name))) "
            "RETURN e.canonical_name AS name "
            "ORDER BY toLower(e.canonical_name) = toLower($name) DESC, e.mention_count DESC "
            "LIMIT 1",
            name=name,
        ))
    return rows[0]["name"] if rows else name


def get_context(entity_name: str, days: int = 7, category: str | None = None) -> list[dict]:
    """Return neighbors within 2 hops updated within last N days, nearest first.
    If category is set, only neighbors in that category."""
    entity_name = canonical_of(entity_name)
    cypher = (
        "MATCH path = (e)-[*1..2]-(related) "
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


def _links(anchors: list[str], days: int, category: str | None) -> list[dict]:
    cypher = (
        "MATCH (a)-[r]-(b) "
        "WHERE toLower(a.canonical_name) IN $anchors "
        "AND b.canonical_name IS NOT NULL "
        "AND datetime(b.last_seen) >= datetime() - duration({days: $days}) "
    )
    params: dict = {"anchors": anchors, "days": days}
    if category is not None:
        cypher += "AND b.category = $category "
        params["category"] = category
    cypher += (
        "RETURN a.canonical_name AS anchor, b.canonical_name AS name, labels(b)[0] AS label, "
        "  coalesce(b.mention_count, 0) AS mentions, type(r) AS type, "
        "  coalesce(r.impact_score, 0.0) AS impact, startNode(r) = a AS outgoing "
        "ORDER BY impact DESC, mentions DESC LIMIT 1000"
    )
    with get_driver().session() as session:
        return [dict(r) for r in session.run(cypher, **params)]


def get_ego_graph(entity_name: str, days: int = 7, category: str | None = None) -> dict:
    entity_name = canonical_of(entity_name)
    center = entity_name.lower()
    display: dict[str, str] = {}
    neighbors: list[dict] = []
    edges: list[dict] = []
    anchors = [center]
    for hops, per_anchor in ((1, EGO_FIRST_RING), (2, EGO_CHILDREN)):
        taken: dict[str, int] = {}
        added: list[str] = []
        for row in _links(anchors, days, category) if anchors else []:
            anchor, key = row["anchor"].lower(), row["name"].lower()
            display.setdefault(anchor, row["anchor"])
            if key == center or key in display or taken.get(anchor, 0) >= per_anchor:
                continue
            display[key] = row["name"]
            taken[anchor] = taken.get(anchor, 0) + 1
            added.append(key)
            neighbors.append({"name": row["name"], "label": row["label"],
                              "mentions": row["mentions"], "hops": hops})
            ends = (display[anchor], row["name"])
            source, target = ends if row["outgoing"] else ends[::-1]
            edges.append({"source": source, "target": target,
                          "type": row["type"], "impact": row["impact"]})
        anchors = added
    return {"entity": display.get(center, entity_name), "neighbors": neighbors, "edges": edges}


def get_overview(days: int = 7, category: str | None = None) -> dict:
    recent = "datetime(r.last_seen) >= datetime() - duration({days: $days}) "
    params: dict = {"days": days}
    if category is not None:
        recent += "AND r.category = $category "
        params["category"] = category
    with get_driver().session() as session:
        nodes = [dict(r) for r in session.run(
            "MATCH (n)-[r]-(m) "
            "WHERE n.canonical_name IS NOT NULL AND m.canonical_name IS NOT NULL AND " + recent +
            "WITH n.canonical_name AS name, head(collect(labels(n)[0])) AS label, "
            "  max(coalesce(n.mention_count, 0)) AS mentions, "
            "  sum(coalesce(r.impact_score, 0.0)) AS weight "
            "ORDER BY weight DESC LIMIT $limit RETURN name, label, mentions",
            limit=OVERVIEW_NODES, **params,
        )]
        rows = session.run(
            "MATCH (a)-[r]->(b) "
            "WHERE a.canonical_name IN $names AND b.canonical_name IN $names "
            "AND a.canonical_name <> b.canonical_name AND " + recent +
            "RETURN a.canonical_name AS source, b.canonical_name AS target, type(r) AS type, "
            "  coalesce(r.impact_score, 0.0) AS impact ORDER BY impact DESC LIMIT 400",
            names=[n["name"] for n in nodes], **params,
        )
        edges: dict[frozenset, dict] = {}
        for row in rows:
            edges.setdefault(frozenset((row["source"], row["target"])), dict(row))
    kept = list(edges.values())[:OVERVIEW_EDGES]
    linked = {name for edge in kept for name in (edge["source"], edge["target"])}
    return {"nodes": [n for n in nodes if n["name"] in linked], "edges": kept}


def get_influence_chain(entity_name: str, category: str | None = None) -> list[dict]:
    """Return distinct influence chains up to 3 hops, shortest then most recent
    first. If category is set, every hop must match."""
    entity_name = canonical_of(entity_name)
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
        lines.append("### Related entities (within 2 hops, nearest first, recent)")
        for n in neighbors:
            lines.append(f"- {n['label']}: {n['name']} (mentions: {n['mentions']})")
    if chains:
        lines.append("\n### Influence chains")
        for c in chains:
            lines.append(f"- {' → '.join(c['chain'])}")
    return "\n".join(lines)
