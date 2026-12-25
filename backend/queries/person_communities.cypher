// person_communities.cypher — FalkorDB's native label propagation (CDLP) over COLLAB: the working groups people actually form, to compare with the org chart
CALL algo.labelPropagation({nodeLabels: ['Person'], relationshipTypes: ['COLLAB']}) YIELD node, communityId
RETURN node.id AS id, communityId AS community
LIMIT $limit
