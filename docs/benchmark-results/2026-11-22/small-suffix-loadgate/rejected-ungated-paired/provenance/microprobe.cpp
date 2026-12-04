#include <cerrno>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <iomanip>
#include <iostream>
#include <limits>
#include <string>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#include <vector>

namespace {

constexpr std::uint64_t kMaxBlockBytes = 65536;
constexpr std::uint64_t kMaxIterations = 10000000;
constexpr std::uint64_t kNsPerSecond = 1000000000ULL;

// Timing: total_ns spans immediately before the first open through the final
// close. operation_ns covers only the requested mode-specific loop; its
// per-iteration and throughput derivatives never use total_ns. open_ns and
// close_ns are descriptor costs, and terminal_fsync_ns is append's final fsync.
// append-reopen checks append positioning only: it is not an atomic-concurrency
// or multiwriter-atomicity proof.

struct ScopedFd {
    int fd = -1;
    ~ScopedFd() {
        if (fd >= 0) {
            (void)::close(fd);
        }
    }
    ScopedFd() = default;
    ScopedFd(const ScopedFd&) = delete;
    ScopedFd& operator=(const ScopedFd&) = delete;
};

bool clock_now(std::uint64_t* value) {
    struct timespec ts;
    if (::clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        std::cerr << "microprobe: clock_gettime: " << std::strerror(errno) << '\n';
        return false;
    }
    *value = static_cast<std::uint64_t>(ts.tv_sec) * kNsPerSecond
        + static_cast<std::uint64_t>(ts.tv_nsec);
    return true;
}

bool parse_positive(const char* text, std::uint64_t maximum,
                    std::uint64_t* value) {
    if (text == nullptr || *text == '\0') {
        return false;
    }
    std::uint64_t parsed = 0;
    for (const unsigned char* p =
             reinterpret_cast<const unsigned char*>(text);
         *p != '\0'; ++p) {
        if (*p < static_cast<unsigned char>('0')
            || *p > static_cast<unsigned char>('9')) {
            return false;
        }
        const unsigned digit = static_cast<unsigned>(*p - '0');
        if (parsed > (maximum - digit) / 10) {
            return false;
        }
        parsed = parsed * 10 + digit;
    }
    if (parsed == 0) {
        return false;
    }
    *value = parsed;
    return true;
}

bool initial_file_size(const char* path, std::int64_t* size) {
    struct stat st;
    if (::stat(path, &st) != 0) {
        if (errno == ENOENT) {
            *size = 0;
            return true;
        }
        std::cerr << "microprobe: stat before measurement: "
                  << std::strerror(errno) << '\n';
        return false;
    }
    if (st.st_size < 0) {
        std::cerr << "microprobe: negative initial file size\n";
        return false;
    }
    *size = static_cast<std::int64_t>(st.st_size);
    return true;
}

bool final_file_size(const char* path, std::int64_t* size) {
    struct stat st;
    if (::stat(path, &st) != 0) {
        std::cerr << "microprobe: stat after measurement: "
                  << std::strerror(errno) << '\n';
        return false;
    }
    if (st.st_size < 0) {
        std::cerr << "microprobe: negative final file size\n";
        return false;
    }
    *size = static_cast<std::int64_t>(st.st_size);
    return true;
}

bool timed_open(const char* path, int flags, ScopedFd* descriptor,
                std::uint64_t* elapsed_ns) {
    std::uint64_t start;
    std::uint64_t end;
    if (!clock_now(&start)) {
        return false;
    }
    int fd;
    do {
        fd = ::open(path, flags, 0600);
    } while (fd < 0 && errno == EINTR);
    if (fd < 0) {
        std::cerr << "microprobe: open: " << std::strerror(errno) << '\n';
        return false;
    }
    descriptor->fd = fd;
    if (!clock_now(&end)) {
        return false;
    }
    *elapsed_ns = end - start;
    return true;
}

bool timed_close(ScopedFd* descriptor, std::uint64_t* elapsed_ns) {
    std::uint64_t start;
    std::uint64_t end;
    if (!clock_now(&start)) {
        return false;
    }
    const int fd = descriptor->fd;
    descriptor->fd = -1;
    // Linux close may release the descriptor even when it reports EINTR, so
    // never retry it.
    const int rc = ::close(fd);
    if (!clock_now(&end)) {
        return false;
    }
    *elapsed_ns = end - start;
    if (rc != 0) {
        std::cerr << "microprobe: close: " << std::strerror(errno) << '\n';
        return false;
    }
    return true;
}

bool write_full(int fd, const char* data, std::size_t size,
                std::uint64_t* write_calls) {
    std::size_t done = 0;
    while (done < size) {
        const ssize_t written = ::write(fd, data + done, size - done);
        if (written > 0) {
            ++*write_calls;
            done += static_cast<std::size_t>(written);
            continue;
        }
        if (written < 0 && errno == EINTR) {
            continue;
        }
        if (written == 0) {
            std::cerr << "microprobe: write made no progress\n";
        } else {
            std::cerr << "microprobe: write: " << std::strerror(errno) << '\n';
        }
        return false;
    }
    return true;
}

bool sync_fd(int fd) {
    int rc;
    do {
        rc = ::fsync(fd);
    } while (rc != 0 && errno == EINTR);
    if (rc != 0) {
        std::cerr << "microprobe: fsync: " << std::strerror(errno) << '\n';
        return false;
    }
    return true;
}

bool rusage_now(struct rusage* usage) {
    if (::getrusage(RUSAGE_SELF, usage) != 0) {
        std::cerr << "microprobe: getrusage: " << std::strerror(errno) << '\n';
        return false;
    }
    return true;
}

std::int64_t timeval_ns(const struct timeval& value) {
    return static_cast<std::int64_t>(value.tv_sec) * 1000000000LL
        + static_cast<std::int64_t>(value.tv_usec) * 1000LL;
}

std::uint64_t elapsed_usage_ns(const struct timeval& start,
                               const struct timeval& end) {
    const std::int64_t delta = timeval_ns(end) - timeval_ns(start);
    return delta > 0 ? static_cast<std::uint64_t>(delta) : 0;
}

}  // namespace

