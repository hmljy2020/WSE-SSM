"""Sync Home Agent matching Tile writebacks to subscriptions by counter ID."""

# ruff: noqa: F823, N802 -- captured state and WSE module name.
import pycircuit as ac
from wse.ssa import SSA


@ac.struct
class Subscription:
    target: ac.u32
    spr: ac.u2


@ac.struct
class SubscribeRequest:
    enabled: ac.u1
    counter: ac.u2
    slot: Subscription


def no_bypass() -> SubscribeRequest:
    # The queued CU calls notify and Subscribe in one serial rule. Only
    # the baseline's independent rules require an explicit same-edge bypass.
    return SubscribeRequest()


@ac.module
def SHA(sub: SubscribeRequest, ssa: SSA) -> ac.table[4, ac.u32]:
    counts: ac.table[4, ac.u32] = 0
    slots: ac.table[4, Subscription] = Subscription()

    # A queued POST checks availability before reserving its SPR.
    @ac.method
    def CanSubscribe(c: ac.u2) -> ac.u1:
        return counts[c] >= slots[c].target

    @ac.method
    def Subscribe(c: ac.u2, slot: Subscription) -> ac.u1:
        assert counts[c] >= slots[c].target, "C armed"
        slots[c] = slot
        return counts[c] >= slot.target

    @ac.method
    def notify(c: ac.u2) -> None:
        assert counts[c] != 0xFFFFFFFF, "counter overflow"
        counts[c] = counts[c] + 1
        # A simultaneous Subscribe is visible to the final write.
        slot = sub.slot if sub.enabled & (sub.counter == c) else slots[c]
        # Counts advance by one, so each target is crossed exactly once.
        if counts[c] == slot.target:
            ssa.Notify(slot.spr)

    return counts
