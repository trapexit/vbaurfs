// Unit tests for src/common.hpp's opcode_name(). The function is a single
// switch over every Opcode value; missing a `case` silently returns
// "Unknown" for a real opcode, which corrupts every metric name and log
// line that derives from it. This file is the regression net: each named
// opcode gets its expected string, and an out-of-range cast is asserted
// to map to "Unknown". This file also pins four BufferWriter/BufferReader
// edge cases: reserve, string_view cursor advance, empty expect_end, bytes 0..255.
// Adding a new opcode? Append a TEST_CASE here at the same time as the
// case in common.cpp. If you forget, no test fails — but a runtime cast
// from the new value still returns "Unknown", so prefer to keep this
// file in lock-step with the enum.

#include "test_main.hpp"

#include "common.hpp"

#include <cstring>
#include <string>
#include <type_traits>

using vbaurfs::Opcode;
using vbaurfs::opcode_name;

// Helper: opcode_name returns const char *, so wrap in std::string for
// CHECK_EQ to print a useful diff on mismatch.
static std::string
name_of(Opcode op)
{
  return std::string(opcode_name(op));
}

TEST_CASE(opcode_name_known_opcodes)
{
  // Lock down the string for every entry in common.hpp's Opcode enum.
  // Every metric name and log line in the codebase derives from this
  // map; a silent typo in the switch would corrupt reporting without
  // breaking any other test. If you add a new opcode in common.hpp and
  // a new `case` arm in common.cpp, append the assertion here too —
  // the static_assert below pins the enum cardinality so a new entry
  // is a compile-time error in this file until you do.
  //
  // Cardinality tripwire: _Count auto-follows the last real opcode, so its
  // numeric value is (highest opcode + 1) = 49. Pinning it to a LITERAL means
  // adding any new opcode anywhere in the enum bumps _Count and makes this
  // assert fail at compile time, forcing you to append a CHECK_EQ below and
  // bump the literal here in the same commit. Do NOT compare against
  // `_Count - 1`: because _Count is the enumerator immediately after
  // OpenReadFH, that form is a tautology and never fires. And do NOT
  // hand-assign _Count in common.hpp — it must stay an auto-valued trailing
  // sentinel so it always tracks the real opcode count.
  static_assert(static_cast<uint16_t>(Opcode::_Count) == 49,
                "New Opcode added: append a CHECK_EQ below and bump this "
                "literal (49) in the same commit so the test stays in "
                "lock-step with the enum.");

  CHECK_EQ(name_of(Opcode::Hello),           std::string("Hello"));
  CHECK_EQ(name_of(Opcode::GetAttr),         std::string("GetAttr"));
  CHECK_EQ(name_of(Opcode::ReadDir),         std::string("ReadDir"));
  CHECK_EQ(name_of(Opcode::Read),            std::string("Read"));
  CHECK_EQ(name_of(Opcode::ReadLink),        std::string("ReadLink"));
  CHECK_EQ(name_of(Opcode::StatFs),          std::string("StatFs"));
  CHECK_EQ(name_of(Opcode::Mkdir),           std::string("Mkdir"));
  CHECK_EQ(name_of(Opcode::Unlink),          std::string("Unlink"));
  CHECK_EQ(name_of(Opcode::Rmdir),           std::string("Rmdir"));
  CHECK_EQ(name_of(Opcode::Rename),          std::string("Rename"));
  CHECK_EQ(name_of(Opcode::Truncate),        std::string("Truncate"));
  CHECK_EQ(name_of(Opcode::Open),            std::string("Open"));
  CHECK_EQ(name_of(Opcode::Create),          std::string("Create"));
  CHECK_EQ(name_of(Opcode::Write),           std::string("Write"));
  CHECK_EQ(name_of(Opcode::SetXattr),        std::string("SetXattr"));
  CHECK_EQ(name_of(Opcode::GetXattr),        std::string("GetXattr"));
  CHECK_EQ(name_of(Opcode::ListXattr),       std::string("ListXattr"));
  CHECK_EQ(name_of(Opcode::RemoveXattr),     std::string("RemoveXattr"));
  CHECK_EQ(name_of(Opcode::Release),         std::string("Release"));
  CHECK_EQ(name_of(Opcode::FGetAttr),        std::string("FGetAttr"));
  CHECK_EQ(name_of(Opcode::FTruncate),       std::string("FTruncate"));
  CHECK_EQ(name_of(Opcode::ReadFH),          std::string("ReadFH"));
  CHECK_EQ(name_of(Opcode::WriteFH),         std::string("WriteFH"));
  CHECK_EQ(name_of(Opcode::Chmod),           std::string("Chmod"));
  CHECK_EQ(name_of(Opcode::FChmod),          std::string("FChmod"));
  CHECK_EQ(name_of(Opcode::Chown),           std::string("Chown"));
  CHECK_EQ(name_of(Opcode::FChown),          std::string("FChown"));
  CHECK_EQ(name_of(Opcode::Utimens),         std::string("Utimens"));
  CHECK_EQ(name_of(Opcode::FUTimens),        std::string("FUTimens"));
  CHECK_EQ(name_of(Opcode::Symlink),         std::string("Symlink"));
  CHECK_EQ(name_of(Opcode::Link),            std::string("Link"));
  CHECK_EQ(name_of(Opcode::Mknod),           std::string("Mknod"));
  CHECK_EQ(name_of(Opcode::FSync),           std::string("FSync"));
  CHECK_EQ(name_of(Opcode::FSyncDir),        std::string("FSyncDir"));
  CHECK_EQ(name_of(Opcode::FAllocate),       std::string("FAllocate"));
  CHECK_EQ(name_of(Opcode::SyncFs),          std::string("SyncFs"));
  CHECK_EQ(name_of(Opcode::CopyFileRange),   std::string("CopyFileRange"));
  CHECK_EQ(name_of(Opcode::StatX),           std::string("StatX"));
  CHECK_EQ(name_of(Opcode::StatXFH),         std::string("StatXFH"));
  CHECK_EQ(name_of(Opcode::ReadDirFH),       std::string("ReadDirFH"));
  CHECK_EQ(name_of(Opcode::ReadDirPlus),     std::string("ReadDirPlus"));
  CHECK_EQ(name_of(Opcode::ReadDirPlusFH),   std::string("ReadDirPlusFH"));
  CHECK_EQ(name_of(Opcode::Flock),           std::string("Flock"));
  CHECK_EQ(name_of(Opcode::BenchmarkSink),   std::string("BenchmarkSink"));
  CHECK_EQ(name_of(Opcode::BenchmarkSource), std::string("BenchmarkSource"));
  CHECK_EQ(name_of(Opcode::OpenReadFH),      std::string("OpenReadFH"));
}

