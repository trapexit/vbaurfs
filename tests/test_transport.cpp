// CT-033: transport error-path tests. Drives ConnectionPool over a real TCP
// socket against an in-process scripted fake server, covering error paths the
// unit binary (common.o only) cannot reach:
//   - handshake ACK status parse (AuthFailed / VersionMismatch)
//   - reader_loop unexpected request-id/opcode -> EPROTO fail
//   - pool acquire after a broken connection re-establishes a working one
// The fake server speaks the real wire format (BE-encoded header) so the
// pool's reader accepts frames up to the point the script sabotages them.

#include "test_main.hpp"

#include "common.hpp"
#include "connection_pool.hpp"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <cerrno>
#include <cstdlib>
#include <chrono>
#include <csignal>
#include <unistd.h>
#include <thread>
#include <vector>

namespace
{

using namespace vbaurfs;

[[noreturn]] void
test_abort(const char *what)
{
  throw std::system_error(errno,std::generic_category(),what);
}

int
listen_local(uint16_t &port_out)
{
  int fd = ::socket(AF_INET,SOCK_STREAM,0);
  if(fd < 0)
    test_abort("socket");
  sockaddr_in addr{};
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = 0;
  if(::bind(fd,reinterpret_cast<sockaddr *>(&addr),sizeof(addr)) != 0)
    test_abort("bind");
  socklen_t len = sizeof(addr);
  if(::getsockname(fd,reinterpret_cast<sockaddr *>(&addr),&len) != 0)
    test_abort("getsockname");
  port_out = ntohs(addr.sin_port);
  if(::listen(fd,4) != 0)
    test_abort("listen");
  return fd;
}

int
accept_one(int listen_fd)
{
  sockaddr_in peer{};
  socklen_t len = sizeof(peer);
  int fd = ::accept(listen_fd,reinterpret_cast<sockaddr *>(&peer),&len);
  return fd;
}

void
put_be16(std::vector<uint8_t> &b,const uint16_t v)
{
  b.push_back(v >> 8);
  b.push_back(v & 0xff);
}

void
put_be32(std::vector<uint8_t> &b,const uint32_t v)
{
  for(int s = 24; s >= 0; s -= 8)
    b.push_back((v >> s) & 0xff);
}

void
put_be64(std::vector<uint8_t> &b,const uint64_t v)
{
  for(int s = 56; s >= 0; s -= 8)
    b.push_back((v >> s) & 0xff);
}

uint64_t
metric_count_value(const std::string &dump,const std::string &metric)
{
  const std::string name = "counter," + metric + ",";
  const size_t start = dump.find(name);
  if(start == std::string::npos)
    return 0;
  const size_t count = start + name.size();
  const size_t count_end = dump.find(',',count);
  const size_t total = (count_end == std::string::npos) ?
                       std::string::npos : count_end + 1;
  const size_t end = dump.find(',',total);
  return std::stoull(dump.substr(total,end - total));
}

uint64_t
direct_path_count(const std::string &dump)
{
  return metric_count_value(dump,"transport.send.direct") +
         metric_count_value(dump,"transport.send.direct_deferred");
}

std::vector<uint8_t>
wire_header(const uint16_t opcode,
            const uint64_t request_id,
            const int32_t status,
            const uint32_t payload_size)
{
  std::vector<uint8_t> b;
  put_be32(b,kProtocolMagic);
  put_be16(b,kProtocolVersion);
  put_be16(b,opcode);
  put_be64(b,request_id);
  put_be32(b,static_cast<uint32_t>(status));
  put_be32(b,payload_size);
  put_be32(b,0);
  put_be32(b,0);
  return b;
}

std::vector<uint8_t>
handshake_ack(const uint16_t status)
{
  std::vector<uint8_t> b;
  put_be32(b,kHandshakeMagic);
  put_be16(b,kProtocolVersion);
  put_be16(b,status);
  return b;
}

// Wire size of a handshake for the fixed test token "token".
constexpr size_t kTestHandshakeSize = 28 + sizeof("token") - 1;

void
send_all(const int fd,const std::vector<uint8_t> &data)
{
  size_t sent = 0;
  while(sent < data.size())
    {
      const ssize_t n = ::send(fd,data.data() + sent,data.size() - sent,0);
      if(n <= 0)
        return;
      sent += static_cast<size_t>(n);
    }
}

bool
recv_all(const int fd,uint8_t *data,const size_t size)
{
  size_t got = 0;
  while(got < size)
    {
      const ssize_t n = ::recv(fd,data + got,size - got,0);
      if(n <= 0)
        return false;
      got += static_cast<size_t>(n);
    }
  return true;
}

// Shared late-response peer script: handshake, consume two requests, send
// the late reply to request 1 (8 bytes of 0xAA) then request 2's 1-byte
// reply, hold the connection ~2s, close. Used by both late-response tests.
void
run_late_response_peer(int cfd)
{
  std::vector<uint8_t> buf(kTestHandshakeSize);
  if(!recv_all(cfd,buf.data(),buf.size()))
    {
      ::close(cfd);
      return;
    }
  send_all(cfd,handshake_ack(0));
  std::vector<uint8_t> req1(32);
  if(!recv_all(cfd,req1.data(),req1.size()))
    {
      ::close(cfd);
      return;
    }
  std::vector<uint8_t> req2(32);
  if(recv_all(cfd,req2.data(),req2.size()))
    {
      std::vector<uint8_t> h1 =
        wire_header(static_cast<uint16_t>(Opcode::GetAttr),1,0,8);
      send_all(cfd,h1);
      send_all(cfd,std::vector<uint8_t>{0xAAu,0xAAu,0xAAu,0xAAu,0xAAu,0xAAu,0xAAu,0xAAu});
      std::vector<uint8_t> h2 =
        wire_header(static_cast<uint16_t>(Opcode::GetAttr),2,0,1);
      send_all(cfd,h2);
      send_all(cfd,std::vector<uint8_t>{0x2Cu});
    }
  std::this_thread::sleep_for(std::chrono::seconds(2));
  ::close(cfd);
}

// Scripted fake server: reads the handshake, sends `ack_status`, then serves
// `good_replies` valid GetAttr stat replies (kStatWireSize payload, status 0) and
// after that replies to every further request with an UNKNOWN request id and
// UNKNOWN opcode (reader must classify as EPROTO and fail the transport).

void
fake_server(int client_fd,
            const uint16_t ack_status,
            const size_t good_replies)
{
  std::vector<uint8_t> buf(kTestHandshakeSize);
  if(!recv_all(client_fd,buf.data(),buf.size()))
    {
      ::close(client_fd);
      return;
    }
  send_all(client_fd,handshake_ack(ack_status));
  if(ack_status != kHandshakeAckOk)
    {
      ::close(client_fd);
      return;
    }
  // A valid stat reply payload is kStatWireSize zero bytes (fields unchecked
  // by the reader's framing; the caller of this test only checks transport fate).
  std::vector<uint8_t> stat_payload(kStatWireSize,0);
  size_t served = 0;
  std::vector<uint8_t> hdr(32);
  for(;;)
    {
      if(!recv_all(client_fd,hdr.data(),hdr.size()))
        break;
      const uint32_t psize =
        (uint32_t(hdr[20]) << 24) | (uint32_t(hdr[21]) << 16) |
        (uint32_t(hdr[22]) << 8) | uint32_t(hdr[23]);
      std::vector<uint8_t> body(psize);
      if(psize && !recv_all(client_fd,body.data(),body.size()))
        break;
      std::vector<uint8_t> reply;
      // Echo the incoming request id (the reader dispatches by id); a fixed
      // id would mis-dispatch concurrent/sequential requests.
      const uint64_t request_id =
        (uint64_t(hdr[8]) << 56) | (uint64_t(hdr[9]) << 48) |
        (uint64_t(hdr[10]) << 40) | (uint64_t(hdr[11]) << 32) |
        (uint64_t(hdr[12]) << 24) | (uint64_t(hdr[13]) << 16) |
        (uint64_t(hdr[14]) << 8) | uint64_t(hdr[15]);
      if(served < good_replies)
        {
          reply = wire_header(2,request_id,0,kStatWireSize);
          reply.insert(reply.end(),stat_payload.begin(),stat_payload.end());
          ++served;
        }
      else
        {
          // The reply echoes the request id but changes its opcode: a known id
          // with an unknown reply opcode must take the opcode-mismatch path.
          const uint16_t in_opcode = uint16_t(hdr[6] << 8) | uint16_t(hdr[7]);
          reply = wire_header(in_opcode == 0 ? 999 : in_opcode + 1000,
                              request_id,0,0);
        }
      send_all(client_fd,reply);
    }
  ::close(client_fd);
}

// Runs one scenario end-to-end: listener + fake-server thread + pool.
struct Scenario
{
  uint16_t port = 0;
  int listen_fd = -1;
  std::thread server_thread;

