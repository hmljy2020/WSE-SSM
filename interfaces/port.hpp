#pragma once
#include "interfaces/node.hpp"
#include "model/system/clock.hpp"
#include <array>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <memory>
#include <optional>
#include <unordered_map>

constexpr uint32_t SRAM = 100u << 20;
constexpr uint64_t GlobalBase = 1ull << 32, Window = 1ull << 27;
enum Operation : unsigned {
  Subscribe = 6,
  Wait = 7,
  WaitAny = 8,
  Send = 9,
  Bsp = 12
};
// Mirrors the completion points in wse.command.
enum class ReplyMode : unsigned { Execute, Posted, Transmit };
struct Command {
  unsigned op, src, dst, peer, length, counter, target, spr, mask, slot;
  unsigned rows = 1, srcStride = 0, dstStride = 0;
  unsigned tid = 0, tag = 0;
  ReplyMode mode = ReplyMode::Execute;
};
struct Completion {
  uint64_t result;
  unsigned tid = 0, tag = 0, op = 0;
};
struct Transaction {
  uint64_t address;
  unsigned src, txn, port, size, peer, dst;
  bool read;
  uint64_t issued = 0;
  std::array<uint64_t, 4> enables{};
  std::array<uint8_t, 256> data{};
};

// Bounded two-clock queue. A popped slot is reusable only after the
// consumer pointer crosses back. Times are destination edge indices.
template <class T> class Crossing {
  struct Entry {
    uint64_t due;
    T data;
  };
  std::deque<Entry> values;
  std::deque<uint64_t> credits;

public:
  size_t high = 0;
  bool space(uint64_t edge, unsigned depth) {
    while (!credits.empty() && credits.front() <= edge)
      credits.pop_front();
    return values.size() + credits.size() < depth;
  }
  void push(uint64_t due, const T &t) {
    values.push_back({due, t});
    high = std::max(high, values.size());
  }
  const T *front(uint64_t edge) const {
    if (values.empty() || values.front().due > edge)
      return nullptr;
    return &values.front().data;
  }
  void pop(uint64_t credit) {
    values.pop_front();
    credits.push_back(credit);
  }
  bool empty() const { return values.empty(); }
  size_t occupied() const { return values.size() + credits.size(); }
};

struct Port {
  unsigned id, peers;
  const Config &cfg;
  const Clock &clock;
#ifdef WSE_SPLIT
  std::unique_ptr<split::NodeModel> model = split::makeNode();
  std::array<uint64_t, 4> externalStart{};
  std::optional<Completion> consumed;
  uint64_t commandStalls = 0, txBlocked = 0, rxBlocked = 0;
  bool submitted = false;
  bool responseReady = true;
  unsigned events = 0, armed = 0;
  uint64_t arrivals = 0, commands = 0, descriptors = 0;
  void read(void *b, uint32_t addr, size_t n) const { model->read(b, addr, n); }
  void write(const void *b, uint32_t addr, size_t n) {
    model->write(b, addr, n);
  }
#else
  void read(void *b, uint32_t addr, size_t n) const {
    std::memcpy(b, ram.get() + addr, n);
  }
  void write(const void *b, uint32_t addr, size_t n) {
    std::memcpy(ram.get() + addr, b, n);
  }
  std::unique_ptr<uint8_t[], decltype(&std::free)> ram{
      static_cast<uint8_t *>(std::calloc(SRAM, 1)), std::free};
#endif
  struct Lane {
    Crossing<Transaction> tx, rx;
    uint64_t lastSend = UINT64_MAX;
    unsigned reserved = 0;
  };
  std::array<Lane, 2> hv;
  // One doorbell per core. The producer owns the descriptor until reply.
  std::optional<Command> cmd;
  std::optional<Completion> completion;
  uint64_t submitTick = 0, commandDue = 0, completionDue = 0;
  std::unordered_map<unsigned, Transaction> live;
  uint64_t reads = 0, writes = 0, replies = 0, readBytes = 0, writeBytes = 0,
           stalls = 0;
  uint64_t waitTicks = 0, bspTicks = 0, rows = 0, latencyTicks = 0;
  uint64_t toNoc() const {
    return clock.after(clock.nocPeriod, clock.nocPhase, cfg.stages);
  }
  uint64_t toCore() const {
    return clock.after(clock.corePeriod, clock.corePhase, cfg.stages);
  }
  Port(unsigned i, unsigned n, const Config &c, const Clock &t)
      : id(i), peers(n), cfg(c), clock(t) {
#ifndef WSE_SPLIT
    require(bool(ram), "SRAM allocation failed");
#endif
  }
  static constexpr unsigned maxTile() {
#ifdef WSE_SPLIT
    return 128u << 10;
#else
    return 1024;
#endif
  }
  uint64_t requestEdge() const {
#ifdef WSE_SPLIT
    return clock.cores + cfg.latency - 1;
#else
    return toNoc() + cfg.latency - 1;
#endif
  }
  uint64_t responseCredit() const {
#ifdef WSE_SPLIT
    return clock.cores;
#else
    return toNoc();
#endif
  }
  void issue(Command c) {
    require(!cmd && !completion, "second command while busy");
    require(c.op == Subscribe || c.op == Wait || c.op == WaitAny ||
                c.op == Bsp || c.op == Send,
            "unknown command");
    require(c.counter < 4 && c.spr < 4 && c.slot < 8 && c.mask < 16 &&
                (c.op != WaitAny || c.mask),
            "invalid selector");
    if (c.op == Send)
      require(c.length && c.length <= maxTile() && c.peer < peers &&
                  c.src <= SRAM - c.length && c.dst <= SRAM - c.length,
              "bad tile");
    cmd = c;
#ifdef WSE_SPLIT
    submitted = false;
    commandDue = clock.cores;
#else
    commandDue = toNoc();
#endif
    submitTick = clock.tick;
  }
  bool drained() const { return live.empty() && !cmd && !completion; }
};
