// Unit tests for src/common.{hpp,cpp}. The wire format is the contract
// between vbaurfs-server and vbaurfs-client; a regression in any of these
// helpers silently corrupts every RPC. This is the test surface that should
// have existed before the inlining work in #81-#86 and the value-init audit
// in #92/#93/#96/#108/#113/#114.

#include "test_main.hpp"

#include "common.hpp"
#include "raw_buffer.hpp"

#include <array>
#include <cerrno>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <sys/statvfs.h>

using namespace vbaurfs;

// ---------- BufferWriter / BufferReader round-trip ----------

TEST_CASE(buffer_writer_reader_u16_round_trip)
{
  BufferWriter w;
  w.u16(0x0000);
  w.u16(0x1234);
  w.u16(0xFFFF);

  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(6));

  BufferReader r(bytes);
  CHECK_EQ(r.u16(), static_cast<uint16_t>(0x0000));
  CHECK_EQ(r.u16(), static_cast<uint16_t>(0x1234));
  CHECK_EQ(r.u16(), static_cast<uint16_t>(0xFFFF));
}

TEST_CASE(buffer_writer_reader_u32_round_trip)
{
  BufferWriter w;
  w.u32(0u);
  w.u32(0xDEADBEEFu);
  w.u32(0xFFFFFFFFu);

  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(12));

  BufferReader r(bytes);
  CHECK_EQ(r.u32(), 0u);
  CHECK_EQ(r.u32(), 0xDEADBEEFu);
  CHECK_EQ(r.u32(), 0xFFFFFFFFu);
}

TEST_CASE(buffer_writer_reader_u64_round_trip)
{
  BufferWriter w;
  w.u64(0ull);
  w.u64(0x0123456789ABCDEFull);
  w.u64(0xFFFFFFFFFFFFFFFFull);

  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(24));

  BufferReader r(bytes);
  CHECK_EQ(r.u64(), 0ull);
  CHECK_EQ(r.u64(), 0x0123456789ABCDEFull);
  CHECK_EQ(r.u64(), 0xFFFFFFFFFFFFFFFFull);
}

TEST_CASE(buffer_writer_reader_signed_round_trip)
{
  BufferWriter w;
  w.i32(INT32_MIN);
  w.i32(-1);
  w.i32(INT32_MAX);
  w.i64(INT64_MIN);
  w.i64(-1);
  w.i64(INT64_MAX);

  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(36));

  BufferReader r(bytes);
  CHECK_EQ(r.i32(), INT32_MIN);
  CHECK_EQ(r.i32(), -1);
  CHECK_EQ(r.i32(), INT32_MAX);
  CHECK_EQ(r.i64(), INT64_MIN);
  CHECK_EQ(r.i64(), static_cast<int64_t>(-1));
  CHECK_EQ(r.i64(), INT64_MAX);
}

TEST_CASE(buffer_reader_short_read_throws)
{
  std::vector<uint8_t> bytes = {0x01, 0x02, 0x03};
  BufferReader r(bytes);
  CHECK_THROWS(r.u32(), std::runtime_error);
}

TEST_CASE(buffer_reader_short_u64_throws)
{
  std::vector<uint8_t> bytes = {0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07};
  BufferReader r(bytes);
  CHECK_THROWS(r.u64(), std::runtime_error);
}

TEST_CASE(buffer_reader_expect_end_succeeds_on_consumed)
{
  BufferWriter w;
  w.u32(42);
  std::vector<uint8_t> bytes = w.take();

  BufferReader r(bytes);
  CHECK_EQ(r.u32(), 42u);
  // Should not throw.
  r.expect_end();
}

TEST_CASE(buffer_reader_expect_end_throws_on_trailing)
{
  std::vector<uint8_t> bytes = {0,0,0,0, 0xAA};
  BufferReader r(bytes);
  CHECK_EQ(r.u32(), 0u);
  CHECK_THROWS(r.expect_end(), std::runtime_error);
}

// ---------- Wire byte-order (big-endian) ----------
//
// Round-trip tests above verify identity (write X, read X) but pass
// silently if both sides flipped to little-endian in lock-step (e.g. a
// regression that replaced htobe32 with htole32 in BufferWriter::u32 AND
// be32toh with le32toh in BufferReader::u32). The wire contract is
// big-endian on every byte that goes on the network — a uniform flip
// breaks every cross-host RPC even though the tests above pass. Pin the
// raw byte layout directly.

TEST_CASE(buffer_writer_u16_emits_big_endian_bytes)
{
  BufferWriter w;
  w.u16(0x1234);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(2));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0x12));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0x34));
}

TEST_CASE(buffer_writer_u32_emits_big_endian_bytes)
{
  BufferWriter w;
  w.u32(0x12345678u);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(4));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0x12));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0x34));
  CHECK_EQ(bytes[2], static_cast<uint8_t>(0x56));
  CHECK_EQ(bytes[3], static_cast<uint8_t>(0x78));
}

TEST_CASE(buffer_writer_u64_emits_big_endian_bytes)
{
  BufferWriter w;
  w.u64(0x0123456789ABCDEFull);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(8));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0x01));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0x23));
  CHECK_EQ(bytes[2], static_cast<uint8_t>(0x45));
  CHECK_EQ(bytes[3], static_cast<uint8_t>(0x67));
  CHECK_EQ(bytes[4], static_cast<uint8_t>(0x89));
  CHECK_EQ(bytes[5], static_cast<uint8_t>(0xAB));
  CHECK_EQ(bytes[6], static_cast<uint8_t>(0xCD));
  CHECK_EQ(bytes[7], static_cast<uint8_t>(0xEF));
}

TEST_CASE(buffer_writer_i32_negative_one_emits_all_ones)
{
  // Two's-complement -1 as u32 is 0xFFFFFFFF — same on the wire either
  // way, but pin it so a regression that flipped i32's static_cast to a
  // sign-magnitude conversion is caught immediately.
  BufferWriter w;
  w.i32(-1);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(4));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0xFF));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0xFF));
  CHECK_EQ(bytes[2], static_cast<uint8_t>(0xFF));
  CHECK_EQ(bytes[3], static_cast<uint8_t>(0xFF));
}

TEST_CASE(buffer_writer_i32_int_min_emits_msb_only)
{
  // INT32_MIN is 0x80000000 in two's complement. As big-endian bytes:
  // 80 00 00 00. A regression to sign-magnitude or to host-order would
  // produce different bytes and fail this test.
  BufferWriter w;
  w.i32(INT32_MIN);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(4));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0x80));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0x00));
  CHECK_EQ(bytes[2], static_cast<uint8_t>(0x00));
  CHECK_EQ(bytes[3], static_cast<uint8_t>(0x00));
}

TEST_CASE(buffer_writer_i64_int_min_emits_msb_only)
{
  // INT64_MIN as big-endian: 80 00 00 00 00 00 00 00.
  BufferWriter w;
  w.i64(INT64_MIN);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(8));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0x80));
  for(size_t i = 1; i < 8; ++i)
    CHECK_EQ(bytes[i], static_cast<uint8_t>(0x00));
}

TEST_CASE(buffer_reader_u16_decodes_big_endian)
{
  // The decode side of the contract: the reader must interpret bytes
  // [0x12,0x34] as 0x1234, not 0x3412. Without this test, a regression
  // that flips both encode AND decode (e.g. a sweep s/htobe32/htole32/
  // and s/be32toh/le32toh) silently passes the round-trip identity tests
  // because both sides are wrong consistently.
  std::vector<uint8_t> bytes = {0x12, 0x34};
  BufferReader r(bytes);
  CHECK_EQ(r.u16(), static_cast<uint16_t>(0x1234));
  r.expect_end();
}

