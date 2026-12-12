"""Máquina de estados del centinela (ADR 0035): elegir, promover una sola vez y aislar."""

from pg_sentinel.state import Fence, NodeStatus, Promote, Sentinel, SetSync

NODES = ("postgres", "postgres-replica")


def primary(name, *, streaming=1, sync=1, sync_enabled=True, timeline=1):
    return NodeStatus(
        name=name,
        reachable=True,
        in_recovery=False,
        timeline=timeline,
        sync_enabled=sync_enabled,
        streaming_standbys=streaming,
        sync_standbys=sync,
    )


def standby(name):
    return NodeStatus(name=name, reachable=True, in_recovery=True)


def down(name):
    return NodeStatus(name=name, reachable=False)


def view(*statuses):
    return {s.name: s for s in statuses}


def healthy():
    return view(primary("postgres"), standby("postgres-replica"))


def lost_primary():
    return view(down("postgres"), standby("postgres-replica"))


def test_elects_the_node_that_is_not_in_recovery():
    sentinel = Sentinel(NODES)
    assert sentinel.step(healthy()) == []
    assert sentinel.primary == "postgres"
    assert sentinel.role("postgres") == "primary"
    assert sentinel.role("postgres-replica") == "standby"


def test_no_primary_while_nothing_is_reachable():
    sentinel = Sentinel(NODES)
    assert sentinel.step(view(down("postgres"), down("postgres-replica"))) == []
    assert sentinel.primary is None
    assert sentinel.role("postgres") == "unknown"


def test_does_not_elect_a_standby_on_its_own():
    """Sin historial no sabe si el standby estaba al día: no promueve a ciegas (falla cerrado)."""
    sentinel = Sentinel(NODES)
    for _ in range(5):
        assert sentinel.step(lost_primary()) == []
    assert sentinel.primary is None


def test_promotes_after_the_failure_threshold():
    sentinel = Sentinel(NODES, fail_threshold=3)
    sentinel.step(healthy())
    assert sentinel.step(lost_primary()) == []
    assert sentinel.step(lost_primary()) == []
    assert sentinel.step(lost_primary()) == [Promote("postgres-replica", previous="postgres")]
    assert sentinel.primary == "postgres-replica"
    assert sentinel.role("postgres-replica") == "primary"


def test_a_single_good_check_resets_the_failure_count():
    sentinel = Sentinel(NODES, fail_threshold=3)
    sentinel.step(healthy())
    sentinel.step(lost_primary())
    sentinel.step(lost_primary())
    sentinel.step(healthy())
    assert sentinel.failures == 0
    assert sentinel.step(lost_primary()) == []


def test_promotes_only_once():
    sentinel = Sentinel(NODES, fail_threshold=1)
    sentinel.step(healthy())
    assert sentinel.step(lost_primary()) == [Promote("postgres-replica", previous="postgres")]
    after = view(down("postgres"), primary("postgres-replica", streaming=0, sync=0))
    for _ in range(5):
        assert not any(isinstance(a, Promote) for a in sentinel.step(after))


def test_no_promotion_when_the_standby_is_down_too():
    sentinel = Sentinel(NODES, fail_threshold=1)
    sentinel.step(healthy())
    assert sentinel.step(view(down("postgres"), down("postgres-replica"))) == []
    assert sentinel.primary == "postgres"


def test_no_promotion_when_the_standby_was_not_synchronous():
    """RPO = 0: un standby asíncrono puede no tener las últimas escrituras confirmadas."""
    sentinel = Sentinel(NODES, fail_threshold=1)
    sentinel.step(view(primary("postgres", sync=0), standby("postgres-replica")))
    assert sentinel.step(lost_primary()) == []
    assert sentinel.primary == "postgres"


def test_async_promotion_can_be_allowed_explicitly():
    sentinel = Sentinel(NODES, fail_threshold=1, require_sync=False)
    sentinel.step(view(primary("postgres", sync=0), standby("postgres-replica")))
    assert sentinel.step(lost_primary()) == [Promote("postgres-replica", previous="postgres")]


