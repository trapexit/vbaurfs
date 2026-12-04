// Unit tests for src/raw_buffer.hpp. RawByteBuffer is the zero-init payload
// container used in the receive cascade (#201) — its move/copy semantics
// determine whether an inflight RPC sees an empty buffer or a leftover ptr,
// and its growth strategy determines how many reallocations a per-RPC payload
// fetches. Both areas are covered here.

#include "test_main.hpp"

#include "raw_buffer.hpp"

#include <cstdint>

using vbaurfs::RawByteBuffer;

TEST_CASE(raw_buffer_default_ctor_is_empty)
{
  RawByteBuffer buf;
  CHECK_EQ(buf.size(),     static_cast<size_t>(0));
  CHECK_EQ(buf.capacity(), static_cast<size_t>(0));
  CHECK(buf.data() == nullptr);
  CHECK(buf.empty());
}

TEST_CASE(raw_buffer_sized_ctor_sets_size_and_capacity)
{
  RawByteBuffer buf(64);
  CHECK_EQ(buf.size(), static_cast<size_t>(64));
  CHECK(buf.capacity() >= 64);
  CHECK(buf.data() != nullptr);
  CHECK(!buf.empty());
}

TEST_CASE(raw_buffer_reserve_grows_capacity_only)
{
  RawByteBuffer buf;
  buf.reserve(128);
  CHECK_EQ(buf.size(),     static_cast<size_t>(0));
  CHECK_EQ(buf.capacity(), static_cast<size_t>(128));

  // reserve to a smaller value must not shrink, must not change size
  buf.reserve(64);
  CHECK_EQ(buf.size(),     static_cast<size_t>(0));
  CHECK_EQ(buf.capacity(), static_cast<size_t>(128));
}

TEST_CASE(raw_buffer_resize_uninitialized_sets_size)
{
  RawByteBuffer buf;
  buf.resize_uninitialized(32);
  CHECK_EQ(buf.size(), static_cast<size_t>(32));
  CHECK(buf.capacity() >= 32);

  // Re-resize down: size should follow but capacity should not shrink.
  const size_t cap_before = buf.capacity();
  buf.resize_uninitialized(16);
  CHECK_EQ(buf.size(),     static_cast<size_t>(16));
  CHECK_EQ(buf.capacity(), cap_before);
}

TEST_CASE(raw_buffer_clear_zeros_size_keeps_capacity)
{
  RawByteBuffer buf(48);
  CHECK_EQ(buf.size(), static_cast<size_t>(48));
  const size_t cap_before = buf.capacity();

  buf.clear();
  CHECK_EQ(buf.size(),     static_cast<size_t>(0));
  CHECK_EQ(buf.capacity(), cap_before);
  CHECK(buf.empty());
}

TEST_CASE(raw_buffer_move_ctor_steals_storage)
{
  RawByteBuffer src(96);
  // write a sentinel byte so we can verify the destination owns the storage
  src.data()[0] = 0xAB;
  uint8_t *src_ptr = src.data();

  RawByteBuffer dst(std::move(src));

  CHECK_EQ(dst.size(), static_cast<size_t>(96));
  CHECK_EQ(dst.data()[0], static_cast<uint8_t>(0xAB));
  CHECK(dst.data() == src_ptr);

  CHECK_EQ(src.size(),     static_cast<size_t>(0));
  CHECK_EQ(src.capacity(), static_cast<size_t>(0));
  CHECK(src.data() == nullptr);
}

TEST_CASE(raw_buffer_move_assign_steals_storage_and_frees_old)
{
  RawByteBuffer src(80);
  src.data()[0] = 0xCD;
  uint8_t *src_ptr = src.data();

  RawByteBuffer dst(8);
  dst = std::move(src);

  CHECK_EQ(dst.size(), static_cast<size_t>(80));
  CHECK_EQ(dst.data()[0], static_cast<uint8_t>(0xCD));
  CHECK(dst.data() == src_ptr);

  CHECK_EQ(src.size(),     static_cast<size_t>(0));
  CHECK_EQ(src.capacity(), static_cast<size_t>(0));
  CHECK(src.data() == nullptr);
}

TEST_CASE(raw_buffer_self_move_assign_is_safe)
{
  RawByteBuffer buf(40);
  buf.data()[0] = 0xEF;
  uint8_t *ptr_before = buf.data();

  // Self-move via auto reference; the operator's `if(this != &other)` guard
  // must keep the storage alive. A naive impl would delete[] data_ then read
  // it back, freeing-and-reading the same memory.
  RawByteBuffer &alias = buf;
  buf = std::move(alias);

  CHECK_EQ(buf.size(), static_cast<size_t>(40));
  CHECK(buf.data() == ptr_before);
  CHECK_EQ(buf.data()[0], static_cast<uint8_t>(0xEF));
}

