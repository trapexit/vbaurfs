// malloc-probe-selftest.cpp proves that operator new[] reaches the counter.

#include <cstddef>

int main()
{
  constexpr std::size_t probe_bytes = 1024U * 1024U;
  volatile char *buffer = new char[probe_bytes];
  *buffer = 1;
  delete[] const_cast<char *>(buffer);
  return 0;
}
