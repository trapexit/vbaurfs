// scorecard-relay: userspace TCP relay that adds a fixed one-way delay.
//
// Built at run time by tools/scorecard.py (g++ -O2 -pthread); not part of the
// Makefile. Every accepted connection is paired with a new upstream
// connection to --target. Each direction is an ordered FIFO of chunks stamped
// with arrival_time + delay; a chunk is written to the peer only once due.
// Worker threads each own an epoll set plus one absolute timerfd, so a delayed
// chunk never blocks other connections or the opposite direction. With a zero
// delay a chunk is written straight through and only a partial write is
// queued. Reading stops while a direction holds --max-queue-bytes, which is
// the only throughput limit the relay imposes.
//
// usage: scorecard-relay --listen IP:PORT --target HOST:PORT --delay-us N
//                        [--threads N] [--max-queue-bytes N]
// Prints "RELAY_LISTENING <port>" on stdout once listening. SIGTERM/SIGINT
// print a one-line byte summary on stderr and exit 0.

#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <sys/epoll.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/timerfd.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

constexpr size_t kReadSize = 256 * 1024;

std::atomic<uint64_t> g_bytes_up{0};
std::atomic<uint64_t> g_bytes_down{0};
std::atomic<uint64_t> g_connections{0};

uint64_t now_ns()
{
  timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return static_cast<uint64_t>(ts.tv_sec) * 1000000000ULL + static_cast<uint64_t>(ts.tv_nsec);
}

[[noreturn]] void die(const char *what)
{
  std::fprintf(stderr, "scorecard-relay: %s: %s\n", what, std::strerror(errno));
  std::exit(2);
}

void split_endpoint(const std::string &text, std::string &host, std::string &port)
{
  const size_t colon = text.rfind(':');
  if(colon == std::string::npos)
    {
      std::fprintf(stderr, "scorecard-relay: endpoint needs HOST:PORT: %s\n", text.c_str());
      std::exit(2);
    }
  host = text.substr(0, colon);
  port = text.substr(colon + 1);
}

void set_nonblocking(int fd)
{
  const int flags = fcntl(fd, F_GETFL);
  if(flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0)
    die("fcntl");
}

void set_nodelay(int fd)
{
  const int one = 1;
  setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
}

struct Chunk
{
  std::unique_ptr<char[]> data;
  size_t size;
  size_t off;
  uint64_t due;
};

struct Conn;

struct Endpoint
{
  Conn *conn;
  int side;  // 0 = accepted client socket, 1 = upstream socket
};

struct Direction
{
  int src_side;
  std::deque<Chunk> queue;
  size_t queued = 0;
  bool eof = false;
  bool shut = false;
  bool blocked = false;  // waiting for EPOLLOUT on the destination
};

struct Conn
{
  int fd[2];
  Endpoint ep[2];
  Direction dir[2];  // dir[0]: client -> upstream, dir[1]: upstream -> client
  uint32_t events[2] = {0, 0};
  bool dead = false;
};

struct Worker
{
  int epfd = -1;
  int timerfd = -1;
  int wakefd[2] = {-1, -1};
  std::mutex lock;
  std::vector<int> pending;  // accepted/upstream fd pairs
  std::vector<Conn *> conns;
};

uint64_t g_delay_ns = 0;
size_t g_max_queue = 64u * 1024u * 1024u;

void update_interest(Worker &w, Conn &c)
{
  for(int side = 0; side < 2; ++side)
    {
      // The socket on `side` is the source of dir[side] and the destination
      // of dir[1 - side].
      uint32_t want = 0;
      const Direction &in = c.dir[side];
      const Direction &out = c.dir[1 - side];
      if(!in.eof && in.queued < g_max_queue)
        want |= EPOLLIN;
      if(out.blocked)
        want |= EPOLLOUT;
      if(want != c.events[side])
        {
          epoll_event ev{};
          ev.events = want;
          ev.data.ptr = &c.ep[side];
          if(epoll_ctl(w.epfd, EPOLL_CTL_MOD, c.fd[side], &ev) < 0)
            die("epoll_ctl mod");
          c.events[side] = want;
        }
    }
}

