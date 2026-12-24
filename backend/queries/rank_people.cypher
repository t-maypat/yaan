// rank_people.cypher — engineers of a product ranked by one metric, counted in the graph: PRs authored / merged / reviewed / approved / sent back, bugs fixed (authored a PR that FIXES an issue), open bugs assigned; each row carries up to 5 counted items as evidence: the PR (or the issue's report message) with its title, to cite (tool 7 rank, R2); without the programs in $skip (D152)
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(pr:PR)<-[:AUTHORED]-(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'prs_authored' AND coalesce(pr.external, false) = false
WITH p, count(DISTINCT pr) AS n, collect(DISTINCT {artifact_id: pr.id, title: pr.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
UNION ALL
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(pr:PR)<-[:AUTHORED]-(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'prs_merged' AND coalesce(pr.external, false) = false AND pr.current_status = 'merged'
WITH p, count(DISTINCT pr) AS n, collect(DISTINCT {artifact_id: pr.id, title: pr.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
UNION ALL
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(pr:PR)<-[r:REVIEWED]-(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'prs_reviewed' AND coalesce(pr.external, false) = false
WITH p, count(DISTINCT pr) AS n, collect(DISTINCT {artifact_id: pr.id, title: pr.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
UNION ALL
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(pr:PR)<-[r:REVIEWED]-(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'prs_approved' AND coalesce(pr.external, false) = false AND r.state = 'APPROVED'
WITH p, count(DISTINCT pr) AS n, collect(DISTINCT {artifact_id: pr.id, title: pr.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
UNION ALL
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(pr:PR)<-[r:REVIEWED]-(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'changes_requested' AND coalesce(pr.external, false) = false
  AND r.state = 'CHANGES_REQUESTED'
WITH p, count(DISTINCT pr) AS n, collect(DISTINCT {artifact_id: pr.id, title: pr.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
UNION ALL
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(i:Issue)<-[:FIXES]-(pr:PR)<-[:AUTHORED]-(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'bugs_fixed'
WITH p, count(DISTINCT i) AS n, collect(DISTINCT {artifact_id: pr.id, title: pr.title, issue: i.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
UNION ALL
MATCH (:Product {id: $product_id})<-[:IN_PRODUCT]-(i:Issue)-[a:ASSIGNED_TO]->(p:Person)
WHERE NOT p.id IN $skip AND $metric = 'open_bugs_assigned' AND a.to_ms IS NULL AND i.current_status IN ['reported', 'reopened']
OPTIONAL MATCH (i)-[:REPORTED_IN]->(m:Artifact)
WITH p, i, collect(m.id)[0] AS report_id
WITH p, count(DISTINCT i) AS n, collect({artifact_id: report_id, issue: i.title}) AS ids
RETURN p.id AS id, p.name AS name, p.role AS role, n, ids[0..5] AS evidence
ORDER BY n DESC, id
LIMIT $limit
