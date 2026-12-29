#pragma once
#include "interfaces/port.hpp"
#include "service.hpp"
#include "soc_intf.h"
#include <cstring>
#include <sstream>

#ifdef WSE_NATIVE
#include "channel.hpp"
struct SocEndpoint final : soc_intf, CommandChannel {
#else
struct SocEndpoint final : soc_intf {
#endif
  Port &p;
  Service service;
  static constexpr uint64_t MMIO = 0x10000000, FINISH = 0x10009000;
  enum Reg {
    Src,
    Dst,
    Peer,
    Length,
    Counter,
    Target,
    Spr,
    Cmd,
    Busy,
    Result,
    Mask,
    Slot
  };
  std::array<uint32_t, Slot + 1> reg{};
  uint32_t finisher = 0;
  unsigned finishes = 0;
  uint64_t mmioReads = 0, mmioWrites = 0;

#ifdef WSE_NATIVE
  explicit SocEndpoint(Port &port) : CommandChannel(port), p(port) {}
#else
  explicit SocEndpoint(Port &port) : p(port) {}
#endif
  void submit(uint32_t v) {
    Command cmd{v,           reg[Src],     reg[Dst],    reg[Peer],
                reg[Length], reg[Counter], reg[Target], reg[Spr],
                reg[Mask],   reg[Slot]};
    if (v == Send)
      cmd.mode = ReplyMode::Transmit;
    p.issue(cmd);
    reg[Busy] = 1;
  }
  void collect() {
    if (service.collect(reg))
      submit(reg[Cmd]);
  }
  void publish() {
    if (p.cfg.native || !p.completion || p.clock.cores < p.completionDue)
      return;
#ifdef WSE_SPLIT
    // The synchronous device reply from the previous edge is now visible.
    require(p.cmd && p.submitted && p.cmd->op == p.completion->op,
            "unexpected doorbell response");
    p.cmd.reset();
    p.submitted = false;
#endif
    reg[Result] = p.completion->result;
    reg[Busy] = 0;
    if (service.enabled())
      service.respond(reg[Result]);
    p.completion.reset();
    auto duration = p.clock.tick - p.submitTick;
    if (reg[Cmd] == Wait || reg[Cmd] == WaitAny)
      p.waitTicks += duration;
    if (reg[Cmd] == Bsp)
      p.bspTicks += duration;
  }
  bool pv_read(void *bytes, uint64_t addr, uint32_t n) override {
    if (addr < SRAM && n <= SRAM - addr)
      p.read(bytes, addr, n);
    else if (addr == FINISH && n == 4)
      std::memcpy(bytes, &finisher, n);
    else if (addr >= MMIO && addr <= MMIO + Slot * 8 && !(addr % 8) && n == 4) {
      std::memcpy(bytes, &reg[(addr - MMIO) / 8], n);
      ++mmioReads;
    } else
      return false;
    return true;
  }
  bool pv_write(const void *bytes, uint64_t addr, uint32_t n) override {
    if (addr < SRAM && n <= SRAM - addr) {
      p.write(bytes, addr, n);
      return true;
    }
    if (n != 4)
      return false;
    uint32_t v;
    std::memcpy(&v, bytes, 4);
    if (addr == FINISH) {
      if (v != 0x5555) {
        std::ostringstream s;
        s << "bad finisher on core " << p.id << " status 0x" << std::hex << v;
        throw std::runtime_error(s.str());
      }
      ++finishes;
      finisher = v;
      return true;
    }
    if (addr < MMIO || addr > MMIO + Slot * 8 || addr % 8)
      return false;
    auto i = (addr - MMIO) / 8;
    if (i == Busy || i == Result)
      return false;
    require(!reg[Busy], "MMIO descriptor modified before completion");
    if (i == Cmd)
      submit(v);
    reg[i] = v;
    ++mmioWrites;
    return true;
  }
  uint64_t get_base_addr(uint32_t) override { return 0; }
  uint32_t get_port_id(uint64_t addr) override { return (addr / 128) % 2; }
  bool can_send_req(const soc_send_msg_t &m) override {
    auto &l = p.hv.at(m.port_id);
    bool ready = l.lastSend != p.clock.cores &&
                 l.tx.space(p.clock.cores, p.cfg.depth) &&
                 l.reserved < p.cfg.depth;
    if (!ready)
      ++p.stalls;
    return ready;
  }
  uint32_t send_channel(const soc_send_msg_t &m) override {
    const bool global = m.addr >= GlobalBase;
    const auto peer = global ? (m.addr - GlobalBase) / Window : p.id;
    const auto dst = global ? (m.addr - GlobalBase) % Window : m.addr;
    require(m.src_id == p.id && m.txn_id && m.size && m.size <= 256 &&
                m.port_id == get_port_id(m.addr) &&
                m.type == (m.is_read ? SOC_BUS_OP::RREQ : SOC_BUS_OP::WDAT),
            "invalid H/V request");
    if (peer >= p.peers || dst > SRAM - m.size) {
      std::ostringstream s;
      s << "unmapped timed address 0x" << std::hex << m.addr
        << " size=" << std::dec << m.size;
      throw std::runtime_error(s.str());
    }
    require(can_send_req(m), "H/V request without grant");
    Transaction t{m.addr, m.src_id,       m.txn_id,      m.port_id,
                  m.size, unsigned(peer), unsigned(dst), m.is_read};
    t.issued = p.clock.tick;
    if (m.is_read) {
      ++p.reads;
      p.readBytes += m.size;
    } else {
      require(m.data, "WDAT without data");
      std::memcpy(t.data.data(), m.data, m.size);
      std::memcpy(t.enables.data(), m.byte_mask, sizeof m.byte_mask);
      ++p.writes;
      for (unsigned i = 0; i < m.size; i++)
        p.writeBytes += (t.enables[i / 64] >> (i % 64)) & 1;
    }
    auto &l = p.hv[m.port_id];
    require(p.live.emplace(t.txn, t).second, "duplicate live transaction");
    l.tx.push(p.requestEdge(), t);
    ++l.reserved;
    l.lastSend = p.clock.cores;
    return t.txn;
  }
  uint32_t send_br_channel(const soc_send_msg_t &) override {
    throw std::logic_error("unsupported broadcast");
  }
  bool has_pop_req(const soc_recv_msg_t &m) override {
    auto t = p.hv.at(m.port_id).rx.front(p.clock.cores);
    return t && m.type == (t->read ? SOC_BUS_OP::RDAT : SOC_BUS_OP::WRSP);
  }
  uint32_t recv_channel(soc_recv_msg_t *m) override {
    require(m && has_pop_req(*m), "missing H/V response");
    auto &l = p.hv[m->port_id];
    const auto &t = *l.rx.front(p.clock.cores);
    if (t.read) {
      require(m->data && m->size >= t.size, "short read buffer");
      std::memcpy(m->data, t.data.data(), t.size);
    }
    m->size = t.size;
    m->src_id = t.src;
    m->txn_id = t.txn;
    m->addr = t.address;
    m->is_read = t.read;
    p.latencyTicks += p.clock.tick - t.issued;
    l.rx.pop(p.responseCredit());
    --l.reserved;
    require(p.live.erase(m->txn_id) == 1, "duplicate reply");
    ++p.replies;
    return m->txn_id;
  }
};
