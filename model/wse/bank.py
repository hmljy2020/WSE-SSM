"""Core-domain SRAM. Like wse.sram, each Beat covers at most one row."""

# ruff: noqa: F823, F841 -- pyCircuit rules update captured registers.
import pycircuit as ac
from wse.router import Tile
from wse.isa import bit_offset, row_space
from wse.ni import READ, WRITE
from wse.command import Response


# Zero is an idle port. The other values identify a successful grant.
H = 1
V = 2
RX = 3
DMA = 4

IDLE = 0
ACCESS = 1
CAPTURE = 2
FINISH = 3


@ac.module
def Arbiter():
    turn: ac.u2 = 0

    @ac.method
    def grant(h: ac.u1, v: ac.u1, rx: ac.u1, dma: ac.u1) -> ac.u3:
        # Duplicate the vector so that a four-bit rotating window always
        # covers all four ports, including the wrap from DMA back to H.
        choices: ac.u4 = 0
        if h:
            choices = choices | 1
        if v:
            choices = choices | 2
        if rx:
            choices = choices | 4
        if dma:
            choices = choices | 8
        twice: ac.u8 = choices
        bits = (twice | (twice << 4)) >> turn
        delta, valid = ac.priority_encode(bits[0:4], order="low")
        port: ac.u3 = 0
        if valid:
            pick = turn + delta
            turn = pick + 1
            port = pick
            port = port + 1
        return port


@ac.struct
class Beat:
    port: ac.u3
    packet: Tile
    completion: Response
    addr: ac.u27
    count: ac.u11
    done: ac.u1


@ac.module
def SramController():
    ram = ac.sync_mem[ac.bits[8192]](depth=102400)
    phase: ac.u2 = IDLE
    request: Beat = Beat()
    used: ac.u11 = 0

    @ac.method
    def busy() -> ac.u1:
        return phase != IDLE

    @ac.method
    def start(port: ac.u3, packet: Tile, addr: ac.u27, completion: Response) -> None:
        request = Beat(
            port=port, packet=packet, addr=addr, count=0, done=0, completion=completion
        )
        used = 0
        phase = ACCESS

    @ac.method
    def service() -> Beat:
        beat = request
        beat.count = 0
        t = request.packet
        addr = request.addr
        offset: ac.u11 = addr[0:10]
        if phase == ACCESS:
            space = row_space(addr[0:10])
            remaining = t.length - used
            n = remaining if remaining < space else space
            size: ac.u27 = n
            assert addr + size <= 104857600, "SRAM range"
            beat.count = n
            request.count = n
            if (request.port == DMA) | (t.kind == READ):
                ram.request(addr[10:27])
                phase = CAPTURE
            else:
                one: ac.bits[1024] = 1
                mask = (one << n) - one
                if t.kind == WRITE:
                    enables: ac.bits[1024] = t.enables
                    mask = mask & (enables >> used)
                data = (t.data >> bit_offset(used)) << bit_offset(offset)
                ram.write(addr[10:27], data, mask=mask << offset)
                request.addr = addr + size
                used = used + n
                if used == t.length:
                    phase = FINISH
        elif phase == CAPTURE:
            data2 = ram.result()
            shift: ac.u27 = request.count
            request.packet.data = t.data | (
                (data2 >> bit_offset(offset)) << bit_offset(used)
            )
            used = used + request.count
            request.addr = addr + shift
            phase = FINISH if used == t.length else ACCESS
        else:
            beat.done = 1
            phase = IDLE
        return beat
