import sys
sys.path.insert(0, sys.argv[1])
from sqlalchemy import inspect, text
from database_config import operational_engine as e

print("consumed_extension_tickets:", inspect(e).has_table("consumed_extension_tickets"))
with e.connect() as c:
    rows = c.execute(text("select indexname from pg_indexes where indexname like :p order by 1"),
                     {"p": "ux_%_nullcred_event"}).scalars().all()
print("nullcred indexes:", len(rows))
for r in rows:
    print(" ", r)
