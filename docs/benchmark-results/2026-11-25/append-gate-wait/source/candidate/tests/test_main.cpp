// Hand-rolled test harness for vbaurfs. Self-contained: no vendored deps,
// no test framework. Each TEST_CASE registers a lambda at static-init time;
// main() walks the registry and runs them in registration order, printing
// PASS/FAIL per test. The process exit status is the failure count clamped
// to 1, so `make test` propagates failure to CI.
//
// Macros:
//   TEST_CASE(name)        - declare a test body; name must be a unique C++ id
//   CHECK(expr)            - require expr to be truthy
//   CHECK_EQ(a, b)         - require a == b (printed using ostream operator<<)
//   CHECK_THROWS(expr, T)  - require expr to throw T (or a subclass)

#include "test_main.hpp"

#include <cstdio>
#include <vector>

namespace vbaurfs_tests
{
namespace
{
struct Case
{
  const char *name;
  TestBody    body;
};

std::vector<Case> &
registry()
{
  static std::vector<Case> cases;
  return cases;
}
}

int
register_test(const char *name, TestBody body)
{
  registry().push_back({name,body});
  return 0;
}
}

int
main()
{
  using namespace vbaurfs_tests;

  size_t passed = 0;
  size_t failed = 0;
  for(const auto &test : registry())
    {
      Failure failure;
      try
        {
          test.body(&failure);
        }
      catch(const std::exception &e)
        {
          failure.set("uncaught std::exception",e.what(),__FILE__,__LINE__);
        }
      catch(...)
        {
          failure.set("uncaught non-std exception","","unknown",0);
        }

      if(failure.triggered)
        {
          ++failed;
          std::fprintf(stderr,
                       "FAIL %s\n  at %s:%d\n  %s: %s\n",
                       test.name,
                       failure.file,
                       failure.line,
                       failure.kind,
                       failure.detail.c_str());
        }
      else
        {
          ++passed;
          std::printf("PASS %s\n",test.name);
        }
    }

  std::printf("\n%zu passed, %zu failed (%zu total)\n",
              passed,failed,passed + failed);
  return (failed == 0) ? 0 : 1;
}
