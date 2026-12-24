// tracker_states.cypher — every issue with a ticket in one tracker ("jira:") and what that tracker last said of it, for the daily comparison with the tracker itself (D154)
MATCH (i:Issue)
WHERE i.ticket STARTS WITH $prefix
RETURN i.ticket AS ticket, i.tracker_status AS status
LIMIT $limit
