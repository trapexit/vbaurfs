/*
  SPDX-License-Identifier: GPL-3.0-only

  Copyright (c) 2026, Antonio SJ Musumeci <trapexit@spawn.link>

  This program is free software: you can redistribute it and/or modify it
  under the terms of the GNU General Public License as published by the
  Free Software Foundation, version 3 of the License.

  This program is distributed in the hope that it will be useful, but
  WITHOUT ANY WARRANTY; without even the implied warranty of
  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU General
  Public License for more details.

  You should have received a copy of the GNU General Public License along
  with this program. If not, see <https://www.gnu.org/licenses/>.
*/

#include "metrics.hpp"
#include "common.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <sys/resource.h>
#include <unistd.h>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <limits>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

namespace vbaurfs
{
namespace
{
constexpr size_t kMetricShardCount = 32;
constexpr size_t kOpcodeMetricNameSlots = static_cast<size_t>(Opcode::_Count);

struct CounterSnapshot
{
  std::string name;
  uint64_t value;
};

struct SummarySnapshot
{
  std::string name;
  uint64_t count;
  uint64_t total;
  uint64_t min;
  uint64_t max;
};

struct RegisteredCounter
{
  explicit
RegisteredCounter(std::string _name)
    : name(std::move(_name)),
      value(0)
  {}

  std::string name;
  std::atomic<uint64_t> value;
};

struct RegisteredSummary
{
  explicit
RegisteredSummary(std::string _name)
    : name(std::move(_name))
  {}

  // Lock-free observe(): every hot summary (server.dispatch.<OP>.latency_ns,
  // *_ns timers, transport.acquire.wait_ns, and
  // server.scheduler.enqueue_wait_ns) is hit
  // from N worker threads on every request. Previously a std::mutex
  // serialised count/total/min/max updates per-summary; with atomics each
  // observe is two CAS loops (min, max) plus two fetch_adds (total, count)
  // and the threads no longer serialise. Snapshot consistency in dump() is
  // intentionally relaxed — metrics are best-effort and a brief skew between
  // count and the other fields is invisible to consumers (see the "min/max
  // first, count last" ordering in observe() so a non-zero count seen by
  // dump() always implies min/max have at least one valid observation).
  std::string name;
  std::atomic<uint64_t> count{0};
  std::atomic<uint64_t> total{0};
  std::atomic<uint64_t> min{std::numeric_limits<uint64_t>::max()};
  std::atomic<uint64_t> max{0};
};

struct MetricShard
{
  std::mutex mutex;
  std::unordered_map<std::string_view,
                     std::unique_ptr<RegisteredCounter>> counters;
  std::unordered_map<std::string_view,
                     std::unique_ptr<RegisteredSummary>> summaries;
};

// Process-wide resource usage, sampled at every dump. CPU time and context
// switches are cumulative (counter rows); RSS and thread count are
// point-in-time gauges, and the RSS peak is the kernel's high-water mark.
struct ProcessSnapshot
{
  bool rusage_ok = false;
  uint64_t cpu_user_us = 0;
  uint64_t cpu_system_us = 0;
  uint64_t ctx_voluntary = 0;
  uint64_t ctx_involuntary = 0;
  bool status_ok = false;
  uint64_t rss_bytes = 0;
  uint64_t rss_peak_bytes = 0;
  uint64_t threads = 0;
};

uint64_t
timeval_us(const struct timeval &tv) noexcept
{
  return (static_cast<uint64_t>(tv.tv_sec) * 1000000ULL) +
         static_cast<uint64_t>(tv.tv_usec);
}

ProcessSnapshot
sample_process() noexcept
{
  ProcessSnapshot snap;

  struct rusage usage;
  if(::getrusage(RUSAGE_SELF,&usage) == 0)
    {
      snap.rusage_ok = true;
      snap.cpu_user_us = timeval_us(usage.ru_utime);
      snap.cpu_system_us = timeval_us(usage.ru_stime);
      snap.ctx_voluntary = static_cast<uint64_t>(usage.ru_nvcsw);
      snap.ctx_involuntary = static_cast<uint64_t>(usage.ru_nivcsw);
    }

  std::FILE *status = std::fopen("/proc/self/status","r");
  if(status == nullptr)
    return snap;
  char line[256];
  int found = 0;
  while((found < 3) && (std::fgets(line,sizeof(line),status) != nullptr))
    {
      unsigned long long value;
      if(std::sscanf(line,"VmRSS: %llu kB",&value) == 1)
        {
          snap.rss_bytes = static_cast<uint64_t>(value) * 1024ULL;
          ++found;
        }
      else if(std::sscanf(line,"VmHWM: %llu kB",&value) == 1)
        {
          snap.rss_peak_bytes = static_cast<uint64_t>(value) * 1024ULL;
          ++found;
        }
      else if(std::sscanf(line,"Threads: %llu",&value) == 1)
        {
          snap.threads = static_cast<uint64_t>(value);
          ++found;
        }
    }
  std::fclose(status);
  snap.status_ok = (found == 3);
  return snap;
}

void
print_process_rows(std::FILE *out, const ProcessSnapshot &snap)
{
  auto row = [out](const char *type, const char *name, const uint64_t value) {
    const unsigned long long v = static_cast<unsigned long long>(value);
    std::fprintf(out,"%s,%s,1,%llu,%llu,%llu\n",type,name,v,v,v);
  };
  if(snap.rusage_ok)
    {
      row("counter","process.cpu.system_us",snap.cpu_system_us);
      row("counter","process.cpu.user_us",snap.cpu_user_us);
      row("counter","process.ctx_switches.involuntary",snap.ctx_involuntary);
      row("counter","process.ctx_switches.voluntary",snap.ctx_voluntary);
    }
  if(snap.status_ok)
    {
      row("gauge","process.rss_bytes",snap.rss_bytes);
      row("gauge","process.rss_peak_bytes",snap.rss_peak_bytes);
      row("gauge","process.threads",snap.threads);
    }
}

std::string
make_metric_name_for_opcode(const char *prefix, const Opcode opcode, const char *suffix)
{
  std::string name(prefix);

  name += opcode_name(opcode);
  name += suffix;
  return name;
}

struct OpcodeMetricNameSet
{
  OpcodeMetricNameSet(const char *_prefix, const char *_suffix)
    : prefix(_prefix),
      suffix(_suffix),
      prefix_ptr(_prefix),
      suffix_ptr(_suffix),
      names()
  {
    for(size_t index = 0; index < names.size(); ++index)
      names[index] = make_metric_name_for_opcode(prefix.c_str(),
                                                 static_cast<Opcode>(index),
                                                 suffix.c_str());
  }