  Scenario() = default;
  ~Scenario()
  {
    if(listen_fd >= 0)
      {
        ::shutdown(listen_fd,SHUT_RDWR);
        ::close(listen_fd);
        listen_fd = -1;
      }
    if(server_thread.joinable())
      server_thread.join();
  }

  Scenario(const Scenario &) = delete;
  Scenario &operator=(const Scenario &) = delete;

  void
  start(const uint16_t ack_status,
        const size_t good_replies)
  {
    listen_fd = listen_local(port);
    server_thread = std::thread([=] {
        int cfd = accept_one(listen_fd);
        if(cfd >= 0)
          fake_server(cfd,ack_status,good_replies);
      });
  }






};

// RAII guard: shuts down + closes the listener fd, then joins the server
// thread, on scope exit - including the early return a failing CHECK takes.
// Without it a mid-test failure leaves a joinable std::thread and
// std::terminate fires at scope teardown, masking the real failure.
struct ListenerThreadGuard
{
  int listen_fd = -1;
  std::thread server_thread;

  ListenerThreadGuard() = default;
  ListenerThreadGuard(const ListenerThreadGuard &) = delete;
  ListenerThreadGuard &operator=(const ListenerThreadGuard &) = delete;

  ~ListenerThreadGuard()
  {
    if(listen_fd >= 0)
      {
        ::shutdown(listen_fd,SHUT_RDWR);
        ::close(listen_fd);
      }
    if(server_thread.joinable())
      server_thread.join();
  }
};

// The client binary ignores SIGPIPE (client.cpp main); do the same so a
// peer that closes on a corrupt frame fails a CHECK instead of killing the
// whole test process.
struct SigpipeIgnore
{
  void (*previous)(int) = ::signal(SIGPIPE,SIG_IGN);
  ~SigpipeIgnore() { ::signal(SIGPIPE,previous); }
};

} // namespace

TEST_CASE(test_pool_handshake_rejects_auth_failed)
{
  Scenario sc;
  sc.start(kHandshakeAckAuthFailed,0);
  try
    {
      ConnectionPool pool("127.0.0.1",sc.port,1,1,5,"token");
      bool threw = false;
      std::string what;
      try
        {
          pool.warmup();
        }
      catch(const std::exception &e)
        {
          threw = true;
          what = e.what();
        }
      CHECK(threw);
      CHECK(what.find("authentication failed") != std::string::npos);
    }
  catch(const std::exception &e)
    {
      CHECK(!"pool construction threw");
      (void)e;
    }
}

TEST_CASE(test_pool_handshake_rejects_version_mismatch)
{
  Scenario sc;
  sc.start(kHandshakeAckVersionMismatch,0);
  try
    {
      ConnectionPool pool("127.0.0.1",sc.port,1,1,5,"token");
      bool threw = false;
      std::string what;
      try
        {
          pool.warmup();
        }
      catch(const std::exception &e)
        {
          threw = true;
          what = e.what();
        }
      CHECK(threw);
      CHECK(what.find("protocol version mismatch") != std::string::npos);
    }
  catch(const std::exception &e)
    {
      CHECK(!"pool construction threw");
      (void)e;
    }
}

TEST_CASE(test_pool_reader_fails_on_unexpected_request_id)
{
  Scenario sc;
  sc.start(kHandshakeAckOk,0);
  try
    {
      ConnectionPool pool("127.0.0.1",sc.port,1,1,5,"token");
      pool.warmup();
      bool threw = false;
      try
        {
          ClientRequest req =
            pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                               RequestCredentials{});
          req.wait();
        }
      catch(const std::exception &)
        {
          threw = true;
        }
      CHECK(threw);
    }
  catch(const std::exception &e)
    {
      CHECK(!"pool construction threw");
      (void)e;
    }
}

TEST_CASE(test_pool_serves_valid_reply_then_fails_on_bad_frame)
{
  Scenario sc;
  sc.start(kHandshakeAckOk,1);
  try
    {
      ConnectionPool pool("127.0.0.1",sc.port,1,1,5,"token");
      pool.warmup();
      {
        ClientRequest req =
          pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                             RequestCredentials{});
        RawByteBuffer payload = req.wait();
        CHECK_EQ(payload.size(),kStatWireSize);
      }
      {
        bool threw = false;
        try
          {
            ClientRequest req =
              pool.start_request(2,Opcode::GetAttr,std::vector<uint8_t>(),
                                 RequestCredentials{});
            req.wait();
          }
        catch(const std::exception &)
          {
            threw = true;
          }
        CHECK(threw);
      }
    }
  catch(const std::exception &e)
    {
      CHECK(!"pool construction threw");
      (void)e;
    }
}

// CT-004 / PR-009: fuse_guard negates an unvalidated peer-authored errnum;
// INT32_MIN negation is signed-overflow UB and out-of-band values would reach
// the kernel. fuse_guard itself is TU-private to client.cpp, so this pins the
// contract at the wire boundary the value actually comes from: a peer reply
// carrying status INT32_MIN must surface as a clean error, not UB/corruption.
// (The UB fix itself is in client.cpp fuse_guard; this test guards the decode
// path so the hostile status cannot silently become a positive errno.)
// CT-004 / PR-009: unit-test the shared mapping helper that fuse_guard now
// uses (defined in common.hpp, linked via common.o).
TEST_CASE(test_fuse_status_from_errnum)
{
  using vbaurfs::RpcError;
  CHECK_EQ(RpcError::fuse_status_from_errnum(EBADF),-EBADF);
  CHECK_EQ(RpcError::fuse_status_from_errnum(5),-5);
  CHECK_EQ(RpcError::fuse_status_from_errnum(4095),-4095);
  CHECK_EQ(RpcError::fuse_status_from_errnum(0),-EIO);
  CHECK_EQ(RpcError::fuse_status_from_errnum(-5),-EIO);
  CHECK_EQ(RpcError::fuse_status_from_errnum(4096),-EIO);
  CHECK_EQ(RpcError::fuse_status_from_errnum(INT32_MIN),-EIO);
}

