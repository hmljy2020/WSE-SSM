"""Core-clock endpoint. Compose the CU, DMA engines, network port and SRAM."""

import pycircuit as ac
from wse.bank import Arbiter, SramController, H, V, RX, DMA
from wse.command import Command, Response
from wse.cu import CU, Control
from wse.dma import SubmissionQueue, TxEngine, RxEngine
from wse.ni import (
    NetworkInterface,
    Outbound,
    address,
    local,
    PUSH,
    READ,
    DATA,
    WRITE_ACK,
    DMA_ACK,
)
from wse.router import Tile


@ac.struct
class Inputs:
    node: ac.u32
    wide: ac.u1
    cmd: Command
    start: ac.u8
    take: ac.u1
    h: Tile
    v: Tile
    incoming: Tile
    tx_ready: ac.u1


@ac.struct
class Status:
    port: ac.u3
    reply: Tile
    grant: ac.u11
    dst: ac.u27
    incoming: ac.u1
    arrival: ac.u1
    dma: ac.u1
    txn: ac.u32
    busy: ac.u1


@ac.module
def NodeDUT(p: Inputs) -> tuple[Control, Outbound, Status]:
    sq = SubmissionQueue()
    cu, control = CU(p.cmd, p.start, sq)
    tx = TxEngine(sq)
    rx = RxEngine()
    ni = NetworkInterface()
    arbiter = Arbiter()
    memory = SramController()

    @ac.rule
    def output() -> Outbound:
        # CU replies have priority over the optional local TX completion.
        waiting = cu.has_response()
        idle = p.h
        idle.length = 0
        none = Response(tid=0, tag=0, op=0, result=0)
        result = Outbound(packet=idle, completion=none)
        if p.tx_ready:
            result = ni.transmit(p.take & ~waiting)
        if p.take & waiting:
            result.completion = cu.respond()
        return result

    @ac.rule
    def service() -> Status:
        status = Status()
        busy = memory.busy()
        queued = ni.busy()
        status.busy = busy | queued
        if busy:
            beat = memory.service()
            t = beat.packet
            status.grant = beat.count
            status.dst = beat.addr
            status.txn = t.txn
            status.incoming = (beat.count != 0) & (beat.port == RX) & (t.kind == PUSH)
            if beat.done:
                if beat.port == DMA:
                    ni.send(t, beat.completion)
                elif t.kind == PUSH:
                    complete = rx.committed(t)
                    if complete:
                        cu.notify(t.counter)
                        status.arrival = 1
                        ack = address(t, t.source, p.wide)
                        ack.kind = DMA_ACK
                        ack.length = 1
                        ni.respond(ack)
                else:
                    back = address(t, t.source, p.wide)
                    back.kind = DATA if t.kind == READ else WRITE_ACK
                    if t.source == p.node:
                        status.reply = back
                    else:
                        ni.respond(back)
        else:
            # Grant only requests whose eventual output has space.
            space = ni.space()
            h = (p.h.length != 0) & (local(p.h, p.node, p.wide) | space)
            v = (p.v.length != 0) & (local(p.v, p.node, p.wide) | space)
            incoming = ni.can_receive(p.incoming)
            dma = sq.valid()
            port = arbiter.grant(h, v, incoming, dma & space)
            status.port = port
            none = Response(tid=0, tag=0, op=0, result=0)
            if port == DMA:
                piece = tx.next_fragment(p.node)
                memory.start(port, piece.packet, piece.src, piece.completion)
                status.dma = 1
                status.txn = piece.packet.txn
            elif port == RX:
                packet = p.incoming
                if packet.kind == DMA_ACK:
                    sq.ack(packet.txn)
                elif packet.kind >= DATA:
                    status.reply = packet
                else:
                    memory.start(port, packet, packet.dst, none)
            elif (port == H) | (port == V):
                request = p.h if port == H else p.v
                if local(request, p.node, p.wide):
                    memory.start(port, request, request.dst, none)
                else:
                    ni.send(request, none)
        return status

    return control, output, service