void kill_conn(Worker &w, Conn &c)
{
  if(c.dead)
    return;
  c.dead = true;
  for(int side = 0; side < 2; ++side)
    {
      epoll_ctl(w.epfd, EPOLL_CTL_DEL, c.fd[side], nullptr);
      close(c.fd[side]);
    }
}

// Write every due chunk of direction d. Returns false on a fatal error.
bool flush_dir(Conn &c, int d, uint64_t now)
{
  Direction &dir = c.dir[d];
  const int dst = c.fd[1 - dir.src_side];
  dir.blocked = false;
  while(!dir.queue.empty())
    {
      Chunk &ch = dir.queue.front();
      if(ch.due > now)
        break;
      const ssize_t n = send(dst, ch.data.get() + ch.off, ch.size - ch.off, MSG_NOSIGNAL);
      if(n < 0)
        {
          if(errno == EAGAIN || errno == EWOULDBLOCK)
            {
              dir.blocked = true;
              return true;
            }
          if(errno == EINTR)
            continue;
          return false;
        }
      ch.off += static_cast<size_t>(n);
      dir.queued -= static_cast<size_t>(n);
      if(ch.off == ch.size)
        dir.queue.pop_front();
    }
  if(dir.queue.empty() && dir.eof && !dir.shut)
    {
      shutdown(dst, SHUT_WR);
      dir.shut = true;
    }
  return true;
}

// Read what is available from the source of direction d. Returns false on a
// fatal error.
bool read_dir(Conn &c, int d, char *scratch)
{
  Direction &dir = c.dir[d];
  const int src = c.fd[dir.src_side];
  const int dst = c.fd[1 - dir.src_side];
  std::atomic<uint64_t> &counter = (d == 0) ? g_bytes_up : g_bytes_down;
  while(!dir.eof && dir.queued < g_max_queue)
    {
      const ssize_t n = recv(src, scratch, kReadSize, 0);
      if(n < 0)
        {
          if(errno == EAGAIN || errno == EWOULDBLOCK)
            return true;
          if(errno == EINTR)
            continue;
          return false;
        }
      if(n == 0)
        {
          dir.eof = true;
          return true;
        }
      counter.fetch_add(static_cast<uint64_t>(n), std::memory_order_relaxed);
      size_t off = 0;
      if(g_delay_ns == 0 && dir.queue.empty())
        {
          // Zero-delay fast path: write straight through.
          while(off < static_cast<size_t>(n))
            {
              const ssize_t w = send(dst, scratch + off, static_cast<size_t>(n) - off, MSG_NOSIGNAL);
              if(w < 0)
                {
                  if(errno == EINTR)
                    continue;
                  if(errno == EAGAIN || errno == EWOULDBLOCK)
                    break;
                  return false;
                }
              off += static_cast<size_t>(w);
            }
          if(off == static_cast<size_t>(n))
            continue;
          dir.blocked = true;
        }
      Chunk ch;
      ch.size = static_cast<size_t>(n) - off;
      ch.data.reset(new char[ch.size]);
      std::memcpy(ch.data.get(), scratch + off, ch.size);
      ch.off = 0;
      ch.due = now_ns() + g_delay_ns;
      dir.queued += ch.size;
      dir.queue.push_back(std::move(ch));
    }
  return true;
}

void arm_timer(Worker &w)
{
  uint64_t earliest = 0;
  for(Conn *c : w.conns)
    for(Direction &dir : c->dir)
      if(!dir.blocked && !dir.queue.empty())
        {
          const uint64_t due = dir.queue.front().due;
          if(earliest == 0 || due < earliest)
            earliest = due;
        }
  itimerspec its{};
  if(earliest != 0)
    {
      its.it_value.tv_sec = static_cast<time_t>(earliest / 1000000000ULL);
      its.it_value.tv_nsec = static_cast<long>(earliest % 1000000000ULL);
    }
  if(timerfd_settime(w.timerfd, TFD_TIMER_ABSTIME, &its, nullptr) < 0)
    die("timerfd_settime");
}

