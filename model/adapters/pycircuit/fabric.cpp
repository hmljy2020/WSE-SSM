#include "interfaces/fabric.hpp"
#include "ports.hpp"
#include "pycircuit_system.hpp"
#include <bit>
#include <cstring>
#include <iostream>

namespace {
using gfsim::Bits;
using wse::router::Tile;
using Input = wse::endpoint::Command;
static_assert(std::endian::native == std::endian::little);
enum Kind { Notify, Read, Write, Data, Ack };
enum Injection { Route = 1, Local = 2 };

void destination(Tile &t, unsigned node) {
  t.x = Bits<3>(node % Columns);
  t.y = Bits<3>(node / Columns);
}
void payload(Tile &t, const uint8_t *data, unsigned n) {
  for (unsigned i = 0; i < n; i += 8) {
    uint64_t word = 0;
    std::memcpy(&word, data + i, std::min(n - i, 8u));
    t.data.setWord(i / 8, word);
  }
}
void extract(const Tile &t, uint8_t *data, unsigned n) {
  for (unsigned i = 0; i < n; i += 8) {
    auto word = t.data.word(i / 8);
    std::memcpy(data + i, &word, std::min(n - i, 8u));
  }
}
Tile packet(const Transaction &m, bool reply) {
  Tile t{};
  destination(t, reply ? m.src : m.peer);
  t.source = Bits<32>(m.src);
  t.txn = Bits<32>(m.txn);
  t.kind = Bits<3>(reply ? (m.read ? Data : Ack) : (m.read ? Read : Write));
  t.dst = Bits<27>(m.dst);
  t.length = Bits<11>(m.size);
  if (m.read == reply)
    payload(t, m.data.data(), m.size);
  if (!m.read && !reply)
    for (unsigned i = 0; i < 4; i++)
      t.enables.setWord(i, m.enables[i]);
  return t;
}
Input control(const Port &p) {
  const auto &c = *p.cmd;
  Tile t{};
  t.counter = Bits<2>(c.counter);
  if (c.op == Send) {
    destination(t, c.peer);
    t.dst = Bits<27>(c.dst);
    t.length = Bits<11>(c.length);
    t.source = Bits<32>(p.id);
    payload(t, p.ram.get() + c.src, c.length);
  }
  return {
      Bits<4>(c.op),   t, Bits<32>(c.target), Bits<2>(c.spr), Bits<4>(c.mask),
      Bits<3>(c.slot), {}};
}
auto level(bool bit) { return gfsim::wire<Bits<1>>::known(Bits<1>(bit)); }
template <class T> T known(const gfsim::wire<T> &wire) {
  require(wire.isFullyKnown(), "unknown mesh output");
  return wire.value();
}
struct Endpoint {
  std::deque<Tile> returns;
  unsigned next = 0;
  Input input{};
  void prepare(const Port &p) {
    input = {};
    // A level-sensitive Wait must never prevent the waiting core's
    // outstanding loads (including instruction fetch) from draining.
    // BSP needs consecutive arrival and release edges. Give all participants
    // the same two-edge window, leaving the other pair for memory traffic.
    bool ready = p.cmd && p.commandDue <= p.clock.noc;
    bool waiting = ready && (p.cmd->op == Wait || p.cmd->op == WaitAny);
    bool dataSlot = !(p.clock.noc % 2);
    if (ready && p.cmd->op == Bsp && (p.clock.noc % 4) >= 2)
      ready = false;
    if (ready && p.cmd->op == Bsp) {
      input = control(p);
    } else if (!returns.empty() && (!ready || dataSlot)) {
      input.op = Bits<4>(Route);
      input.tile = returns.front();
    } else if (ready && !(waiting && dataSlot)) {
      input = control(p);
    } else {
      for (unsigned k = 0; k < 2; k++) {
        auto m = p.hv[(next + k) % 2].tx.front(p.clock.noc);
        if (!m || (m->peer == p.id && !dataSlot))
          continue;
        input.op = Bits<4>(m->peer == p.id ? Local : Route);
        input.tile = packet(*m, false);
        break;
      }
      if (!input.op.value() && ready)
        input = control(p);
    }
    input.groups = Bits<8>(0xff);
  }
  void accepted(Port &p, const Tile &t) {
    if (t.kind.value() >= Data) {
      returns.pop_front();
      return;
    }
    auto &m = p.live.at(t.txn.value());
    auto &lane = p.hv[m.port];
    require(lane.tx.front(p.clock.noc) &&
                lane.tx.front(p.clock.noc)->txn == m.txn,
            "request not at head");
    lane.tx.pop(p.toCore());
    next = 1 - m.port;
  }
};
} // namespace

