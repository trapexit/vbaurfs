/*
  FUSE: Filesystem in Userspace
  Copyright (C) 2001-2007  Miklos Szeredi <miklos@szeredi.hu>

  This program can be distributed under the terms of the GNU LGPLv2.
  See the file COPYING.LIB
*/

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

#include "syslog.hpp"

#include "debug.hpp"
#include "fatal.hpp"
#include "kvec.h"
#include "mutex.hpp"
#include "node.hpp"
#include "stat_identity_index.hpp"
#include "name_aliases.hpp"
#include "xalloc.hpp"

#include "fuse_cfg.hpp"
#include "fuse_req.hpp"
#include "fuse_dirents.hpp"
#include "fuse_direntplus.h"
#include "fuse_i.hpp"
#include "fuse_kernel.h"
#include "fuse_lowlevel.h"
#include "fuse_opt.h"
#include "fuse_pollhandle.h"
#include "fuse_msgbuf.hpp"

#include "maintenance_thread.hpp"

#include <string>
#include <vector>

#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/param.h>
#include <sys/time.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

#ifdef __GLIBC__
#include <malloc.h>
#endif

#define FUSE_UNKNOWN_INO UINT64_MAX
#define OFFSET_MAX 0x7fffffffffffffffLL

#define PATH_BUFSIZE_HALF_MAX 0x80000000u
#define PATH_BUFSIZE_MAX      0xffffffffu

#define INFO_FILE_MAX_SIZE (1024 * 1024)

#define NODE_TABLE_MIN_SIZE 8192

#define PARAM(inarg) ((void*)(((char*)(inarg)) + sizeof(*(inarg))))

struct lock_queue_element
{
  struct lock_queue_element *next;
  pthread_cond_t cond;
  uint64_t   nodeid1;
  const char *name1;
  char **path1;
  node_t **wnode1;
  uint64_t   nodeid2;
  const char *name2;
  char **path2;
  node_t **wnode2;
  int err;
  bool done : 1;
};

struct node_table
{
  node_t **array;
  size_t   use;
  size_t   size;
  size_t   split;
};

struct list_head
{
  struct list_head *next;
  struct list_head *prev;
};

typedef struct nodeid_gen_t nodeid_gen_t;
struct nodeid_gen_t
{
  uint64_t nodeid;
  uint64_t generation;
};

struct fuse
{
  struct fuse_session *se;
  struct node_table name_table;
  struct node_table id_table;
  StatIdentityIndex stat_identity_index;
  /* Extra (parent,name) bindings of aliases of live regular files. */
  NameAliasTable name_aliases;
  nodeid_gen_t nodeid_gen;
  unsigned int hidectr;
  mutex_t lock;
  fuse_operations ops;
  struct lock_queue_element *lockq;

};

struct lock
{
  int type;
  off_t start;
  off_t end;
  pid_t pid;
  uint64_t owner;
  struct lock *next;
};

#define TREELOCK_WRITE -1
#define TREELOCK_WAIT_OFFSET INT_MIN

struct fuse_dh
{
  mutex_t        lock;
  uint64_t       fh;
  // Legacy and readdirplus share `d`. In AUTO mode the kernel may switch
  // encodings between nonzero-offset requests; a mixed buffer is invalid.
  bool           records_are_plus;
  // When `d` was last filled by readdir_plus (taken before the fill):
  // fuse_mutation_epoch() and CLOCK_MONOTONIC ns. Its records are linked
  // at delivery only while no reply that may change a binding or an
  // attribute has been sent since, and only within their validity.
  uint64_t       fill_epoch;
  uint64_t       fill_ns;
  fuse_dirents_t d;
};

static struct fuse f = {};

/*
  Why was the nodeid:generation logic simplified?

  nodeid is uint64_t: max value of 18446744073709551616
  If nodes were created at a rate of 1048576 per second it would take
  over 500 thousand years to roll over. I'm fine with risking that.
*/
static
uint64_t
generate_nodeid(nodeid_gen_t *ng_)
{
  ng_->nodeid++;

  return ng_->nodeid;
}

static
void*
fuse_hdr_arg(const struct fuse_in_header *hdr_)
{
  return (void*)&hdr_[1];
}

static
size_t
id_hash(uint64_t ino)
{
  uint64_t hash = ((uint32_t)ino * 2654435761U) % f.id_table.size;
  uint64_t oldhash = hash % (f.id_table.size / 2);

  if(oldhash >= f.id_table.split)
    return oldhash;
  else
    return hash;
}

static
node_t*
get_node(const uint64_t nodeid)
{
  size_t hash = id_hash(nodeid);
  node_t *node;

  for(node = f.id_table.array[hash]; node != NULL; node = node->id_next)
    if(node->nodeid == nodeid)
      return node;

  return NULL;
}

// Change detector for the keep_cache decision: only ever compared with the
// value stored for the same node. A multiply-xorshift mix covers the stat
// identity and timestamps without a bytewise CRC; false-match odds remain
// about 2^-32.
static
uint32_t
stat_hash(const struct stat *st_)
{
  uint64_t h;

  h  = (uint64_t)st_->st_ino           * 0x9E3779B97F4A7C15ULL;
  h ^= (uint64_t)st_->st_size          * 0xC2B2AE3D27D4EB4FULL;
  h ^= (uint64_t)st_->st_mtim.tv_sec   * 0x165667B19E3779F9ULL;
  h ^= (uint64_t)st_->st_mtim.tv_nsec  * 0xD6E8FEB86659FD93ULL;
  h ^= (uint64_t)st_->st_dev           * 0xFF51AFD7ED558CCDULL;
  h ^= (uint64_t)st_->st_ctim.tv_sec   * 0xC5646C2B7A9D3E51ULL;
  h ^= (uint64_t)st_->st_ctim.tv_nsec  * 0x94D049BB133111EBULL;
  h ^= (h >> 32);
  h *= 0xFF51AFD7ED558CCDULL;
  h ^= (h >> 29);

  return (uint32_t)h;
}

static
void
free_node(node_t *node_)
{
  free(node_->name);

  node_free(node_);
}

static
void
node_table_reduce(struct node_table *t)
{
  size_t newsize = t->size / 2;
  void *newarray;

  if(newsize < NODE_TABLE_MIN_SIZE)
    return;

  newarray = realloc(t->array,sizeof(node_t*) * newsize);
  if(newarray == NULL)
    return;

  t->array = (node_t**)newarray;
  t->size  = newsize;
  t->split = t->size / 2;
}

static
void
remerge_id()
{
  struct node_table *t = &f.id_table;
  int iter;

  if(t->split == 0)
    node_table_reduce(t);

  for(iter = 8; t->split > 0 && iter; iter--)
    {
      node_t **upper;

      t->split--;
      upper = &t->array[t->split + t->size / 2];
      if(*upper)
        {
          node_t **nodep;

          for(nodep = &t->array[t->split]; *nodep;
              nodep = &(*nodep)->id_next);

          *nodep = *upper;
          *upper = NULL;
          break;
        }
    }
}

static
void
unhash_id(node_t *node)
{
  node_t **nodep = &f.id_table.array[id_hash(node->nodeid)];

  for(; *nodep != NULL; nodep = &(*nodep)->id_next)
    if(*nodep == node)
      {
        f.stat_identity_index.remove(node);
        *nodep = node->id_next;
        f.id_table.use--;

        if(f.id_table.use < (f.id_table.size / 4))
          remerge_id();
        return;
      }
}

static
int
node_table_resize(struct node_table *t)
{
  size_t newsize = t->size * 2;
  void *newarray;

  newarray = realloc(t->array,sizeof(node_t*) * newsize);
  if(newarray == NULL)
    return -1;

  t->array = (node_t**)newarray;
  memset(t->array + t->size,0,t->size * sizeof(node_t*));
  t->size = newsize;
  t->split = 0;

  return 0;
}

static
void
rehash_id()
{
  struct node_table *t = &f.id_table;
  node_t **nodep;
  node_t **next;
  size_t hash;

  if(t->split == t->size / 2)
    return;

  hash = t->split;
  t->split++;
  for(nodep = &t->array[hash]; *nodep != NULL; nodep = next)
    {
      node_t *node = *nodep;
      size_t newhash = id_hash(node->nodeid);

      if(newhash != hash)
        {
          next = nodep;
          *nodep = node->id_next;
          node->id_next = t->array[newhash];
          t->array[newhash] = node;
        }
      else
        {
          next = &node->id_next;
        }
    }

  if(t->split == t->size / 2)
    node_table_resize(t);
}

static
void
hash_id(node_t *node)
{
  size_t hash;

  hash = id_hash(node->nodeid);
  node->id_next = f.id_table.array[hash];
  f.id_table.array[hash] = node;
  f.id_table.use++;
  f.stat_identity_index.add(node);

  if(f.id_table.use >= (f.id_table.size / 2))
    rehash_id();
}

static
size_t
name_hash(uint64_t    parent,
          const char *name)
{
  uint64_t hash = parent;
  uint64_t oldhash;

  for(; *name; name++)
    hash = hash * 31 + (unsigned char)*name;

  hash %= f.name_table.size;
  oldhash = hash % (f.name_table.size / 2);
  if(oldhash >= f.name_table.split)
    return oldhash;
  else
    return hash;
}

static
void
unref_node(node_t *node);

static
void
remerge_name()
{
  int iter;
  struct node_table *t = &f.name_table;

  if(t->split == 0)
    node_table_reduce(t);

  for(iter = 8; t->split > 0 && iter; iter--)
    {
      node_t **upper;

      t->split--;
      upper = &t->array[t->split + t->size / 2];
      if(*upper)
        {
          node_t **nodep;

          for(nodep = &t->array[t->split]; *nodep; nodep = &(*nodep)->name_next);

          *nodep = *upper;
          *upper = NULL;
          break;
        }
    }
}

static
void
unhash_name(node_t *node)
{
  if(not (node && node->name && node->parent))
    return;

  size_t   hash  = name_hash(node->parent->nodeid,node->name);
  node_t **nodep = &f.name_table.array[hash];

  for(; *nodep != NULL; nodep = &(*nodep)->name_next)
    {
      if(*nodep != node)
        continue;

      *nodep = node->name_next;
      node->name_next = NULL;
      unref_node(node->parent);
      free(node->name);
      node->name = NULL;
      node->parent = NULL;
      f.name_table.use--;

      if(f.name_table.use < f.name_table.size / 4)
        remerge_name();
      return;
    }

  fatal::abort("mergerfs: unable to unhash node: {}",
               node->nodeid);
}

static
void
rehash_name()
{
  struct node_table *t = &f.name_table;
  node_t **nodep;
  node_t **next;
  size_t hash;

  if(t->split == t->size / 2)
    return;

  hash = t->split;
  t->split++;
  for(nodep = &t->array[hash]; *nodep != NULL; nodep = next)
    {
      node_t *node = *nodep;
      if(node->parent == NULL)
        {
          next = &node->name_next;
          continue;
        }

      size_t newhash = name_hash(node->parent->nodeid,node->name);

      if(newhash != hash)
        {
          next = nodep;
          *nodep = node->name_next;
          node->name_next = t->array[newhash];
          t->array[newhash] = node;
        }
      else
        {
          next = &node->name_next;
        }
    }

  if(t->split == t->size / 2)
    node_table_resize(t);
}

static
int
hash_name(node_t     *node,
          uint64_t    parentid,
          const char *name)
{
  size_t  hash;
  node_t *parent;

  hash   = name_hash(parentid,name);
  parent = get_node(parentid);

  if(parent == NULL)
    return -1;

  node->name = strdup(name);
  if(node->name == NULL)
    return -1;

  parent->refctr++;
  node->parent = parent;
  node->name_next = f.name_table.array[hash];
  f.name_table.array[hash] = node;
  f.name_table.use++;

  if(f.name_table.use >= f.name_table.size / 2)
    rehash_name();

  return 0;
}

/* ---- hardlink alias bookkeeping ----------------------------------- */

/*
  A node's canonical (parent,name) binding lives in name_table via
  node->name / node->parent. Aliases of live regular files keep every
  additional discovered (parent,name) in f.name_aliases so a path stays
  resolvable after the canonical name is unlinked or renamed away.
  f.lock held for every call below.
*/

static
void
unref_node_if_unused(node_t *node);

static
int
alias_add_locked(node_t     *node_,
                 uint64_t    parentid_,
                 const char *name_)
{
  node_t *parent;

  parent = get_node(parentid_);
  if(parent == NULL)
    return -1;

  parent->refctr++;
  if(f.name_aliases.add(node_,parentid_,name_) == -1)
    {
      parent->refctr--;
      return -1;
    }

  /* Sticky: once shared, opens of this node keep asking the client for
     by-fh identity verification. */
  node_->was_shared = 1;

  return 0;
}

static
void
alias_remove_locked(node_t     *node_,
                    uint64_t    parentid_,
                    const char *name_)
{
  node_t *parent;

  if(!f.name_aliases.remove(node_,parentid_,name_))
    return;

  parent = get_node(parentid_);
  if(parent != NULL)
    unref_node(parent);
}

static
void
alias_drop_all_locked(node_t *node_)
{
  uint64_t parentid;
  std::string name;

  while(f.name_aliases.remove_first_of(node_,&parentid,&name))
    {
      node_t *parent;

      parent = get_node(parentid);
      if(parent != NULL)
        unref_node(parent);
    }
}

/* Bind (parentid_,name_) to node_: canonical when the node is nameless,
   alias entry otherwise. */
static
int
add_binding_locked(node_t     *node_,
                   uint64_t    parentid_,
                   const char *name_)
{
  if((node_->name == NULL) && (node_->parent == NULL))
    return hash_name(node_,parentid_,name_);

  return alias_add_locked(node_,parentid_,name_);
}

/*
  Remove the (parentid_,name_) binding from node_. When the canonical
  binding goes and an alias remains, that alias is promoted to canonical
  so path reconstruction keeps resolving the node.

  Promotion reparents the node: it must only run either with the node's
  treelock free, or by a caller which itself holds the write treelock on
  the node (unlink/rmdir/rename). A reader walking an ancestor chain
  unlocks along the parent chain it locked; reparenting under such a
  reader would corrupt the treelock accounting.
*/
static
void
detach_binding_locked(node_t     *node_,
                      uint64_t    parentid_,
                      const char *name_)
{
  const bool canonical = ((node_->parent != NULL) &&
                          (node_->parent->nodeid == parentid_) &&
                          (node_->name != NULL) &&
                          (strcmp(node_->name,name_) == 0));

  if(!canonical)
    {
      alias_remove_locked(node_,parentid_,name_);
      return;
    }

  {
    node_t *oldparent;
    node_t *newparent;
    uint64_t newparentid;
    std::string newname;

    oldparent = get_node(parentid_);
    if(oldparent != NULL)
      oldparent->refctr++;

    unhash_name(node_);

    newparentid = 0;
    if(f.name_aliases.first_of(node_,&newparentid,&newname))
      {
        newparent = get_node(newparentid);
        if(newparent != NULL)
          {
            newparent->refctr++;
            alias_remove_locked(node_,newparentid,newname.c_str());
            (void)hash_name(node_,newparentid,newname.c_str());
            unref_node(newparent);
          }
        else
          {
            alias_remove_locked(node_,newparentid,newname.c_str());
          }
      }

    if(oldparent != NULL)
      unref_node(oldparent);
  }
}

/*
  Rebind the node's canonical name to the alias (parentid_,name_),
  dropping both the current canonical binding and the target alias entry
  in one step. The shared-node path resolver uses this after a verified
  alias match so the failed canonical binding is replaced by a live
  name; nothing is re-keyed and no other binding is touched.

  Reparenting constraint as for detach_binding_locked: run only with the
  node's treelock free or while holding the node's write treelock. The
  target must still be an alias of node_ when called. f.lock held.
*/
static
int
promote_binding_locked(node_t     *node_,
                       uint64_t    parentid_,
                       const char *name_)
{
  node_t *oldparent;
  node_t *newparent;
  int rv;

  if(f.name_aliases.find(parentid_,name_) != node_)
    return -1;

  oldparent = NULL;
  if(node_->parent != NULL)
    {
      oldparent = node_->parent;
      oldparent->refctr++;
    }

  unhash_name(node_);

  newparent = get_node(parentid_);
  if(newparent == NULL)
    {
      if(oldparent != NULL)
        unref_node(oldparent);
      return -1;
    }

  newparent->refctr++;
  alias_remove_locked(node_,parentid_,name_);
  rv = hash_name(node_,parentid_,name_);
  unref_node(newparent);

  if(oldparent != NULL)
    unref_node(oldparent);

  return rv;
}

static
inline
bool
remember_nodes()
{
  return (fuse_cfg.remember_nodes > 0);
}

static
void
delete_node(node_t *node)
{
  assert(node->treelock == 0);
  alias_drop_all_locked(node);
  unhash_name(node);
  unhash_id(node);
  node_free(node);
}

static
void
unref_node(node_t *node)
{
  assert(node->refctr > 0);
  node->refctr--;
  if(!node->refctr)
    delete_node(node);
}

