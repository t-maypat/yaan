// forget_chunks.cypher — delete the search chunks (text and vector) of forgotten artifacts
MATCH (a:Artifact)-[:HAS_CHUNK]->(c:Chunk)
WHERE a.id IN $ids
DETACH DELETE c
