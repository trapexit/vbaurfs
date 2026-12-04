#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include "cpu.hpp"
#include "pin_threads.hpp"
#include "fmt/format.h"
#include "scope_guard/scope_guard.hpp"
#include "thread_pool.hpp"
#include "syslog.hpp"
#include "maintenance_thread.hpp"

#include "fuse_i.hpp"
#include "fuse_kernel.h"
#include "fuse_lowlevel.h"

#include "fuse_cfg.hpp"
#include "fuse_msgbuf.hpp"

#include <algorithm>
#include <cassert>
#include <memory>
#include <vector>

#include <errno.h>
#include <poll.h>
#include <fcntl.h>
#include <pthread.h>
#include <semaphore.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/time.h>
#include <unistd.h>


static inline
__attribute__((always_inline))
bool
_retriable_receive_error(const int err_)
{
  switch(err_)
    {
    case -EINTR:
    case -EAGAIN:
    case -ENOENT:
      return true;
    default:
      return false;
    }
}

static inline
__attribute__((always_inline))
void
_print_error(int rv_)
{
  fmt::print(stderr,
             "mergerfs: error reading from /dev/fuse - {} ({})\n",
             strerror(-rv_),
             -rv_);
}

static
int
_nproc()
{
  return std::max(1,(int)std::thread::hardware_concurrency());
}

/*
  Clone the /dev/fuse connection onto a fresh fd via FUSE_DEV_IOC_CLONE.

  The kernel queues each request in the per-fd processing queue of the fd it
  was read from, and looks up a reply's `unique` only in the writing fd's
  queue. Giving each read worker its own cloned fd therefore gives it its own
  kernel queue, removing the per-connection lock contention that otherwise
  serializes many workers on the single shared fd.

  Returns a new fd on success (caller owns it) or -1 on failure (caller must
  fall back to the master fd). Mirrors the existing in-tree ioctl usage in
  fuse.cpp (fuse_passthrough_open).
*/
static
int
_clone_devfuse_fd(const int master_fd_)
{
  int fd;
  uint32_t src;

  fd = ::open("/dev/fuse",O_RDWR | O_CLOEXEC);
  if(fd == -1)
    return -1;

  src = (uint32_t)master_fd_;
  if(::ioctl(fd,FUSE_DEV_IOC_CLONE,&src) == -1)
    {
      ::close(fd);
      return -1;
    }

  return fd;
}

struct AsyncWorker
{
  fuse_session *_se;
  sem_t *_finished;
  std::shared_ptr<ThreadPool> _process_tp;
  int _fd;

  AsyncWorker(fuse_session                *se_,
              sem_t                       *finished_,
              std::shared_ptr<ThreadPool>  process_tp_,
              int                          fd_)
    : _se(se_),
      _finished(finished_),
      _process_tp(process_tp_),
      _fd(fd_)
  {
  }

