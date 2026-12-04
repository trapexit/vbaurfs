#pragma once

#include "node.hpp"

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <unordered_map>
#include <vector>

struct StatIdentity
{
  dev_t dev;
  ino_t ino;

  bool
  operator==(const StatIdentity &other_) const
  {
    return ((dev == other_.dev) && (ino == other_.ino));
  }
};

struct StatIdentityHash
{
  size_t
  operator()(const StatIdentity &identity_) const noexcept
  {
    size_t hash = std::hash<uint64_t>{}(static_cast<uint64_t>(identity_.dev));

    hash ^= (std::hash<uint64_t>{}(static_cast<uint64_t>(identity_.ino)) +
             0x9e3779b9U + (hash << 6) + (hash >> 2));

    return hash;
  }
};

/* Not thread safe: fuse.cpp serializes every call with f.lock. Node membership
   is driven only by hash_id/unhash_id, never by st_nlink. */
class StatIdentityIndex
{
private:
  using NodeList = std::vector<node_t*>;
  using Table = std::unordered_map<StatIdentity,
                                   NodeList,
                                   StatIdentityHash>;

  Table _table;

private:
  static
  StatIdentity
  identity(const node_t *node_)
  {
    return {node_->stat_dev,node_->stat_ino};
  }

public:
  void
  add(node_t *node_)
  {
    if(!node_->is_stat_identity_valid)
      return;

    _table[identity(node_)].push_back(node_);
  }

  void
  remove(node_t *node_)
  {
    auto table_it = _table.find(identity(node_));

    if(table_it == _table.end())
      return;

    NodeList &nodes = table_it->second;
    auto node_it = std::find(nodes.begin(),nodes.end(),node_);

    if(node_it != nodes.end())
      nodes.erase(node_it);

    if(nodes.empty())
      _table.erase(table_it);
  }

  void
  update(node_t *node_,
         dev_t   dev_,
         ino_t   ino_,
         bool    is_in_id_table_)
  {
    const StatIdentity new_identity{dev_,ino_};

    if(is_in_id_table_ &&
       node_->is_stat_identity_valid &&
       (identity(node_) == new_identity))
      return;

    if(is_in_id_table_)
      remove(node_);

    node_->stat_dev = dev_;
    node_->stat_ino = ino_;
    node_->is_stat_identity_valid = 1;

    if(is_in_id_table_)
      add(node_);
  }

  void
  clear()
  {
    _table.clear();
  }

  /* locate_ supplies the node's current id_table bucket and chain position.
     Returning false excludes provisional nodes which are not in id_table. */
  template<typename Locate>
  void
  collect(dev_t                 dev_,
          ino_t                 ino_,
          Locate                locate_,
          std::vector<uint64_t> *nodeids_) const
  {
    struct Target
    {
      size_t bucket;
      size_t position;
      uint64_t nodeid;
    };

    std::vector<Target> targets;
    auto table_it = _table.find({dev_,ino_});

    nodeids_->clear();
    if(table_it == _table.end())
      return;

    for(node_t *node : table_it->second)
      {
        size_t bucket;
        size_t position;

        if((node == NULL) ||
           !node->is_stat_identity_valid ||
           (node->stat_dev != dev_) ||
           (node->stat_ino != ino_))
          continue;

        if(!locate_(node,&bucket,&position))
          continue;

        targets.push_back({bucket,position,node->nodeid});
      }

    std::sort(targets.begin(),
              targets.end(),
              [](const Target &a_, const Target &b_)
              {
                return ((a_.bucket < b_.bucket) ||
                        ((a_.bucket == b_.bucket) &&
                         (a_.position < b_.position)));
              });

    nodeids_->reserve(targets.size());
    for(const Target &target : targets)
      nodeids_->push_back(target.nodeid);
  }
};