static
uint64_t
rand64(void)
{
  uint64_t rv;

  rv   = rand();
  rv <<= 32;
  rv  |= rand();

  return rv;
}

static
node_t*
lookup_node(uint64_t    parent,
            const char *name)
{
  size_t hash;
  node_t *node;

  hash =  name_hash(parent,name);
  for(node = f.name_table.array[hash]; node != NULL; node = node->name_next)
    if(node->parent->nodeid == parent && strcmp(node->name,name) == 0)
      return node;

  /* Aliases of live regular files keep additional (parent,name) bindings
     in a separate table. Consulted only when bindings exist, so the
     common single-name lookup stays a single hash probe. */
  if(!f.name_aliases.empty())
    return f.name_aliases.find(parent,name);

  return NULL;
}

static
void
inc_nlookup(node_t *node)
{
  if(!node->nlookup)
    node->refctr++;
  node->nlookup++;
}

static
void
remember_node(node_t *node)
{
  if(node->remembered)
    return;

  inc_nlookup(node);
  node->remembered = true;
}

static
void
unref_node_if_unused(node_t *node)
{
  if((node->nlookup == 0) &&
     (node->open_count == 0) &&
     (node->treelock == 0))
    unref_node(node);
}

static
void
unremember_node(node_t *node)
{
  if(!node->remembered)
    return;

  assert(node->nlookup > 0);
  node->remembered = false;
  node->nlookup--;
  unref_node_if_unused(node);
}

static
char*
add_name(char       **buf,
         unsigned    *bufsize,
         char        *s,
         const char  *name)
{
  size_t len = strlen(name);

  if(s - len <= *buf)
    {
      unsigned pathlen = *bufsize - (s - *buf);
      unsigned newbufsize = *bufsize;
      char *newbuf;

      while(newbufsize < pathlen + len + 1)
        {
          if(newbufsize >= PATH_BUFSIZE_HALF_MAX)
            newbufsize = PATH_BUFSIZE_MAX;
          else
            newbufsize *= 2;
        }

      newbuf = (char*)realloc(*buf,newbufsize);
      if(newbuf == NULL)
        return NULL;

      *buf = newbuf;
      s = newbuf + newbufsize - pathlen;
      memmove(s,newbuf + *bufsize - pathlen,pathlen);
      *bufsize = newbufsize;
    }
  s -= len;
  strncpy(s,name,len);
  s--;
  *s = '/';

  return s;
}

static
void
unlock_path(uint64_t  nodeid,
            node_t   *wnode,
            node_t   *end)
{
  node_t *node;

  if(wnode)
    {
      assert(wnode->treelock == TREELOCK_WRITE);
      wnode->treelock = 0;
      /* remove_node() can drop the retained lookup while the node is locked. */
      unref_node_if_unused(wnode);
    }

  node = get_node(nodeid);
  if(node == NULL)
    return;

  for(;node != end && node->nodeid != FUSE_ROOT_ID;
      node = node->parent)
    {
      assert(node->treelock != 0);
      assert(node->treelock != TREELOCK_WAIT_OFFSET);
      assert(node->treelock != TREELOCK_WRITE);
      node->treelock--;
      if(node->treelock == TREELOCK_WAIT_OFFSET)
        node->treelock = 0;
    }
}

/*
  Throughout this file all calls to the op.func() callbacks will be
  '&fusepath[1]' because the current path generation always prefixes a
  '/' for each path but we need a relative path for usage with
  `openat()` functions and would rather do that here than in the
  called function.
*/

static
int
try_get_path(uint64_t      nodeid,
             const char   *name,
             char        **path,
             node_t      **wnodep,
             bool          need_lock)
{
  unsigned bufsize = 256;
  char *buf;
  char *s;
  node_t *node;
  node_t *wnode = NULL;
  int err;

  *path = NULL;

  err = -ENOMEM;
  buf = (char*)malloc(bufsize);
  if(buf == NULL)
    goto out_err;

  s = buf + bufsize - 1;
  *s = '\0';

  if(name != NULL)
    {
      s = add_name(&buf,&bufsize,s,name);
      err = -ENOMEM;
      if(s == NULL)
        goto out_free;
    }

  if(wnodep)
    {
      assert(need_lock);
      wnode = lookup_node(nodeid,name);
      if(wnode)
        {
          if(wnode->treelock != 0)
            {
              if(wnode->treelock > 0)
                wnode->treelock += TREELOCK_WAIT_OFFSET;
              err = -EAGAIN;
              goto out_free;
            }
          wnode->treelock = TREELOCK_WRITE;
        }
    }

  node = get_node(nodeid);
  if(node == NULL)
    {
      err = -ESTALE;
      goto out_unlock;
    }

  for(; node->nodeid != FUSE_ROOT_ID; node = node->parent)
    {
      err = -ESTALE;
      if(node->name == NULL || node->parent == NULL)
        goto out_unlock;

      err = -ENOMEM;
      s = add_name(&buf,&bufsize,s,node->name);
      if(s == NULL)
        goto out_unlock;

      if(need_lock)
        {
          err = -EAGAIN;
          if(node->treelock < 0)
            goto out_unlock;

          node->treelock++;
        }
    }

  if(s[0])
    memmove(buf,s,bufsize - (s - buf));
  else
    strcpy(buf,"/");

  *path = buf;
  if(wnodep)
    *wnodep = wnode;

  return 0;

 out_unlock:
  if(need_lock)
    unlock_path(nodeid,wnode,node);
 out_free:
  free(buf);

 out_err:
  return err;
}

static
int
try_get_path2(uint64_t     nodeid1,
              const char  *name1,
              uint64_t     nodeid2,
              const char  *name2,
              char       **path1,
              char       **path2,
              node_t     **wnode1,
              node_t     **wnode2)
{
  int err;

  err = try_get_path(nodeid1,name1,path1,wnode1,true);
  if(!err)
    {
      err = try_get_path(nodeid2,name2,path2,wnode2,true);
      if(err)
        {
          node_t *wn1 = wnode1 ? *wnode1 : NULL;

          unlock_path(nodeid1,wn1,NULL);
          free(*path1);
        }
    }

  return err;
}

static
void
queue_element_wakeup(struct lock_queue_element *qe)
{
  int err;

  if(!qe->path1)
    {
      /* Just waiting for it to be unlocked */
      node_t *qnode = get_node(qe->nodeid1);
      if(qnode && (qnode->treelock == 0))
        pthread_cond_signal(&qe->cond);

      return;
    }

  if(qe->done)
    return;

  if(!qe->path2)
    {
      err = try_get_path(qe->nodeid1,
                         qe->name1,
                         qe->path1,
                         qe->wnode1,
                         true);
    }
  else
    {
      err = try_get_path2(qe->nodeid1,
                          qe->name1,
                          qe->nodeid2,
                          qe->name2,
                          qe->path1,
                          qe->path2,
                          qe->wnode1,
                          qe->wnode2);
    }

  if(err == -EAGAIN)
    return;

  qe->err = err;
  qe->done = true;
  pthread_cond_signal(&qe->cond);
}

static
void
wake_up_queued()
{
  struct lock_queue_element *qe;

  for(qe = f.lockq; qe != NULL; qe = qe->next)
    queue_element_wakeup(qe);
}

static
void
queue_path(struct lock_queue_element *qe)
{
  struct lock_queue_element **qp;

  qe->done = false;
  pthread_cond_init(&qe->cond,NULL);
  qe->next = NULL;
  for(qp = &f.lockq; *qp != NULL; qp = &(*qp)->next);
  *qp = qe;
}

static
void
dequeue_path(struct lock_queue_element *qe)
{
  struct lock_queue_element **qp;

  pthread_cond_destroy(&qe->cond);
  for(qp = &f.lockq; *qp != qe; qp = &(*qp)->next);
  *qp = qe->next;
}

static
int
wait_path(struct lock_queue_element *qe)
{
  queue_path(qe);

  do
    {
      pthread_cond_wait(&qe->cond,&f.lock);
    } while(!qe->done);

  dequeue_path(qe);

  return qe->err;
}

static
int
get_path_common(uint64_t     nodeid,
                const char  *name,
                char       **path,
                node_t     **wnode)
{
  int err;

  mutex_lock(f.lock);
  err = try_get_path(nodeid,name,path,wnode,true);
  if(err == -EAGAIN)
    {
      struct lock_queue_element qe = {};

      qe.nodeid1 = nodeid;
      qe.name1   = name;
      qe.path1   = path;
      qe.wnode1  = wnode;

      err = wait_path(&qe);
    }
  mutex_unlock(f.lock);

  return err;
}

static
int
get_path(uint64_t   nodeid,
         char     **path)
{
  return get_path_common(nodeid,NULL,path,NULL);
}

static
int
get_path_name(uint64_t     nodeid,
              const char  *name,
              char       **path)
{
  return get_path_common(nodeid,name,path,NULL);
}

static
int
get_path_wrlock(uint64_t     nodeid,
                const char  *name,
                char       **path,
                node_t     **wnode)
{
  return get_path_common(nodeid,name,path,wnode);
}

static
int
get_path2(uint64_t     nodeid1,
          const char  *name1,
          uint64_t     nodeid2,
          const char  *name2,
          char       **path1,
          char       **path2,
          node_t     **wnode1,
          node_t     **wnode2)
{
  int err;

  mutex_lock(f.lock);
  err = try_get_path2(nodeid1,name1,nodeid2,name2,
                      path1,path2,wnode1,wnode2);
  if(err == -EAGAIN)
    {
      struct lock_queue_element qe = {};

      qe.nodeid1 = nodeid1;
      qe.name1   = name1;
      qe.path1   = path1;
      qe.wnode1  = wnode1;
      qe.nodeid2 = nodeid2;
      qe.name2   = name2;
      qe.path2   = path2;
      qe.wnode2  = wnode2;

      err = wait_path(&qe);
    }
  mutex_unlock(f.lock);

  return err;
}

static
void
free_path_wrlock(uint64_t  nodeid,
                 node_t   *wnode,
                 char     *path)
{
  mutex_lock(f.lock);
  unlock_path(nodeid,wnode,NULL);
  if(f.lockq)
    wake_up_queued();
  mutex_unlock(f.lock);
  free(path);
}

static
void
free_path(uint64_t  nodeid,
          char     *path)
{
  if(path)
    free_path_wrlock(nodeid,NULL,path);
}

static
void
free_path2(uint64_t  nodeid1,
           uint64_t  nodeid2,
           node_t   *wnode1,
           node_t   *wnode2,
           char     *path1,
           char     *path2)
{
  mutex_lock(f.lock);
  unlock_path(nodeid1,wnode1,NULL);
  unlock_path(nodeid2,wnode2,NULL);
  wake_up_queued();
  mutex_unlock(f.lock);
  free(path1);
  free(path2);
}

static
void
forget_node(const uint64_t nodeid,
            const uint64_t nlookup)
{
  node_t *node;

  if(nodeid == FUSE_ROOT_ID)
    return;

  mutex_lockguard(f.lock);

  node = get_node(nodeid);
  if(node == NULL)
    return;

  /*
   * Node may still be locked due to interrupt idiocy in open,
   * create and opendir
   */
  while(node->nlookup == nlookup && node->treelock)
    {
      struct lock_queue_element qe = {};

      qe.nodeid1 = nodeid;

      queue_path(&qe);

      do
        {
          pthread_cond_wait(&qe.cond,&f.lock);
        }
      while((node->nlookup == nlookup) && node->treelock);

      dequeue_path(&qe);
    }

  assert(node->nlookup >= nlookup);
  node->nlookup -= nlookup;

  unref_node_if_unused(node);
}

/*
  A namespace removal (unlink/rmdir): drop exactly the removed
  (dir,name) binding - not the node's canonical binding, which may be a
  different, still-live name of a hardlinked file. The retention
  reference is released only with the node's last binding.
*/
static
void
remove_node(uint64_t    dir,
            const char *name)
{
  node_t *node;

  mutex_lock(f.lock);
  node = lookup_node(dir,name);
  if(node != NULL)
    {
      detach_binding_locked(node,dir,name);
      if(!f.name_aliases.contains(node) && (node->name == NULL))
        unremember_node(node);
    }
  mutex_unlock(f.lock);
}

static
int
rename_node(uint64_t    olddir,
            const char *oldname,
            uint64_t    newdir,
            const char *newname)
{
  int err = 0;
  node_t *node;
  node_t *newnode;

  mutex_lock(f.lock);
  node = lookup_node(olddir,oldname);
  newnode = lookup_node(newdir,newname);
  if(node == NULL)
    goto out;

  if((newnode != NULL) && (newnode != node))
    {
      /* The overwritten name loses its kernel dentry; drop the
         binding (canonical or alias) so its node is not left bound to
         a name the backend no longer has. */
      detach_binding_locked(newnode,newdir,newname);
    }

  if((newnode != NULL) && (newnode == node))
    {
      /* Renaming a name onto a sibling binding of the same node: only
         the source name goes away, the target binding survives. */
      detach_binding_locked(node,olddir,oldname);
    }
  else
    {
      detach_binding_locked(node,olddir,oldname);
      if(add_binding_locked(node,newdir,newname) == -1)
        {
          err = -ENOMEM;
          goto out;
        }
    }

 out:
  mutex_unlock(f.lock);
  return err;
}

static
int
rename_exchange_node(uint64_t    dir1,
                     const char *name1,
                     uint64_t    dir2,
                     const char *name2)
{
  /* RENAME_EXCHANGE: both names must rehash to the OTHER node's
     position so lookups through either parent resolve to the swapped
     inode. Reusing rename_node would unlink the target node here
     (its dentry vanishes from the cache and the kernel later drops
     its forget), so exchange needs its own two-step swap under one
     lock hold. */
  int err = 0;
  node_t *node1;
  node_t *node2;

  mutex_lock(f.lock);
  node1 = lookup_node(dir1,name1);
  node2 = lookup_node(dir2,name2);
  /* A missing cache entry is not an error: lookups re-resolve the
     name on demand; only names present in the cache need fixing. */
  if(node1 != node2)
    {
      /* Two names of the same node change nothing observable under an
         exchange; otherwise detach both bindings first so neither add
         collides with the other node's still-bound name. */
      if(node1 != NULL)
        detach_binding_locked(node1,dir1,name1);
      if(node2 != NULL)
        detach_binding_locked(node2,dir2,name2);
      if(node1 != NULL)
        {
          if(add_binding_locked(node1,dir2,name2) == -1)
            err = -ENOMEM;
        }
      if((node2 != NULL) && (err == 0))
        {
          if(add_binding_locked(node2,dir1,name1) == -1)
            err = -ENOMEM;
        }
    }
  mutex_unlock(f.lock);
  return err;
}

static
void
set_stat(uint64_t     nodeid,
         struct stat *stbuf)
{
  if(fuse_cfg.valid_uid())
    stbuf->st_uid = fuse_cfg.uid;
  if(fuse_cfg.valid_gid())
    stbuf->st_gid = fuse_cfg.gid;
  if(fuse_cfg.valid_umask())
    stbuf->st_mode = (stbuf->st_mode & S_IFMT) | (0777 & ~fuse_cfg.umask);
}

static
int
node_open(const node_t *node_)
{
  return ((node_ != NULL) && (node_->open_count > 0));
}

/*
  Arm or verify a node's backing-object identity.

  Once armed, the (dev,ino) identity is immutable: it records the object
  the kernel inode caches for this node, and alias sharing keys on it. A
  later stat naming a different object means the bound path was replaced
  (e.g. by another writer): the node is never re-keyed - it sheds
  shareability and cache validity instead. Namespace detachment happens
  where the name is known (lookup translation, readdirplus); here only
  the identity bookkeeping is updated. A stat with an unknown device
  carries no identity information and changes nothing.
*/
static
void
refresh_stat_identity(node_t            *node_,
                      const struct stat *st_)
{
  const bool is_in_id_table = (get_node(node_->nodeid) == node_);

  if(st_->st_dev == 0)
    return;

  if(node_->is_stat_identity_valid)
    {
      if((node_->stat_dev == st_->st_dev) && (node_->stat_ino == st_->st_ino))
        return;

      if(is_in_id_table)
        f.stat_identity_index.remove(node_);
      node_->is_stat_identity_valid = 0;
      node_->is_stat_cache_valid    = 0;
      return;
    }

  node_->stat_mode = st_->st_mode;
  f.stat_identity_index.update(node_,st_->st_dev,st_->st_ino,is_in_id_table);
}

static
void
update_stat(node_t       *node_,
            const struct stat *stnew_)
{
  // Only open_auto_cache() arms the fingerprint used for keep_cache. Other
  // stat replies can invalidate an armed entry, but must not make an entry
  // with no previous valid fingerprint eligible for cache retention.
  if(node_->is_stat_cache_valid &&
     (stat_hash(stnew_) != node_->stat_hash))
    node_->is_stat_cache_valid = 0;

  refresh_stat_identity(node_,stnew_);
}