TEST_CASE(raw_buffer_reserve_preserves_existing_bytes)
{
  RawByteBuffer buf(4);
  buf.data()[0] = 0x01;
  buf.data()[1] = 0x02;
  buf.data()[2] = 0x03;
  buf.data()[3] = 0x04;

  // Force a reallocation past the current capacity.
  buf.reserve(1024);
  CHECK_EQ(buf.size(), static_cast<size_t>(4));
  CHECK(buf.capacity() >= 1024);
  CHECK_EQ(buf.data()[0], static_cast<uint8_t>(0x01));
  CHECK_EQ(buf.data()[1], static_cast<uint8_t>(0x02));
  CHECK_EQ(buf.data()[2], static_cast<uint8_t>(0x03));
  CHECK_EQ(buf.data()[3], static_cast<uint8_t>(0x04));
}

TEST_CASE(raw_buffer_swap_exchanges_storage)
{
  // Public swap() member underlies the move ctor and assignment; covering
  // it directly proves the three-way std::swap of (data_, size_, capacity_)
  // is correct independently of the move-constructor wrapper. We assert
  // capacity exchange explicitly: a regression that drops the
  // std::swap(capacity_,...) line passes the data/size CHECKs silently and
  // produces a capacity_=N + data_=nullptr corner that a downstream
  // reserve(M<=N) skips (capacity check returns early), turning the next
  // resize_uninitialized into a write through a null pointer.
  RawByteBuffer a(4);
  a.data()[0] = 0xA1;
  a.data()[1] = 0xA2;
  a.data()[2] = 0xA3;
  a.data()[3] = 0xA4;
  uint8_t *a_storage_before = a.data();
  const size_t a_cap_before = a.capacity();

  RawByteBuffer b(2);
  b.data()[0] = 0xB1;
  b.data()[1] = 0xB2;
  uint8_t *b_storage_before = b.data();
  const size_t b_cap_before = b.capacity();

  // Sanity: the two heap allocations must land at distinct addresses.
  // Without this, a future migration to a same-size pool allocator could
  // silently mask a no-op swap() — both `a.data() == b_storage_before`
  // and `b.data() == a_storage_before` would pass for a buggy swap that
  // didn't actually exchange anything.
  CHECK(a_storage_before != b_storage_before);

  a.swap(b);

  CHECK(a.data() == b_storage_before);
  CHECK_EQ(a.size(),     static_cast<size_t>(2));
  CHECK_EQ(a.capacity(), b_cap_before);
  CHECK_EQ(a.data()[0], static_cast<uint8_t>(0xB1));
  CHECK_EQ(a.data()[1], static_cast<uint8_t>(0xB2));

  CHECK(b.data() == a_storage_before);
  CHECK_EQ(b.size(),     static_cast<size_t>(4));
  CHECK_EQ(b.capacity(), a_cap_before);
  CHECK_EQ(b.data()[0], static_cast<uint8_t>(0xA1));
  CHECK_EQ(b.data()[3], static_cast<uint8_t>(0xA4));
}

TEST_CASE(raw_buffer_swap_empty_with_populated)
{
  // Production write-buffer staging at client.cpp does:
  //   RawByteBuffer staged;
  //   staged.swap(handle->write_buffer);
  // i.e. a default-constructed (data_=nullptr, size_=0, capacity_=0)
  // operand swapped with a populated one. A swap regression that
  // mishandles a null-data side (e.g. an unguarded memcpy of the
  // RawByteBuffer state) silently corrupts every staged write.
  RawByteBuffer empty;
  RawByteBuffer populated(8);
  populated.data()[0] = 0x11;
  populated.data()[7] = 0x88;
  uint8_t *populated_storage = populated.data();
  const size_t populated_cap = populated.capacity();

  empty.swap(populated);

  // empty has now stolen populated's storage.
  CHECK(empty.data() == populated_storage);
  CHECK_EQ(empty.size(),     static_cast<size_t>(8));
  CHECK_EQ(empty.capacity(), populated_cap);
  CHECK_EQ(empty.data()[0], static_cast<uint8_t>(0x11));
  CHECK_EQ(empty.data()[7], static_cast<uint8_t>(0x88));

  // populated is now in default-constructed state.
  CHECK(populated.data() == nullptr);
  CHECK_EQ(populated.size(),     static_cast<size_t>(0));
  CHECK_EQ(populated.capacity(), static_cast<size_t>(0));
}