TEST_CASE(buffer_reader_u32_decodes_big_endian)
{
  std::vector<uint8_t> bytes = {0x12, 0x34, 0x56, 0x78};
  BufferReader r(bytes);
  CHECK_EQ(r.u32(), 0x12345678u);
  r.expect_end();
}

TEST_CASE(buffer_reader_u64_decodes_big_endian)
{
  std::vector<uint8_t> bytes = {0x01, 0x23, 0x45, 0x67,
                                0x89, 0xAB, 0xCD, 0xEF};
  BufferReader r(bytes);
  CHECK_EQ(r.u64(), 0x0123456789ABCDEFull);
  r.expect_end();
}

TEST_CASE(buffer_writer_string_length_prefix_is_big_endian_u32)
{
  // The wire layout for string is: u32 length (big-endian), then the
  // raw bytes of the string. Pin both halves: bytes [0..3] are the BE
  // length, bytes [4..] are the payload byte-for-byte. A regression
  // that emitted the length as little-endian or as a u16 would fail
  // here even though string_round_trip stays green.
  BufferWriter w;
  w.string("hello", 5);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(4 + 5));
  // 5 in big-endian u32 = 00 00 00 05.
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0x00));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0x00));
  CHECK_EQ(bytes[2], static_cast<uint8_t>(0x00));
  CHECK_EQ(bytes[3], static_cast<uint8_t>(0x05));
  CHECK_EQ(bytes[4], static_cast<uint8_t>('h'));
  CHECK_EQ(bytes[5], static_cast<uint8_t>('e'));
  CHECK_EQ(bytes[6], static_cast<uint8_t>('l'));
  CHECK_EQ(bytes[7], static_cast<uint8_t>('l'));
  CHECK_EQ(bytes[8], static_cast<uint8_t>('o'));
}

TEST_CASE(buffer_writer_overwrite_u32_emits_big_endian_bytes)
{
  // overwrite_u32 has its own store_be32 path independent of u32().
  // Pin the wire layout directly so a regression in store_be32 (which
  // is hand-written, not via htobe32) is caught even when u32's encode
  // is correct.
  BufferWriter w;
  w.u32(0u);
  w.overwrite_u32(0, 0xCAFEBABEu);
  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), static_cast<size_t>(4));
  CHECK_EQ(bytes[0], static_cast<uint8_t>(0xCA));
  CHECK_EQ(bytes[1], static_cast<uint8_t>(0xFE));
  CHECK_EQ(bytes[2], static_cast<uint8_t>(0xBA));
  CHECK_EQ(bytes[3], static_cast<uint8_t>(0xBE));
}

// ---------- Bytes / strings ----------

TEST_CASE(buffer_writer_bytes_roundtrip)
{
  const uint8_t payload[] = {0xDE, 0xAD, 0xBE, 0xEF, 0xCA, 0xFE};
  BufferWriter w;
  w.bytes(payload, sizeof(payload));

  std::vector<uint8_t> bytes = w.take();
  CHECK_EQ(bytes.size(), sizeof(payload));
  CHECK_EQ(std::memcmp(bytes.data(), payload, sizeof(payload)), 0);
}

TEST_CASE(buffer_writer_bytes_zero_size_is_noop)
{
  BufferWriter w;
  w.bytes(nullptr, 0);
  std::vector<uint8_t> bytes = w.take();
  CHECK(bytes.empty());
}

TEST_CASE(buffer_reader_bytes_view_zero_returns_nullptr)
{
  std::vector<uint8_t> bytes = {0x01, 0x02};
  BufferReader r(bytes);
  const uint8_t *ptr = r.bytes_view(0);
  CHECK(ptr == nullptr);
  // Offset must not have advanced.
  CHECK_EQ(r.u16(), static_cast<uint16_t>(0x0102));
}

TEST_CASE(buffer_reader_bytes_view_overflow_safe)
{
  // Exercise the (size > size_ - offset_) path including the unsigned-
  // overflow guard: ask for SIZE_MAX bytes from a partial buffer.
  std::vector<uint8_t> bytes = {0,0,0,0};
  BufferReader r(bytes);
  CHECK_THROWS(r.bytes_view(SIZE_MAX), std::runtime_error);
}

TEST_CASE(buffer_writer_reader_string_round_trip)
{
  BufferWriter w;
  w.string("hello", 5);
  w.string("", 0);
  w.string("with\0nul", 8);

  std::vector<uint8_t> bytes = w.take();
  BufferReader r(bytes);

  CHECK_EQ(r.string(), std::string("hello"));
  CHECK_EQ(r.string(), std::string(""));
  CHECK_EQ(r.string(), std::string("with\0nul", 8));
  r.expect_end();
}

TEST_CASE(buffer_reader_string_view_does_not_alloc)
{
  BufferWriter w;
  w.string("/path/to/file", 13);

  std::vector<uint8_t> bytes = w.take();
  BufferReader r(bytes);

  std::string_view sv = r.string_view();
  CHECK_EQ(sv.size(), static_cast<size_t>(13));
  CHECK(sv == std::string_view("/path/to/file"));
  r.expect_end();
}

TEST_CASE(buffer_reader_string_view_empty_safe)
{
  BufferWriter w;
  w.string("", 0);
  std::vector<uint8_t> bytes = w.take();
  BufferReader r(bytes);

  std::string_view sv = r.string_view();
  CHECK(sv.empty());
  // The ptr is allowed to be null on a 0-length view; callers must use
  // .size() before dereferencing .data().
  r.expect_end();
}

TEST_CASE(buffer_reader_string_throws_when_length_prefix_exceeds_buffer)
{
  // Length-prefix says 100 bytes follow but the buffer holds only 5.
  // The string() body delegates to bytes_view(100) which must trip the
  // overflow guard (offset_ + 100 > size_). Without this test, a
  // regression that dropped the bytes_view bounds check while keeping
  // the round-trip happy path would let a hostile peer trigger an
  // out-of-bounds read inside the std::string ctor.
  std::vector<uint8_t> bytes = {0x00, 0x00, 0x00, 0x64,  // length=100 BE
                                'a',  'b',  'c',  'd', 'e'};
  BufferReader r(bytes);
  CHECK_THROWS(r.string(), std::runtime_error);
}

TEST_CASE(buffer_reader_string_view_throws_when_length_prefix_exceeds_buffer)
{
  // Mirror of the above for the non-allocating string_view path. The
  // hot server-dispatch read path uses string_view, so the bounds check
  // must hold there too. Forge a length prefix of 0xFFFFFFFF (~4 GiB)
  // to also exercise the unsigned-overflow case in bytes_view.
  std::vector<uint8_t> bytes = {0xFF, 0xFF, 0xFF, 0xFF, 'x'};
  BufferReader r(bytes);
  CHECK_THROWS(r.string_view(), std::runtime_error);
}

TEST_CASE(buffer_reader_string_throws_when_length_prefix_truncated)
{
  // Only 3 bytes in the buffer — not even the u32 length prefix can
  // be read. string()'s first action is u32() which must throw
  // "short protocol read".
  std::vector<uint8_t> bytes = {0x00, 0x00, 0x05};
  BufferReader r(bytes);
  CHECK_THROWS(r.string(), std::runtime_error);
}

