// Regression tests for the protocol-layer fixes applied during the 2nd/3rd
// code-review pass. The decode-level checks pin pure helpers in
// src/common.{hpp,cpp}; the socket tests exercise the BufferedSocketReader
// clamp and the recv_message_header rejection against a socketpair (so they
// do use sockets, but no server/client binaries). Linking against common.o
// is sufficient (TEST_OBJS already includes it).
//
// Each test crafts a wire header (or part of one) and asserts the decoder
// rejects it the way it should: the opcode-range check in
// decode_message_header and the consume() clamp in BufferedSocketReader
// are the pinned additions.

#include "test_main.hpp"

#include "common.hpp"

#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <thread>

#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>

using namespace vbaurfs;

namespace
{
// Owns both ends of a socketpair; closes them on scope exit so a failing
// CHECK (which returns from the test body) cannot leak fds.
struct SocketPairGuard
{
  int fd[2] = {-1,-1};

  SocketPairGuard()
  {
    if(::socketpair(AF_UNIX, SOCK_STREAM, 0, fd) != 0)
      throw std::runtime_error("socketpair failed");
  }

  ~SocketPairGuard()
  {
    if(fd[0] >= 0) ::close(fd[0]);
    if(fd[1] >= 0) ::close(fd[1]);
  }

  SocketPairGuard(const SocketPairGuard &) = delete;
  SocketPairGuard &operator=(const SocketPairGuard &) = delete;
};

// RAII: every test that arms the global io-timeout resets it to 0 on scope
// exit, so a failing CHECK can't leak an armed timeout into later tests
// (arming is a per-connection action in production; the tests arm sockets
// directly).
struct IoTimeoutReset
{
  IoTimeoutReset() = default;
  ~IoTimeoutReset() { set_io_timeout_ms(0); }
  IoTimeoutReset(const IoTimeoutReset &) = delete;
  IoTimeoutReset &operator=(const IoTimeoutReset &) = delete;
};

// 32-byte wire header shape, mirroring the layout encoded by the server
// (see src/common.cpp: _encode_message_header). If the
// layout ever changes, every existing peer on the wire is invalidated —
// these tests pin that. kProtocolMagic / kProtocolVersion come from
// common.hpp via `using namespace vbaurfs` — do NOT redeclare them here or
// a version bump will silently desync the test fixtures from the real wire.
constexpr size_t kWireHeaderSize = vbaurfs::kWireMessageHeaderSize;

// Build a 32-byte wire header with caller-supplied opcode + payload_size.
// All other fields are sentinel values that decode_message_header will
// round-trip verbatim.
std::array<uint8_t,kWireHeaderSize>
make_header(const uint16_t opcode, const uint32_t payload_size)
{
  std::array<uint8_t,kWireHeaderSize> raw{};
  store_be32(raw.data() + 0, kProtocolMagic);
  store_be16(raw.data() + 4, kProtocolVersion);
  store_be16(raw.data() + 6, opcode);
  store_be64(raw.data() + 8, 1);              // request_id
  store_be32(raw.data() + 16, 0);             // status
  store_be32(raw.data() + 20, payload_size);
  store_be32(raw.data() + 24, 0);             // uid
  store_be32(raw.data() + 28, 0);             // gid
  return raw;
}

// Verify fix #10: decode_message_header rejects any opcode >= Opcode::_Count
// BEFORE populating the header. Before the fix, an unknown opcode would be
// cast into the enum and accepted; the dispatcher's default branch would
// then map it to ENOSYS at the cost of an extra frame's worth of work and
// without the explicit protocol-level rejection.
TEST_CASE(decode_message_header_rejects_opcode_equal_to_count)
{
  const std::array<uint8_t,kWireHeaderSize> raw = make_header(
    static_cast<uint16_t>(Opcode::_Count), 0);
  MessageHeader hdr{};
  CHECK_THROWS(decode_message_header(EncodedMessageHeaderView(raw), &hdr),
               std::runtime_error);
}

TEST_CASE(decode_message_header_rejects_opcode_above_count)
{
  // Pick a value well past _Count (55 is beyond Opcode::_Count) — the fix is
  // 'opcode >= _Count' regardless of the upper bound.
  const std::array<uint8_t,kWireHeaderSize> raw = make_header(55, 0);
  MessageHeader hdr{};
  CHECK_THROWS(decode_message_header(EncodedMessageHeaderView(raw), &hdr),
               std::runtime_error);
}

TEST_CASE(decode_message_header_rejects_opcode_max_u16)
{
  // Worst case: 0xFFFF. Pre-fix this cast to Opcode and was accepted;
  // post-fix it's rejected at decode.
  const std::array<uint8_t,kWireHeaderSize> raw = make_header(0xFFFF, 0);
  MessageHeader hdr{};
  CHECK_THROWS(decode_message_header(EncodedMessageHeaderView(raw), &hdr),
               std::runtime_error);
}

TEST_CASE(decode_message_header_accepts_highest_valid_opcode)
{
  // _Count - 1 (i.e. OpenReadFH today) must still decode — the fix
  // must not over-reject.
  const std::array<uint8_t,kWireHeaderSize> raw = make_header(
    static_cast<uint16_t>(Opcode::_Count) - 1U, 0);
  MessageHeader hdr{};
  bool threw = false;
  try { decode_message_header(EncodedMessageHeaderView(raw), &hdr); }
  catch(...) { threw = true; }
  CHECK(!threw);
  CHECK_EQ(static_cast<uint16_t>(hdr.opcode),
           static_cast<uint16_t>(Opcode::_Count) - 1U);
}

TEST_CASE(decode_message_header_still_rejects_bad_magic)
{
  // Defense-in-depth: ensure the new opcode check doesn't shadow the
  // existing magic check (the decode order is magic → version → payload
  // → opcode; bad magic must still throw first).
  std::array<uint8_t,kWireHeaderSize> raw = make_header(
    static_cast<uint16_t>(Opcode::Hello), 0);
  store_be32(raw.data() + 0, 0xDEADBEEFU);   // corrupt the magic
  MessageHeader hdr{};
  CHECK_THROWS(decode_message_header(EncodedMessageHeaderView(raw), &hdr),
               std::runtime_error);
}

TEST_CASE(decode_message_header_still_rejects_wrong_version)
{
  std::array<uint8_t,kWireHeaderSize> raw = make_header(
    static_cast<uint16_t>(Opcode::Hello), 0);
  store_be16(raw.data() + 4, kProtocolVersion + 1U);
  MessageHeader hdr{};
  CHECK_THROWS(decode_message_header(EncodedMessageHeaderView(raw), &hdr),
               std::runtime_error);
}

TEST_CASE(decode_message_header_still_rejects_oversize_payload)
{
  // kMaxPayloadSize + 1 must still be rejected (precedence: payload check
  // runs before opcode check; this test pins that ordering).
  const std::array<uint8_t,kWireHeaderSize> raw = make_header(
    static_cast<uint16_t>(Opcode::Hello),
    static_cast<uint32_t>(kMaxPayloadSize) + 1U);
  MessageHeader hdr{};
  CHECK_THROWS(decode_message_header(EncodedMessageHeaderView(raw), &hdr),
               std::runtime_error);
}

// verify fix #11: BufferedSocketReader::consume clamps to available bytes
// when the caller violates the contract. Without the clamp, _pos could
// overrun _end and the next peek() would compute a wrapping _end - _pos.
TEST_CASE(buffered_socket_reader_consume_clamps_to_available)
{
  SocketPairGuard pair;
  // Send 4 bytes, then have the reader consume more than that.
  const uint8_t data[4] = {'a','b','c','d'};
  CHECK_EQ(::send(pair.fd[0], data, sizeof(data), 0),
           static_cast<ssize_t>(sizeof(data)));
  BufferedSocketReader reader(pair.fd[1], 64);
  std::array<uint8_t,4> got_first{};
  CHECK(reader.read_exactly(got_first.data(), 4));
  CHECK_EQ(std::memcmp(got_first.data(), data, 4), 0);
  // consume(100) when only 4 bytes are buffered must clamp _pos to _end
  // (== 4), not advance past. After clamping, peek(4) returns nullptr
  // because _end - _pos == 0 — but the buffer state is consistent and
  // safe; the contract is honored by re-reading via read_exactly below.
  reader.consume(100);
  CHECK(reader.peek(1) == nullptr);
  // Re-fill the buffer (read_exactly will recv more from the socket) and
  // verify the reader still produces the same 4 bytes — confirming the
  // clamp didn't corrupt internal state.
  const uint8_t pad[4] = {'w','x','y','z'};
  CHECK_EQ(::send(pair.fd[0], pad, sizeof(pad), 0),
           static_cast<ssize_t>(sizeof(pad)));
  std::array<uint8_t,4> got{};
  CHECK(reader.read_exactly(got.data(), 4));
  CHECK_EQ(std::memcmp(got.data(), pad, 4), 0);
}

// Verify that the existing payload-decoder still rejects a too-large
// declared payload. This was working pre-fix; the test pins it against
// future regression (and complements decode_message_header_still_rejects_oversize_payload
// at the decode level — here it's at the recv_message_header level).
TEST_CASE(recv_message_header_oversize_payload_throws)
{
  SocketPairGuard pair;
  const std::array<uint8_t,kWireHeaderSize> raw = make_header(
    static_cast<uint16_t>(Opcode::Hello),
    static_cast<uint32_t>(kMaxPayloadSize) + 1U);
  CHECK_EQ(::send(pair.fd[0], raw.data(), raw.size(), 0),
           static_cast<ssize_t>(raw.size()));
  BufferedSocketReader reader(pair.fd[1], 64);
  MessageHeader hdr{};
  CHECK_THROWS((void)recv_message_header(reader, &hdr), std::runtime_error);
}

// ---------- steady-state io-timeout stall classification ----------
//
// Pins the retry-vs-fail contract behind --io-timeout-ms (fixed
// SO_RCVTIMEO/SO_SNDTIMEO armed per connection by
// arm_steady_state_socket_timeouts). The regression that matters is the
// second case: read_exactly memcpy's buffered bytes into the caller's
// buffer BEFORE the next recv stalls, so the buffer state can no longer
// reveal a torn header — only the thrown context (Idle upgraded to
// Partial by `delivered > 0`) can. reader_loop fails the connection on
// Partial or in-flight; it retries ONLY on Idle with nothing outstanding.

TEST_CASE(io_timeout_idle_stall_throws_and_retries)
{
  SocketPairGuard pair;
  IoTimeoutReset timeout_reset;
  set_io_timeout_ms(200);
  arm_steady_state_socket_timeouts(pair.fd[1]);

  BufferedSocketReader reader(pair.fd[1],64);
  MessageHeader header;
  int idle_stalls = 0;
  const auto start = std::chrono::steady_clock::now();
  while(std::chrono::steady_clock::now() - start < std::chrono::milliseconds(650))
    {
      try
        {
          (void)recv_message_header(reader,&header);
          // Nothing was ever sent; a successful read here would be wrong.
          CHECK(false);
        }
      catch(const SocketStallError &error)
        {
          ++idle_stalls;
          CHECK(error.context() == SocketTimeoutContext::Idle);
        }
      catch(const std::exception &error)
        {
          (void)error;
          CHECK(false);
        }
    }
  // 650ms at a 200ms timeout: at least 3 stalls expected (5 on the nose if
  // recv returns immediately each time). Not exactly 5: scheduling jitter
  // makes the count a floor assertion, not an equality.
  CHECK(idle_stalls >= 3);
}

TEST_CASE(io_timeout_partial_header_stall_is_partial)
{
  SocketPairGuard pair;
  IoTimeoutReset timeout_reset;
  set_io_timeout_ms(200);
  arm_steady_state_socket_timeouts(pair.fd[1]);

  // Ten bytes of a 32-byte header, then silence. The reader consumes the
  // 10 bytes (they are memcpy'd into the caller's raw[]), the next recv
  // hits the armed timeout, and the thrown context MUST be Partial: the
  // header is torn and the connection is unusable.
  const std::array<uint8_t,10> partial{};
  CHECK_EQ(::send(pair.fd[0],partial.data(),partial.size(),0),
           static_cast<ssize_t>(partial.size()));

  BufferedSocketReader reader(pair.fd[1],64);
  MessageHeader header;
  const auto start = std::chrono::steady_clock::now();
  bool caught = false;
  try
    {
      (void)recv_message_header(reader,&header);
      CHECK(false);
    }
  catch(const SocketStallError &error)
    {
      caught = true;
      CHECK(error.context() == SocketTimeoutContext::Partial);
    }
  catch(const std::exception &error)
    {
      (void)error;
      CHECK(false);
    }
  CHECK(caught);
  const auto elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
    std::chrono::steady_clock::now() - start).count();
  CHECK(elapsed_ms >= 150);
  CHECK(elapsed_ms <= 800);
}

