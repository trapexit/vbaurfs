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

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <utility>

namespace vbaurfs
{
class RawByteBuffer
{
public:
  RawByteBuffer() = default;

  explicit
RawByteBuffer(const size_t size)
  {
    resize_uninitialized(size);
  }

  ~RawByteBuffer()
  {
    delete[] _data;
  }

  RawByteBuffer(RawByteBuffer &&other) noexcept
  {
    swap(other);
  }

  RawByteBuffer &operator=(RawByteBuffer &&other) noexcept
  {
    if(this != &other)
      {
        RawByteBuffer tmp(std::move(other));
        swap(tmp);
      }
    return *this;
  }

  RawByteBuffer(const RawByteBuffer &) = delete;
  RawByteBuffer &operator=(const RawByteBuffer &) = delete;

  uint8_t *data() noexcept
  {
    return _data;
  }

  const uint8_t *data() const noexcept
  {
    return _data;
  }

  size_t size() const noexcept
  {
    return _size;
  }

  size_t capacity() const noexcept
  {
    return _capacity;
  }

  bool empty() const noexcept
  {
    return _size == 0;
  }

  void clear() noexcept
  {
    _size = 0;
  }

  void reserve(const size_t capacity)
  {
    if(capacity <= _capacity)
      return;

    const size_t next_capacity =
      std::max(capacity, std::max(size_t(16), _capacity * 2));
    uint8_t *next = new uint8_t[next_capacity];
    if(_size > 0)
      std::memcpy(next, _data, _size);
    delete[] _data;
    _data = next;
    _capacity = next_capacity;
  }

  void resize_uninitialized(const size_t size)
  {
    reserve(size);
    _size = size;
  }

  void swap(RawByteBuffer &other) noexcept
  {
    std::swap(_data,other._data);
    std::swap(_size,other._size);
    std::swap(_capacity,other._capacity);
  }

private:
  uint8_t *_data = nullptr;
  size_t _size = 0;
  size_t _capacity = 0;
};
}