TEST_CASE(opcode_numeric_values_are_wire_contract)
{
  // The Opcode enum's numeric values ARE the wire contract —
  // _encode_message_header writes `static_cast<uint16_t>(opcode)` into bytes
  // [6..7] of every outbound frame, and the receiver's serve_request switch
  // matches on the same numeric value. The opcode_name_known_opcodes test
  // above verifies the name mapping but is silent about the values: a
  // reshuffle that swapped (Read=4, ReadDir=3) for (Read=3, ReadDir=4) keeps
  // every name correct yet breaks every existing client/server pair on the
  // wire. Pin the values here.
  //
  // If the wire is bumped intentionally (kProtocolVersion goes up), update
  // both this block AND the kProtocolVersion test in test_cascade.cpp in the
  // same commit.
  CHECK_EQ(static_cast<uint16_t>(Opcode::Hello),           static_cast<uint16_t>(1));
  CHECK_EQ(static_cast<uint16_t>(Opcode::GetAttr),         static_cast<uint16_t>(2));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ReadDir),         static_cast<uint16_t>(3));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Read),            static_cast<uint16_t>(4));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ReadLink),        static_cast<uint16_t>(5));
  CHECK_EQ(static_cast<uint16_t>(Opcode::StatFs),          static_cast<uint16_t>(6));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Mkdir),           static_cast<uint16_t>(7));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Unlink),          static_cast<uint16_t>(8));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Rmdir),           static_cast<uint16_t>(9));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Rename),          static_cast<uint16_t>(10));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Truncate),        static_cast<uint16_t>(11));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Open),            static_cast<uint16_t>(12));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Create),          static_cast<uint16_t>(13));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Write),           static_cast<uint16_t>(14));
  CHECK_EQ(static_cast<uint16_t>(Opcode::SetXattr),        static_cast<uint16_t>(15));
  CHECK_EQ(static_cast<uint16_t>(Opcode::GetXattr),        static_cast<uint16_t>(16));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ListXattr),       static_cast<uint16_t>(17));
  CHECK_EQ(static_cast<uint16_t>(Opcode::RemoveXattr),     static_cast<uint16_t>(18));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Release),         static_cast<uint16_t>(19));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FGetAttr),        static_cast<uint16_t>(20));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FTruncate),       static_cast<uint16_t>(21));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ReadFH),          static_cast<uint16_t>(22));
  CHECK_EQ(static_cast<uint16_t>(Opcode::WriteFH),         static_cast<uint16_t>(23));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Chmod),           static_cast<uint16_t>(24));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FChmod),          static_cast<uint16_t>(25));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Chown),           static_cast<uint16_t>(26));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FChown),          static_cast<uint16_t>(27));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Utimens),         static_cast<uint16_t>(28));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FUTimens),        static_cast<uint16_t>(29));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Symlink),         static_cast<uint16_t>(30));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Link),            static_cast<uint16_t>(31));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Mknod),           static_cast<uint16_t>(32));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FSync),           static_cast<uint16_t>(33));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FSyncDir),        static_cast<uint16_t>(34));
  CHECK_EQ(static_cast<uint16_t>(Opcode::FAllocate),       static_cast<uint16_t>(35));
  CHECK_EQ(static_cast<uint16_t>(Opcode::SyncFs),          static_cast<uint16_t>(36));
  CHECK_EQ(static_cast<uint16_t>(Opcode::CopyFileRange),   static_cast<uint16_t>(37));
  CHECK_EQ(static_cast<uint16_t>(Opcode::StatX),           static_cast<uint16_t>(38));
  CHECK_EQ(static_cast<uint16_t>(Opcode::StatXFH),         static_cast<uint16_t>(39));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ReadDirFH),       static_cast<uint16_t>(40));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ReadDirPlus),     static_cast<uint16_t>(41));
  CHECK_EQ(static_cast<uint16_t>(Opcode::ReadDirPlusFH),   static_cast<uint16_t>(42));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Flock),           static_cast<uint16_t>(43));
  CHECK_EQ(static_cast<uint16_t>(Opcode::BenchmarkSink),   static_cast<uint16_t>(44));
  CHECK_EQ(static_cast<uint16_t>(Opcode::BenchmarkSource), static_cast<uint16_t>(45));
  CHECK_EQ(name_of(Opcode::Lock),            std::string("Lock"));
  CHECK_EQ(name_of(Opcode::GetLock),         std::string("GetLock"));
  CHECK_EQ(static_cast<uint16_t>(Opcode::Lock),    static_cast<uint16_t>(46));
  CHECK_EQ(static_cast<uint16_t>(Opcode::GetLock), static_cast<uint16_t>(47));
  CHECK_EQ(static_cast<uint16_t>(Opcode::OpenReadFH), static_cast<uint16_t>(48));
}

