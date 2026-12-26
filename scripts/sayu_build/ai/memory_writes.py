"""Keep native memory SQL and gate each operation on a private delivery."""

import ast


def _prepend(method, code):
    i = int(ast.get_docstring(method) is not None)
    method.body[i:i] = ast.parse(code).body


def _limit_select(method, predicate="col(cls.scope_key).in_(_writes.available())"):
    where, = [n for n in ast.walk(method) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "where"]
    where.args.append(ast.parse(predicate, mode="eval").body)


def episode_thread(method):
    block, = [n for n in method.body if isinstance(n, ast.AsyncWith)]
    block.body[:0] = ast.parse("await _writes.check_thread(session, scope_key, thread_id)").body


def _lookup(method):
    name = method.name
    params = {a.arg for a in method.args.args + method.args.kwonlyargs}
    if "scope_key" in params:
        _prepend(method, "_writes.readable([scope_key])")
    elif "scope_keys" in params:
        _prepend(method, "scope_keys = _writes.readable(scope_keys)")
        if name == "list_top_topics_in_period":
            # The endpoint IDs came from scoped edges, but the entity on a
            # legacy edge may itself be in a different scope.
            for call in ast.walk(method):
                if (isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "where"
                        and ast.unparse(call.func.value).startswith(("select(cls)", "select(col(cls.id), deg_cnt)"))):
                    call.args.append(ast.parse("col(cls.scope_key).in_(valid)", mode="eval").body)
    elif name == "list_turn_context_for_episode":
        _prepend(method, "if ep: _writes.readable([ep.scope_key])")
    elif name == "get_one":
        method.body[-1:] = ast.parse("""
await _writes.check_lookup(session, cls, col(cls.id), episode_id)
stmt = select(cls).where(col(cls.id) == episode_id, _writes.visible(cls))
return (await session.execute(stmt)).scalar_one_or_none()
""").body
    elif name == "get_session":
        _prepend(method, "if session_id: await _writes.check_lookup(session, cls, col(cls.session_id), session_id)")
        _limit_select(method, "_writes.visible(cls)")
    elif name == "list_distinct_scope_keys":
        distinct, = [n for n in ast.walk(method) if isinstance(n, ast.Attribute) and n.attr == "distinct"]
        distinct.value = ast.parse("select(col(cls.scope_key)).where(_writes.visible(cls))", mode="eval").body
    elif name == "get_group_scopes_for_user":
        _limit_select(method, "_writes.memberships(cls, user_id)")
    else:
        assert name in {"get_speaker_map_by_ids", "get_created_ts_map", "get_names_by_ids", "get_confidence_inputs",
                        "get_by_id", "list_by_sessions", "session_map_by_ids"}
        _limit_select(method, "_writes.visible(cls)")


def _hybrid(method):
    _prepend(method, "_writes.exact([scope_key])")
    for node in ast.walk(method):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "asyncio.gather":
            # Gathering in child tasks would detach the delivery's vector grant.
            node.func = ast.parse("_writes.gather", mode="eval").body
        if isinstance(node, ast.withitem) and ast.unparse(node.context_expr) == "async_maker()":
            node.context_expr = ast.parse("_session()", mode="eval").body


def _read(method):
    method.decorator_list[-1] = ast.Name("with_read_session", ast.Load())
    if method.name == "find_existing":
        _prepend(method, "_writes.exact([scope_key])")
        return
    # Keep the native ordering and per-scope victim query. Restrict the
    # initial GROUP BY so another conversation never supplies candidates.
    group, = [n for n in ast.walk(method) if isinstance(n, ast.Attribute) and n.attr == "group_by"]
    group.value = ast.Call(ast.Attribute(group.value, "where", ast.Load()),
                           [ast.parse("col(cls.scope_key).in_(_writes.available())", mode="eval").body], [])


_GUARDS = {
    "assign_thread": "if not await _writes.assignable(session, episode_id, thread_id): return False",
    "_purge_episodes_by_ids_db": "episode_ids = await _writes.purgeable(session, cls, episode_ids)",
    "_purge_orphans_by_ids_db": "entity_ids = await _writes.purgeable(session, cls, entity_ids)",
    "_touch_accessed_db": "edge_ids = await _writes.edge_ids(session, edge_ids, purge=False)",
    "_purge_by_ids_db": "edge_ids = await _writes.edge_ids(session, edge_ids, purge=True)",
    "_apply_decay_db": "keys = _writes.prefixes([scope_prefix]) if scope_prefix else _writes.available()",
    "_expire_due_edges_db": "",
    "_archive_stale_staging_edges_db": "",
}


def prepare(method):
    name = method.name
    if any(getattr(d, "id", "") == "with_read_session" for d in method.decorator_list):
        _lookup(method)
    elif name in ("prefetch_hybrid_name_ids", "_dense_match_candidates"):
        _hybrid(method)
    elif name == "extract_and_upsert":
        normalize, = [n for n in method.body if isinstance(n, ast.Expr)
                      and ast.unparse(n.value) == "cls._normalize_entity_data_names(entities_data)"]
        method.body.remove(normalize)
        _prepend(method, """
entities_data, speaker_ids, hybrid_name_ids = await _writes.validate_extract(
    cls, session, scope_key, entities_data, episode_id, speaker_ids, hybrid_name_ids)
""")
        # The caller owns this transaction. Check *all* targets before the
        # first mutation even when the caller catches a denial and commits.
        update, = [n for n in method.body if isinstance(n, ast.For) and ast.unparse(n.target) == "entity_data"]
        method.body.insert(method.body.index(update), ast.parse("_writes.entity_targets(existing_map.values())").body[0])
    elif name in ("find_existing", "collect_capacity_overflow"):
        _read(method)
    elif name in _GUARDS:
        method.decorator_list[-1] = ast.parse("_writes.writer(_check_active)", mode="eval").body
        if name == "_apply_decay_db":
            predicate, = [n.value for n in method.body if isinstance(n, ast.Assign)
                          and ast.unparse(n.targets[0]) == "conditions"]
            predicate.elts.append(ast.parse("col(cls.scope_key).in_(keys)", mode="eval").body)
        if name in ("_expire_due_edges_db", "_archive_stale_staging_edges_db"):
            _limit_select(method)
        _prepend(method, _GUARDS[name])
    elif f"_{name}_db" in _GUARDS:
        gate, = [n for n in method.body if isinstance(n, ast.AsyncWith)]
        assert ast.unparse(gate.items[0].context_expr) == "sqlite_write_gate"
        i = method.body.index(gate)
        method.body[i:i+1] = gate.body
        _prepend(method, "_writes.owner(write=True)")
    else:
        return False
    _prepend(method, "_check_active()")
    return True