int main(int argc, char** argv) {
    if (argc != 5) {
        std::cerr << "usage: microprobe MODE FILE BLOCK_BYTES ITERATIONS\n";
        return EXIT_FAILURE;
    }

    const std::string mode(argv[1]);
    if (mode != "append" && mode != "append-reopen" && mode != "sync-write") {
        std::cerr << "microprobe: MODE must be append, append-reopen, or sync-write\n";
        return EXIT_FAILURE;
    }

    std::uint64_t block_bytes;
    std::uint64_t iterations;
    if (!parse_positive(argv[3], kMaxBlockBytes, &block_bytes)
        || !parse_positive(argv[4], kMaxIterations, &iterations)) {
        std::cerr << "microprobe: BLOCK_BYTES must be 1..65536 and ITERATIONS "
                     "must be 1..10000000 positive decimal integers\n";
        return EXIT_FAILURE;
    }

    const std::uint64_t operation_bytes = block_bytes * iterations;
    std::int64_t initial_bytes;
    if (!initial_file_size(argv[2], &initial_bytes)) {
        return EXIT_FAILURE;
    }
    if (mode != "sync-write"
        && static_cast<std::uint64_t>(initial_bytes)
            > std::numeric_limits<std::uint64_t>::max() - operation_bytes) {
        std::cerr << "microprobe: expected file size overflows uint64_t\n";
        return EXIT_FAILURE;
    }

    const std::vector<char> buffer(static_cast<std::size_t>(block_bytes), '\x5a');
    std::uint64_t write_calls = 0;
    std::uint64_t open_ns = 0;
    std::uint64_t close_ns = 0;
    std::uint64_t terminal_fsync_ns = 0;
    std::uint64_t operation_ns = 0;
    std::uint64_t total_ns = 0;
    struct rusage usage_start;
    struct rusage usage_end;

    if (!rusage_now(&usage_start)) {
        return EXIT_FAILURE;
    }

    std::uint64_t total_start;
    if (!clock_now(&total_start)) {
        return EXIT_FAILURE;
    }

    if (mode == "append") {
        ScopedFd descriptor;
        if (!timed_open(argv[2], O_WRONLY | O_CREAT | O_APPEND,
                        &descriptor, &open_ns)) {
            return EXIT_FAILURE;
        }

        std::uint64_t operation_start;
        std::uint64_t operation_end;
        if (!clock_now(&operation_start)) {
            return EXIT_FAILURE;
        }
        for (std::uint64_t i = 0; i < iterations; ++i) {
            if (!write_full(descriptor.fd, buffer.data(), buffer.size(),
                            &write_calls)) {
                return EXIT_FAILURE;
            }
        }
        if (!clock_now(&operation_end)) {
            return EXIT_FAILURE;
        }
        operation_ns = operation_end - operation_start;

        std::uint64_t fsync_start;
        std::uint64_t fsync_end;
        if (!clock_now(&fsync_start) || !sync_fd(descriptor.fd)
            || !clock_now(&fsync_end)) {
            return EXIT_FAILURE;
        }
        terminal_fsync_ns = fsync_end - fsync_start;
        if (!timed_close(&descriptor, &close_ns)) {
            return EXIT_FAILURE;
        }
    } else if (mode == "append-reopen") {
        const std::uint64_t operation_start = total_start;
        for (std::uint64_t i = 0; i < iterations; ++i) {
            ScopedFd descriptor;
            std::uint64_t one_open_ns;
            std::uint64_t one_close_ns;
            if (!timed_open(argv[2], O_WRONLY | O_CREAT | O_APPEND,
                            &descriptor, &one_open_ns)) {
                return EXIT_FAILURE;
            }
            open_ns += one_open_ns;
            if (!write_full(descriptor.fd, buffer.data(), buffer.size(),
                            &write_calls)) {
                return EXIT_FAILURE;
            }
            if (!timed_close(&descriptor, &one_close_ns)) {
                return EXIT_FAILURE;
            }
            close_ns += one_close_ns;
        }
        std::uint64_t operation_end;
        if (!clock_now(&operation_end)) {
            return EXIT_FAILURE;
        }
        operation_ns = operation_end - operation_start;
    } else {
        ScopedFd descriptor;
        if (!timed_open(argv[2], O_WRONLY | O_CREAT | O_TRUNC,
                        &descriptor, &open_ns)) {
            return EXIT_FAILURE;
        }
        std::uint64_t operation_start;
        std::uint64_t operation_end;
        if (!clock_now(&operation_start)) {
            return EXIT_FAILURE;
        }
        for (std::uint64_t i = 0; i < iterations; ++i) {
            if (!write_full(descriptor.fd, buffer.data(), buffer.size(),
                            &write_calls)
                || !sync_fd(descriptor.fd)) {
                return EXIT_FAILURE;
            }
        }
        if (!clock_now(&operation_end)) {
            return EXIT_FAILURE;
        }
        operation_ns = operation_end - operation_start;
        if (!timed_close(&descriptor, &close_ns)) {
            return EXIT_FAILURE;
        }
    }

    std::uint64_t total_end;
    if (!clock_now(&total_end) || !rusage_now(&usage_end)) {
        return EXIT_FAILURE;
    }
    total_ns = total_end - total_start;

    std::int64_t final_bytes;
    if (!final_file_size(argv[2], &final_bytes)) {
        return EXIT_FAILURE;
    }
    const std::uint64_t expected_u64 = mode == "sync-write"
        ? operation_bytes
        : static_cast<std::uint64_t>(initial_bytes) + operation_bytes;
    if (expected_u64 > static_cast<std::uint64_t>(
            std::numeric_limits<std::int64_t>::max())
        || final_bytes != static_cast<std::int64_t>(expected_u64)) {
        std::cerr << "microprobe: final size mismatch: expected "
                  << expected_u64 << ", observed " << final_bytes << '\n';
        return EXIT_FAILURE;
    }

    const long double ns_per_iteration = static_cast<long double>(operation_ns)
        / static_cast<long double>(iterations);
    const long double bytes_per_second = operation_ns == 0
        ? 0.0L
        : static_cast<long double>(operation_bytes)
            * static_cast<long double>(kNsPerSecond)
            / static_cast<long double>(operation_ns);

    std::cout << "RESULT mode=" << mode
              << " initial_bytes=" << initial_bytes
              << " final_bytes=" << final_bytes
              << " operation_bytes=" << operation_bytes
              << " write_calls=" << write_calls
              << " iterations=" << iterations
              << " block_bytes=" << block_bytes
              << " open_ns=" << open_ns
              << " close_ns=" << close_ns
              << " terminal_fsync_ns=" << terminal_fsync_ns
              << " operation_ns=" << operation_ns
              << " total_ns=" << total_ns
              << " rusage_user_ns="
              << elapsed_usage_ns(usage_start.ru_utime, usage_end.ru_utime)
              << " rusage_system_ns="
              << elapsed_usage_ns(usage_start.ru_stime, usage_end.ru_stime)
              << std::fixed << std::setprecision(3)
              << " operation_ns_per_iteration=" << ns_per_iteration
              << " operation_bytes_per_second=" << bytes_per_second
              << '\n';
    if (!std::cout) {
        std::cerr << "microprobe: failed to write RESULT\n";
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}
