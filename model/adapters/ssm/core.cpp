#include "core.hpp"
#ifdef WSE_TIMING
#include "superscalarNpuSim/superscalar_npu_core.h"
#endif
#include <elf.h>
#include <fstream>
#include <iostream>
#include <vector>

// Load direct-boot ELF64 segments. The core owns direct boot.
void boot(core_intf &core, const char *path, Service &service) {
  std::ifstream file(path, std::ios::binary);
  Elf64_Ehdr h{};
  file.read(reinterpret_cast<char *>(&h), sizeof h);
  require(file && !std::memcmp(h.e_ident, ELFMAG, SELFMAG) &&
              h.e_ident[EI_CLASS] == ELFCLASS64 &&
              h.e_ident[EI_DATA] == ELFDATA2LSB && h.e_type == ET_EXEC &&
              h.e_machine == 0xe9 && h.e_phentsize == sizeof(Elf64_Phdr),
          "expected a direct-boot BlockISA ELF64");
  std::vector<core_segment_t> segments;
  std::vector<std::vector<char>> bytes;
  for (unsigned i = 0; i < h.e_phnum; ++i) {
    Elf64_Phdr p{};
    file.seekg(h.e_phoff + i * sizeof p)
        .read(reinterpret_cast<char *>(&p), sizeof p);
    require(bool(file), "truncated program header");
    if (p.p_type != PT_LOAD || !p.p_memsz)
      continue;
    require(p.p_filesz <= p.p_memsz && p.p_vaddr <= SRAM &&
                p.p_memsz <= SRAM - p.p_vaddr,
            "invalid SRAM segment");
    auto &data = bytes.emplace_back(p.p_memsz);
    file.seekg(p.p_offset).read(data.data(), p.p_filesz);
    require(bool(file), "truncated ELF segment");
    segments.push_back({p.p_vaddr, p.p_memsz, data.data()});
  }
  if (service.enabled()) {
    for (auto &s : segments)
      require(s.addr + s.size <= Service::Base || s.addr >= Service::Base + 256,
              "service scratch overlaps program");
    segments.push_back({Service::Base + 128, 4, service.handle()});
  }
  core_image_t image{segments.data(), uint32_t(segments.size()), h.e_entry};
  if (!core.load_image(image))
    throw std::runtime_error(core.last_error());
}

Node::Node(unsigned id, unsigned count, const Config &cfg, const Clock &clock,
           const char *path)
    : port(id, count, cfg, clock), bus(port) {
  const bool fourPe = cfg.fourPe;
  core_config_t config{};
#ifdef WSE_TIMING
  // The public factory does not expose the external SRAM configuration.
  core.reset(new SuperScalarNpuCore(
      id, &bus, config,
      {"core.soc_enable=true",
       "core.wrapper_sram_bytes=" + std::to_string(SRAM)}));
#else
  config.flags = CORE_CONFIG_GFRUN_TEST_FINISHER;
  if (fourPe)
    config.flags |= CORE_CONFIG_GFRUN_FOUR_PE;
  core.reset(core_create(id, &bus, &config));
  if (!core)
    throw std::runtime_error(core_create_error());
#endif
  if (cfg.service)
    bus.service.open();
  boot(*core, path, bus.service);
#ifdef WSE_TIMING
  require(static_cast<SuperScalarNpuCore *>(core.get())
                  ->thread_retirement()
                  .size() == (fourPe ? 4u : 1u),
          "unexpected number of hardware threads");
#endif
}

void Node::report() const {
  core_stats_t s{};
  core->get_stats(s);
#ifdef WSE_TIMING
  for (auto &t :
       static_cast<SuperScalarNpuCore *>(core.get())->thread_retirement()) {
    std::cout << "node=" << port.id << " pe=" << t.thread_id
              << " insts=" << t.retired_insts << " blocks=" << t.retired_blocks
              << '\n';
  }
#else
  require(bus.finishes > 0, "functional core did not reach success finisher");
#endif
  std::cout << "core=" << port.id << " cycles=" << s.cycles
            << " insts=" << s.retired_insts << " blocks=" << s.retired_blocks
            << " reads=" << port.reads << " writes=" << port.writes
            << " read_bytes=" << port.readBytes
            << " write_bytes=" << port.writeBytes << " replies=" << port.replies
            << " mmio_reads=" << bus.mmioReads
            << " mmio_writes=" << bus.mmioWrites
            << " finishers=" << bus.finishes << " sram_rows=" << port.rows
#ifdef WSE_SPLIT
            << " command_stalls=" << port.commandStalls
            << " tx_full_cycles=" << port.txBlocked
            << " rx_stalls=" << port.rxBlocked << " arrivals=" << port.arrivals
            << " event_mask=" << port.events << " reserved_mask=" << port.armed
            << " commands=" << port.commands
            << " descriptors=" << port.descriptors
#endif
            << " wait_ticks=" << port.waitTicks
            << " bsp_ticks=" << port.bspTicks
            << " memory_ticks=" << port.latencyTicks
            << " stalls=" << port.stalls
            << " tx_high=" << std::max(port.hv[0].tx.high, port.hv[1].tx.high)
            << " rx_high=" << std::max(port.hv[0].rx.high, port.hv[1].rx.high)
            << '\n';
}
