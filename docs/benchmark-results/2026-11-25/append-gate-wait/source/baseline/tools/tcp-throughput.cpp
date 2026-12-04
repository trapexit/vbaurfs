#include <arpa/inet.h>
#include <endian.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <signal.h>
#include <sys/socket.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <thread>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

namespace
{
constexpr uint32_t kMagic = 0x54435042U;
constexpr uint32_t kModeUpload = 1;
constexpr uint32_t kModeDownload = 2;
constexpr size_t kHeaderSize = 16;
constexpr size_t kDefaultChunkSize = 1024U * 1024U;

struct Endpoint
{
  std::string host;
  std::string port;
};

[[noreturn]]
void throw_errno(const std::string &message)
{
  throw std::system_error(errno,std::generic_category(),message);
}

void store_be32(uint8_t *out, const uint32_t value)
{
  const uint32_t encoded = htobe32(value);
  std::memcpy(out,&encoded,sizeof(encoded));
}

void store_be64(uint8_t *out, const uint64_t value)
{
  const uint64_t encoded = htobe64(value);
  std::memcpy(out,&encoded,sizeof(encoded));
}

uint32_t read_be32(const uint8_t *data)
{
  uint32_t value = 0;
  std::memcpy(&value,data,sizeof(value));
  return be32toh(value);
}

uint64_t read_be64(const uint8_t *data)
{
  uint64_t value = 0;
  std::memcpy(&value,data,sizeof(value));
  return be64toh(value);
}

Endpoint parse_endpoint(const std::string &value)
{
  const size_t colon = value.rfind(':');
  if((colon == std::string::npos) || (colon == 0) || ((colon + 1) >= value.size()))
    throw std::invalid_argument("endpoint must be HOST:PORT");
  return Endpoint{value.substr(0,colon),value.substr(colon + 1)};
}

const char *
require_value(char **argv, const int argc, int &i)
{
  if((i + 1) >= argc)
    throw std::invalid_argument(std::string(argv[i]) + " requires a value");
  return argv[++i];
}

uint64_t parse_u64(const std::string &value, const char *name)
{
  char *end = nullptr;
  errno = 0;
  const unsigned long long parsed = std::strtoull(value.c_str(),&end,10);
  if((errno != 0) || (end == value.c_str()) || (*end != '\0'))
    throw std::invalid_argument(std::string("invalid ") + name + ": " + value);
  return static_cast<uint64_t>(parsed);
}

void tune_socket(const int fd)
{
  const int one = 1;
  const int buffer_size = 4 * 1024 * 1024;

  (void)::setsockopt(fd,IPPROTO_TCP,TCP_NODELAY,&one,sizeof(one));
  (void)::setsockopt(fd,SOL_SOCKET,SO_SNDBUF,&buffer_size,sizeof(buffer_size));
  (void)::setsockopt(fd,SOL_SOCKET,SO_RCVBUF,&buffer_size,sizeof(buffer_size));
}

bool read_exact(const int fd, void *data, const size_t size)
{
  auto *ptr = static_cast<uint8_t *>(data);
  size_t done = 0;

  while(done < size)
    {
      const ssize_t rv = ::read(fd,ptr + done,size - done);
      if(rv == 0)
        return false;
      if(rv < 0)
        {
          if(errno == EINTR)
            continue;
          throw_errno("read");
        }
      done += static_cast<size_t>(rv);
    }
  return true;
}

void write_exact(const int fd, const void *data, const size_t size)
{
  const auto *ptr = static_cast<const uint8_t *>(data);
  size_t done = 0;

  while(done < size)
    {
      const ssize_t rv = ::write(fd,ptr + done,size - done);
      if(rv == 0)
        throw std::runtime_error("short write");
      if(rv < 0)
        {
          if(errno == EINTR)
            continue;
          throw_errno("write");
        }
      done += static_cast<size_t>(rv);
    }
}

int connect_tcp(const Endpoint &endpoint)
{
  addrinfo hints = {};
  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;

  addrinfo *results = nullptr;
  const int gai = ::getaddrinfo(endpoint.host.c_str(),endpoint.port.c_str(),&hints,&results);
  if(gai != 0)
    throw std::runtime_error(std::string("getaddrinfo: ") + ::gai_strerror(gai));

  int fd = -1;
  for(addrinfo *ai = results; ai != nullptr; ai = ai->ai_next)
    {
      fd = ::socket(ai->ai_family,ai->ai_socktype,ai->ai_protocol);
      if(fd < 0)
        continue;
      tune_socket(fd);
      if(::connect(fd,ai->ai_addr,ai->ai_addrlen) == 0)
        break;
      ::close(fd);
      fd = -1;
    }
  ::freeaddrinfo(results);

  if(fd < 0)
    throw_errno("connect");
  return fd;
}

int listen_tcp(const Endpoint &endpoint)
{
  addrinfo hints = {};
  hints.ai_family = AF_UNSPEC;
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_flags = AI_PASSIVE;

  addrinfo *results = nullptr;
  const int gai = ::getaddrinfo(endpoint.host.c_str(),endpoint.port.c_str(),&hints,&results);
  if(gai != 0)
    throw std::runtime_error(std::string("getaddrinfo: ") + ::gai_strerror(gai));

  int fd = -1;
  for(addrinfo *ai = results; ai != nullptr; ai = ai->ai_next)
    {
      fd = ::socket(ai->ai_family,ai->ai_socktype,ai->ai_protocol);
      if(fd < 0)
        continue;

      const int one = 1;
      (void)::setsockopt(fd,SOL_SOCKET,SO_REUSEADDR,&one,sizeof(one));
      tune_socket(fd);
      if((::bind(fd,ai->ai_addr,ai->ai_addrlen) == 0) && (::listen(fd,16) == 0))
        break;
      ::close(fd);
      fd = -1;
    }
  ::freeaddrinfo(results);

  if(fd < 0)
    throw_errno("listen");
  return fd;
}

void encode_header(uint8_t *header, const uint32_t mode, const uint64_t bytes)
{
  store_be32(header,kMagic);
  store_be32(header + 4,mode);
  store_be64(header + 8,bytes);
}

void decode_header(const uint8_t *header, uint32_t *mode, uint64_t *bytes)
{
  if(read_be32(header) != kMagic)
    throw std::runtime_error("bad client magic");
  *mode = read_be32(header + 4);
  *bytes = read_be64(header + 8);
}

void transfer_read(const int fd, uint64_t bytes, std::vector<uint8_t> *buffer)
{
  while(bytes > 0)
    {
      const size_t chunk = static_cast<size_t>(std::min<uint64_t>(bytes,buffer->size()));
      if(!read_exact(fd,buffer->data(),chunk))
        throw std::runtime_error("connection closed during transfer");
      bytes -= chunk;
    }
}

void transfer_write(const int fd, uint64_t bytes, const std::vector<uint8_t> &buffer)
{
  while(bytes > 0)
    {
      const size_t chunk = static_cast<size_t>(std::min<uint64_t>(bytes,buffer.size()));
      write_exact(fd,buffer.data(),chunk);
      bytes -= chunk;
    }
}

void handle_client(const int fd, const size_t chunk_size)
{
  std::vector<uint8_t> buffer(chunk_size,0x5a);
  uint8_t header[kHeaderSize] = {};
  uint32_t mode = 0;
  uint64_t bytes = 0;

  if(!read_exact(fd,header,sizeof(header)))
    return;
  decode_header(header,&mode,&bytes);

  if(mode == kModeUpload)
    {
      transfer_read(fd,bytes,&buffer);
      uint8_t ack[sizeof(uint64_t)] = {};
      store_be64(ack,bytes);
      write_exact(fd,ack,sizeof(ack));
      return;
    }

  if(mode == kModeDownload)
    {
      transfer_write(fd,bytes,buffer);
      return;
    }

  throw std::runtime_error("unknown transfer mode");
}

int run_server(const Endpoint &endpoint, const size_t chunk_size)
{
  const int listen_fd = listen_tcp(endpoint);

  std::fprintf(stderr,"tcp-throughput server listening on %s:%s\n",
               endpoint.host.c_str(),
               endpoint.port.c_str());
  for(;;)
    {
      const int fd = ::accept(listen_fd,nullptr,nullptr);
      if(fd < 0)
        {
          if(errno == EINTR)
            continue;
          // CT-010 / PR-059: transient accept failures must not terminate a
          // long-running server. Mirrors the production policy in server.cpp
          // exactly: EMFILE, ENFILE, ENOMEM, ECONNABORTED, EPROTO, EPERM ->
          // brief sleep, continue. Permanent errors still throw.
          if(errno == EMFILE || errno == ENFILE || errno == ENOMEM ||
             errno == ECONNABORTED || errno == EPROTO || errno == EPERM)
            {
              std::this_thread::sleep_for(std::chrono::milliseconds(10));
              continue;
            }
          throw_errno("accept");
        }
      try
        {
          tune_socket(fd);
          handle_client(fd,chunk_size);
        }
      catch(const std::exception &error)
        {
          std::fprintf(stderr,"client failed: %s\n",error.what());
        }
      ::close(fd);
    }
}

int run_client(const Endpoint &endpoint,
               const uint32_t mode,
               const uint64_t bytes,
               const size_t chunk_size)
{
  const int fd = connect_tcp(endpoint);
  std::vector<uint8_t> buffer(chunk_size,0xa5);
  uint8_t header[kHeaderSize] = {};

  encode_header(header,mode,bytes);
  write_exact(fd,header,sizeof(header));

  const auto start = std::chrono::steady_clock::now();
  if(mode == kModeUpload)
    {
      transfer_write(fd,bytes,buffer);
      uint8_t ack[sizeof(uint64_t)] = {};
      if(!read_exact(fd,ack,sizeof(ack)))
        throw std::runtime_error("missing upload ack");
      if(read_be64(ack) != bytes)
        throw std::runtime_error("bad upload ack");
    }
  else
    {
      transfer_read(fd,bytes,&buffer);
    }
  const auto end = std::chrono::steady_clock::now();
  ::close(fd);

  const double seconds =
    std::chrono::duration_cast<std::chrono::duration<double>>(end - start).count();
  const double mib_per_second = seconds > 0.0 ? (static_cast<double>(bytes) / 1048576.0) / seconds : 0.0;
  std::printf("mode,bytes,seconds,mib_per_second\n");
  std::printf("%s,%llu,%.6f,%.3f\n",
              mode == kModeUpload ? "upload" : "download",
              static_cast<unsigned long long>(bytes),
              seconds,
              mib_per_second);
  return 0;
}

void usage(const char *argv0)
{
  std::fprintf(stderr,
               "Usage:\n"
               "  %s --server --listen HOST:PORT [--chunk BYTES]\n"
               "  %s --client --connect HOST:PORT --mode upload|download (--bytes BYTES|--mib MIB) [--chunk BYTES]\n"
               "\n"
               "options:\n"
               "  --bytes BYTES   transfer size in bytes for client mode\n"
               "  --mib MIB       transfer size in MiB for client mode\n"
               "  --chunk BYTES   read/write chunk size (default 1048576)\n",
               argv0,
               argv0);
}
}