  inline
  void
  operator()() const
  {
    DEFER{ fuse_session_exit(_se); };
    DEFER{ sem_post(_finished); };

    ThreadPool::PToken ptok(_process_tp->ptoken());
    while(!fuse_session_exited(_se))
      {
        int rv;
        fuse_msgbuf_t *msgbuf;

        msgbuf = msgbuf_alloc();
        if(__builtin_expect(not msgbuf,0))
          {
            fmt::println(stderr,"mergerfs: failure to allocate msgbuf, exiting");
            return;
          }

        /* Free the in-flight msgbuf on *every* scope exit. At shutdown this
           read worker is canceled while blocked in receive_buf(), so a
           pthread_cancel/__forced_unwind unwinds out of this iteration; the
           guard runs on that path too and fixes the per-worker shutdown leak
           (thread_pool rethrows __forced_unwind, so this DEFER still fires).
           On the normal hand-off path the local is set to nullptr once
           ownership transfers to the process-pool lambda below, so the guard
           degrades to msgbuf_free(nullptr) (a no-op) and never double-frees. */
        DEFER{ msgbuf_free(msgbuf); };

        /* Route this worker's reads/replies onto its assigned (possibly
           cloned) fd. Carried through process_buf into the reply path. */
        msgbuf->fd = _fd;

        while(true)
          {
            pthread_setcancelstate(PTHREAD_CANCEL_ENABLE,NULL);
            rv = _se->receive_buf(_se,msgbuf);
            pthread_setcancelstate(PTHREAD_CANCEL_DISABLE,NULL);

            if(__builtin_expect(rv > 0,1))
              break;
            if(::_retriable_receive_error(rv))
              continue;

            /* error/EOF: the DEFER above frees msgbuf as we return */
            if(__builtin_expect((rv == 0) || (rv == -ENODEV),0))
              return;

            return ::_print_error(rv);
          }

        /* Hand the received msgbuf to a process worker, which replies on
           msgbuf->fd and frees it. The lambda captures the pointer by value,
           so null the local afterward to complete the ownership transfer: the
           DEFER above then no-ops and only the lambda frees the buffer. */
        _process_tp->enqueue_work(ptok,
                                  [=]()
                                  {
                                    _se->process_buf(_se,msgbuf);
                                    msgbuf_free(msgbuf);
                                  });
        msgbuf = nullptr;
      }
  }
};

/*
  After processing a request, a sync worker polls its /dev/fuse fd for up to
  spin_ns before blocking in read(). The kernel hands each request to the
  longest-blocked reader (exclusive FIFO wait), so a synchronous request
  stream (one dd, one metadata walk) would otherwise wake a cold, sleeping
  thread for every request: a context switch plus a wakeup on another core
  per request. Spinning keeps the just-finished hot thread awake so it sees
  the next request first; read() then returns immediately. Cost is bounded:
  at most spin_ns of CPU per worker after each request, nothing on an idle
  mount. spin_ns == 0 disables it. Cancellation stays disabled during the
  spin (it is only enabled around the blocking read), so shutdown is
  unaffected.
*/
static
void
_spin_until_readable(const int     fd_,
                     const int64_t spin_ns_)
{
  struct pollfd pfd = {fd_,POLLIN,0};
  struct timespec ts;
  int64_t end;

  ::clock_gettime(CLOCK_MONOTONIC,&ts);
  end = (ts.tv_sec * 1000000000LL) + ts.tv_nsec + spin_ns_;
  while(::poll(&pfd,1,0) == 0)
    {
      ::clock_gettime(CLOCK_MONOTONIC,&ts);
      if(((ts.tv_sec * 1000000000LL) + ts.tv_nsec) >= end)
        return;
    }
}

struct SyncWorker
{
  fuse_session *_se;
  sem_t *_finished;
  int _fd;
  int64_t _spin_ns;

  SyncWorker(fuse_session *se_,
             sem_t        *finished_,
             int           fd_,
             int64_t       spin_ns_)

    : _se(se_),
      _finished(finished_),
      _fd(fd_),
      _spin_ns(spin_ns_)
  {
  }

  inline
  void
  operator()() const
  {
    DEFER{ fuse_session_exit(_se); };
    DEFER{ sem_post(_finished); };

    bool processed_one = false;
    while(!fuse_session_exited(_se))
      {
        int rv;
        fuse_msgbuf_t *msgbuf;

        msgbuf = msgbuf_alloc();
        if(__builtin_expect(not msgbuf,0))
          {
            fmt::println(stderr,"mergerfs: failure to allocate msgbuf, exiting");
            return;
          }

        /* Free the in-flight msgbuf on *every* scope exit, including the
           pthread_cancel/__forced_unwind that unwinds this worker out of a
           blocked receive_buf() at shutdown (thread_pool rethrows
           __forced_unwind, so this DEFER still fires). SyncWorker owns msgbuf
           for the whole iteration, so this single guard subsumes both the
           error/EOF free and the post-process_buf free below. */
        DEFER{ msgbuf_free(msgbuf); };

        /* Route this worker's reads/replies onto its assigned (possibly
           cloned) fd. Carried through process_buf into the reply path. */
        msgbuf->fd = _fd;

        if(processed_one && (_spin_ns > 0))
          ::_spin_until_readable(_fd,_spin_ns);
        processed_one = true;

        while(true)
          {
            pthread_setcancelstate(PTHREAD_CANCEL_ENABLE,NULL);
            rv = _se->receive_buf(_se,msgbuf);
            pthread_setcancelstate(PTHREAD_CANCEL_DISABLE,NULL);
            if(__builtin_expect(rv > 0,1))
              break;
            if(::_retriable_receive_error(rv))
              continue;

            /* error/EOF: the DEFER above frees msgbuf as we return */
            if(__builtin_expect((rv == 0) || (rv == -ENODEV),0))
              return;

            return ::_print_error(rv);
          }

        _se->process_buf(_se,msgbuf);
        /* msgbuf freed by the DEFER above on iteration scope exit */
      }
  }
};

