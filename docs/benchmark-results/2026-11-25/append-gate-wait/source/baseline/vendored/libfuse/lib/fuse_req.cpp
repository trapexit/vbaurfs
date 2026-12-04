#include "fuse_req.hpp"

#include "objpool.hpp"


static ObjPool<fuse_req_t> g_pool;

fuse_req_t*
fuse_req_alloc()
{
  return g_pool.alloc();
}

void
fuse_req_free(fuse_req_t *req_)
{
  // Reply path: the request is done, so any interrupt recorded for its
  // unique id is stale. Drop it here (every reply ends in req free) so
  // a recycled unique id cannot inherit a stale interrupt later.
  fuse_interrupt_clear(req_->ctx.unique);
  return g_pool.free(req_);
}
