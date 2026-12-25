// clear_collab.cypher — remove the COLLAB projection before it is rebuilt
MATCH (:Person)-[c:COLLAB]->(:Person)
DELETE c
