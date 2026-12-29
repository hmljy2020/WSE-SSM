"""Single row SRAM service. The host supplies storage shared with SSM PV."""

# ruff: noqa: F823, N802 -- captured state and WSE module names.
import pycircuit as ac
from wse.isa import LOCAL, bit_offset, row_space
from wse.router import LocalFIFO, Tile
from wse.sha import SHA


@ac.struct
class Beat:
    packet: Tile
    count: ac.u11


@ac.module
def SramController(rx: LocalFIFO, sha: SHA):
    tile: Tile = Tile(
        x=0,
        y=0,
        dst=0,
        data=0,
        length=0,
        counter=0,
        kind=0,
        source=0,
        txn=0,
        enables=0,
        offset=0,
    )

    @ac.method
    def service(op: ac.u4, local: Tile) -> Beat:
        if tile.length == 0:
            if op == LOCAL:
                tile = local
            else:
                tile = rx.receive()
        request = tile
        space = row_space(tile.dst[0:10])
        count = tile.length
        if (tile.kind < 3) & (tile.length > space):
            count = space
            tile.offset = tile.offset + space
            tile.enables = tile.enables >> space
            advance: ac.u27 = space
            tile.dst = tile.dst + advance
            tile.data = tile.data >> bit_offset(space)
            tile.length = tile.length - space
        else:
            if tile.kind == 0:
                sha.notify(tile.counter)
            tile.length = 0
        return Beat(packet=request, count=count)
