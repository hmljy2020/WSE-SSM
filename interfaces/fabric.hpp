#pragma once
#include "port.hpp"
#include <vector>

struct Fabric {
  struct Model;
  std::unique_ptr<Model> model;
  uint64_t sent = 0, received = 0, delivered = 0, hops = 0, wireCycles = 0,
           traffic = 0;
  static unsigned capacity();
  static unsigned columns();
  explicit Fabric(const std::vector<Port *> &ports);
  ~Fabric();
  void step();
  bool drained() const;
};