// CT-014 / PR-081: metric slow paths must go inert after registry
// destruction. The seam forces the destroyed state, then emissions through
// every overload shape must leave the registry untouched (lookup-only
// seam asserts nothing was registered). Failing-before: with the guards
// removed, the emissions register their names in the live registry and the
// registration CHECKs fail - verified with a guard-stripped metrics.cpp
// mutant (see the CT-014 resolution for the exact CHECK that fires).
TEST_CASE(test_metric_slow_paths_inert_after_destroy)
{
  using namespace vbaurfs::detail;
  // Enable first: the seam flips the registry's _enabled snapshot so the
  // lookup seam can see registrations; the guard under test gates the slow
  // overloads themselves, independent of this flag.
  set_metrics_enabled_for_test();
  set_registry_destroyed_for_test();
  // All four overload shapes must be inert: with the guards present the
  // names never reach the registry, so none of them may be registered.
  metric_count_slow("test.inert.counter",1);
  const std::string string_name = "test.inert.counter.string";
  metric_count_slow(string_name,1);
  metric_observe_slow("test.inert.summary",5);
  metric_observe_slow(string_name,5);
  CHECK(!registered_for_test("test.inert.counter"));
  CHECK(!registered_for_test("test.inert.counter.string"));
  CHECK(!summary_registered_for_test("test.inert.summary"));
  CHECK(!summary_registered_for_test(string_name));
  clear_registry_destroyed_for_test();
  // Sanity for the seams: with the flag cleared, a normal emission
  // registers normally.
  metric_count_slow("test.inert.control",1);
  CHECK(registered_for_test("test.inert.control"));
  // Restore: metrics disabled again so later tests / the atexit dump see the
  // default state.
  set_metrics_disabled_for_test();
}

// CT-045 / PR-154: sink overflow - a response larger than the caller's
// direct-read sink must be consumed off the wire (stream stays in sync)
// and fail the request cleanly, not hang or desync the connection.
// Failing-before: without the discard loop the reader would leave payload
// bytes in the stream and mis-frame the NEXT response (the second request
// would fail with framing/EPROTO instead of succeeding).
TEST_CASE(test_pool_sink_overflow_discards_and_stays_in_sync)
{
  Scenario sc;
  sc.start(kHandshakeAckOk,2);
  try
    {
      ConnectionPool pool("127.0.0.1",sc.port,1,1,5,"token");
      pool.warmup();
      uint8_t sink[8];
      bool threw = false;
      try
        {
          ClientRequest req =
            pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                               sink,sizeof(sink),
                               nullptr,
                               RequestCredentials{});
          req.wait();
        }
      catch(const std::exception &)
        {
          threw = true;
        }
      CHECK(threw);
      // The wire must still be in sync: a fresh normal request on the same
      // healthy connection (max_connections=1) must succeed.
      bool second_ok = false;
      try
        {
          ClientRequest req =
            pool.start_request(2,Opcode::GetAttr,std::vector<uint8_t>(),
                               RequestCredentials{});
          RawByteBuffer payload = req.wait();
          second_ok = (payload.size() == kStatWireSize);
        }
      catch(const std::exception &)
        {
        }
      CHECK(second_ok);
    }
  catch(const std::exception &e)
    {
      CHECK(!"pool construction threw");
      (void)e;
    }
}

// CT-045 / PR-154: request deadline - with a deadline set and a
// never-replying server, wait() must throw "request deadline exceeded"
// within the deadline (not hang). The sink-detach half of the branch is
// NOT observable in this harness (it needs ASan to catch a late fill of
// freed stack); see the CT-045 resolution for that limit.
TEST_CASE(test_pool_request_deadline_throws_within_deadline)
{
  // The deadline needs a silent peer: a bare listener that consumes the
  // handshake and then never replies (Scenario with good_replies=0 would
  // echo bad ids and fail the transport with EPROTO before the deadline).
  uint16_t port = 0;
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd] {
      int cfd = accept_one(listen_fd);
      if(cfd < 0)
        return;
      std::vector<uint8_t> buf(kTestHandshakeSize);
      if(recv_all(cfd,buf.data(),buf.size()))
        send_all(cfd,handshake_ack(0));
      // Never reply: hold the connection open until the test closes it.
      std::this_thread::sleep_for(std::chrono::seconds(10));
      ::close(cfd);
    });
  bool threw = false;
  std::string what;
  const auto t0 = std::chrono::steady_clock::now();
  try
    {
      set_request_deadline_ms(150);
      ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
      pool.warmup();
      ClientRequest req =
        pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                           RequestCredentials{});
      req.wait();
    }
  catch(const std::exception &e)
    {
      threw = true;
      what = e.what();
    }
  const auto elapsed_ms =
    std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::steady_clock::now() - t0).count();
  set_request_deadline_ms(0);
  CHECK(threw);
  CHECK(what.find("request deadline exceeded") != std::string::npos);
  CHECK(elapsed_ms < 5000);
}

// CT-033 / PR-154 (remaining): sink detach + late response. The waiter
// abandons at the deadline (sink nulled), then the server's LATE reply
// must be consumed off the wire (sink_null path) so the stream stays in
// sync - the follow-up request on the same connection must get a
// correct reply rather than the late payload.
TEST_CASE(test_pool_late_response_after_deadline_detached_sink)
{
  uint16_t port = 0;
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd] {
      const int cfd = accept_one(listen_fd);
      if(cfd >= 0)
        run_late_response_peer(cfd);
    });
  set_request_deadline_ms(150);
  ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
  pool.warmup();
  bool first_threw = false;
  try
    {
      ClientRequest req1 =
        pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                           RequestCredentials{});
      // Give the server time to release the LATE reply right after the
      // deadline fires; the reply arrives while the waiter is unwinding
      // or shortly after - the detached sink must force the discard path.
      req1.wait();
    }
  catch(const std::exception &)
    {
      first_threw = true;
    }
  CHECK(first_threw);
  // The late 8-byte payload must have been consumed: request 2 gets its
  // own 1-byte reply, not bytes from request 1's payload.
  ClientRequest req2 =
    pool.start_request(2,Opcode::GetAttr,std::vector<uint8_t>(),
                       RequestCredentials{});
  RawByteBuffer payload2 = req2.wait();
  CHECK(payload2.size() == 1);
  CHECK(payload2.data()[0] == 0x2c);
  set_request_deadline_ms(0);
}

