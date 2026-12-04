// Unit tests for the cascade ctors in src/common.hpp:
//   - BufferView(const std::vector<uint8_t> &)
//   - BufferView(const RawByteBuffer &)
//   - BufferReader(const std::vector<uint8_t> &)
//   - BufferReader(const RawByteBuffer &)
//
// The RawByteBuffer overload is the entry point for the zero-init payload
// cascade added in #201: connection_pool's wait_request hands a
// RawByteBuffer straight to client.cpp, which constructs a BufferReader
// over it without copying or zero-filling. A regression in this ctor
// silently corrupts every RPC payload.
//
// Also locks down the wire-protocol constants. The magic/version pair is
// negotiated on every connection; a stray edit to either flips the wire
// incompatibly. The test isn't there to forbid intentional bumps — it
// fires the moment one happens, forcing the change to be deliberate.

#include "test_main.hpp"

#include "common.hpp"
#include "raw_buffer.hpp"

#include <cstdint>
#include <cstring>
#include <vector>

using namespace vbaurfs;

// ---------- BufferView cascade ctors ----------

TEST_CASE(buffer_view_default_ctor_is_empty)
{
  BufferView v;
  CHECK(v.data() == nullptr);
  CHECK_EQ(v.size(), static_cast<size_t>(0));
}

TEST_CASE(buffer_view_from_vector_carries_pointer_and_size)
{
  std::vector<uint8_t> bytes = {0x10, 0x20, 0x30, 0x40};
  BufferView v(bytes);
  CHECK(v.data() == bytes.data());
  CHECK_EQ(v.size(), static_cast<size_t>(4));
}

TEST_CASE(buffer_view_from_raw_buffer_carries_pointer_and_size)
{
  RawByteBuffer raw(8);
  raw.data()[0] = 0xAA;
  raw.data()[7] = 0xBB;

  BufferView v(raw);
  CHECK(v.data() == raw.data());
  CHECK_EQ(v.size(), static_cast<size_t>(8));
  CHECK_EQ(v.data()[0], static_cast<uint8_t>(0xAA));
  CHECK_EQ(v.data()[7], static_cast<uint8_t>(0xBB));
}

TEST_CASE(buffer_view_from_raw_buffer_empty_is_empty)
{
  RawByteBuffer raw;
  BufferView v(raw);
  CHECK(v.data() == nullptr);
  CHECK_EQ(v.size(), static_cast<size_t>(0));
}

// ---------- BufferReader cascade ctors ----------

TEST_CASE(buffer_reader_from_raw_buffer_round_trip)
{
  // Write payload through BufferWriter, copy bytes into a RawByteBuffer
  // (simulating the cascade out of connection_pool), then read with
  // BufferReader(RawByteBuffer). This is the exact path the post-#201
  // hot-path RPC reply takes.
  BufferWriter w;
  w.u32(0xDEADBEEFu);
  w.u32(0xCAFEBABEu);

  std::vector<uint8_t> bytes = w.take();

  RawByteBuffer raw(bytes.size());
  std::memcpy(raw.data(), bytes.data(), bytes.size());

  BufferReader r(raw);
  CHECK_EQ(r.u32(), 0xDEADBEEFu);
  CHECK_EQ(r.u32(), 0xCAFEBABEu);
  r.expect_end();
}

TEST_CASE(buffer_reader_from_empty_raw_buffer_expect_end_succeeds)
{
  RawByteBuffer raw;
  BufferReader r(raw);
  r.expect_end();
}

TEST_CASE(buffer_reader_from_empty_raw_buffer_short_read_throws)
{
  RawByteBuffer raw;
  BufferReader r(raw);
  CHECK_THROWS(r.u32(), std::runtime_error);
}

TEST_CASE(buffer_reader_from_raw_buffer_does_not_copy)
{
  // Verify the cascade reads through the original storage. We mutate
  // raw's bytes after constructing the reader, then read — the read must
  // observe the mutation, proving no copy was taken.
  RawByteBuffer raw(4);
  raw.data()[0] = 0x00;
  raw.data()[1] = 0x00;
  raw.data()[2] = 0x00;
  raw.data()[3] = 0x00;

  BufferReader r(raw);

  // Mutate after ctor.
  raw.data()[0] = 0x12;
  raw.data()[1] = 0x34;
  raw.data()[2] = 0x56;
  raw.data()[3] = 0x78;

  // u32 is big-endian on the wire, so 0x12345678 = bytes [0x12,0x34,0x56,0x78].
  CHECK_EQ(r.u32(), 0x12345678u);
}