TEST_CASE(raw_buffer_swap_capacity_neq_size)
{
  // Production buffers are routinely reserved larger than their current
  // size (a 64KiB write buffer currently sized 4KiB, etc.). A swap
  // regression that conditionally skips the capacity_ exchange is masked
  // unless we feed it operands where capacity != size on both sides.
  RawByteBuffer a;
  a.reserve(64);
  a.resize_uninitialized(8);
  for(size_t i = 0; i < 8; ++i) a.data()[i] = static_cast<uint8_t>(0x10 + i);
  const size_t a_cap = a.capacity();
  uint8_t *a_ptr = a.data();
  CHECK(a_cap >= 64);
  CHECK(a_cap > a.size());

  RawByteBuffer b;
  b.reserve(32);
  b.resize_uninitialized(4);
  for(size_t i = 0; i < 4; ++i) b.data()[i] = static_cast<uint8_t>(0x80 + i);
  const size_t b_cap = b.capacity();
  uint8_t *b_ptr = b.data();
  CHECK(b_cap >= 32);
  CHECK(b_cap > b.size());

  a.swap(b);

  CHECK(a.data() == b_ptr);
  CHECK_EQ(a.size(),     static_cast<size_t>(4));
  CHECK_EQ(a.capacity(), b_cap);
  CHECK_EQ(a.data()[0], static_cast<uint8_t>(0x80));

  CHECK(b.data() == a_ptr);
  CHECK_EQ(b.size(),     static_cast<size_t>(8));
  CHECK_EQ(b.capacity(), a_cap);
  CHECK_EQ(b.data()[0], static_cast<uint8_t>(0x10));
  CHECK_EQ(b.data()[7], static_cast<uint8_t>(0x17));
}

TEST_CASE(raw_buffer_self_swap_is_safe)
{
  // RawByteBuffer::swap currently delegates to std::swap, which is
  // self-idempotent. A future hand-rolled swap (e.g. a 3-way memcpy
  // optimization) without an `if(this != &other)` guard would self-zero.
  // Keep this as the canary.
  RawByteBuffer buf(16);
  for(size_t i = 0; i < 16; ++i) buf.data()[i] = static_cast<uint8_t>(0x40 + i);
  uint8_t *ptr_before = buf.data();
  const size_t cap_before = buf.capacity();

  RawByteBuffer &alias = buf;
  buf.swap(alias);

  CHECK_EQ(buf.size(),     static_cast<size_t>(16));
  CHECK_EQ(buf.capacity(), cap_before);
  CHECK(buf.data() == ptr_before);
  CHECK_EQ(buf.data()[0],  static_cast<uint8_t>(0x40));
  CHECK_EQ(buf.data()[15], static_cast<uint8_t>(0x4F));
}

TEST_CASE(raw_buffer_resize_grow_past_capacity_reallocs)
{
  // resize_uninitialized that exceeds capacity must call into reserve()
  // (which grows the storage). Verify the new capacity covers the size,
  // existing bytes survive the realloc, and the data pointer changed
  // (proving a realloc actually happened — not an in-place no-op that
  // happened to leave the four sentinel bytes untouched).
  RawByteBuffer buf(4);
  buf.data()[0] = 0x55;
  buf.data()[1] = 0x66;
  buf.data()[2] = 0x77;
  buf.data()[3] = 0x88;
  uint8_t *ptr_before = buf.data();
  const size_t cap_before = buf.capacity();

  buf.resize_uninitialized(4096);
  CHECK_EQ(buf.size(), static_cast<size_t>(4096));
  CHECK(buf.capacity() >= 4096);
  // Capacity strictly grew; without this a regression that satisfies
  // size() but never grows capacity (e.g. size_=4096 stored against a
  // 4-byte allocation) passes the >= check by accident.
  CHECK(buf.capacity() > cap_before);
  // The realloc moved the storage. raw_buffer.hpp::reserve always does
  // `new uint8_t[capacity]` then `delete[] data_`, so the new pointer
  // must differ. (Even with a same-address allocator this would fail,
  // but the production path is plain new/delete.)
  CHECK(buf.data() != ptr_before);

  // The first four bytes survive the realloc (memcpy preserves them).
  CHECK_EQ(buf.data()[0], static_cast<uint8_t>(0x55));
  CHECK_EQ(buf.data()[1], static_cast<uint8_t>(0x66));
  CHECK_EQ(buf.data()[2], static_cast<uint8_t>(0x77));
  CHECK_EQ(buf.data()[3], static_cast<uint8_t>(0x88));
}

