#pragma once
#include "port.hpp"
#include <ostream>
#include <vector>

struct Fabric {
  struct Model;
  std::unique_ptr<Model> model;
  std::ostream &trace;
  uint64_t sent = 0, received = 0, delivered = 0, hops = 0, wireCycles = 0,
           traffic = 0;
  static unsigned capacity();
  static unsigned columns();
  Fabric(const std::vector<Port *> &ports, std::ostream &output);
  ~Fabric();
#ifdef WSE_SPLIT
  void diagnose(std::ostream &out) const;
#endif
  void step();
  bool drained() const;

#ifdef WSE_SPLIT
private:
  void observeCore(unsigned node, bool hadCompletion);
  void observeMesh(unsigned node);
#endif
};
