"""Guest command encodings for PV MMIO and the timing syscall service."""

from dataclasses import dataclass
from struct import pack

from .blockisa import MMIO, addi, block, finish, load_constant, lwi, setc_ne, swi


@dataclass(frozen=True)
class Register:
    """A field supplied by a running guest rather than an assembler constant."""

    index: int


class Mmio:
    base = MMIO
    finish = staticmethod(finish)
    lockstep = False
    large = False

    @staticmethod
    def peer():
        return swi(4, 6, 16)

    @staticmethod
    def counter():
        return swi(4, 6, 32)

    @staticmethod
    def length():
        return swi(4, 6, 24)

    @staticmethod
    def result():
        return lwi(4, 6, 72)

    @staticmethod
    def submit():
        return block(lwi(5, 6, 64), (5 << 15) | 0x1075, branch=0)

    @classmethod
    def command(cls, op, *setup, **fields):
        offsets = dict(
            src=0,
            dst=8,
            peer=16,
            length=24,
            counter=32,
            target=40,
            spr=48,
            mask=80,
            slot=88,
        )
        words = list(setup)
        for name, value in fields.items():
            if isinstance(value, Register):
                words.append(swi(value.index, 6, offsets[name]))
            else:
                words.extend(load_constant(4, value))
                words.append(swi(4, 6, offsets[name]))
        issue = block(*words, addi(4, 0, op), swi(4, 6, 56))
        return issue + cls.submit()


class Service(Mmio):
    # Reserved guest scratch. r6 designates the descriptor and the loader
    # places a process-local socket descriptor in a separate cache line.
    base = 0x1E000
    lockstep = True
    acrc = pack("<HII", 0x0840, 0x0010302B, 1)

    @classmethod
    def submit(cls):
        def call(nr, offset, length):
            return (
                block(
                    addi(21, 0, nr),
                    lwi(2, 6, 128),
                    addi(3, 6, offset),
                    addi(4, 0, length),
                )
                + cls.acrc
            )

        issue = call(64, 0, 96)
        receive = call(63, 72, 4)
        retry = block(addi(5, 0, 4), setc_ne(2, 5), branch=-len(receive))
        return issue + receive + retry

    @classmethod
    def finish(cls):
        return block(addi(21, 0, 93), addi(2, 0, 0)) + cls.acrc + pack("<I", 0x21)
