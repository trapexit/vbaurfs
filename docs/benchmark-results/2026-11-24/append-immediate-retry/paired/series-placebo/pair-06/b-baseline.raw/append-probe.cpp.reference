#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstring>
#include <exception>
#include <fcntl.h>
#include <iomanip>
#include <iostream>
#include <mutex>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {
constexpr std::size_t kRecordSize = 16384;
constexpr std::size_t kHeaderSize = 24;
constexpr uint64_t kMagic = 0x5642415552505041ULL;

struct StartGate {
  std::mutex mutex;
  std::condition_variable cv;
  unsigned ready = 0;
  bool open_failed = false;
  bool go = false;
};

struct WorkerError {
  std::mutex mutex;
  std::exception_ptr error;
};

uint64_t at_u64(const std::array<unsigned char, kRecordSize> &record,
                std::size_t offset) {
  uint64_t value;
  std::memcpy(&value, record.data() + offset, sizeof(value));
  return value;
}

void put_u64(std::array<unsigned char, kRecordSize> &record,
             std::size_t offset, uint64_t value) {
  std::memcpy(record.data() + offset, &value, sizeof(value));
}

int open_existing(const std::string &path) {
  const int fd = ::open(path.c_str(), O_WRONLY | O_APPEND);
  if(fd < 0) throw std::runtime_error("open " + path + ": " + std::strerror(errno));
  return fd;
}

void write_record(int fd, uint64_t writer, uint64_t sequence) {
  std::array<unsigned char, kRecordSize> record{};
  const unsigned char marker = static_cast<unsigned char>(0x41 + writer);
  std::fill(record.begin() + kHeaderSize, record.end(), marker);
  put_u64(record, 0, kMagic);
  put_u64(record, 8, writer);
  put_u64(record, 16, sequence);
  const unsigned char *cursor = record.data();
  std::size_t remaining = record.size();
  while(remaining != 0) {
    const ssize_t wrote = ::write(fd, cursor, remaining);
    if(wrote < 0 && errno == EINTR) continue;
    if(wrote < 0) throw std::runtime_error("write: " + std::string(std::strerror(errno)));
    if(wrote == 0) throw std::runtime_error("write returned zero");
    cursor += wrote;
    remaining -= static_cast<std::size_t>(wrote);
  }
}

void verify_file(const std::string &path, uint64_t records_per_writer,
                 unsigned writer_mask) {
  if(writer_mask < 1 || writer_mask > 3)
    throw std::runtime_error("unsupported verification writer mask");
  const unsigned writer_count = (writer_mask & 1U ? 1U : 0U) + (writer_mask & 2U ? 1U : 0U);
  const int fd = ::open(path.c_str(), O_RDONLY);
  if(fd < 0) throw std::runtime_error("verification open " + path + ": " + std::strerror(errno));
  const struct stat stat = [&]() {
    struct stat result{};
    if(::fstat(fd, &result) != 0) throw std::runtime_error("verification stat: " + std::string(std::strerror(errno)));
    const off_t expected = static_cast<off_t>(records_per_writer * writer_count * kRecordSize);
    if(result.st_size != expected)
      throw std::runtime_error("record count/size mismatch for " + path + ": expected " +
                               std::to_string(expected) + ", observed " + std::to_string(result.st_size));
    return result;
  }();
  (void)stat;
  std::array<uint64_t, 2> next{};
  std::array<unsigned char, kRecordSize> record{};
  for(uint64_t index = 0; index < records_per_writer * writer_count; ++index) {
    auto *cursor = record.data();
    std::size_t remaining = record.size();
    while(remaining != 0) {
      const ssize_t got = ::read(fd, cursor, remaining);
      if(got < 0 && errno == EINTR) continue;
      if(got < 0) throw std::runtime_error("verification read: " + std::string(std::strerror(errno)));
      if(got == 0) throw std::runtime_error("unexpected verification EOF");
      cursor += got;
      remaining -= static_cast<std::size_t>(got);
    }
    if(at_u64(record, 0) != kMagic) throw std::runtime_error("record magic mismatch at " + std::to_string(index));
    const uint64_t writer = at_u64(record, 8);
    const uint64_t sequence = at_u64(record, 16);
    if(writer >= next.size() || (writer_mask & (1U << writer)) == 0)
      throw std::runtime_error("writer id mismatch at " + std::to_string(index) + " in " + path);
    if(sequence != next[writer]) throw std::runtime_error("per-writer sequence mismatch at " + std::to_string(index));
    const unsigned char marker = static_cast<unsigned char>(0x41 + writer);
    const unsigned char expected[1] = {marker};
    for(std::size_t pos = kHeaderSize; pos < record.size(); ++pos) {
      if(std::memcmp(record.data() + pos, expected, 1) != 0)
        throw std::runtime_error("payload byte mismatch at record " + std::to_string(index) + ", offset " + std::to_string(pos));
    }
    ++next[writer];
  }
  unsigned char trailing = 0;
  if(::read(fd, &trailing, 1) != 0) throw std::runtime_error("trailing data after expected records");
  if(::close(fd) != 0) throw std::runtime_error("verification close: " + std::string(std::strerror(errno)));
}