void adopt_pending(Worker &w)
{
  std::vector<int> fds;
  {
    std::lock_guard<std::mutex> guard(w.lock);
    fds.swap(w.pending);
  }
  for(size_t i = 0; i + 1 < fds.size(); i += 2)
    {
      Conn *c = new Conn();
      c->fd[0] = fds[i];
      c->fd[1] = fds[i + 1];
      for(int side = 0; side < 2; ++side)
        {
          c->ep[side] = Endpoint{c, side};
          c->dir[side].src_side = side;
          epoll_event ev{};
          ev.events = EPOLLIN;
          ev.data.ptr = &c->ep[side];
          if(epoll_ctl(w.epfd, EPOLL_CTL_ADD, c->fd[side], &ev) < 0)
            die("epoll_ctl add");
          c->events[side] = EPOLLIN;
        }
      w.conns.push_back(c);
    }
}

void worker_main(Worker *wp)
{
  Worker &w = *wp;
  std::unique_ptr<char[]> scratch(new char[kReadSize]);
  epoll_event events[64];
  for(;;)
    {
      const int n = epoll_wait(w.epfd, events, 64, -1);
      if(n < 0)
        {
          if(errno == EINTR)
            continue;
          die("epoll_wait");
        }
      for(int i = 0; i < n; ++i)
        {
          void *ptr = events[i].data.ptr;
          if(ptr == &w.timerfd)
            {
              uint64_t expirations;
              (void)!read(w.timerfd, &expirations, sizeof(expirations));
              continue;
            }
          if(ptr == &w.wakefd)
            {
              char buf[64];
              (void)!read(w.wakefd[0], buf, sizeof(buf));
              adopt_pending(w);
              continue;
            }
          Endpoint *ep = static_cast<Endpoint *>(ptr);
          Conn &c = *ep->conn;
          if(c.dead)
            continue;
          bool ok = true;
          const uint32_t ev = events[i].events;
          if(ev & (EPOLLIN | EPOLLHUP | EPOLLERR))
            ok = read_dir(c, ep->side, scratch.get());
          if(ok && (ev & (EPOLLOUT | EPOLLHUP | EPOLLERR)))
            c.dir[1 - ep->side].blocked = false;
          if(!ok)
            kill_conn(w, c);
        }
      // Flush every due chunk, retire finished connections, rearm.
      const uint64_t now = now_ns();
      std::vector<Conn *> live;
      live.reserve(w.conns.size());
      for(Conn *c : w.conns)
        {
          if(!c->dead)
            {
              bool ok = true;
              for(int d = 0; d < 2 && ok; ++d)
                if(!c->dir[d].blocked)
                  ok = flush_dir(*c, d, now);
              if(!ok)
                kill_conn(w, *c);
              else if(c->dir[0].shut && c->dir[1].shut)
                kill_conn(w, *c);
              else
                update_interest(w, *c);
            }
          if(c->dead)
            delete c;
          else
            live.push_back(c);
        }
      w.conns.swap(live);
      arm_timer(w);
    }
}

void on_signal(int)
{
  char line[160];
  const int len = std::snprintf(line, sizeof(line),
                                "RELAY_SUMMARY connections=%llu bytes_up=%llu bytes_down=%llu\n",
                                static_cast<unsigned long long>(g_connections.load()),
                                static_cast<unsigned long long>(g_bytes_up.load()),
                                static_cast<unsigned long long>(g_bytes_down.load()));
  if(len > 0)
    (void)!write(2, line, static_cast<size_t>(len));
  _exit(0);
}

}  // namespace