  // Fast-path: every callsite (server.cpp dispatch_request/serve_request_batch)
  // passes string literals for prefix+suffix, so the same const char* will
  // come back on every call after the first one populates the cache. Pointer
  // equality is one cmp+je in asm; the std::string == const char* fallback
  // does strlen+memcmp every call. The std::string members are kept so we
  // still compare correctly if someone constructs a name with a non-literal
  // C string (none today, but cheap insurance).
  bool matches(const char *_prefix, const char *_suffix) const
  {
    if((_prefix == prefix_ptr) && (_suffix == suffix_ptr))
      return true;
    return (prefix == _prefix) && (suffix == _suffix);
  }

  const std::string &name_for(const Opcode opcode) const noexcept
  {
    const size_t index = static_cast<size_t>(opcode);

    if(index < names.size())
      return names[index];
    return names[0];
  }

  std::string prefix;
  std::string suffix;
  // Pointer values captured at construction time so matches() can do a O(1)
  // pointer compare on the literals that come back from each callsite. See
  // matches() comment for why this is the dominant path.
  const char *prefix_ptr;
  const char *suffix_ptr;
  std::array<std::string,kOpcodeMetricNameSlots> names;
};

std::string
_metrics_file_from_environment()
{
  const char *const value = std::getenv("VBAURFS_METRICS_FILE");
  return (value == nullptr) ? "" : value;
}

bool _parse_metrics_enabled(const char *value) noexcept
{
  if((value == nullptr) || (value[0] == '\0'))
    return false;
  return (std::strcmp(value,"1") == 0) ||
         (std::strcmp(value,"true") == 0) ||
         (std::strcmp(value,"TRUE") == 0) ||
         (std::strcmp(value,"yes") == 0) ||
         (std::strcmp(value,"YES") == 0) ||
         (std::strcmp(value,"on") == 0) ||
         (std::strcmp(value,"ON") == 0);
}

uint64_t _parse_interval_seconds(const char *value) noexcept
{
  if((value == nullptr) || (value[0] == '\0'))
    return 0;

  char *end = nullptr;
  const unsigned long long parsed = std::strtoull(value,&end,10);
  if((end == value) || (*end != '\0'))
    return 0;
  const uint64_t kMaxIntervalSeconds = 86400;
  return (parsed > kMaxIntervalSeconds) ? kMaxIntervalSeconds : parsed;
}

// Set as the FIRST action of ~MetricRegistry. The server registers
// std::atexit(metric_dump) in main (server.cpp), and C++ runs function-local
// static destructors before atexit handlers — so without this flag the
// atexit dump would read the destroyed registry (freed std::string members,
// destroyed mutex). The flag itself is a namespace-scope atomic destroyed
// after `instance` (reverse construction order), so both the store and the
// metric_dump read are always on live objects.
std::atomic<bool> g_registry_destroyed{false};

class MetricRegistry
{
public:
  MetricRegistry()
    : _enabled(::vbaurfs::detail::g_metrics_enabled),
      _output_path(_metrics_file_from_environment()),
      _interval_seconds(_parse_interval_seconds(std::getenv("VBAURFS_METRICS_INTERVAL_SECONDS")))
  {
    if(_enabled && (_interval_seconds > 0))
      _reporter = std::thread(&MetricRegistry::_reporter_loop,this);
  }

