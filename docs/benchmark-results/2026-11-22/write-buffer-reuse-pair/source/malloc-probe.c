// malloc-probe.c counts exact-size requests in an unprivileged glibc probe.

#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

enum
  {
    PROBE_KIB_BYTES = 1024U,
    PROBE_COALESCE_BYTES = (PROBE_KIB_BYTES * PROBE_KIB_BYTES),
    PROBE_REPORT_BYTES = 160
  };

static atomic_size_t g_COALESCE_REQUEST_COUNT = 0;

// This private glibc entry point is intentional: it avoids dlsym recursion.
// The hook is diagnostic-only and is never linked into either benchmark build.
extern void *__libc_malloc(size_t size_);

void *
malloc(size_t size_)
{
  if(size_ == PROBE_COALESCE_BYTES)
    atomic_fetch_add_explicit(&g_COALESCE_REQUEST_COUNT,1U,memory_order_relaxed);

  return __libc_malloc(size_);
}


__attribute__((destructor))
static
void
_write_report(void)
{
  const char *report_path = getenv("VBAURFS_MALLOC_REPORT");
  char report[PROBE_REPORT_BYTES];
  const size_t count = atomic_load_explicit(&g_COALESCE_REQUEST_COUNT,
                                            memory_order_relaxed);
  size_t written = 0;
  int rendered;
  int fd;

  if(report_path == NULL)
    _exit(EXIT_FAILURE);

  rendered = snprintf(report,sizeof(report),"allocation_bytes=%u requests=%zu\n",
                      PROBE_COALESCE_BYTES,count);

  if((rendered < 0) || ((size_t)rendered >= sizeof(report)))
    _exit(EXIT_FAILURE);

  fd = open(report_path,O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC|O_NOFOLLOW,0600);

  if(fd < 0)
    _exit(EXIT_FAILURE);

  while(written < (size_t)rendered)
    {
      const ssize_t result = write(fd,(report + written),
                                   ((size_t)rendered - written));

      if((result < 0) && (errno == EINTR))
        continue;

      if(result <= 0)
        {
          (void)close(fd);
          _exit(EXIT_FAILURE);
        }

      written += (size_t)result;
    }

  if(close(fd) != 0)
    _exit(EXIT_FAILURE);
}
