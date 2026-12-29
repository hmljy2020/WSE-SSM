"""One WSE-Lite endpoint with a command port and a single SRAM row port."""

# ruff: noqa: N802 -- WSE component names.
import pycircuit as ac
from wse.bsp import BspRequest, slot_bit
from wse.isa import LOCAL, ROUTE, BSP, SUBSCRIBE, WAIT, WAIT_ANY, WRITE_NOTIFY
from wse.router import Link, LocalFIFO, Router, Tile
from wse.sram import SramController, Beat
from wse.sha import SHA, SubscribeRequest, Subscription
from wse.ssa import SSA


@ac.struct
class Command:
    op: ac.u4
    tile: Tile
    target: ac.u32
    spr: ac.u2
    mask: ac.u4
    slot: ac.u3
    groups: ac.u8


@ac.struct
class Response:
    done: ac.u1
    result: ac.u2


@ac.module
def Endpoint(
    cmd: Command,
    x: ac.u3,
    y: ac.u3,
    start: ac.u8,
    north_in: Link,
    north_out: Link,
    south_in: Link,
    south_out: Link,
    east_in: Link,
    east_out: Link,
    west_in: Link,
    west_out: Link,
) -> tuple[Response, Beat]:
    tx = LocalFIFO()
    rx = LocalFIFO()
    Router(
        0,
        x,
        y,
        tx,
        rx,
        north_in,
        north_out,
        south_in,
        south_out,
        east_in,
        east_out,
        west_in,
        west_out,
    )

    ssa = SSA()
    sub = SubscribeRequest(
        enabled=cmd.op == SUBSCRIBE,
        counter=cmd.tile.counter,
        slot=Subscription(target=cmd.target, spr=cmd.spr),
    )
    sha, counts = SHA(sub, ssa)
    memory = SramController(rx, sha)

    @ac.rule(guard=lambda: (cmd.op != 0) & (cmd.op != LOCAL))
    def complete() -> Response:
        done: ac.u1 = 1
        result: ac.u2 = 0
        if (cmd.op == WRITE_NOTIFY) | (cmd.op == ROUTE):
            tx.send(cmd.tile)
        elif cmd.op == SUBSCRIBE:
            already_ready = sha.Subscribe(sub.counter, sub.slot)
            ssa.Reserve(cmd.spr, already_ready)
        elif (cmd.op == WAIT) | (cmd.op == WAIT_ANY):
            one: ac.u4 = 1
            mask = cmd.mask if cmd.op == WAIT_ANY else one << cmd.spr
            winner, ready = ac.priority_encode(ssa.Ready() & mask, order="low")
            done = ready
            if ready:
                ssa.Consume(winner)
                result = winner
        elif cmd.op == BSP:
            done = (start & slot_bit(cmd.slot)) != 0
        return Response(done=done, result=result)

    @ac.rule
    def service() -> Beat:
        return memory.service(cmd.op, cmd.tile)

    return complete, service


def arrival(cmd: Command) -> BspRequest:
    return BspRequest(
        groups=cmd.groups, ready=slot_bit(cmd.slot) if cmd.op == BSP else 0
    )
