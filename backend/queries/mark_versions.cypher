// mark_versions.cypher — items taken in whole (graph, events, fold), each at the version its source gave it: the same version is never read again, wherever it comes back from (D150)
UNWIND $rows AS r
MATCH (a:Artifact {id: r.id})
SET a.source_ms = r.version