// CT-033 detach-mutant canary: same scenario as
// test_pool_late_response_after_deadline_detached_sink but request 1
// starts WITH an 8-byte sink attached. The deadline must detach it
// (_wait_for_request_completion deadline-detach block); a mutant that skips the detach would
// make the reader write the late 8-byte reply into the abandoned stack
// sink (stale-pointer write; on ASan, use-after-stack) instead of the
// discard path. The visible contract here: the LATE bytes must not
// reach the sink AND request 2 must still get its own 1-byte reply.
TEST_CASE(test_pool_late_response_after_deadline_attached_sink_discarded)
{
  uint16_t port = 0;
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd] {
      const int cfd = accept_one(listen_fd);
      if(cfd >= 0)
        run_late_response_peer(cfd);
    });
  set_request_deadline_ms(150);
  ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
  pool.warmup();
  uint8_t sink[8];
  std::memset(sink,0x55,sizeof(sink));
  bool first_threw = false;
  try
    {
      ClientRequest req1 =
        pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                           sink,sizeof(sink),nullptr,
                           RequestCredentials{});
      req1.wait();
    }
  catch(const std::exception &)
    {
      first_threw = true;
    }
  CHECK(first_threw);
  ClientRequest req2 =
    pool.start_request(2,Opcode::GetAttr,std::vector<uint8_t>(),
                       RequestCredentials{});
  RawByteBuffer payload2 = req2.wait();
  CHECK(payload2.size() == 1);
  CHECK(payload2.data()[0] == 0x2c);
  // Poison-check AFTER the late reply must have been consumed (the
  // server sends it right after request 2's header): the abandoned
  // sink must still hold the 0x55 poison - the late reply took the
  // discard path, not the sink.
  for(const uint8_t b : sink)
    CHECK(b == 0x55);
  set_request_deadline_ms(0);
}

// CT-045 / PR-154 (remaining): pool recovery across an idle gap. With
// idle_connection_timeout_seconds=1 and min=1, a connection left idle
// past the threshold must not poison the pool: a follow-up request
// still succeeds (fresh connection opened or idle one reused, and the
// acquire/prune path runs safely either way). This does NOT pin
// eviction itself - the mutant run (prune_idle_locked early-returned)
// still passed, because no public observable distinguishes
// pruned-then-reopened from never-pruned; idle-eviction bookkeeping
// stays under Remaining (see the CT-045 record).
TEST_CASE(test_pool_recovery_after_idle_gap)
{
  uint16_t port = 0;
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  // Echo server that keeps serving replies until the test ends.
  std::vector<std::thread> handlers;
  guard.server_thread = std::thread([listen_fd = guard.listen_fd,&handlers] {
      for(;;)
        {
          int cfd = accept_one(listen_fd);
          if(cfd < 0)
            return;
          handlers.emplace_back([cfd] {
              std::vector<uint8_t> buf(kTestHandshakeSize);
              if(!recv_all(cfd,buf.data(),buf.size()))
                {
                  ::close(cfd);
                  return;
                }
              send_all(cfd,handshake_ack(0));
              // Serve replies until the client hangs up.
              for(;;)
                {
                  std::vector<uint8_t> hdr(32);
                  if(!recv_all(cfd,hdr.data(),hdr.size()))
                    break;
                  const uint64_t rid =
                    (uint64_t(hdr[8]) << 56) | (uint64_t(hdr[9]) << 48) |
                    (uint64_t(hdr[10]) << 40) | (uint64_t(hdr[11]) << 32) |
                    (uint64_t(hdr[12]) << 24) | (uint64_t(hdr[13]) << 16) |
                    (uint64_t(hdr[14]) << 8) | uint64_t(hdr[15]);
                  std::vector<uint8_t> h =
                    wire_header(static_cast<uint16_t>(Opcode::GetAttr),rid,0,1);
                  send_all(cfd,h);
                  send_all(cfd,std::vector<uint8_t>{0x2Cu});
                }
              ::close(cfd);
          });
        }
    });
  set_request_deadline_ms(2000);
  {
    ConnectionPool pool("127.0.0.1",port,1,4,1,"token");
    pool.warmup();
    // Request 1: establishes a connection, gets served.
    ClientRequest req1 =
      pool.start_request(1,Opcode::GetAttr,std::vector<uint8_t>(),
                         RequestCredentials{});
    RawByteBuffer p1 = req1.wait();
    CHECK(p1.size() == 1);
    // Idle past the 1s eviction threshold (2s, comfortably past it).
    std::this_thread::sleep_for(std::chrono::seconds(2));
    // Request 2: acquire must prune the idle connection (down to min
    // is allowed; the evicted one was above min) and open/reuse a
    // fresh one; the request must still succeed.
    ClientRequest req2 =
      pool.start_request(2,Opcode::GetAttr,std::vector<uint8_t>(),
                         RequestCredentials{});
    RawByteBuffer p2 = req2.wait();
    CHECK(p2.size() == 1);
    CHECK(p2.data()[0] == 0x2c);
  }
  set_request_deadline_ms(0);
  // Stop the acceptor FIRST: shutdown+close the listener and join the
  // acceptor thread before touching `handlers` - the acceptor holds
  // &handlers and may emplace_back while we iterate it otherwise
  // (data race), and `handlers` (declared after the guard) would
  // otherwise be destroyed before the guard's dtor closes the
  // listener. Then join the per-connection handlers: each exits when
  // the client side of its connection closes during pool destruction.
  if(guard.listen_fd >= 0)
    {
      ::shutdown(guard.listen_fd,SHUT_RDWR);
      ::close(guard.listen_fd);
      guard.listen_fd = -1;
    }
  if(guard.server_thread.joinable())
    guard.server_thread.join();
  for(auto &h : handlers)
    if(h.joinable())
      h.join();
}

// CT-045 / PR-154: _write_fully budget re-arm - a handshake write that
// stalls (client send buffer full / slow reader) must produce a clean
// timeout error (not an infinite hang and not a spurious short-write
// success). Drive it with a listener that never reads the handshake; a
// 1 MiB token guarantees the write fills the socket buffer and blocks;
// the 10 s handshake-write deadline (kHandshakeAckTimeoutNs,
// connection_pool.cpp:247) bounds the connect, which must fail with a
// timeout error mentioning the handshake write. NOTE: this leg pins
// the upper bound only - it would also pass against an arm-once
// mutant (fresh full budget per blocking write looks the same on a
// fully-stalled peer); see the CT-045 record for why the re-arm
// mechanism itself stays under Remaining.
TEST_CASE(test_pool_handshake_write_timeout_on_unread_socket)
{
  uint16_t port = 0;
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  // Accept but never read: the client's handshake write stalls in the
  // socket buffer. Keep the peer open well past the client's 10-second
  // deadline: closing at the same deadline races the expected ETIMEDOUT
  // with a peer-induced EPIPE/ECONNRESET. The fallback close still bounds
  // a broken client that fails to observe its own deadline.
  guard.server_thread = std::thread([listen_fd = guard.listen_fd] {
      int cfd = accept_one(listen_fd);
      if(cfd < 0)
        return;
      std::this_thread::sleep_for(std::chrono::seconds(30));
      ::close(cfd);
    });
  const std::string big_token(1 << 20,'x');
  bool threw = false;
  std::string what;
  const auto t0 = std::chrono::steady_clock::now();
  try
    {
      ConnectionPool pool("127.0.0.1",port,1,1,5,big_token);
      pool.warmup();
    }
  catch(const std::exception &e)
    {
      threw = true;
      what = e.what();
    }
  const auto elapsed_ms =
    std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::steady_clock::now() - t0).count();
  CHECK(threw);
  CHECK(elapsed_ms < 30000);
  CHECK(what.find("timed out") != std::string::npos);
}

