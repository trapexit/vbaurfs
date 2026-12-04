// In-process wire round-trip tests for src/common.cpp's send_message,
// send_messages, and recv_message_header. These functions take an int fd
// and call recv()/sendmsg()/writev() directly, so we can exercise them
// without a real TCP socket by using socketpair(AF_UNIX, SOCK_STREAM, 0).
//
// What this file pins:
//   - The 32-byte wire header layout encoded by _encode_message_header
//     (file-scope helper) is exactly what recv_message_header decodes.
//   - send_message handles the four iovec-count cases (no payload,
//     prefix only, suffix only, both prefix and suffix).
//   - send_messages handles the stack-array path (<= 32 messages) AND
//     the heap-vector overflow path (> 32 messages).
//   - recv_message_header validates magic / version / oversize payload
//     from the wire buffer BEFORE populating any header field, so a
//     rejected frame leaves the caller's *header untouched.
//
// We do NOT exercise connect_tcp / listen_tcp / tune_tcp_socket — those
// are real-socket-only and well outside unit-test scope. The wire layout
// they exchange across the network IS what we test here.

#include "test_main.hpp"

#include "common.hpp"

// common.hpp supplies the remaining standard and system protocol declarations.
// Keep unistd.h explicit for direct close/recv/write calls.








#include <unistd.h>

using namespace vbaurfs;

namespace
{
// Wire header is kWireMessageHeaderSize bytes; the public constant lives in
// common.hpp. The static_assert pins the literal size this test's offset
// tables were written against, so an intentional wire-size change fails the
// build here instead of silently desyncing the fixture frames.
static_assert(kWireMessageHeaderSize == 32,
              "wire header size changed: bump the protocol and re-pin this test's offsets");
constexpr size_t kWireHeaderSize = kWireMessageHeaderSize;

// Comfortably above the private kStackSendMessages threshold (32, defined in
// common.cpp's anonymous namespace) so the heap-branch legs below stay on the
// heap path if that threshold grows.
constexpr size_t kAboveStackBranchMessages = 128;

// RAII fd pair so a CHECK failure mid-test doesn't leak fds.
struct SocketPair
{
  int read_fd  = -1;
  int write_fd = -1;

  SocketPair()
  {
    int sv[2];
    // AF_UNIX SOCK_STREAM matches what send_message/recv_message_header
    // use on a TCP socket — sendmsg / recv work the same way for both.
    if(::socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sv) != 0)
      throw std::runtime_error("socketpair failed");
    read_fd  = sv[0];
    write_fd = sv[1];
  }

  ~SocketPair()
  {
    if(read_fd  >= 0) ::close(read_fd);
    if(write_fd >= 0) ::close(write_fd);
  }

  SocketPair(const SocketPair &)            = delete;
  SocketPair &operator=(const SocketPair &) = delete;
};

// Loop write() mirror of read_fully: handles EINTR and short writes so
// forged-header tests don't spuriously fail on signal delivery.
static void
write_fully(const int fd, const void *data, const size_t size)
{
  const auto *ptr = static_cast<const uint8_t *>(data);
  size_t off = 0;

  while(off < size)
    {
      const ssize_t rv = ::write(fd, ptr + off, size - off);
      if(rv < 0)
        {
          if(errno == EINTR)
            continue;
          throw std::runtime_error("write failed");
        }
      if(rv == 0)
        throw std::runtime_error("write returned 0");
      off += static_cast<size_t>(rv);
    }
}
}

// ---------- send_message → recv_message_header round trip ----------

TEST_CASE(wire_send_recv_header_round_trip_no_payload)
{
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  RequestCredentials creds;
  creds.uid = 1000;
  creds.gid = 2000;

  std::vector<uint8_t> empty;
  send_message(pair.write_fd,
               /*request_id*/ 0xCAFEBABEDEADBEEFull,
               Opcode::GetAttr,
               /*status*/    0,
               empty,
               nullptr,
               0,
               creds);

  MessageHeader hdr;
  CHECK(recv_message_header(reader, &hdr));

  CHECK_EQ(hdr.magic,            kProtocolMagic);
  CHECK_EQ(hdr.version,          kProtocolVersion);
  CHECK_EQ(static_cast<uint16_t>(hdr.opcode),
                                 static_cast<uint16_t>(Opcode::GetAttr));
  CHECK_EQ(hdr.request_id,       0xCAFEBABEDEADBEEFull);
  CHECK_EQ(hdr.status,           0);
  CHECK_EQ(hdr.payload_size,     0u);
  CHECK_EQ(hdr.credentials.uid,  1000u);
  CHECK_EQ(hdr.credentials.gid,  2000u);
}

