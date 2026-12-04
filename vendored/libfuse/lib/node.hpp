#pragma once

#include "lock.h"

#include <cstdint>
#include <sys/types.h>

struct node_t
{
  node_t *name_next;
  node_t *id_next;

  uint64_t nodeid;
  char *name;
  node_t *parent;

  uint64_t nlookup;
  uint32_t refctr;
  uint32_t open_count : 31;
  uint32_t remembered : 1;
  /* Set when an alias binding was ever added to this node and never
     cleared: opens of the node keep requesting by-fh identity
     verification even after the last alias is gone. */
  uint32_t was_shared : 1;

  int32_t treelock;
  lock_t *locks;

  dev_t stat_dev = 0;
  ino_t stat_ino = 0;
  /* File type recorded when the (dev,ino) identity is armed; only regular
     files may share a kernel inode across aliases. */
  uint32_t stat_mode = 0;
  uint32_t stat_hash;
  uint8_t is_stat_cache_valid:1;
  uint8_t is_stat_identity_valid = 0;
};

node_t *node_alloc();
void    node_free(node_t*);
void    node_gc();
void    node_clear();