int main(int argc, char **argv)
{
  bool server = false;
  bool client = false;
  std::string endpoint_value;
  std::string mode_value;
  uint64_t bytes = 0;
  size_t chunk_size = kDefaultChunkSize;

  for(int i = 1; i < argc; ++i)
    {
      const std::string arg(argv[i]);
      if(arg == "--server")
        server = true;
      else if(arg == "--client")
        client = true;
      else if((arg == "--listen") || (arg == "--connect"))
        endpoint_value = require_value(argv,argc,i);
      else if(arg == "--mode")
        mode_value = require_value(argv,argc,i);
      else if(arg == "--bytes")
        bytes = parse_u64(require_value(argv,argc,i),"byte count");
      else if(arg == "--mib")
        {
          const uint64_t mib = parse_u64(require_value(argv,argc,i),"MiB count");
          if(mib > (std::numeric_limits<uint64_t>::max() / 1048576ULL))
            throw std::invalid_argument("MiB count is too large");
          bytes = mib * 1048576ULL;
        }
      else if(arg == "--chunk")
        {
          const uint64_t parsed = parse_u64(require_value(argv,argc,i),"chunk size");
          if((parsed == 0) || (parsed > std::numeric_limits<size_t>::max()))
            throw std::invalid_argument("invalid chunk size");
          chunk_size = static_cast<size_t>(parsed);
        }
      else if((arg == "-h") || (arg == "--help"))
        {
          usage(argv[0]);
          return 0;
        }
      else
        throw std::invalid_argument("unknown argument: " + arg);
    }

  try
    {
      ::signal(SIGPIPE,SIG_IGN);
      if(server == client)
        throw std::invalid_argument("choose exactly one of --server or --client");
      if(endpoint_value.empty())
        throw std::invalid_argument("endpoint is required");

      const Endpoint endpoint = parse_endpoint(endpoint_value);
      if(server)
        return run_server(endpoint,chunk_size);

      if(bytes == 0)
        throw std::invalid_argument("--bytes or --mib is required for client mode");
      if(mode_value == "upload")
        return run_client(endpoint,kModeUpload,bytes,chunk_size);
      if(mode_value == "download")
        return run_client(endpoint,kModeDownload,bytes,chunk_size);
      throw std::invalid_argument("--mode must be upload or download");
    }
  catch(const std::exception &error)
    {
      std::fprintf(stderr,"tcp-throughput: %s\n",error.what());
      usage(argv[0]);
      return 2;
    }
}
