// artifacts_present.cypher — which of these ids are artifacts in the graph, and the source's version each one holds once it was taken in whole (D150): the live path's "already ingested?" and the demo's injected flags (D101)
UNWIND $ids AS id
MATCH (a:Artifact {id: id})
RETURN a.id AS id, a.source_ms AS version
LIMIT $limit