uint64_t run(const std::string &mount_a, const std::string &mount_b,
             const std::string &filename, uint64_t records, const std::string &mode,
             bool keep) {
  if(mode != "single" && mode != "shared" && mode != "separate")
    throw std::runtime_error("mode must be single, shared, or separate");
  if(records == 0) throw std::runtime_error("record count must be positive");
  const unsigned workers = mode == "single" ? 1U : 2U;
  const std::string path_a = mount_a + "/" + filename;
  const std::string path_b = mount_b + "/" + (mode == "separate" ? filename + ".other" : filename);
  const int create_fd = ::open(path_a.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0600);
  if(create_fd < 0) throw std::runtime_error("create " + path_a + ": " + std::strerror(errno));
  if(::close(create_fd) != 0) throw std::runtime_error("initial close: " + std::string(std::strerror(errno)));
  if(mode == "separate") {
    const int other = ::open(path_b.c_str(), O_WRONLY | O_CREAT | O_EXCL, 0600);
    if(other < 0) throw std::runtime_error("create " + path_b + ": " + std::strerror(errno));
    if(::close(other) != 0) throw std::runtime_error("initial other close: " + std::string(std::strerror(errno)));
  }

  StartGate start;
  WorkerError failure;
  std::vector<std::thread> threads;
  for(unsigned writer = 0; writer < workers; ++writer) {
    const std::string path = writer == 0 ? path_a : path_b;
    threads.emplace_back([&, writer, path]() {
      bool announced = false;
      try {
        const int fd = open_existing(path);
        try {
          {
            std::unique_lock<std::mutex> lock(start.mutex);
            ++start.ready;
            announced = true;
            start.cv.notify_all();
            start.cv.wait(lock, [&]() { return start.go; });
          }
          for(uint64_t sequence = 0; sequence < records; ++sequence) write_record(fd, writer, sequence);
        } catch(...) {
          std::lock_guard<std::mutex> lock(failure.mutex);
          if(!failure.error) failure.error = std::current_exception();
          ::close(fd);
          return;
        }
        if(::close(fd) != 0) throw std::runtime_error("worker close: " + std::string(std::strerror(errno)));
      } catch(...) {
        {
          std::lock_guard<std::mutex> lock(failure.mutex);
          if(!failure.error) failure.error = std::current_exception();
        }
        std::lock_guard<std::mutex> lock(start.mutex);
        if(!announced) ++start.ready;
        start.open_failed = true;
        start.cv.notify_all();
      }
    });
  }
  const auto begin = std::chrono::steady_clock::now();
  {
    std::unique_lock<std::mutex> lock(start.mutex);
    start.cv.wait(lock, [&]() { return start.ready == workers; });
    start.go = true;
    start.cv.notify_all();
  }
  for(auto &thread : threads) thread.join();
  const auto end = std::chrono::steady_clock::now();
  {
    std::lock_guard<std::mutex> lock(failure.mutex);
    if(failure.error) std::rethrow_exception(failure.error);
  }
  if(start.open_failed) throw std::runtime_error("an append worker failed to open");
  const uint64_t wall_ns = static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(end - begin).count());
  const double bytes = static_cast<double>(records * workers * kRecordSize);
  std::cout << "{\"mode\":\"" << mode << "\",\"writers\":" << workers
            << ",\"records_per_writer\":" << records
            << ",\"wall_ns\":" << wall_ns
            << ",\"mib_per_second\":" << std::fixed << std::setprecision(6)
            << ((bytes / (1024.0 * 1024.0)) * (1000000000.0 / static_cast<double>(wall_ns))) << "}" << std::endl;
  verify_file(path_a, records, mode == "shared" ? 3U : 1U);
  if(mode == "separate") verify_file(path_b, records, 2U);
  if(!keep) {
    if(::unlink(path_a.c_str()) != 0) throw std::runtime_error("unlink " + path_a + ": " + std::string(std::strerror(errno)));
    if(mode == "separate" && ::unlink(path_b.c_str()) != 0) throw std::runtime_error("unlink " + path_b + ": " + std::string(std::strerror(errno)));
  }
  return wall_ns;
}
}

int main(int argc, char **argv) {
  try {
    if(argc == 5 && std::string(argv[1]) == "--verify") {
      const std::string selection = argv[4];
      const unsigned mask = selection == "both" ? 3U : selection == "writer0" ? 1U : selection == "writer1" ? 2U : 0U;
      verify_file(argv[2], std::stoull(argv[3]), mask);
      std::cout << "VERIFY_OK " << argv[2] << std::endl;
      return 0;
    }
    if((argc == 7 || argc == 8) && std::string(argv[1]) == "--run") {
      if(argc == 8 && std::string(argv[7]) != "--keep") throw std::runtime_error("the only optional run flag is --keep");
      run(argv[2], argv[3], argv[4], std::stoull(argv[5]), argv[6], argc == 8);
      return 0;
    }
    std::cerr << "usage: append-probe --run MOUNT_A MOUNT_B FILENAME RECORDS MODE [--keep]\n"
              << "       append-probe --verify FILE RECORDS_PER_WRITER {both,writer0,writer1}\n";
    return 2;
  } catch(const std::exception &error) {
    std::cerr << "PROBE_ERROR " << error.what() << std::endl;
    return 1;
  }
}
