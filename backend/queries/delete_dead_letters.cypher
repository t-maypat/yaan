// delete_dead_letters.cypher — drop dead letters whose item has now been ingested
UNWIND $rows AS r
MATCH (d:DeadLetter {id: r.id})
DELETE d
RETURN count(*) AS n