static
int
_calculate_thread_count(const int raw_thread_count_)
{
  int thread_count = 1;

  if(raw_thread_count_ == 0)
    {
      thread_count = ::_nproc();
      thread_count = std::min(8,thread_count);
    }
  else if(raw_thread_count_ < 0)
    {
      thread_count = (::_nproc() / -raw_thread_count_);
      thread_count = std::max(1,thread_count);
    }
  else if(raw_thread_count_ > 0)
    {
      thread_count = raw_thread_count_;
    }

  return thread_count;
}

static
void
_calculate_thread_counts(int *read_thread_count_,
                         int *process_thread_count_,
                         int *process_thread_queue_depth_)
{
  if((*read_thread_count_ == 0) && (*process_thread_count_ == -1))
    {
      int nproc;

      nproc = ::_nproc();
      *read_thread_count_ = std::min(8,nproc);
    }
  else if((*read_thread_count_ == 0) && (*process_thread_count_ == 0))
    {
      int nproc;

      nproc = ::_nproc();
      *read_thread_count_ = 2;
      *process_thread_count_ = std::max(2,(nproc - 2));
      *process_thread_count_ = std::min(8,*process_thread_count_);
    }
  else if((*read_thread_count_ == 0) && (*process_thread_count_ != -1))
    {
      *read_thread_count_    = 2;
      *process_thread_count_ = ::_calculate_thread_count(*process_thread_count_);
    }
  else
    {
      *read_thread_count_    = ::_calculate_thread_count(*read_thread_count_);
      if(*process_thread_count_ != -1)
        *process_thread_count_ = ::_calculate_thread_count(*process_thread_count_);
    }

  if(*process_thread_queue_depth_ <= 0)
    *process_thread_queue_depth_ = 2;

  *process_thread_queue_depth_ *= std::abs(*process_thread_count_);
}

