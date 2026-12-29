"""Node network interface. Return traffic has independently reserved space."""

# ruff: noqa: F823, F841 -- pyCircuit rules update captured registers.
import pycircuit as ac
from wse.command import Response
from wse.router import Tile

PUSH = 0
READ = 1
WRITE = 2
DATA = 3
WRITE_ACK = 4
DMA_ACK = 5


def address(t: Tile, node: ac.u32, wide: ac.u1) -> Tile:
    r = t
    r.x = node[0:3] if wide else (node % 3)[0:3]
    r.y = node[3:6] if wide else (node // 3)[0:3]
    return r


def local(t: Tile, node: ac.u32, wide: ac.u1) -> ac.u1:
    here = address(t, node, wide)
    return (t.x == here.x) & (t.y == here.y)


@ac.struct
class Outbound:
    packet: Tile
    # Local sideband. Only the packet crosses the clock boundary.
    completion: Response


@ac.module
def NetworkInterface():
    tx = ac.queue[Outbound](depth=4, ready_policy="local_occupancy")
    replies = ac.queue[Tile](depth=8, ready_policy="local_occupancy")
    prefer_reply: ac.u1 = 1

    @ac.method
    def busy() -> ac.u1:
        return tx.valid | replies.valid

    @ac.method
    def space() -> ac.u1:
        return tx.ready

    @ac.method
    def can_receive(t: Tile) -> ac.u1:
        return (t.length != 0) & ((t.kind >= DATA) | replies.ready)

    @ac.method
    def send(t: Tile, completion: Response) -> None:
        tx.push(Outbound(packet=t, completion=completion))

    @ac.method
    def respond(t: Tile) -> None:
        replies.push(t)

    @ac.method
    def transmit(can_complete: ac.u1) -> Outbound:
        # A final fragment with a local response transfers atomically with
        # that response. Keep the reserved return path available meanwhile.
        head = tx.data
        eligible = tx.valid & ((head.completion.op == 0) | can_complete)
        selected = Outbound()
        if replies.valid & (prefer_reply | ~eligible):
            selected.packet = replies.pop()
            prefer_reply = 0
        elif eligible:
            selected = tx.pop()
            prefer_reply = 1
        return selected