TEST_CASE(io_timeout_disabled_blocks_indefinitely)
{
  SocketPairGuard pair;
  IoTimeoutReset timeout_reset;
  // Fresh socket pair with NO timeout armed: production arms per connection
  // only when --io-timeout-ms is non-zero, and the handshake cleared any
  // per-syscall timeout before reader/sender start. A killer thread bounds
  // the test by shutting the socket down after 300ms; the read must stay
  // blocked until then (i.e. NOT throw a stall and NOT return data early).
  set_io_timeout_ms(0);

  std::atomic<bool> shut{false};
  std::thread killer([&pair,&shut] {
    std::this_thread::sleep_for(std::chrono::milliseconds(300));
    ::shutdown(pair.fd[0],SHUT_RDWR);
    shut.store(true,std::memory_order_release);
  });

  const auto start = std::chrono::steady_clock::now();
  std::array<uint8_t,1> byte{};
  std::chrono::milliseconds elapsed_ms{0};
  bool blocked_full_window = true;
  try
    {
      // read_fully returns false on EOF (the shutdown); any earlier return
      // or a SocketStallError would mean the disabled timeout still fires.
      (void)read_fully(pair.fd[1],byte.data(),1);
      elapsed_ms = std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now() - start);
    }
  catch(const SocketStallError &)
    {
      blocked_full_window = false;
    }
  // The shutdown can wake the reader before the killer stores its flag.
  // Capture elapsed time at the read return, then observe the completed
  // shutdown only after the join guarantees the store is visible.
  killer.join();
  blocked_full_window = blocked_full_window &&
    shut.load(std::memory_order_acquire) &&
    (elapsed_ms >= std::chrono::milliseconds(250));
  CHECK(blocked_full_window);
}

}  // namespace