TEST_CASE(wire_send_recv_round_trip_prefix_only_payload)
{
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  std::vector<uint8_t> prefix = {0x11, 0x22, 0x33, 0x44, 0x55};
  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;

  send_message(pair.write_fd,
               /*request_id*/ 1,
               Opcode::Read,
               /*status*/    -2,
               prefix,
               nullptr,
               0,
               creds);

  MessageHeader hdr;
  CHECK(recv_message_header(reader, &hdr));

  // Status survives the int32_t round-trip with a negative value (which
  // is how RPC errors are conveyed — handler returns -errno).
  CHECK_EQ(hdr.status,           -2);
  CHECK_EQ(hdr.payload_size,     5u);
  CHECK_EQ(static_cast<uint16_t>(hdr.opcode),
                                 static_cast<uint16_t>(Opcode::Read));

  // Now drain the prefix bytes — recv_message_header only reads the
  // header, the body sits in the kernel's buffer waiting.
  uint8_t body[5];
  CHECK(reader.read_exactly( body, sizeof(body)));
  CHECK_EQ(std::memcmp(body, prefix.data(), 5), 0);
}

TEST_CASE(wire_send_recv_round_trip_suffix_only_payload)
{
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  // Empty prefix vector but a non-zero suffix exercises the
  // (has_suffix && !has_prefix) iovec-collapse branch in send_message.
  std::vector<uint8_t> empty_prefix;
  uint8_t suffix[] = {0xAA, 0xBB, 0xCC, 0xDD};
  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;

  send_message(pair.write_fd,
               /*request_id*/ 42,
               Opcode::WriteFH,
               /*status*/    0,
               empty_prefix,
               suffix,
               sizeof(suffix),
               creds);

  MessageHeader hdr;
  CHECK(recv_message_header(reader, &hdr));
  CHECK_EQ(hdr.payload_size, 4u);

  uint8_t body[4];
  CHECK(reader.read_exactly( body, sizeof(body)));
  CHECK_EQ(std::memcmp(body, suffix, 4), 0);
}

TEST_CASE(wire_send_recv_round_trip_prefix_and_suffix_payload)
{
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  // Both prefix and suffix non-empty — this is the dominant WriteFH
  // shape (BufferWriter::take() vector + user-supplied bulk data).
  std::vector<uint8_t> prefix = {0x01, 0x02, 0x03};
  uint8_t suffix[] = {0x10, 0x20, 0x30, 0x40};
  RequestCredentials creds;
  creds.uid = 5;
  creds.gid = 6;

  send_message(pair.write_fd,
               /*request_id*/ 100,
               Opcode::WriteFH,
               /*status*/    0,
               prefix,
               suffix,
               sizeof(suffix),
               creds);

  MessageHeader hdr;
  CHECK(recv_message_header(reader, &hdr));
  CHECK_EQ(hdr.payload_size, 7u);
  CHECK_EQ(hdr.credentials.uid, 5u);
  CHECK_EQ(hdr.credentials.gid, 6u);

  // Drain prefix + suffix in order — wire byte order should be prefix
  // bytes first, then suffix bytes (the iovec ordering in send_message).
  uint8_t body[7];
  CHECK(reader.read_exactly( body, sizeof(body)));
  CHECK_EQ(std::memcmp(body,     prefix.data(), 3), 0);
  CHECK_EQ(std::memcmp(body + 3, suffix,        4), 0);
}

// ---------- Wire header byte layout ----------

