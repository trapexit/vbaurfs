#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>

namespace fs
{
  struct dirent64
  {
  public:
    uint64_t ino;
    int64_t  off;
    uint16_t reclen;
    uint8_t  type;
    /* Linux getdents64 records deliberately use a flexible-array tail.
       Preserve the kernel wire layout rather than resizing name[]. */
#if defined(__cplusplus) && defined(__GNUC__)
# pragma GCC diagnostic push
# pragma GCC diagnostic ignored "-Wpedantic"
#endif
    char     name[];
#if defined(__cplusplus) && defined(__GNUC__)
# pragma GCC diagnostic pop
#endif

  public:
    size_t
    namelen() const
    {
      return ::strlen(name);
    }
  };
}
