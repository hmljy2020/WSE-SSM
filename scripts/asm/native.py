"""Experimental register ABI for the isolated timing build."""

from .blockisa import (
    SUBSCRIBE,
    WAIT,
    WAIT_ANY,
    BSP,
    SEND,
    addi,
    add,
    slli,
    load_constant,
    block,
)
from .control import Register, Service


class Native(Service):
    collective = False
    large = False

    @staticmethod
    def peer():
        return addi(19, 4, 0)

    @staticmethod
    def counter():
        return addi(20, 4, 0)

    @staticmethod
    def length():
        return addi(5, 4, 0)

    @staticmethod
    def result():
        return addi(4, 2, 0)

    @classmethod
    def instruction(cls, op):
        flags = 0x600 | op
        if cls.collective:
            flags |= 0x100
        if op != SUBSCRIBE:
            flags |= 0x80 if op == SEND else 0xC0
        if op == SEND:
            flags |= 0x20
        return block(*(addi(1, i, flags) for i in range(2, 6)))

    @classmethod
    def command(cls, op, *setup, **fields):
        words = list(setup)

        def reg(rd, name):
            value = fields[name]
            if isinstance(value, Register):
                words.append(addi(rd, value.index, 0))
            else:
                words.extend(load_constant(rd, value))

        if op == SEND:
            reg(2, "src")
            reg(3, "dst")
            if "peer" in fields:
                reg(4, "peer")
            else:
                words.append(addi(4, 19, 0))
            if "counter" in fields:
                words.append(addi(4, 4, fields["counter"] << 8))
            else:
                words.extend([slli(5, 20, 8), add(4, 4, 5)])
            words.extend(
                load_constant(5, fields.get("length", 16384 if cls.large else 1024))
            )
        elif op == SUBSCRIBE:
            reg(2, "counter")
            reg(3, "target")
            reg(4, "spr")
        else:
            reg(2, {WAIT: "spr", WAIT_ANY: "mask", BSP: "slot"}[op])
        code = block(*words) + cls.instruction(op)
        if op == SEND:
            # Retry failed admission only. SETC.EQ compares TransID against -1.
            code += block(addi(5, 2, 1), (5 << 15) | 0x65, branch=-len(code))
        return code


class Collective(Native):
    collective = True


class Large(Collective):
    large = True