struct Fabric::Model {
  pyc_dut dut;
  std::vector<Port *> ports;
  std::vector<Endpoint> endpoints;
  explicit Model(const std::vector<Port *> &ps)
      : ports(ps), endpoints(ps.size()) {
    require(!ps.empty() && ps.size() <= Capacity, "mesh capacity exceeded");
    dut.system().Build();
    dut.system().Reset();
    tick(true);
  }
  auto tick(bool reset) -> pyc_dut::Outputs {
    pyc_dut::Inputs pins{};
    auto ins = inputs(pins);
    for (unsigned i = 0; i < Capacity; ++i) {
      Input v{};
      if (!reset && i < ports.size()) {
        endpoints[i].prepare(*ports[i]);
        v = endpoints[i].input;
      }
      *ins[i] = gfsim::wire<Input>::known(v);
    }
    pins.pyc_7079635f727374 = level(reset);
    for (bool high : {false, true}) {
      pins.pyc_7079635f636c6b = level(high);
      dut.drive(pins);
      require(dut.system().Step() == gfsim::SimStepResult::Running,
              "NoC step failed");
    }
    return dut.sample();
  }

  // The generated SRAM controller supplies a single row grant per node.
  // PV and the timing port share this physical byte array.
  void memory(Port &target, const Tile &t, unsigned n) {
    auto &src = *ports.at(t.source.value());
    auto &req = src.live.at(t.txn.value());
    unsigned k = t.kind.value(), offset = t.offset.value(), dst = t.dst.value();
    require(n && offset + n <= req.size && dst == req.dst + offset,
            "invalid response range");
    if (k == Read || k == Write) {
      require(target.id == req.peer && (k == Read) == req.read,
              "wrong memory request");
      if (src.id == target.id && !offset)
        endpoints[target.id].accepted(src, t);
      if (req.read)
        std::memcpy(req.data.data() + offset, target.ram.get() + dst, n);
      else {
        for (unsigned i = 0; i < n; i++)
          if ((t.enables.word(i / 64) >> (i % 64)) & 1)
            target.ram[dst + i] = uint8_t(t.data.word(i / 8) >> (8 * (i % 8)));
      }
      ++target.rows;
      if (n < t.length.value())
        return;
      if (src.id != target.id) {
        endpoints[target.id].returns.push_back(packet(req, true));
        return;
      }
    } else {
      require(target.id == src.id && k == (req.read ? Data : Ack) &&
                  n == req.size,
              "wrong reply");
      if (req.read)
        extract(t, req.data.data(), n);
    }
    auto &rx = src.hv[req.port].rx;
    require(rx.space(src.clock.noc, src.cfg.depth),
            "CDC response capacity violated");
    rx.push(src.toCore(), req);
  }
};
unsigned Fabric::capacity() { return Capacity; }
unsigned Fabric::columns() { return Columns; }
Fabric::Fabric(const std::vector<Port *> &ports, std::ostream &output)
    : model(new Model(ports)), trace(output) {}
Fabric::~Fabric() = default;
bool Fabric::drained() const {
  return sent == received &&
         std::all_of(model->ports.begin(), model->ports.end(),
                     [](auto p) { return p->drained(); });
}
void Fabric::step() {
  auto out = model->tick(false);
  visit(out, [&](unsigned i, const auto &rsp, const auto &row,
                 const auto &valid, const auto &grant) {
    bool done = known(valid).toBool() && known(rsp).done.toBool();
    bool service = known(grant).toBool();
    if (!done && !service)
      return;
    auto &p = *model->ports.at(i);
    auto &e = model->endpoints[i];
    auto time = p.clock.tick;
    if (done) {
      auto op = e.input.op.value();
      const auto &t = e.input.tile;
      if (op == Route || op == Send) {
        unsigned distance = std::abs(int(i % Columns) - int(t.x.value())) +
                            std::abs(int(i / Columns) - int(t.y.value()));
        hops += distance;
        ++traffic;
        unsigned beats = t.kind.value() == Read || t.kind.value() == Ack
                             ? 1
                             : (t.length.value() + 63) / 64;
        wireCycles += beats * distance;
      }
      if (op == Route)
        e.accepted(p, t);
      else {
        require(p.cmd && op == p.cmd->op, "unexpected completion");
        if (op == Send)
          ++sent;
        unsigned result = known(rsp).result.value();
        p.completion = Completion{result};
        p.completionDue = p.toCore();
        p.cmd.reset();
        trace << time << " node=" << i << " complete=" << op
              << " result=" << result << '\n';
      }
    }
    if (service) {
      const auto beat = known(row);
      const auto &t = beat.packet;
      unsigned n = beat.count.value(), dst = t.dst.value();
      require(t.x.value() == i % Columns && t.y.value() == i / Columns && n &&
                  n <= 1024 && dst <= SRAM - n,
              "invalid SRAM beat");
      if (t.kind.value() != Notify)
        model->memory(p, t, n);
      else {
        require(received < sent, "spurious notification");
        extract(t, p.ram.get() + dst, n);
        ++p.rows;
        if (n == t.length.value())
          ++received;
        delivered += n;
        trace << time << " node=" << i << " write=" << dst << " bytes=" << n
              << '\n';
      }
    }
  });
}