static
bool
get_stat_identity(node_t *node_,
                  dev_t  *dev_,
                  ino_t  *ino_)
{
  mutex_lockguard(f.lock);

  if((node_ == NULL) || !node_->is_stat_identity_valid)
    return false;

  *dev_ = node_->stat_dev;
  *ino_ = node_->stat_ino;

  return true;
}

static
bool
locate_id_table(node_t *node_,
                size_t *bucket_,
                size_t *position_)
{
  node_t *current;

  *bucket_   = id_hash(node_->nodeid);
  *position_ = 0;

  for(current = f.id_table.array[*bucket_];
      current != NULL;
      current = current->id_next)
    {
      if(current == node_)
        return true;
      (*position_)++;
    }

  return false;
}

static
void
notify_inval_inode_aliases(dev_t dev_,
                           ino_t ino_)
{
  std::vector<uint64_t> nodeids;

  {
    mutex_lockguard(f.lock);

    f.stat_identity_index.collect(dev_,
                                  ino_,
                                  locate_id_table,
                                  &nodeids);
  }

  for(auto nodeid : nodeids)
    (void)fuse_lowlevel_notify_inval_inode(f.se,nodeid,-1,0);
}

/*
  Find a live node sharing the exact (dev_,ino_) identity which still
  carries a canonical (parent,name) binding: the binding keeps the node's
  path resolvable, and only regular files share a kernel inode across
  names. Nameless (unlinked-but-open), dead and non-regular nodes are
  excluded. f.lock held.
*/
static
node_t*
find_shareable_locked(dev_t         dev_,
                      ino_t         ino_,
                      const node_t *exclude_)
{
  std::vector<uint64_t> nodeids;

  if((dev_ == 0) || (ino_ == 0))
    return NULL;

  f.stat_identity_index.collect(dev_,ino_,locate_id_table,&nodeids);

  for(auto nodeid : nodeids)
    {
      node_t *node = get_node(nodeid);

      if((node == NULL) || (node == exclude_))
        continue;
      if(!S_ISREG(node->stat_mode))
        continue;
      if((node->name == NULL) || (node->parent == NULL))
        continue;

      return node;
    }

  return NULL;
}

/*
  Shed a node's armed identity after its bound name was observed to
  resolve to a different object: the node stops being shareable and its
  cache fingerprint is invalidated, but the identity is never re-keyed.
  f.lock held.
*/
static
void
shed_stat_identity_locked(node_t *node_)
{
  const bool is_in_id_table = (get_node(node_->nodeid) == node_);

  if(!node_->is_stat_identity_valid)
    return;

  if(is_in_id_table)
    f.stat_identity_index.remove(node_);
  node_->is_stat_identity_valid = 0;
  node_->is_stat_cache_valid    = 0;
}

/*
  Allocate a fresh node for a new lookup. With remember_nodes enabled the
  node keeps a retained binding; without remembering it is attached only
  while a kernel lookup counts on it. The caller hashes the name (and
  then the node) so a hash_name failure can free the unattached node
  directly. f.lock held.
*/
static
node_t*
fresh_node_locked(bool remember)
{
  node_t *node;

  node = node_alloc();
  if(node == NULL)
    return NULL;

  node->nodeid = generate_nodeid(&f.nodeid_gen);
  if(remember && remember_nodes())
    remember_node(node);

  return node;
}

/*
  Translate an entry (lookup or readdirplus record) with backend stat st_
  against our namespace bookkeeping under f.lock, taking one lookup
  reference on the returned node (NULL when allocation fails or the
  parent is gone). st_ needs st_dev, st_ino, st_mode and the
  stat_hash() fields.

  The wire attrs describe an object we may already represent:

   - node bound to (dirid_,name_) with matching armed identity: refresh,
     reuse its nodeid (kernel caches one inode for one (dev,ino)).
   - node bound there but identity disagrees: the bound name was
     replaced by a different object. Detach the binding and re-resolve;
     if this leaves the node binding-less, defer fresh decisions to the
     next LOOKUP.

  Otherwise, when an existing live node shares the exact identity, bind
  the name onto that node as an alias (hardlink) and reuse its nodeid.
  As a last resort allocate a fresh node and bind it.
*/
static
node_t*
translate_entry_locked(uint64_t           dirid_,
                       const char        *name_,
                       const struct stat *st_,
                       bool               remember_)
{
  node_t *node;

  /* "." and ".." resolve against the parent chain, not by name. */
  if(name_ == NULL)
    {
      node = get_node(dirid_);
      if(node == NULL)
        return NULL;
      goto cache_hit;
    }

  node = lookup_node(dirid_,name_);
  if(node == NULL)
    goto share_search;

  if(!node->is_stat_identity_valid)
    goto cache_hit;

  if((st_->st_dev == 0) || (st_->st_ino == 0))
    goto cache_hit;

  if((node->stat_dev == st_->st_dev) && (node->stat_ino == st_->st_ino))
    goto cache_hit;

  /*
    The name now resolves to a different object: the bound node's
    identity is stale for this name. Detach the binding so the name
    re-resolves; the node keeps living through its remaining bindings
    (alias promotion) or as an unlinked-but-open node. Detachment may
    reparent the node, so it only runs with the treelock free; while a
    path walker holds the treelock the stale binding is served as-is
    and its identity is shed without re-arming (a replacement record
    must never re-key a node that still serves other names).
  */
  if(node->treelock == 0)
    {
      detach_binding_locked(node,dirid_,name_);
      node = NULL;
      goto share_search;
    }

  shed_stat_identity_locked(node);
  goto cache_hit_norefresh;

share_search:
  if(node == NULL)
    {
      node_t *target;
      node_t *bound;

      /* A binding can still sit on the name when its node is not
         detachable. Serve that node instead of inventing a second
         node for one name. */
      bound = lookup_node(dirid_,name_);
      if(bound != NULL)
        {
          shed_stat_identity_locked(bound);
          node = bound;
          goto cache_hit_norefresh;
        }

      /* Only a regular file may join a regular-file node. A matching
         (dev,ino) of another type is a reused inode number of an
         object deleted behind our back, never the same object. */
      target = (S_ISREG(st_->st_mode) ?
                find_shareable_locked(st_->st_dev,st_->st_ino,NULL) :
                NULL);
      if(target != NULL)
        {
          /* Exactly one lookup reference is added by the fall-through
             inc_nlookup in cache_hit_norefresh; add_binding alone can
             fail cleanly (no partial reference state). */
          if(add_binding_locked(target,dirid_,name_) == -1)
            return NULL;
          node = target;
        }
      else
        {
          node = fresh_node_locked(remember_);
          if(node == NULL)
            return NULL;
          if(hash_name(node,dirid_,name_) == -1)
            {
              /* Never hashed: free directly like the original find_node
                 (unref would assert on a non-remembered fresh node). */
              free_node(node);
              return NULL;
            }
          hash_id(node);
          /* Arm the fresh node's identity (with its file type) now, so a
             second name of the same inode found by a later LOOKUP shares
             this node instead of getting its own kernel inode and page
             cache, and opens can pass the identity to the client. */
          goto cache_hit;
        }
    }

cache_hit_norefresh:
  inc_nlookup(node);

  return node;

cache_hit:
  update_stat(node,st_);
  inc_nlookup(node);

  return node;
}

static
int
set_path_info(uint64_t                 nodeid,
              const char              *name,
              struct fuse_entry_param *e,
              bool                     remember = true)
{
  node_t *node;

  mutex_lock(f.lock);
  node = translate_entry_locked(nodeid,name,&e->attr,remember);
  mutex_unlock(f.lock);

  if(node == NULL)
    return -ENOMEM;

  e->ino        = node->nodeid;
  e->generation = ((e->ino == FUSE_ROOT_ID) ? 0 : f.nodeid_gen.generation);

  set_stat(e->ino,&e->attr);

  return 0;
}

/*
  lookup requests only come in for FUSE_ROOT_ID when a "parent of
  child of root node" request is made. This can happen when using
  EXPORT_SUPPORT=true and a file handle is used to keep a reference to
  a node which has been forgotten. Mostly a NFS concern but not
  excluslively. Root node always has a nodeid of 1 and generation of
  0. To ensure this set_path_info() explicitly ensures the root id has
  a generation of 0.
*/
static
int
lookup_path(fuse_req_t              *req_,
            uint64_t                 nodeid,
            const char              *name,
            const char              *fusepath,
            struct fuse_entry_param *e,
            fuse_file_info_t        *fi,
            bool                     remember = true)
{
  int rv;

  assert(req_ != NULL);

  memset(e,0,sizeof(struct fuse_entry_param));

  rv = ((fi == NULL) ?
        f.ops.getattr(&req_->ctx,&fusepath[1],&e->attr,&e->timeout) :
        f.ops.fgetattr(&req_->ctx,fi->fh,&e->attr,&e->timeout));

  if(rv)
    return rv;

  return set_path_info(nodeid,name,e,remember);
}

static
void
reply_entry(fuse_req_t                    *req_,
            const struct fuse_entry_param *e,
            int                            err)
{
  if(!err)
    {
      if(fuse_reply_entry(req_,e) == -ENOENT)
        {
          /* Skip forget for negative result */
          if(e->ino != 0)
            forget_node(e->ino,1);
        }
    }
  else
    {
      fuse_reply_err(req_,err);
    }
}

static
void
fuse_lib_init(fuse_conn_info_t *conn)
{
  f.ops.init(conn);
}

static
void
fuse_lib_destroy()
{
  f.ops.destroy();
}

static
void
fuse_lib_lookup(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  int err;
  uint64_t nodeid;
  char *fusepath;
  const char *name;
  node_t *dot = NULL;
  struct fuse_entry_param e = {};

  name   = (const char*)fuse_hdr_arg(hdr_);
  nodeid = hdr_->nodeid;

  if(name[0] == '.')
    {
      if(name[1] == '\0')
        {
          name = NULL;
          mutex_lockguard(f.lock);
          dot = get_node(nodeid);
          if(dot == NULL)
            {
              reply_entry(req_,&e,-ESTALE);
              return;
            }
          dot->refctr++;
        }
      else if((name[1] == '.') && (name[2] == '\0'))
        {
          if(nodeid == FUSE_ROOT_ID)
            {
              reply_entry(req_,&e,-ENOENT);
              return;
            }

          name = NULL;
          mutex_lockguard(f.lock);
          {
            node_t *pnode = get_node(nodeid);
            if((pnode == NULL) || (pnode->parent == NULL))
              {
                reply_entry(req_,&e,-ESTALE);
                return;
              }
            nodeid = pnode->parent->nodeid;
          }
        }
    }

  err = get_path_name(nodeid,name,&fusepath);
  if(!err)
    {
      err = lookup_path(req_,nodeid,name,fusepath,&e,NULL);
      if(err == -ENOENT)
        {
          e.ino = 0;
          err = 0;
        }
      free_path(nodeid,fusepath);
    }

  if(dot)
    {
      mutex_lock(f.lock);
      unref_node(dot);
      mutex_unlock(f.lock);
    }

  reply_entry(req_,&e,err);
}

static
void
fuse_lib_lseek(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  fuse_reply_err(req_,ENOSYS);
}

static
void
fuse_lib_forget(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  struct fuse_forget_in *arg;

  arg = (fuse_forget_in*)fuse_hdr_arg(hdr_);

  forget_node(hdr_->nodeid,arg->nlookup);

  fuse_reply_none(req_);
}

/*
  Shared-node path resolution
  ---------------------------

  A node with alias bindings (a hardlinked regular file discovered under
  more than one name) resolves path-based ops against its canonical
  binding's path. When that path was removed or replaced out of band
  while an alias binding still names the live object, acting on the
  canonical path would touch the wrong object or fail with ENOENT even
  though the file is reachable under another name.

  resolve_shared_node_path() verifies the caller's canonical path
  against the node's armed backend identity with one getattr, and on
  ENOENT or an identity mismatch tries each retained alias binding the
  same way. The first verified alias replaces the caller's path: the
  failed canonical path is released here and the caller must free the
  returned path with the returned freeid. The verified alias is promoted
  to canonical under f.lock when no walker holds the node's treelock, so
  later ops converge on a live name without re-verification. Bindings
  that verifiably name another object (or nothing) are dropped, the
  unlink equivalent; the node's identity is never re-keyed from any of
  these replies.

  Fast path: a node with no alias history, or without an armed identity,
  returns immediately with *verified_ == false and no extra RPC.

  For getattr the verifying getattr IS the op result: *stbuf_ and *tmo_
  are filled and *verified_ == true tells the caller to skip its own op.

  canon_errno_ is a known-fatal canonical result (open's ENOENT/ESTALE):
  when nonzero the canonical path is not re-verified and only aliases are
  tried. A NULL *path_ with nonzero canon_errno_ (link's source
  re-acquisition) means the caller already released the canonical path:
  the resolver never frees it and hands back an alias path or NULL.
  f.lock NOT held on entry or exit.
*/
static
bool
armed_identity_of(uint64_t nodeid_,
                  dev_t    *dev_,
                  ino_t    *ino_)
{
  bool armed;

  armed = false;
  {
    mutex_lockguard(f.lock);

    node_t *node = get_node(nodeid_);

    /* was_shared is set when an alias binding was ever added and never
       cleared, so it alone identifies every node the alias table can
       contain; the common single-name op pays one bit test, not an
       alias-map scan. */
    if((node != NULL) &&
       node->was_shared &&
       node->is_stat_identity_valid &&
       S_ISREG(node->stat_mode))
      {
        armed = true;
        *dev_ = node->stat_dev;
        *ino_ = node->stat_ino;
      }
  }

  return armed;
}

/*
  Verify that path_ names the backend object identified by (dev_,ino_).
  0 on match, -ENOENT when the name is gone, -ESTALE when it names
  another object, otherwise the getattr error. When the caller runs
  getattr as the op, stbuf_/tmo_ receive the reply so no second RPC is
  needed.
*/
static
int
verify_path_identity(const fuse_req_ctx_t *ctx_,
                     const char           *path_,
                     dev_t                 dev_,
                     ino_t                 ino_,
                     struct stat          *stbuf_,
                     fuse_timeouts_t      *tmo_)
{
  struct stat st = {};
  fuse_timeouts_t tmo{};
  int err;

  err = f.ops.getattr(ctx_,&path_[1],&st,&tmo);
  if(err)
    return err;
  if((st.st_dev != dev_) || (st.st_ino != ino_))
    return -ESTALE;
  if(stbuf_)
    *stbuf_ = st;
  if(tmo_)
    *tmo_ = tmo;
  return 0;
}

/*
  True when no path walker holds a read or write treelock anywhere on
  the parent chain rooted at parentid_. Alias paths carry no kernel
  references, so a concurrent resolver holding read treelocks there can
  make a binding drop the chain's last refcnt; only mutate alias
  bindings when the whole chain is idle. Call with f.lock held: treelock
  state only changes under f.lock, so the check and the caller's
  follow-up mutation are one atomic critical section.
*/
static
bool
chain_idle_locked(uint64_t parentid_)
{
  node_t *node = get_node(parentid_);

  for(; (node != NULL) && (node->nodeid != FUSE_ROOT_ID);
      node = node->parent)
    {
      if(node->treelock != 0)
        return false;
    }

  return true;
}

static
void
drop_stale_binding_locked(uint64_t    nodeid_,
                          uint64_t    parentid_,
                          const char *name_)
{
  node_t *node = get_node(nodeid_);
  bool canonical;

  if(node == NULL)
    return;

  canonical = ((node->parent != NULL) &&
               (node->parent->nodeid == parentid_) &&
               (node->name != NULL) &&
               (strcmp(node->name,name_) == 0));

  if(canonical)
    {
      /* A concurrent resolver may have promoted this very binding to
         canonical between the snapshot and here; dropping a canonical
         binding reparents the node (detach promotes an alias), which
         must not run while a path walker holds the node's treelock.
         Kernel dentries reference the canonical parent chain, so its
         refcnt cannot reach zero under walkers. */
      if(node->treelock != 0)
        return;
    }
  else if(!chain_idle_locked(parentid_))
    {
      /* An alias binding's parent chain has no kernel reference: a
         concurrent resolver verifying this very binding holds read
         treelocks on it. Leave the binding for a later op to drop. */
      return;
    }

  detach_binding_locked(node,parentid_,name_);
}

