// Test-harness public header. Included by every test_*.cpp file plus the
// harness entry point in test_main.cpp. The macros are designed to stay
// inside a single TU per test file: each TEST_CASE expands to a static int
// registered via register_test(); the test body is a plain function whose
// address is registered, so registration is allocation-free at static-init
// time.

#pragma once

#include <exception>
#include <sstream>
#include <string>

namespace vbaurfs_tests
{
struct Failure
{
  bool        triggered = false;
  const char *kind      = "";
  std::string detail;
  const char *file = "";
  int         line = 0;

  void
  set(const char *kind_, const std::string &detail_,
      const char *file_, const int line_)
  {
    if(triggered)
      return;
    triggered = true;
    kind      = kind_;
    detail    = detail_;
    file      = file_;
    line      = line_;
  }
};

using TestBody = void (*)(Failure *);

int register_test(const char *name, TestBody body);

// 8-bit operands would otherwise stream as glyphs; byte checks are far
// more useful as numbers (all byte CHECK operands are unsigned char).
// Non-char types pass through unchanged.
template <typename T>
const T &stream_value(const T &value) { return value; }
inline unsigned int stream_value(unsigned char value) { return value; }
}

// TEST_CASE(name) { ... } registers a test body keyed by `name` and binds the
// hidden Failure* parameter to a name `_failure` that the CHECK_* macros use.
#define TEST_CASE(name)                                                 \
  static void name##_body(::vbaurfs_tests::Failure *_failure);          \
  static int  name##_registered =                                       \
    ::vbaurfs_tests::register_test(#name, &name##_body);                \
  static void name##_body([[maybe_unused]] ::vbaurfs_tests::Failure *_failure)

// Each macro returns from the test body on first failure. Subsequent CHECKs
// after a failure are skipped — the harness shows the first violation only,
// which keeps the FAIL output one line per failed test.
#define CHECK(expr)                                                     \
  do {                                                                  \
    if(!(expr)) {                                                       \
      _failure->set("CHECK failed", #expr, __FILE__, __LINE__);         \
      return;                                                           \
    }                                                                   \
  } while(0)

#define CHECK_EQ(a, b)                                                  \
  do {                                                                  \
    auto _a = (a);                                                      \
    auto _b = (b);                                                      \
    if(!(_a == _b)) {                                                   \
      std::ostringstream _oss;                                          \
      _oss << #a << " == " << #b                                        \
           << "  (lhs=" << ::vbaurfs_tests::stream_value(_a)            \
           << ", rhs=" << ::vbaurfs_tests::stream_value(_b) << ")";     \
      _failure->set("CHECK_EQ failed", _oss.str(), __FILE__, __LINE__); \
      return;                                                           \
    }                                                                   \
  } while(0)

#define CHECK_THROWS(expr, ExceptionType)                               \
  do {                                                                  \
    bool _threw_expected = false;                                       \
    bool _threw_other    = false;                                       \
    std::string _what;                                                  \
    try { (void)(expr); }                                               \
    catch(const ExceptionType &e) { _threw_expected = true; (void)e; }  \
    catch(const std::exception &e) { _threw_other = true; _what = e.what(); } \
    catch(...) { _threw_other = true; _what = "non-std exception"; }    \
    if(!_threw_expected) {                                              \
      std::string _detail = std::string(#expr) +                        \
        " did not throw " #ExceptionType;                               \
      if(_threw_other) _detail += "  (got: " + _what + ")";             \
      else             _detail += "  (no throw)";                       \
      _failure->set("CHECK_THROWS failed", _detail, __FILE__, __LINE__); \
      return;                                                           \
    }                                                                   \
  } while(0)
