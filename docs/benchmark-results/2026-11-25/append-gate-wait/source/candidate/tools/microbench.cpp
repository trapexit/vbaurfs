#include "common.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <exception>
#include <cstdio>
#include <thread>
#include <vector>
#include <sys/socket.h>
#include <unistd.h>

namespace vbaurfs
{
namespace
{
using Clock = std::chrono::steady_clock;
using Duration = std::chrono::duration<double>;
bool g_microbench_failed = false;

double
seconds_since(const Clock::time_point &start)
{
  return std::chrono::duration_cast<Duration>(Clock::now() - start).count();
}

void
print_benchmark_result(const char *name,
                       const double seconds,
                       const double completed_ops,
                       const double total_ops,
                       const bool ok)
{
  const double ops_per_sec = seconds > 0.0 ? completed_ops / seconds : 0.0;
  if(!ok)
    g_microbench_failed = true;
  std::printf("%s,%.9f,%.0f,%.6f,%.6f,%s\n",
              name,
              seconds,
              ops_per_sec,
              total_ops,
              completed_ops,
              ok ? "ok" : "failed");
}

void
bench_serialize_stat(const uint64_t iterations)
{
  struct stat st = {};
  st.st_ino = 12345;
  st.st_size = 4096;
  st.st_mode = 0100644;
  st.st_nlink = 1;
  st.st_uid = 1000;
  st.st_gid = 1000;
  st.st_atim.tv_sec = 1717238400;
  st.st_mtim.tv_sec = 1717238400;
  st.st_ctim.tv_sec = 1717238400;
  st.st_atim.tv_nsec = 0;
  st.st_mtim.tv_nsec = 0;
  st.st_ctim.tv_nsec = 0;
  st.st_blocks = 8;
  st.st_blksize = 4096;

  std::vector<uint8_t> buf;
  const auto start = Clock::now();
  for(uint64_t i = 0; i < iterations; ++i)
    {
      BufferWriter writer;
      serialize_stat(&writer,st);
      buf = writer.take();
      BufferReader reader(buf);
      auto st2 = deserialize_stat(&reader);
      (void)st2;
    }
  const double s = seconds_since(start);
  print_benchmark_result("serialize_stat_roundtrip",
                         s,
                         static_cast<double>(iterations),
                         static_cast<double>(iterations),
                         true);
}

void
bench_serialize_statvfs(const uint64_t iterations)
{
  struct statvfs st = {};
  st.f_bsize = 4096;
  st.f_frsize = 4096;
  st.f_blocks = 1000000;
  st.f_bfree = 500000;
  st.f_bavail = 500000;
  st.f_files = 100000;
  st.f_ffree = 50000;
  st.f_favail = 50000;
  st.f_namemax = 255;

  std::vector<uint8_t> buf;
  const auto start = Clock::now();
  for(uint64_t i = 0; i < iterations; ++i)
    {
      BufferWriter writer;
      serialize_statvfs(&writer,st);
      buf = writer.take();
      BufferReader reader(buf);
      auto st2 = deserialize_statvfs(&reader);
      (void)st2;
    }
  const double s = seconds_since(start);
  print_benchmark_result("serialize_statvfs_roundtrip",
                         s,
                         static_cast<double>(iterations),
                         static_cast<double>(iterations),
                         true);
}

void
bench_serialize_statx(const uint64_t iterations)
{
  StatxData st = {};
  st.mask = 0x7ff;
  st.blksize = 4096;
  st.attributes = 0;
  st.nlink = 1;
  st.uid = 1000;
  st.gid = 1000;
  st.mode = 0100644;
  st.ino = 12345;
  st.size = 4096;
  st.blocks = 8;
  st.attributes_mask = 0;
  st.atime.tv_sec = 1717238400;
  st.atime.tv_nsec = 0;
  st.btime.tv_sec = 1717238400;
  st.btime.tv_nsec = 0;
  st.ctime.tv_sec = 1717238400;
  st.ctime.tv_nsec = 0;
  st.mtime.tv_sec = 1717238400;
  st.mtime.tv_nsec = 0;
  st.rdev_major = 0;
  st.rdev_minor = 0;
  st.dev_major = 0;
  st.dev_minor = 0;

  std::vector<uint8_t> buf;
  const auto start = Clock::now();
  for(uint64_t i = 0; i < iterations; ++i)
    {
      BufferWriter writer;
      serialize_statx(&writer,st);
      buf = writer.take();
      BufferReader reader(buf);
      auto st2 = deserialize_statx(&reader);
      (void)st2;
    }
  const double s = seconds_since(start);
  print_benchmark_result("serialize_statx_roundtrip",
                         s,
                         static_cast<double>(iterations),
                         static_cast<double>(iterations),
                         true);
}

void
bench_resolve_export_path(const uint64_t iterations)
{
  const std::string export_root = "/exports/data";
  const std::string_view remote_path = "/dir1/dir2/file.txt";
  std::string out;
  out.reserve(256);

  const auto start = Clock::now();
  for(uint64_t i = 0; i < iterations; ++i)
    {
      resolve_export_path_into(&out,export_root,remote_path);
    }
  const double s = seconds_since(start);
  print_benchmark_result("resolve_export_path",
                         s,
                         static_cast<double>(iterations),
                         static_cast<double>(iterations),
                         true);
}

void
bench_buffer_writer_reader(const uint64_t iterations)
{
  const char text[] = "/path/to/some/file/name.txt";
  const size_t text_len = sizeof(text) - 1;

  std::vector<uint8_t> buf;
  const auto start = Clock::now();
  for(uint64_t i = 0; i < iterations; ++i)
    {
      BufferWriter writer;
      writer.string(text,text_len);
      writer.u64(0xDEADBEEFCAFEBABEULL);
      writer.u32(0x12345678U);
      buf = writer.take();
      BufferReader reader(buf);
      auto sv = reader.string_view();
      (void)sv;
      auto v64 = reader.u64();
      (void)v64;
      auto v32 = reader.u32();
      (void)v32;
    }
  const double s = seconds_since(start);
  print_benchmark_result("buffer_writer_reader_string+ints",
                         s,
                         static_cast<double>(iterations),
                         static_cast<double>(iterations),
                         true);
}

// Minimal server thread that reads requests and sends matching responses.
// Enough to keep the connection pool from deadlocking.
void
server_thread_fn(int fd)
{
    for(;;)
        {
          uint8_t header[32];
          ssize_t r = ::recv(fd,header,sizeof(header),MSG_WAITALL);
          if(r != static_cast<ssize_t>(sizeof(header)))
            break;
          const uint32_t payload_size = read_be32(header + 20);
          if(payload_size > 0)
            {
              constexpr size_t kChunk = 64 * 1024;
              std::array<uint8_t,kChunk> discard;
              size_t remaining = payload_size;
              while(remaining > 0)
                {
                  const size_t n = std::min(remaining,discard.size());
                  r = ::recv(fd,discard.data(),n,MSG_WAITALL);
                  if(r != static_cast<ssize_t>(n))
                    break;
                  remaining -= n;
                }
              if(remaining > 0)
                break;
            }
          // Echo back: same header but swap to response (keep request_id, opcode, status=0)
          r = ::send(fd,header,sizeof(header),MSG_NOSIGNAL);
          if(r != static_cast<ssize_t>(sizeof(header)))
            break;
        }
  ::close(fd);
}

void
bench_send_recv_header_roundtrip(const uint64_t iterations)
{
  int pair[2];
  if(::socketpair(AF_UNIX,SOCK_STREAM,0,pair) != 0)
    {
      std::perror("socketpair");
      print_benchmark_result("send_recv_header_roundtrip",
                             0.0,
                             0.0,
                             static_cast<double>(iterations),
                             false);
      return;
    }

  std::thread server_thread(server_thread_fn,pair[1]);

  // Measures the raw wire-format round-trip over a socketpair; this
  // deliberately does not exercise ConnectionPool.
  int client_fd = pair[0];

  BufferedSocketReader reader(client_fd);
  uint64_t completed = 0;
  bool ok = true;
  const auto start = Clock::now();
  try
    {
      for(uint64_t i = 0; i < iterations; ++i)
        {
          std::vector<uint8_t> payload = {1,2,3,4,5,6,7,8};
          send_message(client_fd,i,Opcode::GetAttr,0,payload,nullptr,0,{});
          MessageHeader hdr;
          ok = recv_message_header(reader,&hdr);
          if(!ok)
            {
              std::fprintf(stderr,"recv_message_header failed at iteration %llu\n",
                           static_cast<unsigned long long>(i));
              break;
            }
          ++completed;
        }
    }
  catch(const std::exception &error)
    {
      ok = false;
      std::fprintf(stderr,
                   "send_recv_header_roundtrip failed after %llu/%llu ops: %s\n",
                   static_cast<unsigned long long>(completed),
                   static_cast<unsigned long long>(iterations),
                   error.what());
    }
  const double s = seconds_since(start);
  print_benchmark_result("send_recv_header_roundtrip",
                         s,
                         static_cast<double>(completed),
                         static_cast<double>(iterations),
                         ok);

  ::shutdown(client_fd,SHUT_RDWR);
  ::close(client_fd);
  server_thread.join();
}

void
bench_send_messages_batch(const uint64_t iterations, const size_t batch_size)
{
  char benchmark_name[64];
  std::snprintf(benchmark_name,sizeof(benchmark_name),"send_messages_batch_%zu",batch_size);
  const double total_messages = static_cast<double>(iterations) * static_cast<double>(batch_size);

  int pair[2];
  if(::socketpair(AF_UNIX,SOCK_STREAM,0,pair) != 0)
    {
      std::perror("socketpair");
      print_benchmark_result(benchmark_name,0.0,0.0,total_messages,false);
      return;
    }

  std::thread server_thread(server_thread_fn,pair[1]);
  int client_fd = pair[0];

  std::vector<OutboundMessageView> views;
  views.reserve(batch_size);
  const std::vector<uint8_t> payload{1,2,3,4};

  // CT-011 / PR-062: construct the reader outside the timed region -
  // construction is setup, not measured work.
  BufferedSocketReader reader(client_fd);
  uint64_t completed = 0;
  bool ok = true;
  const auto start = Clock::now();
  try
    {
      for(uint64_t i = 0; i < iterations; ++i)
        {
          views.clear();
          for(size_t b = 0; b < batch_size; ++b)
            {
              views.push_back(OutboundMessageView{
                i * batch_size + b,
                Opcode::GetAttr,
                0,
                payload.data(),
                payload.size(),
                {},
              });
            }
          send_messages(client_fd,views);
          for(size_t b = 0; b < batch_size; ++b)
            {
              MessageHeader hdr;
              ok = recv_message_header(reader,&hdr);
              if(!ok)
                {
                  std::fprintf(stderr,"recv_message_header batch failed\n");
                  break;
                }
              ++completed;
            }
          if(!ok)
            break;
        }
    }
  catch(const std::exception &error)
    {
      ok = false;
      std::fprintf(stderr,
                   "%s failed after %llu/%.0f ops: %s\n",
                   benchmark_name,
                   static_cast<unsigned long long>(completed),
                   total_messages,
                   error.what());
    }
  const double s = seconds_since(start);
  print_benchmark_result(benchmark_name,
                         s,
                         static_cast<double>(completed),
                         total_messages,
                         ok);

  ::shutdown(client_fd,SHUT_RDWR);
  ::close(client_fd);
  server_thread.join();
}

bool
run_all_benchmarks()
{
  std::printf("benchmark,seconds,ops_per_sec,total_ops,completed_ops,status\n");
  bench_serialize_stat(10000000ULL);
  bench_serialize_statvfs(10000000ULL);
  bench_serialize_statx(10000000ULL);
  bench_resolve_export_path(10000000ULL);
  bench_buffer_writer_reader(10000000ULL);
  bench_send_recv_header_roundtrip(500000ULL);
  bench_send_messages_batch(50000ULL,8);
  bench_send_messages_batch(20000ULL,32);
  return !g_microbench_failed;
}
}
}

int
main(int /*argc*/,char ** /*argv*/)
{
  return vbaurfs::run_all_benchmarks() ? 0 : 1;
}
