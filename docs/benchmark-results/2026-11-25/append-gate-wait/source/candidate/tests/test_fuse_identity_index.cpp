#include "../vendored/libfuse/lib/stat_identity_index.hpp"
#include "test_main.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <iostream>
#include <string>
#include <vector>

namespace
{

class FakeIdTable
{
private:
  StatIdentityIndex &_index;
  std::vector<std::vector<node_t*>> _buckets;

public:
  FakeIdTable(StatIdentityIndex *index_, size_t bucket_count_)
    : _index(*index_), _buckets(bucket_count_)
  {
  }

  bool
  locate(const node_t *node_, size_t *bucket_, size_t *position_) const
  {
    if(node_ == NULL)
      return false;

    *bucket_ = node_->nodeid % _buckets.size();
    const auto &nodes = _buckets[*bucket_];
    for(*position_ = 0; *position_ < nodes.size(); (*position_)++)
      if(nodes[*position_] == node_)
        return true;

    return false;
  }

  bool
  contains(node_t *node_) const
  {
    size_t bucket;
    size_t position;

    return locate(node_,&bucket,&position);
  }

  void
  hash(node_t *node_)
  {
    const size_t bucket = node_->nodeid % _buckets.size();

    _buckets[bucket].insert(_buckets[bucket].begin(),node_);
    _index.add(node_);
  }

  void
  unhash(node_t *node_)
  {
    size_t bucket;
    size_t position;

    if(!locate(node_,&bucket,&position))
      return;

    _index.remove(node_);
    _buckets[bucket].erase(_buckets[bucket].begin() + position);
  }

  void
  update(node_t *node_, dev_t dev_, ino_t ino_)
  {
    _index.update(node_,dev_,ino_,contains(node_));
  }

  void
  rehash(size_t bucket_count_)
  {
    const auto old_buckets = _buckets;

    _buckets.clear();
    _buckets.resize(bucket_count_);
    for(const auto &nodes : old_buckets)
      for(node_t *node : nodes)
        {
          const size_t bucket = node->nodeid % _buckets.size();
          _buckets[bucket].insert(_buckets[bucket].begin(),node);
        }
  }

  std::vector<uint64_t>
  original_scan(dev_t dev_, ino_t ino_) const
  {
    std::vector<uint64_t> targets;

    for(const auto &nodes : _buckets)
      for(const node_t *node : nodes)
        if(node->is_stat_identity_valid &&
           (node->stat_dev == dev_) &&
           (node->stat_ino == ino_))
          targets.push_back(node->nodeid);

    return targets;
  }
};

int g_failures = 0;

void
print_targets(const char                  *label_,
              const std::vector<uint64_t> &targets_)
{
  std::cerr << ' ' << label_ << ':';
  for(uint64_t nodeid : targets_)
    std::cerr << ' ' << nodeid;
  std::cerr << '\n';
}

void
expect_same_targets(StatIdentityIndex  &index_,
                    const FakeIdTable &table_,
                    dev_t              dev_,
                    ino_t              ino_,
                    const std::string &step_)
{
  std::vector<uint64_t> indexed;
  const std::vector<uint64_t> original = table_.original_scan(dev_,ino_);

  index_.collect(dev_,
                 ino_,
                 [&table_](const node_t *node_,
                           size_t       *bucket_,
                           size_t       *position_)
                 {
                   return table_.locate(node_,bucket_,position_);
                 },
                 &indexed);

  if(indexed == original)
    return;

  g_failures++;
  std::cerr << "target mismatch after " << step_ << '\n';
  print_targets("original",original);
  print_targets("indexed",indexed);
}

}

TEST_CASE(fuse_identity_index_targets_match_original_scan)
{
  StatIdentityIndex index;
  FakeIdTable table(&index,5);
  std::array<node_t,8> nodes{};

  for(size_t i = 0; i < nodes.size(); i++)
    nodes[i].nodeid = i + 2;

  table.hash(&nodes[0]);
  expect_same_targets(index,table,11,101,"create without stat identity");

  table.update(&nodes[0],11,101);
  expect_same_targets(index,table,11,101,"create with stat identity");

  table.hash(&nodes[1]);
  table.update(&nodes[1],11,101);
  expect_same_targets(index,table,11,101,"lookup resolving a duplicate alias");

  table.hash(&nodes[2]);
  table.update(&nodes[2],11,101);
  expect_same_targets(index,table,11,101,"hardlink alias");

  table.hash(&nodes[3]);
  table.update(&nodes[3],12,201);
  expect_same_targets(index,table,11,101,"unrelated identity");
  expect_same_targets(index,table,12,201,"unrelated identity lookup");

  table.update(&nodes[0],12,301);
  expect_same_targets(index,table,11,101,"identity change removes stale target");
  expect_same_targets(index,table,12,301,"identity change adds new target");

  table.update(&nodes[0],12,301);
  expect_same_targets(index,table,12,301,"unchanged stat does not duplicate target");

  nodes[1].is_stat_identity_valid = 0;
  expect_same_targets(index,table,11,101,"invalid stale identity");
  table.update(&nodes[1],11,101);
  expect_same_targets(index,table,11,101,"revalidated stale identity");

  table.update(&nodes[4],13,401);
  expect_same_targets(index,table,13,401,"provisional identity before id_table insertion");
  table.hash(&nodes[4]);
  expect_same_targets(index,table,13,401,"provisional identity after id_table insertion");

  table.unhash(&nodes[1]);
  expect_same_targets(index,table,11,101,"remove one duplicate alias");

  nodes[1] = node_t{};
  nodes[1].nodeid = 12;
  table.hash(&nodes[1]);
  table.update(&nodes[1],11,101);
  expect_same_targets(index,table,11,101,"recycled node storage does not duplicate alias");

  table.unhash(&nodes[2]);
  expect_same_targets(index,table,11,101,"freeing another alias");

  table.hash(&nodes[5]);
  table.update(&nodes[5],11,101);
  table.rehash(9);
  expect_same_targets(index,table,11,101,"rehash preserves alias target order");
  expect_same_targets(index,table,12,301,"rehash preserves changed identity");
  expect_same_targets(index,table,13,401,"rehash preserves provisional identity");

  table.unhash(&nodes[0]);
  table.unhash(&nodes[1]);
  table.unhash(&nodes[3]);
  table.unhash(&nodes[4]);
  table.unhash(&nodes[5]);
  expect_same_targets(index,table,11,101,"all aliases removed");
  expect_same_targets(index,table,12,301,"changed identity removed");
  expect_same_targets(index,table,13,401,"provisional identity removed");

  index.clear();

  CHECK_EQ(g_failures,0);
}
