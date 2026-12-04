#include <dirent.h>
#include <stdio.h>

static int count_entries(DIR *d)
{
  int n = 0;
  struct dirent *e;
  while((e = readdir(d)) != NULL)
    ++n;
  return n;
}

int main(int argc, char **argv)
{
  if(argc < 2) return 2;
  DIR *d = opendir(argv[1]);
  if(!d) { perror("opendir"); return 2; }
  int c1 = count_entries(d);
  rewinddir(d);
  int c2 = count_entries(d);
  closedir(d);
  printf("PASS1=%d PASS2=%d DUPLICATED=%s\n", c1, c2, (c2 > c1) ? "yes" : "no");
  return (c1 == c2) ? 0 : 1;
}
