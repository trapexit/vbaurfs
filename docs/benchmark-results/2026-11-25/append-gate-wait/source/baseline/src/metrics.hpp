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

#pragma once

#include <chrono>
#include <cstdint>
#include <string>

namespace vbaurfs
{
enum class Opcode : uint16_t;

namespace detail
{
// Initialised once at dynamic init from $VBAURFS_METRICS. Read-only at
// runtime; safe to read from any thread without synchronisation. Zero-
// initialised (= disabled) before dynamic init runs, so the fast-path
// check in metric_count/metric_observe degrades to a silent no-op during
// early static init — matching the prior function-local-static behaviour.
extern const bool g_metrics_enabled;

void metric_count_slow(const char *name, uint64_t value) noexcept;
void metric_count_slow(const std::string &name, uint64_t value) noexcept;
void metric_observe_slow(const char *name, uint64_t value) noexcept;
void metric_observe_slow(const std::string &name, uint64_t value) noexcept;

// CT-034 / PR-155: test seam - the env-grammar parsers and the registry's
// CSV dump are TU-private otherwise; the unit suite pins their behavior.
// Defined in metrics.cpp. dump_to_string returns the exact CSV text
// (header + rows) a periodic dump or atexit flush writes.
std::string metrics_dump_to_string_for_test();
bool parse_metrics_enabled_for_test(const char *value) noexcept;
uint64_t parse_interval_seconds_for_test(const char *value) noexcept;

}  // namespace detail

inline bool metrics_enabled() noexcept
{
  return detail::g_metrics_enabled;
}

// Inline because metrics-enabled hot RPC paths take several latency snapshots;
// keeping this in the header avoids a cross-TU call around the chrono body.
inline uint64_t metric_now_ns() noexcept
{
  return static_cast<uint64_t>(
    std::chrono::duration_cast<std::chrono::nanoseconds>(
      std::chrono::steady_clock::now().time_since_epoch()).count());
}
const std::string &metric_name_for_opcode(const char *prefix, Opcode opcode, const char *suffix);

namespace detail
{
// CT-014 test seam: force/clear the post-destruction state that
// ~MetricRegistry sets, so the slow-path inert guards can be unit-tested
// without racing static destruction. Test-only; production code never calls
// these. registered_for_test reports whether a metric name is present in
// the registry (false when the guards made the emission inert).
void set_registry_destroyed_for_test() noexcept;
void clear_registry_destroyed_for_test() noexcept;
void set_metrics_enabled_for_test() noexcept;
void set_metrics_disabled_for_test() noexcept;
bool registered_for_test(const char *name) noexcept;
bool summary_registered_for_test(const char *name) noexcept;
bool summary_registered_for_test(const std::string &name) noexcept;
}

inline void metric_count(const char *name, uint64_t value = 1) noexcept
{
  if(detail::g_metrics_enabled)
    detail::metric_count_slow(name,value);
}
inline void metric_count(const std::string &name, uint64_t value = 1) noexcept
{
  if(detail::g_metrics_enabled)
    detail::metric_count_slow(name,value);
}
inline void metric_observe(const char *name, uint64_t value) noexcept
{
  if(detail::g_metrics_enabled)
    detail::metric_observe_slow(name,value);
}
inline void metric_observe(const std::string &name, uint64_t value) noexcept
{
  if(detail::g_metrics_enabled)
    detail::metric_observe_slow(name,value);
}

void metric_dump() noexcept;

class MetricTimer
{
public:
  // Inlined fast path: when metrics are disabled (the default) this only
  // sets _armed=false; _name must outlive the timer (every callsite passes a
  // string literal). The destructor resolves the summary by name, matching
  // the public metric_observe() path.
  explicit
MetricTimer(const char *name) noexcept
    : _name(name),
      _armed(false),
      _start_ns(0)
  {
    if(__builtin_expect(detail::g_metrics_enabled,0))
      {
        _armed = true;
        _start_ns = metric_now_ns();
      }
  }

  ~MetricTimer()
  {
    if(__builtin_expect(_armed,0))
      metric_observe(_name,metric_now_ns() - _start_ns);
  }

  MetricTimer(const MetricTimer &) = delete;
  MetricTimer &operator=(const MetricTimer &) = delete;

private:
  const char *_name;
  bool _armed;
  uint64_t _start_ns;
};
}
