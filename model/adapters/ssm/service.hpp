#pragma once
#include "interfaces/port.hpp"
#include <cerrno>
#include <sys/socket.h>
#include <unistd.h>

// Private socket pair per node. ACRC transfers only the descriptor and
// completion. All payload bytes travel in the generated fabric.
class Service {
  int fd[2] = {-1, -1};

public:
  static constexpr uint64_t Base = 0x1e000;
  Service() = default;
  Service(const Service &) = delete;
  ~Service() {
    if (fd[0] >= 0) {
      close(fd[0]);
      close(fd[1]);
    }
  }
  void open() {
    require(socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC,
                       0, fd) == 0,
            "cannot open guest events");
  }
  const int *handle() const { return fd; }
  bool enabled() const { return fd[1] >= 0; }
  void respond(uint32_t result) {
    require(send(fd[1], &result, sizeof result, MSG_NOSIGNAL) == sizeof result,
            "lost service response");
  }
  bool collect(std::array<uint32_t, 12> &fields) {
    if (!enabled())
      return false;
    std::array<uint64_t, 12> words;
    auto n = recv(fd[1], words.data(), sizeof words, MSG_TRUNC);
    if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK))
      return false;
    require(n == sizeof words, "malformed guest command");
    for (unsigned i = 0; i < words.size(); i++)
      fields[i] = uint32_t(words[i]);
    return true;
  }
};
