#pragma once

#include "node.hpp"

#include <cstdint>
#include <map>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

/*
  Additional (parent,name) bindings for nodes which represent the same
  live regular file under more than one directory entry ("aliases").

  A node's canonical binding lives in fuse.cpp's name_table via
  node->name / node->parent. This table retains every further discovered
  (parent,name) so a path stays resolvable after the canonical name is
  unlinked or renamed away.

  Lookups take a (parentid, string_view) key: probing allocates and
  copies nothing. Only table mutations allocate. Not thread safe:
  fuse.cpp serializes every call with f.lock.
*/
class NameAliasTable
{
private:
  struct Key
  {
    uint64_t    parent;
    std::string name;
  };

  struct View
  {
    uint64_t         parent;
    std::string_view name;
  };

  struct Less
  {
    using is_transparent = void;

    bool
    operator()(const Key &a_,
               const Key &b_) const
    {
      if(a_.parent != b_.parent)
        return (a_.parent < b_.parent);
      return (a_.name < b_.name);
    }

    bool
    operator()(const Key &a_,
               const View &b_) const
    {
      if(a_.parent != b_.parent)
        return (a_.parent < b_.parent);
      return (std::string_view(a_.name) < b_.name);
    }

    bool
    operator()(const View &a_,
               const Key &b_) const
    {
      if(a_.parent != b_.parent)
        return (a_.parent < b_.parent);
      return (a_.name < std::string_view(b_.name));
    }

    bool
    operator()(const View &a_,
               const View &b_) const
    {
      if(a_.parent != b_.parent)
        return (a_.parent < b_.parent);
      return (a_.name < b_.name);
    }
  };

  std::map<Key,node_t*,Less> _map;

public:
  bool
  empty() const
  {
    return _map.empty();
  }

  node_t*
  find(const uint64_t         parent_,
       const std::string_view name_) const
  {
    auto it = _map.find(View{parent_,name_});

    return ((it == _map.end()) ? NULL : it->second);
  }

  /* 0 on success; -1 on allocation failure or a conflicting binding. */
  int
  add(node_t        *node_,
      const uint64_t parent_,
      const char    *name_)
  {
    Key key;

    key.parent = parent_;
    key.name   = name_;

    auto rv = _map.emplace(std::move(key),node_);
    if(!rv.second)
      return ((rv.first->second == node_) ? 0 : -1);

    return 0;
  }

  bool
  remove(node_t        *node_,
         const uint64_t parent_,
         const char    *name_)
  {
    auto it = _map.find(View{parent_,name_});
    if((it == _map.end()) || (it->second != node_))
      return false;

    _map.erase(it);

    return true;
  }

  bool
  first_of(const node_t *node_,
           uint64_t     *parent_,
           std::string  *name_) const
  {
    for(const auto &kv : _map)
      {
        if(kv.second != node_)
          continue;

        *parent_ = kv.first.parent;
        *name_   = kv.first.name;

        return true;
      }

    return false;
  }

  bool
  remove_first_of(const node_t *node_,
                  uint64_t     *parent_,
                  std::string  *name_)
  {
    for(auto it = _map.begin(); it != _map.end(); ++it)
      {
        if(it->second != node_)
          continue;

        *parent_ = it->first.parent;
        *name_   = it->first.name;

        _map.erase(it);

        return true;
      }

    return false;
  }

  bool
  contains(const node_t *node_) const
  {
    for(const auto &kv : _map)
      {
        if(kv.second == node_)
          return true;
      }

    return false;
  }

  /* Snapshot every binding of node_ as (parent,name) in map order. */
  void
  all_of(const node_t                                 *node_,
         std::vector<std::pair<uint64_t,std::string>> *out_) const
  {
    for(const auto &kv : _map)
      {
        if(kv.second != node_)
          continue;

        out_->emplace_back(kv.first.parent,kv.first.name);
      }
  }

  void
  clear()
  {
    _map.clear();
  }
};