// A small suffix request uses the same caller-thread direct send as an
// unsuffixed request when it is the sole outstanding request; a suffix above
// the 64 KiB bound must stay queued for the sender. The peer validates the
// complete prefix+suffix bytes so the
// direct-path discriminator cannot pass by sending an empty or malformed
// suffix. Existing direct/deferred counters distinguish the two paths.
TEST_CASE(test_pool_small_suffix_direct_send_boundary)
{
  constexpr size_t kSmallSuffix = 64U * 1024U;
  constexpr size_t kLargeSuffix = kSmallSuffix + 1;
  const std::vector<uint8_t> small_prefix(19,0x31);
  const std::vector<uint8_t> large_prefix(23,0x71);
  std::vector<uint8_t> small_suffix(kSmallSuffix);
  std::vector<uint8_t> large_suffix(kLargeSuffix);
  for(size_t i = 0; i < small_suffix.size(); ++i)
    small_suffix[i] = static_cast<uint8_t>((i * 17U) + 3U);
  for(size_t i = 0; i < large_suffix.size(); ++i)
    large_suffix[i] = static_cast<uint8_t>((i * 29U) + 5U);

  uint16_t port = 0;
  std::atomic<int> corrupt{0};
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd,&corrupt,
                                    &small_prefix,&large_prefix,
                                    &small_suffix,&large_suffix] {
      const int cfd = accept_one(listen_fd);
      if(cfd < 0)
        return;
      std::vector<uint8_t> buf(kTestHandshakeSize);
      if(!recv_all(cfd,buf.data(),buf.size()))
        {
          ::close(cfd);
          return;
        }
      send_all(cfd,handshake_ack(0));
      for(uint64_t rid = 1; rid <= 2; ++rid)
        {
          std::vector<uint8_t> hdr(32);
          if(!recv_all(cfd,hdr.data(),hdr.size()))
            {
              corrupt.fetch_add(1);
              break;
            }
          const uint32_t psize =
            (uint32_t(hdr[20]) << 24) | (uint32_t(hdr[21]) << 16) |
            (uint32_t(hdr[22]) << 8) | uint32_t(hdr[23]);
          const auto &prefix = (rid == 1) ? small_prefix : large_prefix;
          const auto &suffix = (rid == 1) ? small_suffix : large_suffix;
          if(psize != (prefix.size() + suffix.size()))
            {
              corrupt.fetch_add(1);
              break;
            }
          std::vector<uint8_t> body(psize);
          if(!recv_all(cfd,body.data(),body.size()))
            {
              corrupt.fetch_add(1);
              break;
            }
          if(!std::equal(prefix.begin(),prefix.end(),body.begin()) ||
             !std::equal(suffix.begin(),suffix.end(),body.begin() + prefix.size()))
            corrupt.fetch_add(1);
          send_all(cfd,wire_header(static_cast<uint16_t>(Opcode::GetAttr),rid,0,0));
        }
      // Keep the peer open until pool teardown, so a close cannot fail a
      // response before the client reader has published it.
      std::vector<uint8_t> hdr(32);
      (void)recv_all(cfd,hdr.data(),hdr.size());
      ::close(cfd);
    });

  set_request_deadline_ms(5000);
  if(metrics_enabled())
    detail::set_metrics_enabled_for_test();
  std::string before_dump;
  std::string small_dump;
  std::string large_dump;
  {
    ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
    pool.warmup();
    // g_metrics_enabled is initialized from the environment before main.
    // make test repeats this suite with VBAURFS_METRICS=1 to pin the
    // direct/sender split; framing is checked even in an ordinary
    // metrics-off unit run.
    before_dump = detail::metrics_dump_to_string_for_test();
    ClientRequest small =
      pool.start_request(1,Opcode::GetAttr,small_prefix,
                         static_cast<const uint8_t *>(small_suffix.data()),
                         small_suffix.size(),nullptr,RequestCredentials{});
    small.wait();
    small_dump = detail::metrics_dump_to_string_for_test();
    ClientRequest large =
      pool.start_request(2,Opcode::GetAttr,large_prefix,
                         static_cast<const uint8_t *>(large_suffix.data()),
                         large_suffix.size(),nullptr,RequestCredentials{});
    large.wait();
    large_dump = detail::metrics_dump_to_string_for_test();
  }
  if(metrics_enabled())
    detail::set_metrics_disabled_for_test();
  set_request_deadline_ms(0);
  if(guard.listen_fd >= 0)
    {
      ::shutdown(guard.listen_fd,SHUT_RDWR);
      ::close(guard.listen_fd);
      guard.listen_fd = -1;
    }
  if(guard.server_thread.joinable())
    guard.server_thread.join();
  CHECK_EQ(corrupt.load(),0);
  if(metrics_enabled())
    {
      CHECK_EQ(direct_path_count(small_dump),direct_path_count(before_dump) + 1);
      CHECK_EQ(direct_path_count(large_dump),direct_path_count(small_dump));
    }
}

// A non-empty small suffix goes to the sender when another request is
// outstanding, even though the prior zero-payload direct send has finished
// and drained the outbox. Withholding the first response until both frames
// arrive makes the two requests overlap deterministically. The peer checks
// every frame byte and order; the direct/deferred delta must count only the
// zero-payload request, so removing the in-flight gate fails this test.
TEST_CASE(test_pool_small_suffix_queues_with_outstanding_request)
{
  const std::vector<uint8_t> first_prefix(11,0x41);
  const std::vector<uint8_t> second_prefix(17,0x62);
  std::vector<uint8_t> second_suffix(23);
  for(size_t i = 0; i < second_suffix.size(); ++i)
    second_suffix[i] = static_cast<uint8_t>((i * 19U) + 7U);
  std::vector<std::vector<uint8_t>> expected_frames(2);
  expected_frames[0] =
    wire_header(static_cast<uint16_t>(Opcode::GetAttr),1,0,
                static_cast<uint32_t>(first_prefix.size()));
  expected_frames[0].insert(expected_frames[0].end(),
                            first_prefix.begin(),first_prefix.end());
  expected_frames[1] =
    wire_header(static_cast<uint16_t>(Opcode::GetAttr),2,0,
                static_cast<uint32_t>(second_prefix.size() + second_suffix.size()));
  expected_frames[1].insert(expected_frames[1].end(),
                            second_prefix.begin(),second_prefix.end());
  expected_frames[1].insert(expected_frames[1].end(),
                            second_suffix.begin(),second_suffix.end());
  // RequestCredentials{} encodes kInvalidCredentialID in the final two
  // header words; wire_header's zeroed response credentials differ here.
  for(auto &frame : expected_frames)
    std::fill(frame.begin() + 24,frame.begin() + 32,0xff);

  uint16_t port = 0;
  std::atomic<int> corrupt{0};
  std::atomic<int> frames_read{0};
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd,&corrupt,
                                    &frames_read,&expected_frames] {
      const int cfd = accept_one(listen_fd);
      if(cfd < 0)
        return;
      std::vector<uint8_t> handshake(kTestHandshakeSize);
      if(!recv_all(cfd,handshake.data(),handshake.size()))
        {
          ::close(cfd);
          return;
        }
      send_all(cfd,handshake_ack(0));
      for(size_t frame = 0; frame < expected_frames.size(); ++frame)
        {
          const std::vector<uint8_t> &expected = expected_frames[frame];
          std::vector<uint8_t> actual(expected.size());
          if(!recv_all(cfd,actual.data(),actual.size()))
            {
              corrupt.fetch_add(1);
              break;
            }
          if(actual != expected)
            corrupt.fetch_add(1);
          frames_read.fetch_add(1);
        }
      if(frames_read.load() == 2)
        {
          send_all(cfd,wire_header(static_cast<uint16_t>(Opcode::GetAttr),1,0,0));
          send_all(cfd,wire_header(static_cast<uint16_t>(Opcode::GetAttr),2,0,0));
        }
      std::vector<uint8_t> hdr(32);
      (void)recv_all(cfd,hdr.data(),hdr.size());
      ::close(cfd);
    });

  set_request_deadline_ms(5000);
  if(metrics_enabled())
    detail::set_metrics_enabled_for_test();
  std::string before_dump;
  std::string after_dump;
  {
    ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
    pool.warmup();
    before_dump = detail::metrics_dump_to_string_for_test();
    ClientRequest first = pool.start_request(1,Opcode::GetAttr,first_prefix,
                                             RequestCredentials{});
    // The peer has consumed every first-frame byte. Since start_request's
    // direct write has returned, its outbox is empty and _sending is clear.
    const auto first_read_deadline =
      std::chrono::steady_clock::now() + std::chrono::seconds(5);
    while((frames_read.load() == 0) &&
          (std::chrono::steady_clock::now() < first_read_deadline))
      std::this_thread::sleep_for(std::chrono::milliseconds(1));
    ClientRequest second =
      pool.start_request(2,Opcode::GetAttr,second_prefix,
                         static_cast<const uint8_t *>(second_suffix.data()),
                         second_suffix.size(),nullptr,RequestCredentials{});
    first.wait();
    second.wait();
    after_dump = detail::metrics_dump_to_string_for_test();
  }
  if(metrics_enabled())
    detail::set_metrics_disabled_for_test();
  set_request_deadline_ms(0);
  if(guard.listen_fd >= 0)
    {
      ::shutdown(guard.listen_fd,SHUT_RDWR);
      ::close(guard.listen_fd);
      guard.listen_fd = -1;
    }
  if(guard.server_thread.joinable())
    guard.server_thread.join();
  CHECK_EQ(corrupt.load(),0);
  CHECK_EQ(frames_read.load(),2);
  if(metrics_enabled())
    CHECK_EQ(direct_path_count(after_dump),direct_path_count(before_dump) + 1);
}

