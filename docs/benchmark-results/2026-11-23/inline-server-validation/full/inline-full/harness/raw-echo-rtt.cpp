// Private same-frame TCP RTT floor probe for the matched lab endpoints.
// This is intentionally not a vbaurfs protocol implementation or RPC oracle.
#include <arpa/inet.h>
#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <fcntl.h>
#include <iostream>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdexcept>
#include <string>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>
#include <vector>

namespace
{
using Clock = std::chrono::steady_clock;

[[noreturn]] void fail(const std::string &what)
{
  throw std::runtime_error(what + ": " + std::strerror(errno));
}

void put_buffer(const int fd)
{
  constexpr int bytes = 4 * 1024 * 1024;
  constexpr int keepalive_idle = 60;
  constexpr int keepalive_interval = 10;
  constexpr int keepalive_count = 3;
  constexpr int notsent_lowat = 262144;
  constexpr int one = 1;
  struct option { int level; int name; int value; };
  const option options[] = {
    {IPPROTO_TCP,TCP_NODELAY,one},
#ifdef TCP_QUICKACK
    {IPPROTO_TCP,TCP_QUICKACK,one},
#endif
#ifdef TCP_NOTSENT_LOWAT
    {IPPROTO_TCP,TCP_NOTSENT_LOWAT,notsent_lowat},
#endif
    {SOL_SOCKET,SO_KEEPALIVE,one},
#ifdef TCP_KEEPIDLE
    {IPPROTO_TCP,TCP_KEEPIDLE,keepalive_idle},
#endif
#ifdef TCP_KEEPINTVL
    {IPPROTO_TCP,TCP_KEEPINTVL,keepalive_interval},
#endif
#ifdef TCP_KEEPCNT
    {IPPROTO_TCP,TCP_KEEPCNT,keepalive_count},
#endif
    {SOL_SOCKET,SO_SNDBUF,bytes},
    {SOL_SOCKET,SO_RCVBUF,bytes},
  };
  for(const auto &opt: options)
    if(::setsockopt(fd,opt.level,opt.name,&opt.value,sizeof(opt.value)) != 0)
      fail("setsockopt");
}

void nonblocking(const int fd)
{
  const int flags = ::fcntl(fd,F_GETFL,0);
  if(flags < 0 || ::fcntl(fd,F_SETFL,flags | O_NONBLOCK) != 0)
    fail("fcntl(O_NONBLOCK)");
}

sockaddr_in address(const std::string &host, const uint16_t port)
{
  sockaddr_in result = {};
  result.sin_family = AF_INET;
  result.sin_port = htons(port);
  if(::inet_pton(AF_INET,host.c_str(),&result.sin_addr) != 1)
    throw std::runtime_error("expected a numeric IPv4 endpoint");
  return result;
}

void wait_io(const int fd, const short events)
{
  pollfd requested{fd,events,0};
  for(;;)
  {
    const int rc = ::poll(&requested,1,30000);
    if(rc > 0)
      return;
    if(rc == 0)
      throw std::runtime_error("raw socket I/O exceeded 30 seconds");
    if(errno != EINTR)
      fail("poll");
  }
}

void read_exact(const int fd, uint8_t *out, const size_t size)
{
  size_t done = 0;
  while(done < size)
  {
    const ssize_t rc = ::recv(fd,out+done,size-done,MSG_DONTWAIT);
    if(rc > 0)
      done += static_cast<size_t>(rc);
    else if(rc == 0)
      throw std::runtime_error("unexpected EOF during raw RTT exchange");
    else if(errno == EAGAIN || errno == EWOULDBLOCK)
      wait_io(fd,POLLIN);
    else if(errno != EINTR)
      fail("recv");
  }
}

void write_exact(const int fd, const uint8_t *data, const size_t size)
{
  size_t done = 0;
  while(done < size)
  {
    const ssize_t rc = ::send(fd,data+done,size-done,MSG_DONTWAIT | MSG_NOSIGNAL);
    if(rc >= 0)
      done += static_cast<size_t>(rc);
    else if(errno == EAGAIN || errno == EWOULDBLOCK)
      wait_io(fd,POLLOUT);
    else if(errno != EINTR)
      fail("send");
  }
}

uint32_t be32(const uint8_t *p)
{
  return (static_cast<uint32_t>(p[0]) << 24) |
         (static_cast<uint32_t>(p[1]) << 16) |
         (static_cast<uint32_t>(p[2]) << 8) |
         static_cast<uint32_t>(p[3]);
}

void put_be32(uint8_t *out, const uint32_t value)
{
  out[0] = static_cast<uint8_t>(value >> 24);
  out[1] = static_cast<uint8_t>(value >> 16);
  out[2] = static_cast<uint8_t>(value >> 8);
  out[3] = static_cast<uint8_t>(value);
}

int connect_socket(const std::string &host, const uint16_t port)
{
  const int fd = ::socket(AF_INET,SOCK_STREAM,0);
  if(fd < 0)
    fail("socket");
  const sockaddr_in peer = address(host,port);
  if(::connect(fd,reinterpret_cast<const sockaddr *>(&peer),sizeof(peer)) != 0)
    fail("connect");
  put_buffer(fd);
  nonblocking(fd);
  return fd;
}

void print_socket_options(const int fd)
{
  int send_buffer = 0;
  int receive_buffer = 0;
  int nodelay = 0;
  socklen_t size = sizeof(int);
  if(::getsockopt(fd,SOL_SOCKET,SO_SNDBUF,&send_buffer,&size) != 0 ||
     ::getsockopt(fd,SOL_SOCKET,SO_RCVBUF,&receive_buffer,&size) != 0 ||
     ::getsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&nodelay,&size) != 0)
    fail("getsockopt");
  std::cerr << "socket_options so_sndbuf=" << send_buffer << " so_rcvbuf=" << receive_buffer
            << " tcp_nodelay=" << nodelay << "\n";
}