TEST_CASE(wire_header_layout_is_exact_32_bytes)
{
  // Pin the on-wire byte layout: magic (4) | version (2) | opcode (2) |
  // request_id (8) | status (4) | payload_size (4) | uid (4) | gid (4)
  // = 32 bytes, all big-endian. This is the contract every existing
  // peer on the wire negotiates with. A reorder or width change makes
  // every prior client/server pair mutually incompatible.
  SocketPair pair;

  RequestCredentials creds;
  creds.uid = 0x11223344u;
  creds.gid = 0x55667788u;

  std::vector<uint8_t> empty;
  send_message(pair.write_fd,
               /*request_id*/ 0x0102030405060708ull,
               Opcode::ReadFH,                   // value 22 = 0x0016
               /*status*/    static_cast<int32_t>(0xCAFEBABEu), // negative
               empty,
               nullptr,
               0,
               creds);

  uint8_t hdr[kWireHeaderSize];
  CHECK(read_fully(pair.read_fd, hdr, sizeof(hdr)));

  // magic at [0..3] = 'V' 'B' 'A' 'U' = 0x56 0x42 0x41 0x55
  CHECK_EQ(hdr[0], static_cast<uint8_t>(0x56));
  CHECK_EQ(hdr[1], static_cast<uint8_t>(0x42));
  CHECK_EQ(hdr[2], static_cast<uint8_t>(0x41));
  CHECK_EQ(hdr[3], static_cast<uint8_t>(0x55));
  // version at [4..5] = kProtocolVersion (BE u16)
  CHECK_EQ(hdr[4], static_cast<uint8_t>((kProtocolVersion >> 8) & 0xFF));
  CHECK_EQ(hdr[5], static_cast<uint8_t>(kProtocolVersion & 0xFF));
  // opcode at [6..7] = ReadFH = 22 = 0x0016 (BE)
  CHECK_EQ(hdr[6], static_cast<uint8_t>(0x00));
  CHECK_EQ(hdr[7], static_cast<uint8_t>(0x16));
  // request_id at [8..15] = 0x0102030405060708 (BE)
  CHECK_EQ(hdr[8],  static_cast<uint8_t>(0x01));
  CHECK_EQ(hdr[9],  static_cast<uint8_t>(0x02));
  CHECK_EQ(hdr[10], static_cast<uint8_t>(0x03));
  CHECK_EQ(hdr[11], static_cast<uint8_t>(0x04));
  CHECK_EQ(hdr[12], static_cast<uint8_t>(0x05));
  CHECK_EQ(hdr[13], static_cast<uint8_t>(0x06));
  CHECK_EQ(hdr[14], static_cast<uint8_t>(0x07));
  CHECK_EQ(hdr[15], static_cast<uint8_t>(0x08));
  // status at [16..19] = 0xCAFEBABE (BE) — int32 -889275714 reinterpreted
  // as u32 yields the same byte pattern; this is the two's-complement
  // contract.
  CHECK_EQ(hdr[16], static_cast<uint8_t>(0xCA));
  CHECK_EQ(hdr[17], static_cast<uint8_t>(0xFE));
  CHECK_EQ(hdr[18], static_cast<uint8_t>(0xBA));
  CHECK_EQ(hdr[19], static_cast<uint8_t>(0xBE));
  // payload_size at [20..23] = 0 (no payload sent here)
  CHECK_EQ(hdr[20], static_cast<uint8_t>(0x00));
  CHECK_EQ(hdr[21], static_cast<uint8_t>(0x00));
  CHECK_EQ(hdr[22], static_cast<uint8_t>(0x00));
  CHECK_EQ(hdr[23], static_cast<uint8_t>(0x00));
  // uid at [24..27] = 0x11223344 (BE)
  CHECK_EQ(hdr[24], static_cast<uint8_t>(0x11));
  CHECK_EQ(hdr[25], static_cast<uint8_t>(0x22));
  CHECK_EQ(hdr[26], static_cast<uint8_t>(0x33));
  CHECK_EQ(hdr[27], static_cast<uint8_t>(0x44));
  // gid at [28..31] = 0x55667788 (BE)
  CHECK_EQ(hdr[28], static_cast<uint8_t>(0x55));
  CHECK_EQ(hdr[29], static_cast<uint8_t>(0x66));
  CHECK_EQ(hdr[30], static_cast<uint8_t>(0x77));
  CHECK_EQ(hdr[31], static_cast<uint8_t>(0x88));
}

// ---------- recv_message_header rejection paths ----------