int main(int argc, char **argv)
{
  std::string listen_ep, target_ep;
  long long delay_us = -1;
  int threads = 4;
  for(int i = 1; i < argc; ++i)
    {
      const std::string arg = argv[i];
      auto value = [&]() -> std::string {
        if(i + 1 >= argc)
          {
            std::fprintf(stderr, "scorecard-relay: %s needs a value\n", arg.c_str());
            std::exit(2);
          }
        return argv[++i];
      };
      if(arg == "--listen")
        listen_ep = value();
      else if(arg == "--target")
        target_ep = value();
      else if(arg == "--delay-us")
        delay_us = std::atoll(value().c_str());
      else if(arg == "--threads")
        threads = std::atoi(value().c_str());
      else if(arg == "--max-queue-bytes")
        g_max_queue = static_cast<size_t>(std::atoll(value().c_str()));
      else
        {
          std::fprintf(stderr, "scorecard-relay: unknown argument %s\n", arg.c_str());
          return 2;
        }
    }
  if(listen_ep.empty() || target_ep.empty() || delay_us < 0 || threads < 1 || g_max_queue < kReadSize)
    {
      std::fprintf(stderr, "usage: scorecard-relay --listen IP:PORT --target HOST:PORT --delay-us N "
                           "[--threads N] [--max-queue-bytes N]\n");
      return 2;
    }
  g_delay_ns = static_cast<uint64_t>(delay_us) * 1000ULL;
  prctl(PR_SET_PDEATHSIG, SIGTERM);
  signal(SIGPIPE, SIG_IGN);
  signal(SIGTERM, on_signal);
  signal(SIGINT, on_signal);
  signal(SIGHUP, on_signal);

  std::string lhost, lport, thost, tport;
  split_endpoint(listen_ep, lhost, lport);
  split_endpoint(target_ep, thost, tport);
  addrinfo hints{};
  hints.ai_family = AF_INET;
  hints.ai_socktype = SOCK_STREAM;
  addrinfo *target = nullptr;
  if(getaddrinfo(thost.c_str(), tport.c_str(), &hints, &target) != 0 || target == nullptr)
    {
      std::fprintf(stderr, "scorecard-relay: cannot resolve %s\n", target_ep.c_str());
      return 2;
    }

  const int lfd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
  if(lfd < 0)
    die("socket");
  const int one = 1;
  setsockopt(lfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
  sockaddr_in addr{};
  addr.sin_family = AF_INET;
  addr.sin_port = htons(static_cast<uint16_t>(std::atoi(lport.c_str())));
  if(inet_pton(AF_INET, lhost.c_str(), &addr.sin_addr) != 1)
    {
      std::fprintf(stderr, "scorecard-relay: listen host must be an IPv4 address\n");
      return 2;
    }
  if(bind(lfd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) < 0)
    die("bind");
  if(listen(lfd, 1024) < 0)
    die("listen");
  socklen_t alen = sizeof(addr);
  getsockname(lfd, reinterpret_cast<sockaddr *>(&addr), &alen);

  std::vector<std::unique_ptr<Worker>> workers;
  for(int i = 0; i < threads; ++i)
    {
      std::unique_ptr<Worker> w(new Worker());
      w->epfd = epoll_create1(EPOLL_CLOEXEC);
      w->timerfd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
      if(w->epfd < 0 || w->timerfd < 0 || pipe2(w->wakefd, O_NONBLOCK | O_CLOEXEC) < 0)
        die("worker setup");
      epoll_event ev{};
      ev.events = EPOLLIN;
      ev.data.ptr = &w->timerfd;
      epoll_ctl(w->epfd, EPOLL_CTL_ADD, w->timerfd, &ev);
      ev.data.ptr = &w->wakefd;
      epoll_ctl(w->epfd, EPOLL_CTL_ADD, w->wakefd[0], &ev);
      workers.push_back(std::move(w));
    }
  for(auto &w : workers)
    std::thread(worker_main, w.get()).detach();

  std::printf("RELAY_LISTENING %u\n", static_cast<unsigned>(ntohs(addr.sin_port)));
  std::fflush(stdout);

  size_t next = 0;
  for(;;)
    {
      const int cfd = accept4(lfd, nullptr, nullptr, SOCK_CLOEXEC);
      if(cfd < 0)
        {
          if(errno == EINTR || errno == ECONNABORTED)
            continue;
          die("accept");
        }
      const int ufd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
      if(ufd < 0 || connect(ufd, target->ai_addr, target->ai_addrlen) < 0)
        {
          std::fprintf(stderr, "scorecard-relay: upstream connect failed: %s\n", std::strerror(errno));
          if(ufd >= 0)
            close(ufd);
          close(cfd);
          continue;
        }
      set_nodelay(cfd);
      set_nodelay(ufd);
      set_nonblocking(cfd);
      set_nonblocking(ufd);
      g_connections.fetch_add(1);
      Worker &w = *workers[next++ % workers.size()];
      {
        std::lock_guard<std::mutex> guard(w.lock);
        w.pending.push_back(cfd);
        w.pending.push_back(ufd);
      }
      (void)!write(w.wakefd[1], "x", 1);
    }
}
