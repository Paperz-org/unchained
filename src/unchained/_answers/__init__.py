"""
How an answer made of Django's objects is written.

What a view declares, a schema or a struct, says all that the answer reads of a model: that is its `Plan`. With it,
the rows of a query or objects become dictionaries, which pydantic or msgspec checks and writes in one go.

- `plans`: the plan, and the dictionaries, from objects or from the rows of a query
- `relations`: what the answer reads of other models, loaded with it
- `schemas`: the plan of a schema, and what pydantic writes. Those of a struct are in `_structs`
- `values`: how pydantic writes dates and the like as Django does
"""
