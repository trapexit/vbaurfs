#pragma once

#include <stdint.h>

typedef struct fuse_msgbuf_t fuse_msgbuf_t;
struct fuse_msgbuf_t
{
  uint32_t  size;
  char     *mem;
  /* /dev/fuse fd this message was (or will be) read from. Carries the
     originating cloned fd from the read worker through process_buf so the
     reply can be routed back to the SAME fd (the kernel looks up a reply's
     `unique` only in the writing fd's processing queue). -1 means "use the
     session's master fd". See fuse_loop.cpp clone-fd support. */
  int       fd;
};
