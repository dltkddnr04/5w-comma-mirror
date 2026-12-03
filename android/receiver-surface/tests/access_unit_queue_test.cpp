#include "access_unit_queue.hpp"
#include <cassert>
#include <iostream>
#include <vector>

int main() {
    using Bytes = std::vector<unsigned char>;
    AccessUnitQueue<Bytes> attempt;
    attempt.push({1});
    attempt.push({2});
    assert((attempt.pop() == Bytes{1}));
    attempt.push({3});
    attempt.push({4});
    assert(attempt.failed() && attempt.empty());
    attempt.push({5});
    assert(attempt.empty());
    AccessUnitQueue<Bytes> retry;
    retry.push({});
    assert(retry.empty() && !retry.failed());
    retry.push({6});
    assert((retry.pop() == Bytes{6}));
    retry.push(Bytes(AccessUnitQueue<Bytes>::MaxBytes + 1));
    assert(retry.failed() && retry.empty());
    std::cout << "ACCESS_UNIT_QUEUE_TEST_PASS\n";
}
