// issue_index.cypher — every issue of a product with only what a list filters on (its status, who reported it), newest first: a list too long to show in full is picked and counted from it (D149)
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(i:Issue)
OPTIONAL MATCH (i)-[:REPORTED_BY]->(c:Customer)
OPTIONAL MATCH (c)-[:WORKS_AT]->(co:Company)
WITH i, collect(DISTINCT coalesce(co.name, c.name)) AS companies
ORDER BY coalesce(i.reported_ms, i.status_since_ms, 0) DESC
RETURN i.id AS id, i.current_status AS status, companies
LIMIT $limit