def test_failed_promotion_is_rolled_back_and_retried():
    sentinel = Sentinel(NODES, fail_threshold=2)
    sentinel.step(healthy())
    sentinel.step(lost_primary())
    action = sentinel.step(lost_primary())[0]
    sentinel.promotion_failed(action)
    assert sentinel.primary == "postgres"
    assert sentinel.step(lost_primary()) == [Promote("postgres-replica", previous="postgres")]


def test_turns_synchronous_replication_on_when_a_standby_streams():
    sentinel = Sentinel(NODES)
    statuses = view(primary("postgres", sync_enabled=False, sync=0), standby("postgres-replica"))
    assert sentinel.step(statuses) == [SetSync("postgres", enabled=True)]


def test_drops_to_async_when_no_standby_streams():
    """Con synchronous_standby_names y sin standby, cada COMMIT esperaría para siempre."""
    sentinel = Sentinel(NODES)
    statuses = view(primary("postgres", streaming=0, sync=0), down("postgres-replica"))
    assert sentinel.step(statuses) == [SetSync("postgres", enabled=False)]


def test_leaves_the_sync_setting_alone_when_it_already_matches():
    sentinel = Sentinel(NODES)
    statuses = view(
        primary("postgres", streaming=0, sync=0, sync_enabled=False), down("postgres-replica")
    )
    assert sentinel.step(statuses) == []


def test_fences_an_old_primary_that_comes_back():
    """Split brain: el nodo viejo vuelve como primario; sin tráfico y de solo lectura."""
    sentinel = Sentinel(NODES, fail_threshold=1)
    sentinel.step(healthy())
    sentinel.step(lost_primary())
    back = view(
        primary("postgres", streaming=0, sync=0),
        primary("postgres-replica", streaming=0, sync=0, sync_enabled=False, timeline=2),
    )
    assert sentinel.step(back) == [Fence("postgres")]
    assert sentinel.role("postgres") == "fenced"
    assert sentinel.step(back) == []


def test_bootstrap_with_two_primaries_keeps_the_newest_timeline():
    sentinel = Sentinel(NODES)
    statuses = view(
        primary("postgres", streaming=0, sync=0, sync_enabled=False),
        primary("postgres-replica", streaming=0, sync=0, sync_enabled=False, timeline=2),
    )
    assert sentinel.step(statuses) == [Fence("postgres")]
    assert sentinel.primary == "postgres-replica"


def test_bootstrap_tie_uses_the_configured_order():
    sentinel = Sentinel(NODES)
    statuses = view(
        primary("postgres", streaming=0, sync=0, sync_enabled=False),
        primary("postgres-replica", streaming=0, sync=0, sync_enabled=False),
    )
    assert sentinel.step(statuses) == [Fence("postgres-replica")]
    assert sentinel.primary == "postgres"


def test_a_rejoined_node_is_no_longer_fenced():
    sentinel = Sentinel(NODES, fail_threshold=1)
    sentinel.step(healthy())
    sentinel.step(lost_primary())
    sentinel.step(
        view(
            primary("postgres", streaming=0, sync=0),
            primary("postgres-replica", streaming=0, sync=0, sync_enabled=False, timeline=2),
        )
    )
    rejoined = view(
        standby("postgres"), primary("postgres-replica", sync_enabled=False, timeline=2)
    )
    assert sentinel.step(rejoined) == [SetSync("postgres-replica", enabled=True)]
    assert sentinel.role("postgres") == "standby"


def test_re_elects_when_the_primary_turns_into_a_standby():
    """Alguien lo bajó a standby a mano (p. ej. un rejoin): se vuelve a elegir con lo que hay."""
    sentinel = Sentinel(NODES)
    sentinel.step(healthy())
    swapped = view(standby("postgres"), primary("postgres-replica", timeline=2))
    assert sentinel.step(swapped) == []
    assert sentinel.primary == "postgres-replica"


def test_unknown_nodes_are_ignored_in_roles():
    sentinel = Sentinel(NODES)
    sentinel.step(healthy())
    assert sentinel.role("otro") == "unknown"


def test_snapshot_reports_the_state():
    sentinel = Sentinel(NODES)
    sentinel.step(healthy())
    snap = sentinel.snapshot()
    assert snap["primary"] == "postgres"
    assert snap["failures"] == 0
    assert snap["standby_in_sync"] is True
    assert snap["fenced"] == []
