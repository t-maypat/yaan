// product_aliases.cypher — a product's codenames (from renamed channels), so the live linker finds "abAIX" as CollaborateForce
MATCH (p:Product {id: $product_id})
RETURN p.aliases AS aliases
LIMIT 1