TEST_CASE(wire_recv_rejects_bad_magic)
{
  // Forge a 32-byte header with everything correct EXCEPT magic. The
  // receiver must reject this before populating any user-visible field.
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  uint8_t bad[kWireHeaderSize] = {};
  // magic: 'X' 'X' 'X' 'X' (not 'VBAU')
  bad[0] = 'X'; bad[1] = 'X'; bad[2] = 'X'; bad[3] = 'X';
  // version: current kProtocolVersion (magic check throws first regardless)
  bad[4] = static_cast<uint8_t>((kProtocolVersion >> 8) & 0xFF);
  bad[5] = static_cast<uint8_t>(kProtocolVersion & 0xFF);
  // everything else zeroed.

  write_fully(pair.write_fd, bad, sizeof(bad));

  // Pre-fill with sentinels; a rejected frame must leave them untouched
  // (recv_message_header validates before writing any field).
  MessageHeader hdr;
  hdr.magic        = 0xDEADBEEFu;
  hdr.payload_size = 0xCAFEF00Du;
  CHECK_THROWS(recv_message_header(reader, &hdr), std::runtime_error);
  CHECK_EQ(hdr.magic,        static_cast<uint32_t>(0xDEADBEEFu));
  CHECK_EQ(hdr.payload_size, static_cast<uint32_t>(0xCAFEF00Du));
}

TEST_CASE(wire_recv_rejects_wrong_version)
{
  // CT-066: probe the off-by-one bounds as well as a far-future version.
  // A check accidentally widened to `version >= kProtocolVersion` would
  // accept version 10 and this test must still fail it.
  for(const uint16_t bad_version : {uint16_t(kProtocolVersion - 1),
                                    uint16_t(kProtocolVersion + 1),
                                    uint16_t(99)})
    {
      SocketPair pair;
      BufferedSocketReader reader(pair.read_fd);

      uint8_t bad[kWireHeaderSize] = {};
      // magic: VBAU
      bad[0] = 'V'; bad[1] = 'B'; bad[2] = 'A'; bad[3] = 'U';
      bad[4] = static_cast<uint8_t>((bad_version >> 8) & 0xFF);
      bad[5] = static_cast<uint8_t>(bad_version & 0xFF);

      write_fully(pair.write_fd, bad, sizeof(bad));

      MessageHeader hdr;
      CHECK_THROWS(recv_message_header(reader, &hdr), std::runtime_error);
    }
}

TEST_CASE(wire_recv_rejects_oversize_payload)
{
  // Forge a header that claims a payload bigger than kMaxPayloadSize.
  // recv_message_header must reject it before any caller allocates a
  // 16+ MiB buffer based on attacker-controlled input.
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  uint8_t bad[kWireHeaderSize] = {};
  bad[0] = 'V'; bad[1] = 'B'; bad[2] = 'A'; bad[3] = 'U';
  bad[4] = static_cast<uint8_t>((kProtocolVersion >> 8) & 0xFF);
  bad[5] = static_cast<uint8_t>(kProtocolVersion & 0xFF);   // version=current
  // opcode + request_id + status zero is fine.
  // payload_size at [20..23] = 0xFFFFFFFF (4 GiB > kMaxPayloadSize)
  bad[20] = 0xFF; bad[21] = 0xFF; bad[22] = 0xFF; bad[23] = 0xFF;

  write_fully(pair.write_fd, bad, sizeof(bad));

  MessageHeader hdr;
  CHECK_THROWS(recv_message_header(reader, &hdr), std::runtime_error);
}

TEST_CASE(wire_recv_eof_before_header_returns_false)
{
  // Peer closed without sending anything. recv_message_header returns
  // false (not throw) — this is the clean-shutdown path that
  // serve_client and the connection_pool reader_loop branch on to
  // distinguish graceful close from a wire error.
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  // Close the writing end immediately.
  ::close(pair.write_fd);
  pair.write_fd = -1;

  MessageHeader hdr;
  bool ok = recv_message_header(reader, &hdr);
  CHECK(!ok);
}

// ---------- send_message payload-bound rejection ----------

TEST_CASE(wire_send_rejects_oversize_payload)
{
  // send_message must reject a payload larger than kMaxPayloadSize before
  // touching the wire, so a buggy caller doesn't blast 17+ MiB of bytes
  // that the peer would refuse anyway.
  SocketPair pair;

  // Trigger the size check without allocating 16+ MiB: a 1-byte prefix
  // plus a suffix whose declared size pushes the total past the cap.
  // The suffix pointer is never dereferenced because the check throws
  // before any I/O begins.
  std::vector<uint8_t> prefix = {0x00};
  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;

  CHECK_THROWS(send_message(pair.write_fd,
                            /*request_id*/ 1,
                            Opcode::Write,
                            /*status*/    0,
                            prefix,
                            prefix.data(),           // valid ptr, never read
                            kMaxPayloadSize,         // 1 + kMaxPayloadSize > cap
                            creds),
               std::runtime_error);
}