  ~MetricRegistry()
  {
    g_registry_destroyed.store(true,std::memory_order_release);
    _stopping = true;
    _reporter_cv.notify_all();
    if(_reporter.joinable())
      _reporter.join();
    try
      {
        dump();
      }
    catch(const std::exception &e)
      {
        std::fprintf(stderr,"vbaurfs metrics: destructor dump failed: %s\n",e.what());
      }
    catch(...)
      {
        std::fprintf(stderr,"vbaurfs metrics: destructor dump failed: unknown exception\n");
      }
  }

  RegisteredCounter *counter(const std::string_view name) noexcept
  {
    if(!_enabled)
      return nullptr;

    try
      {
        return _get_counter(name);
      }
    catch(const std::exception &error)
      {
        _disable_after_error(error.what());
      }
    catch(...)
      {
        _disable_after_error("unknown metrics counter error");
      }
    return nullptr;
  }

  void set_enabled_for_test() noexcept
  {
    _enabled = true;
  }

  void set_disabled_for_test() noexcept
  {
    _enabled = false;
  }

  // CT-014 test seam: lookup WITHOUT insertion, so tests can assert that a
  // metric was never registered. Returns false when absent or disabled.
  bool lookup_counter_for_test(const std::string_view name) noexcept
  {
    if(!_enabled)
      return false;
    auto &shard = shard_for(name);
    std::lock_guard<std::mutex> lock(shard.mutex);
    const auto it = shard.counters.find(name);
    return it != shard.counters.end();
  }

  bool lookup_summary_for_test(const std::string_view name) noexcept
  {
    if(!_enabled)
      return false;
    auto &shard = shard_for(name);
    std::lock_guard<std::mutex> lock(shard.mutex);
    const auto it = shard.summaries.find(name);
    return it != shard.summaries.end();
  }

  void count(RegisteredCounter *counter, const uint64_t value) noexcept
  {
    if((counter == nullptr) || !_enabled)
      return;

    counter->value.fetch_add(value,std::memory_order_relaxed);
  }

  RegisteredSummary *summary(const std::string_view name) noexcept
  {
    if(!_enabled)
      return nullptr;

    try
      {
        return _get_summary(name);
      }
    catch(const std::exception &error)
      {
        _disable_after_error(error.what());
      }
    catch(...)
      {
        _disable_after_error("unknown metrics summary error");
      }
    return nullptr;
  }

