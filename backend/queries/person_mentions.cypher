// person_mentions.cypher — the artifacts that @-mention a person (the linker's MENTIONS edges), whose words erasing them rewrites
MATCH (p:Person {id: $id})<-[:MENTIONS]-(a:Artifact)
RETURN a.id AS id
LIMIT $limit
