#pragma once
#include "core_factory.h"
#include "soc_endpoint.hpp"

struct Node {
  Port port;
  SocEndpoint bus;
  std::unique_ptr<core_intf, decltype(&core_destroy)> core{nullptr,
                                                           core_destroy};
  Node(unsigned id, unsigned count, const Config &cfg, const Clock &clock,
       const char *path);
  void report() const;
};