TEST_CASE(buffer_reader_short_read_is_plain_runtime_error_not_rpc_error)
{
  // DoS regression (server.cpp dispatch_request catch-chain): a malformed
  // wire frame — e.g. a GetAttr with an empty payload — drives the server's
  // decode_path() into BufferReader::string_view(), whose u32() length read
  // throws "short protocol read". That exception is a *plain*
  // std::runtime_error, NOT an RpcError. dispatch_request originally caught
  // only RpcError + std::invalid_argument, so this escaped the worker thread
  // into std::terminate and crashed the whole multi-tenant server with one
  // unauth frame. This test pins the type relationship the fix depends on:
  //   (a) the decode throws std::runtime_error (so a catch(const
  //       std::exception&) catch-all in dispatch_request will catch it), and
  //   (b) it is NOT an RpcError (so the original catch(const RpcError&)
  //       genuinely missed it — i.e. the catch-all is load-bearing, not
  //       redundant). If a future refactor makes BufferReader throw RpcError
  //       instead, (b) flips and this test fires to prompt re-checking the
  //       dispatch catch-chain.
  std::vector<uint8_t> empty_getattr_payload;  // zero-length: the DoS frame
  BufferReader r(empty_getattr_payload);
  // Assertion (a): the decode throws std::runtime_error. NOTE this CHECK alone
  // does NOT enforce (b): RpcError derives from std::runtime_error, so it would
  // also pass for an RpcError. The (b) "NOT an RpcError" guarantee is enforced
  // ONLY by the manual try/catch below (catch(RpcError) ordered before
  // catch(runtime_error)). Do not delete that block as "redundant" — it is the
  // sole assertion that detects an RpcError regression in BufferReader.
  CHECK_THROWS(r.string_view(), std::runtime_error);

  bool was_rpc_error = false;
  try
    {
      BufferReader r2(empty_getattr_payload);
      (void)r2.string_view();
    }
  catch(const RpcError &)
    {
      // Reaching here would mean the original catch(const RpcError&) in
      // dispatch_request had handled it — i.e. no DoS. It does NOT, so this
      // branch must stay untaken.
      was_rpc_error = true;
    }
  catch(const std::runtime_error &)
    {
      // expected: plain runtime_error, already asserted by CHECK_THROWS above
    }
  CHECK(!was_rpc_error);
}

// ---------- BufferWriter::overwrite_u32 ----------

TEST_CASE(buffer_writer_overwrite_u32_in_range)
{
  BufferWriter w;
  w.u32(0x11111111u);
  w.u32(0x22222222u);
  w.u32(0x33333333u);

  // Overwrite the middle slot.
  w.overwrite_u32(4, 0xAAAAAAAAu);

  std::vector<uint8_t> bytes = w.take();
  BufferReader r(bytes);
  CHECK_EQ(r.u32(), 0x11111111u);
  CHECK_EQ(r.u32(), 0xAAAAAAAAu);
  CHECK_EQ(r.u32(), 0x33333333u);
}

TEST_CASE(buffer_writer_overwrite_u32_out_of_range_throws)
{
  BufferWriter w;
  w.u32(0u);  // 4-byte buffer

  // offset=4 is the byte just past the end; offset+4 > size, must throw.
  CHECK_THROWS(w.overwrite_u32(4, 0u), std::runtime_error);
  CHECK_THROWS(w.overwrite_u32(100, 0u), std::runtime_error);
}

// ---------- RpcError ----------

TEST_CASE(rpc_error_carries_errnum_and_message)
{
  const RpcError err(EIO, "disk on fire");

  CHECK_EQ(err.errnum(), EIO);
  CHECK(std::string(err.what()) == "disk on fire");
}

// ---------- RequestCredentials ----------

TEST_CASE(request_credentials_valid_predicate)
{
  RequestCredentials c;
  // default-constructed: both fields kInvalidCredentialID, must NOT be valid.
  CHECK(!c.valid());

  c.uid = 0;
  c.gid = 0;
  CHECK(c.valid());

  c.uid = 1000;
  c.gid = kInvalidCredentialID;
  CHECK(!c.valid());

  c.uid = kInvalidCredentialID;
  c.gid = 1000;
  CHECK(!c.valid());

  c.uid = 1000;
  c.gid = 1000;
  CHECK(c.valid());
}

TEST_CASE(redact_config_auth_token_clears_raw_token)
{
  const std::string config =
    "listen=\"127.0.0.1:9900\"\n"
    "auth-token=\"dummy-secret\"\n"
    "auth-token-file=\"/tmp/vbaurfs.token\"\n";

  const std::string redacted = redact_config_auth_token(config);
  CHECK(redacted.find("dummy-secret") == std::string::npos);
  CHECK(redacted.find("auth-token=\"\"") != std::string::npos);
  CHECK(redacted.find("auth-token-file=\"/tmp/vbaurfs.token\"") != std::string::npos);
}

TEST_CASE(redact_config_auth_token_only_matches_exact_key)
{
  const std::string config =
    "\tauth-token=plain-secret\n"
    "nested-auth-token=\"not-secret\"\n"
    "auth-token-file=\"/tmp/vbaurfs.token\"\n";

  const std::string redacted = redact_config_auth_token(config);
  CHECK(redacted.find("plain-secret") == std::string::npos);
  CHECK(redacted.find("\tauth-token=\"\"") != std::string::npos);
  CHECK(redacted.find("nested-auth-token=\"not-secret\"") != std::string::npos);
  CHECK(redacted.find("auth-token-file=\"/tmp/vbaurfs.token\"") != std::string::npos);
}

TEST_CASE(redact_config_auth_token_clears_multiline_token)
{
  const std::string config =
    "auth-token='''"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
    "LEAK"
    "'''\n"
    "auth-token-file=\"/tmp/vbaurfs.token\"\n";

  const std::string redacted = redact_config_auth_token(config);
  CHECK(redacted.find("AAAAAAAA") == std::string::npos);
  CHECK(redacted.find("LEAK") == std::string::npos);
  CHECK(redacted.find("auth-token=\"\"") != std::string::npos);
  CHECK(redacted.find("auth-token-file=\"/tmp/vbaurfs.token\"") != std::string::npos);
}

// ---------- decode_message_header ----------

TEST_CASE(decode_message_header_accepts_fixed_size_wire_view)
{
  std::array<uint8_t,kWireMessageHeaderSize> raw{};
  store_be32(raw.data() + 0,kProtocolMagic);
  store_be16(raw.data() + 4,kProtocolVersion);
  store_be16(raw.data() + 6,static_cast<uint16_t>(Opcode::StatFs));
  store_be64(raw.data() + 8,0x0102030405060708ull);
  store_be32(raw.data() + 16,static_cast<uint32_t>(-7));
  store_be32(raw.data() + 20,5);
  store_be32(raw.data() + 24,1234);
  store_be32(raw.data() + 28,5678);

  MessageHeader header;
  decode_message_header(EncodedMessageHeaderView(raw),&header);

  CHECK_EQ(header.magic,kProtocolMagic);
  CHECK_EQ(header.version,kProtocolVersion);
  CHECK_EQ(static_cast<uint16_t>(header.opcode),static_cast<uint16_t>(Opcode::StatFs));
  CHECK_EQ(header.request_id,0x0102030405060708ull);
  CHECK_EQ(header.status,-7);
  CHECK_EQ(header.payload_size,5u);
  CHECK_EQ(header.credentials.uid,1234u);
  CHECK_EQ(header.credentials.gid,5678u);
}

TEST_CASE(encoded_message_header_view_rejects_wrong_size_buffer)
{
  std::array<uint8_t,kWireMessageHeaderSize - 1> raw{};

  CHECK_THROWS(EncodedMessageHeaderView::from_buffer(raw.data(),raw.size()),
               std::invalid_argument);
}

// ---------- parse_endpoint ----------

TEST_CASE(parse_endpoint_basic)
{
  Endpoint e = parse_endpoint("server.example.com:9900");
  CHECK_EQ(e.host, std::string("server.example.com"));
  CHECK_EQ(e.port, static_cast<uint16_t>(9900));
}

TEST_CASE(parse_endpoint_ipv4)
{
  Endpoint e = parse_endpoint("127.0.0.1:1");
  CHECK_EQ(e.host, std::string("127.0.0.1"));
  CHECK_EQ(e.port, static_cast<uint16_t>(1));
}

