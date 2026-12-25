// person_authored.cypher — every artifact a person wrote: what erasing them forgets
MATCH (p:Person {id: $id})-[:AUTHORED]->(a:Artifact)
RETURN a.id AS id
LIMIT $limit