// A small suffix does not make the whole request small: if its prefix fills
// the socket, the direct send must requeue exactly the unsent contiguous
// bytes, ahead of the next request. The old transport queued this suffix to
// the sender, so the deferred counter is also a failing-before discriminator.
TEST_CASE(test_pool_small_suffix_partial_send_preserves_frame_and_order)
{
  constexpr size_t kPrefixSize = 1U << 20;
  constexpr size_t kSuffixSize = 4U * 1024U;
  constexpr int kSocketBuffer = 64 * 1024;
  std::vector<uint8_t> prefix(kPrefixSize,0x5a);
  std::vector<uint8_t> suffix(kSuffixSize);
  const std::vector<uint8_t> second(37,0xa6);
  for(size_t i = 0; i < suffix.size(); ++i)
    suffix[i] = static_cast<uint8_t>((i * 13U) + 7U);

  struct SmallSocketBuffers
  {
    SmallSocketBuffers() { set_tcp_socket_buffer_sizes(kSocketBuffer,kSocketBuffer); }
    ~SmallSocketBuffers()
    {
      set_tcp_socket_buffer_sizes(kDefaultTcpSocketBufferSize,kDefaultTcpSocketBufferSize);
    }
  } small_socket_buffers;

  uint16_t port = 0;
  std::atomic<int> corrupt{0};
  std::atomic<int> frames{0};
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd,&corrupt,&frames,
                                    &prefix,&suffix,&second] {
      const int cfd = accept_one(listen_fd);
      if(cfd < 0)
        return;
      std::vector<uint8_t> handshake(kTestHandshakeSize);
      if(!recv_all(cfd,handshake.data(),handshake.size()))
        {
          ::close(cfd);
          return;
        }
      send_all(cfd,handshake_ack(0));
      // Force the first caller's nonblocking send to stop with an unsent tail.
      std::this_thread::sleep_for(std::chrono::milliseconds(20));
      for(uint64_t rid = 1; rid <= 2; ++rid)
        {
          std::vector<uint8_t> hdr(32);
          if(!recv_all(cfd,hdr.data(),hdr.size()))
            {
              corrupt.fetch_add(1);
              break;
            }
          const uint32_t psize =
            (uint32_t(hdr[20]) << 24) | (uint32_t(hdr[21]) << 16) |
            (uint32_t(hdr[22]) << 8) | uint32_t(hdr[23]);
          const size_t expected = (rid == 1) ? (prefix.size() + suffix.size()) : second.size();
          if(psize != expected)
            corrupt.fetch_add(1);
          std::vector<uint8_t> body(psize);
          if(!recv_all(cfd,body.data(),body.size()))
            {
              corrupt.fetch_add(1);
              break;
            }
          if(rid == 1)
            {
              if(!std::equal(prefix.begin(),prefix.end(),body.begin()) ||
                 !std::equal(suffix.begin(),suffix.end(),body.begin() + prefix.size()))
                corrupt.fetch_add(1);
            }
          else if(!std::equal(second.begin(),second.end(),body.begin()))
            corrupt.fetch_add(1);
          frames.fetch_add(1);
          send_all(cfd,wire_header(static_cast<uint16_t>(Opcode::GetAttr),rid,0,0));
        }
      std::vector<uint8_t> hdr(32);
      (void)recv_all(cfd,hdr.data(),hdr.size());
      ::close(cfd);
    });

  set_request_deadline_ms(10000);
  if(metrics_enabled())
    detail::set_metrics_enabled_for_test();
  std::string before_dump;
  std::string after_dump;
  {
    ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
    pool.warmup();
    before_dump = detail::metrics_dump_to_string_for_test();
    ClientRequest first =
      pool.start_request(1,Opcode::GetAttr,prefix,
                         static_cast<const uint8_t *>(suffix.data()),suffix.size(),
                         nullptr,RequestCredentials{});
    ClientRequest next = pool.start_request(2,Opcode::GetAttr,second,RequestCredentials{});
    first.wait();
    next.wait();
    after_dump = detail::metrics_dump_to_string_for_test();
  }
  if(metrics_enabled())
    detail::set_metrics_disabled_for_test();
  set_request_deadline_ms(0);
  if(guard.listen_fd >= 0)
    {
      ::shutdown(guard.listen_fd,SHUT_RDWR);
      ::close(guard.listen_fd);
      guard.listen_fd = -1;
    }
  if(guard.server_thread.joinable())
    guard.server_thread.join();
  CHECK_EQ(corrupt.load(),0);
  CHECK_EQ(frames.load(),2);
  if(metrics_enabled())
    CHECK_EQ(metric_count_value(after_dump,"transport.send.direct_deferred"),
             metric_count_value(before_dump,"transport.send.direct_deferred") + 1);
}