TEST_CASE(opcode_underlying_type_is_uint16)
{
  // The wire layout packs the opcode into 2 bytes via store_be16, so the
  // enum's underlying type must
  // remain uint16_t. A future change to `enum class Opcode : uint8_t` or
  // `: uint32_t` would still compile but emit a different number of bytes
  // on the wire — and the static_cast<uint16_t>(opcode) at the encode site
  // would silently truncate or sign-extend.
  static_assert(sizeof(Opcode) == 2,
                "Opcode wire encoding is 2 bytes; underlying type must "
                "stay uint16_t.");
  static_assert(std::is_same<std::underlying_type<Opcode>::type,
                             uint16_t>::value,
                "Opcode underlying type must be uint16_t to match the "
                "store_be16 in _encode_message_header.");
}

TEST_CASE(opcode_name_unknown_returns_sentinel)
{
  // Cast a value that is not a declared Opcode. opcode_name's default
  // path must return the literal "Unknown". This is the safety net
  // when wire data carries a future or corrupt opcode.
  Opcode bogus = static_cast<Opcode>(0xFFFE);
  CHECK_EQ(name_of(bogus), std::string("Unknown"));
}

TEST_CASE(opcode_name_zero_is_unknown)
{
  // The opcode metric-name builder creates the "unknown" metric
  // name by passing `static_cast<Opcode>(0)` to opcode_name(). The enum
  // currently starts at Hello=1, so 0 falls into the default arm and
  // returns "Unknown" — exactly what the metric pipeline wants. A
  // future enum renumbering that put a real opcode at 0 would
  // silently route every "unknown" metric bucket to that opcode's
  // name. Pin the contract.
  Opcode at_zero = static_cast<Opcode>(0);
  CHECK_EQ(name_of(at_zero), std::string("Unknown"));
}

