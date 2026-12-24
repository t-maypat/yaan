// clear_pr_states.cypher — a pull request read again: the states its record no longer gives (a merge dated by an earlier guess, a closing a newer history places elsewhere) go, as the fold removes what it no longer derives (D148)
MATCH (d:Decision {topic: $topic})
WHERE d.origin = 'structural' AND NOT d.id IN $keep
DETACH DELETE d