static
int
resolve_shared_node_path(const fuse_req_ctx_t *ctx_,
                         uint64_t              nodeid_,
                         char                **path_,
                         uint64_t             *freeid_,
                         struct stat          *stbuf_,
                         fuse_timeouts_t      *tmo_,
                         bool                 *verified_,
                         int                   canon_errno_)
{
  std::vector<std::pair<uint64_t,std::string>> aliases;
  dev_t dev;
  ino_t ino;
  int canon_err;
  int rv;

  if(verified_)
    *verified_ = false;

  if(!armed_identity_of(nodeid_,&dev,&ino))
    return 0;

  canon_err = canon_errno_;
  if((canon_err == 0) && (*path_ != NULL))
    {
      canon_err = verify_path_identity(ctx_,*path_,dev,ino,stbuf_,tmo_);
      if(canon_err == 0)
        {
          if(verified_)
            *verified_ = true;
          return 0;
        }
      if((canon_err != -ENOENT) && (canon_err != -ESTALE))
        return canon_err;
    }
  else if(canon_err == 0)
    {
      /* No canonical path in play: nothing verifiable. */
      canon_err = -ENOENT;
    }

  {
    mutex_lockguard(f.lock);

    node_t *node = get_node(nodeid_);

    if(node != NULL)
      f.name_aliases.all_of(node,&aliases);
  }

  /* An identity mismatch means the canonical name now belongs to
     another object; ENOENT is the honest reply for it. */
  rv = ((canon_err == -ESTALE) ? -ENOENT : canon_err);

  for(auto &alias : aliases)
    {
      char *altpath;
      int err;

      err = get_path_name(alias.first,alias.second.c_str(),&altpath);
      if(err)
        {
          /* The alias name or its parent chain is gone; no path locks
             are held after a failed get_path_name. */
          if((err == -ENOENT) || (err == -ESTALE))
            {
              mutex_lockguard(f.lock);
              drop_stale_binding_locked(nodeid_,alias.first,alias.second.c_str());
            }
          continue;
        }

      err = verify_path_identity(ctx_,altpath,dev,ino,stbuf_,tmo_);
      if(err == 0)
        {
          /* Verified live alias. Release the canonical chain first (its
             treelocks include the node itself), then rebind the
             canonical name when no walker holds the node; a deferred
             promotion is retried by a later op. A NULL *path_ means the
             caller already released the canonical path itself. */
          if(*path_ != NULL)
            free_path(nodeid_,*path_);
          *path_   = altpath;
          *freeid_ = alias.first;
          if(verified_)
            *verified_ = true;

          mutex_lockguard(f.lock);

          node_t *node = get_node(nodeid_);

          if((node != NULL) && (node->treelock == 0))
            promote_binding_locked(node,alias.first,alias.second.c_str());

          return 0;
        }

      free_path(alias.first,altpath);

      if((err == -ENOENT) || (err == -ESTALE))
        {
          mutex_lockguard(f.lock);
          drop_stale_binding_locked(nodeid_,alias.first,alias.second.c_str());
        }
    }

  /* No binding names the node's object anymore. Drop the verifiably
     stale canonical binding (the caller's path is released here unless
     the caller already released it; its free_path on the NULL path is a
     no-op) so later lookups of the name re-resolve against the
     backend. */
  if(*path_ != NULL)
    free_path(nodeid_,*path_);
  *path_ = NULL;
  {
    mutex_lockguard(f.lock);

    node_t *node = get_node(nodeid_);

    if((node != NULL) && (node->treelock == 0))
      unhash_name(node);
  }

  return rv;
}

static
void
fuse_lib_forget_multi(fuse_req_t            *req_,
                      struct fuse_in_header *hdr_)
{
  struct fuse_batch_forget_in *arg;
  struct fuse_forget_one      *entry;

  arg   = (fuse_batch_forget_in*)fuse_hdr_arg(hdr_);
  entry = (fuse_forget_one*)PARAM(arg);

  for(uint32_t i = 0; i < arg->count; i++)
    {
      forget_node(entry[i].nodeid,
                  entry[i].nlookup);
    }

  fuse_reply_none(req_);
}


static
void
fuse_lib_getattr(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  uint64_t fh;
  uint64_t freeid;
  bool verified;
  struct stat buf;
  node_t *node;
  fuse_timeouts_t timeouts{};
  const struct fuse_getattr_in *arg;

  arg = (fuse_getattr_in*)fuse_hdr_arg(hdr_);

  fh = 0;
  if(arg->getattr_flags & FUSE_GETATTR_FH)
    fh = arg->fh;

  memset(&buf,0,sizeof(buf));

  err      = 0;
  fusepath = NULL;
  freeid   = hdr_->nodeid;
  verified = false;
  if(fh == 0)
    {
      err = get_path(hdr_->nodeid,&fusepath);
      if(err == -ESTALE) // unlinked but open
        err = 0;
    }

  if(!err && (fusepath != NULL))
    {
      /* A shared node's canonical path may have been removed or
         replaced out of band while an alias binding still names the
         live object; the resolver's verifying getattr doubles as the
         op result when it rebinds. */
      err = resolve_shared_node_path(&req_->ctx,
                                     hdr_->nodeid,
                                     &fusepath,
                                     &freeid,
                                     &buf,
                                     &timeouts,
                                     &verified,
                                     0);
    }

  if(!err)
    {
      if(fusepath != NULL)
        {
          if(!verified)
            err = f.ops.getattr(&req_->ctx,&fusepath[1],&buf,&timeouts);
        }
      else
        {
          err = f.ops.fgetattr(&req_->ctx,fh,&buf,&timeouts);
        }

      free_path(freeid,fusepath);
    }

  if(!err)
    {
      {
        mutex_lockguard(f.lock);
        node = get_node(hdr_->nodeid);
        if(node == NULL)
          {
            fuse_reply_err(req_,ESTALE);
            return;
          }
        update_stat(node,&buf);
      }
      set_stat(hdr_->nodeid,&buf);
      fuse_reply_attr(req_,&buf,timeouts.attr);
    }
  else
    {
      fuse_reply_err(req_,err);
    }
}

static
void
fuse_lib_statx_path(fuse_req_t            *req_,
                    struct fuse_in_header *hdr_,
                    fuse_statx_in         *inarg_)
{
  int err;
  char *fusepath;
  uint64_t freeid;
  struct stat vst = {};
  struct fuse_statx st{};
  fuse_timeouts_t timeouts{};

  err = get_path(hdr_->nodeid,&fusepath);
  if(err == -ESTALE)
    err = 0;
  if(err)
    {
      fuse_reply_err(req_,err);
      return;
    }

  freeid = hdr_->nodeid;
  if(fusepath != NULL)
    {
      /* Verification getattr only when the node is shared and armed;
         the statx itself then runs on the resolved path. */
      err = resolve_shared_node_path(&req_->ctx,
                                     hdr_->nodeid,
                                     &fusepath,
                                     &freeid,
                                     &vst,
                                     NULL,
                                     NULL,
                                     0);
    }

  if(!err && (fusepath != NULL))
    err = f.ops.statx(&req_->ctx,
                      &fusepath[1],
                      inarg_->sx_flags,
                      inarg_->sx_mask,
                      &st,
                      &timeouts);
  else if(!err)
    err = f.ops.statx_fh(&req_->ctx,
                         0,
                         inarg_->sx_flags,
                         inarg_->sx_mask,
                         &st,
                         &timeouts);

  free_path(freeid,fusepath);

  if(err)
    fuse_reply_err(req_,err);
  else
    fuse_reply_statx(req_,0,&st,timeouts.attr);
}

static
void
fuse_lib_statx_fh(fuse_req_t            *req_,
                  struct fuse_in_header *hdr_,
                  fuse_statx_in         *inarg_)
{
  int err;
  struct fuse_statx st{};
  fuse_timeouts_t timeouts{};

  err = f.ops.statx_fh(&req_->ctx,
                       inarg_->fh,
                       inarg_->sx_flags,
                       inarg_->sx_mask,
                       &st,
                       &timeouts);

  if(err)
    fuse_reply_err(req_,err);
  else
    fuse_reply_statx(req_,0,&st,timeouts.attr);
}

static
void
fuse_lib_statx(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  fuse_statx_in *inarg;

  inarg = (fuse_statx_in*)fuse_hdr_arg(hdr_);

  if(inarg->getattr_flags & FUSE_GETATTR_FH)
    fuse_lib_statx_fh(req_,hdr_,inarg);
  else
    fuse_lib_statx_path(req_,hdr_,inarg);
}

static
void
fuse_lib_setattr(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  uint64_t fh;
  uint64_t freeid;
  struct stat stbuf = {};
  char *fusepath;
  int err;
  fuse_timeouts_t timeouts{};
  struct fuse_setattr_in *arg;

  arg = (fuse_setattr_in*)fuse_hdr_arg(hdr_);

  fh = 0;
  if(arg->valid & FATTR_FH)
    fh = arg->fh;

  err      = 0;
  fusepath = NULL;
  freeid   = hdr_->nodeid;
  if(fh == 0)
    {
      err = get_path(hdr_->nodeid,&fusepath);
      if(err == -ESTALE)
        err = 0;
    }

  if(!err && (fusepath != NULL))
    {
      /* Resolve away a removed or replaced canonical path before any
         mutation touches the wrong object. */
      err = resolve_shared_node_path(&req_->ctx,
                                     hdr_->nodeid,
                                     &fusepath,
                                     &freeid,
                                     NULL,
                                     NULL,
                                     NULL,
                                     0);
    }

  if(!err)
    {
      err = 0;
      bool stat_available = false;
      if(!err && (arg->valid & FATTR_MODE))
        {
          err = ((fusepath != NULL) ?
                 f.ops.chmod(&req_->ctx,&fusepath[1],arg->mode,&stbuf,&timeouts) :
                 f.ops.fchmod(&req_->ctx,fh,arg->mode,&stbuf,&timeouts));
          stat_available = !err;
        }

      if(!err && (arg->valid & (FATTR_UID | FATTR_GID)))
        {
          /* Any later mutation invalidates the chmod/FChmod response. */
          stat_available = false;
          uid_t uid = ((arg->valid & FATTR_UID) ? arg->uid : (uid_t)-1);
          gid_t gid = ((arg->valid & FATTR_GID) ? arg->gid : (gid_t)-1);

          err = ((fusepath != NULL) ?
                 f.ops.chown(&req_->ctx,&fusepath[1],uid,gid) :
                 f.ops.fchown(&req_->ctx,fh,uid,gid));
        }

      if(!err && (arg->valid & FATTR_SIZE))
        {
          stat_available = false;
          err = ((fusepath != NULL) ?
                 f.ops.truncate(&req_->ctx,&fusepath[1],arg->size) :
                 f.ops.ftruncate(&req_->ctx,fh,arg->size));
        }

      if(!err && (arg->valid & (FATTR_ATIME | FATTR_MTIME)))
        {
          stat_available = false;
          struct timespec tv[2];

          tv[0].tv_sec = 0;
          tv[1].tv_sec = 0;
          tv[0].tv_nsec = UTIME_OMIT;
          tv[1].tv_nsec = UTIME_OMIT;

          if(arg->valid & FATTR_ATIME_NOW)
            tv[0].tv_nsec = UTIME_NOW;
          else if(arg->valid & FATTR_ATIME)
            tv[0] = (struct timespec){ static_cast<time_t>(arg->atime), static_cast<long>(arg->atimensec) };

          if(arg->valid & FATTR_MTIME_NOW)
            tv[1].tv_nsec = UTIME_NOW;
          else if(arg->valid & FATTR_MTIME)
            tv[1] = (struct timespec){ static_cast<time_t>(arg->mtime), static_cast<long>(arg->mtimensec) };

          err = ((fusepath != NULL) ?
                 f.ops.utimens(&req_->ctx,&fusepath[1],tv) :
                 f.ops.futimens(&req_->ctx,fh,tv));
        }

      if(!err && !stat_available)
        err = ((fusepath != NULL) ?
               f.ops.getattr(&req_->ctx,&fusepath[1],&stbuf,&timeouts) :
               f.ops.fgetattr(&req_->ctx,fh,&stbuf,&timeouts));

      free_path(freeid,fusepath);
    }

  if(!err)
    {
      {
        node_t *node;
        mutex_lockguard(f.lock);

        node = get_node(hdr_->nodeid);
        if(node)
          update_stat(node,&stbuf);
      }

      notify_inval_inode_aliases(stbuf.st_dev,stbuf.st_ino);
      set_stat(hdr_->nodeid,&stbuf);
      fuse_reply_attr(req_,&stbuf,timeouts.attr);
    }
  else
    {
      fuse_reply_err(req_,err);
    }
}