  void observe(RegisteredSummary *summary, const uint64_t value) noexcept
  {
    if((summary == nullptr) || !_enabled)
      return;

    // Update min/max first via CAS loops, then total/count via fetch_add.
    // dump() reads count last, so a non-zero count guarantees min/max/total
    // have at least one observation merged in (modulo ordering: relaxed is
    // fine since observers don't synchronise with each other — only with
    // dump(), which uses acquire to pair with the count store-release).
    uint64_t cur_min = summary->min.load(std::memory_order_relaxed);
    while(value < cur_min &&
          !summary->min.compare_exchange_weak(cur_min,value,
                                              std::memory_order_relaxed,
                                              std::memory_order_relaxed))
      ;
    uint64_t cur_max = summary->max.load(std::memory_order_relaxed);
    while(value > cur_max &&
          !summary->max.compare_exchange_weak(cur_max,value,
                                              std::memory_order_relaxed,
                                              std::memory_order_relaxed))
      ;
    summary->total.fetch_add(value,std::memory_order_relaxed);
    summary->count.fetch_add(1,std::memory_order_release);
  }

  void dump()
  {
    // No _output_path: the caller writes to stderr directly.
    dump_to_path(nullptr);
  }

  // Writes one CSV snapshot to `path`, or to stderr when path is nullptr.
  // _dump_mutex serializes concurrent snapshots (see dump()).
  void dump_to_path(const char *path)
  {
    if(!_enabled)
      return;
    std::lock_guard<std::mutex> dump_lock(_dump_mutex);

    std::vector<CounterSnapshot> counters;
    std::vector<SummarySnapshot> summaries;
    for(auto &shard : _metric_shards)
      {
        std::lock_guard<std::mutex> lock(shard.mutex);
        counters.reserve(counters.size() + shard.counters.size());
        for(const auto &entry : shard.counters)
          {
            const auto &counter = *entry.second;
            counters.push_back(CounterSnapshot{counter.name,
                                               counter.value.load(std::memory_order_relaxed)});
          }

        summaries.reserve(summaries.size() + shard.summaries.size());
        for(const auto &entry : shard.summaries)
          {
            auto &summary = *entry.second;
            // Acquire-load count to pair with the release-store in observe().
            // A non-zero count guarantees the prior atomic stores to total/
            // min/max have at least one observation worth of data — so the
            // load_relaxed reads below are safe to publish even though the
            // four atomics are not snapshotted as a single unit (which is
            // the whole point: we don't want a mutex here).
            const uint64_t snapshot_count = summary.count.load(std::memory_order_acquire);
            if(snapshot_count == 0)
              continue;
            summaries.push_back(SummarySnapshot{summary.name,
                                               snapshot_count,
                                               summary.total.load(std::memory_order_relaxed),
                                               summary.min.load(std::memory_order_relaxed),
                                               summary.max.load(std::memory_order_relaxed)});
          }
      }

    std::sort(counters.begin(),counters.end(),[](const auto &lhs, const auto &rhs) {
      return lhs.name < rhs.name;
    });
    std::sort(summaries.begin(),summaries.end(),[](const auto &lhs, const auto &rhs) {
      return lhs.name < rhs.name;
    });

    FILE *out = stderr;
    const char *target = (path != nullptr) ? path : _output_path.c_str();
    if((path != nullptr) || !_output_path.empty())
      {
        out = std::fopen(target,"a");
        if(out == nullptr)
          {
            std::fprintf(stderr,"vbaurfs metrics: failed to open %s\n",target);
            return;
          }
      }

    const ProcessSnapshot process = sample_process();
    const uint64_t snapshot_ns = static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count());
    std::fprintf(out,"# vbaurfs metrics snapshot unix_ns=%llu\n",
                 static_cast<unsigned long long>(snapshot_ns));
    std::fprintf(out,"# type,name,count,total,min,max\n");
    print_process_rows(out,process);
    for(const auto &counter : counters)
      std::fprintf(out,
                   "counter,%s,1,%llu,%llu,%llu\n",
                   counter.name.c_str(),
                   static_cast<unsigned long long>(counter.value),
                   static_cast<unsigned long long>(counter.value),
                   static_cast<unsigned long long>(counter.value));
    for(const auto &summary : summaries)
      std::fprintf(out,
                   "summary,%s,%llu,%llu,%llu,%llu\n",
                   summary.name.c_str(),
                   static_cast<unsigned long long>(summary.count),
                   static_cast<unsigned long long>(summary.total),
                   static_cast<unsigned long long>(summary.min),
                   static_cast<unsigned long long>(summary.max));

