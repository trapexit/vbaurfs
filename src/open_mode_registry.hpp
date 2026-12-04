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

#include <fcntl.h>

#include <cstddef>
#include <cstdint>
#include <functional>

namespace vbaurfs
{
// Backend inode identity used to key per-inode client read-cache state.
struct InodeKey
{
  uint64_t dev;
  uint64_t ino;

  bool operator==(const InodeKey &other) const noexcept
  {
    return (dev == other.dev) && (ino == other.ino);
  }
};

struct InodeKeyHash
{
  size_t operator()(const InodeKey &key) const noexcept
  {
    return std::hash<uint64_t>{}(key.ino ^ (key.dev * 0x9e3779b97f4a7c15ULL));
  }
};

inline bool
file_open_is_write_only(const int flags)
{
  return (flags & O_ACCMODE) == O_WRONLY;
}
}