[[noreturn]] void usage()
{
  throw std::runtime_error("usage: raw-echo-rtt server IP | client IP PORT RESPONSE_BYTES COUNT");
}

void server(const std::string &host)
{
  const int listener = ::socket(AF_INET,SOCK_STREAM,0);
  if(listener < 0)
    fail("listener socket");
  constexpr int one = 1;
  if(::setsockopt(listener,SOL_SOCKET,SO_REUSEADDR,&one,sizeof(one)) != 0)
    fail("SO_REUSEADDR");
  const sockaddr_in local = address(host,0);
  if(::bind(listener,reinterpret_cast<const sockaddr *>(&local),sizeof(local)) != 0)
    fail("bind");
  if(::listen(listener,64) != 0)
    fail("listen");
  sockaddr_in actual = {};
  socklen_t actual_size = sizeof(actual);
  if(::getsockname(listener,reinterpret_cast<sockaddr *>(&actual),&actual_size) != 0)
    fail("getsockname");
  std::cerr << "raw_echo_ready port=" << ntohs(actual.sin_port) << "\n";
  for(int connection_index = 0; connection_index < 2; ++connection_index)
  {
    const int fd = ::accept(listener,nullptr,nullptr);
    if(fd < 0)
      fail("accept");
    put_buffer(fd);
    nonblocking(fd);
    print_socket_options(fd);
    std::array<uint8_t,48> request = {};
    std::array<uint8_t,48> response = {};
    for(size_t i = 0; i < 65536; ++i)
    {
      constexpr size_t request_header_size = 32;
      constexpr size_t request_payload_size = 48-request_header_size;
      read_exact(fd,request.data(),request_header_size);
      const uint32_t response_size = be32(request.data());
      if(response_size != 32 && response_size != 48)
        throw std::runtime_error("raw probe received invalid response size");
      read_exact(fd,request.data()+request_header_size,request_payload_size);
      response.fill(0);
      put_be32(response.data(),response_size);
      write_exact(fd,response.data(),response_size);
    }
    if(::close(fd) != 0)
      fail("close accepted fd");
  }
  if(::close(listener) != 0)
    fail("close listener");
  std::cerr << "raw_echo_complete requests=131072\n";
}

void client(const std::string &host, const uint16_t port,
            const uint32_t response_size, const size_t count)
{
  const int fd = connect_socket(host,port);
  print_socket_options(fd);
  std::array<uint8_t,48> request = {};
  put_be32(request.data(),response_size);
  std::array<uint8_t,48> response = {};
  std::vector<uint64_t> latencies;
  latencies.reserve(count);
  for(size_t i = 0; i < count; ++i)
  {
    const auto begin = Clock::now();
    write_exact(fd,request.data(),request.size());
    read_exact(fd,response.data(),response_size);
    const auto end = Clock::now();
    if(be32(response.data()) != response_size)
      throw std::runtime_error("raw echo response size mismatch");
    latencies.push_back(static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::nanoseconds>(end-begin).count()));
  }
  std::sort(latencies.begin(),latencies.end());
  uint64_t total = 0;
  for(const uint64_t sample: latencies) total += sample;
  const double seconds = static_cast<double>(total)/1e9;
  std::cout << "requests,request_bytes,response_bytes,count,mean_ns,min_ns,max_ns,p50_ns,p99_ns,sum_seconds\n";
  std::cout << "raw_echo," << 48 << ',' << response_size << ',' << count << ','
            << static_cast<double>(total)/count << ',' << latencies.front() << ','
            << latencies.back() << ',' << latencies[count/2] << ','
            << latencies[(count*99)/100] << ',' << seconds << "\n";
  if(::close(fd) != 0)
    fail("close client fd");
}
}

int main(int argc, char **argv)
try
{
  if(argc == 3 && std::string(argv[1]) == "server")
    server(argv[2]);
  else if(argc == 6 && std::string(argv[1]) == "client")
  {
    const auto response_size = static_cast<uint32_t>(std::stoul(argv[4]));
    if(response_size != 32 && response_size != 48)
      throw std::runtime_error("response bytes must be 32 or 48");
    const auto count = std::stoull(argv[5]);
    if(count < 1000)
      throw std::runtime_error("count must be at least 1000");
    client(argv[2],static_cast<uint16_t>(std::stoul(argv[3])),response_size,count);
  }
  else
    usage();
  return 0;
}
catch(const std::exception &error)
{
  std::cerr << "raw-echo-rtt: " << error.what() << '\n';
  return 1;
}