    if(out != stderr)
      std::fclose(out);
  }

private:
  MetricShard &shard_for(const std::string_view name)
  {
    return _metric_shards[std::hash<std::string_view>{}(name) % _metric_shards.size()];
  }

  RegisteredCounter *_get_counter(const std::string_view name)
  {
    auto &shard = shard_for(name);
    std::lock_guard<std::mutex> lock(shard.mutex);
    const auto it = shard.counters.find(name);
    if(it != shard.counters.end())
      return it->second.get();

    auto counter = std::make_unique<RegisteredCounter>(std::string(name));
    const std::string_view key(counter->name);
    auto *result = counter.get();
    shard.counters.emplace(key,std::move(counter));
    return result;
  }

  RegisteredSummary *_get_summary(const std::string_view name)
  {
    auto &shard = shard_for(name);
    std::lock_guard<std::mutex> lock(shard.mutex);
    const auto it = shard.summaries.find(name);
    if(it != shard.summaries.end())
      return it->second.get();

    auto summary = std::make_unique<RegisteredSummary>(std::string(name));
    const std::string_view key(summary->name);
    auto *result = summary.get();
    shard.summaries.emplace(key,std::move(summary));
    return result;
  }

  void _reporter_loop() noexcept
  {
    std::unique_lock<std::mutex> lock(_reporter_mutex);
    while(!_stopping)
      {
        if(_reporter_cv.wait_for(lock,std::chrono::seconds(_interval_seconds),[this] {
             return _stopping.load(std::memory_order_relaxed);
           }))
          break;

        lock.unlock();
        try
          {
            dump();
          }
        catch(const std::exception &error)
          {
            _disable_after_error(error.what());
          }
        catch(...)
          {
            _disable_after_error("unknown metrics dump error");
          }
        lock.lock();
      }
  }

  void _disable_after_error(const char *message) noexcept
  {
    bool expected = true;
    if(_enabled.compare_exchange_strong(expected,false))
      std::fprintf(stderr,"vbaurfs metrics disabled: %s\n",message);
  }

  std::atomic<bool> _enabled;
  std::string _output_path;
  uint64_t _interval_seconds;
  std::array<MetricShard,kMetricShardCount> _metric_shards;
  std::atomic<bool> _stopping{false};
  std::mutex _reporter_mutex;
  std::condition_variable _reporter_cv;
  std::thread _reporter;
  std::mutex _dump_mutex;
};

MetricRegistry &registry()
{
  static MetricRegistry instance;
  return instance;
}

}

const std::string &
metric_name_for_opcode(const char *prefix, const Opcode opcode, const char *suffix)
{
  // std::deque (not std::vector) so each OpcodeMetricNameSet stays at a
  // stable address across cache growth. The inner std::array<std::string>
  // members keep stable addresses too, which means c_str() of the returned
  // reference is stable for the life of the thread; callers may hold that
  // pointer/reference across later cache growth. With std::vector,
  // emplace_back-driven reallocation would invalidate prior addresses.
  thread_local std::deque<OpcodeMetricNameSet> cache;

  for(const auto &entry : cache)
    {
      if(entry.matches(prefix,suffix))
        return entry.name_for(opcode);
    }

  cache.emplace_back(prefix,suffix);
  return cache.back().name_for(opcode);
}