static
void
fuse_lib_access(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  uint64_t freeid;
  struct fuse_access_in *arg;

  arg = (fuse_access_in*)fuse_hdr_arg(hdr_);

  err    = get_path(hdr_->nodeid,&fusepath);
  freeid = hdr_->nodeid;
  if(!err && (fusepath != NULL))
    err = resolve_shared_node_path(&req_->ctx,
                                   hdr_->nodeid,
                                   &fusepath,
                                   &freeid,
                                   NULL,
                                   NULL,
                                   NULL,
                                   0);
  if(!err)
    {
      /* The client does not register ops.access. Without a NULL guard the
         first access(2)/faccessat(2) on the mount jumps through a NULL
         pointer and kills the whole mount (unprivileged DoS). Reply
         ENOSYS so the kernel falls back to its own permission check via
         the cached attrs (the mount uses default_permissions). */
      if(f.ops.access)
        err = f.ops.access(&req_->ctx,
                           &fusepath[1],
                           arg->mask);
      else
        err = -ENOSYS;
      free_path(freeid,fusepath);
    }

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_readlink(fuse_req_t            *req_,
                  struct fuse_in_header *hdr_)
{
  ssize_t rv;
  char *fusepath;
  char linkname[PATH_MAX + 1];

  rv = get_path(hdr_->nodeid,&fusepath);
  if(!rv)
    {
      rv = f.ops.readlink(&req_->ctx,
                          &fusepath[1],
                          linkname,
                          sizeof(linkname));
      free_path(hdr_->nodeid,fusepath);
    }

  if(rv >= 0)
    fuse_reply_readlink(req_,linkname,rv);
  else
    fuse_reply_err(req_,rv);
}

static
void
fuse_lib_mknod(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  const char* name;
  struct fuse_entry_param e;
  struct fuse_mknod_in *arg;

  arg  = (fuse_mknod_in*)fuse_hdr_arg(hdr_);
  name = (const char*)PARAM(arg);

  if(req_->conn.proto_minor >= 12)
    req_->ctx.umask = arg->umask;
  else
    name = (char*)arg + FUSE_COMPAT_MKNOD_IN_SIZE;

  err = get_path_name(hdr_->nodeid,name,&fusepath);
  if(!err)
    {
      err = -ENOSYS;
      if(S_ISREG(arg->mode))
        {
          fuse_file_info_t ffi = {};

          ffi.flags = O_CREAT | O_EXCL | O_WRONLY;
          err = f.ops.create(&req_->ctx,
                             &fusepath[1],
                             arg->mode,
                             &ffi);
          if(!err)
            {
              err = lookup_path(req_,hdr_->nodeid,name,fusepath,&e,&ffi);
              f.ops.release(&req_->ctx,
                            &ffi);
            }
        }

      if(err == -ENOSYS)
        {
          err = f.ops.mknod(&req_->ctx,
                            &fusepath[1],
                            arg->mode,
                            arg->rdev);
          if(!err)
            err = lookup_path(req_,hdr_->nodeid,name,fusepath,&e,NULL);
        }

      free_path(hdr_->nodeid,fusepath);
    }

  reply_entry(req_,&e,err);
}

static
void
fuse_lib_mkdir(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  const char *name;
  struct fuse_entry_param e;
  struct fuse_mkdir_in *arg;

  arg  = (fuse_mkdir_in*)fuse_hdr_arg(hdr_);
  name = (const char*)PARAM(arg);
  if(req_->conn.proto_minor >= 12)
    req_->ctx.umask = arg->umask;

  err = get_path_name(hdr_->nodeid,name,&fusepath);
  if(!err)
    {
      err = f.ops.mkdir(&req_->ctx,
                        &fusepath[1],
                        arg->mode);
      if(!err)
        err = lookup_path(req_,hdr_->nodeid,name,fusepath,&e,NULL);
      free_path(hdr_->nodeid,fusepath);
    }

  reply_entry(req_,&e,err);
}

static
void
fuse_lib_unlink(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  const char *name;
  node_t *wnode;
  dev_t dev = 0;
  ino_t ino = 0;
  bool notify = false;

  name = (const char*)PARAM(hdr_);

  err = get_path_wrlock(hdr_->nodeid,name,&fusepath,&wnode);

  if(!err)
    {
      if(node_open(wnode))
        req_->ctx.nodeid = wnode->nodeid;

      err = f.ops.unlink(&req_->ctx,
                         &fusepath[1]);
      if(!err)
        {
          notify = get_stat_identity(wnode,&dev,&ino);
          remove_node(hdr_->nodeid,name);
        }

      free_path_wrlock(hdr_->nodeid,wnode,fusepath);
    }

  if(notify)
    notify_inval_inode_aliases(dev,ino);

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_rmdir(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  const char *name;
  node_t *wnode;

  name = (const char*)PARAM(hdr_);

  err = get_path_wrlock(hdr_->nodeid,name,&fusepath,&wnode);
  if(!err)
    {
      err = f.ops.rmdir(&req_->ctx,
                        &fusepath[1]);
      if(!err)
        remove_node(hdr_->nodeid,name);
      free_path_wrlock(hdr_->nodeid,wnode,fusepath);
    }

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_symlink(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  int rv;
  char *fusepath;
  const char *name;
  const char *linkname;
  struct fuse_entry_param e = {};

  name     = (const char*)fuse_hdr_arg(hdr_);
  linkname = (name + strlen(name) + 1);

  rv = get_path_name(hdr_->nodeid,name,&fusepath);
  if(rv == 0)
    {
      rv = f.ops.symlink(&req_->ctx,
                         linkname,
                         &fusepath[1],
                         &e.attr,
                         &e.timeout);
      if(rv == 0)
        rv = set_path_info(hdr_->nodeid,name,&e);
      free_path(hdr_->nodeid,fusepath);
    }

  reply_entry(req_,&e,rv);
}

static
void
fuse_lib_rename(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  int err;
  char *oldpath;
  char *newpath;
  const char *oldname;
  const char *newname;
  node_t *wnode1;
  node_t *wnode2;
  struct fuse_rename_in *arg;
  dev_t dev1 = 0;
  dev_t dev2 = 0;
  ino_t ino1 = 0;
  ino_t ino2 = 0;
  bool renamed = false;
  bool notify1 = false;
  bool notify2 = false;

  arg     = (fuse_rename_in*)fuse_hdr_arg(hdr_);
  oldname = (const char*)PARAM(arg);
  newname = (oldname + strlen(oldname) + 1);

  err = get_path2(hdr_->nodeid,
                  oldname,
                  arg->newdir,
                  newname,
                  &oldpath,
                  &newpath,
                  &wnode1,
                  &wnode2);

  if(!err)
    {
      err = f.ops.rename(&req_->ctx,
                         &oldpath[1],
                         &newpath[1]);
      renamed = !err;
      if(!err)
        {
          notify1 = get_stat_identity(wnode1,&dev1,&ino1);
          notify2 = get_stat_identity(wnode2,&dev2,&ino2);
          err = rename_node(hdr_->nodeid,oldname,arg->newdir,newname);
        }

      free_path2(hdr_->nodeid,arg->newdir,wnode1,wnode2,oldpath,newpath);
    }

  if(renamed)
    {
      if(notify1)
        notify_inval_inode_aliases(dev1,ino1);
      if(notify2 && (!notify1 || (dev1 != dev2) || (ino1 != ino2)))
        notify_inval_inode_aliases(dev2,ino2);
    }

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_rename2(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  int err;
  char *oldpath;
  char *newpath;
  const char *oldname;
  const char *newname;
  node_t *wnode1;
  node_t *wnode2;
  struct fuse_rename2_in *arg;
  uint32_t flags;
  dev_t dev1 = 0;
  dev_t dev2 = 0;
  ino_t ino1 = 0;
  ino_t ino2 = 0;
  bool renamed = false;
  bool notify1 = false;
  bool notify2 = false;

  if(f.ops.rename2 == NULL)
    {
      fuse_reply_err(req_,ENOSYS);
      return;
    }
  arg     = (fuse_rename2_in*)fuse_hdr_arg(hdr_);
  flags   = arg->flags;
  oldname = (const char*)PARAM(arg);
  newname = (oldname + strlen(oldname) + 1);

  err = get_path2(hdr_->nodeid,
                  oldname,
                  arg->newdir,
                  newname,
                  &oldpath,
                  &newpath,
                  &wnode1,
                  &wnode2);

  if(!err)
    {
      err = f.ops.rename2(&req_->ctx,
                          &oldpath[1],
                          &newpath[1],
                          (int)flags);
      renamed = !err;
      if(!err)
        {
          notify1 = get_stat_identity(wnode1,&dev1,&ino1);
          notify2 = get_stat_identity(wnode2,&dev2,&ino2);
          if((flags & RENAME_EXCHANGE) != 0)
            err = rename_exchange_node(hdr_->nodeid,oldname,
                                       arg->newdir,newname);
          else
            err = rename_node(hdr_->nodeid,oldname,arg->newdir,newname);
        }
      free_path2(hdr_->nodeid,arg->newdir,wnode1,wnode2,oldpath,newpath);
    }

  if(renamed)
    {
      if(notify1)
        notify_inval_inode_aliases(dev1,ino1);
      if(notify2 && (!notify1 || (dev1 != dev2) || (ino1 != ino2)))
        notify_inval_inode_aliases(dev2,ino2);
    }

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_retrieve_reply(fuse_req_t *req_,
                        void       *cookie_,
                        uint64_t    ino_,
                        off_t       offset_)
{

}

/*
  Acquire (oldpath,newpath) for LINK: build both paths atomically, then
  verify the source path still names the source node's armed identity.
  A removed or replaced canonical source is resolved through the
  shared-node resolver (which rebinds a verified alias as canonical) and
  both paths are re-acquired once from the rebinding. Returns 0 with
  both paths acquired, or an error with nothing held.
*/
static
int
link_acquire_paths(const fuse_req_ctx_t *ctx_,
                   uint64_t              oldnodeid_,
                   uint64_t              newdirid_,
                   const char           *newname_,
                   char                **oldpath_,
                   char                **newpath_)
{
  dev_t dev;
  ino_t ino;
  int rv;

  rv = get_path2(oldnodeid_,NULL,newdirid_,newname_,
                 oldpath_,newpath_,NULL,NULL);
  if(rv)
    return rv;

  if(!armed_identity_of(oldnodeid_,&dev,&ino))
    return 0;

  rv = verify_path_identity(ctx_,*oldpath_,dev,ino,NULL,NULL);
  if((rv != -ENOENT) && (rv != -ESTALE))
    {
      /* Verified, or an unrelated getattr error: proceed on the
         acquired pair; the link op itself reports backend errors. */
      return 0;
    }

  free_path2(oldnodeid_,newdirid_,NULL,NULL,*oldpath_,*newpath_);
  *oldpath_ = NULL;
  *newpath_ = NULL;

  {
    uint64_t freeid;
    bool verified;

    freeid   = oldnodeid_;
    verified = false;
    rv = resolve_shared_node_path(ctx_,oldnodeid_,oldpath_,&freeid,
                                  NULL,NULL,&verified,rv);
    free_path(freeid,*oldpath_);
    *oldpath_ = NULL;

    if((rv == 0) && verified)
      {
        rv = get_path2(oldnodeid_,NULL,newdirid_,newname_,
                       oldpath_,newpath_,NULL,NULL);
        if(rv == 0)
          {
            /* The rebind may have been deferred while a walker held the
               node: the re-acquired source is the node's current
               canonical, which can still be the stale name. Never link
               through a path that no longer verifies. */
            dev_t rdev;
            ino_t rino;
            int verr;

            if(armed_identity_of(oldnodeid_,&rdev,&rino))
              verr = verify_path_identity(ctx_,*oldpath_,rdev,rino,NULL,NULL);
            else
              verr = -ESTALE;

            if(verr != 0)
              {
                free_path2(oldnodeid_,newdirid_,NULL,NULL,*oldpath_,*newpath_);
                *oldpath_ = NULL;
                *newpath_ = NULL;
                rv = verr;
              }
          }
      }
    else if(rv == 0)
      {
        rv = -ENOENT;
      }
  }

  return rv;
}

static
void
fuse_lib_link(fuse_req_t            *req_,
              struct fuse_in_header *hdr_)
{
  int rv;
  char *oldpath;
  char *newpath;
  const char *newname;
  struct fuse_link_in *arg;
  struct fuse_entry_param e = {};
  bool linked = false;

  arg     = (fuse_link_in*)fuse_hdr_arg(hdr_);
  newname = (const char*)PARAM(arg);

  rv = link_acquire_paths(&req_->ctx,
                          arg->oldnodeid,
                          hdr_->nodeid,
                          newname,
                          &oldpath,
                          &newpath);
  if(!rv)
    {
      rv = f.ops.link(&req_->ctx,
                      &oldpath[1],
                      &newpath[1],
                      &e.attr,
                      &e.timeout);
      linked = (rv == 0);
      if(rv == 0)
        rv = set_path_info(hdr_->nodeid,newname,&e);
      free_path2(arg->oldnodeid,hdr_->nodeid,NULL,NULL,oldpath,newpath);
    }

  if(linked)
    notify_inval_inode_aliases(e.attr.st_dev,e.attr.st_ino);

  reply_entry(req_,&e,rv);
}

static
void
fuse_do_release(fuse_req_ctx_t   *req_ctx_,
                uint64_t          ino_,
                fuse_file_info_t *ffi_)
{
  f.ops.release(req_ctx_,
                ffi_);

  mutex_lockguard(f.lock);
  {
    node_t *node;

    node = get_node(ino_);
    if(node)
      {
        assert(node->open_count > 0);
        node->open_count--;
        unref_node_if_unused(node);
      }
  }
}

/*
  CREATE/TMPFILE carry no kernel nodeid for the new entry: the reply
  creates it. The provisional block below only mints a detached
  placeholder nodeid for the client callback (and req.ctx). The real
  entry translation happens in lookup_path -> set_path_info, which
  binds the created name onto the shared node of an existing hardlink
  when the created object's (dev,ino) is already represented - one
  nodeid and one kernel page cache for every name of the file - and
  otherwise allocates a fresh bound node.
*/
static
void
fuse_lib_create(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  const char *name;
  uint64_t new_nodeid;
  fuse_file_info_t ffi = {};
  struct fuse_entry_param e;
  struct fuse_create_in *arg;

  arg  = (fuse_create_in*)fuse_hdr_arg(hdr_);
  name = (const char*)PARAM(arg);

  ffi.flags = arg->flags;

  if(req_->conn.proto_minor >= 12)
    req_->ctx.umask = arg->umask;
  else
    name = ((char*)arg + sizeof(struct fuse_open_in));

  // Mint a detached placeholder nodeid so the create callback (and
  // req.ctx) have a nodeid before the entry exists. It is dropped once
  // the operation settles; the entry translation in lookup_path binds
  // the real node.
  {
    node_t *node;

    mutex_lock(f.lock);
    node = fresh_node_locked(false);
    if(node != NULL)
      {
        inc_nlookup(node);
        hash_id(node);
      }
    mutex_unlock(f.lock);
    if(node == NULL)
      {
        fuse_reply_err(req_,ENOMEM);
        return;
      }

    new_nodeid = node->nodeid;
    req_->ctx.nodeid = new_nodeid;
  }

  err = get_path_name(hdr_->nodeid,name,&fusepath);
  if(!err)
    {
      err = f.ops.create(&req_->ctx,
                         &fusepath[1],
                         arg->mode,
                         &ffi);
      if(!err)
        {
          err = lookup_path(req_,hdr_->nodeid,name,fusepath,&e,&ffi,false);
          if(err)
            {
              f.ops.release(&req_->ctx,&ffi);
            }
          else if(!S_ISREG(e.attr.st_mode))
            {
              err = -EIO;
              f.ops.release(&req_->ctx,&ffi);
              forget_node(e.ino,1);
            }
        }
    }

  if(!err)
    {
      mutex_lock(f.lock);
      node_t *node = get_node(e.ino);
      if(node)
        {
          if(remember_nodes())
            remember_node(node);
          node->open_count++;
        }
      mutex_unlock(f.lock);

      if(f.ops.rebind_nodeid && (ffi.fh != 0))
        {
          int rb = f.ops.rebind_nodeid(&req_->ctx,ffi.fh,e.ino);

          if(rb != 0)
            {
              /* Unreachable with the shipped client (the callback is a
                 plain nodeid store). Defensive: the kernel never saw
                 the nodeid, so undo the create cleanly before the
                 error reply. */
              fuse_do_release(&req_->ctx,e.ino,&ffi);
              forget_node(e.ino,1);
              if(f.ops.unlink != NULL)
                (void)f.ops.unlink(&req_->ctx,&fusepath[1]);
              fuse_reply_err(req_,rb);
              forget_node(new_nodeid,1);
              free_path(hdr_->nodeid,fusepath);
              return;
            }
        }

      if(fuse_reply_create(req_,&e,&ffi) == -ENOENT)
        {
          /* The open syscall was interrupted,so it
             must be cancelled */
          fuse_do_release(&req_->ctx,e.ino,&ffi);
          forget_node(e.ino,1);
        }
    }
  else
    {
      fuse_reply_err(req_,err);
    }

  forget_node(new_nodeid,1);
  free_path(hdr_->nodeid,fusepath);
}

static
void
open_auto_cache(fuse_req_ctx_t   *req_ctx_,
                uint64_t          ino,
                const char       *path,
                fuse_file_info_t *fi)
{
  node_t *node;
  fuse_timeouts_t timeouts{};

  mutex_lock(f.lock);

  node = get_node(ino);
  if(not node)
    {
      mutex_unlock(f.lock);
      return;
    }

  {
    int err;
    struct stat stbuf;

    mutex_unlock(f.lock);
    err = f.ops.fgetattr(req_ctx_,
                         fi->fh,
                         &stbuf,
                         &timeouts);
    mutex_lock(f.lock);

    if(!err)
      {
        const uint32_t new_hash = stat_hash(&stbuf);

        if(node->is_stat_cache_valid && (node->stat_hash == new_hash))
          fi->keep_cache = 1;

        node->stat_hash = new_hash;
        node->is_stat_cache_valid = 1;
        refresh_stat_identity(node,&stbuf);
      }
    else
      {
        node->is_stat_cache_valid = 0;
      }
  }

  mutex_unlock(f.lock);
}

static
void
fuse_lib_open(fuse_req_t            *req_,
              struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  uint64_t freeid;
  fuse_file_info_t ffi = {};
  struct fuse_open_in *arg;

  arg = (fuse_open_in*)fuse_hdr_arg(hdr_);

  ffi.flags = arg->flags;

  err    = get_path(hdr_->nodeid,&fusepath);
  freeid = hdr_->nodeid;
  if(!err)
    {
      /* Tell the client which backing identity the kernel inode caches
         for this nodeid and whether it must verify by fh: the node's
         canonical path may name one name of a hardlinked file, or may
         have been replaced out of band, and O_TRUNC must never hit an
         unrelated object. The client owns the actual by-fh
         verification and deferred truncation. */
      {
        mutex_lock(f.lock);
        node_t *node = get_node(hdr_->nodeid);

        if((node != NULL) &&
           node->is_stat_identity_valid &&
           S_ISREG(node->stat_mode))
          {
            ffi.expected_dev            = node->stat_dev;
            ffi.expected_ino            = node->stat_ino;
            ffi.expected_identity_valid = 1;
          }
        if((node != NULL) && node->was_shared)
          ffi.verify_shared_identity = 1;
        mutex_unlock(f.lock);
      }

      err = f.ops.open(&req_->ctx,
                       &fusepath[1],
                       &ffi);
      if((err == -ENOENT) || (err == -ESTALE))
        {
          /*
            The canonical path was removed or replaced out of band while
            the node still lives under an alias binding. Resolve through
            the shared-node resolver: it verifies each retained alias
            binding against the node's armed identity and rebinds the
            first verified one as canonical. The by-fh expected identity
            still makes the client verify the reopened fh, so a
            no-longer-matching alternate fails closed instead of
            succeeding on a replacement object.
          */
          bool verified = false;
          int rerr;

          rerr = resolve_shared_node_path(&req_->ctx,
                                          hdr_->nodeid,
                                          &fusepath,
                                          &freeid,
                                          NULL,
                                          NULL,
                                          &verified,
                                          err);
          if(rerr == 0)
            {
              if(verified)
                err = f.ops.open(&req_->ctx,&fusepath[1],&ffi);
              /* Nothing live to retry: keep the original error. */
            }
          else
            {
              err = rerr;
            }
        }

      if(!err)
        {
          if(ffi.auto_cache && (ffi.passthrough == false))
            open_auto_cache(&req_->ctx,hdr_->nodeid,fusepath,&ffi);
        }
    }

  if(!err)
    {
      mutex_lock(f.lock);
      node_t *node = get_node(hdr_->nodeid);
      if(node)
        node->open_count++;
      mutex_unlock(f.lock);
      /* The open syscall was interrupted,so it must be cancelled */
      if(fuse_reply_open(req_,&ffi) == -ENOENT)
        fuse_do_release(&req_->ctx,hdr_->nodeid,&ffi);
    }
  else
    {
      fuse_reply_err(req_,err);
    }

  free_path(freeid,fusepath);
}

static
void
fuse_lib_read(fuse_req_t            *req_,
              struct fuse_in_header *hdr_)
{
  int res;
  fuse_file_info_t ffi = {};
  struct fuse_read_in *arg;
  fuse_msgbuf_t *msgbuf;

  arg = (fuse_read_in*)fuse_hdr_arg(hdr_);
  ffi.fh = arg->fh;
  if(req_->conn.proto_minor >= 9)
    {
      ffi.flags      = arg->flags;
      ffi.lock_owner = arg->lock_owner;
    }

  msgbuf = msgbuf_alloc_page_aligned_local();
  if(msgbuf == NULL)
    {
      fuse_reply_err(req_,ENOMEM);
      return;
    }

  res = f.ops.read(&req_->ctx,
                   &ffi,
                   msgbuf->mem,
                   arg->size,
                   arg->offset);

  if(res >= 0)
    fuse_reply_data(req_,msgbuf->mem,res);
  else
    fuse_reply_err(req_,res);

  msgbuf_free_local(msgbuf);
}

static
void
fuse_lib_write(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  int res;
  char *data;
  fuse_file_info_t ffi = {};
  struct fuse_write_in *arg;

  arg     = (fuse_write_in*)fuse_hdr_arg(hdr_);
  ffi.fh  = arg->fh;
  ffi.writepage = !!(arg->write_flags & 1);
  if(req_->conn.proto_minor < 9)
    {
      data = ((char*)arg) + FUSE_COMPAT_WRITE_IN_SIZE;
    }
  else
    {
      ffi.flags = arg->flags;
      ffi.lock_owner = arg->lock_owner;
      data = (char*)PARAM(arg);
    }

  res = f.ops.write(&req_->ctx,
                    &ffi,
                    data,
                    arg->size,
                    arg->offset);
  if(res >= 0)
    fuse_reply_write(req_,res);
  else
    fuse_reply_err(req_,res);
}

static
void
fuse_lib_fsync(fuse_req_t            *req_,
               struct fuse_in_header *hdr_)
{
  int err;
  int is_datasync;
  struct fuse_fsync_in *arg;

  arg = (fuse_fsync_in*)fuse_hdr_arg(hdr_);

  is_datasync = !!(arg->fsync_flags & FUSE_FSYNC_FDATASYNC);

  err = f.ops.fsync(&req_->ctx,
                    arg->fh,
                    is_datasync);

  fuse_reply_err(req_,err);
}

static
struct fuse_dh*
get_dirhandle(const fuse_file_info_t *llfi,
              fuse_file_info_t       *ffi)
{
  struct fuse_dh *dh = (struct fuse_dh *)(uintptr_t)llfi->fh;

  if(dh == NULL)
    return NULL;

  *ffi = {};

  ffi->fh = dh->fh;

  return dh;
}

static
void
fuse_lib_opendir(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  struct fuse_dh *dh;
  fuse_file_info_t llffi = {};
  fuse_file_info_t ffi = {};
  struct fuse_open_in *arg;

  arg = (fuse_open_in*)fuse_hdr_arg(hdr_);
  llffi.flags = arg->flags;

  dh = (fuse_dh*)calloc(1,sizeof(fuse_dh));
  if(dh == NULL)
    {
      fuse_reply_err(req_,ENOMEM);
      return;
    }

  err = fuse_dirents_init(&dh->d);
  if(err)
    {
      free(dh);
      fuse_reply_err(req_,ENOMEM);
      return;
    }

  mutex_init(dh->lock);

  llffi.fh = (uintptr_t)dh;
  ffi.flags = llffi.flags;

  err = get_path(hdr_->nodeid,&fusepath);
  if(!err)
    {
      err = f.ops.opendir(&req_->ctx,
                          &fusepath[1],
                          &ffi);
      dh->fh = ffi.fh;
      llffi.keep_cache    = ffi.keep_cache;
      llffi.cache_readdir = ffi.cache_readdir;
    }

  if(!err)
    {
      if(fuse_reply_open(req_,&llffi) == -ENOENT)
        {
          /* The opendir syscall was interrupted,so it
             must be cancelled */
          f.ops.releasedir(&req_->ctx,&ffi);

          fuse_dirents_free(&dh->d);
          mutex_destroy(dh->lock);
          free(dh);
        }
    }
  else
    {
      fuse_reply_err(req_,err);
      fuse_dirents_free(&dh->d);
      mutex_destroy(dh->lock);
      free(dh);
    }

  free_path(hdr_->nodeid,fusepath);
}

static
size_t
readdir_buf_size(fuse_dirents_t *d_,
                 size_t          size_,
                 off_t           off_)
{
  if((size_t)off_ >= kv_size(d_->offs))
    return 0;
  if((kv_A(d_->offs,off_) + size_) > kv_size(d_->data))
    return (kv_size(d_->data) - kv_A(d_->offs,off_));
  return size_;
}

static
char*
readdir_buf(fuse_dirents_t *d_,
            off_t           off_)
{
  size_t i;

  i = kv_A(d_->offs,off_);

  return &kv_A(d_->data,i);
}

static
uint64_t
monotonic_ns()
{
  struct timespec ts;

  clock_gettime(CLOCK_MONOTONIC,&ts);

  return ((uint64_t)ts.tv_sec * 1000000000ULL) + (uint64_t)ts.tv_nsec;
}

/*
  Shrink a record's entry or attr validity by the age of its buffer, so a
  linked record is trusted for no longer after the backend stat than a
  LOOKUP reply would be. Returns false once the validity has run out.
  Applied in place: a re-delivered record shrinks again from the already
  shrunk value, which only shortens it.
*/
static
bool
shrink_validity(uint64_t *sec_,
                uint32_t *nsec_,
                uint64_t  age_ns_)
{
  uint64_t total;

  /* ~272 years: effectively unlimited, and sec * 1e9 + nsec cannot
     overflow below it. */
  if(*sec_ >= (1ULL << 33))
    return true;

  total = (*sec_ * 1000000000ULL) + *nsec_;
  if(total <= age_ns_)
    return false;
  total -= age_ns_;
  *sec_  = total / 1000000000ULL;
  *nsec_ = (uint32_t)(total % 1000000000ULL);

  return true;
}

/*
  Link the records of a DELIVERED READDIRPLUS window to lib nodeids
  exactly as a LOOKUP of each name would (translate_entry_locked: one
  lookup reference per linked record, hardlinked names sharing one
  node), so the kernel instantiates each dentry with the record's
  attributes and a following stat needs no LOOKUP. The kernel links
  every record it parses and sends a FORGET for any it then fails to
  link, so lib and kernel lookup counts stay equal;
  unlink_readdirplus_window undoes a window whose reply never reached
  the kernel.

  The kernel record has no device field, so the backend st_dev comes
  from the buffer's sidecar (fuse_dirents_t::devs). With link_ false
  (the buffer may be stale, see fuse_lib_readdir_plus), no sidecar, or a
  record past its validity, records go out unlinked (nodeid 0): the
  kernel serves the name without linking and the first stat of it runs
  a LOOKUP. Every record the kernel will parse is rewritten here, so a
  re-delivered window never carries a nodeid from an earlier delivery;
  "." and ".." keep the 0 the filesystem wrote. The window is owned by
  this request (fuse_dh lock held). Returns true when a record was
  linked.
*/
static
bool
link_readdirplus_window(uint64_t        dirid_,
                        fuse_dirents_t *d_,
                        char           *p_,
                        uint64_t        remaining_,
                        bool            link_,
                        uint64_t        age_ns_)
{
  /* fs/fuse FUSE_NAME_MAX: the kernel stops parsing a reply at a record
     with an empty or longer name or a '/' in it, so nothing after such
     a record may be linked. */
  constexpr uint32_t kKernelNameMax = 1024;
  char name[NAME_MAX + 1];
  bool linked = false;
  bool locked;

  if(kv_size(d_->devs) + 1 != kv_size(d_->offs))
    link_ = false;
  locked = link_;
  if(locked)
    mutex_lock(f.lock);

  while(remaining_ >= FUSE_NAME_OFFSET_DIRENTPLUS)
    {
      fuse_direntplus_t *dp      = (fuse_direntplus_t*)p_;
      const uint64_t     size    = FUSE_DIRENTPLUS_SIZE(dp);
      const char        *n       = dp->dirent.name;
      const uint32_t     namelen = dp->dirent.namelen;
      node_t            *node    = NULL;

      if(size > remaining_)
        break;
      p_         += size;
      remaining_ -= size;

      if((namelen == 0) ||
         (namelen > kKernelNameMax) ||
         (memchr(n,'/',namelen) != NULL))
        link_ = false;
      if((namelen == 1) && (n[0] == '.'))
        continue;
      if((namelen == 2) && (n[0] == '.') && (n[1] == '.'))
        continue;

      if(link_ &&
         (dp->attr.ino != 0) &&
         (namelen <= NAME_MAX) &&
         (dp->dirent.off >= 1) &&
         (dp->dirent.off <= kv_size(d_->devs)) &&
         (memchr(n,'\0',namelen) == NULL) &&
         shrink_validity(&dp->entry.entry_valid,
                         &dp->entry.entry_valid_nsec,
                         age_ns_) &&
         shrink_validity(&dp->entry.attr_valid,
                         &dp->entry.attr_valid_nsec,
                         age_ns_))
        {
          struct stat st = {};

          /* What translate_entry_locked consumes: the identity, the file
             type and the auto_cache fingerprint fields (stat_hash). */
          st.st_dev          = (dev_t)kv_A(d_->devs,dp->dirent.off - 1);
          st.st_ino          = dp->attr.ino;
          st.st_mode         = dp->attr.mode;
          st.st_size         = dp->attr.size;
          st.st_mtim.tv_sec  = dp->attr.mtime;
          st.st_mtim.tv_nsec = dp->attr.mtimensec;
          st.st_ctim.tv_sec  = dp->attr.ctime;
          st.st_ctim.tv_nsec = dp->attr.ctimensec;
          memcpy(name,n,namelen);
          name[namelen] = '\0';
          node = translate_entry_locked(dirid_,name,&st,true);
        }

      if(node == NULL)
        {
          dp->entry.nodeid     = 0;
          dp->entry.generation = 0;
          continue;
        }

      dp->entry.nodeid     = node->nodeid;
      dp->entry.generation = ((node->nodeid == FUSE_ROOT_ID) ?
                              0 : f.nodeid_gen.generation);
      /* set_stat's overrides, as a LOOKUP reply carries them. */
      if(fuse_cfg.valid_uid())
        dp->attr.uid = fuse_cfg.uid;
      if(fuse_cfg.valid_gid())
        dp->attr.gid = fuse_cfg.gid;
      if(fuse_cfg.valid_umask())
        dp->attr.mode = (dp->attr.mode & S_IFMT) | (0777 & ~fuse_cfg.umask);
      linked = true;
    }

  if(locked)
    mutex_unlock(f.lock);

  return linked;
}

/*
  Undo link_readdirplus_window for a window whose reply never reached the
  kernel: return each linked record's lookup reference and zero it.
*/
static
void
unlink_readdirplus_window(char     *p_,
                          uint64_t  remaining_)
{
  while(remaining_ >= FUSE_NAME_OFFSET_DIRENTPLUS)
    {
      fuse_direntplus_t *dp   = (fuse_direntplus_t*)p_;
      const uint64_t     size = FUSE_DIRENTPLUS_SIZE(dp);

      if(size > remaining_)
        break;
      p_         += size;
      remaining_ -= size;

      if(dp->entry.nodeid == 0)
        continue;
      forget_node(dp->entry.nodeid,1);
      dp->entry.nodeid     = 0;
      dp->entry.generation = 0;
    }
}

static
void
fuse_lib_readdir(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  int rv;
  size_t size;
  fuse_dirents_t *d;
  struct fuse_dh *dh;
  fuse_file_info_t ffi = {};
  fuse_file_info_t llffi = {};
  struct fuse_read_in *arg;

  arg      = (fuse_read_in*)fuse_hdr_arg(hdr_);
  size     = arg->size;
  llffi.fh = arg->fh;

  dh = get_dirhandle(&llffi,&ffi);
  if(not dh)
    {
      fuse_reply_err(req_,EBADF);
      return;
    }

  d = &dh->d;

  mutex_lockguard(dh->lock);

  rv = 0;
  const bool refill_taken =
    ((arg->offset == 0) || (kv_size(d->data) == 0) || dh->records_are_plus);
  if(refill_taken)
    {
      // CT-003 / PR-006: a refill at offset 0 (rewinddir/seekdir(0)) must
      // start from a clean buffer, otherwise fuse_dirents_add appends a full
      // second copy and the kernel's cookie walk (offs[]) serves every entry
      // twice and grows the buffer per rewind. A format change likewise
      // requires a freshly encoded buffer.
      fuse_dirents_reset(d);
      rv = f.ops.readdir(&req_->ctx,
                         &ffi,
                         d);
    }

  if(rv)
    {
      fuse_reply_err(req_,rv);
      return;
    }

  size = readdir_buf_size(d,size,arg->offset);

  if(refill_taken)
    dh->records_are_plus = (hdr_->opcode == FUSE_READDIRPLUS);

  if(size == 0)
    fuse_reply_buf(req_,NULL,0);
  else
    fuse_reply_buf(req_,
                   readdir_buf(d,arg->offset),
                   size);
}

static
void
fuse_lib_readdir_plus(fuse_req_t            *req_,
                      struct fuse_in_header *hdr_)
{
  int rv;
  size_t size;
  fuse_dirents_t *d;
  struct fuse_dh *dh;
  fuse_file_info_t ffi = {};
  fuse_file_info_t llffi = {};
  struct fuse_read_in *arg;
  char *buf;
  bool linked;

  arg      = (fuse_read_in*)fuse_hdr_arg(hdr_);
  size     = arg->size;
  llffi.fh = arg->fh;

  dh = get_dirhandle(&llffi,&ffi);
  if(not dh)
    {
      fuse_reply_err(req_,EBADF);
      return;
    }

  d = &dh->d;

  mutex_lockguard(dh->lock);

  rv = 0;
  const bool refill_taken =
    ((arg->offset == 0) || (kv_size(d->data) == 0) || !dh->records_are_plus);
  if(refill_taken)
    {
      // CT-003 / PR-006: same reset as fuse_lib_readdir (see above), including
      // the matching requirement for one unambiguous cached record encoding.
      fuse_dirents_reset(d);
      dh->fill_epoch = fuse_mutation_epoch();
      dh->fill_ns    = monotonic_ns();
      rv = f.ops.readdir_plus(&req_->ctx,
                              &ffi,
                              d);
      if(!rv)
        dh->records_are_plus = (hdr_->opcode == FUSE_READDIRPLUS);
    }

  if(rv)
    {
      fuse_reply_err(req_,rv);
      return;
    }

  size = readdir_buf_size(d,size,arg->offset);
  if(size == 0)
    {
      fuse_reply_buf(req_,NULL,0);
      return;
    }

  /*
    Link at DELIVERY time (link_readdirplus_window). A buffer filled
    before the reply of a request that may have changed a binding or an
    attribute goes out unlinked: this READDIRPLUS was sent after that
    change, so the kernel would accept the buffer's stale attributes.
    Namespace changes in this directory cannot race the request (the
    kernel holds the directory lock across it). A change whose reply is
    sent after the check either reaches the kernel first and advances
    the inode's attr_version past this request's snapshot, so the kernel
    discards our attributes, or reaches it after ours and updates them.
  */
  buf    = readdir_buf(d,arg->offset);
  linked = link_readdirplus_window(hdr_->nodeid,
                                   d,
                                   buf,
                                   size,
                                   (fuse_mutation_epoch() == dh->fill_epoch),
                                   monotonic_ns() - dh->fill_ns);
  if((fuse_reply_buf(req_,buf,size) != 0) && linked)
    unlink_readdirplus_window(buf,size);
}

static
void
fuse_lib_releasedir(fuse_req_t            *req_,
                    struct fuse_in_header *hdr_)
{
  struct fuse_dh *dh;
  fuse_file_info_t ffi = {};
  fuse_file_info_t llffi = {};
  struct fuse_release_in *arg;

  arg = (fuse_release_in*)fuse_hdr_arg(hdr_);
  llffi.fh    = arg->fh;
  llffi.flags = arg->flags;

  dh = get_dirhandle(&llffi,&ffi);
  if(not dh)
    {
      fuse_reply_err(req_,EBADF);
      return;
    }

  f.ops.releasedir(&req_->ctx,
                   &ffi);

  /* Done to keep race condition between last readdir reply and the unlock */
  mutex_lock(dh->lock);
  mutex_unlock(dh->lock);
  mutex_destroy(dh->lock);
  fuse_dirents_free(&dh->d);
  free(dh);
  fuse_reply_err(req_,0);
}

static
void
fuse_lib_fsyncdir(fuse_req_t            *req_,
                  struct fuse_in_header *hdr_)
{
  int err;
  int is_datasync;
  fuse_dh *dh;
  fuse_file_info_t ffi = {};
  fuse_file_info_t llffi = {};
  struct fuse_fsync_in *arg;

  arg         = (fuse_fsync_in*)fuse_hdr_arg(hdr_);
  is_datasync = !!(arg->fsync_flags & FUSE_FSYNC_FDATASYNC);
  llffi.fh    = arg->fh;

  dh = get_dirhandle(&llffi,&ffi);
  if(not dh)
    {
      fuse_reply_err(req_,EBADF);
      return;
    }

  err = f.ops.fsyncdir(&req_->ctx,
                       &ffi,
                       is_datasync);

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_statfs(fuse_req_t            *req_,
                struct fuse_in_header *hdr_)
{
  int err = 0;
  char *fusepath;
  struct statvfs buf = {};

  fusepath = NULL;
  if(hdr_->nodeid)
    err = get_path(hdr_->nodeid,&fusepath);

  if(!err)
    {
      err = f.ops.statfs(&req_->ctx,
                         fusepath ? &fusepath[1] : "",
                         &buf);
      free_path(hdr_->nodeid,fusepath);
    }

  if(!err)
    fuse_reply_statfs(req_,&buf);
  else
    fuse_reply_err(req_,err);
}

static
void
fuse_lib_setxattr(fuse_req_t            *req_,
                  struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  uint64_t freeid;
  const char *name;
  const char *value;
  struct fuse_setxattr_in *arg;

  arg = (fuse_setxattr_in*)fuse_hdr_arg(hdr_);
  if((req_->conn.capable & FUSE_SETXATTR_EXT) &&
     (req_->conn.want & FUSE_SETXATTR_EXT))
    name = (const char*)PARAM(arg);
  else
    name = (((char*)arg) + FUSE_COMPAT_SETXATTR_IN_SIZE);

  value = (name + strlen(name) + 1);

  err    = get_path(hdr_->nodeid,&fusepath);
  freeid = hdr_->nodeid;
  if(!err && (fusepath != NULL))
    err = resolve_shared_node_path(&req_->ctx,
                                   hdr_->nodeid,
                                   &fusepath,
                                   &freeid,
                                   NULL,
                                   NULL,
                                   NULL,
                                   0);
  if(!err)
    {
      err = f.ops.setxattr(&req_->ctx,
                           &fusepath[1],
                           name,
                           value,
                           arg->size,
                           arg->flags);
      free_path(freeid,fusepath);
    }

  fuse_reply_err(req_,err);
}

static
int
common_getxattr(fuse_req_t *req_,
                uint64_t    ino,
                const char *name,
                char       *value,
                size_t      size)
{
  int err;
  char *fusepath;
  uint64_t freeid;

  if((f.ops.getxattr_local != NULL) && f.ops.getxattr_local(name,&err))
    return err;

  err    = get_path(ino,&fusepath);
  freeid = ino;
  if(!err && (fusepath != NULL))
    err = resolve_shared_node_path(&req_->ctx,
                                   ino,
                                   &fusepath,
                                   &freeid,
                                   NULL,
                                   NULL,
                                   NULL,
                                   0);
  if(!err)
    {
      err = f.ops.getxattr(&req_->ctx,
                           &fusepath[1],
                           name,
                           value,
                           size);

      free_path(freeid,fusepath);
    }

  return err;
}

static
void
fuse_lib_getxattr(fuse_req_t            *req_,
                  struct fuse_in_header *hdr_)
{
  int res;
  const char* name;
  struct fuse_getxattr_in *arg;

  arg  = (fuse_getxattr_in*)fuse_hdr_arg(hdr_);
  name = (const char*)PARAM(arg);

  if(arg->size)
    {
      char *value = (char*)malloc(arg->size);
      if(value == NULL)
        {
          fuse_reply_err(req_,ENOMEM);
          return;
        }

      res = common_getxattr(req_,hdr_->nodeid,name,value,arg->size);
      if(res > 0)
        fuse_reply_buf(req_,value,res);
      else
        fuse_reply_err(req_,res);
      free(value);
    }
  else
    {
      res = common_getxattr(req_,hdr_->nodeid,name,NULL,0);
      if(res >= 0)
        fuse_reply_xattr(req_,res);
      else
        fuse_reply_err(req_,res);
    }
}

static
int
common_listxattr(fuse_req_t *req_,
                 uint64_t    ino,
                 char       *list,
                 size_t      size)
{
  int err;
  char *fusepath;
  uint64_t freeid;

  err    = get_path(ino,&fusepath);
  freeid = ino;
  if(!err && (fusepath != NULL))
    err = resolve_shared_node_path(&req_->ctx,
                                   ino,
                                   &fusepath,
                                   &freeid,
                                   NULL,
                                   NULL,
                                   NULL,
                                   0);
  if(!err)
    {
      err = f.ops.listxattr(&req_->ctx,
                            &fusepath[1],
                            list,
                            size);
      free_path(freeid,fusepath);
    }

  return err;
}

static
void
fuse_lib_listxattr(fuse_req_t            *req_,
                   struct fuse_in_header *hdr_)
{
  int res;
  struct fuse_getxattr_in *arg;

  arg = (fuse_getxattr_in*)fuse_hdr_arg(hdr_);

  if(arg->size)
    {
      char *list = (char*)malloc(arg->size);
      if(list == NULL)
        {
          fuse_reply_err(req_,ENOMEM);
          return;
        }

      res = common_listxattr(req_,hdr_->nodeid,list,arg->size);
      if(res > 0)
        fuse_reply_buf(req_,list,res);
      else
        fuse_reply_err(req_,res);
      free(list);
    }
  else
    {
      res = common_listxattr(req_,hdr_->nodeid,NULL,0);
      if(res >= 0)
        fuse_reply_xattr(req_,res);
      else
        fuse_reply_err(req_,res);
    }
}

static
void
fuse_lib_removexattr(fuse_req_t                  *req_,
                     const struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  uint64_t freeid;
  const char *name;

  name   = (const char*)fuse_hdr_arg(hdr_);
  freeid = hdr_->nodeid;

  err = get_path(hdr_->nodeid,&fusepath);
  if(!err && (fusepath != NULL))
    err = resolve_shared_node_path(&req_->ctx,
                                   hdr_->nodeid,
                                   &fusepath,
                                   &freeid,
                                   NULL,
                                   NULL,
                                   NULL,
                                   0);
  if(!err)
    {
      err = f.ops.removexattr(&req_->ctx,
                              &fusepath[1],
                              name);
      free_path(freeid,fusepath);
    }

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_copy_file_range(fuse_req_t                  *req_,
                         const struct fuse_in_header *hdr_)
{
  ssize_t rv;
  fuse_file_info_t ffi_in = {};
  fuse_file_info_t ffi_out = {};
  const struct fuse_copy_file_range_in *arg;
  struct fuse_copy_file_range_in arg_tmp;

  arg = (fuse_copy_file_range_in*)fuse_hdr_arg(hdr_);
  if(((hdr_->opcode == FUSE_COPY_FILE_RANGE) || (sizeof(size_t) == 4)) &&
     (arg->len > 0xfffff000ULL))
    {
      /* Avoid truncation in the old reply format or 32-bit size_t conversion. */
      arg_tmp = *arg;
      arg_tmp.len = 0xfffff000ULL;
      arg = &arg_tmp;
    }
  ffi_in.fh  = arg->fh_in;
  ffi_out.fh = arg->fh_out;

  rv = f.ops.copy_file_range(&req_->ctx,
                             &ffi_in,
                             arg->off_in,
                             &ffi_out,
                             arg->off_out,
                             arg->len,
                             arg->flags);

  if(rv >= 0)
    {
      if(hdr_->opcode == FUSE_COPY_FILE_RANGE_64)
        fuse_reply_copy_file_range_64(req_,rv);
      else
        fuse_reply_write(req_,rv);
    }
  else
    fuse_reply_err(req_,rv);
}

static
void
fuse_lib_setupmapping(fuse_req_t                  *req_,
                      const struct fuse_in_header *hdr_)
{
  fuse_reply_err(req_,ENOSYS);
}

static
void
fuse_lib_removemapping(fuse_req_t                  *req_,
                       const struct fuse_in_header *hdr_)
{
  fuse_reply_err(req_,ENOSYS);
}

static
void
fuse_lib_syncfs(fuse_req_t                  *req_,
                const struct fuse_in_header *hdr_)
{
  fuse_reply_err(req_,ENOSYS);
}

// name is always '/'
// nodeid is the base directory
static
void
fuse_lib_tmpfile(fuse_req_t                  *req_,
                 const struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  const char *name;
  uint64_t new_nodeid;
  fuse_file_info_t ffi = {};
  struct fuse_entry_param e;
  struct fuse_create_in *arg;

  /* The client does not register ops.tmpfile. Without this guard the
     first open(O_TMPFILE) on the mount jumps through a NULL pointer
     (segfault ip 0) and kills the whole mount - an unprivileged DoS.
     Reply ENOSYS (not EOPNOTSUPP): on ENOSYS the kernel sets
     fc->no_tmpfile and answers EOPNOTSUPP locally for every later
     open(O_TMPFILE), so the failure costs exactly one round trip for
     the lifetime of the connection. A full implementation needs a
     wire opcode + server openat2(O_TMPFILE) + linkat naming;
     documented as unsupported. */
  if(!f.ops.tmpfile)
    {
      fuse_reply_err(req_,ENOSYS);
      return;
    }

  arg  = (fuse_create_in*)fuse_hdr_arg(hdr_);
  name = (const char*)PARAM(arg);

  ffi.flags = arg->flags;

  if(req_->conn.proto_minor >= 12)
    req_->ctx.umask = arg->umask;
  else
    name = (char*)arg + sizeof(struct fuse_open_in);

  // Mint a detached placeholder nodeid so the tmpfile callback (and
  // req.ctx) have a nodeid before the entry exists; the entry
  // translation in lookup_path binds the real node.
  {
    node_t *node;

    mutex_lock(f.lock);
    node = fresh_node_locked(false);
    if(node != NULL)
      {
        inc_nlookup(node);
        hash_id(node);
      }
    mutex_unlock(f.lock);
    if(node == NULL)
      {
        fuse_reply_err(req_,ENOMEM);
        return;
      }

    new_nodeid = node->nodeid;
    req_->ctx.nodeid = new_nodeid;
  }

  err = get_path_name(hdr_->nodeid,name,&fusepath);
  if(!err)
    {
      err = f.ops.tmpfile(&req_->ctx,
                          &fusepath[1],
                          arg->mode,
                          &ffi);
      if(!err)
        {
          err = lookup_path(req_,hdr_->nodeid,name,fusepath,&e,&ffi,false);
          if(err)
            {
              f.ops.release(&req_->ctx,
                            &ffi);
            }
          else if(!S_ISREG(e.attr.st_mode))
            {
              err = -EIO;
              f.ops.release(&req_->ctx,
                            &ffi);
              forget_node(e.ino,1);
            }
        }
    }

  if(!err)
    {
      mutex_lock(f.lock);
      node_t *node = get_node(e.ino);
      if(node)
        {
          if(remember_nodes())
            remember_node(node);
          node->open_count++;
        }
      mutex_unlock(f.lock);

      if(f.ops.rebind_nodeid && (ffi.fh != 0))
        {
          int rb = f.ops.rebind_nodeid(&req_->ctx,ffi.fh,e.ino);

          if(rb != 0)
            {
              /* Unreachable with the shipped client (the callback is a
                 plain nodeid store). Defensive: the kernel never saw
                 the nodeid, so undo the create cleanly before the
                 error reply. */
              fuse_do_release(&req_->ctx,e.ino,&ffi);
              forget_node(e.ino,1);
              fuse_reply_err(req_,rb);
              forget_node(new_nodeid,1);
              free_path(hdr_->nodeid,fusepath);
              return;
            }
        }

      if(fuse_reply_create(req_,&e,&ffi) == -ENOENT)
        {
          /* The open syscall was interrupted,so it
             must be cancelled */
          fuse_do_release(&req_->ctx,e.ino,&ffi);
          forget_node(e.ino,1);
        }
    }
  else
    {
      fuse_reply_err(req_,err);
    }

  forget_node(new_nodeid,1);
  free_path(hdr_->nodeid,fusepath);
}

static
lock_t*
locks_conflict(node_t       *node,
               const lock_t *lock)
{
  lock_t *l;

  for(l = node->locks; l; l = l->next)
    if(l->owner != lock->owner &&
       lock->start <= l->end && l->start <= lock->end &&
       (l->type == F_WRLCK || lock->type == F_WRLCK))
      break;

  return l;
}

static
void
delete_lock(lock_t **lockp)
{
  lock_t *l = *lockp;
  *lockp = l->next;
  free(l);
}

static
void
insert_lock(lock_t **pos,
            lock_t  *lock)
{
  lock->next = *pos;
  *pos       = lock;
}

static
int
locks_insert(node_t *node,
             lock_t *lock)
{
  lock_t **lp;
  lock_t  *newl1 = NULL;
  lock_t  *newl2 = NULL;

  if(lock->type != F_UNLCK || lock->start != 0 || lock->end != OFFSET_MAX)
    {
      newl1 = (lock_t*)malloc(sizeof(lock_t));
      newl2 = (lock_t*)malloc(sizeof(lock_t));

      if(!newl1 || !newl2)
        {
          free(newl1);
          free(newl2);
          return -ENOLCK;
        }
    }

  for(lp = &node->locks; *lp;)
    {
      lock_t *l = *lp;
      if(l->owner != lock->owner)
        goto skip;

      if(lock->type == l->type)
        {
          if(l->end < lock->start - 1)
            goto skip;
          if(lock->end < l->start - 1)
            break;
          if(l->start <= lock->start && lock->end <= l->end)
            goto out;
          if(l->start < lock->start)
            lock->start = l->start;
          if(lock->end < l->end)
            lock->end   = l->end;
          goto delete_lock;
        }
      else
        {
          if(l->end < lock->start)
            goto skip;
          if(lock->end < l->start)
            break;
          if(lock->start <= l->start && l->end <= lock->end)
            goto delete_lock;
          if(l->end <= lock->end)
            {
              l->end = lock->start - 1;
              goto skip;
            }
          if(lock->start <= l->start)
            {
              l->start = lock->end + 1;
              break;
            }
          *newl2       = *l;
          newl2->start = lock->end + 1;
          l->end       = lock->start - 1;
          insert_lock(&l->next,newl2);
          newl2        = NULL;
        }
    skip:
      lp = &l->next;
      continue;

    delete_lock:
      delete_lock(lp);
    }
  if(lock->type != F_UNLCK)
    {
      *newl1 = *lock;
      insert_lock(lp,newl1);
      newl1 = NULL;
    }
 out:
  free(newl1);
  free(newl2);
  return 0;
}

static
void
flock_to_lock(struct flock *flock,
              lock_t  *lock)
{
  memset(lock,0,sizeof(lock_t));
  lock->type = flock->l_type;
  lock->start = flock->l_start;
  lock->end = flock->l_len ? flock->l_start + flock->l_len - 1 : OFFSET_MAX;
  lock->pid = flock->l_pid;
}

static
void
lock_to_flock(lock_t  *lock,
              struct flock *flock)
{
  flock->l_type = lock->type;
  flock->l_start = lock->start;
  flock->l_len = (lock->end == OFFSET_MAX) ? 0 : lock->end - lock->start + 1;
  flock->l_pid = lock->pid;
}

static
int
fuse_flush_common(fuse_req_t       *req_,
                  uint64_t          ino_,
                  fuse_file_info_t *ffi_)
{
  struct flock lock;
  lock_t l;
  int err;
  int errlock;

  memset(&lock,0,sizeof(lock));
  lock.l_type = F_UNLCK;
  lock.l_whence = SEEK_SET;
  err = f.ops.flush(&req_->ctx,
                    ffi_);
  errlock = f.ops.lock(&req_->ctx,
                       ffi_,
                       F_SETLK,
                       &lock);

  if(errlock != -ENOSYS)
    {
      flock_to_lock(&lock,&l);
      l.owner = ffi_->lock_owner;

      {
        mutex_lockguard(f.lock);
        node_t *n = get_node(ino_);
        if(n)
          locks_insert(n,&l);
      }

      /* if op.lock() is defined FLUSH is needed regardless
         of op.flush() */
      if(err == -ENOSYS)
        err = 0;
    }

  return err;
}

static
void
fuse_lib_release(fuse_req_t            *req_,
                 struct fuse_in_header *hdr_)
{
  int err = 0;
  fuse_file_info_t ffi = {};
  struct fuse_release_in *arg;

  arg = (fuse_release_in*)fuse_hdr_arg(hdr_);
  ffi.fh    = arg->fh;
  ffi.flags = arg->flags;
  if(req_->conn.proto_minor >= 8)
    {
      ffi.flush      = !!(arg->release_flags & FUSE_RELEASE_FLUSH);
      ffi.lock_owner = arg->lock_owner;
    }
  else
    {
      ffi.flock_release = 1;
      ffi.lock_owner    = arg->lock_owner;
    }

  if(ffi.flush)
    {
      err = fuse_flush_common(req_,hdr_->nodeid,&ffi);
      if(err == -ENOSYS)
        err = 0;
    }

  fuse_do_release(&req_->ctx,
                  hdr_->nodeid,
                  &ffi);

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_flush(fuse_req_t             *req_,
               struct fuse_in_header *hdr_)
{
  int err;
  fuse_file_info_t ffi = {};
  struct fuse_flush_in *arg;

  arg = (fuse_flush_in*)fuse_hdr_arg(hdr_);

  ffi.fh = arg->fh;
  ffi.flush = 1;
  if(req_->conn.proto_minor >= 7)
    ffi.lock_owner = arg->lock_owner;

  err = fuse_flush_common(req_,hdr_->nodeid,&ffi);

  fuse_reply_err(req_,err);
}

static
int
fuse_lock_common(fuse_req_t       *req_,
                 uint64_t          ino_,
                 fuse_file_info_t *ffi_,
                 struct flock     *lock_,
                 int               cmd_)
{
  int err;

  err = f.ops.lock(&req_->ctx,
                   ffi_,
                   cmd_,
                   lock_);

  return err;
}

static
void
convert_fuse_file_lock(const struct fuse_file_lock *fl,
                       struct flock                *flock)
{
  memset(flock, 0, sizeof(struct flock));
  flock->l_type = fl->type;
  flock->l_whence = SEEK_SET;
  flock->l_start = fl->start;
  if (fl->end == OFFSET_MAX)
    flock->l_len = 0;
  else
    flock->l_len = fl->end - fl->start + 1;
  flock->l_pid = fl->pid;
}

static
void
fuse_lib_getlk(fuse_req_t                  *req_,
               const struct fuse_in_header *hdr_)
{
  int err;
  lock_t lk;
  struct flock flk;
  lock_t *conflict;
  fuse_file_info_t ffi = {};
  const struct fuse_lk_in *arg;

  arg            = (fuse_lk_in*)fuse_hdr_arg(hdr_);
  ffi.fh         = arg->fh;
  ffi.lock_owner = arg->owner;

  convert_fuse_file_lock(&arg->lk,&flk);

  flock_to_lock(&flk,&lk);
  lk.owner = ffi.lock_owner;

  {
    mutex_lockguard(f.lock);
    node_t *n = get_node(hdr_->nodeid);
    conflict = (n ? locks_conflict(n,&lk) : NULL);
    if(conflict)
      lock_to_flock(conflict,&flk);
  }

  if(!conflict)
    err = fuse_lock_common(req_,hdr_->nodeid,&ffi,&flk,F_GETLK);
  else
    err = 0;

  if(!err)
    fuse_reply_lock(req_,&flk);
  else
    fuse_reply_err(req_,err);
}

static
void
fuse_lib_setlk(fuse_req_t        *req_,
               uint64_t          ino,
               fuse_file_info_t *fi,
               struct flock     *lock,
               int               sleep)
{
  int err;

  err = fuse_lock_common(req_,
                         ino,
                         fi,
                         lock,
                         sleep ? F_SETLKW : F_SETLK);
  if(!err)
    {
      lock_t l;

      flock_to_lock(lock,&l);
      l.owner = fi->lock_owner;

      {
        mutex_lockguard(f.lock);
        node_t *n = get_node(ino);
        if(n)
          locks_insert(n,&l);
      }
    }

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_flock(fuse_req_t       *req_,
               uint64_t          ino_,
               fuse_file_info_t *ffi_,
               int               op_)
{
  int err;

  err = f.ops.flock(&req_->ctx,
                    ffi_,
                    op_);

  fuse_reply_err(req_,err);
}

static
void
fuse_lib_bmap(fuse_req_t                  *req_,
              const struct fuse_in_header *hdr_)
{
  int err;
  char *fusepath;
  uint64_t block;
  const struct fuse_bmap_in *arg;

  arg = (fuse_bmap_in*)fuse_hdr_arg(hdr_);
  block = arg->block;

  err = get_path(hdr_->nodeid,&fusepath);
  if(!err)
    {
      err = f.ops.bmap(&req_->ctx,
                       &fusepath[1],
                       arg->blocksize,
                       &block);
      free_path(hdr_->nodeid,fusepath);
    }

  if(!err)
    fuse_reply_bmap(req_,block);
  else
    fuse_reply_err(req_,err);
}

static
void
fuse_lib_ioctl(fuse_req_t                  *req_,
               const struct fuse_in_header *hdr_)
{
  int err;
  char *out_buf = NULL;
  fuse_dh *dh;
  fuse_file_info_t ffi = {};
  fuse_file_info_t llffi = {};
  const void *in_buf;
  uint32_t out_size;
  const struct fuse_ioctl_in *arg;

  arg = (fuse_ioctl_in*)fuse_hdr_arg(hdr_);

  err = -EPERM;
  if(arg->flags & FUSE_IOCTL_UNRESTRICTED)
    goto err;

  if((sizeof(void*) == 4)           &&
     (req_->conn.proto_minor >= 16) &&
     !(arg->flags & FUSE_IOCTL_32BIT))
    {
      req_->ioctl_64bit = 1;
    }

  llffi.fh = arg->fh;
  out_size = arg->out_size;
  in_buf   = (arg->in_size ? PARAM(arg) : NULL);

  if(arg->flags & FUSE_IOCTL_DIR)
    {
      dh = get_dirhandle(&llffi,&ffi);
      if(not dh)
        {
          err = -EBADF;
          goto err;
        }
    }
  else
    {
      ffi = llffi;
    }

  if((arg->in_size > 0) &&
     (out_size > 0)     &&
     (arg->in_size != out_size))
    {
      err = -EINVAL;
      goto err;
    }

  if(out_size)
    {
      err = -ENOMEM;
      out_buf = (char*)malloc(out_size);
      if(!out_buf)
        goto err;
    }

  if(in_buf && out_buf)
    memcpy(out_buf,in_buf,out_size);

  err = f.ops.ioctl(&req_->ctx,
                    &ffi,
                    arg->cmd,
                    (void*)(uintptr_t)arg->arg,
                    arg->flags,
                    out_buf ? out_buf : (void*)in_buf,
                    &out_size);
  if(err < 0)
    goto err;

  fuse_reply_ioctl(req_,err,out_buf,out_size);
  goto out;
 err:
  fuse_reply_err(req_,err);
 out:
  free(out_buf);
}

static
void
fuse_lib_poll(fuse_req_t                  *req_,
              const struct fuse_in_header *hdr_)
{
  int err;
  unsigned revents = 0;
  fuse_file_info_t ffi = {};
  fuse_pollhandle_t *ph = NULL;
  const struct fuse_poll_in *arg;

  arg = (fuse_poll_in*)fuse_hdr_arg(hdr_);
  ffi.fh = arg->fh;

  if(arg->flags & FUSE_POLL_SCHEDULE_NOTIFY)
    {
      ph = (fuse_pollhandle_t*)malloc(sizeof(fuse_pollhandle_t));
      if(ph == NULL)
        {
          fuse_reply_err(req_,ENOMEM);
          return;
        }

      ph->kh = arg->kh;
      ph->se = req_->se;
    }

  err = f.ops.poll(&req_->ctx,
                   &ffi,
                   ph,
                   &revents);

  if(!err)
    fuse_reply_poll(req_,revents);
  else
    fuse_reply_err(req_,err);
}

static
void
fuse_lib_fallocate(fuse_req_t                  *req_,
                   const struct fuse_in_header *hdr_)
{
  int err;
  const struct fuse_fallocate_in *arg;

  arg = (fuse_fallocate_in*)fuse_hdr_arg(hdr_);

  err = f.ops.fallocate(&req_->ctx,
                        arg->fh,
                        arg->mode,
                        arg->offset,
                        arg->length);

  fuse_reply_err(req_,err);
}

static struct fuse_lowlevel_ops fuse_path_ops =
  {
    .access          = fuse_lib_access,
    .bmap            = fuse_lib_bmap,
    .copy_file_range = fuse_lib_copy_file_range,
    .create          = fuse_lib_create,
    .destroy         = fuse_lib_destroy,
    .fallocate       = fuse_lib_fallocate,
    .flock           = fuse_lib_flock,
    .flush           = fuse_lib_flush,
    .forget          = fuse_lib_forget,
    .forget_multi    = fuse_lib_forget_multi,
    .fsync           = fuse_lib_fsync,
    .fsyncdir        = fuse_lib_fsyncdir,
    .getattr         = fuse_lib_getattr,
    .getlk           = fuse_lib_getlk,
    .getxattr        = fuse_lib_getxattr,
    .init            = fuse_lib_init,
    .ioctl           = fuse_lib_ioctl,
    .link            = fuse_lib_link,
    .listxattr       = fuse_lib_listxattr,
    .lookup          = fuse_lib_lookup,
    .lseek           = fuse_lib_lseek,
    .mkdir           = fuse_lib_mkdir,
    .mknod           = fuse_lib_mknod,
    .open            = fuse_lib_open,
    .opendir         = fuse_lib_opendir,
    .poll            = fuse_lib_poll,
    .read            = fuse_lib_read,
    .readdir         = fuse_lib_readdir,
    .readdir_plus    = fuse_lib_readdir_plus,
    .readlink        = fuse_lib_readlink,
    .release         = fuse_lib_release,
    .releasedir      = fuse_lib_releasedir,
    .removemapping   = fuse_lib_removemapping,
    .removexattr     = fuse_lib_removexattr,
    .rename          = fuse_lib_rename,
    .rename2         = fuse_lib_rename2,
    .retrieve_reply  = fuse_lib_retrieve_reply,
    .rmdir           = fuse_lib_rmdir,
    .setattr         = fuse_lib_setattr,
    .setlk           = fuse_lib_setlk,
    .setupmapping    = fuse_lib_setupmapping,
    .setxattr        = fuse_lib_setxattr,
    .statfs          = fuse_lib_statfs,
    .statx           = fuse_lib_statx,
    .symlink         = fuse_lib_symlink,
    .syncfs          = fuse_lib_syncfs,
    .tmpfile         = fuse_lib_tmpfile,
    .unlink          = fuse_lib_unlink,
    .write           = fuse_lib_write,
  };

int
fuse_notify_poll(fuse_pollhandle_t *ph)
{
  return fuse_lowlevel_notify_poll(ph);
}

int
fuse_exited()
{
  return fuse_session_exited(f.se);
}

struct fuse_session*
fuse_get_session()
{
  return f.se;
}

void
fuse_exit()
{
  f.se->exited = 1;
}

static
int
node_table_init(struct node_table *t)
{
  t->size = NODE_TABLE_MIN_SIZE;
  t->array = (node_t **)calloc(1,sizeof(node_t *) * t->size);
  if(t->array == NULL)
    {
      fprintf(stderr,"fuse: memory allocation failed\n");
      return -1;
    }
  t->use = 0;
  t->split = 0;

  return 0;
}

static
void
metrics_log_nodes_info(FILE *file_)
{
  char buf[1024];
  char time_str[64];
  struct tm tm;
  struct timeval tv;
  uint64_t sizeof_node;

  gettimeofday(&tv,NULL);
  localtime_r(&tv.tv_sec,&tm);
  strftime(time_str,sizeof(time_str),"%Y-%m-%dT%H:%M:%S.000%z",&tm);

  sizeof_node = sizeof(node_t);

  snprintf(buf,sizeof(buf),
           "time: %s\n"
           "sizeof(node): %" PRIu64 "\n"
           "node id_table size: %" PRIu64 "\n"
           "node id_table usage: %" PRIu64 "\n"
           "node id_table total allocated memory: %" PRIu64 "\n"
           "node name_table size: %" PRIu64 "\n"
           "node name_table usage: %" PRIu64 "\n"
           "node name_table total allocated memory: %" PRIu64 "\n"
           "msgbuf bufsize: %" PRIu64 "\n"
           "msgbuf allocation count: %" PRIu64 "\n"
           "msgbuf total allocated memory: %" PRIu64 "\n"
           "\n"
           ,
           time_str,
           sizeof_node,
           (uint64_t)f.id_table.size,
           (uint64_t)f.id_table.use,
           (uint64_t)(f.id_table.size * sizeof(node_t*)),
           (uint64_t)f.name_table.size,
           (uint64_t)f.name_table.use,
           (uint64_t)(f.name_table.size * sizeof(node_t*)),
           msgbuf_get_bufsize(),
           msgbuf_alloc_count(),
           msgbuf_alloc_count() * msgbuf_get_bufsize()
           );

  fputs(buf,file_);
}

static
void
metrics_log_nodes_info_to_tmp_dir(struct fuse *f_)
{
  int rv;
  FILE *file;
  char filepath[256];
  struct stat st;
  char const *mode = "a";

  snprintf(filepath,
           sizeof(filepath),
           "/tmp/mergerfs.%d.info",
           getpid());

  rv = lstat(filepath,&st);
  if((rv == 0) && (st.st_size > INFO_FILE_MAX_SIZE))
    mode = "w";

  file = fopen(filepath,mode);
  if(file == NULL)
    return;

  metrics_log_nodes_info(file);

  fclose(file);
}

static
void
fuse_malloc_trim(void)
{
#ifdef __GLIBC__
  malloc_trim(1024 * 1024);
#endif
}

void
fuse_invalidate_all_nodes()
{
  std::vector<std::string> names;

  mutex_lock(f.lock);
  for(size_t i = 0; i < f.id_table.size; i++)
    {
      node_t *node;

      for(node = f.id_table.array[i]; node != NULL; node = node->id_next)
        {
          if(node->nodeid == FUSE_ROOT_ID)
            continue;
          if(node->name == NULL)
            continue;
          if(node->parent == NULL)
            continue;
          if(node->parent->nodeid != FUSE_ROOT_ID)
            continue;

          names.emplace_back(node->name);
        }
    }
  mutex_unlock(f.lock);

  SysLog::info("invalidating {} file entries",
               names.size());
  for(auto &name : names)
    {
      fuse_lowlevel_notify_inval_entry(f.se,
                                       FUSE_ROOT_ID,
                                       name.c_str(),
                                       name.size());
    }
}

void
fuse_gc()
{
  SysLog::info("running thorough garbage collection");
  node_clear();
  msgbuf_clear();
  fuse_malloc_trim();
}

void
fuse_gc1()
{
  SysLog::info("running basic garbage collection");
  node_gc();
  msgbuf_gc();
  fuse_malloc_trim();
}

void
fuse_populate_maintenance_thread(struct fuse *f_)
{
  MaintenanceThread::push_job([](u64 count_)
  {
    if((count_ % 15) == 0)
      fuse_gc1();
  });

  MaintenanceThread::push_job([=](u64 count_)
  {
    if(fuse_cfg.debug)
      metrics_log_nodes_info_to_tmp_dir(f_);
  });
}

struct fuse*
fuse_new(int                           fd_,
         size_t                        bufsize_,
         struct fuse_args             *args,
         const struct fuse_operations *ops_)
{
  node_t *root;
  struct fuse_lowlevel_ops llop = fuse_path_ops;

  f.ops = *ops_;

  /* Oh f**k,this is ugly! */
  if(!f.ops.lock)
    {
      llop.getlk = NULL;
      llop.setlk = NULL;
    }

  f.se = fuse_lowlevel_new_common(args,&llop,sizeof(llop));
  if(f.se == NULL)
    goto out_free_fs;

  /* Inlined channel fields - direct assignment */
  f.se->fd = fd_;
  f.se->bufsize = bufsize_;

  /* Trace topmost layer by default */
  srand(time(NULL));
  f.nodeid_gen.nodeid = FUSE_ROOT_ID;
  f.nodeid_gen.generation = rand64();
  if(node_table_init(&f.name_table) == -1)
    goto out_free_session;

  if(node_table_init(&f.id_table) == -1)
    goto out_free_name_table;

  mutex_init(f.lock);

  root = node_alloc();
  if(root == NULL)
    {
      fprintf(stderr,"mergerfs: root node alloc failed\n");
      goto out_free_id_table;
    }

  root->name = xstrdup("/");

  root->parent = NULL;
  root->nodeid = FUSE_ROOT_ID;
  inc_nlookup(root);
  hash_id(root);

  return &f;

 out_free_id_table:
  free(f.id_table.array);
 out_free_name_table:
  free(f.name_table.array);
 out_free_session:
  fuse_session_destroy(f.se);
 out_free_fs:
  /* Horrible compatibility hack to stop the destructor from being
     called on the filesystem without init being called first */
  f.ops.destroy = NULL;

  return NULL;
}

void
fuse_destroy(struct fuse *)
{
  size_t i;

  f.stat_identity_index.clear();
  f.name_aliases.clear();
  for(i = 0; i < f.id_table.size; i++)
    {
      node_t *node;
      node_t *next;

      for(node = f.id_table.array[i]; node != NULL; node = next)
        {
          next = node->id_next;
          free_node(node);
          f.id_table.use--;
        }
    }

  free(f.id_table.array);
  free(f.name_table.array);
  mutex_destroy(f.lock);
  fuse_session_destroy(f.se);
}

int
fuse_passthrough_open(const int fd_)
{
  int rv;
  int dev_fuse_fd;
  struct fuse_backing_map bm = {};

  dev_fuse_fd = f.se->fd;
  bm.fd       = fd_;

  rv = ::ioctl(dev_fuse_fd,FUSE_DEV_IOC_BACKING_OPEN,&bm);

  return ((rv < 0) ? INVALID_BACKING_ID : rv);
}

int
fuse_passthrough_close(const int backing_id_)
{
  int dev_fuse_fd;

  if(!fuse_backing_id_is_valid(backing_id_))
    return 0;

  dev_fuse_fd = f.se->fd;

  return ::ioctl(dev_fuse_fd,FUSE_DEV_IOC_BACKING_CLOSE,&backing_id_);
}