TEST_CASE(opcode_name_returns_stable_pointer)
{
  // The returned pointer is a string literal, so two calls for the same
  // opcode must return the same address. Code in the metric pipeline
  // depends on this for pointer-equality fast paths.
  // Cover every opcode — a regression that returns a per-call temporary
  // for any single arm (e.g. building the string from std::string::c_str
  // on a function-local) breaks the fast-path silently for that opcode
  // alone. The enum has 47 entries; iterate via underlying value so
  // adding a new opcode (caught by the static_assert above) extends
  // automatically once the upper bound is bumped.
  for(uint16_t v = 1;
      v < static_cast<uint16_t>(Opcode::_Count);
      ++v)
    {
      Opcode op = static_cast<Opcode>(v);
      const char *a = opcode_name(op);
      const char *b = opcode_name(op);
      CHECK(a == b);
      // Also pin: the literal must not be the "Unknown" sentinel —
      // every value 1..(_Count - 1) has a real case arm, so a regression that
      // dropped an arm would route here and fail this CHECK.
      CHECK(std::string(a) != std::string("Unknown"));
    }
}

// ---------- BufferWriter::reserve does not change size ----------

TEST_CASE(buffer_writer_reserve_does_not_change_size)
{
  vbaurfs::BufferWriter w;
  CHECK_EQ(w.size(), static_cast<size_t>(0));

  w.reserve(1024);
  // reserve is a hint; size must still be 0.
  CHECK_EQ(w.size(), static_cast<size_t>(0));

  // After a write the size advances normally — reserve didn't poison
  // the underlying vector.
  w.u32(0xDEADBEEFu);
  CHECK_EQ(w.size(), static_cast<size_t>(4));
}

// ---------- BufferReader cursor advances after string_view ----------

TEST_CASE(buffer_reader_string_view_advances_cursor)
{
  // Regression: a partial read of string_view followed by a u32 must
  // see the byte immediately after the string payload, not the
  // length-prefix bytes again.
  vbaurfs::BufferWriter w;
  w.string("ab", 2);
  w.u32(0xCAFEBABEu);

  std::vector<uint8_t> bytes = w.take();
  vbaurfs::BufferReader r(bytes);

  std::string_view sv = r.string_view();
  CHECK_EQ(sv.size(), static_cast<size_t>(2));
  CHECK(sv == std::string_view("ab"));
  CHECK_EQ(r.u32(), 0xCAFEBABEu);
  r.expect_end();
}

// ---------- BufferReader::expect_end on empty buffer succeeds ----------

TEST_CASE(buffer_reader_expect_end_on_empty_buffer)
{
  std::vector<uint8_t> bytes;
  vbaurfs::BufferReader r(bytes);
  // Empty buffer with no reads should be at the end.
  r.expect_end();
}

// ---------- Round-trip of all u8 byte values via bytes()/bytes_view ----------

TEST_CASE(buffer_writer_bytes_full_byte_range_round_trip)
{
  // Cover every byte value 0..255 to make sure no signed/unsigned mishap
  // bites a future change to BufferReader::bytes_view.
  uint8_t payload[256];
  for(size_t i = 0; i < 256; ++i) payload[i] = static_cast<uint8_t>(i);

  vbaurfs::BufferWriter w;
  w.bytes(payload, sizeof(payload));

  std::vector<uint8_t> bytes = w.take();
  vbaurfs::BufferReader r(bytes);

  const uint8_t *view = r.bytes_view(sizeof(payload));
  CHECK(view != nullptr);
  CHECK_EQ(std::memcmp(view, payload, sizeof(payload)), 0);
  r.expect_end();
}
