// delete_unnamed_customers.cypher — customers known only from a team's own tickets (cust:…) that no issue names any more: forgetting the tickets forgets the names they gave (D149)
MATCH (c:Customer)
WHERE c.id STARTS WITH 'cust:' AND NOT (c)<-[:REPORTED_BY]-(:Issue)
WITH c
DETACH DELETE c