// Direct-send frame integrity: callers on an idle connection write their
// own frame instead of waking the sender thread, guarded by _sending. Many
// callers race large frames onto a FRESH connection (sender thread just
// spawned) whose peer is not reading yet, through 64 KiB client socket
// buffers, so every 1 MiB direct write is partial and other callers queue
// behind it while it holds _sending. Two ways to splice frames are covered:
// a second writer let onto the fd (e.g. a sender whose first pass clears a
// claim it never took), and a partial frame's unsent tail queued behind
// requests that arrived during the direct write instead of ahead of them.
// The peer reads every frame and checks the header magic and that each
// payload byte matches its request id.
TEST_CASE(test_pool_direct_send_frames_never_interleave)
{
  constexpr int kIterations = 40;
  constexpr int kCallers = 8;
  constexpr size_t kPayload = 1U << 20;
  constexpr int kSocketBuffer = 64 * 1024;
  SigpipeIgnore sigpipe_ignore;
  struct SmallSocketBuffers
  {
    SmallSocketBuffers() { set_tcp_socket_buffer_sizes(kSocketBuffer,kSocketBuffer); }
    ~SmallSocketBuffers()
    {
      set_tcp_socket_buffer_sizes(kDefaultTcpSocketBufferSize,kDefaultTcpSocketBufferSize);
    }
  } small_socket_buffers;
  for(int iter = 0; iter < kIterations; ++iter)
    {
      uint16_t port = 0;
      std::atomic<int> corrupt{0};
      std::atomic<int> frames{0};
      ListenerThreadGuard guard;
      guard.listen_fd = listen_local(port);
      guard.server_thread = std::thread([listen_fd = guard.listen_fd,&corrupt,&frames] {
          int cfd = accept_one(listen_fd);
          if(cfd < 0)
            return;
          std::vector<uint8_t> buf(kTestHandshakeSize);
          if(!recv_all(cfd,buf.data(),buf.size()))
            {
              ::close(cfd);
              return;
            }
          send_all(cfd,handshake_ack(0));
          // Let the callers' writes back up before reading anything.
          std::this_thread::sleep_for(std::chrono::milliseconds(20));
          std::vector<uint8_t> hdr(32);
          std::vector<uint8_t> body;
          for(;;)
            {
              if(!recv_all(cfd,hdr.data(),hdr.size()))
                break;
              const uint32_t magic =
                (uint32_t(hdr[0]) << 24) | (uint32_t(hdr[1]) << 16) |
                (uint32_t(hdr[2]) << 8) | uint32_t(hdr[3]);
              const uint32_t psize =
                (uint32_t(hdr[20]) << 24) | (uint32_t(hdr[21]) << 16) |
                (uint32_t(hdr[22]) << 8) | uint32_t(hdr[23]);
              const uint64_t rid =
                (uint64_t(hdr[8]) << 56) | (uint64_t(hdr[9]) << 48) |
                (uint64_t(hdr[10]) << 40) | (uint64_t(hdr[11]) << 32) |
                (uint64_t(hdr[12]) << 24) | (uint64_t(hdr[13]) << 16) |
                (uint64_t(hdr[14]) << 8) | uint64_t(hdr[15]);
              if((magic != kProtocolMagic) || (psize != kPayload))
                {
                  corrupt.fetch_add(1);
                  break;
                }
              body.resize(psize);
              if(!recv_all(cfd,body.data(),body.size()))
                break;
              const uint8_t expect = static_cast<uint8_t>(rid);
              for(const uint8_t b : body)
                if(b != expect)
                  {
                    corrupt.fetch_add(1);
                    break;
                  }
              frames.fetch_add(1);
              send_all(cfd,wire_header(static_cast<uint16_t>(Opcode::GetAttr),rid,0,0));
            }
          ::close(cfd);
        });
      set_request_deadline_ms(10000);
      int failures = 0;
      {
        // Odd callers send a zero-copy suffix request, which always queues
        // for the sender and makes it flush the plain requests batched ahead
        // of it; a partial direct frame's tail queued behind those would
        // reach the wire after them. Declared before the pool so the suffix
        // buffers outlive the sender thread.
        std::vector<std::vector<uint8_t>> suffixes(kCallers);
        for(int c = 0; c < kCallers; ++c)
          suffixes[c].assign(kPayload,static_cast<uint8_t>(uint64_t(iter) * kCallers + c + 1));
        // No warmup: the first caller opens the connection, so its direct
        // write races the freshly spawned sender thread's first pass.
        ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
        std::atomic<int> failed{0};
        std::vector<std::thread> callers;
        for(int c = 0; c < kCallers; ++c)
          callers.emplace_back([&pool,&failed,&suffixes,iter,c] {
              const uint64_t rid = uint64_t(iter) * kCallers + c + 1;
              try
                {
                  ClientRequest req = (c & 1)
                    ? pool.start_request(rid,Opcode::GetAttr,std::vector<uint8_t>(),
                                         static_cast<const uint8_t *>(suffixes[c].data()),
                                         suffixes[c].size(),nullptr,RequestCredentials{})
                    : pool.start_request(rid,Opcode::GetAttr,
                                         std::vector<uint8_t>(kPayload,static_cast<uint8_t>(rid)),
                                         RequestCredentials{});
                  req.wait();
                }
              catch(...)
                {
                  failed.fetch_add(1);
                }
            });
        for(auto &t : callers)
          t.join();
        failures = failed.load();
      }
      set_request_deadline_ms(0);
      if(guard.listen_fd >= 0)
        {
          ::shutdown(guard.listen_fd,SHUT_RDWR);
          ::close(guard.listen_fd);
          guard.listen_fd = -1;
        }
      if(guard.server_thread.joinable())
        guard.server_thread.join();
      CHECK_EQ(corrupt.load(),0);
      CHECK_EQ(failures,0);
      CHECK_EQ(frames.load(),kCallers);
    }
}

