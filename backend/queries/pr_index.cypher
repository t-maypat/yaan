// pr_index.cypher — every pull request of the product's own with only what a list filters on (its status, what the team said to do with it), newest first: a list too long to show in full is picked and counted from it (D149)
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(pr:PR)
WHERE coalesce(pr.external, false) = false
WITH pr
ORDER BY pr.ts_ms DESC
RETURN pr.id AS id, pr.current_status AS status, pr.current_action AS action
LIMIT $limit
