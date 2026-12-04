#pragma once

#include "fuse_req_ctx.h"
#include "fuse_conn_info.hpp"

struct fuse_session;

typedef struct fuse_req_t fuse_req_t;
struct fuse_req_t
{
  fuse_req_ctx_t ctx;
  struct fuse_session *se;
  /* /dev/fuse fd this request was read from; the reply must be written to
     this same fd (see fuse_msgbuf_t::fd and fuse_loop.cpp clone-fd support).
     Set from msgbuf->fd in fuse_ll_buf_process_read. */
  int fd;
  fuse_conn_info_t conn;
  unsigned int ioctl_64bit : 1;
};

fuse_req_t* fuse_req_alloc();
void fuse_req_free(fuse_req_t*);
void fuse_interrupt_clear(uint64_t unique);