TEST_CASE(raw_buffer_resize_uninitialized_does_not_zero_tail)
{
  // The whole point of RawByteBuffer (the #201 receive cascade) is that
  // resize_uninitialized SKIPS zero-fill — the receive path overwrites
  // every byte from the wire. A regression to `new uint8_t[capacity]()`
  // (value-init) or to a tail-memset inside resize_uninitialized would
  // silently regress the cascade's perf win.
  //
  // Probe: reserve a large block, scribble a non-zero pattern across
  // every byte, drop size to 0 (clear preserves capacity), then
  // resize_uninitialized back up. The bytes we read from the resized
  // region must match the scribbled pattern, not zero. If even a
  // single byte is zero where we wrote 0xA5, the cascade has been
  // silently broken.
  RawByteBuffer buf;
  buf.resize_uninitialized(512);
  for(size_t i = 0; i < 512; ++i)
    buf.data()[i] = 0xA5;
  buf.clear();
  CHECK_EQ(buf.size(), static_cast<size_t>(0));

  buf.resize_uninitialized(512);
  CHECK_EQ(buf.size(), static_cast<size_t>(512));

  size_t zero_bytes = 0;
  for(size_t i = 0; i < 512; ++i)
    if(buf.data()[i] == 0x00)
      ++zero_bytes;
  // We wrote 0xA5 across all 512 bytes; if anything zeroed the tail
  // (clear, resize_uninitialized, or value-init in reserve) we'd see
  // zero_bytes > 0.
  CHECK_EQ(zero_bytes, static_cast<size_t>(0));

  // And the pattern is intact.
  CHECK_EQ(buf.data()[0],   static_cast<uint8_t>(0xA5));
  CHECK_EQ(buf.data()[256], static_cast<uint8_t>(0xA5));
  CHECK_EQ(buf.data()[511], static_cast<uint8_t>(0xA5));
}

TEST_CASE(raw_buffer_resize_grow_from_empty_size_keeps_no_garbage)
{
  // The post-clear() shape — size_ == 0 with non-zero capacity_ —
  // is the client read-buffer recycle pattern before a downstream
  // resize_uninitialized in a read-fill helper. When such a buffer's
  // resize_uninitialized exceeds capacity, RawByteBuffer::reserve()'s
  // `if(size_ > 0) memcpy(...)` guard must skip the memcpy — there's no source data
  // to copy. A regression that drops the guard and unconditionally
  // memcpys is benign at size 0 but can underflow if the size argument
  // is ever decremented before the call. Exercise the empty-source
  // branch directly.
  RawByteBuffer buf;
  buf.reserve(64);
  CHECK_EQ(buf.size(), static_cast<size_t>(0));
  CHECK(buf.capacity() >= 64);

  // Now resize past the reserved capacity. With size_==0 the realloc
  // path must run but the memcpy must be skipped.
  buf.resize_uninitialized(8192);
  CHECK_EQ(buf.size(), static_cast<size_t>(8192));
  CHECK(buf.capacity() >= 8192);
  // Any byte is OK — the contract is "no zero-fill, no copy from
  // nullptr". Touch a few bytes to make sure the storage is writable.
  buf.data()[0]    = 0x01;
  buf.data()[8191] = 0xFE;
  CHECK_EQ(buf.data()[0],    static_cast<uint8_t>(0x01));
  CHECK_EQ(buf.data()[8191], static_cast<uint8_t>(0xFE));
}

TEST_CASE(raw_buffer_clear_then_reuse_keeps_pointer)
{
  // The clear()-then-resize_uninitialized-within-capacity pattern is the
  // long-lived RemoteHandle payload-recycle shape in client.cpp
  // (clear_buffers_locked / invalidate_read_buffer_locked then a later
  // resize_uninitialized in the read-fill path). The point is to keep
  // the per-handle storage hot across many RPCs.
  //
  // Note: connection_pool's wait_request does NOT recycle — it
  // std::moves state->payload out and the per-RPC ClientRequestState is
  // destroyed. The recycling lives only on long-lived RemoteHandle
  // instances in client.cpp.
  //
  // This test pins both halves of the contract: the data pointer is
  // stable (no realloc happened) AND capacity is preserved across
  // clear() (the existing raw_buffer_clear_zeros_size_keeps_capacity
  // proves capacity stays after clear() in isolation; here we re-pin
  // it to differentiate this test from that one and to keep both
  // assertions co-located with the resize).
  RawByteBuffer buf(64);
  uint8_t *ptr_before = buf.data();
  const size_t cap_before = buf.capacity();

  buf.clear();
  CHECK_EQ(buf.size(),     static_cast<size_t>(0));
  CHECK_EQ(buf.capacity(), cap_before);

  // Resize back up to within capacity — must not realloc.
  buf.resize_uninitialized(48);
  CHECK_EQ(buf.size(),     static_cast<size_t>(48));
  CHECK_EQ(buf.capacity(), cap_before);
  CHECK(buf.data() == ptr_before);
}