TEST_CASE(wire_send_rejects_null_data_with_nonzero_size)
{
  // Passing payload_suffix_size > 0 with payload_suffix_data == nullptr
  // is a programming error — send_message must catch it before the
  // null pointer reaches sendmsg.
  SocketPair pair;

  std::vector<uint8_t> empty;
  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;
  CHECK_THROWS(send_message(pair.write_fd,
                            /*request_id*/ 1,
                            Opcode::Write,
                            /*status*/    0,
                            empty,
                            nullptr,           // data
                            5,                 // size > 0
                            creds),
               std::runtime_error);
}

TEST_CASE(wire_send_messages_rejects_null_data_with_nonzero_size)
{
  // send_messages must also reject payload_size > 0 with payload_data ==
  // nullptr in both stack-array and heap-vector branches.
  SocketPair pair;

  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;

  // stack path (<= 32 messages)
  std::vector<OutboundMessageView> stack = {
    OutboundMessageView{1, Opcode::WriteFH, 0, nullptr, 5, creds},
  };
  CHECK_THROWS(send_messages(pair.write_fd, stack), std::runtime_error);

  // heap path (> 32 messages)
  std::vector<OutboundMessageView> heap;
  heap.reserve(kAboveStackBranchMessages);
  for(uint64_t i = 0; i < kAboveStackBranchMessages; ++i)
    heap.push_back(OutboundMessageView{i, Opcode::Hello, 0,
                                        nullptr,
                                        (i == 16) ? 5u : 0u,
                                        creds});
  CHECK_THROWS(send_messages(pair.write_fd, heap), std::runtime_error);
}

// ---------- send_messages stack & heap branches ----------

TEST_CASE(wire_send_messages_stack_branch_round_trip)
{
  // <= 32 messages exercises the stack-array branch in send_messages.
  // Send 3 messages and verify all three headers come back in order.
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  RequestCredentials creds;
  creds.uid = 1000;
  creds.gid = 1000;

  uint8_t payload_a[] = {0xAA};
  uint8_t payload_b[] = {0xBB, 0xBB};
  // Third message has no payload.
  std::vector<OutboundMessageView> messages = {
    OutboundMessageView{1, Opcode::GetAttr, 0, payload_a, sizeof(payload_a), creds},
    OutboundMessageView{2, Opcode::Read,    0, payload_b, sizeof(payload_b), creds},
    OutboundMessageView{3, Opcode::Hello,   0, nullptr,   0,                  creds},
  };

  send_messages(pair.write_fd, messages);

  MessageHeader h;

  CHECK(recv_message_header(reader, &h));
  CHECK_EQ(h.request_id, 1ull);
  CHECK_EQ(static_cast<uint16_t>(h.opcode), static_cast<uint16_t>(Opcode::GetAttr));
  CHECK_EQ(h.payload_size, 1u);
  uint8_t pa[1];
  CHECK(reader.read_exactly( pa, 1));
  CHECK_EQ(pa[0], static_cast<uint8_t>(0xAA));

  CHECK(recv_message_header(reader, &h));
  CHECK_EQ(h.request_id, 2ull);
  CHECK_EQ(static_cast<uint16_t>(h.opcode), static_cast<uint16_t>(Opcode::Read));
  CHECK_EQ(h.payload_size, 2u);
  uint8_t pb[2];
  CHECK(reader.read_exactly( pb, 2));
  CHECK_EQ(pb[0], static_cast<uint8_t>(0xBB));
  CHECK_EQ(pb[1], static_cast<uint8_t>(0xBB));

  CHECK(recv_message_header(reader, &h));
  CHECK_EQ(h.request_id, 3ull);
  CHECK_EQ(h.payload_size, 0u);
}

TEST_CASE(wire_send_messages_heap_branch_round_trip)
{
  // > 32 messages exercises the heap-vector overflow branch
  // (kStackSendMessages = 32 in common.cpp's anonymous namespace).
  // kAboveStackBranchMessages comfortably overshoots; assert every
  // header comes back in order with the right request_id sequence.
  SocketPair pair;
  BufferedSocketReader reader(pair.read_fd);

  // Use SO_SNDBUF / SO_RCVBUF defaults for AF_UNIX on Linux: typically
  // ~200 KiB which is more than enough for 128 messages * 32 bytes.
  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;

  std::vector<OutboundMessageView> messages;
  messages.reserve(kAboveStackBranchMessages);
  for(uint64_t i = 0; i < kAboveStackBranchMessages; ++i)
    messages.push_back(OutboundMessageView{i, Opcode::Hello, 0, nullptr, 0, creds});

  send_messages(pair.write_fd, messages);

  for(uint64_t i = 0; i < kAboveStackBranchMessages; ++i)
    {
      MessageHeader h;
      CHECK(recv_message_header(reader, &h));
      CHECK_EQ(h.request_id, i);
      CHECK_EQ(h.payload_size, 0u);
    }
}