// ---------- Protocol constants ----------

TEST_CASE(protocol_magic_is_vbau_ascii)
{
  // 'V' 'B' 'A' 'U' = 0x56 0x42 0x41 0x55. Every RPC frame compares this
  // exact value; flipping a bit means every existing client/server
  // combination on the wire fails to parse frames. If you bump the protocol
  // intentionally, update this test in the same commit.
  CHECK_EQ(kProtocolMagic, static_cast<uint32_t>(0x56424155U));
}

TEST_CASE(handshake_magic_is_vbah_ascii)
{
  // 'V' 'B' 'A' 'H' = 0x56 0x42 0x41 0x48. The client-to-server handshake
  // and the server-to-client ACK both carry this magic; a stray edit here
  // breaks every handshake (and every ACK parse) on the wire.
  CHECK_EQ(kHandshakeMagic, static_cast<uint32_t>(0x56424148U));
}

TEST_CASE(protocol_version_matches_v18)
{
  // Version is bumped intentionally with each wire-incompatible change.
  // This test is a tripwire: a stray edit to common.hpp's constant
  // forces a deliberate update here too. v9 added the handshake ACK;
  // v10 added the Lock/GetLock opcodes (docs/posix.md P-2); v11 added
  // renameat2 flags; v12 adds lock owner/PID fields and append
  // transaction fields (docs/posix.md P-2 and P-4); v13 adds OpenReadFH.
  // v14 returns post-change attributes from Chmod/FChmod.
  // v15 returns attributes already fetched during Create.
  // v16 adds explicit positional delayed-writeback on O_APPEND handles.
  // v17 carries the backend st_dev in every stat record.
  // v18 adds WriteFH sync flags (write then fsync/fdatasync in one RPC).
  CHECK_EQ(kProtocolVersion, static_cast<uint16_t>(18));
  CHECK_EQ(kWriteCachePositional, static_cast<uint32_t>(8));
  CHECK_EQ(kWriteCachePositional &
           (kWriteAppendBegin | kWriteAppendEnd | kWriteAppendAbort),
           static_cast<uint32_t>(0));
  CHECK_EQ(kWriteSync, static_cast<uint32_t>(16));
  CHECK_EQ(kWriteSyncData, static_cast<uint32_t>(32));
  CHECK_EQ((kWriteSync | kWriteSyncData) &
           (kWriteAppendBegin | kWriteAppendEnd | kWriteAppendAbort |
            kWriteCachePositional),
           static_cast<uint32_t>(0));
}

TEST_CASE(handshake_ack_wire_contract_is_pinned)
{
  // The server->client handshake ACK is part of the wire contract as of v9.
  // Pin its size and status codes so a change forces a deliberate version bump.
  CHECK_EQ(kHandshakeAckSize, static_cast<size_t>(8));
  CHECK_EQ(kHandshakeAckOk, static_cast<uint16_t>(0));
  CHECK_EQ(kHandshakeAckVersionMismatch, static_cast<uint16_t>(1));
  CHECK_EQ(kHandshakeAckAuthFailed, static_cast<uint16_t>(2));
}

TEST_CASE(invalid_credential_id_is_uint32_max)
{
  // RequestCredentials::valid() compares both fields against this
  // sentinel. Any non-UINT32_MAX value would either let an unset
  // credential pass valid() (security concern) or wrongly reject a
  // legitimate credential.
  CHECK_EQ(kInvalidCredentialID, static_cast<uint32_t>(UINT32_MAX));
}

TEST_CASE(max_payload_size_is_16_mib)
{
  // kMaxPayloadSize bounds payload_size in the wire header parser; if
  // a peer claims a payload larger than this, the receiver rejects the
  // frame before allocating a buffer. A bump must be intentional and
  // matched on both sides; pin the literal so a stray edit fails this.
  CHECK_EQ(kMaxPayloadSize, static_cast<size_t>(16U * 1024U * 1024U));
}