namespace detail
{
const bool g_metrics_enabled = _parse_metrics_enabled(std::getenv("VBAURFS_METRICS"));

namespace
{
// Thread-local pointer→counter cache. Most metric_count_slow callsites pass
// the same string literal each call, so the literal's address is stable and
// can serve as a cache key. On a cache hit we skip the registry's shard
// mutex (acquired once per registered counter to look up the name in the
// shard's map). Capacity is small — every distinct literal is a distinct
// metric name, and the hot paths use only a handful per thread (read/write
// loops, dispatch counters). On overflow we round-robin overwrite. The
// cache is per-thread so no synchronisation is needed.
constexpr size_t kCounterPointerCacheSize = 16;
struct CounterPointerCache
{
  std::array<const char *,kCounterPointerCacheSize> keys{};
  std::array<RegisteredCounter *,kCounterPointerCacheSize> values{};
  size_t next_evict = 0;
};
thread_local CounterPointerCache g_counter_ptr_cache;

constexpr size_t kSummaryPointerCacheSize = 16;
struct SummaryPointerCache
{
  std::array<const char *,kSummaryPointerCacheSize> keys{};
  std::array<RegisteredSummary *,kSummaryPointerCacheSize> values{};
  size_t next_evict = 0;
};
thread_local SummaryPointerCache g_summary_ptr_cache;

RegisteredCounter *resolve_counter_ptr(const char *const name) noexcept
{
  // Linear scan — at N=16 the entire cache fits in two cache lines and
  // typically resolves on the first or second compare. Pointer equality
  // beats memcmp / strcmp / hash by an order of magnitude.
  auto &cache = g_counter_ptr_cache;
  for(size_t i = 0; i < kCounterPointerCacheSize; ++i)
    {
      if(cache.keys[i] == name)
        return cache.values[i];
    }
  RegisteredCounter *const counter = registry().counter(std::string_view(name));
  const size_t slot = cache.next_evict;
  cache.keys[slot] = name;
  cache.values[slot] = counter;
  cache.next_evict = (slot + 1) % kCounterPointerCacheSize;
  return counter;
}

RegisteredSummary *resolve_summary_ptr(const char *const name) noexcept
{
  auto &cache = g_summary_ptr_cache;
  for(size_t i = 0; i < kSummaryPointerCacheSize; ++i)
    {
      if(cache.keys[i] == name)
        return cache.values[i];
    }
  RegisteredSummary *const summary = registry().summary(std::string_view(name));
  const size_t slot = cache.next_evict;
  cache.keys[slot] = name;
  cache.values[slot] = summary;
  cache.next_evict = (slot + 1) % kSummaryPointerCacheSize;
  return summary;
}
}  // namespace

// CT-015 / PR-082: the per-opcode hot paths resolve names through
// metric_name_for_opcode, which returns a reference to a std::string whose
// storage is thread-stable. Cache Registered pointers keyed by an OWNED
// copy of the name and compare by content on every hit: keying by
// (data pointer, size) would wrongly match a temporary std::string that
// reused a freed address with the same length. Counters and summaries use
// SEPARATE caches: sharing slots would let an eviction from one kind leave
// a stale pointer of the other kind under the same key. Fallback on any
// miss is the normal shard lookup, which is correct, just slower. An owned
// copy per slot allocates on insert only; steady-state hits compare
// in place.
constexpr size_t kStringNameCacheSize = 16;
struct StringCounterCache
{
  std::array<std::string,kStringNameCacheSize> names{};
  std::array<RegisteredCounter *,kStringNameCacheSize> counters{};
  size_t next_evict = 0;
};
struct StringSummaryCache
{
  std::array<std::string,kStringNameCacheSize> names{};
  std::array<RegisteredSummary *,kStringNameCacheSize> summaries{};
  size_t next_evict = 0;
};
thread_local StringCounterCache g_string_counter_cache;
thread_local StringSummaryCache g_string_summary_cache;

RegisteredCounter *resolve_string_counter(const std::string &name) noexcept
{
  auto &cache = g_string_counter_cache;
  for(size_t i = 0; i < kStringNameCacheSize; ++i)
    {
      if(cache.names[i] == name)
        return cache.counters[i];
    }
  RegisteredCounter *const counter = registry().counter(std::string_view(name));
  const size_t slot = cache.next_evict;
  cache.names[slot] = name;
  cache.counters[slot] = counter;
  cache.next_evict = (slot + 1) % kStringNameCacheSize;
  return counter;
}

RegisteredSummary *resolve_string_summary(const std::string &name) noexcept
{
  auto &cache = g_string_summary_cache;
  for(size_t i = 0; i < kStringNameCacheSize; ++i)
    {
      if(cache.names[i] == name)
        return cache.summaries[i];
    }
  RegisteredSummary *const summary = registry().summary(std::string_view(name));
  const size_t slot = cache.next_evict;
  cache.names[slot] = name;
  cache.summaries[slot] = summary;
  cache.next_evict = (slot + 1) % kStringNameCacheSize;
  return summary;
}

void set_registry_destroyed_for_test() noexcept
{
  g_registry_destroyed.store(true,std::memory_order_release);
}

void set_metrics_disabled_for_test() noexcept
{
  registry().set_disabled_for_test();
}

void set_metrics_enabled_for_test() noexcept
{
  // Tests call the slow-path overloads directly, so only the registry's
  // _enabled snapshot needs to be true for counter()/summary() lookups to
  // work. The inline fast path (g_metrics_enabled) is left untouched - the
  // runtime env value is const-initialized and must not be mutated.
  registry().set_enabled_for_test();
}

void clear_registry_destroyed_for_test() noexcept
{
  g_registry_destroyed.store(false,std::memory_order_release);
}

bool registered_for_test(const char *name) noexcept
{
  return registry().lookup_counter_for_test(name);
}

bool summary_registered_for_test(const char *name) noexcept
{
  return registry().lookup_summary_for_test(name);
}

bool summary_registered_for_test(const std::string &name) noexcept
{
  return registry().lookup_summary_for_test(name);
}

void metric_count_slow(const char *name, const uint64_t value) noexcept
{
  // CT-014 / PR-081: after ~MetricRegistry these paths must go inert like
  // metric_dump does - registry() would lazily reconstruct a fresh registry
  // (silent reset) and TLS-cached pointers would be use-after-free.
  if(g_registry_destroyed.load(std::memory_order_acquire))
    return;
  registry().count(resolve_counter_ptr(name),value);
}

void metric_count_slow(const std::string &name, const uint64_t value) noexcept
{
  if(g_registry_destroyed.load(std::memory_order_acquire))
    return;
  registry().count(resolve_string_counter(name),value);
}

void metric_observe_slow(const char *name, const uint64_t value) noexcept
{
  if(g_registry_destroyed.load(std::memory_order_acquire))
    return;
  registry().observe(resolve_summary_ptr(name),value);
}

void metric_observe_slow(const std::string &name, const uint64_t value) noexcept
{
  if(g_registry_destroyed.load(std::memory_order_acquire))
    return;
  registry().observe(resolve_string_summary(name),value);
}


// CT-034 / PR-155 test seams (declared in metrics.hpp).
bool parse_metrics_enabled_for_test(const char *value) noexcept
{
  return _parse_metrics_enabled(value);
}

uint64_t parse_interval_seconds_for_test(const char *value) noexcept
{
  return _parse_interval_seconds(value);
}

std::string metrics_dump_to_string_for_test()
{
  // Render the same snapshot the real dump() writes, into a string: the
  // snapshot loop is replicated by capturing a dump through a temp file,
  // which exercises the real _dump_mutex + fopen path end to end.
  char path[] = "/tmp/vbaurfs-metrics-dump-XXXXXX";
  const int fd = ::mkstemp(path);
  if(fd < 0)
    return {};
  ::close(fd);
  registry().dump_to_path(path);
  std::FILE *f = std::fopen(path,"r");
  std::string out;
  if(f != nullptr)
    {
      char buf[4096];
      size_t n;
      while((n = std::fread(buf,1,sizeof(buf),f)) > 0)
        out.append(buf,n);
      std::fclose(f);
    }
  ::unlink(path);
  return out;
}

}  // namespace detail

void metric_dump() noexcept
{
  if(!metrics_enabled() || g_registry_destroyed.load(std::memory_order_acquire))
    return;

  try
    {
      registry().dump();
    }
  catch(const std::exception &error)
    {
      std::fprintf(stderr,"vbaurfs metrics dump failed: %s\n",error.what());
    }
  catch(...)
    {
      std::fprintf(stderr,"vbaurfs metrics dump failed: unknown error\n");
    }
}
}