TEST_CASE(wire_send_messages_empty_vector_is_noop)
{
  // Zero messages must not write anything — the empty iov_count==0
  // guard inside send_messages must skip writev_fully entirely.
  // Verify by recv(MSG_DONTWAIT) on the still-open peer: it must report
  // EAGAIN/EWOULDBLOCK because no bytes were written.
  SocketPair pair;

  std::vector<OutboundMessageView> empty;
  send_messages(pair.write_fd, empty);

  // MSG_DONTWAIT read on the still-open peer; should get
  // EAGAIN/EWOULDBLOCK, not data. Retry on EINTR.
  uint8_t byte = 0;
  ssize_t rv;
  do {
    rv = ::recv(pair.read_fd, &byte, 1, MSG_DONTWAIT);
  } while(rv < 0 && errno == EINTR);
  CHECK_EQ(rv, static_cast<ssize_t>(-1));
  CHECK(errno == EAGAIN || errno == EWOULDBLOCK);
}

TEST_CASE(wire_send_messages_rejects_oversize_payload)
{
  // The same kMaxPayloadSize cap that send_message enforces also
  // applies in send_messages's per-message scan. Pin both branches:
  // stack-array and heap-vector.
  SocketPair pair;

  RequestCredentials creds;
  creds.uid = 0;
  creds.gid = 0;

  uint8_t dummy = 0;

  // --- stack branch (1 message) ---
  std::vector<OutboundMessageView> stack = {
    OutboundMessageView{1, Opcode::WriteFH, 0,
                        &dummy, kMaxPayloadSize + 1, creds},
  };
  CHECK_THROWS(send_messages(pair.write_fd, stack), std::runtime_error);

  // --- heap branch (kAboveStackBranchMessages messages, oversize one
  // in the middle) ---
  std::vector<OutboundMessageView> heap;
  heap.reserve(kAboveStackBranchMessages);
  for(uint64_t i = 0; i < kAboveStackBranchMessages; ++i)
    {
      if(i == 16)
        heap.push_back(OutboundMessageView{i, Opcode::WriteFH, 0,
                                           &dummy, kMaxPayloadSize + 1, creds});
      else
        heap.push_back(OutboundMessageView{i, Opcode::Hello, 0,
                                           nullptr, 0, creds});
    }
  CHECK_THROWS(send_messages(pair.write_fd, heap), std::runtime_error);
}

// ---------- read_fully EOF-mid-stream ----------

TEST_CASE(wire_read_fully_eof_mid_stream_returns_false)
{
  // Server sessions and client connection readers call read_fully for
  // the payload after a successful header read. If the peer dies mid-
  // payload, read_fully must return false, not throw and not block —
  // the caller cleans up the connection (drops it from pool, fails
  // pending requests). A regression that turned the EOF case into a
  // throw would surface as a noisy stack trace on every routine
  // disconnect.
  SocketPair pair;

  // Write 4 bytes then close. read_fully(fd, buf, 8) must return
  // false after consuming the 4 bytes and seeing recv()==0.
  uint8_t partial[4] = {0xDE, 0xAD, 0xBE, 0xEF};
  write_fully(pair.write_fd, partial, sizeof(partial));
  ::close(pair.write_fd);
  pair.write_fd = -1;

  uint8_t out[8];
  bool ok = read_fully(pair.read_fd, out, sizeof(out));
  CHECK(!ok);
}

TEST_CASE(wire_read_fully_zero_size_succeeds)
{
  // size=0 must be a no-op and return true without touching recv.
  // recv_message_header is the only caller that ever asks for 0 bytes
  // (via send_message with a header-only frame), but pin the contract
  // so a future caller doing `read_fully(fd, buf, payload_size)` with
  // payload_size==0 doesn't accidentally block forever.
  SocketPair pair;

  uint8_t buf;
  bool ok = read_fully(pair.read_fd, &buf, 0);
  CHECK(ok);
}