TEST_CASE(parse_endpoint_uses_last_colon_for_ipv6_like)
{
  // The implementation does rfind(':'), so "[::1]:80"-style input should
  // split at the final colon — host="[::1]", port=80. This locks in the
  // current behavior; if we ever add proper [host]:port handling, this
  // test is the canary.
  Endpoint e = parse_endpoint("[::1]:80");
  CHECK_EQ(e.host, std::string("[::1]"));
  CHECK_EQ(e.port, static_cast<uint16_t>(80));
}

TEST_CASE(parse_endpoint_no_colon_throws)
{
  CHECK_THROWS(parse_endpoint("hostonly"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_empty_host_throws)
{
  CHECK_THROWS(parse_endpoint(":9900"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_empty_port_throws)
{
  CHECK_THROWS(parse_endpoint("host:"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_port_out_of_range_throws)
{
  CHECK_THROWS(parse_endpoint("host:65536"), std::invalid_argument);
  CHECK_THROWS(parse_endpoint("host:99999"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_non_numeric_port_throws)
{
  CHECK_THROWS(parse_endpoint("host:abc"), std::invalid_argument);
  CHECK_THROWS(parse_endpoint("host:80x"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_port_zero_is_accepted)
{
  // Port 0 is special on Linux (kernel-assigned ephemeral port for a
  // listen()), but parse_endpoint has no domain-specific filter for it —
  // the only port checks are non-empty, fully numeric, and <= 65535. Pin
  // the current accepting behavior so a future caller that wants to
  // reject port 0 has to opt in (and update this test in the same commit).
  Endpoint e = parse_endpoint("host:0");
  CHECK_EQ(e.host, std::string("host"));
  CHECK_EQ(e.port, static_cast<uint16_t>(0));
}

TEST_CASE(parse_endpoint_leading_zero_port_is_accepted)
{
  // strtoul("00080", ..., 10) yields 80 — leading zeros are not octal in
  // base-10 mode. Pin this so a future migration to strtoul(..., 0) (which
  // would auto-detect octal) is caught: "00080" would still parse but
  // "0123" would suddenly become 83 (octal) instead of 123. Both
  // interpretations would silently mis-route every connection.
  Endpoint e = parse_endpoint("host:00080");
  CHECK_EQ(e.port, static_cast<uint16_t>(80));
}

TEST_CASE(parse_endpoint_plus_sign_port_throws)
{
  CHECK_THROWS(parse_endpoint("host:+80"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_negative_port_throws)
{
  // strtoul accepts a leading '-' but interprets the result as a huge
  // unsigned. Either the result wraps past 65535 (caught by the range
  // check) or the unary-minus on an unsigned wraps and is also rejected.
  // Pin the throw so a regression to strtol (signed) silently treating
  // "-5" as a real port number is caught.
  CHECK_THROWS(parse_endpoint("host:-5"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_leading_whitespace_port_throws)
{
  CHECK_THROWS(parse_endpoint("host: 80"), std::invalid_argument);
  CHECK_THROWS(parse_endpoint("host:\t80"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_trailing_whitespace_port_throws)
{
  // The asymmetry of strtoul: leading whitespace is skipped, but
  // trailing whitespace makes *end point at the space — and the
  // (*end != '\0') check rejects it. Pin both halves so a switch to
  // a "trim then parse" formulation (which would accept both) is
  // caught.
  CHECK_THROWS(parse_endpoint("host:80 "), std::invalid_argument);
}

TEST_CASE(parse_endpoint_hex_port_throws)
{
  // strtoul(..., 10) rejects '0x'-prefixed input as soon as the 'x' is
  // hit. Pin so a future migration to strtoul(..., 0) (auto base) is
  // caught: it would parse "host:0x10" as port 16, which collides with
  // the leading-zero behavior in surprising ways.
  CHECK_THROWS(parse_endpoint("host:0x10"), std::invalid_argument);
}

TEST_CASE(parse_endpoint_just_colon_throws)
{
  // The empty-host check fires because colon is at position 0.
  CHECK_THROWS(parse_endpoint(":"), std::invalid_argument);
}

// ---------- serialize_stat / deserialize_stat ----------

TEST_CASE(serialize_stat_round_trip)
{
  struct stat in{};
  in.st_ino    = 0x1122334455667788ull;
  in.st_size   = 0x00000000ABCDEF01ull;
  in.st_mode   = 0100644;
  in.st_nlink  = 3;
  in.st_uid    = 1000;
  in.st_gid    = 2000;
  in.st_atim.tv_sec  = 1700000000;
  in.st_atim.tv_nsec = 123456789;
  in.st_mtim.tv_sec  = 1700000100;
  in.st_mtim.tv_nsec = 987654321;
  in.st_ctim.tv_sec  = 1700000200;
  in.st_ctim.tv_nsec = 111222333;
  in.st_blocks  = 16;
  in.st_blksize = 4096;
  in.st_dev     = 0x0000000000FD0001ull;

  BufferWriter w;
  serialize_stat(&w, in);
  std::vector<uint8_t> bytes = w.take();

  // Wire size for stat is kStatWireSize bytes (see common.hpp).
  CHECK_EQ(bytes.size(), static_cast<size_t>(kStatWireSize));

  BufferReader r(bytes);
  struct stat out = deserialize_stat(&r);
  r.expect_end();

  CHECK_EQ(out.st_ino,         in.st_ino);
  CHECK_EQ(out.st_size,        in.st_size);
  CHECK_EQ(out.st_mode,        in.st_mode);
  CHECK_EQ(out.st_nlink,       in.st_nlink);
  CHECK_EQ(out.st_uid,         in.st_uid);
  CHECK_EQ(out.st_gid,         in.st_gid);
  CHECK_EQ(out.st_atim.tv_sec, in.st_atim.tv_sec);
  CHECK_EQ(out.st_atim.tv_nsec,in.st_atim.tv_nsec);
  CHECK_EQ(out.st_mtim.tv_sec, in.st_mtim.tv_sec);
  CHECK_EQ(out.st_mtim.tv_nsec,in.st_mtim.tv_nsec);
  CHECK_EQ(out.st_ctim.tv_sec, in.st_ctim.tv_sec);
  CHECK_EQ(out.st_ctim.tv_nsec,in.st_ctim.tv_nsec);
  CHECK_EQ(out.st_blocks,      in.st_blocks);
  CHECK_EQ(out.st_blksize,     in.st_blksize);
  CHECK_EQ(out.st_dev,         in.st_dev);
}

TEST_CASE(deserialize_stat_transmits_rdev_and_dev)
{
  // st_rdev IS on the wire (protocol v8) so a device file in the export
  // reports its real rdev. st_dev joined it in v17: the client keys every
  // name of one backing (st_dev,st_ino) to one kernel inode, so a hardlink
  // alias must never be confused with an equal inode number on another
  // backing filesystem inside the export.
  struct stat in{};
  in.st_ino   = 1;
  in.st_size  = 0;
  in.st_mode  = 0100644;
  in.st_nlink = 1;
  in.st_uid   = 0;
  in.st_gid   = 0;
  in.st_rdev  = 0x7777777777777777ull;
  in.st_dev   = 0x1234ull;

  BufferWriter w;
  serialize_stat(&w, in);
  std::vector<uint8_t> bytes = w.take();

  BufferReader r(bytes);
  struct stat out = deserialize_stat(&r);
  CHECK_EQ(out.st_dev,  in.st_dev);
  CHECK_EQ(out.st_rdev, in.st_rdev);
}

// ---------- serialize_statvfs / deserialize_statvfs ----------

TEST_CASE(serialize_statvfs_round_trip)
{
  struct statvfs in;
  std::memset(&in, 0, sizeof(in));
  in.f_bsize   = 4096;
  in.f_frsize  = 4096;
  in.f_blocks  = 1ull << 32;
  in.f_bfree   = 0x1122334455667788ull;
  in.f_bavail  = 0x99AABBCCDDEEFF00ull;
  in.f_files   = 1024;
  in.f_ffree   = 512;
  in.f_favail  = 256;
  in.f_namemax = 255;

  BufferWriter w;
  serialize_statvfs(&w, in);
  std::vector<uint8_t> bytes = w.take();

  // Wire size for statvfs is kStatvfsWireSize bytes (9 * u64).
  CHECK_EQ(bytes.size(), static_cast<size_t>(kStatvfsWireSize));

  BufferReader r(bytes);
  struct statvfs out = deserialize_statvfs(&r);
  r.expect_end();

  CHECK_EQ(out.f_bsize,   in.f_bsize);
  CHECK_EQ(out.f_frsize,  in.f_frsize);
  CHECK_EQ(out.f_blocks,  in.f_blocks);
  CHECK_EQ(out.f_bfree,   in.f_bfree);
  CHECK_EQ(out.f_bavail,  in.f_bavail);
  CHECK_EQ(out.f_files,   in.f_files);
  CHECK_EQ(out.f_ffree,   in.f_ffree);
  CHECK_EQ(out.f_favail,  in.f_favail);
  CHECK_EQ(out.f_namemax, in.f_namemax);
}

// ---------- serialize_statx / deserialize_statx ----------

TEST_CASE(serialize_statx_round_trip)
{
  StatxData in{};
  in.mask            = 0x7FF;
  in.blksize         = 4096;
  in.attributes      = 0x0000000000000004ull;
  in.nlink           = 2;
  in.uid             = 1000;
  in.gid             = 2000;
  in.mode            = 0100755;     // u16 — the only u16 in StatxData
  in.ino             = 0xCAFEBABEDEADBEEFull;
  in.size            = 1ull << 40;
  in.blocks          = 1ull << 20;
  in.attributes_mask = 0xFFFFFFFFFFFFFFFFull;
  in.atime = {1700000000, 100};
  in.btime = {1690000000, 200};
  in.ctime = {1700000100, 300};
  in.mtime = {1700000200, 400};
  in.rdev_major = 8;
  in.rdev_minor = 0;
  in.dev_major  = 253;
  in.dev_minor  = 1;

  BufferWriter w;
  serialize_statx(&w, in);
  std::vector<uint8_t> bytes = w.take();

  // Wire size for statx is kStatxWireSize bytes.
  CHECK_EQ(bytes.size(), static_cast<size_t>(kStatxWireSize));

  BufferReader r(bytes);
  StatxData out = deserialize_statx(&r);
  r.expect_end();

  CHECK_EQ(out.mask,            in.mask);
  CHECK_EQ(out.blksize,         in.blksize);
  CHECK_EQ(out.attributes,      in.attributes);
  CHECK_EQ(out.nlink,           in.nlink);
  CHECK_EQ(out.uid,             in.uid);
  CHECK_EQ(out.gid,             in.gid);
  CHECK_EQ(out.mode,            in.mode);
  CHECK_EQ(out.ino,             in.ino);
  CHECK_EQ(out.size,            in.size);
  CHECK_EQ(out.blocks,          in.blocks);
  CHECK_EQ(out.attributes_mask, in.attributes_mask);
  CHECK_EQ(out.atime.tv_sec,    in.atime.tv_sec);
  CHECK_EQ(out.atime.tv_nsec,   in.atime.tv_nsec);
  CHECK_EQ(out.btime.tv_sec,    in.btime.tv_sec);
  CHECK_EQ(out.btime.tv_nsec,   in.btime.tv_nsec);
  CHECK_EQ(out.ctime.tv_sec,    in.ctime.tv_sec);
  CHECK_EQ(out.ctime.tv_nsec,   in.ctime.tv_nsec);
  CHECK_EQ(out.mtime.tv_sec,    in.mtime.tv_sec);
  CHECK_EQ(out.mtime.tv_nsec,   in.mtime.tv_nsec);
  CHECK_EQ(out.rdev_major,      in.rdev_major);
  CHECK_EQ(out.rdev_minor,      in.rdev_minor);
  CHECK_EQ(out.dev_major,       in.dev_major);
  CHECK_EQ(out.dev_minor,       in.dev_minor);
}

// ---------- resolve_export_path_into ----------

TEST_CASE(resolve_export_path_basic)
{
  std::string out;
  resolve_export_path_into(&out, "/srv/share", "/foo/bar");
  CHECK_EQ(out, std::string("/srv/share/foo/bar"));
}

TEST_CASE(resolve_export_path_root_returns_export_root)
{
  std::string out;
  resolve_export_path_into(&out, "/srv/share", "/");
  CHECK_EQ(out, std::string("/srv/share"));
}

TEST_CASE(resolve_export_path_empty_returns_export_root)
{
  std::string out;
  resolve_export_path_into(&out, "/srv/share", "");
  CHECK_EQ(out, std::string("/srv/share"));
}

TEST_CASE(resolve_export_path_collapses_double_slashes)
{
  std::string out;
  resolve_export_path_into(&out, "/srv", "/foo//bar///baz");
  CHECK_EQ(out, std::string("/srv/foo/bar/baz"));
}

TEST_CASE(resolve_export_path_drops_dot_segments)
{
  std::string out;
  resolve_export_path_into(&out, "/srv", "/foo/./bar/./baz/.");
  CHECK_EQ(out, std::string("/srv/foo/bar/baz"));
}

TEST_CASE(resolve_export_path_strips_trailing_slash)
{
  std::string out;
  resolve_export_path_into(&out, "/srv", "/foo/");
  CHECK_EQ(out, std::string("/srv/foo"));
}

TEST_CASE(resolve_export_path_traversal_dotdot_throws)
{
  std::string out;
  CHECK_THROWS(resolve_export_path_into(&out, "/srv", "/foo/../etc"),
               std::invalid_argument);
}

TEST_CASE(resolve_export_path_dotdot_at_start_throws)
{
  std::string out;
  CHECK_THROWS(resolve_export_path_into(&out, "/srv", "/.."),
               std::invalid_argument);
}

TEST_CASE(resolve_export_path_embedded_nul_throws)
{
  std::string out;
  std::string_view bad("foo\0bar", 7);
  CHECK_THROWS(resolve_export_path_into(&out, "/srv", bad),
               std::invalid_argument);
}

TEST_CASE(resolve_export_path_reuses_caller_storage)
{
  // The whole point of the _into variant is allocation reuse: clear()
  // without releasing capacity. Verify the second call doesn't shrink
  // capacity below what the first reached.
  std::string out;
  resolve_export_path_into(&out, "/srv", "/this/is/a/longer/path");
  const size_t cap_after_long = out.capacity();

  resolve_export_path_into(&out, "/srv", "/short");
  CHECK_EQ(out, std::string("/srv/short"));
  CHECK(out.capacity() >= cap_after_long);
}

TEST_CASE(resolve_export_path_leading_double_slash_collapses)
{
  // "//foo" is the same as "/foo" — leading slashes are collapsed by
  // the same empty-segment skip that handles middle "//" runs. Pin
  // the behavior so a regression that emitted an extra slash at the
  // start of the result (which would later trip up server-side
  // canonical-path comparisons) is caught.
  std::string out;
  resolve_export_path_into(&out, "/srv", "//foo/bar");
  CHECK_EQ(out, std::string("/srv/foo/bar"));
}

TEST_CASE(resolve_export_path_trailing_double_slash_stripped)
{
  // Multi-trailing-slashes are likewise collapsed to nothing.
  std::string out;
  resolve_export_path_into(&out, "/srv", "/foo//");
  CHECK_EQ(out, std::string("/srv/foo"));
}

TEST_CASE(resolve_export_path_export_root_with_trailing_slash_kept_verbatim)
{
  // The current implementation appends export_root verbatim — it does
  // NOT strip a trailing slash. Caller's responsibility (server.cpp's
  // canonical_export_root resolves with realpath which removes it).
  // This test pins the current behavior so a future change to trim
  // becomes deliberate; if you do trim, update the assertion in the
  // same commit.
  std::string out;
  resolve_export_path_into(&out, "/srv/", "/foo");
  CHECK_EQ(out, std::string("/srv//foo"));
}

TEST_CASE(resolve_export_path_dotdot_as_substring_is_allowed)
{
  // Only a literal ".." segment (len==2 with two dots) is rejected.
  // A segment that merely *contains* ".." (len==5 like "foo..") or
  // starts with ".." but has more chars (len==5 like "..foo") is a
  // legal POSIX filename and must be allowed through. This test pins
  // the security boundary: rejecting these would block legitimate
  // hidden-file accesses; allowing literal ".." traversal would be
  // a security hole.
  std::string out;
  resolve_export_path_into(&out, "/srv", "/foo..bar/baz..");
  CHECK_EQ(out, std::string("/srv/foo..bar/baz.."));

  resolve_export_path_into(&out, "/srv", "/..foo/.bar");
  CHECK_EQ(out, std::string("/srv/..foo/.bar"));
}

TEST_CASE(resolve_export_path_single_dot_segment_dropped_at_start)
{
  // Segment "." is dropped just like an empty segment. Pin the start-
  // of-path case explicitly — most current tests have "." in the
  // middle.
  std::string out;
  resolve_export_path_into(&out, "/srv", "/./foo");
  CHECK_EQ(out, std::string("/srv/foo"));
}

TEST_CASE(resolve_export_path_no_leading_slash_works)
{
  // Paths without a leading slash are accepted — the empty first
  // segment is dropped by the same len==0 skip that collapses
  // double-slashes, so "foo/bar" produces the same output as
  // "/foo/bar". Pin this so wire callers that omit the leading
  // slash still work.
  std::string out;
  resolve_export_path_into(&out, "/srv", "foo/bar");
  CHECK_EQ(out, std::string("/srv/foo/bar"));
}

TEST_CASE(resolve_export_path_dotdot_in_middle_throws)
{
  // The traversal check fires on any ".." segment, not only at the
  // start. Confirm middle and trailing positions are also caught —
  // a security regression that only checked the first segment would
  // pass the at-start test but let "/foo/../etc/passwd" through.
  std::string out;
  CHECK_THROWS(resolve_export_path_into(&out, "/srv", "/foo/bar/../baz"),
               std::invalid_argument);
  CHECK_THROWS(resolve_export_path_into(&out, "/srv", "/foo/.."),
               std::invalid_argument);
}

// ---------- serialize_stat / statvfs / statx exact wire byte layout ----------

// Bounds-checked reads over the public big-endian helpers in common.hpp.
// The offset guard turns a mistyped offset into a clean test failure instead
// of an out-of-bounds read.
static uint32_t
read_be32_at(const std::vector<uint8_t> &bytes, const size_t offset)
{
  if(offset >= bytes.size() || bytes.size() - offset < 4)
    throw std::out_of_range("read_be32_at: offset out of bounds");
  return read_be32(bytes.data() + offset);
}

static uint64_t
read_be64_at(const std::vector<uint8_t> &bytes, const size_t offset)
{
  if(offset >= bytes.size() || bytes.size() - offset < 8)
    throw std::out_of_range("read_be64_at: offset out of bounds");
  return read_be64(bytes.data() + offset);
}

static uint16_t
read_be16_at(const std::vector<uint8_t> &bytes, const size_t offset)
{
  if(offset >= bytes.size() || bytes.size() - offset < 2)
    throw std::out_of_range("read_be16_at: offset out of bounds");
  return read_be16(bytes.data() + offset);
}

TEST_CASE(serialize_stat_wire_byte_layout_is_exact)
{
  // The existing serialize_stat_round_trip test is symmetric: a regression
  // that swapped (st_uid, st_gid) in BOTH serialize_stat and deserialize_stat
  // would silently round-trip clean while breaking every existing
  // server↔client pair on the wire (the server would deserialize the
  // client's serialized uid into a struct with the value sitting in gid).
  // This test pins the field-by-field offsets so a swap fails here.
  //
  // Wire layout (kStatWireSize=96 bytes; matches serialize_stat's contract):
  //   offset 0:  u64 st_ino
  //   offset 8:  u64 st_size
  //   offset 16: u32 st_mode
  //   offset 20: u32 st_nlink
  //   offset 24: u32 st_uid
  //   offset 28: u32 st_gid
  //   offset 32: i64 st_atim.tv_sec
  //   offset 40: i64 st_mtim.tv_sec
  //   offset 48: i64 st_ctim.tv_sec
  //   offset 56: u32 st_atim.tv_nsec
  //   offset 60: u32 st_mtim.tv_nsec
  //   offset 64: u32 st_ctim.tv_nsec
  //   offset 68: u64 st_blocks
  //   offset 76: u32 st_blksize
  //   offset 80: u64 st_rdev
  //   offset 88: u64 st_dev
  // Use distinguishable sentinel values per field so the assertions report
  // a meaningful diff if a field lands at the wrong offset.
  struct stat in{};
  in.st_ino    = 0xA00000000000000Aull;
  // Bit-63-set pattern: st_size is signed off_t, so this pins that a
  // negative/high-bit value survives the signed->uint64 serialization
  // intact (top byte at wire offset 8 must be 0xB0). static_cast keeps
  // the out-of-range-to-signed conversion well-defined and warning-free.
  in.st_size   = static_cast<off_t>(0xB00000000000000Bull);
  in.st_mode   = 0xC0000C0Cu;
  in.st_nlink  = 0xD0000D0Du;
  in.st_uid    = 0xE0000E0Eu;
  in.st_gid    = 0xF0000F0Fu;
  in.st_atim.tv_sec  = 0x111111111111111Aull;
  in.st_mtim.tv_sec  = 0x222222222222222Bull;
  in.st_ctim.tv_sec  = 0x333333333333333Cull;
  in.st_atim.tv_nsec = 0x10000010u;
  in.st_mtim.tv_nsec = 0x20000020u;
  in.st_ctim.tv_nsec = 0x30000030u;
  in.st_blocks  = 0x4444444444444444ull;
  in.st_blksize = 0x55555555u;
  in.st_rdev   = 0x6666666666666666ull;
  in.st_dev    = 0x7777777777777777ull;

  BufferWriter w;
  serialize_stat(&w, in);
  std::vector<uint8_t> bytes = w.take();

  CHECK_EQ(bytes.size(), static_cast<size_t>(kStatWireSize));
  CHECK_EQ(read_be64_at(bytes,  0), static_cast<uint64_t>(in.st_ino));
  CHECK_EQ(read_be64_at(bytes,  8), static_cast<uint64_t>(in.st_size));
  CHECK_EQ(read_be32_at(bytes, 16), static_cast<uint32_t>(in.st_mode));
  CHECK_EQ(read_be32_at(bytes, 20), static_cast<uint32_t>(in.st_nlink));
  CHECK_EQ(read_be32_at(bytes, 24), static_cast<uint32_t>(in.st_uid));
  CHECK_EQ(read_be32_at(bytes, 28), static_cast<uint32_t>(in.st_gid));
  CHECK_EQ(read_be64_at(bytes, 32), static_cast<uint64_t>(in.st_atim.tv_sec));
  CHECK_EQ(read_be64_at(bytes, 40), static_cast<uint64_t>(in.st_mtim.tv_sec));
  CHECK_EQ(read_be64_at(bytes, 48), static_cast<uint64_t>(in.st_ctim.tv_sec));
  CHECK_EQ(read_be32_at(bytes, 56), static_cast<uint32_t>(in.st_atim.tv_nsec));
  CHECK_EQ(read_be32_at(bytes, 60), static_cast<uint32_t>(in.st_mtim.tv_nsec));
  CHECK_EQ(read_be32_at(bytes, 64), static_cast<uint32_t>(in.st_ctim.tv_nsec));
  CHECK_EQ(read_be64_at(bytes, 68), static_cast<uint64_t>(in.st_blocks));
  CHECK_EQ(read_be32_at(bytes, 76), static_cast<uint32_t>(in.st_blksize));
  CHECK_EQ(read_be64_at(bytes, 80), static_cast<uint64_t>(in.st_rdev));
  CHECK_EQ(read_be64_at(bytes, 88), static_cast<uint64_t>(in.st_dev));
}

TEST_CASE(serialize_statvfs_wire_byte_layout_is_exact)
{
  // Wire layout (kStatvfsWireSize=72 bytes; 9 * u64):
  //   offset 0:  u64 f_bsize
  //   offset 8:  u64 f_frsize
  //   offset 16: u64 f_blocks
  //   offset 24: u64 f_bfree
  //   offset 32: u64 f_bavail
  //   offset 40: u64 f_files
  //   offset 48: u64 f_ffree
  //   offset 56: u64 f_favail
  //   offset 64: u64 f_namemax
  struct statvfs in;
  std::memset(&in, 0, sizeof(in));
  in.f_bsize   = 0x1111111111111111ull;
  in.f_frsize  = 0x2222222222222222ull;
  in.f_blocks  = 0x3333333333333333ull;
  in.f_bfree   = 0x4444444444444444ull;
  in.f_bavail  = 0x5555555555555555ull;
  in.f_files   = 0x6666666666666666ull;
  in.f_ffree   = 0x7777777777777777ull;
  in.f_favail  = 0x8888888888888888ull;
  // Full-width value: f_namemax is serialized as a u64 (offset 64), so pin
  // all 8 wire bytes. static_cast<uint64_t> keeps this exact regardless of
  // whether f_namemax is 32- or 64-bit unsigned long on the build platform.
  in.f_namemax = static_cast<decltype(in.f_namemax)>(0x9999999999999999ull);

  BufferWriter w;
  serialize_statvfs(&w, in);
  std::vector<uint8_t> bytes = w.take();

  CHECK_EQ(bytes.size(), static_cast<size_t>(kStatvfsWireSize));
  CHECK_EQ(read_be64_at(bytes,  0), in.f_bsize);
  CHECK_EQ(read_be64_at(bytes,  8), in.f_frsize);
  CHECK_EQ(read_be64_at(bytes, 16), in.f_blocks);
  CHECK_EQ(read_be64_at(bytes, 24), in.f_bfree);
  CHECK_EQ(read_be64_at(bytes, 32), in.f_bavail);
  CHECK_EQ(read_be64_at(bytes, 40), in.f_files);
  CHECK_EQ(read_be64_at(bytes, 48), in.f_ffree);
  CHECK_EQ(read_be64_at(bytes, 56), in.f_favail);
  CHECK_EQ(read_be64_at(bytes, 64), static_cast<uint64_t>(in.f_namemax));
}

TEST_CASE(serialize_statx_wire_byte_layout_is_exact)
{
  // Wire layout (kStatxWireSize=126 bytes). Notable:
  // mode is the ONLY u16 in the struct; everything before it is 32/64-bit-
  // aligned but mode breaks alignment for everything that follows. Pin
  // the offsets so a future "round mode up to u32 for alignment" change
  // is caught (it would need a kProtocolVersion bump too).
  //   offset 0:   u32 mask
  //   offset 4:   u32 blksize
  //   offset 8:   u64 attributes
  //   offset 16:  u32 nlink
  //   offset 20:  u32 uid
  //   offset 24:  u32 gid
  //   offset 28:  u16 mode  ← only u16; everything below is unaligned
  //   offset 30:  u64 ino
  //   offset 38:  u64 size
  //   offset 46:  u64 blocks
  //   offset 54:  u64 attributes_mask
  //   offset 62:  StatxTimestamp atime  (i64 tv_sec @62, u32 tv_nsec @70)
  //   offset 74:  StatxTimestamp btime
  //   offset 86:  StatxTimestamp ctime
  //   offset 98:  StatxTimestamp mtime
  //   offset 110: u32 rdev_major
  //   offset 114: u32 rdev_minor
  //   offset 118: u32 dev_major
  //   offset 122: u32 dev_minor
  StatxData in{};
  in.mask            = 0xAAAAAAAAu;
  in.blksize         = 0xBBBBBBBBu;
  in.attributes      = 0xCCCCCCCCCCCCCCCCull;
  in.nlink           = 0xDDDDDDDDu;
  in.uid             = 0xEEEEEEEEu;
  in.gid             = 0xFFFFFFFFu;
  in.mode            = 0x1234;
  in.ino             = 0x1111111111111111ull;
  in.size            = 0x2222222222222222ull;
  in.blocks          = 0x3333333333333333ull;
  in.attributes_mask = 0x4444444444444444ull;
  in.atime.tv_sec  = 0x5555555555555555ll; in.atime.tv_nsec = 0x55555555u;
  in.btime.tv_sec  = 0x6666666666666666ll; in.btime.tv_nsec = 0x66666666u;
  in.ctime.tv_sec  = 0x7777777777777777ll; in.ctime.tv_nsec = 0x77777777u;
  in.mtime.tv_sec  = 0x4444444444444411ll; in.mtime.tv_nsec = 0x88888888u;
  in.rdev_major = 0x9000000Au;
  in.rdev_minor = 0x9000000Bu;
  in.dev_major  = 0x9000000Cu;
  in.dev_minor  = 0x9000000Du;

  BufferWriter w;
  serialize_statx(&w, in);
  std::vector<uint8_t> bytes = w.take();

  CHECK_EQ(bytes.size(), static_cast<size_t>(kStatxWireSize));
  CHECK_EQ(read_be32_at(bytes,   0), in.mask);
  CHECK_EQ(read_be32_at(bytes,   4), in.blksize);
  CHECK_EQ(read_be64_at(bytes,   8), in.attributes);
  CHECK_EQ(read_be32_at(bytes,  16), in.nlink);
  CHECK_EQ(read_be32_at(bytes,  20), in.uid);
  CHECK_EQ(read_be32_at(bytes,  24), in.gid);
  CHECK_EQ(read_be16_at(bytes,  28), in.mode);
  CHECK_EQ(read_be64_at(bytes,  30), in.ino);
  CHECK_EQ(read_be64_at(bytes,  38), in.size);
  CHECK_EQ(read_be64_at(bytes,  46), in.blocks);
  CHECK_EQ(read_be64_at(bytes,  54), in.attributes_mask);
  CHECK_EQ(read_be64_at(bytes,  62), static_cast<uint64_t>(in.atime.tv_sec));
  CHECK_EQ(read_be32_at(bytes,  70), in.atime.tv_nsec);
  CHECK_EQ(read_be64_at(bytes,  74), static_cast<uint64_t>(in.btime.tv_sec));
  CHECK_EQ(read_be32_at(bytes,  82), in.btime.tv_nsec);
  CHECK_EQ(read_be64_at(bytes,  86), static_cast<uint64_t>(in.ctime.tv_sec));
  CHECK_EQ(read_be32_at(bytes,  94), in.ctime.tv_nsec);
  CHECK_EQ(read_be64_at(bytes,  98), static_cast<uint64_t>(in.mtime.tv_sec));
  CHECK_EQ(read_be32_at(bytes, 106), in.mtime.tv_nsec);
  CHECK_EQ(read_be32_at(bytes, 110), in.rdev_major);
  CHECK_EQ(read_be32_at(bytes, 114), in.rdev_minor);
  CHECK_EQ(read_be32_at(bytes, 118), in.dev_major);
  CHECK_EQ(read_be32_at(bytes, 122), in.dev_minor);
}

// ---------- sanitize_open_flags ----------

TEST_CASE(sanitize_open_flags_accepts_standard_modes)
{
  CHECK_EQ(sanitize_open_flags(O_RDONLY), O_RDONLY);
  CHECK_EQ(sanitize_open_flags(O_WRONLY), O_WRONLY);
  CHECK_EQ(sanitize_open_flags(O_RDWR), O_RDWR);
}

TEST_CASE(sanitize_open_flags_accepts_standard_behaviour_bits)
{
  CHECK_EQ(sanitize_open_flags(O_RDONLY | O_CREAT | O_TRUNC | O_APPEND), O_RDONLY | O_CREAT | O_TRUNC | O_APPEND);
  CHECK_EQ(sanitize_open_flags(O_WRONLY | O_CREAT | O_EXCL), O_WRONLY | O_CREAT | O_EXCL);
  CHECK_EQ(sanitize_open_flags(O_RDWR | O_NONBLOCK | O_SYNC | O_DSYNC | O_DIRECT | O_NOCTTY | O_LARGEFILE),
           O_RDWR | O_NONBLOCK | O_SYNC | O_DSYNC | O_DIRECT | O_NOCTTY | O_LARGEFILE);
  CHECK_EQ(sanitize_open_flags(O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW),
           O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
}

TEST_CASE(sanitize_existing_open_flags_rejects_creation_flags)
{
  CHECK_EQ(sanitize_existing_open_flags(O_RDONLY | O_DIRECTORY | O_NOFOLLOW),
           O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
  CHECK_THROWS(sanitize_existing_open_flags(O_RDONLY | O_CREAT), std::runtime_error);
  CHECK_THROWS(sanitize_existing_open_flags(O_WRONLY | O_EXCL), std::runtime_error);
}

TEST_CASE(sanitize_open_flags_rejects_bad_access_mode)
{
  // On Linux O_RDONLY is 0, so O_RDONLY|O_WRONLY collapses to O_WRONLY.
  // Use O_ACCMODE (3) which is not a valid access mode by itself.
  CHECK_THROWS(sanitize_open_flags(O_ACCMODE), std::runtime_error);
}

TEST_CASE(sanitize_open_flags_rejects_path_and_tmpfile)
{
  // O_PATH must be rejected — it allows opening directories without read
  // permission and changes the semantics of subsequent operations.
  CHECK_THROWS(sanitize_open_flags(O_RDONLY | O_PATH), std::runtime_error);

  // O_TMPFILE (Linux-specific, usually 0o20000000) must also be rejected.
  // We pass a value with the high bit set to simulate an unknown flag.
  CHECK_THROWS(sanitize_open_flags(O_RDONLY | (1 << 28)), std::runtime_error);
}

// CT-002 / PR-005: the shipped --fuse-max-pages default must clamp to the
// runtime page size instead of failing validation on large-page kernels.
TEST_CASE(test_default_fuse_max_pages_clamps_to_page_size)
{
  // 4 KiB pages: the shipped 512-page default already fits (2 MiB <= 8 MiB).
  CHECK_EQ(vbaurfs::default_fuse_max_pages(512,4096),512u);
  // 64 KiB pages: 512 pages would be 32 MiB > 8 MiB -> clamp to 128.
  CHECK_EQ(vbaurfs::default_fuse_max_pages(512,65536),128u);
  // Boundary: exactly the invariant holds.
  CHECK_EQ(vbaurfs::default_fuse_max_pages(128,65536),128u);
  // 2 MiB pages: max_allowed is 4.
  CHECK_EQ(vbaurfs::default_fuse_max_pages(512,2097152),4u);
  // Degenerate page size: unchanged.
  CHECK_EQ(vbaurfs::default_fuse_max_pages(512,0),512u);
  CHECK_EQ(vbaurfs::default_fuse_max_pages(512,-1),512u);
}

// CT-007 / PR-027 (aliases PR-160): read_auth_token_file is auth-critical and
// had zero coverage. Each test drives the real function against real files in
// a per-test temp dir.
namespace
{
std::string
make_temp_dir(const char *prefix)
{
  std::string tmpl = std::string("/tmp/") + prefix + ".XXXXXX";
  std::vector<char> buf(tmpl.begin(),tmpl.end());
  buf.push_back('\0');
  const char *dir = ::mkdtemp(buf.data());
  if(dir == nullptr)
    throw std::system_error(errno,std::generic_category(),"mkdtemp");
  return std::string(dir);
}

std::string
write_file(const std::string &dir,const std::string &name,
           const std::string &contents,mode_t mode)
{
  const std::string path = dir + "/" + name;
  const int fd = ::open(path.c_str(),O_WRONLY | O_CREAT | O_EXCL,0600);
  if(fd < 0)
    throw std::system_error(errno,std::generic_category(),"open test file");
  if(!contents.empty() &&
     ::write(fd,contents.data(),contents.size()) !=
       static_cast<ssize_t>(contents.size()))
    throw std::system_error(errno,std::generic_category(),"write test file");
  if(::fchmod(fd,mode) != 0)
    throw std::system_error(errno,std::generic_category(),"chmod test file");
  return path;
}
}

TEST_CASE(test_read_auth_token_file_accepts_600_and_trims)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  const std::string path = write_file(dir,"token","secret-token\n\r \t",0600);
  CHECK_EQ(vbaurfs::read_auth_token_file(path),std::string("secret-token"));
  ::unlink(path.c_str());
  ::rmdir(dir.c_str());
}

TEST_CASE(test_read_auth_token_file_rejects_group_other_readable)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  const std::string path = write_file(dir,"token","secret",0644);
  CHECK_THROWS(vbaurfs::read_auth_token_file(path),std::invalid_argument);
  ::unlink(path.c_str());
  ::rmdir(dir.c_str());
}

TEST_CASE(test_read_auth_token_file_rejects_symlink)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  const std::string real = write_file(dir,"real","secret",0600);
  const std::string link = dir + "/link";
  CHECK(::symlink(real.c_str(),link.c_str()) == 0);
  CHECK_THROWS(vbaurfs::read_auth_token_file(link),std::system_error);
  ::unlink(real.c_str()); ::unlink(link.c_str());
  ::rmdir(dir.c_str());
}

TEST_CASE(test_read_auth_token_file_rejects_directory)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  CHECK_THROWS(vbaurfs::read_auth_token_file(dir),std::invalid_argument);
  ::rmdir(dir.c_str());
}

TEST_CASE(test_read_auth_token_file_rejects_empty_after_trim)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  const std::string path = write_file(dir,"token","\n\r \t",0600);
  CHECK_THROWS(vbaurfs::read_auth_token_file(path),std::invalid_argument);
  ::unlink(path.c_str());
  ::rmdir(dir.c_str());
}

TEST_CASE(test_read_auth_token_file_rejects_oversize)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  // 64 KiB + 1 byte of 'a' (no trailing whitespace, so the size check fires
  // before the empty-after-trim check).
  const std::string big(64U * 1024U + 1,'a');
  const std::string path = write_file(dir,"token",big,0600);
  CHECK_THROWS(vbaurfs::read_auth_token_file(path),std::invalid_argument);
  ::unlink(path.c_str());
  ::rmdir(dir.c_str());
}

TEST_CASE(test_read_auth_token_file_rejects_missing_file)
{
  const std::string dir = make_temp_dir("vbaurfs-test-token");
  CHECK_THROWS(vbaurfs::read_auth_token_file(dir + "/absent"),std::system_error);
  ::rmdir(dir.c_str());
}