TEST_CASE(max_read_request_size_is_8_mib)
{
  // kMaxReadRequestSize bounds per-RPC read-payload and read-request
  // size for both ReadFH and Read. The client batches/splits at this
  // boundary; the server enforces it on incoming requests.
  CHECK_EQ(kMaxReadRequestSize, static_cast<uint32_t>(8U * 1024U * 1024U));
}

TEST_CASE(max_write_size_is_8_mib)
{
  // kMaxWriteSize bounds per-RPC write-payload size. The client splits
  // larger writes into multiple WriteFH RPCs at this boundary.
  CHECK_EQ(kMaxWriteSize, static_cast<uint32_t>(8U * 1024U * 1024U));
}


TEST_CASE(read_write_chunk_size_splits_at_the_cap)
{
  CHECK_EQ(read_write_chunk_size(0,kMaxReadRequestSize),0u);
  CHECK_EQ(read_write_chunk_size(1,kMaxReadRequestSize),1u);
  CHECK_EQ(read_write_chunk_size(kMaxReadRequestSize,kMaxReadRequestSize),
           kMaxReadRequestSize);
  CHECK_EQ(read_write_chunk_size(static_cast<uint64_t>(kMaxReadRequestSize) + 1,
                                 kMaxReadRequestSize),
           kMaxReadRequestSize);
  CHECK_EQ(read_write_chunk_size(~0ULL,kMaxReadRequestSize),kMaxReadRequestSize);
  // The write loop's cap differs in name only (same 8 MiB value); pin
  // that the helper honors whichever cap it is handed.
  CHECK_EQ(read_write_chunk_size(~0ULL,kMaxWriteSize),kMaxWriteSize);
  CHECK_EQ(read_write_chunk_size(4096,kMaxWriteSize),4096u);
}

TEST_CASE(max_payload_fits_under_u32)
{
  // payload_size on the wire is a u32 (_encode_message_header writes
  // store_be32 at offset 20). All four caps must be representable as
  // u32; this is otherwise enforced by the underlying types but the
  // assertion documents the invariant for future bumps.
  static_assert(kMaxPayloadSize    <= static_cast<size_t>(UINT32_MAX),
                "kMaxPayloadSize must fit in u32 to match wire payload_size.");
  static_assert(kMaxReadRequestSize <= UINT32_MAX,
                "kMaxReadRequestSize is u32 on the wire.");
  static_assert(kMaxWriteSize      <= UINT32_MAX,
                "kMaxWriteSize is u32 on the wire.");
}

// ---------- BufferWriter::take returns content + caller can rewrite ----------

TEST_CASE(buffer_writer_take_returns_full_payload)
{
  BufferWriter w;
  w.u32(0x11223344u);
  w.u16(0x5566);
  w.u32(0x77889900u);

  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(10));

  BufferReader r(bytes);
  CHECK_EQ(r.u32(), 0x11223344u);
  CHECK_EQ(r.u16(), static_cast<uint16_t>(0x5566));
  CHECK_EQ(r.u32(), 0x77889900u);
  r.expect_end();
}

TEST_CASE(buffer_writer_reusable_after_take)
{
  // After take(), the writer can still accept new writes. The post-take
  // internal vector is in a valid-but-unspecified state per the standard,
  // so we don't assert size==0; we just assert a fresh write produces
  // the right output. (A typical libstdc++ moved-from vector ends up
  // empty, but the test must not depend on that.)
  BufferWriter w;
  w.u32(0xAAAAAAAAu);
  std::vector<uint8_t> first = w.take();
  CHECK_EQ(first.size(), static_cast<size_t>(4));

  // Treat the writer as if freshly constructed: clear semantics aren't
  // guaranteed, so we drop in a known sequence of bytes and parse.
  // This exercises the realloc path after the moved-from state.
  w.u16(0xBEEFu);
  std::vector<uint8_t> second = w.take();

  // The second take() must at minimum contain the 2 freshly-written bytes.
  // We do not assert exact size==2 because the standard only requires a
  // moved-from std::vector to be in a valid-but-unspecified state; its
  // size after move is implementation-defined. Asserting the trailing
  // bytes confirms BufferWriter reuse works regardless of the STL.
  CHECK(second.size() >= 2);
  CHECK_EQ(second[second.size() - 2], static_cast<uint8_t>(0xBE));
  CHECK_EQ(second[second.size() - 1], static_cast<uint8_t>(0xEF));
}
