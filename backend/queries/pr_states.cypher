// pr_states.cypher — the end of each of these pull requests' chain of states, for the daily comparison with GitHub and GitLab (D154)
UNWIND $ids AS id
MATCH (pr:Artifact {id: id})
RETURN pr.id AS id, pr.current_status AS status
LIMIT $limit