// Direct sends must not block the calling thread on a full socket buffer.
// With --io-timeout-ms 0 nothing interrupts a blocking write, so a caller
// stuck there never reaches its --request-deadline-ms wait. The peer
// handshakes and then never reads; the client fires 1 MiB requests (no
// payload suffix, so each is eligible for the direct path) until well past
// what the two socket buffers can hold, then a small GetAttr with a 200 ms
// deadline must fail with EIO promptly. Run on a worker thread with a
// watchdog: a blocking direct write would otherwise hang the suite, so on
// timeout the peer socket is shut down to unwedge it and the test fails.
TEST_CASE(test_pool_direct_send_full_socket_honours_deadline)
{
  constexpr int kFillRequests = 64;
  constexpr size_t kFillPayload = 1U << 20;
  SigpipeIgnore sigpipe_ignore;
  uint16_t port = 0;
  std::atomic<int> peer_fd{-1};
  std::atomic<bool> release_peer{false};
  ListenerThreadGuard guard;
  guard.listen_fd = listen_local(port);
  guard.server_thread = std::thread([listen_fd = guard.listen_fd,&peer_fd,&release_peer] {
      int cfd = accept_one(listen_fd);
      if(cfd < 0)
        return;
      std::vector<uint8_t> buf(kTestHandshakeSize);
      if(recv_all(cfd,buf.data(),buf.size()))
        send_all(cfd,handshake_ack(0));
      peer_fd.store(cfd);
      // Never read a request; hold the connection until released.
      while(!release_peer.load())
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
      ::close(cfd);
    });
  set_request_deadline_ms(200);
  std::atomic<bool> finished{false};
  bool threw = false;
  int error_code = 0;
  int64_t elapsed_ms = -1;
  std::thread client([port,&finished,&threw,&error_code,&elapsed_ms] {
      ConnectionPool pool("127.0.0.1",port,1,1,5,"token");
      try
        {
          for(int i = 0; i < kFillRequests; ++i)
            pool.start_request(uint64_t(i) + 1,Opcode::GetAttr,
                               std::vector<uint8_t>(kFillPayload,0x5a),
                               RequestCredentials{});
          const auto t0 = std::chrono::steady_clock::now();
          try
            {
              ClientRequest req =
                pool.start_request(kFillRequests + 1,Opcode::GetAttr,
                                   std::vector<uint8_t>(),RequestCredentials{});
              req.wait();
            }
          catch(const RpcError &error)
            {
              threw = true;
              error_code = error.errnum();
            }
          elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - t0).count();
        }
      catch(...)
        {
        }
      finished.store(true);
    });
  const auto watchdog = std::chrono::steady_clock::now() + std::chrono::seconds(10);
  while(!finished.load() && (std::chrono::steady_clock::now() < watchdog))
    std::this_thread::sleep_for(std::chrono::milliseconds(10));
  const bool hung = !finished.load();
  if(hung)
    {
      // Unwedge the blocked write so the client thread can be joined.
      const int cfd = peer_fd.load();
      if(cfd >= 0)
        ::shutdown(cfd,SHUT_RDWR);
    }
  release_peer.store(true);
  client.join();
  set_request_deadline_ms(0);
  CHECK(!hung);
  CHECK(threw);
  CHECK_EQ(error_code,EIO);
  CHECK(elapsed_ms >= 0);
  CHECK(elapsed_ms < 1000);
}

// CT-046 / PR-026: pin the batch-rollback arithmetic (pure helper
// batch_rollback_not_admitted, common.hpp). Failing-before proof: a
// scratch mutant of the helper returning the FULL batch_size (the
// pre-CT-006 behavior) fails this test at the first CHECK, and the real
// defect it models (double-decrement of already-admitted items) pinned
// active_workers above 0 and deadlocked the drain wait.
TEST_CASE(test_batch_rollback_not_admitted)
{
  using vbaurfs::batch_rollback_not_admitted;
  // Nothing admitted -> roll back everything.
  CHECK_EQ(batch_rollback_not_admitted(8,0),8u);
  // Fully admitted -> nothing to roll back.
  CHECK_EQ(batch_rollback_not_admitted(8,8),0u);
  // Partially admitted -> only the remainder.
  CHECK_EQ(batch_rollback_not_admitted(8,3),5u);
  // Enqueued beyond batch (defensive; submit_batch never does this).
  CHECK_EQ(batch_rollback_not_admitted(8,12),0u);
  // Degenerate empty batch.
  CHECK_EQ(batch_rollback_not_admitted(0,0),0u);
}

// CT-034 / PR-155: first metrics-subsystem coverage. Pins the env-grammar
// parsers and the registry's CSV dump format through the CT-034 test seams.
// Failing-before (this CT): no test touched any metric_* symbol or dump
// format; the parsers' clamp/case rules and the dump's header line were
// unpinned, and a grammar or format regression shipped green.
TEST_CASE(test_metrics_env_parsers_and_dump_format)
{
  using namespace vbaurfs::detail;
  // _parse_metrics_enabled grammar: exact-case accept list, everything
  // else (incl. empty/null) disabled.
  CHECK(parse_metrics_enabled_for_test("1"));
  CHECK(parse_metrics_enabled_for_test("true"));
  CHECK(parse_metrics_enabled_for_test("TRUE"));
  CHECK(parse_metrics_enabled_for_test("yes"));
  CHECK(parse_metrics_enabled_for_test("YES"));
  CHECK(parse_metrics_enabled_for_test("on"));
  CHECK(parse_metrics_enabled_for_test("ON"));
  CHECK(!parse_metrics_enabled_for_test(nullptr));
  CHECK(!parse_metrics_enabled_for_test(""));
  CHECK(!parse_metrics_enabled_for_test("0"));
  CHECK(!parse_metrics_enabled_for_test("True"));
  CHECK(!parse_metrics_enabled_for_test("yes "));
  CHECK(!parse_metrics_enabled_for_test("onwards"));

  // _parse_interval_seconds: full-string decimal only, clamped at one day.
  CHECK_EQ(parse_interval_seconds_for_test(nullptr),0u);
  CHECK_EQ(parse_interval_seconds_for_test(""),0u);
  CHECK_EQ(parse_interval_seconds_for_test("abc"),0u);
  CHECK_EQ(parse_interval_seconds_for_test("12x"),0u);
  CHECK_EQ(parse_interval_seconds_for_test(" 5"),5u);  // strtoull skips leading ws
  CHECK_EQ(parse_interval_seconds_for_test("0"),0u);
  CHECK_EQ(parse_interval_seconds_for_test("30"),30u);
  CHECK_EQ(parse_interval_seconds_for_test("86400"),86400u);
  CHECK_EQ(parse_interval_seconds_for_test("86401"),86400u);
  CHECK_EQ(parse_interval_seconds_for_test("999999999999"),86400u);

  // dump(): CSV header + a counter row + a summary row with min/max.
  // The real dump() writes to _output_path/stderr; the seam captures the
  // same snapshot code through a temp file (exercises the _dump_mutex
  // + fopen path end to end). Registry may be disabled (the CT-014 test
  // leaves it disabled); enable for the dump and restore after.
  set_metrics_enabled_for_test();
  metric_count_slow("test.dump.counter",7);
  metric_observe_slow("test.dump.summary",5);
  metric_observe_slow("test.dump.summary",9);
  const std::string dump = metrics_dump_to_string_for_test();
  CHECK(dump.find("# type,name,count,total,min,max") != std::string::npos);
  CHECK(dump.find("counter,test.dump.counter,1,7,7,7") != std::string::npos);
  CHECK(dump.find("summary,test.dump.summary,2,14,5,9") != std::string::npos);
  // Process resource rows: cumulative CPU/context switches as counters,
  // RSS and thread count as gauges. A live test process has RSS, a peak at
  // least as large, and at least one thread.
  CHECK(dump.find("counter,process.cpu.user_us,1,") != std::string::npos);
  CHECK(dump.find("counter,process.cpu.system_us,1,") != std::string::npos);
  CHECK(dump.find("counter,process.ctx_switches.voluntary,1,") != std::string::npos);
  CHECK(dump.find("counter,process.ctx_switches.involuntary,1,") != std::string::npos);
  auto gauge_value = [&dump](const char *name) -> uint64_t {
    const std::string key = std::string("gauge,") + name + ",1,";
    const size_t at = dump.find(key);
    if(at == std::string::npos)
      return 0;
    return std::strtoull(dump.c_str() + at + key.size(),nullptr,10);
  };
  const uint64_t rss = gauge_value("process.rss_bytes");
  CHECK(rss > 0);
  CHECK(gauge_value("process.rss_peak_bytes") >= rss);
  CHECK(gauge_value("process.threads") >= 1);
  // Restore the disabled default so later tests / the atexit dump see the
  // pre-test state.
  set_metrics_disabled_for_test();
}