int
fuse_session_loop_mt(struct fuse_session *se_,
                     const int            raw_read_thread_count_,
                     const int            raw_process_thread_count_,
                     const int            raw_process_thread_queue_depth_,
                     const std::string    pin_threads_type_,
                     const bool           clone_fd_,
                     const int64_t        read_spin_ns_)
{
  sem_t finished;
  int read_thread_count;
  int process_thread_count;
  int process_thread_queue_depth;
  std::vector<pthread_t> read_threads;
  std::vector<pthread_t> process_threads;
  std::unique_ptr<ThreadPool> read_tp;
  std::shared_ptr<ThreadPool> process_tp;
  std::vector<int> worker_fds;
  std::vector<int> cloned_fds;

  sem_init(&finished,0,0);

  /* Size receive buffers for the configured max_pages before any worker
     allocates one. Workers allocate and block in read() before INIT
     arrives, and INIT then advertises max_write = max_pages * pagesize.
     The kernel rejects a read whose buffer is smaller than max_write plus
     headers with EINVAL, so a pre-INIT buffer sized from the 256-page
     default fails as soon as its read restarts (any signal or ptrace stop),
     and that ends the session. INIT never asks for more than this, so
     buffers allocated here stay large enough. */
  msgbuf_set_bufsize(std::max<u64>(fuse_cfg.max_pages,
                                   FUSE_DEFAULT_MAX_MAX_PAGES));

  read_thread_count          = raw_read_thread_count_;
  process_thread_count       = raw_process_thread_count_;
  process_thread_queue_depth = raw_process_thread_queue_depth_;
  ::_calculate_thread_counts(&read_thread_count,
                             &process_thread_count,
                             &process_thread_queue_depth);

  /* Assign each read worker a /dev/fuse fd. Worker 0 reuses the session
     master fd; workers 1..N-1 each get their own cloned fd (when clone_fd_
     is enabled and the kernel supports FUSE_DEV_IOC_CLONE), giving every
     worker its own kernel processing queue. On clone failure the worker
     falls back to the master fd. The number of /dev/fuse fds therefore
     tracks the read-thread count. cloned_fds are closed only AFTER both
     thread pools are fully torn down, so no in-flight reply on a process
     thread can writev() to a closed (or recycled) fd. */
  worker_fds.reserve(read_thread_count);
  for(int i = 0; i < read_thread_count; i++)
    {
      int fd = se_->fd;
      if(clone_fd_ && (i > 0))
        {
          int cloned = ::_clone_devfuse_fd(se_->fd);
          if(cloned != -1)
            {
              fd = cloned;
              cloned_fds.push_back(cloned);
            }
          else
            {
              SysLog::warning("fuse: FUSE_DEV_IOC_CLONE failed for read "
                              "worker {} - {} ({}); falling back to shared fd",
                              i,strerror(errno),errno);
            }
        }
      worker_fds.push_back(fd);
    }

  if(process_thread_count > 0)
    process_tp = std::make_shared<ThreadPool>(process_thread_count,
                                              process_thread_queue_depth,
                                              "fuse.process");

  read_tp = std::make_unique<ThreadPool>(read_thread_count,
                                         read_thread_count,
                                         "fuse.read");
  if(process_tp)
    {
      for(auto i = 0; i < read_thread_count; i++)
        read_tp->enqueue_work(AsyncWorker(se_,&finished,process_tp,worker_fds[i]));
    }
  else
    {
      for(auto i = 0; i < read_thread_count; i++)
        read_tp->enqueue_work(SyncWorker(se_,&finished,worker_fds[i],read_spin_ns_));
    }

  if(read_tp)
    read_threads = read_tp->threads();
  if(process_tp)
    process_threads = process_tp->threads();

  PinThreads::pin(read_threads,process_threads,pin_threads_type_);

  SysLog::info("read-thread-count={}; "
               "process-thread-count={}; "
               "process-thread-queue-depth={}; "
               "pin-threads={}; "
               "clone-fd={}; cloned-fds={}; read-spin-ns={};",
               read_thread_count,
               process_thread_count,
               process_thread_queue_depth,
               pin_threads_type_,
               clone_fd_,
               cloned_fds.size(),
               read_spin_ns_);

  while(!fuse_session_exited(se_))
    sem_wait(&finished);

  for(auto t : read_threads)
    pthread_cancel(t);

  /* Tear down both pools (cancel + join every worker) BEFORE closing the
     cloned fds so no in-flight reply can writev() to a closed/recycled fd. */
  read_tp.reset();
  process_tp.reset();

  for(auto fd : cloned_fds)
    ::close(fd);

  sem_destroy(&finished);

  return 0;
}

int
fuse_loop_mt(struct fuse *f_)
{
  int res;

  if(f_ == NULL)
    return -1;

  MaintenanceThread::setup();
  fuse_populate_maintenance_thread(f_);

  res = fuse_session_loop_mt(fuse_get_session(),
                             fuse_cfg.read_thread_count,
                             fuse_cfg.process_thread_count,
                             fuse_cfg.process_thread_queue_depth,
                             fuse_cfg.pin_threads,
                             fuse_cfg.clone_fd,
                             fuse_cfg.read_spin_ns);

  MaintenanceThread::stop();

  return res;
}
