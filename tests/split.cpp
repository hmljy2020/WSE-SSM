#include "interfaces/fabric.hpp"
#include "model/system/network_bridge.hpp"
#include "pycircuit_system.hpp"
#include <iostream>
#include <sstream>

using namespace split;
using gfsim::Bits;

namespace {
void cdc(bool reverse) {
  Config cfg;
  Clock clk(cfg);
  AsyncFIFO<unsigned> fifo;
  unsigned sent = 0, received = 0;
  while (received < 50) {
    unsigned *wr = nullptr;
    const unsigned *rd = nullptr;
    auto core = [&] {
      if (clk.coreEdge())
        wr = fifo.write(clk.cores, 1);
    };
    auto noc = [&] {
      if (clk.nocEdge())
        rd = fifo.read(clk.noc);
    };
    if (reverse) {
      noc();
      core();
    } else {
      core();
      noc();
    }
    if (rd) {
      require(*rd == received, "CDC ordering");
      if (!received)
        require(clk.tick == 66, "write visibility");
      ++received;
    }
    if (wr) {
      if (sent == 1)
        require(clk.tick == 120, "slot reused early");
      *wr = sent++;
    }
    fifo.commit(rd, wr, clk.after(clk.corePeriod, clk.corePhase, 2),
                clk.after(clk.nocPeriod, clk.nocPhase, 2));
    clk.advance();
    require(clk.tick < 10000, "CDC did not advance");
  }
}

struct Pair {
  Config cfg;
  Clock clk;
  Port a, b;
  std::ostringstream log;
  Fabric mesh;
  Pair() : clk(cfg), a(0, 2, cfg, clk), b(1, 2, cfg, clk), mesh({&a, &b}, log) {
    cfg.bridgeDepth = 1;
  }
  void step() {
    mesh.step();
    clk.advance();
    require(clk.cores < 20000, "split timeout");
  }
  void issue(Port &p, Command c) {
    if (c.op == Subscribe)
      c.mode = ReplyMode::Posted;
    p.issue(c);
    while (!p.submitted)
      step();
    p.cmd.reset();
    p.submitted = false;
  }
  Completion take(Port &p) {
    while (!p.completion)
      step();
    auto rsp = *p.completion;
    p.completion.reset();
    return rsp;
  }
};

void transfers() {
  Pair test;
  auto &a = test.a;
  auto &b = test.b;
  constexpr unsigned width = 2051, stride = 3101, rows = 5;
  std::vector<uint8_t> data(stride * rows), result(data.size(), 0x55),
      expected = result;
  for (unsigned i = 0; i < data.size(); ++i)
    data[i] = uint8_t(i * 89 + 17);
  for (unsigned i = 0; i < rows; ++i)
    std::copy_n(data.data() + i * stride, width, expected.data() + i * stride);
  a.write(data.data(), 1021, data.size());
  b.write(result.data(), 2037, result.size());
  // A wait on thread 0 must not prevent thread 1's subscription or wake.
  test.issue(b, {Subscribe, 0, 0, 0, 0, 1, 1, 2, 0, 0});
  Command w{Wait, 0, 0, 0, 0, 0, 0, 2, 0, 0};
  w.tag = 7;
  test.issue(b, w);
  test.issue(b, {Subscribe, 0, 0, 0, 0, 2, 0, 1, 0, 0});
  Command any{WaitAny, 0, 0, 0, 0, 0, 0, 0, 6, 0};
  any.tag = 8;
  any.tid = 1;
  b.responseReady = false;
  test.issue(b, any);
  for (int i = 0; i < 100; ++i)
    test.step();
  require(!b.completion, "response lost backpressure");
  b.responseReady = true;
  auto early = test.take(b);
  require(early.result == 1 && early.tag == 8 && early.tid == 1,
          "wrong arbitration");
  Command d{Send, 1021, 2037, 1, width, 1, 0, 0, 0, 0};
  d.rows = rows;
  d.srcStride = stride;
  d.dstStride = stride;
  test.issue(a, d);
  require(test.take(a).result == 0 && b.arrivals == 0,
          "DMA submit must precede remote completion");
  auto late = test.take(b);
  require(late.result == 2 && late.tag == 7 && b.arrivals == 1, "lost wake");
  b.read(result.data(), 2037, result.size());
  require(result == expected, "strided payload or guard mismatch");
  while (!test.mesh.drained())
    test.step();
  require(test.mesh.sent == 15 && test.mesh.received == 15 &&
              test.mesh.delivered == width * rows,
          "DMA accounting");
  // Late subscription observes the existing cumulative count.
  test.issue(b, {Subscribe, 0, 0, 0, 0, 1, 1, 0, 0, 0});
  test.issue(b, {Wait, 0, 0, 0, 0, 0, 0, 0, 0, 0});
  require(test.take(b).result == 0, "late subscription");
  // Saturate SQ, hold the source stable, verify failure has no side effects.
  d.length = 16384;
  d.rows = 1;
  for (unsigned i = 1; i <= 9; ++i) {
    d.tag = i;
    test.issue(a, d);
    auto r = test.take(a);
    require(r.tag == i && r.result == (i <= 8 ? uint64_t(i) : UINT64_MAX),
            "SQ overflow");
  }
  while (!test.mesh.drained())
    test.step();
  require(b.arrivals == 9 && test.mesh.sent == 15 + 8 * 16,
          "phantom transaction");
  for (unsigned i = 0; i < 260; ++i) {
    d.length = 1;
    test.issue(a, d);
    require(test.take(a).result == 9 + i, "DMA slot reuse");
    while (!test.mesh.drained())
      test.step();
  }
  require(b.arrivals == 269, "counter wrap or duplicate notification");
}

void registerOnArrival() {
  Config cfg;
  Clock clk(cfg);
  Port p(0, 2, cfg, clk);
  Packet fragment{}, ack{};
  fragment.length = Bits<11>(1);
  fragment.source = Bits<32>(1);
  fragment.enables = Bits<256>(1);
  auto step = [&](const Packet *input = nullptr) {
    Pins pins{input, &ack};
    auto status = p.model->step(p, pins, 0);
    if (input)
      require(pins.accepted, "incoming fragment stalled");
    if (status.accepted) {
      p.cmd.reset();
      p.submitted = false;
    }
    return status;
  };
  step(&fragment);
  require(step().incoming, "missing SRAM write");
  Command sub{Subscribe, 0, 0, 0, 0, 0, 1, 1, 0, 0};
  sub.mode = ReplyMode::Posted;
  p.issue(sub);
  auto simultaneous = step();
  require(simultaneous.arrival && simultaneous.accepted,
          "missed simultaneous POST");
  // Hold a second subscription to this same counter during registration.
  sub.spr = 2;
  p.issue(sub);
  auto blocked = step();
  require(!blocked.accepted && blocked.issue == Subscribe && p.cmd &&
              p.cmd->spr == 2,
          "POST did not hold under backpressure");
  require(step().accepted, "POST not accepted on retry");
  for (unsigned winner : {1, 2}) {
    Command wait{WaitAny, 0, 0, 0, 0, 0, 0, 0, 6, 0};
    wait.tag = winner;
    p.issue(wait);
    require(step().accepted, "wait not admitted");
    for (int i = 0; !p.completion && i < 12; ++i)
      step();
    require(p.completion && p.completion->tag == winner &&
                p.completion->result == winner,
            "WaitAny priority or duplicate consumption");
    p.completion.reset();
  }
  step();
  require(!p.events && !p.armed && p.commands == 4,
          "leaked event or duplicate command");
}

// Drive the Node port directly. A TX completion and a CU response may
// compete for one return port even if the MMIO driver serializes commands.
void transmitCompletion() {
  Config cfg;
  Clock clk(cfg);
  Port p(0, 2, cfg, clk);
  Packet packet{};
  auto step = [&](bool txReady, bool responseReady) {
    p.responseReady = responseReady;
    Pins pins{nullptr, txReady ? &packet : nullptr};
    if (p.model->step(p, pins, 0).accepted) {
      p.cmd.reset();
      p.submitted = false;
    }
    return pins.sent;
  };
  Command push{Send, 0, 2048, 1, 1025, 0, 0, 0, 0, 0};
  push.mode = ReplyMode::Transmit;
  push.tag = 17;
  push.tid = 1;
  p.issue(push);
  for (unsigned i = 0; i < 20; ++i)
    require(!step(false, true) && !p.completion, "completion before TX credit");
  require(step(true, false) && packet.length.value() == 1024 && !p.completion,
          "first fragment incorrectly required response credit");
  Command subscribe{Subscribe, 0, 0, 0, 0, 0, 1, 0, 0, 0};
  subscribe.tag = 22;
  subscribe.tid = 2;
  p.issue(subscribe);
  for (unsigned i = 0; i < 8; ++i)
    require(!step(true, false) && !p.completion,
            "TX completion lost backpressure");
  require(!step(true, true) && p.completion && p.completion->tag == 22 &&
              p.completion->tid == 2 && p.completion->op == Subscribe,
          "queued CU response lost arbitration");
  p.completion.reset();
  require(step(true, true) && packet.length.value() == 1 &&
              packet.dst.value() == 3072 && p.completion &&
              p.completion->tag == 17 && p.completion->tid == 1 &&
              p.completion->op == Send,
          "final TX fragment lost its local completion");
  p.completion.reset();
  require(!step(true, true) && !p.completion, "duplicate TX completion");
}

void blockedInjection() {
  Config cfg;
  Clock clk(cfg);
  Port p(0, 2, cfg, clk);
  // Withhold all injection credits. Fill TX, then keep a fifth remote
  // request valid and check that both local V and RX can still commit.
  for (unsigned i = 1; i <= 5; ++i)
    p.hv[0].tx.push(0,
                    Transaction{GlobalBase + Window, 0, i, 0, 1, 1, 0, true});
  for (int i = 0; i < 12; ++i) {
    Pins pins{};
    p.model->step(p, pins, 0);
    clk.advance();
  }
  auto *head = p.hv[0].tx.front(clk.cores);
  require(head && head->txn == 5, "TX failed to hold the fifth request");
  Transaction local{128, 0, 6, 1, 1, 0, 128, false};
  local.enables[0] = 1;
  local.data[0] = 71;
  p.live.emplace(6, local);
  p.hv[1].tx.push(0, local);
  Packet incoming{};
  incoming.length = Bits<11>(1);
  incoming.source = Bits<32>(1);
  incoming.enables = Bits<256>(1);
  incoming.data = Bits<8192>(37);
  bool accepted = false;
  unsigned arrivals = 0;
  for (int i = 0; i < 40; ++i) {
    if (i == 18) {
      local.txn = 7;
      local.data[0] = 99;
      p.live.emplace(7, local);
      p.hv[1].tx.push(clk.cores, local);
    }
    Pins pins{accepted ? nullptr : &incoming, nullptr};
    auto s = p.model->step(p, pins, 0);
    accepted |= pins.accepted;
    arrivals += s.arrival;
    clk.advance();
  }
  uint8_t data[129] = {};
  p.read(data, 0, sizeof data);
  require(accepted && arrivals == 1 && data[0] == 37 && data[128] == 99 &&
              p.hv[1].rx.front(clk.cores),
          "TX pressure blocked incoming push or local SRAM");
  Packet output{};
  unsigned replies = 0, reads = 0;
  for (int i = 0; i < 20; ++i) {
    Pins pins{nullptr, &output};
    p.model->step(p, pins, 0);
    if (pins.sent) {
      replies += output.kind.value() == 5;
      reads += output.kind.value() == 1;
    }
    clk.advance();
  }
  require(replies == 1 && reads == 5, "TX lost or duplicated a packet");
}

void outOfOrder() {
  Config cfg;
  Clock clk(cfg);
  Port p(0, 2, cfg, clk);
  Packet ack{};
  for (unsigned k : {1, 0}) {
    Packet t{};
    t.length = Bits<11>(3);
    t.dst = Bits<27>(k * 3);
    t.offset = Bits<11>(k);
    t.kind = Bits<3>(0);
    t.source = Bits<32>(1);
    t.data = Bits<8192>(k + 41);
    t.enables = Bits<256>(k);
    bool consumed = false;
    unsigned arrivals = 0;
    for (unsigned i = 0; i < 10; ++i) {
      Pins pins{consumed ? nullptr : &t, &ack};
      auto s = p.model->step(p, pins, 0);
      consumed |= pins.accepted;
      arrivals += s.arrival;
    }
    require(consumed && arrivals == 1 - k, "last fragment signaled early");
  }
  require(ack.kind.value() == 5, "DMA ack missing");
}
} // namespace
int main() try {
  cdc(false);
  cdc(true);
  outOfOrder();
  registerOnArrival();
  blockedInjection();
  transmitCompletion();
  transfers();
  std::cout << "PASS host CDC, out-of-order RX, strided DMA, SQ pressure, wake "
               "and reuse\n";
} catch (const std::exception &e) {
  std::cerr << e.what() << '\n';
  return 1;
}
